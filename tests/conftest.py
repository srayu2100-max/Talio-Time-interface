import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from talio_interface import config as cfgmod  # noqa: E402

BASE = """
site_name: Test
timezone: Asia/Bangkok
supabase: {url: "https://example.supabase.co", key: "sb_secret_test"}
data_dir: ./data
devices:
  - {id: dev1, name: Demo One, brand: demo, hotel_id: 4, demo_users: ["1001", "1002"]}
jobs:
  upload_attendance: {enabled: true, every_minutes: 5, after_download: true}
"""


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))      # never write into a real Documents folder
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("TALIO_LICENCE_TEST_DIR", str(tmp_path / "talio"))      # never the real licence folder
    p = tmp_path / "config.yaml"
    p.write_text(BASE, encoding="utf-8")
    return cfgmod.load(p)


class FakeCloud:
    """Stands in for Supabase: remembers what was sent and mimics the matching trigger."""

    def __init__(self, employees=None, known=("1001",)):
        self.devices, self.punches, self.device_users, self.templates_rows = {}, {}, {}, []
        self.known = set(known)
        self._employees = employees or []

    def ping(self):
        return True

    def upsert_devices(self, rows):
        for r in rows:
            self.devices[r["id"]] = r

    def push_punches(self, rows):
        for r in rows:
            k = (r["device_id"], r["device_user_id"], r["punched_at"])
            if k not in self.punches:
                self.punches[k] = "posted" if r["device_user_id"] in self.known else "unmatched"

    def punch_statuses(self, device_ids, since):
        return {k: v for k, v in self.punches.items() if k[0] in device_ids and k[2] >= since}

    def employees(self, hotels):
        return list(self._employees)

    extra_hotels: list = []      # hotels "added in Talio" during a test

    def hotels(self):
        return [{"id": 3, "code": "PLP", "name": "Pullman Luang Prabang", "active": True},
                {"id": 4, "name": "So Sofitel Huhain", "active": False}] + list(self.extra_hotels)

    def replace_device_users(self, device_id, rows):
        self.device_users[device_id] = rows

    def upsert_templates(self, rows):
        self.templates_rows += rows

    def templates(self, hotel_id, brand):
        return [r for r in self.templates_rows if r["hotel_id"] == hotel_id and r["device_brand"] == brand]
