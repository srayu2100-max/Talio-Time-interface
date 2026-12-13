"""Suprema scanners, read through a BioStar 2 server's REST API (events/search)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

import requests

from ..models import Punch
from .base import ATTENDANCE, INFO, Driver

# BioStar 2 event codes for a successful verify (0x1000-0x10FF) or identify (0x1300-0x13FF).
DEFAULT_CODE_RANGES = [(0x1000, 0x10FF), (0x1300, 0x13FF)]


def _z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class SupremaDriver(Driver):
    """One config entry = one BioStar 2 server. Use options.device_ids to limit to some devices."""
    brand = "suprema"
    capabilities = frozenset({ATTENDANCE, INFO})

    def __init__(self, dev):
        super().__init__(dev)
        o = dev.options
        self.base = f"https://{dev.host}:{dev.port or 443}"
        self.s = requests.Session()
        self.s.verify = bool(o.get("verify_tls", False))
        self.timeout = int(o.get("timeout", 30))
        self.device_ids = {str(x) for x in (o.get("device_ids") or [])}
        self.tna = {str(k): v for k, v in (o.get("tna_keys") or {"1": "in", "2": "out"}).items()}

    def connect(self):
        r = self.s.post(self.base + "/api/login", timeout=self.timeout,
                        json={"User": {"login_id": self.dev.username, "password": self.dev.password}})
        if r.status_code >= 400:
            raise RuntimeError(f"BioStar login failed ({r.status_code})")
        self.s.headers["bs-session-id"] = r.headers.get("bs-session-id", "")

    def close(self):
        self.s.close()

    @staticmethod
    def _ok(code) -> bool:
        try:
            c = int(code)
        except (TypeError, ValueError):
            return False
        return any(lo <= c <= hi for lo, hi in DEFAULT_CODE_RANGES)

    def fetch_attendance(self, since: Optional[datetime]) -> list[Punch]:
        start = since or datetime.now(timezone.utc) - timedelta(days=1)
        end = datetime.now(timezone.utc) + timedelta(minutes=5)
        out, limit = [], 200
        while True:
            q = {"Query": {"limit": limit, "conditions": [{"column": "datetime", "operator": 3,
                                                            "values": [_z(start), _z(end)]}],
                           "orders": [{"column": "datetime", "descending": False}]}}
            r = self.s.post(self.base + "/api/events/search", json=q, timeout=self.timeout)
            r.raise_for_status()
            rows = (r.json().get("EventCollection") or {}).get("rows") or []
            for e in rows:
                uid = str(((e.get("user_id") or {}).get("user_id")) or "").strip()
                dev = str((e.get("device_id") or {}).get("id") or "")
                code = (e.get("event_type_id") or {}).get("code")
                if not uid or not self._ok(code) or (self.device_ids and dev not in self.device_ids):
                    continue
                at = datetime.fromisoformat(e["datetime"].replace("Z", "+00:00")).astimezone(self.tz)
                out.append(Punch(device_id=self.dev.id, user_id=uid, at=at,
                                 direction=self.tna.get(str(e.get("tna_key") or "")), verify=str(code),
                                 raw={"biostar_device": dev, "event": code}))
            if len(rows) < limit:
                break
            last = datetime.fromisoformat(rows[-1]["datetime"].replace("Z", "+00:00"))
            if last <= start:   # a full page within one second; stop rather than loop
                break
            start = last        # overlap is fine: duplicates are dropped by the store
        return out
