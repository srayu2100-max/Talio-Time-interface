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
        {"device_id": "d", "device_user_id": "1", "punched_at": "2026-12-13T07:56:00+07:00", "status": "posted"}])
    got = c.punch_statuses(["d"], "2026-12-10T00:00:00+00:00")
    assert got == {("d", "1", "2026-12-13T00:56:00+00:00"): "posted"}
    assert calls[-1]["q"]["device_id"] == 'in.("d")' and calls[-1]["q"]["punched_at"].startswith("gte.")


def test_employees_mapping(stub):
    c, calls, replies = stub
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
