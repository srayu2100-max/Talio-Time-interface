from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from talio_interface import config as cfgmod
from talio_interface.config import JobConfig
from talio_interface.drivers import anviz, zkteco
from talio_interface.drivers.hikvision import posix_tz
from talio_interface.models import Punch
from talio_interface.scheduler import next_run
from talio_interface.store import Store

TZ = ZoneInfo("Asia/Bangkok")


def test_config_defaults(cfg):
    assert cfg.devices[0].port == 0 and cfg.devices[0].hotel_id == 4
    assert cfg.jobs["upload_attendance"].every_minutes == 5 and cfg.jobs["upload_attendance"].at == []
    assert cfg.jobs["time_sync"].at == ["23:00"]
    assert cfg.jobs["upload_attendance"].options["after_download"] is True


@pytest.mark.parametrize("bad,msg", [
    ("devices: [{id: a, brand: nope}]", "brand"),
    ("devices: [{id: a, brand: zkteco}]", "host"),
    ("jobs: {time_sync: {at: ['25:00']}}", "HH:MM"),
    ("jobs: {nonsense: {}}", "unknown job"),
    ("timezone: Mars/Base", "timezone"),
])
def test_config_errors(tmp_path, bad, msg):
    with pytest.raises(cfgmod.ConfigError, match=msg):
        cfgmod.check_text(bad, tmp_path / "c.yaml")


def test_next_run_at_times_and_days():
    j = JobConfig("x", "x", True, at=["06:10", "18:10"], days=["mon", "tue", "wed", "thu", "fri", "sat", "sun"])
    now = datetime(2026, 12, 13, 7, 0, tzinfo=TZ)
    assert next_run(j, now) == datetime(2026, 12, 13, 18, 10, tzinfo=TZ)
    assert next_run(j, datetime(2026, 12, 13, 19, 0, tzinfo=TZ)) == datetime(2026, 12, 14, 6, 10, tzinfo=TZ)
    j.days = ["mon"]   # 2026-12-13 is a Sunday
    assert next_run(j, now) == datetime(2026, 12, 14, 6, 10, tzinfo=TZ)


def test_next_run_every_minutes():
    j = JobConfig("x", "x", True, every_minutes=5, days=list(cfgmod.DAYS))
    now = datetime(2026, 12, 13, 7, 0, tzinfo=TZ)
    assert next_run(j, now, now) == now + timedelta(minutes=5)
    assert next_run(JobConfig("x", "x", False, every_minutes=5), now) is None


def test_fit_name_utf8():
    assert zkteco.fit_name("Somchai Panbun") == "Somchai Panbun"
    thai = "สมชาย ปานบุญ"          # 3 bytes per Thai letter
    out = zkteco.fit_name(thai)
    assert len(out.encode()) <= 24 and thai.startswith(out)


def test_hik_posix_tz():
    assert posix_tz(timedelta(hours=7)) == "CST-7:00:00"
    assert posix_tz(timedelta(hours=-5, minutes=-30)) == "CST+5:30:00"


def test_anviz_crc_and_frame():
    # CRC-16/MCRF4XX check value for "123456789" is 0x6F91
    assert anviz.crc16(b"123456789") == (0x6F91).to_bytes(2, "little")
    f = anviz.build_frame(1, 0x38)
    assert f[:8] == bytes([0xA5, 0, 0, 0, 1, 0x38, 0, 0]) and len(f) == 10


class FakeSock:
    def __init__(self, replies):
        self.replies, self.sent, self.buf = list(replies), [], b""

    def sendall(self, data):
        self.sent.append(data)
        self.buf += self.replies.pop(0)

    def recv(self, n):
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def close(self):
        pass


def reply(cmd, data, code=1):
    body = bytes([0xA5]) + code.to_bytes(4, "big") + bytes([cmd + 0x80, 0]) + len(data).to_bytes(2, "big") + data
    return body + anviz.crc16(body)


def test_anviz_download_new_records(cfg):
    dev = cfgmod.DeviceConfig(id="a1", name="A", brand="anviz", host="x", port=5010, timezone="Asia/Bangkok")
    info = b"".join(n.to_bytes(3, "big") for n in (5, 5, 0, 0, 10, 2))
    secs = int((datetime(2026, 12, 13, 7, 56) - anviz.EPOCH).total_seconds())
    rec = (630119).to_bytes(5, "big") + secs.to_bytes(4, "big") + bytes([0, 1]) + b"\0\0\0"
    sock = FakeSock([reply(0x3C, info), reply(0x40, bytes([1]) + rec), reply(0x40, bytes([1]) + rec),
                     reply(0x4E, b"\0\0\2")])
    d = anviz.AnvizDriver(dev, sock_factory=lambda: sock)
    with d:
        ps = d.fetch_attendance(None)
        d.ack_attendance(ps)
    assert len(ps) == 2 and ps[0].user_id == "630119" and ps[0].direction == "out"
    assert ps[0].at == datetime(2026, 12, 13, 7, 56, tzinfo=TZ)
    assert sock.sent[1][6:9] == bytes([0, 2, 2])         # first download asks for NEW records
    assert sock.sent[-1][5] == 0x4E                       # new flags cleared after storing


def test_store_dedupe_and_status(tmp_path):
    s = Store(tmp_path / "t.db")
    p = Punch("d", "1", datetime(2026, 12, 13, 8, 0, tzinfo=TZ), None, "fingerprint")
    assert s.add_punches([p, p]) == 1
    assert s.add_punches([p]) == 0
    assert s.waiting_count() == 1
    s.mark_uploaded([p.key])
    s.set_cloud_status([("posted",) + p.key])
    rows, total = s.find_punches("2026-12-13", "2026-12-13")
    assert total == 1 and rows[0]["cloud_status"] == "posted"
    assert s.punch_counts("2026-12-13")["posted"] == 1
