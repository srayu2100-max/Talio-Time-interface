"""Checks the exact REST calls sent to Supabase (PostgREST) using a local stub server."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

from talio_interface.cloud import Cloud, CloudError


@pytest.fixture
def stub():
    calls, replies = [], {}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _do(self):
            n = int(self.headers.get("Content-Length") or 0)
            u = urlparse(self.path)
            calls.append({"method": self.command, "path": u.path, "q": {k: v[0] for k, v in parse_qs(u.query).items()},
                          "h": dict(self.headers), "body": json.loads(self.rfile.read(n)) if n else None})
            code, body = replies.get((self.command, u.path), (201 if self.command == "POST" else 200, []))
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_DELETE = _do

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    c = Cloud("https://x", "sb_secret_abc")
    c.base = f"http://127.0.0.1:{srv.server_address[1]}/rest/v1"
    yield c, calls, replies
    srv.shutdown()


def test_push_punches_shape(stub):
    c, calls, _ = stub
    c.push_punches([{"device_id": "d", "device_user_id": "1", "punched_at": "2026-12-13T00:56:00+00:00"}])
    k = calls[-1]
    assert k["method"] == "POST" and k["path"] == "/rest/v1/device_punch"
    assert k["q"]["on_conflict"] == "device_id,device_user_id,punched_at"
    assert "resolution=ignore-duplicates" in k["h"]["Prefer"]
    assert k["h"]["apikey"] == "sb_secret_abc" and "Authorization" not in k["h"]   # new-style key


def test_statuses_normalise_timestamps(stub):
    c, calls, replies = stub
    replies[("GET", "/rest/v1/device_punch")] = (200, [
        {"device_id": "d", "device_user_id": "1", "punched_at": "2026-12-13T07:56:00+07:00", "status": "posted",
         "clock_note": "In Talio: clock-in 07:56 on 2026-12-13"}])
    got = c.punch_statuses(["d"], "2026-12-10T00:00:00+00:00")
    assert got == {("d", "1", "2026-12-13T00:56:00+00:00"): ("posted", "In Talio: clock-in 07:56 on 2026-12-13")}
    assert "clock_note" in calls[-1]["q"]["select"]
    assert calls[-1]["q"]["device_id"] == 'in.("d")' and calls[-1]["q"]["punched_at"].startswith("gte.")


def test_employees_mapping(stub):
    c, calls, replies = stub
    replies[("POST", "/rest/v1/rpc/time_interface_staff")] = (404, {"message": "Could not find the function public.time_interface_staff"})
    replies[("GET", "/rest/v1/employee")] = (200, [
        {"id": "e1", "employee_no": " 630119 ", "full_name": "A", "hotel_id": 4, "position": "Chef",
         "active": True, "left_on": None, "department": {"name": "Kitchen"}},
        {"id": "e2", "employee_no": "1", "full_name": "B", "hotel_id": 4, "position": None,
         "active": True, "left_on": "2026-11-30", "department": None}])
    emps = c.employees([4])
    assert emps[0].employee_no == "630119" and emps[0].department == "Kitchen" and emps[0].active
    assert emps[1].active is False                              # has a leaving date
    assert calls[-1]["q"]["hotel_id"] == 'in.("4")' and "department(name)" in calls[-1]["q"]["select"]


def test_errors_are_clear(stub):
    c, calls, replies = stub
    replies[("GET", "/rest/v1/time_device")] = (401, {"message": "bad key"})
    with pytest.raises(CloudError, match="refused the key"):
        c.ping()
    replies[("GET", "/rest/v1/time_device")] = (404, {"message": 'relation "public.time_device" does not exist'})
    with pytest.raises(CloudError, match="migrations"):
        c.ping()


def test_employees_from_talio_hr_list(stub):
    """Staff come from Talio's live HR list (time_interface_staff) when the database has it."""
    c, calls, replies = stub
    replies[("POST", "/rest/v1/rpc/time_interface_staff")] = (200, [
        {"id": "h90t", "employee_no": "PUL0001", "full_name": "Malai Maneecharoenlap", "hotel_id": 3,
         "position": "PC Manager", "department": "HR", "active": True, "left_on": None, "source": "talio"}])
    got = c.employees([3])
    assert calls[-1]["body"] == {"p_hotel_ids": [3]}
    assert [(e.employee_no, e.hotel_id, e.department, e.active) for e in got] == [("PUL0001", 3, "HR", True)]


def test_employees_fall_back_to_table(stub):
    c, calls, replies = stub
    replies[("POST", "/rest/v1/rpc/time_interface_staff")] = (404, {
        "code": "PGRST202", "message": "Could not find the function public.time_interface_staff(p_hotel_ids)"})
    replies[("GET", "/rest/v1/employee")] = (200, [
        {"id": "a", "employee_no": "SOF0001", "full_name": "A", "hotel_id": 0, "position": "", "active": True,
         "left_on": None, "department": {"name": "FO"}}])
    got = c.employees([0])
    assert calls[-1]["path"] == "/rest/v1/employee" and got[0].employee_no == "SOF0001"
