"""Local SQLite store. Scans are saved here first, so nothing is lost if the internet is down."""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional

from .models import DeviceUser, Employee, Punch, utc_iso

SCHEMA = """
CREATE TABLE IF NOT EXISTS punches (
  device_id TEXT NOT NULL, user_id TEXT NOT NULL, at_utc TEXT NOT NULL, at_local TEXT NOT NULL,
  direction TEXT, verify TEXT, raw TEXT, uploaded INTEGER NOT NULL DEFAULT 0, cloud_status TEXT,
  created_utc TEXT NOT NULL, PRIMARY KEY (device_id, user_id, at_utc));
CREATE INDEX IF NOT EXISTS punches_pending ON punches(uploaded);
CREATE INDEX IF NOT EXISTS punches_local ON punches(at_local);
CREATE TABLE IF NOT EXISTS device_state (
  device_id TEXT PRIMARY KEY, last_punch_utc TEXT, last_ok_utc TEXT, last_error TEXT, last_error_utc TEXT,
  online INTEGER, info TEXT, offline_alerted INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS employees (
  id TEXT PRIMARY KEY, employee_no TEXT, full_name TEXT, hotel_id INTEGER, position TEXT, department TEXT,
  active INTEGER, left_on TEXT);
CREATE TABLE IF NOT EXISTS device_users (
  device_id TEXT NOT NULL, user_id TEXT NOT NULL, name TEXT, privilege INTEGER, card TEXT,
  fingerprints INTEGER, has_face INTEGER, PRIMARY KEY (device_id, user_id));
CREATE TABLE IF NOT EXISTS templates_index (
  device_id TEXT NOT NULL, user_id TEXT NOT NULL, kind TEXT NOT NULL, idx INTEGER NOT NULL, size INTEGER,
  backed_up_utc TEXT, PRIMARY KEY (device_id, user_id, kind, idx));
CREATE TABLE IF NOT EXISTS job_state (
  name TEXT PRIMARY KEY, last_run_utc TEXT, last_ok INTEGER, last_message TEXT, last_seconds REAL);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts_utc TEXT NOT NULL, level TEXT NOT NULL, message TEXT NOT NULL);
"""


