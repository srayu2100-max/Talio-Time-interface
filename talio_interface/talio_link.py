"""Talio Time → Talio Support: tickets to Talio's developers (owner, 24 Dec 2026: "Talio Support opens ticket to
Developers"). The same DEV-YYMMDD-XXXX tickets as Talio › Talio Support, listed in its "All tickets", e-mailed to
support@talio.io and answered there (supabase/migrations/20261224060000_talio_support_tickets.sql). Each install's
tickets are kept under its own Talio install number, the same number the Licensing Portal lists (talio_licence).
The licence itself is talio_licence.py (Settings › Licence).
"""
from __future__ import annotations

import logging
import platform
import random
import socket
import string
import time
from datetime import datetime

from . import __version__, talio_licence

log = logging.getLogger(__name__)

PRODUCT = "time"
TOPICS = ["A bug or error", "Something is slow or won't load", "A report or number looks wrong",
          "A feature I'd like to see", "Account or access problem", "Scanner or fingerprint problem", "Something else"]
PRIORITIES = ["Low", "Medium", "High", "Urgent"]


def install_id() -> str:
    """The Talio install number of this computer (the one the Licensing Portal lists)."""
    return talio_licence.install_id(PRODUCT)


# ---- Talio Support tickets ---------------------------------------------------
def _hash4(s: str) -> str:
    """The 4 characters of Talio's ticket number (lib/tickets.ts hash4: FNV-1a, base 36)."""
    h = 2166136261
    for ch in s:
        h ^= ord(ch)
        h = (h * 16777619) & 0xFFFFFFFF
    digits, out = "0123456789abcdefghijklmnopqrstuvwxyz", ""
    while True:
        h, r = divmod(h, 36)
        out = digits[r] + out
        if h == 0:
            break
    return out.upper().rjust(4, "0")[-4:]


def new_ticket(tz) -> tuple[str, str]:
    """(id, ticket number) the way Talio Support makes them: DEV-YYMMDD-XXXX."""
    tid = "tt-" + _b36(int(time.time() * 1000)) + "".join(random.choices(string.ascii_lowercase + string.digits, k=4))
    return tid, f"DEV-{datetime.now(tz):%y%m%d}-{_hash4(tid)}"


def _b36(n: int) -> str:
    d, out = "0123456789abcdefghijklmnopqrstuvwxyz", ""
    while True:
        n, r = divmod(n, 36)
        out = d[r] + out
        if n == 0:
            return out


def diagnostics(engine, lic: dict) -> str:
    """What the developers need to see the problem. Never the secret key, passwords or staff details."""
    cfg, st = engine.cfg, engine.store
    out = [f"Talio Time {__version__}", f"Computer: {socket.gethostname()}  ·  {platform.platform()}",
           f"Python {platform.python_version()}  ·  install {lic.get('install')}",
           f"Licence: {lic.get('state')} {lic.get('id') or ''} · {lic.get('message') or ''}",
           f"Time zone: {cfg.timezone}  ·  site hotel: {cfg.hotel_id}", f"Database: {cfg.supabase_url or 'not set'}", "",
           "Scanners:"]
    for d in cfg.devices:
        s = st.device_state(d.id) or {}
        out.append(f"  {d.name} [{d.id}] {d.brand} {d.host}:{d.port}  hotel {d.hotel_id}"
                   f"{' + ' + ','.join(map(str, d.shared_hotel_ids)) if d.shared_hotel_ids else ''}"
                   f"  confirmed={d.hotel_confirmed}  enabled={d.enabled}  online={s.get('online')}"
                   f"  last ok {s.get('last_ok_utc') or '-'}  last error {s.get('last_error') or '-'}")
    try:
        c = st.punch_counts(datetime.now(cfg.tz).date().isoformat())
        out += ["", "Scans today: " + ", ".join(f"{k} {v}" for k, v in c.items())]
    except Exception:
        pass
    out += ["", "Jobs:"]
    for name in cfg.jobs:
        j = st.job_state(name) or {}
        out.append(f"  {name}: {'on' if cfg.jobs[name].enabled else 'off'}  last {j.get('last_run_utc') or '-'}"
                   f"  ok={j.get('last_ok')}  {str(j.get('last_message') or '')[:160]}")
    out += ["", "Recent log:"]
    for r in reversed(st.recent_log(80)):
        out.append(f"  {r['ts_utc']}  {r['level']:5}  {r['message'][:300]}")
    text = "\n".join(out)
    if cfg.supabase_key:
        text = text.replace(cfg.supabase_key, "[secret key]")
    return text


def open_ticket(engine, cloud, lic: dict, *, topic, priority, where, message, contact="", with_diag=True,
                hotel_name="") -> dict:
    tid, tno = new_ticket(engine.cfg.tz)
    host = socket.gethostname()[:60]
    body = {"install": lic.get("install") or install_id(), "id": tid, "ticket": tno, "topic": topic if topic in TOPICS else "Something else",
            "priority": priority if priority in PRIORITIES else "Medium", "where": (where or "")[:100],
            "message": (message or "").strip()[:1000], "name": f"Talio Time · {host}", "username": "taliotime",
            "hotel": hotel_name, "version": __version__, "device": host, "contact": (contact or "")[:160],
            "diagnostics": diagnostics(engine, lic) if with_diag else ""}
    return cloud.ticket_open(body)
