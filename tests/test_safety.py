"""Protection against linking a scanner to the wrong hotel or the wrong scanner."""
import json
import threading
import urllib.request
from http.server import ThreadingHTTPServer

import yaml

from talio_interface import config as cfgmod
from talio_interface.console import App, make_handler
from talio_interface.models import Employee
from talio_interface.scheduler import Scheduler

from .test_engine import make
from .conftest import FakeCloud

STAFF = [Employee("e1", "1001", "A", 4), Employee("e2", "1002", "B", 4), Employee("e9", "9001", "Z", 3)]


def test_hotel_match_finds_best_hotel(cfg):
    eng, _ = make(cfg, FakeCloud(employees=STAFF))
    good = eng.hotel_match(["1001", "1002"], 4)
    assert good["ok"] and good["pct"] == 100 and good["best_hotel_id"] == 4
    bad = eng.hotel_match(["1001", "1002"], 3)
    assert not bad["ok"] and bad["pct"] == 0 and bad["best_hotel_id"] == 4


def test_wrong_scanner_is_refused(cfg):
    cfg.devices[0].serial = "LOCKED-123"                 # demo scanner reports DEMO-dev1
    eng, cloud = make(cfg)
    ok, msg = eng.run("download_attendance")
    assert not ok and "different scanner" in msg
    assert eng.store.find_punches()[1] == 0             # nothing read from the wrong scanner


def test_scans_held_until_hotel_confirmed(cfg):
    cfg.devices[0].hotel_confirmed = False
    eng, cloud = make(cfg)
    ok, msg = eng.run("download_attendance")
    assert ok and "holding" in msg
    assert not cloud.punches and eng.store.waiting_count() > 0
    cfg.devices[0].hotel_confirmed = True
    eng.run("upload_attendance")
    assert cloud.punches and eng.store.waiting_count() == 0


def _serve(eng):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(App(eng, Scheduler(eng))))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def call(path, body=None):
        h = {"Content-Type": "application/json", "X-Talio": "1"}
        req = urllib.request.Request(base + path, None if body is None else json.dumps(body).encode(), h,
                                     method="GET" if body is None else "POST")
        try:
            r = urllib.request.urlopen(req)
            return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)
    return srv, call


def test_hotel_code_check_and_admin_password(cfg):
    raw = yaml.safe_load(cfg.path.read_text())
    raw["console"] = {"password": "s3cret"}
    cfg.path.write_text(yaml.safe_dump(raw))
    cfg = cfgmod.load(cfg.path)
    eng, _ = make(cfg, FakeCloud(employees=STAFF))
    srv, call = _serve(eng)
    import base64
    auth = "Basic " + base64.b64encode(b"admin:s3cret").decode()
    opener = urllib.request.build_opener()
    opener.addheaders = [("Authorization", auth)]
    urllib.request.install_opener(opener)
    try:
        assert call("/api/hotel-check?code=4")[1] == {"found": True, "id": 4, "code": "4", "name": "So Sofitel Huhain",
                                                      "active": False}
        # the hotel code from Talio › Hotel Setup (letters), any case
        assert call("/api/hotel-check?code=plp")[1] == {"found": True, "id": 3, "code": "PLP", "name": "Pullman Luang Prabang",
                                                        "active": True}
        assert call("/api/hotel-check?code=XYZ")[1]["found"] is False
        assert call("/api/hotel-check?code=99")[1]["found"] is False
        # a hotel added in Talio a moment ago is found at once (no waiting for the 5-minute hotel list)
        assert call("/api/hotel-check?code=LPQPEEL2")[1]["found"] is False
        eng.cloud.extra_hotels = [{"id": 13, "code": "LPQPEEL2", "name": "Pestlab Eco Exterminator Lao", "active": True}]
        r = call("/api/hotel-check?code=lpqpeel2")[1]
        assert r["found"] and r["id"] == 13 and r["code"] == "LPQPEEL2"
        code, r = call("/api/device-match", {"original_id": "dev1", "hotel_id": 3})
        assert code == 200 and r["best_hotel_id"] == 4 and not r["ok"]
        # changing the hotel of a saved scanner needs the admin password
        code, r = call("/api/device-save", {"original_id": "dev1", "hotel_id": 3})
        assert code == 400 and "admin password" in r["error"]
        code, r = call("/api/device-save", {"original_id": "dev1", "hotel_id": 3, "admin_password": "s3cret"})
        assert code == 200 and eng.cfg.devices[0].hotel_id == 3
    finally:
        urllib.request.install_opener(urllib.request.build_opener())
        srv.shutdown()


