"""Local web console (http://127.0.0.1:8765). Standard library only."""
from __future__ import annotations

import base64
import hmac
import json
import logging
import os
import shutil
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import yaml

from . import __version__
from . import config as cfgmod
from .config import ConfigError, JOB_DEFAULTS

log = logging.getLogger("talio.console")
DESTRUCTIVE = {"clear_attendance", "clear_templates", "clear_admins", "clear_users", "delete_user", "restart"}
ACTIONS = DESTRUCTIVE | {"info", "download", "sync_time", "upload_employees", "restore_templates", "read_users"}


class App:
    """Everything the HTTP handlers need."""

    _update = (0.0, None)

    def update_info(self, force: bool = False) -> dict:
        """Latest version on GitHub, checked at most every 30 minutes unless forced."""
        from . import __version__, updater
        at, info = self._update
        if force or not info or time.time() - at > 1800:
            try:
                info = updater.check()
            except Exception as e:
                info = {"current": __version__, "latest": None, "newer": False,
                        "error": f"Can't check for updates: {e}"}
            self._update = (time.time(), info)
        return info

    def __init__(self, engine, scheduler, desktop: bool = False, on_quit=None):
        self.engine = engine
        self.sched = scheduler
        self.desktop = desktop
        self.on_quit = on_quit
        self._ping = (None, None, "")
        self._hotels = (None, [])
        self.licence = None   # the Talio licence check (talio_licence.start), set by whoever runs the app; see start_licence

    # ---- Talio licence (owner, 23 Dec 2026: "make all the apps communicate with the licence control") ----
    # Talio Time reads time.lic from the Talio licence folder, checks it with Talio's public keys (no internet needed),
    # shows it under Settings › Licence and, when online, tells the Talio Licensing Portal once a day that it is installed
    # here. Nothing is locked (owner: "Issue and track only").
    def start_licence(self):
        import os
        from . import talio_licence
        if not os.environ.get("TALIO_NO_LICENCE"):
            self.licence = talio_licence.start("time", version=__version__, site=lambda: self.cfg.site_name)
        return self.licence

    def licence_state(self) -> dict:
        from . import talio_licence
        s = self.licence.status() if self.licence else talio_licence.current("time")
        l = s.get("licence") or {}
        return {"state": s.get("state"), "ok": s.get("ok"), "message": s.get("message"), "id": l.get("id"), "customer": l.get("customer"),
                "expires": l.get("expires"), "file": s.get("file"), "install": s.get("install"), "checkin": s.get("checkin")}

    def load_licence(self, text: str) -> dict:
        from . import talio_licence
        done = talio_licence.save_licence("time", str(text or "")[:8000])
        if done.get("saved") and self.licence:
            self.licence.recheck()
        if done.get("saved"):
            self.engine.note("info", "Licence loaded: " + done["message"])
        return {"ok": bool(done.get("saved")), "message": done["message"], "licence": self.licence_state()}

    @property
    def cfg(self):
        return self.engine.cfg

    def server_status(self) -> dict:
        t, ok, err = self._ping
        if t is None or time.monotonic() - t > 60:
            try:
                self.engine.cloud.ping()
                ok, err = True, ""
            except Exception as e:
                ok, err = False, str(e)
            self._ping = (time.monotonic(), ok, err)
        return {"ok": ok, "error": err, "url": self.cfg.supabase_url, "key_set": bool(self.cfg.supabase_key)}

    def status(self) -> dict:
        st, cfg = self.engine.store, self.cfg
        today = datetime.now(cfg.tz).date().isoformat()
        jobs = []
        for name, j in cfg.jobs.items():
            js = st.job_state(name)
            nxt = self.sched.next.get(name)
            jobs.append({"name": name, "label": j.label, "enabled": j.enabled, "when": j.describe(),
                         "every_minutes": j.every_minutes, "at": j.at, "days": j.days, "options": j.options,
                         "next": nxt.isoformat() if nxt else None, "last_run": js.get("last_run_utc"),
                         "last_ok": js.get("last_ok"), "last_message": js.get("last_message"),
                         "running": self.engine.running == name})
        rows, _ = st.find_punches(limit=8)
        return {"site": cfg.site_name, "version": __version__, "timezone": cfg.timezone,
                "paused": self.sched.paused, "running": self.engine.running, "server": self.server_status(),
                "today": st.punch_counts(today), "waiting": st.waiting_count(),
                "employees_downloaded": st.get_meta("employees_downloaded_utc"),
                "devices": self.devices(), "jobs": jobs, "recent": rows, "log": st.recent_log(40), "licence": self.licence_state()}

    def devices(self) -> list[dict]:
        out = []
        for d in self.cfg.devices:
            s = self.engine.store.device_state(d.id)
            out.append({"id": d.id, "name": d.name, "brand": d.brand, "address": d.address, "hotel_id": d.hotel_id,
                        "enabled": d.enabled, "host": d.host, "port": d.port, "comm_key": d.comm_key,
                        "username": d.username, "device_number": d.device_number,
                        "hotel_confirmed": d.hotel_confirmed, "serial": d.serial,
                        "shared_hotel_ids": [h for h in d.shared_hotel_ids if h != d.hotel_id], "online": s.get("online"), "last_ok": s.get("last_ok_utc"),
                        "last_error": s.get("last_error"), "last_punch": s.get("last_punch_utc"),
                        "info": s.get("info") or {},
                        "capabilities": sorted(self.engine.make_driver(d).capabilities)})
        return out

    # ---- config editing -------------------------------------------------
    def save_config_text(self, text: str):
        new = cfgmod.check_text(text, self.cfg.path)
        if self.cfg.path.exists():
            shutil.copyfile(self.cfg.path, self.cfg.path.with_suffix(".yaml.bak"))
        self.cfg.path.write_text(text, encoding="utf-8")
        self.engine.reload(new)
        self.sched.reset()

    def update_cloud(self, url: str, key: str) -> dict:
        """Save the Talio server URL / secret key into config.yaml and test the connection."""
        url = (url or "").strip().rstrip("/")
        key = (key or "").strip()
        if url and not url.startswith("https://"):
            raise ConfigError("The Supabase URL must start with https://")
        if key and (key.startswith("sb_publishable_") or len(key) < 20):
            raise ConfigError("That is not a secret key. Use the secret key (sb_secret_…) or the service_role key.")
        raw = yaml.safe_load(self.cfg.path.read_text(encoding="utf-8")) or {}
        sb = raw.get("supabase") or {}
        if url:
            sb["url"] = url
        if key:
            sb["key"] = key
        raw["supabase"] = sb
        self.save_config_text(yaml.safe_dump(raw, sort_keys=False, allow_unicode=True))
        self._ping = (None, None, "")
        self._hotels = (None, [])
        return self.server_status()

    # ---- form-based settings ---------------------------------------------
    def _raw(self) -> dict:
        return yaml.safe_load(self.cfg.path.read_text(encoding="utf-8")) or {}

    def _save_raw(self, raw: dict):
        self.save_config_text(yaml.safe_dump(raw, sort_keys=False, allow_unicode=True))

    def get_settings(self) -> dict:
        raw, c = self._raw(), self.cfg
        n = raw.get("notify") or {}
        em, ln = n.get("email") or {}, n.get("line") or {}
        login = {"supported": False, "enabled": False}
        if self.desktop:
            from . import desktop
            login = {"supported": desktop.login_supported(), "enabled": desktop.login_enabled()}
        return {
            "site_name": c.site_name, "timezone": c.timezone, "config_path": str(c.path),
            "hotel_id": c.hotel_id, "devices_count": len(c.devices), "key_set": bool(c.supabase_key),
            "hotel_code": next((h.get("code") for h in (self.hotels() if c.supabase_key and c.hotel_id is not None else [])
                                if h.get("id") == c.hotel_id), None),
            "hotel_name": next((h.get("name") for h in (self.hotels() if c.supabase_key and c.hotel_id is not None else [])
                                if h.get("id") == c.hotel_id), None),
            "attendance": {"direction": c.direction, "double_scan_seconds": c.double_scan_seconds,
                           "first_sync_days": c.first_sync_days},
            "export": {k: c.jobs["export_attendance"].options.get(k) for k in ("folder", "filename", "days_back")},
            "employees": {k: c.jobs["upload_employees"].options.get(k) for k in ("add", "update", "remove_left")},
            "notify": {"on": n.get("on") or ["job_failed", "device_offline"],
                       "email": {"enabled": bool(em.get("enabled")), "smtp_host": em.get("smtp_host", ""),
                                 "smtp_port": em.get("smtp_port", 587), "username": em.get("username", ""),
                                 "from": em.get("from", ""), "to": ", ".join(em.get("to") or []),
                                 "password_set": bool(em.get("password"))},
                       "line": {"enabled": bool(ln.get("enabled")), "to": ln.get("to", ""),
                                "token_set": bool(ln.get("channel_token"))}},
            "console": {"password_set": bool(c.console_password)},
            "backup": {"folder": str(c.backup_folder), "attendance_files": c.backup_attendance, "logs": c.backup_logs,
                       "database": c.jobs["backup_database"].enabled,
                       "keep_days": c.jobs["backup_database"].options.get("keep_days", 30)},
            "login": login, "desktop": self.desktop}

    def update_settings(self, b: dict):
        raw = self._raw()
        if "backup" in b:
            bk = raw.get("backup") or {}
            if "folder" in b["backup"]:
                folder = Path(os.path.expanduser(str(b["backup"]["folder"]).strip()))
                if not str(b["backup"]["folder"]).strip() or not folder.is_absolute():
                    raise ValueError("Choose a full folder path for the backups, for example "
                                     + str(Path.home() / "Documents" / "Talio Time Backup"))
                try:
                    folder.mkdir(parents=True, exist_ok=True)
                    (folder / ".talio-write-test").write_text("ok")
                    (folder / ".talio-write-test").unlink()
                except OSError as e:
                    raise ValueError(f"Talio Time can't write to {folder}: {e}")
                bk["folder"] = str(folder)
            if "attendance_files" in b["backup"]:
                bk["attendance_files"] = bool(b["backup"]["attendance_files"])
            if "logs" in b["backup"]:
                bk["logs"] = bool(b["backup"]["logs"])
            raw["backup"] = bk
            jobs = raw.get("jobs") or {}
            j = jobs.get("backup_database") or {}
            if "database" in b["backup"]:
                j["enabled"] = bool(b["backup"]["database"])
            if "keep_days" in b["backup"]:
                j["keep_days"] = max(1, min(3650, int(b["backup"]["keep_days"])))
            jobs["backup_database"] = j
            raw["jobs"] = jobs
        if "site_name" in b:
            raw["site_name"] = str(b["site_name"]).strip()
        if "timezone" in b:
            raw["timezone"] = str(b["timezone"]).strip()
        if "hotel_id" in b:
            raw["hotel_id"] = int(b["hotel_id"]) if str(b["hotel_id"]).strip() != "" else None
        if "attendance" in b:
            a = raw.get("attendance") or {}
            for k in ("direction", "double_scan_seconds", "first_sync_days"):
                if k in b["attendance"]:
                    a[k] = b["attendance"][k]
            raw["attendance"] = a
        jobs = raw.get("jobs") or {}
        for section, job, keys in (("export", "export_attendance", ("folder", "filename", "days_back")),
                                   ("employees", "upload_employees", ("add", "update", "remove_left"))):
            if section in b:
                j = jobs.get(job) or {}
                for k in keys:
                    if k in b[section]:
                        j[k] = b[section][k]
                jobs[job] = j
        raw["jobs"] = jobs
        if "notify" in b:
            n = raw.get("notify") or {}
            nb = b["notify"]
            if "on" in nb:
                n["on"] = [x for x in nb["on"] if x in ("job_failed", "device_offline", "unmatched")]
            em = n.get("email") or {}
            for k, v in (nb.get("email") or {}).items():
                if k == "to":
                    em["to"] = [x.strip() for x in str(v).replace(";", ",").split(",") if x.strip()]
                elif k == "password":
                    if v:
                        em["password"] = v
                elif k in ("enabled", "smtp_host", "smtp_port", "username", "from"):
                    em[k] = v
            ln = n.get("line") or {}
            for k, v in (nb.get("line") or {}).items():
                if k == "channel_token":
                    if v:
                        ln["channel_token"] = v
                elif k in ("enabled", "to"):
                    ln[k] = v
            n["email"], n["line"] = em, ln
            raw["notify"] = n
        if "console_password" in b and b["console_password"] is not None:
            con = raw.get("console") or {}
            con["password"] = str(b["console_password"])
            raw["console"] = con
        self._save_raw(raw)

    DEVICE_FIELDS = ("id", "name", "brand", "host", "port", "hotel_id", "timezone", "username", "password",
                     "comm_key", "device_number", "enabled", "hotel_confirmed", "serial", "shared_hotel_ids")

    def _device_dict(self, body: dict, existing: dict = None) -> dict:
        d = dict(existing or {})
        for k in self.DEVICE_FIELDS:
            if k not in body:
                continue
            v = body[k]
            if k == "password" and not v:
                continue                                # blank = keep the saved password
            if v in ("", None) or (k == "shared_hotel_ids" and v == []):
                d.pop(k, None)
            elif k in ("port", "hotel_id", "comm_key", "device_number"):
                d[k] = int(v)
            elif k in ("enabled", "hotel_confirmed"):
                d[k] = bool(v)
            elif k == "shared_hotel_ids":
                vals = v if isinstance(v, list) else str(v).replace(";", ",").split(",")
                ids = sorted({int(x) for x in vals if str(x).strip().isdigit()})
                if ids:
                    d[k] = ids
                else:
                    d.pop(k, None)
            else:
                d[k] = v
        if not d.get("id"):
            import re
            import secrets
            base = re.sub(r"[^a-z0-9]+", "-", str(d.get("name", "scanner")).lower()).strip("-")[:24] or "scanner"
            hotel = f"h{d['hotel_id']}-" if d.get("hotel_id") is not None else ""
            # unique across every computer in the cluster, so two hotels never share a scanner ID in Talio
            d["id"] = f"{hotel}{base}-{secrets.token_hex(3)}"
        return d

    def save_device(self, body: dict) -> str:
        raw = self._raw()
        devs = raw.get("devices") or []
        orig = body.get("original_id")
        idx = next((i for i, x in enumerate(devs) if orig and str(x.get("id")) == orig), None)
        if orig:
            body = {**body, "id": orig}                 # the id never changes once in use
        old = devs[idx] if idx is not None else {}
        if (old and "hotel_id" in body and str(body.get("hotel_id") or "") != str(old.get("hotel_id") or "")
                and self.cfg.console_password and not hmac.compare_digest(
                    str(body.get("admin_password") or "").encode(), self.cfg.console_password.encode())):
            raise ConfigError("Changing a scanner's hotel needs the admin password")
        d = self._device_dict(body, devs[idx] if idx is not None else None)
        if idx is None:
            devs.append(d)
        else:
            devs[idx] = d
        raw["devices"] = devs
        self._save_raw(raw)
        return d["id"]

    def remove_device(self, device_id: str):
        raw = self._raw()
        raw["devices"] = [x for x in (raw.get("devices") or []) if str(x.get("id")) != device_id]
        self._save_raw(raw)

    def test_device(self, body: dict) -> dict:
        existing = None
        if body.get("original_id"):
            existing = next((x for x in (self._raw().get("devices") or [])
                             if str(x.get("id")) == body["original_id"]), None)
            body = {**body, "id": body["original_id"]}
        d = self._device_dict(body, existing)
        tmp = cfgmod.parse({"timezone": self.cfg.timezone, "devices": [d]}, self.cfg.path).devices[0]
        with self.engine.make_driver(tmp) as dr:
            info = dr.info()
        return info

    def hotel_check(self, code: str) -> dict:
        """Find a hotel by its code from Talio › Hotel Setup (letters, e.g. PLP) or by its number (e.g. 3)."""
        code = str(code).strip().upper()
        if not code:
            return {"found": False, "error": "Type the hotel code from Talio › Hotel Setup, for example LPQPLP"}
        for fresh in (False, True):      # not in the saved list: read Talio again (a hotel added a minute ago)
            if fresh:
                self._hotels = (None, [])
            rows = self.hotels()
            for h in rows:
                if (h.get("code") and str(h["code"]).upper() == code) or (code.isdigit() and str(h.get("id")) == code):
                    return {"found": True, "id": h["id"], "code": h.get("code") or str(h["id"]),
                            "name": h.get("name"), "active": bool(h.get("active", True))}
        if not rows:
            return {"found": False, "error": "Can't read hotels: connect to the database first"}
        return {"found": False, "error": f"No hotel or business with code {code} in Talio. Check it in Talio › Hotel Setup"}

    def device_match(self, body: dict) -> dict:
        """Connect to the scanner in the form and compare its users with the chosen hotel's staff."""
        existing = None
        if body.get("original_id"):
            existing = next((x for x in (self._raw().get("devices") or [])
                             if str(x.get("id")) == body["original_id"]), None)
            body = {**body, "id": body["original_id"]}
        d = self._device_dict(body, existing)
        if d.get("hotel_id") is None:
            raise ConfigError("Check and save the hotel code first")
        tmp = cfgmod.parse({"timezone": self.cfg.timezone, "devices": [d]}, self.cfg.path).devices[0]
        with self.engine.make_driver(tmp) as dr:
            info = dr.info()
            serial = dr.serial()
            if "users" in dr.capabilities:
                ids = [u.user_id for u in dr.list_users()]
            else:
                ids = [r["user_id"] for r in self.engine.store.find_punches(device_id=tmp.id, limit=5000)[0]]
        m = self.engine.hotel_match(ids, int(d["hotel_id"]), tuple(d.get("shared_hotel_ids") or ()))
        names = {h["id"]: h.get("name") for h in self.hotels()}
        m.update(serial=serial, info=info, hotel_name=names.get(int(d["hotel_id"])),
                 best_hotel_name=names.get(m["best_hotel_id"]))
        return m

    def hotels(self) -> list:
        t, rows = self._hotels
        age = time.monotonic() - t if t else 1e9
        if age > 300 or (not rows and age > 20):          # retry a failed read after 20 s, not on every page
            try:
                rows = self.engine.cloud.hotels()
            except Exception:
                rows = []
            self._hotels = (time.monotonic(), rows)
        return rows

    def update_job(self, name: str, body: dict):
        if name not in JOB_DEFAULTS:
            raise ConfigError(f"Unknown job {name}")
        raw = yaml.safe_load(self.cfg.path.read_text(encoding="utf-8")) or {}
        jobs = raw.setdefault("jobs", {}) or {}
        raw["jobs"] = jobs
        j = jobs.get(name) or {}
        for k, v in body.items():
            if k in ("enabled", "every_minutes", "at", "days") or k in JOB_DEFAULTS[name]:
                j[k] = v
        if body.get("every_minutes"):
            j.pop("at", None)
        elif "at" in body:
            j.pop("every_minutes", None)
        jobs[name] = j
        self.save_config_text(yaml.safe_dump(raw, sort_keys=False, allow_unicode=True))


