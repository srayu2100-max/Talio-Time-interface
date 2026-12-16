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
        assert call("/api/hotel-check?code=4")[1] == {"found": True, "id": 4, "name": "So Sofitel Huhain",
                                                      "active": False}
        assert call("/api/hotel-check?code=99")[1]["found"] is False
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
