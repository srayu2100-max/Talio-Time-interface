"""The Talio licence in Talio Time (owner, 23 Dec 2026: "make all the apps communicate with the licence control").

Talio Time reads time.lic from the Talio licence folder, checks it with Talio's public keys (plain Python, no internet),
shows it on the console (GET /api/status, Settings › Licence), loads a licence file (POST /api/licence) and reports this
install to the Talio Licensing Portal. Files are signed here with a test key the module is told to trust.
"""
import base64
import hashlib
import json
import secrets
import threading
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from talio_interface import talio_licence as lic
from talio_interface.console import App, make_handler
from talio_interface.scheduler import Scheduler
from .test_engine import make


def _keypair():
    d = secrets.randbelow(lic._N - 1) + 1
    q = lic._mul(d, lic._G)
    b = lambda n: base64.urlsafe_b64encode(n.to_bytes(32, "big")).rstrip(b"=").decode()
    return d, {"kty": "EC", "crv": "P-256", "x": b(q[0]), "y": b(q[1])}


def _sign(d, record):
    payload = base64.urlsafe_b64encode(json.dumps(record).encode()).rstrip(b"=").decode()
    e = int.from_bytes(hashlib.sha256(payload.encode()).digest(), "big")
    while True:
        k = secrets.randbelow(lic._N - 1) + 1
        r = lic._mul(k, lic._G)[0] % lic._N
        s = pow(k, -1, lic._N) * (e + r * d) % lic._N
        if r and s:
            break
    return json.dumps({"talio_licence": 1, "payload": payload, "sig": base64.urlsafe_b64encode(r.to_bytes(32, "big") + s.to_bytes(32, "big")).rstrip(b"=").decode()})


@pytest.fixture
def key(tmp_path, monkeypatch):
    monkeypatch.setenv("TALIO_LICENCE_TEST_DIR", str(tmp_path / "talio"))
    d, jwk = _keypair()
    monkeypatch.setattr(lic.read_licence, "__defaults__", (None, [jwk]))
    return d


TIME = {"v": 1, "app": 1, "id": "TAP-2026-000002", "product": "time", "customer": "Talio Hotel 1", "place": 0, "count": "company",
        "devices": None, "issued": "2026-12-23", "expires": None, "type": "perpetual"}


def test_console_shows_and_loads_the_licence(cfg, key, monkeypatch):
    eng, _ = make(cfg)
    app = App(eng, Scheduler(eng))
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def post(p, body):
        req = urllib.request.Request(base + p, json.dumps(body).encode(), {"Content-Type": "application/json", "X-Talio": "1"}, method="POST")
        return json.load(urllib.request.urlopen(req))
    try:
        st = json.load(urllib.request.urlopen(base + "/api/status"))
        assert st["licence"]["state"] == "none" and "No licence file" in st["licence"]["message"]
        bad = post("/api/licence", {"text": "hello"})
        assert not bad["ok"] and "not a Talio licence" in bad["message"]
        other = post("/api/licence", {"text": _sign(key, {**TIME, "product": "tplay"})})
        assert not other["ok"] and "not for Talio Time" in other["message"]
        good = post("/api/licence", {"text": _sign(key, TIME)})
        assert good["ok"] and good["licence"]["state"] == "licensed" and good["licence"]["id"] == "TAP-2026-000002"
        assert json.load(urllib.request.urlopen(base + "/api/status"))["licence"]["customer"] == "Talio Hotel 1"
        html = urllib.request.urlopen(base + "/").read().decode()
        assert "function licCard" in html and "/api/licence" in html
    finally:
        srv.shutdown()


def test_reports_the_install_with_the_site_name(cfg, key, monkeypatch):
    eng, _ = make(cfg)
    app = App(eng, Scheduler(eng))
    sent = []
    monkeypatch.setattr(lic, "check_in", lambda body, url=None, timeout=8: (sent.append(body), {"ok": True, "state": "licensed", "licence": "TAP-2026-000002"})[1])
    lic.save_licence("time", _sign(key, TIME))
    runner = app.start_licence()
    for _ in range(50):
        if runner.status().get("checkin"):
            break
        threading.Event().wait(0.05)
    runner.stop()
    assert sent and sent[0]["product"] == "time" and sent[0]["site"] == "Test" and sent[0]["licence"].startswith("{")
    assert app.licence_state()["checkin"]["ok"] and app.licence_state()["state"] == "licensed"


def test_no_licence_check_when_switched_off(cfg, monkeypatch):
    monkeypatch.setenv("TALIO_NO_LICENCE", "1")
    eng, _ = make(cfg)
    assert App(eng, Scheduler(eng)).start_licence() is None
