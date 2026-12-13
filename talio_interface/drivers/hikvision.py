"""Hikvision access-control / attendance terminals over ISAPI (HTTP with digest login)."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Optional

import requests
from requests.auth import HTTPDigestAuth

from ..models import DeviceUser, Punch
from .base import ATTENDANCE, CLEAR_USERS, INFO, SET_TIME, USERS, Driver

STATUS_DIRECTION = {"checkIn": "in", "checkOut": "out", "breakOut": "out", "breakIn": "in",
                    "overtimeIn": "in", "overtimeOut": "out"}


def posix_tz(offset: timedelta) -> str:
    """UTC+07:00 -> 'CST-7:00:00' (POSIX sign is reversed), the form Hikvision expects."""
    mins = int(offset.total_seconds() // 60)
    sign = "-" if mins >= 0 else "+"
    mins = abs(mins)
    return f"CST{sign}{mins // 60}:{mins % 60:02d}:00"


class HikvisionDriver(Driver):
    brand = "hikvision"
    capabilities = frozenset({ATTENDANCE, SET_TIME, INFO, USERS, CLEAR_USERS})

    def __init__(self, dev):
        super().__init__(dev)
        o = dev.options
        scheme = o.get("scheme", "https" if dev.port == 443 else "http")
        self.base = f"{scheme}://{dev.host}:{dev.port or 80}"
        self.s = requests.Session()
        self.s.auth = HTTPDigestAuth(dev.username or "admin", dev.password)
        self.s.verify = bool(o.get("verify_tls", False))
        self.timeout = int(o.get("timeout", 20))
        self.page = int(o.get("max_results", 30))

    def close(self):
        self.s.close()

    def _call(self, method: str, path: str, **kw) -> dict:
        r = self.s.request(method, self.base + path, timeout=self.timeout, **kw)
        if r.status_code == 401:
            raise RuntimeError("Hikvision login failed: check username and password")
        r.raise_for_status()
        return r.json() if "json" in r.headers.get("Content-Type", "") or r.text.startswith("{") else {}

    # ---- attendance ----------------------------------------------------
    def fetch_attendance(self, since: Optional[datetime]) -> list[Punch]:
        now = datetime.now(self.tz)
        start = (since or now - timedelta(days=1)).astimezone(self.tz)
        end = now + timedelta(minutes=5)
        sid, pos, out = uuid.uuid4().hex[:16], 0, []
        while True:
            body = {"AcsEventCond": {"searchID": sid, "searchResultPosition": pos, "maxResults": self.page,
                                     "major": 5, "minor": 0,
                                     "startTime": start.isoformat(timespec="seconds"),
                                     "endTime": end.isoformat(timespec="seconds")}}
            data = self._call("POST", "/ISAPI/AccessControl/AcsEvent?format=json", json=body).get("AcsEvent", {})
            items = data.get("InfoList") or []
            for it in items:
                emp = str(it.get("employeeNoString") or it.get("employeeNo") or "").strip()
                if not emp or not it.get("time"):
                    continue
                at = self.localize(datetime.fromisoformat(it["time"]))
                out.append(Punch(device_id=self.dev.id, user_id=emp, at=at,
                                 direction=STATUS_DIRECTION.get(it.get("attendanceStatus")),
                                 verify=it.get("currentVerifyMode"),
                                 raw={k: it.get(k) for k in ("major", "minor", "serialNo", "attendanceStatus")}))
            pos += len(items)
            if not items or data.get("responseStatusStrg") != "MORE":
                break
        return out

    def set_time(self, now: datetime):
        local = now.astimezone(self.tz)
        xml = (f"<Time><timeMode>manual</timeMode><localTime>{local.strftime('%Y-%m-%dT%H:%M:%S')}</localTime>"
               f"<timeZone>{posix_tz(local.utcoffset())}</timeZone></Time>")
        r = self.s.put(self.base + "/ISAPI/System/time", data=xml.encode(), timeout=self.timeout,
                       headers={"Content-Type": "application/xml"})
        r.raise_for_status()

    def info(self) -> dict:
        d = super().info()
        try:
            r = self.s.get(self.base + "/ISAPI/System/deviceInfo", timeout=self.timeout)
            r.raise_for_status()
            import xml.etree.ElementTree as ET
            root = ET.fromstring(r.content)
            val = {el.tag.split('}')[-1]: (el.text or "") for el in root}
            d.update(device_name=val.get("deviceName"), serial_number=val.get("serialNumber"),
                     mac=val.get("macAddress"), firmware=val.get("firmwareVersion"), platform=val.get("model"))
        except Exception as e:
            d["error"] = str(e)
        return d

    def serial(self):
        return self.info().get("serial_number") or None

    # ---- users ---------------------------------------------------------
    def list_users(self) -> list[DeviceUser]:
        sid, pos, out = uuid.uuid4().hex[:16], 0, []
        while True:
            body = {"UserInfoSearchCond": {"searchID": sid, "searchResultPosition": pos, "maxResults": self.page}}
            data = self._call("POST", "/ISAPI/AccessControl/UserInfo/Search?format=json", json=body)
            data = data.get("UserInfoSearch", {})
            items = data.get("UserInfo") or []
            for u in items:
                out.append(DeviceUser(user_id=str(u.get("employeeNo")), name=u.get("name") or "",
                                      privilege=1 if u.get("userType") == "admin" else 0,
                                      fingerprints=int(u.get("numOfFP") or 0), has_face=bool(u.get("numOfFace"))))
            pos += len(items)
            if not items or data.get("responseStatusStrg") != "MORE":
                break
        return out

    def set_user(self, user: DeviceUser):
        body = {"UserInfo": {"employeeNo": user.user_id, "name": user.name[:32], "userType": "admin" if user.privilege else "normal",
                             "Valid": {"enable": True, "beginTime": "2020-01-01T00:00:00",
                                       "endTime": "2037-12-31T23:59:59"}}}
        self._call("PUT", "/ISAPI/AccessControl/UserInfo/SetUp?format=json", json=body)

    def delete_user(self, user_id: str):
        body = {"UserInfoDetail": {"mode": "byEmployeeNo", "EmployeeNoList": [{"employeeNo": user_id}]}}
        self._call("PUT", "/ISAPI/AccessControl/UserInfoDetail/Delete?format=json", json=body)
