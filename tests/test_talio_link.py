"""Talio Support tickets from Talio Time."""
import json

import pytest

from talio_interface import talio_link

from .test_engine import make
from .test_safety import _serve


def test_ticket_number_like_talio_support():
    # same numbers as Talio's lib/tickets.ts hash4 (checked against Node)
    assert [talio_link._hash4(s) for s in ("tt-mabc123xyz9", "a", "")] == ["D6LL", "WI7G", "NTFP"]
    tid, tno = talio_link.new_ticket(None)
    assert tid.startswith("tt-") and tno.startswith("DEV-") and tno.endswith(talio_link._hash4(tid))


def test_diagnostics_never_hold_the_secret_key(cfg):
    cfg.supabase_key = "sb_secret_DO_NOT_LEAK_123456"
    eng, _ = make(cfg)
    eng.note("error", "boom with sb_secret_DO_NOT_LEAK_123456 inside")
    d = talio_link.diagnostics(eng, {"state": "none", "install": talio_link.install_id()})
    assert "DO_NOT_LEAK" not in d and "[secret key]" in d and "Scanners:" in d


def test_open_list_and_reply_ticket_through_the_app(cfg):
    eng, cloud = make(cfg)
    sent = []
    cloud.ticket_open = lambda t: (sent.append(t), {"ok": True, "ticket": t["ticket"], "id": t["id"], "mailed": True})[1]
    cloud.tickets = lambda inst: [{"id": sent[0]["id"], "ticket": sent[0]["ticket"], "status": "Open", "thread": []}] if sent else []
    replies = []
    cloud.ticket_reply = lambda inst, tid, note, name: (replies.append((inst, tid, note)), {"ok": True, "reopened": False})[1]
    srv, call = _serve(eng)
    try:
        code, r = call("/api/support/ticket", {"topic": "Scanner or fingerprint problem", "priority": "High",
                                               "where": "Devices", "message": "Scanner offline since 8am", "diagnostics": True})
        assert code == 200 and r["ticket"].startswith("DEV-")
        t = sent[0]
        assert t["install"] == talio_link.install_id() and t["priority"] == "High" and "Scanners:" in t["diagnostics"]
        code, r = call("/api/support/tickets")
        assert code == 200 and r["tickets"][0]["ticket"] == t["ticket"]
        listing = r
        code, r = call("/api/support/reply", {"id": t["id"], "note": "Restarted, still offline"})
        assert code == 200 and replies[0][1:] == (t["id"], "Restarted, still offline")
        assert listing["install"] == t["install"] and "Scanner or fingerprint problem" in listing["topics"]
    finally:
        srv.shutdown()
