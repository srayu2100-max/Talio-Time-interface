"""Command line: python -m talio_interface <command> [-c config.yaml]

  run            start the service: scheduler + web console (default)
  once JOB       run one job now and print the result (e.g. once download_attendance)
  test-device ID connect to one scanner, print its info and the last 24 h of scans (nothing is uploaded)
  check          check the config file and the connection to the Talio cloud
"""
from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler

from . import __version__
from . import config as cfgmod
from .cloud import Cloud
from .drivers import make_driver
from .engine import Engine
from .store import Store


def setup_logging(cfg, verbose=False):
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    fh = RotatingFileHandler(cfg.data_dir / "talio-interface.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root.handlers[:] = [fh, sh]
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def build(cfg) -> Engine:
    return Engine(cfg, Store(cfg.data_dir / "talio-interface.db"))


def cmd_run(cfg):
    from .console import App, serve
    from .scheduler import Scheduler
    if cfg.console_host not in ("127.0.0.1", "localhost", "::1") and not cfg.console_password:
        sys.exit("console.host is open to the network: set console.password first (or use 127.0.0.1).")
    engine = build(cfg)
    sched = Scheduler(engine)
    app = App(engine, sched)
    app.start_licence()
    srv = serve(app)
    sched.start()
    engine.note("info", f"Talio Time Interface {__version__} started · console http://{cfg.console_host}:{cfg.console_port}")
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, lambda *_: stop.set())
        except (ValueError, OSError):
            pass
    try:
        while not stop.wait(1):
            pass
    finally:
        sched.stop()
        srv.shutdown()
        engine.note("info", "Talio Time Interface stopped")


def cmd_once(cfg, job):
    engine = build(cfg)
    ok, msg = engine.run(job, manual=True)
    print(("OK  " if ok else "FAILED  ") + msg)
    return 0 if ok else 1


def cmd_test_device(cfg, device_id):
    d = cfg.device(device_id)
    print(f"Connecting to {d.name} ({d.brand} {d.address}) ...")
    with make_driver(d) as dr:
        for k, v in dr.info().items():
            print(f"  {k}: {v}")
        if "attendance" in dr.capabilities:
            since = datetime.now(dr.tz) - timedelta(hours=24)
            ps = dr.fetch_attendance(since)
            print(f"  scans in the last 24 h: {len(ps)}")
            for p in sorted(ps, key=lambda p: p.at)[-10:]:
                print(f"    {p.at:%Y-%m-%d %H:%M:%S}  user {p.user_id:>8}  {p.direction or '-':3}  {p.verify}")
    print("Connection OK. Nothing was uploaded or changed.")
    return 0


def cmd_check(cfg):
    print(f"Config OK: {cfg.path}")
    print(f"  site: {cfg.site_name or '-'} · timezone {cfg.timezone} · data {cfg.data_dir}")
    print(f"  scanners: {', '.join(f'{d.name} ({d.brand})' for d in cfg.devices) or 'none'}")
    for d in cfg.devices:
        if d.hotel_id is None:
            print(f"  warning: scanner {d.name} has no hotel_id; employees and fingerprint jobs will skip it")
    try:
        Cloud(cfg.supabase_url, cfg.supabase_key).ping()
        print("Talio cloud: connected")
        return 0
    except Exception as e:
        print(f"Talio cloud: NOT connected: {e}")
        return 1


def main(argv=None):
    ap = argparse.ArgumentParser(prog="talio-interface", description="Talio Time Interface")
    ap.add_argument("-c", "--config", default="config.yaml")
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("run")
    o = sub.add_parser("once")
    o.add_argument("job", choices=Engine.JOBS)
    t = sub.add_parser("test-device")
    t.add_argument("device_id")
    sub.add_parser("check")
    a = ap.parse_args(argv)
    try:
        cfg = cfgmod.load(a.config)
    except cfgmod.ConfigError as e:
        print(f"Config problem: {e}", file=sys.stderr)
        return 2
    setup_logging(cfg, a.verbose)
    if a.cmd == "once":
        return cmd_once(cfg, a.job)
    if a.cmd == "test-device":
        return cmd_test_device(cfg, a.device_id)
    if a.cmd == "check":
        return cmd_check(cfg)
    cmd_run(cfg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