def make_handler(app: App):
    web = resources.files("talio_interface").joinpath("web")

    class H(BaseHTTPRequestHandler):
        server_version = "TalioTime"

        def log_message(self, fmt, *args):
            log.debug("%s - " + fmt, self.address_string(), *args)

        def _send(self, code: int, body, ctype="application/json"):
            data = body if isinstance(body, (bytes, bytearray)) else json.dumps(body, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(data)

        def _authed(self) -> bool:
            pw = app.cfg.console_password
            if not pw:
                return True
            h = self.headers.get("Authorization", "")
            if h.startswith("Basic "):
                try:
                    given = base64.b64decode(h[6:]).decode().split(":", 1)[1]
                except Exception:
                    given = ""
                if hmac.compare_digest(given.encode(), pw.encode()):
                    return True
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="Talio Time Interface"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return False

        def do_GET(self):
            if not self._authed():
                return
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            try:
                if u.path in ("/", "/index.html"):
                    return self._send(200, web.joinpath("index.html").read_bytes(), "text/html; charset=utf-8")
                if u.path == "/api/status":
                    return self._send(200, app.status())
                if u.path == "/api/punches":
                    page = max(0, int(q.get("page", 0)))
                    rows, total = app.engine.store.find_punches(q.get("from", ""), q.get("to", ""), q.get("q", ""),
                                                                q.get("status", ""), q.get("device", ""), 100,
                                                                page * 100)
                    return self._send(200, {"rows": rows, "total": total,
                                            "devices": {d.id: d.name for d in app.cfg.devices}})
                if u.path == "/api/employees":
                    devs = app.cfg.devices
                    d = app.cfg.device(q["device"]) if q.get("device") else (devs[0] if devs else None)
                    rows = app.engine.employee_plan(d) if d else []
                    return self._send(200, {"device": d.id if d else None, "rows": rows,
                                            "downloaded": app.engine.store.get_meta("employees_downloaded_utc"),
                                            "employees": len(app.engine.store.employees()),
                                            "staff": [{"employee_no": e.employee_no, "name": e.full_name,
                                                       "hotel_id": e.hotel_id, "department": e.department,
                                                       "position": e.position, "active": e.active}
                                                      for e in app.engine.store.employees()]})
                if u.path == "/api/templates":
                    return self._send(200, {"rows": app.engine.store.templates(q.get("kind", ""), q.get("q", ""),
                                                                                q.get("device", ""))})
                if u.path == "/api/devices":
                    return self._send(200, app.devices())
                if u.path == "/api/support/tickets":
                    from . import talio_link
                    try:
                        rows = app.engine.cloud.tickets(talio_link.install_id())
                    except Exception as e:
                        return self._send(200, {"ok": False, "error": str(e), "tickets": [],
                                                "topics": talio_link.TOPICS, "priorities": talio_link.PRIORITIES})
                    return self._send(200, {"ok": True, "tickets": rows, "install": talio_link.install_id(),
                                            "topics": talio_link.TOPICS, "priorities": talio_link.PRIORITIES})
                if u.path == "/api/update":
                    return self._send(200, app.update_info(force=q.get("force") == "1"))
                if u.path == "/api/settings":
                    return self._send(200, app.get_settings())
                if u.path == "/api/hotel-check":
                    return self._send(200, app.hotel_check(q.get("code", "")))
                if u.path == "/api/hotels":
                    return self._send(200, app.hotels())
                if u.path == "/api/config":
                    return self._send(200, {"text": app.cfg.path.read_text(encoding="utf-8")})
                return self._send(404, {"error": "not found"})
            except KeyError as e:
                return self._send(404, {"error": f"not found: {e}"})
            except Exception as e:
                log.exception("GET %s", u.path)
                return self._send(500, {"error": str(e)})

        def do_POST(self):
            if not self._authed():
                return
            # Custom header + JSON body: a web page on another site cannot send this request.
            if self.headers.get("X-Talio") != "1" or "json" not in self.headers.get("Content-Type", ""):
                return self._send(403, {"error": "forbidden"})
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n) or b"{}") if n else {}
            except Exception:
                return self._send(400, {"error": "bad JSON"})
            parts = urlparse(self.path).path.strip("/").split("/")
            try:
                if parts == ["api", "licence"]:
                    return self._send(200, app.load_licence(body.get("text", "")))
                if parts == ["api", "support", "ticket"]:            # a ticket to Talio's developers
                    from . import talio_link
                    names = {h["id"]: h.get("name") for h in app.hotels()}
                    hotel = names.get(app.cfg.hotel_id) or next((names.get(d.hotel_id) for d in app.cfg.devices
                                                                 if d.hotel_id is not None), "") or app.cfg.site_name or ""
                    r = talio_link.open_ticket(app.engine, app.engine.cloud, app.licence_state(), topic=body.get("topic"),
                                               priority=body.get("priority"), where=body.get("where"),
                                               message=body.get("message"), contact=body.get("contact"),
                                               with_diag=bool(body.get("diagnostics", True)), hotel_name=hotel)
                    app.engine.note("info", f"Talio Support ticket {r.get('ticket')} sent"
                                    + ("" if r.get("mailed") else " (Talio's e-mail is off: the ticket is in Talio Support)"))
                    return self._send(200, r)
                if parts == ["api", "support", "reply"]:
                    import socket as _s
                    from . import talio_link
                    r = app.engine.cloud.ticket_reply(talio_link.install_id(), str(body.get("id") or ""),
                                                      str(body.get("note") or ""), f"Talio Time · {_s.gethostname()[:60]}")
                    return self._send(200, r)
                if parts[:2] == ["api", "jobs"] and len(parts) == 4 and parts[3] == "run":
                    app.sched.run_now(parts[2])
                    return self._send(200, {"ok": True, "message": "queued"})
                if parts[:2] == ["api", "jobs"] and len(parts) == 3:
                    app.update_job(parts[2], body)
                    return self._send(200, {"ok": True})
                if parts == ["api", "service", "pause"]:
                    app.sched.paused = True
                    app.engine.note("info", "Service paused from console")
                    return self._send(200, {"ok": True})
                if parts == ["api", "service", "resume"]:
                    app.sched.paused = False
                    app.sched.reset()
                    app.engine.note("info", "Service resumed from console")
                    return self._send(200, {"ok": True})
                if parts == ["api", "cloud"]:
                    st = app.update_cloud(str(body.get("url", "")), str(body.get("key", "")))
                    return self._send(200, {"ok": True, "server": st})
                if parts == ["api", "settings"]:
                    app.update_settings(body)
                    return self._send(200, {"ok": True})
                if parts == ["api", "device-save"]:
                    did = app.save_device(body)
                    app.engine.note("info", f"Scanner saved: {body.get('name') or did}")
                    return self._send(200, {"ok": True, "id": did})
                if parts == ["api", "device-test"]:
                    return self._send(200, {"ok": True, "info": app.test_device(body)})
                if parts == ["api", "device-match"]:
                    return self._send(200, {"ok": True, **app.device_match(body)})
                if parts == ["api", "device-remove"]:
                    dev = app.cfg.device(str(body.get("id")))
                    if body.get("confirm") != dev.name:
                        return self._send(400, {"error": f"Type the scanner name '{dev.name}' to confirm"})
                    app.remove_device(dev.id)
                    app.engine.note("info", f"Scanner removed: {dev.name}")
                    return self._send(200, {"ok": True})
                if parts == ["api", "login-item"]:
                    from . import desktop
                    desktop.set_login(bool(body.get("enabled")))
                    return self._send(200, {"ok": True, "enabled": desktop.login_enabled()})
                if parts == ["api", "service", "quit"]:
                    if not app.on_quit:
                        return self._send(400, {"error": "Not running as the desktop service"})
                    app.engine.note("info", "Service stopped from the app")
                    threading.Timer(0.5, app.on_quit).start()
                    return self._send(200, {"ok": True})
                if parts == ["api", "backup", "open"]:
                    folder = app.cfg.backup_folder
                    folder.mkdir(parents=True, exist_ok=True)
                    import subprocess
                    import sys as _sys
                    if _sys.platform == "darwin":
                        subprocess.Popen(["open", str(folder)])
                    elif os.name == "nt":
                        os.startfile(str(folder))            # noqa: S606 - opens Explorer on the user's own folder
                    else:
                        subprocess.Popen(["xdg-open", str(folder)])
                    return self._send(200, {"ok": True, "folder": str(folder)})
                if parts == ["api", "update", "install"]:
                    from . import updater
                    if not app.on_quit:
                        return self._send(400, {"error": "Open the Talio Time app to update it"})
                    try:
                        info = app.update_info(force=True)
                        with app.engine.lock:
                            if app.engine.store.waiting_count():
                                app.engine.job_upload_attendance()     # send waiting scans first
                            msg = updater.install(info, app.cfg.data_dir, app.on_quit)
                    except Exception as e:
                        return self._send(400, {"error": str(e)})
                    app.engine.note("info", msg)
                    return self._send(200, {"ok": True, "message": msg})
                if parts == ["api", "notify-test"]:
                    errs = app.engine.notifier.send("job_failed", "This is a test alert from Talio Time.")
                    return self._send(200 if not errs else 400, {"ok": not errs, "error": "; ".join(errs)})
                if parts == ["api", "config"]:
                    app.save_config_text(str(body.get("text", "")))
                    return self._send(200, {"ok": True})
                if parts[:2] == ["api", "devices"] and len(parts) == 4:
                    dev = app.cfg.device(parts[2])
                    action = parts[3]
                    if action not in ACTIONS:
                        return self._send(400, {"error": "unknown action"})
                    if action in DESTRUCTIVE and body.get("confirm") != dev.name:
                        return self._send(400, {"error": f"Type the device name '{dev.name}' to confirm"})
                    msg = app.engine.device_action(dev.id, action, str(body.get("user_id", "")))
                    app.engine.note("info", f"{dev.name}: {action.replace('_', ' ')} → {msg}")
                    return self._send(200, {"ok": True, "message": msg})
                return self._send(404, {"error": "not found"})
            except (ConfigError, ValueError, RuntimeError) as e:     # CloudError is a RuntimeError
                return self._send(400, {"error": str(e)})
            except KeyError as e:
                return self._send(404, {"error": f"not found: {e}"})
            except Exception as e:
                log.exception("POST %s", self.path)
                return self._send(500, {"error": str(e)})

    return H


def serve(app: App) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer((app.cfg.console_host, app.cfg.console_port), make_handler(app))
    threading.Thread(target=srv.serve_forever, name="talio-console", daemon=True).start()
    return srv
