"""Plain data types shared by drivers, the local store and the cloud client."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional


def utc_iso(dt: datetime) -> str:
    """Timezone-aware datetime -> canonical UTC ISO string (second precision)."""
    if dt.tzinfo is None:
        raise ValueError("datetime must be timezone-aware")
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat()


@dataclass
class Punch:
    """One scan on a device."""
    device_id: str
    user_id: str            # user ID on the scanner (= employee number in Talio)
    at: datetime            # timezone-aware
    direction: Optional[str] = None   # 'in' | 'out' | None (let Talio decide)
    verify: Optional[str] = None      # 'fingerprint' | 'face' | 'card' | 'password' | raw code
    raw: dict = field(default_factory=dict)

    @property
    def key(self) -> tuple:
        return (self.device_id, self.user_id, utc_iso(self.at))


@dataclass
class DeviceUser:
    user_id: str
    name: str = ""
    privilege: int = 0          # 0 = normal user, 14 = admin (ZKTeco)
    card: str = ""
    fingerprints: int = 0
    has_face: bool = False
    uid: Optional[int] = None   # device-internal slot (ZKTeco)


@dataclass
class Template:
    """A biometric template (fingerprint or face) belonging to a device user."""
    user_id: str
    kind: str                   # 'finger' | 'face'
    index: int                  # finger index 0-9, or 0 for face
    data: bytes
    valid: int = 1


@dataclass
class Employee:
    """An employee as downloaded from Talio."""
    id: str
    employee_no: str
    full_name: str
    hotel_id: Optional[int] = None
    position: str = ""
    department: str = ""
    active: bool = True
    left_on: Optional[str] = None
