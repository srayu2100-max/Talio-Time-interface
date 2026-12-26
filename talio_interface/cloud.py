"""Talio cloud (Supabase) client over its REST API (PostgREST)."""
from __future__ import annotations

import time
from datetime import datetime
from typing import Iterable, Optional

import requests

from .models import Employee, utc_iso


class CloudError(RuntimeError):
    pass


def _norm_ts(s: str) -> str:
    return utc_iso(datetime.fromisoformat(s.replace("Z", "+00:00")))


def _in_list(values: Iterable) -> str:
    vals = ",".join('"' + str(v).replace('"', '') + '"' for v in values)
    return f"in.({vals})"


class Cloud:
    PAGE = 1000

    def __init__(self, url: str, key: str, timeout: int = 30):
        if not url or not key:
            raise CloudError("Not set up yet: paste the secret key and click Save & test connection")
        self.base = url.rstrip("/") + "/rest/v1"
        self.s = requests.Session()
        self.s.headers.update({"apikey": key, "Content-Type": "application/json"})
        if not key.startswith("sb_"):            # legacy JWT keys also go in Authorization
            self.s.headers["Authorization"] = f"Bearer {key}"
        self.timeout = timeout

    def _req(self, method: str, path: str, *, params=None, json=None, headers=None, tries: int = 3):
        last = None
        for attempt in range(tries):
            try:
                r = self.s.request(method, self.base + path, params=params, json=json, headers=headers,
                                   timeout=self.timeout)
            except requests.RequestException as e:
                last = CloudError(f"Cannot reach Talio server: {e.__class__.__name__}")
            else:
                if r.status_code < 300:
                    return r
                msg = r.text[:300]
                if "another Talio Time installation" in msg or "another Chrono installation" in msg:
                    import json as _j
                    try:
                        msg = _j.loads(r.text).get("message", msg)
                    except Exception:
                        pass
                    raise CloudError(msg)
                if r.status_code in (401, 403):
                    raise CloudError("The database refused the key: check that you pasted the secret key, not the publishable key")
                if r.status_code == 404 and "relation" in msg:
                    raise CloudError("Talio tables are missing: apply supabase/migrations first")
                last = CloudError(f"Talio server error {r.status_code}: {msg}")
                if r.status_code < 500:
                    raise last
            time.sleep(1 + attempt * 2)
        raise last

    def _get_all(self, path: str, params: dict) -> list[dict]:
        out, offset = [], 0
        while True:
            p = {**params, "limit": self.PAGE, "offset": offset}
            rows = self._req("GET", path, params=p).json()
            out += rows
            if len(rows) < self.PAGE:
                return out
            offset += self.PAGE

    # ---- health ---------------------------------------------------------
    def ping(self) -> bool:
        self._req("GET", "/time_device", params={"select": "id", "limit": 1}, tries=1)
        return True

    def hotels(self) -> list[dict]:
        """Every hotel with its code (id), name and whether it is active."""
        # "code" is the hotel code set in Talio › Hotel Setup (v1.3.0); an older database without it still works.
        try:
            return self._req("GET", "/hotel", params={"select": "id,code,name,short_name,active", "order": "id"}, tries=1).json()
        except Exception:
            return self._req("GET", "/hotel", params={"select": "id,name,short_name,active", "order": "id"}, tries=1).json()

    # ---- devices --------------------------------------------------------
    def upsert_devices(self, rows: list[dict]):
        if rows:
            self._req("POST", "/time_device", params={"on_conflict": "id"}, json=rows,
                      headers={"Prefer": "resolution=merge-duplicates,return=minimal"})

    # ---- attendance -----------------------------------------------------
    def push_punches(self, rows: list[dict]):
        """rows: device_id, device_user_id, punched_at (UTC ISO), direction, verify_mode, raw"""
        if rows:
            self._req("POST", "/device_punch", params={"on_conflict": "device_id,device_user_id,punched_at"},
                      json=rows, headers={"Prefer": "resolution=ignore-duplicates,return=minimal"})

    def punch_statuses(self, device_ids: list[str], since_utc: str) -> dict:
        if not device_ids:
            return {}
        q = {"device_id": _in_list(device_ids), "punched_at": f"gte.{since_utc}", "order": "id"}
        try:      # clock_note: what Talio did with the scan (timesheet, or why not), when the database has it
            rows = self._get_all("/device_punch", {"select": "device_id,device_user_id,punched_at,status,clock_note", **q})
        except CloudError as e:
            if "clock_note" not in str(e):
                raise
            rows = self._get_all("/device_punch", {"select": "device_id,device_user_id,punched_at,status", **q})
        return {(r["device_id"], r["device_user_id"], _norm_ts(r["punched_at"])): (r["status"], r.get("clock_note"))
                for r in rows}

    # ---- Talio Support (tickets to Talio's developers) --------------------
    def ticket_open(self, t: dict) -> dict:
        return self._req("POST", "/rpc/time_interface_ticket_open", json={"p": t}, tries=1).json()

    def tickets(self, install: str) -> list:
        return self._req("POST", "/rpc/time_interface_tickets", json={"p_install": install}, tries=1).json() or []

    def ticket_reply(self, install: str, tid: str, note: str, name: str) -> dict:
        return self._req("POST", "/rpc/time_interface_ticket_reply",
                         json={"p_install": install, "p_id": tid, "p_note": note, "p_name": name}, tries=1).json()

    # ---- employees ------------------------------------------------------
    def employees(self, hotel_ids: list[int]) -> list[Employee]:
        """Staff for these hotels. Uses Talio's live HR list (talio.doc, via time_interface_staff) when the
        database has it, else the older employee table."""
        try:
            rows = self._req("POST", "/rpc/time_interface_staff",
                             json={"p_hotel_ids": list(hotel_ids) or None}, tries=1).json()
        except CloudError as e:
            if "time_interface_staff" not in str(e) and "PGRST202" not in str(e) and "404" not in str(e):
                raise
            rows = None
        if rows is not None:
            return [Employee(id=r["id"], employee_no=(r.get("employee_no") or "").strip(),
                             full_name=r.get("full_name") or "", hotel_id=r.get("hotel_id"),
                             position=r.get("position") or "", department=r.get("department") or "",
                             active=bool(r.get("active")) and not r.get("left_on"), left_on=r.get("left_on"))
                    for r in rows]
        return self._employees_table(hotel_ids)

    def _employees_table(self, hotel_ids: list[int]) -> list[Employee]:
        params = {"select": "id,employee_no,full_name,hotel_id,position,active,left_on,department(name)",
                  "order": "id"}
        if hotel_ids:
            params["hotel_id"] = _in_list(hotel_ids)
        out = []
        for r in self._get_all("/employee", params):
            dep = r.get("department") or {}
            out.append(Employee(id=r["id"], employee_no=(r.get("employee_no") or "").strip(),
                                full_name=r.get("full_name") or "", hotel_id=r.get("hotel_id"),
                                position=r.get("position") or "", department=dep.get("name") or "",
                                active=bool(r.get("active")) and not r.get("left_on"), left_on=r.get("left_on")))
        return out

    def replace_device_users(self, device_id: str, rows: list[dict]):
        self._req("DELETE", "/device_user", params={"device_id": f"eq.{device_id}"})
        for i in range(0, len(rows), 500):
            self._req("POST", "/device_user", json=rows[i:i + 500], headers={"Prefer": "return=minimal"})

    # ---- biometric templates -------------------------------------------
    def upsert_templates(self, rows: list[dict]):
        for i in range(0, len(rows), 200):
            self._req("POST", "/biometric_template",
                      params={"on_conflict": "hotel_id,device_user_id,kind,finger_index,device_brand"}, json=rows[i:i + 200],
                      headers={"Prefer": "resolution=merge-duplicates,return=minimal"})

    def templates(self, hotel_id: int, brand: str) -> list[dict]:
        """Fingerprint backups of one hotel for one scanner brand."""
        params = {"select": "device_user_id,kind,finger_index,template,valid", "order": "id",
                  "hotel_id": f"eq.{int(hotel_id)}", "device_brand": f"eq.{brand}"}
        return self._get_all("/biometric_template", params)
