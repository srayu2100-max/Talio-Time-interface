"""A pretend scanner for trying the software without hardware (brand: demo)."""
from __future__ import annotations

import random
from datetime import datetime, timedelta
from typing import Optional

from ..models import DeviceUser, Punch, Template
from .base import (ATTENDANCE, CLEAR_ATTENDANCE, CLEAR_USERS, INFO, RESTART, SET_TIME, TEMPLATES, USERS,
                   Driver)

_STATE: dict = {}   # per device id, kept for the life of the process


class DemoDriver(Driver):
    brand = "demo"
    capabilities = frozenset({ATTENDANCE, SET_TIME, INFO, USERS, TEMPLATES, CLEAR_ATTENDANCE, CLEAR_USERS, RESTART})

    def __init__(self, dev):
        super().__init__(dev)
        st = _STATE.setdefault(dev.id, {"users": {}, "punches": [], "templates": [], "seed": 0})
        if not st["users"]:
            for i, no in enumerate(dev.options.get("demo_users") or ["1001", "1002", "1003"]):
                st["users"][str(no)] = DeviceUser(user_id=str(no), name=f"Demo {no}", uid=i + 1)
        self.st = st

    def fetch_attendance(self, since: Optional[datetime]) -> list[Punch]:
        now = datetime.now(self.tz).replace(microsecond=0)
        rnd = random.Random(self.st["seed"])
        self.st["seed"] += 1
        for _ in range(rnd.randint(1, 3)):
            uid = rnd.choice(sorted(self.st["users"]) or ["1001"])
            self.st["punches"].append(Punch(self.dev.id, uid, now - timedelta(seconds=rnd.randint(0, 240)),
                                            None, "fingerprint"))
        return [p for p in self.st["punches"] if not since or p.at >= since]

    def clear_attendance(self):
        self.st["punches"].clear()

    def set_time(self, now):
        pass

    def info(self):
        return {**super().info(), "device_name": self.dev.name, "firmware": "demo", "serial_number": "DEMO",
                "device_time": datetime.now(self.tz).isoformat(), "time_diff_seconds": 0,
                "users": len(self.st["users"]), "fingerprints": len(self.st["templates"]),
                "records": len(self.st["punches"])}

    def restart(self):
        pass

    def serial(self):
        return self.dev.options.get("demo_serial") or f"DEMO-{self.dev.id}"

    def list_users(self):
        counts = {}
        for t in self.st["templates"]:
            counts[t.user_id] = counts.get(t.user_id, 0) + 1
        return [DeviceUser(u.user_id, u.name, u.privilege, u.card, counts.get(u.user_id, 0), False, u.uid)
                for u in self.st["users"].values()]

    def set_user(self, user):
        self.st["users"][user.user_id] = DeviceUser(user.user_id, user.name, user.privilege, user.card)

    def delete_user(self, user_id):
        self.st["users"].pop(user_id, None)
        self.st["templates"] = [t for t in self.st["templates"] if t.user_id != user_id]

    def get_templates(self):
        return list(self.st["templates"])

    def save_templates(self, user, templates):
        keep = {(t.user_id, t.kind, t.index) for t in templates}
        self.st["templates"] = [t for t in self.st["templates"] if (t.user_id, t.kind, t.index) not in keep]
        self.st["templates"] += [Template(user.user_id, t.kind, t.index, t.data, t.valid) for t in templates]

    def clear_templates(self):
        self.st["templates"].clear()