def test_scans_held_when_no_hotel(cfg):
    cfg.devices[0].hotel_id = None
    eng, cloud = make(cfg)
    ok, msg = eng.run("download_attendance")
    assert ok and "has no hotel" in msg and not cloud.punches


# ---- cluster: several hotels, several computers -------------------------------------------
def test_cluster_employee_plan(cfg):
    cfg.devices[0].shared_hotel_ids = [1]                 # scanner of hotel 4, also used by hotel 1 staff
    staff = [Employee("a", "1001", "Own hotel", 4), Employee("b", "2001", "Cluster hotel", 1),
             Employee("c", "3001", "Other hotel", 3),
             Employee("d", "5555", "Dup own", 4), Employee("e", "5555", "Dup cluster", 1),
             Employee("f", "7777", "Dup A", 1, active=True), Employee("g", "7777", "Dup B", 5)]
    eng, _ = make(cfg, FakeCloud(employees=staff))
    eng.cfg.hotel_id = None
    cfg.jobs["download_employees"].options["send_to_scanners"] = False
    assert eng.run("download_employees")[0]
    eng.refresh_device_users(cfg.devices[0])
    plan = {r["employee_no"]: r for r in eng.employee_plan(cfg.devices[0])}
    assert plan["2001"]["change"] == "add" and plan["2001"]["hotel_id"] == 1     # cluster staff go on the scanner
    assert "3001" not in plan                                                      # other hotels do not
    assert plan["5555"]["hotel_id"] == 4                                           # own hotel wins a duplicate
    assert "7777" in plan and plan["7777"]["hotel_id"] == 1                        # hotel 5 isn't in this cluster


def test_cluster_same_number_conflict_is_not_uploaded(cfg):
    cfg.devices[0].shared_hotel_ids = [1, 3]
    staff = [Employee("f", "7777", "Dup A", 1), Employee("g", "7777", "Dup B", 3)]
    eng, _ = make(cfg, FakeCloud(employees=staff))
    eng.run("download_employees")
    ok, msg = eng.run("upload_employees")
    plan = {r["employee_no"]: r["change"] for r in eng.employee_plan(cfg.devices[0])}
    assert plan["7777"] == "conflict"
    assert "7777" not in {u["user_id"] for u in eng.store.device_users("dev1")}


def test_cluster_device_rows_carry_owner_and_shared_hotels(cfg):
    cfg.devices[0].shared_hotel_ids = [1]
    eng, cloud = make(cfg)
    eng.run("upload_attendance")
    row = cloud.devices["dev1"]
    assert row["shared_hotel_ids"] == [1] and row["agent_id"] == eng.agent_id
    assert eng.agent_id == eng.agent_id                    # stable for this installation


def test_new_scanner_ids_are_unique_per_installation(cfg):
    eng, _ = make(cfg, FakeCloud(employees=STAFF))
    app = App(eng, Scheduler(eng))
    a = app._device_dict({"name": "Main entrance", "brand": "zkteco", "host": "1.2.3.4", "hotel_id": 4})
    b = app._device_dict({"name": "Main entrance", "brand": "zkteco", "host": "1.2.3.5", "hotel_id": 4})
    assert a["id"].startswith("h4-main-entrance-") and a["id"] != b["id"]


def test_download_employees_needs_a_hotel(cfg):
    cfg.devices[0].hotel_id = None
    eng, _ = make(cfg)
    eng.cfg.hotel_id = None
    ok, msg = eng.run("download_employees")
    assert not ok and "No hotel set" in msg


def test_key_saved_in_app_is_used_without_restart(cfg, monkeypatch):
    """Bug 18 Dec 2026: the key saved with 'Save & test connection' kept showing 'Not set up yet'
    until the app was restarted, because the connection was built from the settings loaded at start."""
    from talio_interface.engine import Engine
    from talio_interface.store import Store
    raw = yaml.safe_load(cfg.path.read_text())
    raw["supabase"] = {"url": "https://example.supabase.co", "key": ""}
    cfg.path.write_text(yaml.safe_dump(raw))
    cfg = cfgmod.load(cfg.path)
    eng = Engine(cfg, Store(cfg.data_dir / "k.db"))            # real Talio connection, no fake
    app = App(eng, Scheduler(eng))
    assert "Not set up yet" in app.server_status()["error"]
    from talio_interface.cloud import Cloud
    monkeypatch.setattr(Cloud, "ping", lambda self: True)       # no network in tests
    st = app.update_cloud("", "sb_secret_TEST_0123456789abcdef")
    assert st["ok"] and st["key_set"], st
    assert eng.cloud.s.headers["apikey"] == "sb_secret_TEST_0123456789abcdef"
