"""Local web console (http://127.0.0.1:8765). Standard library only."""
from __future__ import annotations

import base64
import hmac
import json
import logging
import shutil
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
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

    def __init__(self, engine, scheduler):
        self.engine = engine
        self.sched = scheduler
        self._ping = (None, None, "")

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
                "devices": self.devices(), "jobs": jobs, "recent": rows, "log": st.recent_log(40)}

    def devices(self) -> list[dict]:
        out = []
        for d in self.cfg.devices:
            s = self.engine.store.device_state(d.id)
            out.append({"id": d.id, "name": d.name, "brand": d.brand, "address": d.address, "hotel_id": d.hotel_id,
                        "enabled": d.enabled, "online": s.get("online"), "last_ok": s.get("last_ok_utc"),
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
        return self.server_status()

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
                                            "employees": len(app.engine.store.employees())})
                if u.path == "/api/templates":
                    return self._send(200, {"rows": app.engine.store.templates(q.get("kind", ""), q.get("q", ""),
                                                                                q.get("device", ""))})
                if u.path == "/api/devices":
                    return self._send(200, app.devices())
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
            except ConfigError as e:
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
