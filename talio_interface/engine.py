"""The jobs: moving attendance, employees and templates between scanners, this computer and the cloud."""
from __future__ import annotations

import base64
import hashlib
import csv
import io
import json as _json
import logging
import socket
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from . import drivers as drv
from .cloud import Cloud
from .config import AppConfig
from .drivers.base import (ATTENDANCE, CLEAR_ATTENDANCE, SET_TIME, TEMPLATES, USERS, Driver)
from .drivers.zkteco import fit_name
from .models import DeviceUser, Template, utc_iso
from .notify import Notifier
from .store import Store, now_utc

log = logging.getLogger("talio")
OVERLAP = timedelta(minutes=10)        # re-read a little before the last scan; duplicates are dropped
OFFLINE_ALERT_AFTER = timedelta(minutes=30)


class JobError(RuntimeError):
    pass


class Engine:
    def __init__(self, cfg: AppConfig, store: Store, cloud_factory: Callable[[], Cloud] = None,
                 driver_factory: Callable = drv.make_driver, notifier: Notifier = None):
        self.cfg = cfg
        self.store = store
        # use the settings as they are now (self.cfg), not as they were at start: a key saved later must work
        self._cloud_factory = cloud_factory or (lambda: Cloud(self.cfg.supabase_url, self.cfg.supabase_key))
        self._cloud = None
        self.make_driver = driver_factory
        self.notifier = notifier or Notifier(cfg.notify, cfg.site_name)
        self.lock = threading.RLock()          # one job / device action at a time
        self.quit_fn = None                    # set by the desktop service: lets an update restart the app
        self.running: Optional[str] = None

    @property
    def agent_id(self) -> str:
        """This installation's own ID; scanners it registers in Talio belong to it."""
        aid = self.store.get_meta("agent_id")
        if not aid:
            import uuid
            aid = f"{socket.gethostname()[:20]}-{uuid.uuid4().hex[:10]}"
            self.store.set_meta("agent_id", aid)
        return aid

    @property
    def cloud(self) -> Cloud:
        if self._cloud is None:
            self._cloud = self._cloud_factory()
        return self._cloud

    def reload(self, cfg: AppConfig):
        with self.lock:
            self.cfg = cfg
            self._cloud = None
            self.notifier = Notifier(cfg.notify, cfg.site_name)

    def note(self, level: str, msg: str):
        self.store.log(level, msg)
        getattr(log, "warning" if level == "warn" else level if level in ("info", "error") else "info")(msg)
        if self.cfg.backup_logs:
            now = datetime.now(self.cfg.tz)
            self._log_file(now, "activity", "txt", f"{now:%Y-%m-%d %H:%M:%S}  {level.upper():5}  {msg}\n")

    def _log_file(self, now, kind: str, ext: str, text: str, header: str = ""):
        """Append to Backup/Logs/YYYY/MM/<kind>_YYYY-MM-DD.<ext>; never stops the job if the folder is missing."""
        try:
            folder = self.cfg.backup_folder / "Logs" / f"{now:%Y}" / f"{now:%m}"
            folder.mkdir(parents=True, exist_ok=True)
            f = folder / f"{kind}_{now:%Y-%m-%d}.{ext}"
            new = not f.exists()
            with open(f, "a", encoding="utf-8-sig" if new else "utf-8", newline="") as fh:
                fh.write((header if new else "") + text)
        except OSError as e:
            log.warning("backup log %s failed: %s", kind, e)

    def devices(self, cap: str = None) -> list:
        out = []
        for d in self.cfg.devices:
            if not d.enabled:
                continue
            if cap and cap not in self.make_driver(d).capabilities:
                continue
            out.append(d)
        return out

    # ---- running jobs ---------------------------------------------------
    JOBS = ("download_attendance", "upload_attendance", "download_employees", "upload_employees",
            "upload_device_users", "backup_templates", "restore_templates", "time_sync", "export_attendance",
            "delete_device_attendance", "backup_database", "update_app")

    def run(self, name: str, manual: bool = False) -> tuple[bool, str]:
        if name not in self.JOBS:
            raise KeyError(name)
        with self.lock:
            self.running = name
            started, t0 = now_utc(), time.monotonic()
            try:
                msg = getattr(self, "job_" + name)()
                ok = True
            except Exception as e:
                ok, msg = False, str(e) or e.__class__.__name__
                log.exception("Job %s failed", name)
            finally:
                self.running = None
            label = self.cfg.jobs[name].label
            self.store.set_job_state(name, ok, msg, round(time.monotonic() - t0, 1), started)
            self.note("info" if ok else "error", f"{label}{' (manual)' if manual else ''}: {msg}")
            if not ok:
                self.notifier.send("job_failed", f"{label} failed: {msg}")
            return ok, msg

    def _per_device(self, cap: str, fn) -> str:
        parts, errors = [], []
        devs = self.devices(cap)
        if not devs:
            return f"No scanner supports this ({cap.replace('_', ' ')})"
        for d in devs:
            try:
                parts.append(f"{d.name}: {fn(d)}")
            except Exception as e:
                log.exception("%s failed on %s", cap, d.id)
                errors.append(f"{d.name}: {e}")
        if errors:
            raise JobError("; ".join(parts + errors))
        return "; ".join(parts)

    # ---- attendance -----------------------------------------------------
    def job_download_attendance(self) -> str:
        parts, errors = [], []
        for d in self.devices(ATTENDANCE):
            try:
                parts.append(f"{d.name}: {self.download_device(d)} new")
            except Exception as e:
                errors.append(f"{d.name}: {e}")
                self._device_failed(d, e)
        msg = "; ".join(parts + errors) or "No scanners set up"
        up = self.cfg.jobs["upload_attendance"]
        if up.enabled and up.options.get("after_download") and self.store.waiting_count():
            try:
                msg += " · " + self.job_upload_attendance()
            except Exception as e:
                msg += f" · upload failed: {e}"
        if errors:
            raise JobError(msg)
        return msg

    def download_device(self, d) -> int:
        st = self.store.device_state(d.id)
        if st.get("last_punch_utc"):
            since = datetime.fromisoformat(st["last_punch_utc"]) - OVERLAP
        elif self.cfg.first_sync_days:
            since = datetime.now(timezone.utc) - timedelta(days=self.cfg.first_sync_days)
        else:
            since = None
        with self.connect(d) as dr:
            punches = dr.fetch_attendance(since)
            new = self.store.add_punches(punches)
            dr.ack_attendance(punches)
        if new and self.cfg.backup_attendance:
            self.backup_attendance_files({p.at.astimezone(self.cfg.tz).date().isoformat() for p in punches})
        fields = dict(online=1, last_ok_utc=now_utc(), last_error=None, offline_alerted=0)
        if punches:
            latest = max(p.at for p in punches)
            if not st.get("last_punch_utc") or latest > datetime.fromisoformat(st["last_punch_utc"]):
                fields["last_punch_utc"] = utc_iso(latest)
        self.store.update_device_state(d.id, **fields)
        return new

    @contextmanager
    def connect(self, d):
        """Open a scanner, refusing a different scanner at a locked scanner's address (serial lock)."""
        with self.make_driver(d) as dr:
            self.check_identity(d, dr)
            yield dr

    @staticmethod
    def hotel_hold(d) -> Optional[str]:
        """Why nothing may be sent to or copied from this scanner yet, or None if its hotel is set and confirmed."""
        if d.hotel_id is None:
            return "skipped: set the hotel code for this scanner first"
        if not d.hotel_confirmed:
            return "skipped: the hotel of this scanner is not confirmed (Devices > Check staff match)"
        return None

    def person_hotel(self, d, user_id: str, emp_hotels: dict = None):
        """The hotel a scanner user belongs to, among this scanner's hotels.
        Returns (hotel_id, None), or (None, reason) when it can't be told safely."""
        if emp_hotels is None:
            emp_hotels = self.employee_hotels()
        found = emp_hotels.get(str(user_id).strip(), set()) & set(d.hotel_ids)
        if d.hotel_id in found or not found:
            return d.hotel_id, None          # own hotel wins; not a Talio employee: keep under the scanner's hotel
        if len(found) == 1:
            return next(iter(found)), None
        return None, "same employee no. in two hotels"

    def employee_hotels(self) -> dict:
        out: dict = {}
        for e in self.store.employees():
            if e.employee_no and e.hotel_id is not None:
                out.setdefault(e.employee_no, set()).add(e.hotel_id)
        return out

    def check_identity(self, d, dr):
        """Refuse a different scanner answering at a locked scanner's address."""
        if not d.serial:
            return
        got = dr.serial()
        if got and got != d.serial:
            msg = (f"A different scanner (serial {got}) answered at {d.address}; {d.name} is locked to serial "
                   f"{d.serial}. Syncing stopped for this scanner until you check it in Devices.")
            if not self.store.device_state(d.id).get("wrong_device_alerted"):
                self.notifier.send("job_failed", msg)
            raise JobError(msg)

    def hotel_match(self, user_ids: list[str], hotel_id: int, shared=()) -> dict:
        """How many scanner user IDs are employee numbers of `hotel_id`, and which hotel fits best."""
        ids = {str(u).strip() for u in user_ids if str(u).strip()}
        by_hotel: dict = {}
        for e in self.cloud.employees([]):
            if e.employee_no and e.hotel_id is not None:
                by_hotel.setdefault(e.hotel_id, set()).add(e.employee_no)
        def score(h):
            return len(ids & by_hotel.get(h, set()))
        cluster = set().union(*(by_hotel.get(h, set()) for h in [hotel_id, *shared])) if by_hotel else set()
        matched = len(ids & cluster)
        best = max(by_hotel, key=score) if by_hotel else None
        pct = round(100 * matched / len(ids)) if ids else 0
        best_pct = round(100 * score(best) / len(ids)) if ids and best is not None else 0
        return {"users": len(ids), "matched": matched, "pct": pct,
                "best_hotel_id": best, "best_pct": best_pct,
                "ok": bool(ids) and (pct >= 50 or (best in (hotel_id, *shared) and matched > 0)),
                "no_data": not ids or not any(by_hotel.values())}

    def _device_failed(self, d, e: Exception):
        st = self.store.device_state(d.id)
        self.store.update_device_state(d.id, online=0, last_error=str(e), last_error_utc=now_utc())
        last_ok = st.get("last_ok_utc")
        down_since = datetime.fromisoformat(last_ok) if last_ok else None
        if (not st.get("offline_alerted") and down_since
                and datetime.now(timezone.utc) - down_since > OFFLINE_ALERT_AFTER):
            self.notifier.send("device_offline", f"Scanner {d.name} ({d.address}) can't be reached: {e}")
            self.store.update_device_state(d.id, offline_alerted=1)

    def _device_rows(self) -> list[dict]:
        rows = []
        for d in self.cfg.devices:
            st = self.store.device_state(d.id)
            info = st.get("info") or {}
            rows.append({"id": d.id, "name": d.name, "brand": d.brand, "hotel_id": d.hotel_id, "host": d.host,
                         "shared_hotel_ids": [h for h in d.shared_hotel_ids if h != d.hotel_id],
                         "agent_id": self.agent_id,
                         "port": d.port, "agent_host": socket.gethostname(),
                         "last_seen_at": st.get("last_ok_utc"), "last_error": st.get("last_error"),
                         "last_status": "online" if st.get("online") else ("offline" if st.get("online") == 0
                                                                            else "unknown"),
                         "users_count": info.get("users"), "fingerprints_count": info.get("fingerprints"),
                         "faces_count": info.get("faces"), "records_count": info.get("records"),
                         "double_scan_seconds": self.cfg.double_scan_seconds,
                         "updated_at": now_utc()})
        return rows

    def job_upload_attendance(self) -> str:
        cloud = self.cloud
        cloud.upsert_devices(self._device_rows())   # scans reference their device
        held = [d.id for d in self.cfg.devices if not d.hotel_confirmed or d.hotel_id is None]
        sent = 0
        while True:
            batch = self.store.pending_punches(500, exclude_devices=held)
            if not batch:
                break
            cloud.push_punches([{
                "device_id": r["device_id"], "device_user_id": r["user_id"], "punched_at": r["at_utc"],
                "direction": r["direction"] if self.cfg.direction == "device" else None,
                "verify_mode": r["verify"], "raw": _json.loads(r["raw"] or "{}")} for r in batch])
            self.store.mark_uploaded([(r["device_id"], r["user_id"], r["at_utc"]) for r in batch])
            sent += len(batch)
            if self.cfg.backup_logs:
                self._upload_log(batch)
        unmatched = self.refresh_statuses()
        msg = f"sent {sent} scans"
        for d in self.cfg.devices:
            if d.id in held and self.store.pending_count_for(d.id):
                why = "it has no hotel set" if d.hotel_id is None else "its hotel is not confirmed"
                msg += f"; holding {self.store.pending_count_for(d.id)} scans from {d.name}: {why}"
        if unmatched:
            msg += f", {unmatched} not matched to an employee"
            if sent:
                self.notifier.send("unmatched", f"{unmatched} scans could not be matched to a Talio employee. "
                                                f"Check employee numbers in Talio.")
        return msg

    def _upload_log(self, batch):
        """Backup/Logs/YYYY/MM/upload_YYYY-MM-DD.csv: one line for every scan sent to Talio."""
        now = datetime.now(self.cfg.tz)
        names = {d.id: d.name for d in self.cfg.devices}
        buf = io.StringIO()
        w = csv.writer(buf)
        for r in batch:
            at = datetime.fromisoformat(r["at_local"])
            w.writerow([f"{now:%Y-%m-%d %H:%M:%S}", r["user_id"], at.strftime("%d/%m/%Y"), at.strftime("%H:%M:%S"),
                        names.get(r["device_id"], r["device_id"]), r["verify"] or ""])
        head = io.StringIO()
        csv.writer(head).writerow(["uploaded_at", "employee_no", "scan_date", "scan_time", "device", "verified_by"])
        self._log_file(now, "upload", "csv", buf.getvalue(), head.getvalue())

    def refresh_statuses(self, days: int = 3) -> int:
        since = utc_iso(datetime.now(timezone.utc) - timedelta(days=days))
        need = self.store.punches_needing_status(since)
        if not need:
            return 0
        found = self.cloud.punch_statuses(sorted({r["device_id"] for r in need}), since)
        rows = []
        for r in need:
            got = found.get((r["device_id"], r["user_id"], r["at_utc"]))
            if got is None:
                continue
            status, note = got if isinstance(got, tuple) else (got, None)
            rows.append((status, note, r["device_id"], r["user_id"], r["at_utc"]))
        self.store.set_cloud_status(rows)
        return sum(1 for r in rows if r[0] == "unmatched")

    # ---- employees ------------------------------------------------------
    def job_download_employees(self) -> str:
        hotels = sorted({h for d in self.cfg.devices for h in d.hotel_ids}
                        | ({self.cfg.hotel_id} if self.cfg.hotel_id is not None else set()))
        if not hotels:
            raise JobError("No hotel set: save the hotel code in Schedule & settings → Database connection")
        emps = self.cloud.employees(hotels)
        sig = hashlib.sha256(_json.dumps(sorted(
            [e.employee_no, e.full_name, e.hotel_id, e.active, e.department, e.position] for e in emps),
            default=str).encode()).hexdigest()
        changed = sig != self.store.get_meta("employees_sig")
        self.store.replace_employees(emps)
        active = sum(1 for e in emps if e.active)
        no_number = sum(1 for e in emps if e.active and not e.employee_no)
        msg = f"{active} active, {len(emps) - active} left"
        if no_number:
            msg += f", {no_number} active staff have no employee number in Talio and can't go to scanners"
        if changed:
            msg = "staff list changed in Talio: " + msg
            ok = True
            if self.cfg.jobs["download_employees"].options.get("send_to_scanners", True) \
                    and self.cfg.jobs["upload_employees"].enabled:
                sent, ok = self._send_staff_changes()
                msg += sent
            if ok:                             # a scanner that was off is tried again at the next download
                self.store.set_meta("employees_sig", sig)
        return msg

    def _send_staff_changes(self) -> str:
        """Right after a changed staff list: send it to every scanner whose hotel is confirmed."""
        o = self.cfg.jobs["upload_employees"].options
        kinds = {"add"} | ({"update"} if o.get("update", True) else set()) | ({"remove"} if o.get("remove_left") else set())
        parts, ok = [], True
        for d in self.devices(USERS):
            if self.hotel_hold(d):
                continue
            try:
                if any(r["change"] in kinds for r in self.employee_plan(d)):
                    parts.append(f"{d.name}: {self.job_upload_employees(d.id)}")
            except Exception as e:            # a scanner that is off doesn't stop the download
                log.warning("sending staff to %s failed: %s", d.id, e)
                ok = False
                parts.append(f"{d.name}: not reached ({e}); will try again at the next download")
        return (("; sent to scanners: " + "; ".join(parts)) if parts else ""), ok

    def employee_plan(self, d) -> list[dict]:
        """What 'Employees → scanners' would change on one scanner."""
        hotels = d.hotel_ids
        all_emps = [e for e in self.store.employees() if not hotels or e.hotel_id in hotels]
        by_no: dict = {}
        for e in all_emps:
            if e.employee_no:
                by_no.setdefault(e.employee_no, []).append(e)
        emps = []
        conflicts = {}
        for no, group in by_no.items():
            if len(group) == 1:
                emps.append(group[0])
                continue
            own = [e for e in group if e.hotel_id == d.hotel_id and e.active]   # own hotel wins, like Talio
            if len(own) == 1:
                emps.append(own[0])
            else:
                conflicts[no] = group
        on_dev = {u["user_id"]: u for u in self.store.device_users(d.id)}
        rows, seen = [], set(conflicts)
        for no, group in conflicts.items():
            u = on_dev.get(no)
            rows.append({"employee_no": no, "name": fit_name(group[0].full_name), "talio_name": group[0].full_name,
                         "department": "", "position": "",
                         "talio": "Same number in hotels " + ", ".join(str(e.hotel_id) for e in group),
                         "on_scanner": bool(u), "scanner_name": (u or {}).get("name"),
                         "fingerprints": (u or {}).get("fingerprints") or 0, "has_face": bool((u or {}).get("has_face")),
                         "privilege": int((u or {}).get("privilege") or 0), "change": "conflict",
                         "hotel_id": None})
        for e in emps:
            if not e.employee_no:
                continue
            seen.add(e.employee_no)
            u = on_dev.get(e.employee_no)
            name = fit_name(e.full_name)
            if e.active and not u:
                change = "add"
            elif e.active and (u.get("name") or "") != name:
                change = "update"
            elif not e.active and u:
                change = "remove"
            elif not e.active:
                continue
            else:
                change = "ok"
            rows.append({"employee_no": e.employee_no, "name": name, "talio_name": e.full_name,
                         "department": e.department, "position": e.position,
                         "talio": "Active" if e.active else f"Left {e.left_on or ''}".strip(),
                         "on_scanner": bool(u), "scanner_name": (u or {}).get("name"),
                         "fingerprints": (u or {}).get("fingerprints") or 0, "has_face": bool((u or {}).get("has_face")),
                         "privilege": int((u or {}).get("privilege") or 0), "change": change,
                         "hotel_id": e.hotel_id})
        for uid, u in on_dev.items():
            if uid not in seen:
                rows.append({"employee_no": uid, "name": u.get("name"), "talio_name": None, "department": "",
                             "position": "", "talio": "Not in Talio", "on_scanner": True,
                             "scanner_name": u.get("name"), "fingerprints": u.get("fingerprints") or 0,
                             "has_face": bool(u.get("has_face")), "change": "not_in_talio", "hotel_id": None})
        return rows

    def refresh_device_users(self, d, dr: Driver = None) -> list[DeviceUser]:
        if dr is None:
            with self.connect(d) as dr2:
                users = dr2.list_users()
        else:
            users = dr.list_users()
        self.store.replace_device_users(d.id, users)
        return users

    def job_upload_employees(self, device_id: str = None, only: list[str] = None) -> str:
        o = self.cfg.jobs["upload_employees"].options
        do = {"add": o.get("add", True), "update": o.get("update", True), "remove": o.get("remove_left", False)}

        def one(d):
            hold = self.hotel_hold(d)
            if hold and not o.get("allow_no_hotel"):
                return hold
            counts = {"add": 0, "update": 0, "remove": 0}
            with self.connect(d) as dr:
                self.refresh_device_users(d, dr)
                for row in self.employee_plan(d):
                    ch = row["change"]
                    if ch not in counts or not do[ch] or (only and row["employee_no"] not in only):
                        continue
                    if ch == "remove":
                        dr.delete_user(row["employee_no"])
                    else:
                        # keep an existing scanner admin's rights when only the name changes
                        dr.set_user(DeviceUser(user_id=row["employee_no"], name=row["name"],
                                               privilege=row.get("privilege", 0)))
                    counts[ch] += 1
                self.refresh_device_users(d, dr)
            return f"added {counts['add']}, updated {counts['update']}, removed {counts['remove']}"

        if device_id:
            return one(self.cfg.device(device_id))
        return self._per_device(USERS, one)

    def job_upload_device_users(self) -> str:
        def one(d):
            hold = self.hotel_hold(d)
            if hold:
                return hold
            users = self.refresh_device_users(d)
            self.cloud.replace_device_users(d.id, [
                {"device_id": d.id, "device_user_id": u.user_id, "name": u.name, "privilege": u.privilege,
                 "fingerprints": u.fingerprints, "has_face": u.has_face, "updated_at": now_utc()} for u in users])
            return f"{len(users)} users sent"
        self.cloud.upsert_devices(self._device_rows())
        return self._per_device(USERS, one)

    # ---- fingerprint & face templates ----------------------------------
    def job_backup_templates(self) -> str:
        def one(d):
            hold = self.hotel_hold(d)
            if hold:
                return hold
            with self.connect(d) as dr:
                tpls = dr.get_templates()
            emp_hotels, rows, skipped = self.employee_hotels(), [], set()
            for t in tpls:
                h, why = self.person_hotel(d, t.user_id, emp_hotels)
                if h is None:                     # never guess whose fingerprint it is
                    skipped.add(t.user_id)
                    continue
                rows.append({"hotel_id": h, "device_user_id": t.user_id, "kind": t.kind, "finger_index": t.index,
                             "template": base64.b64encode(t.data).decode(), "valid": t.valid, "size": len(t.data),
                             "source_device_id": d.id, "device_brand": d.brand, "updated_at": now_utc()})
            self.cloud.upsert_templates(rows)
            self.store.record_templates(d.id, [(t.user_id, t.kind, t.index, len(t.data)) for t in tpls])
            msg = f"{len(rows)} templates backed up"
            if skipped:
                msg += f"; not backed up for {len(skipped)} staff with the same employee no. in two hotels: " \
                       + ", ".join(sorted(skipped))
            return msg
        self.cloud.upsert_devices(self._device_rows())
        return self._per_device(TEMPLATES, one)

    def job_restore_templates(self, device_id: str = None) -> str:
        def one(d):
            hold = self.hotel_hold(d)
            if hold:
                return hold
            by_hotel_user: dict = {}             # (hotel, user) -> fingerprints; hotels are never mixed
            for h in d.hotel_ids:
                for r in self.cloud.templates(h, d.brand):
                    if r.get("kind") == "finger":
                        by_hotel_user.setdefault((h, r["device_user_id"]), []).append(
                            Template(r["device_user_id"], "finger", int(r["finger_index"]),
                                     base64.b64decode(r["template"]), int(r.get("valid") or 1)))
            emp_hotels, done, skipped = self.employee_hotels(), 0, []
            with self.connect(d) as dr:
                for u in self.refresh_device_users(d, dr):
                    if u.fingerprints:
                        continue
                    h, why = self.person_hotel(d, u.user_id, emp_hotels)
                    if h is None:
                        skipped.append(u.user_id)
                        continue
                    tpl = by_hotel_user.get((h, u.user_id))
                    if tpl:
                        dr.save_templates(u, tpl)
                        done += 1
                self.refresh_device_users(d, dr)
            msg = f"fingerprints copied for {done} staff"
            if skipped:
                msg += f"; not copied for {len(skipped)} with the same employee no. in two hotels: " \
                       + ", ".join(sorted(skipped))
            return msg
        if device_id:
            return one(self.cfg.device(device_id))
        return self._per_device(TEMPLATES, one)

    # ---- housekeeping ---------------------------------------------------
    def job_time_sync(self) -> str:
        def one(d):
            with self.connect(d) as dr:
                dr.set_time(datetime.now(dr.tz))
            return "time set"
        return self._per_device(SET_TIME, one)

    def job_export_attendance(self) -> str:
        o = self.cfg.jobs["export_attendance"].options
        folder = Path(str(o.get("folder") or "./export")).expanduser()
        if not folder.is_absolute():
            folder = self.cfg.path.parent / folder
        folder.mkdir(parents=True, exist_ok=True)
        today = datetime.now(self.cfg.tz).date()
        start = today - timedelta(days=int(o.get("days_back", 1)))
        rows = self.store.punches_between_local(start.isoformat(), today.isoformat())
        name = datetime.now(self.cfg.tz).strftime(str(o.get("filename") or "TA_%d%m%y.csv"))
        path = folder / name
        names = {d.id: d.name for d in self.cfg.devices}
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["employee_no", "date", "time", "device", "in_out", "verified_by", "cloud_status"])
            for r in rows:
                dt = datetime.fromisoformat(r["at_local"])
                w.writerow([r["user_id"], dt.strftime("%d/%m/%Y"), dt.strftime("%H:%M:%S"),
                            names.get(r["device_id"], r["device_id"]), r["direction"] or "", r["verify"] or "",
                            r["cloud_status"] or ("waiting" if not r["uploaded"] else "sent")])
        return f"{len(rows)} scans saved to {path}"

    def safe_clear_attendance(self, d) -> str:
        """Clear a scanner's attendance only if every record on it is already in the cloud."""
        with self.connect(d) as dr:
            punches = dr.fetch_attendance(None)
            if self.store.add_punches(punches) or self.store.waiting_count():
                self.job_upload_attendance()       # make sure the latest scans are in the cloud first
            missing = [p for p in punches if not (self.store.has_punch(p.key) or {}).get("uploaded")]
            if missing:
                return f"not cleared: {len(missing)} of {len(punches)} records are not in the cloud yet"
            dr.clear_attendance()
        return f"cleared {len(punches)} records (all were already in the cloud)"

    # ---- backup folder --------------------------------------------------
    CSV_HEAD = ["employee_no", "date", "time", "device", "in_out", "verified_by", "cloud_status"]

    def _csv_rows(self, rows):
        names = {d.id: d.name for d in self.cfg.devices}
        for r in rows:
            dt = datetime.fromisoformat(r["at_local"])
            yield [r["user_id"], dt.strftime("%d/%m/%Y"), dt.strftime("%H:%M:%S"),
                   names.get(r["device_id"], r["device_id"]), r["direction"] or "", r["verify"] or "",
                   r["cloud_status"] or ("waiting" if not r["uploaded"] else "sent")]

    def backup_attendance_files(self, dates) -> int:
        """Backup/YYYY/MM/TA_YYYY-MM-DD.csv: every scan of that day, rewritten whole (no duplicates)."""
        written = 0
        for day in sorted(dates):
            try:
                d0 = datetime.fromisoformat(day).date()
                rows = self.store.punches_between_local(d0.isoformat(), (d0 + timedelta(days=1)).isoformat())
                folder = self.cfg.backup_folder / f"{d0:%Y}" / f"{d0:%m}"
                folder.mkdir(parents=True, exist_ok=True)
                tmp = folder / f".TA_{d0.isoformat()}.csv.tmp"
                with open(tmp, "w", newline="", encoding="utf-8-sig") as f:
                    w = csv.writer(f)
                    w.writerow(self.CSV_HEAD)
                    w.writerows(self._csv_rows(rows))
                tmp.replace(folder / f"TA_{d0.isoformat()}.csv")
                written += 1
            except OSError as e:                     # a full or missing drive doesn't stop the download
                log.warning("attendance backup for %s failed: %s", day, e)
                self.note("error", f"Backup folder: couldn't write the attendance file for {day}: {e}")
        return written

    def job_backup_database(self) -> str:
        """A copy of the local database (scans, staff, job history) in Backup/Database, kept keep_days days."""
        keep = int(self.cfg.jobs["backup_database"].options.get("keep_days", 30))
        folder = self.cfg.backup_folder / "Database"
        folder.mkdir(parents=True, exist_ok=True)
        today = datetime.now(self.cfg.tz).date()
        out = folder / f"talio-interface-{today.isoformat()}.db"
        tmp = folder / f".{out.name}.tmp"
        self.store.backup_to(tmp)
        tmp.replace(out)
        removed = 0
        for f in folder.glob("talio-interface-*.db"):
            try:
                day = datetime.strptime(f.stem.replace("talio-interface-", ""), "%Y-%m-%d").date()
            except ValueError:
                continue
            if (today - day).days > keep:
                f.unlink()
                removed += 1
        files = self.backup_attendance_files({(today - timedelta(days=i)).isoformat() for i in range(2)}) \
            if self.cfg.backup_attendance else 0
        msg = f"database copied to {out}"
        if removed:
            msg += f"; {removed} copies older than {keep} days removed"
        if files:
            msg += f"; attendance files for today and yesterday refreshed"
        return msg

    def job_update_app(self) -> str:
        from . import updater
        info = updater.check()
        if info.get("error"):
            return info["error"]
        if not info["newer"]:
            return f"up to date (version {info['current']})"
        if not self.cfg.jobs["update_app"].options.get("auto_install", True):
            return f"version {info['latest']} is available: Schedule & settings → App version → Update now"
        if not info["can_install"]:
            return f"version {info['latest']} is available, but can't install by itself: {info['reason']}"
        if not self.quit_fn:
            return f"version {info['latest']} is available: open the Talio Time app to install it"
        if self.store.waiting_count():
            self.job_upload_attendance()                   # send waiting scans first
        return updater.install(info, self.cfg.data_dir, self.quit_fn)

    def job_delete_device_attendance(self) -> str:
        return self._per_device(CLEAR_ATTENDANCE, self.safe_clear_attendance)

    # ---- one-off device actions from the console ------------------------
    def device_action(self, device_id: str, action: str, user_id: str = "") -> str:
        d = self.cfg.device(device_id)
        with self.lock:
            if action == "info":
                with self.make_driver(d) as dr:   # read-only: shows the serial even when it is the wrong scanner
                    info = dr.info()
                info["capabilities"] = sorted(dr.capabilities)
                self.store.update_device_state(d.id, info=info, online=1, last_ok_utc=now_utc())
                return "ok"
            if action == "download":
                return f"{self.download_device(d)} new scans"
            if action == "sync_time":
                with self.connect(d) as dr:
                    dr.set_time(datetime.now(dr.tz))
                return "device time set from this computer"
            if action == "read_users":
                return f"{len(self.refresh_device_users(d))} users on the scanner"
            if action == "upload_employees":
                return self.job_upload_employees(device_id)
            if action == "restore_templates":
                return self.job_restore_templates(device_id)
            if action == "clear_attendance":
                return self.safe_clear_attendance(d)
            with self.connect(d) as dr:
                if action == "restart":
                    dr.restart()
                    return "restarting"
                if action == "clear_templates":
                    dr.clear_templates()
                    return "fingerprints cleared"
                if action == "clear_admins":
                    dr.clear_admins()
                    return "administrators changed to normal users"
                if action == "clear_users":
                    dr.clear_users()
                    self.store.replace_device_users(d.id, [])
                    return "all users removed"
                if action == "delete_user":
                    if not user_id:
                        raise ValueError("user_id is required")
                    dr.delete_user(user_id)
                    return f"user {user_id} removed"
            raise ValueError(f"Unknown action {action}")
