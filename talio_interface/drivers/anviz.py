"""Anviz scanners over the TC_B communication protocol (TCP port 5010).

Frame layout follows the open implementations of the protocol (e.g. github.com/coyotevz/anviz, BSD):
  STX(0xA5) | device code (4, big-endian) | command | data length (2, BE) | data | CRC-16 (2, little-endian)
CRC is CRC-16/MCRF4XX: reflected poly 0x8408, init 0xFFFF, no final xor.
Test on your model before relying on it: Anviz firmware differs between models.
"""
from __future__ import annotations

import socket
import struct
from datetime import datetime, timedelta
from typing import Optional

from ..models import Punch
from .base import ATTENDANCE, INFO, SET_TIME, Driver

STX = 0xA5
CMD_GET_TIME, CMD_SET_TIME = 0x38, 0x39
CMD_RECORD_INFO, CMD_DOWNLOAD, CMD_CLEAR = 0x3C, 0x40, 0x4E
EPOCH = datetime(2000, 1, 2)   # devices count seconds from 2000-01-02 00:00 local time
RECORD_SIZE = 14
VERIFY = {0: "fingerprint", 1: "fingerprint", 2: "password", 3: "card"}

_TABLE = []
for _i in range(256):
    _c = _i
    for _ in range(8):
        _c = (_c >> 1) ^ 0x8408 if _c & 1 else _c >> 1
    _TABLE.append(_c)


def crc16(data: bytes) -> bytes:
    crc = 0xFFFF
    for b in data:
        crc = (crc >> 8) ^ _TABLE[(crc ^ b) & 0xFF]
    return struct.pack("<H", crc)


def build_frame(device_code: int, cmd: int, data: bytes = b"") -> bytes:
    body = bytes([STX]) + struct.pack(">LBH", device_code, cmd, len(data)) + bytes(data)
    return body + crc16(body)


def parse_record(r: bytes) -> tuple[str, datetime, int, int]:
    uid = int.from_bytes(r[0:5], "big")
    secs = int.from_bytes(r[5:9], "big")
    return str(uid), EPOCH + timedelta(seconds=secs), r[9], r[10]


class AnvizError(RuntimeError):
    pass


class AnvizDriver(Driver):
    brand = "anviz"
    capabilities = frozenset({ATTENDANCE, SET_TIME, INFO})

    def __init__(self, dev, sock_factory=None):
        super().__init__(dev)
        self.sock = None
        self._factory = sock_factory or (lambda: socket.create_connection(
            (dev.host, dev.port or 5010), timeout=int(dev.options.get("timeout", 15))))
        self.mode = str(dev.options.get("records", "new"))    # 'new' or 'all'
        self._downloaded_new = 0

    def connect(self):
        self.sock = self._factory()

    def close(self):
        if self.sock:
            self.sock.close()
            self.sock = None

    def _recv(self, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise AnvizError("Connection closed by device")
            buf += chunk
        return buf

    def call(self, cmd: int, data: bytes = b"") -> bytes:
        code = int(self.dev.device_number)
        self.sock.sendall(build_frame(code, cmd, data))
        while True:
            head = self._recv(9)
            if head[0] != STX:
                raise AnvizError("Bad response start byte")
            dev_code, ack, ret, length = struct.unpack(">LBBH", head[1:])
            payload = self._recv(length)
            crc = self._recv(2)
            if crc16(head + payload) != crc:
                raise AnvizError("Checksum error")
            if ack == 0xDF:          # real-time record pushed by the device; not our answer
                continue
            if dev_code != code or ack != (cmd + 0x80) & 0xFF:
                raise AnvizError("Unexpected response")
            if ret != 0:
                raise AnvizError(f"Device returned error code {ret}")
            return payload

    def record_info(self) -> dict:
        d = self.call(CMD_RECORD_INFO)
        vals = [int.from_bytes(d[i:i + 3], "big") for i in range(0, min(len(d), 18), 3)]
        names = ["users", "fingerprints", "passwords", "cards", "records", "new_records"]
        return dict(zip(names, vals))

    def fetch_attendance(self, since: Optional[datetime]) -> list[Punch]:
        info = self.record_info()
        total = info.get("new_records" if self.mode == "new" else "records", 0)
        first, out, got = (2 if self.mode == "new" else 1), [], 0
        while got < total:
            n = min(25, total - got)
            data = self.call(CMD_DOWNLOAD, bytes([first if got == 0 else 0, n]))
            count = data[0] if data else 0
            if count == 0:
                break
            for i in range(count):
                rec = data[1 + i * RECORD_SIZE: 1 + (i + 1) * RECORD_SIZE]
                if len(rec) < RECORD_SIZE:
                    break
                uid, naive, bkp, rtype = parse_record(rec)
                at = self.localize(naive)
                if since and at < since and self.mode != "new":
                    continue
                out.append(Punch(device_id=self.dev.id, user_id=uid, at=at,
                                 direction={0: "in", 1: "out"}.get(rtype & 0x7F),
                                 verify=VERIFY.get(bkp, str(bkp)), raw={"backup": bkp, "type": rtype}))
            got += count
        self._downloaded_new = got if self.mode == "new" else 0
        return out

    def ack_attendance(self, punches):
        """Clear the device's 'new record' flags only after the records are stored locally."""
        n = self._downloaded_new
        if n > 0:
            self.call(CMD_CLEAR, bytes([2]) + n.to_bytes(3, "big"))
            self._downloaded_new = 0

    def set_time(self, now: datetime):
        t = now.astimezone(self.tz)
        self.call(CMD_SET_TIME, bytes([t.year - 2000, t.month, t.day, t.hour, t.minute, t.second]))

    def info(self) -> dict:
        d = super().info()
        try:
            y, m, dd, h, mi, s = self.call(CMD_GET_TIME)[:6]
            dt = self.localize(datetime(2000 + y, m, dd, h, mi, s))
            d["device_time"] = dt.isoformat()
            d["time_diff_seconds"] = round((dt - datetime.now(self.tz)).total_seconds())
            d.update(self.record_info())
        except Exception as e:
            d["error"] = str(e)
        return d