def now_utc() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._lock = threading.RLock()
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        cols = {r[1] for r in self._db.execute("PRAGMA table_info(punches)")}
        if "cloud_note" not in cols:              # v1.4.1: what Talio did with the scan (timesheet / why not)
            self._db.execute("ALTER TABLE punches ADD COLUMN cloud_note TEXT")

    def backup_to(self, path: Path):
        """A consistent copy of the whole database, safe while Talio Time is running."""
        dst = sqlite3.connect(str(path))
        try:
            with self._lock:
                self._db.backup(dst)
        finally:
            dst.close()

    def close(self):
        with self._lock:
            self._db.close()

    def _q(self, sql: str, args: Iterable = ()) -> list:
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, tuple(args)).fetchall()]

    def _x(self, sql: str, args: Iterable = ()) -> int:
        with self._lock:
            return self._db.execute(sql, tuple(args)).rowcount

    # ---- punches -------------------------------------------------------
    def add_punches(self, punches: list[Punch]) -> int:
        """Insert scans; duplicates are ignored. Returns how many were new."""
        new = 0
        with self._lock:
            self._db.execute("BEGIN")
            try:
                for p in punches:
                    cur = self._db.execute(
                        "INSERT OR IGNORE INTO punches(device_id,user_id,at_utc,at_local,direction,verify,raw,created_utc)"
                        " VALUES (?,?,?,?,?,?,?,?)",
                        (p.device_id, p.user_id, utc_iso(p.at), p.at.replace(microsecond=0).isoformat(),
                         p.direction, p.verify, json.dumps(p.raw, default=str), now_utc()))
                    new += cur.rowcount
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise
        return new

    def pending_punches(self, limit: int = 500, exclude_devices=()) -> list[dict]:
        ex = list(exclude_devices)
        cond = (" AND device_id NOT IN (" + ",".join("?" * len(ex)) + ")") if ex else ""
        return self._q(f"SELECT * FROM punches WHERE uploaded=0{cond} ORDER BY at_utc LIMIT ?", ex + [limit])

    def pending_count_for(self, device_id: str) -> int:
        return self._q("SELECT COUNT(*) n FROM punches WHERE uploaded=0 AND device_id=?", (device_id,))[0]["n"]

    def mark_uploaded(self, keys: list[tuple]):
        with self._lock:
            self._db.executemany(
                "UPDATE punches SET uploaded=1, cloud_status=COALESCE(cloud_status,'sent')"
                " WHERE device_id=? AND user_id=? AND at_utc=?", keys)

    def set_cloud_status(self, rows: list[tuple]):
        """rows: (status, device_id, user_id, at_utc) or (status, note, device_id, user_id, at_utc)"""
        with self._lock:
            self._db.executemany(
                "UPDATE punches SET cloud_status=? WHERE device_id=? AND user_id=? AND at_utc=?",
                [r for r in rows if len(r) == 4])
            self._db.executemany(
                "UPDATE punches SET cloud_status=?, cloud_note=? WHERE device_id=? AND user_id=? AND at_utc=?",
                [r for r in rows if len(r) == 5])

    def punches_needing_status(self, since_utc: str) -> list[dict]:
        return self._q("SELECT device_id,user_id,at_utc FROM punches WHERE uploaded=1 AND at_utc>=? "
                       "AND (cloud_status IS NULL OR cloud_status IN ('sent','new','unmatched','ambiguous') "
                       "OR (cloud_status='posted' AND cloud_note IS NULL))", (since_utc,))

    def has_punch(self, key: tuple) -> Optional[dict]:
        r = self._q("SELECT uploaded, cloud_status FROM punches WHERE device_id=? AND user_id=? AND at_utc=?", key)
        return r[0] if r else None

    def find_punches(self, date_from: str = "", date_to: str = "", q: str = "", status: str = "",
                     device_id: str = "", limit: int = 200, offset: int = 0) -> tuple[list[dict], int]:
        where, args = [], []
        if date_from:
            where.append("at_local >= ?"); args.append(date_from)
        if date_to:
            where.append("at_local < ?"); args.append(date_to + "T99")
        if device_id:
            where.append("device_id = ?"); args.append(device_id)
        if q:
            where.append("user_id LIKE ?"); args.append(f"%{q}%")
        if status == "waiting":
            where.append("uploaded = 0")
        elif status:
            where.append("cloud_status = ?"); args.append(status)
        w = (" WHERE " + " AND ".join(where)) if where else ""
        total = self._q(f"SELECT COUNT(*) n FROM punches{w}", args)[0]["n"]
        rows = self._q(f"SELECT * FROM punches{w} ORDER BY at_utc DESC LIMIT ? OFFSET ?", args + [limit, offset])
        return rows, total

    def punch_counts(self, date_local: str) -> dict:
        r = self._q("SELECT COUNT(*) total, SUM(uploaded=0) waiting, SUM(cloud_status='posted') posted,"
                    " SUM(cloud_status='unmatched') unmatched, SUM(cloud_status='duplicate') duplicate,"
                    " SUM(cloud_status='ambiguous') ambiguous"
                    " FROM punches WHERE substr(at_local,1,10)=?", (date_local,))[0]
        return {k: int(v or 0) for k, v in r.items()}

    def waiting_count(self) -> int:
        return self._q("SELECT COUNT(*) n FROM punches WHERE uploaded=0")[0]["n"]

    def punches_between_local(self, start: str, end: str) -> list[dict]:
        return self._q("SELECT * FROM punches WHERE at_local>=? AND at_local<? ORDER BY at_local", (start, end))

    # ---- devices -------------------------------------------------------
    def device_state(self, device_id: str) -> dict:
        r = self._q("SELECT * FROM device_state WHERE device_id=?", (device_id,))
        if not r:
            return {"device_id": device_id}
        d = r[0]
        d["info"] = json.loads(d["info"]) if d.get("info") else {}
        return d

    def update_device_state(self, device_id: str, **fields):
        if "info" in fields:
            fields["info"] = json.dumps(fields["info"], default=str)
        with self._lock:
            self._db.execute("INSERT OR IGNORE INTO device_state(device_id) VALUES (?)", (device_id,))
            for k, v in fields.items():
                if k not in ("last_punch_utc", "last_ok_utc", "last_error", "last_error_utc", "online", "info",
                             "offline_alerted"):
                    raise KeyError(k)
                self._db.execute(f"UPDATE device_state SET {k}=? WHERE device_id=?", (v, device_id))

    # ---- employees -----------------------------------------------------
    def replace_employees(self, employees: list[Employee]):
        with self._lock:
            self._db.execute("BEGIN")
            self._db.execute("DELETE FROM employees")
            self._db.executemany(
                "INSERT INTO employees VALUES (?,?,?,?,?,?,?,?)",
                [(e.id, e.employee_no, e.full_name, e.hotel_id, e.position, e.department, int(e.active), e.left_on)
                 for e in employees])
            self._db.execute("COMMIT")
        self.set_meta("employees_downloaded_utc", now_utc())

    def employees(self, hotel_id: Optional[int] = None) -> list[Employee]:
        rows = self._q("SELECT * FROM employees" + (" WHERE hotel_id=?" if hotel_id is not None else ""),
                       (hotel_id,) if hotel_id is not None else ())
        return [Employee(id=r["id"], employee_no=r["employee_no"] or "", full_name=r["full_name"] or "",
                         hotel_id=r["hotel_id"], position=r["position"] or "", department=r["department"] or "",
                         active=bool(r["active"]), left_on=r["left_on"]) for r in rows]

    def replace_device_users(self, device_id: str, users: list[DeviceUser]):
        with self._lock:
            self._db.execute("BEGIN")
            self._db.execute("DELETE FROM device_users WHERE device_id=?", (device_id,))
            self._db.executemany(
                "INSERT INTO device_users VALUES (?,?,?,?,?,?,?)",
                [(device_id, u.user_id, u.name, u.privilege, u.card, u.fingerprints, int(u.has_face)) for u in users])
            self._db.execute("COMMIT")

    def device_users(self, device_id: str) -> list[dict]:
        return self._q("SELECT * FROM device_users WHERE device_id=? ORDER BY user_id", (device_id,))

    def record_templates(self, device_id: str, rows: list[tuple]):
        """rows: (user_id, kind, idx, size)"""
        t = now_utc()
        with self._lock:
            self._db.execute("BEGIN")
            self._db.execute("DELETE FROM templates_index WHERE device_id=?", (device_id,))
            self._db.executemany("INSERT INTO templates_index VALUES (?,?,?,?,?,?)",
                                 [(device_id, u, k, i, s, t) for (u, k, i, s) in rows])
            self._db.execute("COMMIT")

    def templates(self, kind: str = "", q: str = "", device_id: str = "") -> list[dict]:
        where, args = [], []
        if kind:
            where.append("kind=?"); args.append(kind)
        if q:
            where.append("user_id LIKE ?"); args.append(f"%{q}%")
        if device_id:
            where.append("device_id=?"); args.append(device_id)
        w = (" WHERE " + " AND ".join(where)) if where else ""
        return self._q(f"SELECT * FROM templates_index{w} ORDER BY user_id, kind, idx LIMIT 2000", args)

    # ---- jobs, meta, log ----------------------------------------------
    def job_state(self, name: str) -> dict:
        r = self._q("SELECT * FROM job_state WHERE name=?", (name,))
        return r[0] if r else {"name": name}

    def set_job_state(self, name: str, ok: bool, message: str, seconds: float, at_utc: str):
        self._x("INSERT INTO job_state VALUES (?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET "
                "last_run_utc=excluded.last_run_utc, last_ok=excluded.last_ok, "
                "last_message=excluded.last_message, last_seconds=excluded.last_seconds",
                (name, at_utc, int(ok), message, seconds))

    def get_meta(self, key: str, default: str = "") -> str:
        r = self._q("SELECT value FROM meta WHERE key=?", (key,))
        return r[0]["value"] if r else default

    def set_meta(self, key: str, value: str):
        self._x("INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    def log(self, level: str, message: str):
        self._x("INSERT INTO log(ts_utc, level, message) VALUES (?,?,?)", (now_utc(), level, message))
        self._x("DELETE FROM log WHERE id < (SELECT MAX(id) - 5000 FROM log)")

    def recent_log(self, limit: int = 50) -> list[dict]:
        return self._q("SELECT * FROM log ORDER BY id DESC LIMIT ?", (limit,))
