"""Common driver interface. Each scanner brand implements what it can and lists it in `capabilities`."""
from __future__ import annotations

from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

from ..config import DeviceConfig
from ..models import DeviceUser, Punch, Template

# Capability names used by jobs and the console.
ATTENDANCE = "attendance"          # read attendance records
SET_TIME = "set_time"
INFO = "info"
USERS = "users"                    # list / add / update / delete users
TEMPLATES = "templates"            # read / write fingerprint templates
CLEAR_ATTENDANCE = "clear_attendance"
CLEAR_USERS = "clear_users"
RESTART = "restart"


class NotSupported(RuntimeError):
    pass


class Driver:
    brand = ""
    capabilities: frozenset = frozenset()

    def __init__(self, dev: DeviceConfig):
        self.dev = dev
        self.tz = ZoneInfo(dev.timezone)

    # lifecycle
    def connect(self):
        pass

    def close(self):
        pass

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, *exc):
        try:
            self.close()
        except Exception:
            pass

    def localize(self, naive: datetime) -> datetime:
        """Scanner clocks store local wall time without a zone."""
        return naive.replace(tzinfo=self.tz) if naive.tzinfo is None else naive

    def _need(self, cap: str):
        if cap not in self.capabilities:
            raise NotSupported(f"{self.brand} driver does not support {cap.replace('_', ' ')}")

    # operations (override what the brand supports)
    def fetch_attendance(self, since: Optional[datetime]) -> list[Punch]:
        self._need(ATTENDANCE)
        raise NotImplementedError

    def ack_attendance(self, punches: list[Punch]):
        """Called after punches are safely in the local store (Anviz clears its 'new' flags here)."""

    def set_time(self, now: datetime):
        self._need(SET_TIME)
        raise NotImplementedError

    def info(self) -> dict:
        return {"brand": self.brand, "address": self.dev.address}

    def serial(self):
        """The scanner's serial number, or None if the brand can't report it."""
        return None

    def list_users(self) -> list[DeviceUser]:
        self._need(USERS)
        raise NotImplementedError

    def set_user(self, user: DeviceUser):
        self._need(USERS)
        raise NotImplementedError

    def delete_user(self, user_id: str):
        self._need(USERS)
        raise NotImplementedError

    def get_templates(self) -> list[Template]:
        self._need(TEMPLATES)
        raise NotImplementedError

    def save_templates(self, user: DeviceUser, templates: list[Template]):
        self._need(TEMPLATES)
        raise NotImplementedError

    def clear_attendance(self):
        self._need(CLEAR_ATTENDANCE)
        raise NotImplementedError

    def clear_templates(self):
        self._need(TEMPLATES)
        raise NotImplementedError

    def clear_admins(self):
        self._need(USERS)
        for u in self.list_users():
            if u.privilege:
                u.privilege = 0
                self.set_user(u)

    def clear_users(self):
        self._need(CLEAR_USERS)
        for u in self.list_users():
            self.delete_user(u.user_id)

    def restart(self):
        self._need(RESTART)
        raise NotImplementedError
