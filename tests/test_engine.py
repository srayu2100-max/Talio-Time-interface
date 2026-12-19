import json
import threading
import urllib.request
from datetime import datetime

from talio_interface.console import App, make_handler
from talio_interface.drivers import demo
from talio_interface.engine import Engine
from talio_interface.models import Employee
from talio_interface.scheduler import Scheduler
from talio_interface.store import Store

from .conftest import FakeCloud


def make(cfg, cloud=None):
    demo._STATE.clear()
    cloud = cloud or FakeCloud(employees=[
        Employee("e1", "1001", "Somchai Panbun", 4, "Chef", "Kitchen", True),
        Employee("e2", "1003", "New Person", 4, "Agent", "Front Office", True),
        Employee("e3", "1002", "Gone Person", 4, "", "", False, "2026-11-30"),
        Employee("e4", "", "No Number", 4, "", "", True)])
    return Engine(cfg, Store(cfg.data_dir / "t.db"), cloud_factory=lambda: cloud), cloud


def test_attendance_scanner_to_cloud(cfg):
    eng, cloud = make(cfg)
    ok, msg = eng.run("download_attendance")
    assert ok, msg
    assert "sent" in msg                          # after_download uploads straight away
    assert eng.store.waiting_count() == 0
    assert cloud.punches and "dev1" in cloud.devices
    rows, total = eng.store.find_punches()
    assert total == len(cloud.punches)
    assert {r["cloud_status"] for r in rows} <= {"posted", "unmatched"}
    # second run: overlap is re-read but nothing is duplicated
    eng.run("download_attendance")
    assert eng.store.find_punches()[1] == len(cloud.punches)


def test_offline_device_keeps_going(cfg):
    eng, cloud = make(cfg)

    def broken(dev):
        d = demo.DemoDriver(dev)
        d.fetch_attendance = lambda since: (_ for _ in ()).throw(OSError("timed out"))
        return d
    eng.make_driver = broken
    ok, msg = eng.run("download_attendance")
    assert not ok and "timed out" in msg
    assert eng.store.device_state("dev1")["online"] == 0


def test_employees_cloud_to_scanner(cfg):
    eng, cloud = make(cfg)
    cfg.jobs["download_employees"].options["send_to_scanners"] = False
    assert eng.run("download_employees")[1].startswith(
        "staff list changed in Talio: 3 active, 1 left, 1 active staff have no employee number")
    demo.DemoDriver(cfg.devices[0]).st["users"]["1001"].privilege = 14   # an admin on the scanner
    eng.refresh_device_users(cfg.devices[0])
    plan = {r["employee_no"]: r["change"] for r in eng.employee_plan(cfg.devices[0])}
    assert plan == {"1001": "update", "1003": "add", "1002": "remove"}
    ok, msg = eng.run("upload_employees")
    assert ok and "added 1, updated 1, removed 0" in msg      # remove_left is off by default
    users = {u["user_id"]: u["name"] for u in eng.store.device_users("dev1")}
    assert users["1003"] == "New Person" and users["1001"] == "Somchai Panbun" and "1002" in users
    assert demo._STATE["dev1"]["users"]["1001"].privilege == 14   # rename kept admin rights


def test_templates_backup_and_restore(cfg):
    eng, cloud = make(cfg)
    st = demo._STATE
    dev = cfg.devices[0]
    from talio_interface.models import DeviceUser, Template
    drv = demo.DemoDriver(dev)
    drv.save_templates(DeviceUser("1001"), [Template("1001", "finger", 6, b"\x01\x02")])
    assert eng.run("backup_templates")[0]
    assert cloud.templates_rows[0]["device_brand"] == "demo"
    st["dev1"]["templates"].clear()                        # scanner replaced
    ok, msg = eng.run("restore_templates")
    assert ok and "copied for 1" in msg
    assert st["dev1"]["templates"][0].data == b"\x01\x02"


def test_safe_clear_attendance(cfg):
    eng, cloud = make(cfg)
    cfg.jobs["upload_attendance"].options["after_download"] = False
    eng.run("download_attendance")
    assert eng.store.waiting_count() > 0
    # not safe: the cloud is unreachable, so nothing may be cleared
    eng._cloud = None
    eng._cloud_factory = lambda: (_ for _ in ()).throw(RuntimeError("Cannot reach Talio server"))
    ok, msg = eng.run("delete_device_attendance")
    assert not ok and demo._STATE["dev1"]["punches"]
    # cloud back: scans are uploaded first, then cleared
    eng._cloud_factory = lambda: cloud
    ok, msg = eng.run("delete_device_attendance")
    assert ok and "cleared" in msg and "not cleared" not in msg, msg
    assert demo._STATE["dev1"]["punches"] == [] and eng.store.waiting_count() == 0


