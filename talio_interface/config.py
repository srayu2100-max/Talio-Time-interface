"""Load and validate config.yaml."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

import yaml

BRANDS = ("zkteco", "hikvision", "suprema", "anviz", "demo")
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

# Every job the scheduler knows, with its label and default schedule.
JOB_DEFAULTS: dict[str, dict[str, Any]] = {
    "download_attendance": {"label": "Attendance: scanner → computer", "enabled": True, "every_minutes": 5},
    "upload_attendance": {"label": "Attendance: computer → cloud", "enabled": True,
                          "at": ["06:10", "09:10", "11:10", "15:10", "18:10", "23:10"], "after_download": True},
    "download_employees": {"label": "Employees from cloud", "enabled": True, "every_minutes": 5,
                           "send_to_scanners": True},
    "upload_employees": {"label": "Employees → scanners", "enabled": True, "at": ["02:05"],
                         "add": True, "update": True, "remove_left": False},
    "upload_device_users": {"label": "Scanner user list → cloud", "enabled": True, "at": ["02:15"]},
    "backup_templates": {"label": "Fingerprints & faces → cloud", "enabled": True, "at": ["02:30"]},
    "restore_templates": {"label": "Fingerprints & faces from cloud → scanners", "enabled": False, "at": ["03:00"]},
    "time_sync": {"label": "Time sync", "enabled": True, "at": ["23:00"]},
    "export_attendance": {"label": "Export attendance file", "enabled": False, "at": ["23:30"],
                          "folder": "./export", "filename": "TA_%d%m%y.csv", "days_back": 1},
    "delete_device_attendance": {"label": "Delete attendance on scanners", "enabled": False, "at": ["04:00"]},
    "backup_database": {"label": "Database backup → backup folder", "enabled": True, "at": ["01:30"],
                        "keep_days": 30},
    "update_app": {"label": "App update (new version from GitHub)", "enabled": True, "at": ["03:40"],
                   "auto_install": True},
}


class ConfigError(ValueError):
    pass


@dataclass
class DeviceConfig:
    id: str
    name: str
    brand: str
    host: str = ""
    port: int = 0
    hotel_id: Optional[int] = None
    timezone: str = ""
    username: str = ""
    password: str = ""
    comm_key: int = 0
    device_number: int = 1          # Anviz device code
    enabled: bool = True
    hotel_confirmed: bool = True    # False = scans are held on this computer until the hotel is confirmed
    serial: str = ""                # scanner serial locked at setup; a different scanner at this IP is refused
    shared_hotel_ids: list = field(default_factory=list)   # cluster: other hotels whose staff also use it

    @property
    def hotel_ids(self) -> list:
        return ([self.hotel_id] if self.hotel_id is not None else []) + [h for h in self.shared_hotel_ids
                                                                        if h != self.hotel_id]
    options: dict = field(default_factory=dict)

    @property
    def address(self) -> str:
        return f"{self.host}:{self.port}" if self.host else ""


@dataclass
class JobConfig:
    name: str
    label: str
    enabled: bool
    every_minutes: Optional[int] = None
    at: list = field(default_factory=list)
    days: list = field(default_factory=lambda: list(DAYS))
    options: dict = field(default_factory=dict)

    def describe(self) -> str:
        if not self.enabled:
            return "Off"
        when = f"Every {self.every_minutes} min" if self.every_minutes else ", ".join(self.at)
        days = "all days" if len(self.days) == 7 else ", ".join(d.title() for d in self.days)
        return f"{when} · {days}"


@dataclass
class AppConfig:
    path: Path
    site_name: str
    hotel_id: Optional[int]
    timezone: str
    supabase_url: str
    supabase_key: str
    data_dir: Path
    console_host: str
    console_port: int
    console_password: str
    direction: str              # 'auto' | 'device'
    double_scan_seconds: int
    first_sync_days: int
    devices: list
    jobs: dict
    notify: dict
    backup_folder: Path = None          # attendance files and database copies
    backup_attendance: bool = True      # write Backup/YYYY/MM/TA_YYYY-MM-DD.csv after each download
    backup_logs: bool = True            # Backup/Logs: upload log (each scan sent) and activity log

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def device(self, device_id: str) -> DeviceConfig:
        for d in self.devices:
            if d.id == device_id:
                return d
        raise KeyError(f"No device with id '{device_id}'")


DEFAULT_PORTS = {"zkteco": 4370, "hikvision": 80, "suprema": 443, "anviz": 5010, "demo": 0}


def _int(v, name, lo=None, hi=None):
    try:
        v = int(v)
    except (TypeError, ValueError):
        raise ConfigError(f"{name} must be a whole number")
    if (lo is not None and v < lo) or (hi is not None and v > hi):
        raise ConfigError(f"{name} must be between {lo} and {hi}")
    return v


def parse(raw: dict, path: Path) -> AppConfig:
    if not isinstance(raw, dict):
        raise ConfigError("config must be a YAML mapping")
    tzname = raw.get("timezone") or "Asia/Bangkok"
    try:
        ZoneInfo(tzname)
    except Exception:
        raise ConfigError(f"Unknown timezone '{tzname}'")

    sb = raw.get("supabase") or {}
    url = os.environ.get("TALIO_SUPABASE_URL") or sb.get("url") or ""
    key = os.environ.get("TALIO_SUPABASE_KEY") or sb.get("key") or ""
    if url and not url.startswith("https://"):
        raise ConfigError("supabase.url must start with https://")

    con = raw.get("console") or {}
    att = raw.get("attendance") or {}
    direction = att.get("direction", "auto")
    if direction not in ("auto", "device"):
        raise ConfigError("attendance.direction must be 'auto' or 'device'")

    devices, seen = [], set()
    for i, d in enumerate(raw.get("devices") or []):
        where = f"devices[{i}]"
        if not isinstance(d, dict) or not d.get("id"):
            raise ConfigError(f"{where}: id is required")
        did = str(d["id"])
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,40}", did):
            raise ConfigError(f"{where}: id may use letters, digits, - _ . only")
        if did in seen:
            raise ConfigError(f"{where}: duplicate id '{did}'")
        seen.add(did)
        brand = str(d.get("brand", "")).lower()
        if brand not in BRANDS:
            raise ConfigError(f"{where}: brand must be one of {', '.join(BRANDS)}")
        if brand != "demo" and not d.get("host"):
            raise ConfigError(f"{where}: host (IP address) is required")
        dtz = d.get("timezone") or tzname
        try:
            ZoneInfo(dtz)
        except Exception:
            raise ConfigError(f"{where}: unknown timezone '{dtz}'")
        known = {"id", "name", "brand", "host", "port", "hotel_id", "timezone", "username", "password",
                 "comm_key", "device_number", "enabled", "hotel_confirmed", "serial", "shared_hotel_ids"}
        hotel = d.get("hotel_id", raw.get("hotel_id"))
        devices.append(DeviceConfig(
            id=did, name=str(d.get("name") or did), brand=brand, host=str(d.get("host") or ""),
            port=_int(d.get("port") or DEFAULT_PORTS[brand], f"{where}.port", 0, 65535),
            hotel_id=_int(hotel, f"{where}.hotel_id") if hotel is not None else None,
            timezone=dtz, username=str(d.get("username") or ""), password=str(d.get("password") or ""),
            comm_key=_int(d.get("comm_key") or 0, f"{where}.comm_key", 0),
            device_number=_int(d.get("device_number") or 1, f"{where}.device_number", 0),
            enabled=bool(d.get("enabled", True)), hotel_confirmed=bool(d.get("hotel_confirmed", True)),
            serial=str(d.get("serial") or ""),
            shared_hotel_ids=[_int(h, f"{where}.shared_hotel_ids") for h in (d.get("shared_hotel_ids") or [])],
            options={k: v for k, v in d.items() if k not in known}))

    jobs = {}
    rawjobs = raw.get("jobs") or {}
    for name in rawjobs:
        if name not in JOB_DEFAULTS:
            raise ConfigError(f"jobs.{name}: unknown job (known: {', '.join(JOB_DEFAULTS)})")
    old = rawjobs.get("download_employees") or {}
    if [str(t) for t in (old.get("at") or [])] == ["02:00"] and "every_minutes" not in old:
        # the old default was once a night at 02:00: staff now come every 5 minutes (choose any other time to keep daily)
        rawjobs = {**rawjobs, "download_employees": {k: v for k, v in old.items() if k != "at"}}
    for name, defaults in JOB_DEFAULTS.items():
        j = {**defaults, **(rawjobs.get(name) or {})}
        if "at" in (rawjobs.get(name) or {}) and "every_minutes" not in (rawjobs.get(name) or {}):
            j.pop("every_minutes", None)
        if "every_minutes" in (rawjobs.get(name) or {}) and "at" not in (rawjobs.get(name) or {}):
            j.pop("at", None)
        every = j.get("every_minutes")
        at = j.get("at") or []
        if every:
            every = _int(every, f"jobs.{name}.every_minutes", 1, 1440)
            at = []
        else:
            every = None
            at = [str(t) for t in at]
            for t in at:
                if not TIME_RE.match(t):
                    raise ConfigError(f"jobs.{name}.at: '{t}' is not a HH:MM time")
            if j.get("enabled") and not at:
                raise ConfigError(f"jobs.{name}: set every_minutes or at times")
        days = [str(x).lower()[:3] for x in (j.get("days") or DAYS)]
        for x in days:
            if x not in DAYS:
                raise ConfigError(f"jobs.{name}.days: '{x}' is not a day (mon..sun)")
        opts = {k: v for k, v in j.items() if k not in ("label", "enabled", "every_minutes", "at", "days")}
        jobs[name] = JobConfig(name=name, label=defaults["label"], enabled=bool(j.get("enabled")),
                               every_minutes=every, at=sorted(set(at)), days=days, options=opts)

    data_dir = Path(os.path.expanduser(str(raw.get("data_dir") or "./data")))
    if not data_dir.is_absolute():
        data_dir = (path.parent / data_dir).resolve()

    return AppConfig(
        path=path, site_name=str(raw.get("site_name") or ""), timezone=tzname,
        hotel_id=_int(raw["hotel_id"], "hotel_id") if raw.get("hotel_id") is not None else None,
        supabase_url=url.rstrip("/"), supabase_key=key, data_dir=data_dir,
        console_host=str(con.get("host") or "127.0.0.1"),
        console_port=_int(con.get("port") or 8765, "console.port", 1, 65535),
        console_password=os.environ.get("TALIO_CONSOLE_PASSWORD") or str(con.get("password") or ""),
        direction=direction,
        double_scan_seconds=_int(att.get("double_scan_seconds", 60), "attendance.double_scan_seconds", 0, 3600),
        first_sync_days=_int(att.get("first_sync_days", 7), "attendance.first_sync_days", 0, 3650),
        devices=devices, jobs=jobs, notify=raw.get("notify") or {},
        backup_folder=_backup_folder(raw.get("backup") or {}, data_dir),
        backup_attendance=bool((raw.get("backup") or {}).get("attendance_files", True)),
        backup_logs=bool((raw.get("backup") or {}).get("logs", True)))


def default_backup_folder(data_dir: Path) -> Path:
    docs = Path.home() / "Documents"
    if not docs.is_dir():
        return data_dir / "backup"
    old = docs / "Talio Time Backup"           # made before the app was renamed Chrono: keep using it
    return old if old.is_dir() else docs / "Chrono Backup"


def _backup_folder(b: dict, data_dir: Path) -> Path:
    f = str(b.get("folder") or "").strip()
    if not f:
        return default_backup_folder(data_dir)
    p = Path(os.path.expanduser(f))
    return p if p.is_absolute() else (data_dir / p)


def load(path: str | Path) -> AppConfig:
    path = Path(path).resolve()
    if not path.exists():
        raise ConfigError(f"Config file not found: {path}. Copy config.example.yaml to config.yaml first.")
    return parse(yaml.safe_load(path.read_text(encoding="utf-8")) or {}, path)


def check_text(text: str, path: Path) -> AppConfig:
    """Validate YAML text without saving it."""
    try:
        raw = yaml.safe_load(text) or {}
    except yaml.YAMLError as e:
        raise ConfigError(f"YAML error: {e}")
    return parse(raw, path)
