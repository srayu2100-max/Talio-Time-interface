"""ZKTeco scanners over the standard ZK protocol (TCP/UDP port 4370), using the pyzk library."""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from ..models import DeviceUser, Punch, Template
from .base import (ATTENDANCE, CLEAR_ATTENDANCE, CLEAR_USERS, INFO, RESTART, SET_TIME, TEMPLATES, USERS,
                   Driver)

# Attendance "punch" (state key) -> direction
PUNCH_DIRECTION = {0: "in", 1: "out", 2: "out", 3: "in", 4: "in", 5: "out"}
# Attendance "status" (verify type) -> how the person was verified
VERIFY = {0: "password", 1: "fingerprint", 2: "card", 3: "password", 4: "card", 15: "face"}
NAME_MAX_BYTES = 24


def fit_name(name: str, limit: int = NAME_MAX_BYTES) -> str:
    """Shorten a name so its UTF-8 form fits the scanner's name field, without cutting a character."""
    out = ""
    for ch in name.strip():
        if len((out + ch).encode("utf-8")) > limit:
            break
        out += ch
    return out


class ZKTecoDriver(Driver):
    brand = "zkteco"
    capabilities = frozenset({ATTENDANCE, SET_TIME, INFO, USERS, TEMPLATES, CLEAR_ATTENDANCE, CLEAR_USERS, RESTART})

    def __init__(self, dev):
        super().__init__(dev)
        self.conn = None
        self._users = None

    def connect(self):
        from zk import ZK  # pyzk
        o = self.dev.options
        zk = ZK(self.dev.host, port=self.dev.port or 4370, timeout=int(o.get("timeout", 20)),
                password=int(self.dev.comm_key or 0), force_udp=bool(o.get("force_udp", False)),
                ommit_ping=True, encoding=str(o.get("encoding", "UTF-8")))
        self.conn = zk.connect()

    def close(self):
        if self.conn:
            try:
                self.conn.enable_device()
            finally:
                self.conn.disconnect()
                self.conn = None

    # ---- attendance ----------------------------------------------------
    def fetch_attendance(self, since: Optional[datetime]) -> list[Punch]:
        out = []
        for a in self.conn.get_attendance() or []:
            at = self.localize(a.timestamp)
            if since and at < since:
                continue
            out.append(Punch(
                device_id=self.dev.id, user_id=str(a.user_id).strip(), at=at,
                direction=PUNCH_DIRECTION.get(a.punch), verify=VERIFY.get(a.status, str(a.status)),
                raw={"status": a.status, "punch": a.punch, "uid": a.uid}))
        return out

    def clear_attendance(self):
        self.conn.clear_attendance()

    def set_time(self, now: datetime):
        self.conn.set_time(now.astimezone(self.tz).replace(tzinfo=None))

    def info(self) -> dict:
        c, d = self.conn, super().info()
        for key, fn in (("firmware", "get_firmware_version"), ("serial_number", "get_serialnumber"),
                        ("platform", "get_platform"), ("mac", "get_mac"), ("device_name", "get_device_name")):
            try:
                d[key] = getattr(c, fn)()
            except Exception:
                d[key] = None
        try:
            dt = self.localize(c.get_time())
            d["device_time"] = dt.isoformat()
            d["time_diff_seconds"] = round((dt - datetime.now(self.tz)).total_seconds())
        except Exception:
            d["device_time"] = None
        try:
            c.read_sizes()
            d.update(users=c.users, fingerprints=c.fingers, records=c.records, faces=getattr(c, "faces", None))
        except Exception:
            pass
        return d

    def serial(self):
        try:
            return str(self.conn.get_serialnumber() or "").strip() or None
        except Exception:
            return None

    def restart(self):
        self.conn.restart()
        self.conn = None   # device drops the connection

    # ---- users ---------------------------------------------------------
    def _load_users(self):
        if self._users is None:
            self._users = {str(u.user_id): u for u in self.conn.get_users() or []}
        return self._users

    def list_users(self) -> list[DeviceUser]:
        counts = {}
        try:
            for f in self.conn.get_templates() or []:
                counts[f.uid] = counts.get(f.uid, 0) + 1
        except Exception:
            pass
        return [DeviceUser(user_id=uid, name=u.name or "", privilege=int(u.privilege or 0), card=str(u.card or ""),
                           fingerprints=counts.get(u.uid, 0), uid=u.uid)
                for uid, u in self._load_users().items()]

    def set_user(self, user: DeviceUser):
        users = self._load_users()
        cur = users.get(user.user_id)
        self.conn.disable_device()
        try:
            self.conn.set_user(uid=cur.uid if cur else None, name=fit_name(user.name),
                               privilege=int(user.privilege or 0),
                               password=cur.password if cur else "", group_id=cur.group_id if cur else "",
                               user_id=user.user_id, card=int(user.card) if str(user.card).isdigit() else
                               (cur.card if cur else 0))
        finally:
            self.conn.enable_device()
        self._users = None

    def delete_user(self, user_id: str):
        cur = self._load_users().get(user_id)
        if cur is None:
            return
        self.conn.delete_user(uid=cur.uid)
        self._users = None

    # ---- fingerprint templates ----------------------------------------
    def get_templates(self) -> list[Template]:
        by_uid = {u.uid: uid for uid, u in self._load_users().items()}
        out = []
        for f in self.conn.get_templates() or []:
            if f.uid in by_uid and f.template:
                out.append(Template(user_id=by_uid[f.uid], kind="finger", index=int(f.fid),
                                    data=bytes(f.template), valid=int(f.valid)))
        return out

    def save_templates(self, user: DeviceUser, templates: list[Template]):
        from zk.finger import Finger
        cur = self._load_users().get(user.user_id)
        if cur is None:
            raise RuntimeError(f"User {user.user_id} is not on the scanner; upload employees first")
        fingers = [Finger(cur.uid, t.index, t.valid, t.data) for t in templates if t.kind == "finger"]
        if fingers:
            self.conn.disable_device()
            try:
                self.conn.save_user_template(cur, fingers)
            finally:
                self.conn.enable_device()

    def clear_templates(self):
        self.conn.disable_device()
        try:
            for f in self.conn.get_templates() or []:
                self.conn.delete_user_template(uid=f.uid, temp_id=f.fid)
        finally:
            self.conn.enable_device()
