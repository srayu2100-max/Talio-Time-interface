"""Desktop app entry point (Talio Time.app on macOS).

Double-click to start: the sync service runs in the background, the console opens in the browser,
and a menu-bar item (macOS) or tray icon (Windows) offers Open console, Sync now, Start at login and Quit.
Settings live in ~/Library/Application Support/Talio Time/config.yaml (first run copies the example).
"""
from __future__ import annotations

import os
import plistlib
import shutil
import socket
import sys
import threading
import webbrowser
from pathlib import Path

APP_NAME = "Talio Time"
LOGIN_ITEM = Path.home() / "Library" / "LaunchAgents" / "com.talio.time.app.plist"


def app_dir() -> Path:
    if sys.platform == "darwin":
        d = Path.home() / "Library" / "Application Support" / APP_NAME
    elif os.name == "nt":
        d = Path(os.environ.get("APPDATA", Path.home())) / "TalioTime"
    else:
        d = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "talio-time"
    d.mkdir(parents=True, exist_ok=True)
    return d


def resource(name: str) -> Path:
    """A file shipped with the app (inside the .app bundle when frozen, repo root otherwise)."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))
    return base / name


def ensure_config() -> tuple[Path, bool]:
    path = app_dir() / "config.yaml"
    if path.exists():
        return path, False
    shutil.copyfile(resource("config.example.yaml"), path)
    os.chmod(path, 0o600)
    return path, True


def port_in_use(host: str, port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


# ---- macOS "Start at login" ------------------------------------------------
def app_bundle() -> Path | None:
    exe = Path(sys.executable).resolve()
    for p in exe.parents:
        if p.suffix == ".app":
            return p
    return None


def login_item_enabled() -> bool:
    return LOGIN_ITEM.exists()


def set_login_item(on: bool):
    if not on:
        LOGIN_ITEM.unlink(missing_ok=True)
        return
    bundle = app_bundle()
    if not bundle:
        raise RuntimeError("Start at login works from the installed Talio Time.app only")
    LOGIN_ITEM.parent.mkdir(parents=True, exist_ok=True)
    with open(LOGIN_ITEM, "wb") as f:
        plistlib.dump({"Label": "com.talio.time.app", "ProgramArguments": ["/usr/bin/open", "-a", str(bundle)],
                       "RunAtLoad": True}, f)


def run_menu_bar(url: str, sched, stop):
    import rumps

    class Menu(rumps.App):
        def __init__(self):
            super().__init__(APP_NAME, title="Talio", quit_button=None)
            self.login = rumps.MenuItem("Start at login", callback=self.toggle_login)
            self.login.state = login_item_enabled()
            self.pause = rumps.MenuItem("Pause syncing", callback=self.toggle_pause)
            self.menu = [rumps.MenuItem("Open console", callback=lambda _: webbrowser.open(url)),
                         rumps.MenuItem("Sync now", callback=self.sync), self.pause, None,
                         self.login, None, rumps.MenuItem("Quit Talio Time", callback=self.quit)]

        def sync(self, _):
            sched.run_now("download_attendance")
            rumps.notification(APP_NAME, "", "Downloading new scans…")

        def toggle_pause(self, item):
            sched.paused = not sched.paused
            item.title = "Resume syncing" if sched.paused else "Pause syncing"
            self.title = "Talio ⏸" if sched.paused else "Talio"

        def toggle_login(self, item):
            try:
                set_login_item(not item.state)
                item.state = login_item_enabled()
            except Exception as e:
                rumps.alert(APP_NAME, str(e))

        def quit(self, _):
            stop()
            rumps.quit_application()

    Menu().run()


# ---- Windows tray icon and "Start at login" ---------------------------------
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def win_login_enabled() -> bool:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, APP_NAME)
            return True
    except OSError:
        return False


def win_set_login(on: bool):
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ, f'"{sys.executable}"')
        else:
            try:
                winreg.DeleteValue(k, APP_NAME)
            except OSError:
                pass


def run_tray(url: str, sched, stop):
    import pystray
    from PIL import Image
    img = Image.open(resource("packaging/macos/icon.png"))

    def toggle_pause(icon, item):
        sched.paused = not sched.paused

    def toggle_login(icon, item):
        win_set_login(not win_login_enabled())

    def quit_(icon, item):
        stop()
        icon.stop()

    menu = pystray.Menu(
        pystray.MenuItem("Open console", lambda i, it: webbrowser.open(url), default=True),
        pystray.MenuItem("Sync now", lambda i, it: sched.run_now("download_attendance")),
        pystray.MenuItem("Pause syncing", toggle_pause, checked=lambda it: sched.paused),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Start at login", toggle_login, checked=lambda it: win_login_enabled()),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit Talio Time", quit_))
    pystray.Icon("TalioTime", img, APP_NAME, menu).run()


def main():
    from . import config as cfgmod
    from .__main__ import build, setup_logging
    from .console import App, serve
    from .scheduler import Scheduler

    path, fresh = ensure_config()
    try:
        cfg = cfgmod.load(path)
    except cfgmod.ConfigError as e:
        _fatal(f"There is a problem in {path}:\n\n{e}")
        return 2
    url = f"http://{cfg.console_host}:{cfg.console_port}"
    if port_in_use(cfg.console_host, cfg.console_port):   # already running: just show it
        webbrowser.open(url)
        return 0
    if cfg.console_host not in ("127.0.0.1", "localhost", "::1") and not cfg.console_password:
        _fatal("console.host is open to the network: set console.password first (or use 127.0.0.1).")
        return 2

    setup_logging(cfg)
    engine = build(cfg)
    sched = Scheduler(engine)
    srv = serve(App(engine, sched))
    sched.start()
    engine.note("info", f"{APP_NAME} app started · settings in {path}")
    if fresh or not cfg.supabase_key:
        engine.note("warn", "First run: open Schedule & settings, add the Talio secret key and your scanners, then save.")
    webbrowser.open(url + ("/#settings" if fresh or not cfg.supabase_key else ""))

    done = threading.Event()

    def stop():
        sched.stop()
        srv.shutdown()
        done.set()

    if sys.platform == "darwin":
        try:
            run_menu_bar(url, sched, stop)
            return 0
        except Exception as e:      # no menu bar available: keep syncing without it
            engine.note("warn", f"Menu bar not available ({e.__class__.__name__}); the service keeps running")
    if os.name == "nt":
        try:
            run_tray(url, sched, stop)
            return 0
        except Exception as e:
            engine.note("warn", f"Tray icon not available ({e.__class__.__name__}); the service keeps running")
    try:
        done.wait()
    except KeyboardInterrupt:
        stop()
    return 0


def _fatal(msg: str):
    print(msg, file=sys.stderr)
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, msg, APP_NAME, 0x10)
        except Exception:
            pass
    if sys.platform == "darwin":
        try:
            import rumps
            rumps.alert(APP_NAME, msg)
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