def test_export(cfg):
    eng, _ = make(cfg)
    cfg.jobs["export_attendance"].options.update(days_back=0, folder=str(cfg.data_dir / "exp"))
    eng.run("download_attendance")
    ok, msg = eng.run("export_attendance")
    assert ok
    files = list((cfg.data_dir / "exp").glob("TA_*.csv"))
    assert files and files[0].read_text(encoding="utf-8-sig").startswith("employee_no,date,time")


def test_console_api(cfg):
    eng, cloud = make(cfg)
    sched = Scheduler(eng)
    from http.server import ThreadingHTTPServer
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(App(eng, sched)))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def get(p):
        return json.load(urllib.request.urlopen(base + p))

    def post(p, body, headers=None):
        h = {"Content-Type": "application/json", "X-Talio": "1", **(headers or {})}
        req = urllib.request.Request(base + p, json.dumps(body).encode(), h, method="POST")
        try:
            return urllib.request.urlopen(req).status
        except urllib.error.HTTPError as e:
            return e.code

    try:
        html = urllib.request.urlopen(base + "/").read().decode()
        assert "Talio Time" in html
        st = get("/api/status")
        assert st["server"]["ok"] and len(st["jobs"]) == 12 and st["devices"][0]["id"] == "dev1"
        assert post("/api/jobs/time_sync/run", {}) == 200
        assert post("/api/jobs/time_sync/run", {}, {"X-Talio": ""}) == 403       # cross-site guard
        assert post("/api/devices/dev1/clear_users", {}) == 400                   # needs typed confirmation
        assert post("/api/devices/dev1/clear_users", {"confirm": "Demo One"}) == 200
        assert post("/api/jobs/time_sync", {"enabled": True, "at": ["22:30"], "days": ["mon"]}) == 200
        assert eng.cfg.jobs["time_sync"].at == ["22:30"] and eng.cfg.jobs["time_sync"].days == ["mon"]
        assert post("/api/config", {"text": "devices: [{id: x, brand: bad}]"}) == 400
        assert post("/api/cloud", {"key": "sb_publishable_abc"}) == 400
        assert post("/api/cloud", {"url": "https://new.supabase.co", "key": "sb_secret_0123456789abcdef"}) == 200
        assert eng.cfg.supabase_key == "sb_secret_0123456789abcdef" and eng.cfg.supabase_url == "https://new.supabase.co"
        assert get("/api/punches?from=2026-01-01")["total"] == 0
    finally:
        srv.shutdown()


def test_staff_change_in_talio_reaches_scanner_by_itself(cfg):
    """A new person added in Talio is on the scanner after the next 5-minute download; nothing else to click."""
    eng, cloud = make(cfg)
    assert cfg.jobs["download_employees"].every_minutes == 5
    ok, msg = eng.run("download_employees")
    assert ok and "sent to scanners" in msg and "1003" in demo._STATE["dev1"]["users"]
    ok, msg = eng.run("download_employees")                # nothing changed: the scanner isn't touched
    assert ok and "changed" not in msg and "sent" not in msg
    cloud._employees.append(Employee("e9", "1009", "Just Hired", 4, "", "", True))
    ok, msg = eng.run("download_employees")
    assert ok and "changed" in msg and demo._STATE["dev1"]["users"]["1009"].name == "Just Hired"


def test_staff_not_sent_to_unconfirmed_scanner(cfg):
    cfg.devices[0].hotel_confirmed = False
    eng, cloud = make(cfg)
    ok, msg = eng.run("download_employees")
    assert ok and "1003" not in demo._STATE.get("dev1", {}).get("users", {})


def test_old_0200_staff_schedule_becomes_every_5_minutes(tmp_path):
    from talio_interface import config as cfgmod
    import yaml
    raw = yaml.safe_load(open("config.example.yaml"))
    raw["jobs"] = {"download_employees": {"enabled": True, "at": ["02:00"]}}
    raw["data_dir"] = str(tmp_path)
    (tmp_path / "c.yaml").write_text(yaml.safe_dump(raw))
    assert cfgmod.load(tmp_path / "c.yaml").jobs["download_employees"].every_minutes == 5
    raw["jobs"] = {"download_employees": {"enabled": True, "at": ["01:30"]}}      # a time you chose stays
    (tmp_path / "c.yaml").write_text(yaml.safe_dump(raw))
    j = cfgmod.load(tmp_path / "c.yaml").jobs["download_employees"]
    assert j.every_minutes is None and j.at == ["01:30"]


def test_talio_timesheet_note_is_kept_per_scan(cfg):
    """What Talio did with each scan (added to the timesheet, or why not) shows in Talio Time."""
    eng, cloud = make(cfg)
    cloud.known |= {"1001", "1002", "1003"}
    real = cloud.punch_statuses
    cloud.punch_statuses = lambda ids, since: {k: (v, "In Talio: clock-in 08:00 on 2026-12-19" if v == "posted" else None)
                                               for k, v in real(ids, since).items()}
    eng.run("download_attendance")
    rows, n = eng.store.find_punches()
    posted = [r for r in rows if r["cloud_status"] == "posted"]
    assert posted and all(r["cloud_note"].startswith("In Talio") for r in posted)
