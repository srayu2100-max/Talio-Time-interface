"""Desktop app (Chrono.app on macOS, Chrono.exe on Windows; called Talio Time before v1.6.0).

Opening the app shows the Chrono window. Syncing runs in a separate background process
(`--service`), so closing the window does not stop it; "Start at login" starts that background
process when you log in. Settings live in:
  macOS    ~/Library/Application Support/Talio Time/config.yaml   (folder kept from the Talio Time name)
  Windows  %APPDATA%\\TalioTime\\config.yaml
"""
from __future__ import annotations

import logging
import os
import plistlib
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path

APP_NAME = "Chrono"
MAC_AGENT = Path.home() / "Library" / "LaunchAgents" / "com.talio.time.service.plist"
WIN_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
OLD_NAME = "Talio Time"                 # the app's name before v1.6.0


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
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))
    return base / name


def ensure_config() -> tuple[Path, bool]:
    path = app_dir() / "config.yaml"
    if path.exists():
        return path, False
    shutil.copyfile(resource("config.example.yaml"), path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path, True


def port_in_use(host: str, port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex((host, port)) == 0


def service_command() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--service"]
    return [sys.executable, "-m", "talio_interface.desktop", "--service"]


# ---- Start at login (starts the background service) ------------------------
def login_supported() -> bool:
    return getattr(sys, "frozen", False) and (sys.platform == "darwin" or os.name == "nt")


def login_enabled() -> bool:
    if sys.platform == "darwin":
        return MAC_AGENT.exists()
    if os.name == "nt":
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, WIN_RUN_KEY) as k:
                for name in (APP_NAME, OLD_NAME):
                    try:
                        winreg.QueryValueEx(k, name)
                        return True
                    except OSError:
                        pass
        except OSError:
            pass
        return False
    return False


def set_login(on: bool):
    if not login_supported():
        raise RuntimeError("Start at login works in the installed Chrono app")
    cmd = service_command()
    if sys.platform == "darwin":
        if on:
            MAC_AGENT.parent.mkdir(parents=True, exist_ok=True)
            with open(MAC_AGENT, "wb") as f:
                plistlib.dump({"Label": "com.talio.time.service", "ProgramArguments": cmd, "RunAtLoad": True}, f)
        else:
            MAC_AGENT.unlink(missing_ok=True)
        return
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, WIN_RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, APP_NAME, 0, winreg.REG_SZ, " ".join(f'"{c}"' if " " in c else c for c in cmd))
        else:
            for name in (APP_NAME, OLD_NAME):
                try:
                    winreg.DeleteValue(k, name)
                except OSError:
                    pass


def follow_app_move():
    """After the app moved or was renamed (Talio Time → Chrono), point start-at-login at this app again."""
    if not login_supported() or not login_enabled():
        return
    cmd = service_command()
    try:
        if sys.platform == "darwin":
            with open(MAC_AGENT, "rb") as f:
                old = plistlib.load(f).get("ProgramArguments")
            if old != cmd:
                set_login(True)
            return
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, WIN_RUN_KEY, 0, winreg.KEY_SET_VALUE | winreg.KEY_READ) as k:
            try:
                winreg.QueryValueEx(k, OLD_NAME)
                winreg.DeleteValue(k, OLD_NAME)
            except OSError:
                pass
        set_login(True)
    except Exception as e:                          # never stop the service for this
        logging.getLogger(__name__).warning("start at login not updated: %s", e)


# ---- background service -------------------------------------------------------
def run_service() -> int:
    from . import config as cfgmod
    from .__main__ import build, setup_logging
    from .console import App, serve
    from .scheduler import Scheduler

    path, _ = ensure_config()
    cfg = cfgmod.load(path)
    if port_in_use(cfg.console_host, cfg.console_port):
        return 0                                    # already running
    setup_logging(cfg)
    engine = build(cfg)
    sched = Scheduler(engine)
    done = threading.Event()
    app = App(engine, sched, desktop=True, on_quit=done.set)
    app.start_licence()
    engine.quit_fn = done.set
    follow_app_move()
    srv = serve(app)
    sched.start()
    from . import __version__, updater
    engine.note("info", f"{APP_NAME} {__version__} service started")
    err = updater.take_last_error(cfg.data_dir)
    if err:
        engine.note("error", f"The last app update didn't install: {err}")
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, lambda *_: done.set())
        except (ValueError, OSError):
            pass
    done.wait()
    sched.stop()
    srv.shutdown()
    engine.note("info", f"{APP_NAME} service stopped")
    return 0


def start_service_process():
    kw = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
    if os.name == "nt":
        kw["creationflags"] = 0x00000008 | 0x00000200 | 0x08000000   # detached, new group, no window
    else:
        kw["start_new_session"] = True
    subprocess.Popen(service_command(), **kw)


# ---- the window ---------------------------------------------------------------
def run_window() -> int:
    from . import config as cfgmod
    path, fresh = ensure_config()
    try:
        cfg = cfgmod.load(path)
    except cfgmod.ConfigError as e:
        _alert(f"There is a problem in the settings file:\n{path}\n\n{e}")
        return 2
    host, port = cfg.console_host, cfg.console_port
    if not port_in_use(host, port):
        start_service_process()
        for _ in range(60):
            if port_in_use(host, port):
                break
            time.sleep(0.25)
        else:
            _alert(f"{APP_NAME} could not start its background service.\n"
                   f"See the log in {cfg.data_dir}")
            return 1
    url = f"http://{host}:{port}/" + ("#settings" if fresh or not cfg.supabase_key else "#home")
    try:
        import webview
        class Api:                                  # called from the page: window.pywebview.api.choose_folder()
            def choose_folder(self, start=""):
                kind = getattr(getattr(webview, "FileDialog", None), "FOLDER", None) or webview.FOLDER_DIALOG
                got = webview.windows[0].create_file_dialog(kind, directory=start or str(Path.home()))
                return got[0] if got else None

        webview.create_window(APP_NAME, url, width=1380, height=900, min_size=(1024, 680),
                              text_select=True, js_api=Api())
        webview.start()
    except Exception:                               # no embedded web view: use the browser
        webbrowser.open(url)
    return 0


def _alert(msg: str):
    print(msg, file=sys.stderr)
    try:
        if os.name == "nt":
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, msg, APP_NAME, 0x10)
        elif sys.platform == "darwin":
            import json
            subprocess.run(["osascript", "-e", f"display alert \"{APP_NAME}\" message {json.dumps(msg)}"], timeout=60)
    except Exception:
        pass


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if "--service" in argv:
        return run_service()
    return run_window()


if __name__ == "__main__":
    sys.exit(main())
