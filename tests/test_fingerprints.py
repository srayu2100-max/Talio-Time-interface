"""Fingerprints and faces always go to, and come from, the right hotel."""
from talio_interface.drivers import demo
from talio_interface.models import Employee, Template

from .conftest import FakeCloud
from .test_engine import make


def _put(dev_id, user_id, data=b"F1"):
    demo._STATE[dev_id]["templates"].append(Template(user_id, "finger", 0, data, 1))


def test_backup_goes_to_each_persons_own_hotel(cfg):
    """A scanner of hotel 4 shared with hotel 1: hotel-1 staff are backed up under hotel 1, not hotel 4."""
    cfg.devices[0].shared_hotel_ids = [1]
    cfg.devices[0].options["demo_users"] = ["1001", "2001", "9999"]
    staff = [Employee("a", "1001", "Own", 4), Employee("b", "2001", "Cluster", 1)]
    eng, cloud = make(cfg, FakeCloud(employees=staff))
    eng.cfg.hotel_id = None
    eng.run("download_employees")
    eng.refresh_device_users(cfg.devices[0])
    for u in ("1001", "2001", "9999"):
        _put("dev1", u)
    ok, msg = eng.run("backup_templates")
    assert ok, msg
    where = {r["device_user_id"]: r["hotel_id"] for r in cloud.templates_rows}
    assert where == {"1001": 4, "2001": 1, "9999": 4}       # 9999 isn't in Talio: kept under the scanner's hotel


def test_same_number_in_two_hotels_is_never_backed_up_or_copied(cfg):
    cfg.devices[0].shared_hotel_ids = [1, 3]
    cfg.devices[0].options["demo_users"] = ["7777"]
    staff = [Employee("a", "7777", "Person in hotel 1", 1), Employee("b", "7777", "Person in hotel 3", 3)]
    cloud = FakeCloud(employees=staff)
    eng, _ = make(cfg, cloud)
    eng.cfg.hotel_id = None
    eng.run("download_employees")
    eng.refresh_device_users(cfg.devices[0])
    _put("dev1", "7777")
    ok, msg = eng.run("backup_templates")
    assert ok and "7777" in msg and not cloud.templates_rows
    # someone else's fingerprint for 7777 in hotel 3 is not copied onto this scanner either
    demo._STATE["dev1"]["templates"].clear()
    cloud.templates_rows.append({"hotel_id": 3, "device_user_id": "7777", "kind": "finger", "finger_index": 0,
                                 "template": "RjE=", "valid": 1, "device_brand": "demo"})
    ok, msg = eng.run("restore_templates")
    assert ok and "7777" in msg and not demo._STATE["dev1"]["templates"]


def test_restore_takes_fingerprints_only_from_the_persons_hotel(cfg):
    cfg.devices[0].shared_hotel_ids = [1]
    cfg.devices[0].options["demo_users"] = ["1001"]
    cloud = FakeCloud(employees=[Employee("a", "1001", "Own", 4)])
    eng, _ = make(cfg, cloud)
    eng.cfg.hotel_id = None
    eng.run("download_employees")
    # hotel 1 has a different person's fingerprint stored under the same number
    cloud.templates_rows.append({"hotel_id": 1, "device_user_id": "1001", "kind": "finger", "finger_index": 0,
                                 "template": "T1RIRVI=", "valid": 1, "device_brand": "demo"})
    ok, msg = eng.run("restore_templates")
    assert ok and "for 0 staff" in msg and not demo._STATE["dev1"]["templates"]
    cloud.templates_rows.append({"hotel_id": 4, "device_user_id": "1001", "kind": "finger", "finger_index": 0,
                                 "template": "T1dO", "valid": 1, "device_brand": "demo"})
    ok, msg = eng.run("restore_templates")
    assert ok and "for 1 staff" in msg
    assert [t.data for t in demo._STATE["dev1"]["templates"]] == [b"OWN"]


def test_nothing_moves_until_the_hotel_is_confirmed(cfg):
    cfg.devices[0].hotel_confirmed = False
    eng, cloud = make(cfg)
    eng.run("download_employees")
    eng.refresh_device_users(cfg.devices[0])
    _put("dev1", "1001")
    cloud.templates_rows.append({"hotel_id": 4, "device_user_id": "1003", "kind": "finger", "finger_index": 0,
                                 "template": "RjE=", "valid": 1, "device_brand": "demo"})
    for job in ("backup_templates", "restore_templates", "upload_employees", "upload_device_users"):
        ok, msg = eng.run(job)
        assert ok and "not confirmed" in msg, (job, msg)
    assert len(cloud.templates_rows) == 1 and not cloud.device_users
    assert [t.user_id for t in demo._STATE["dev1"]["templates"]] == ["1001"]


def test_wrong_scanner_gets_no_staff_or_fingerprints(cfg):
    cfg.devices[0].serial = "LOCKED-123"                 # demo scanner answers DEMO-dev1
    eng, cloud = make(cfg)
    eng.run("download_employees")
    for job in ("upload_employees", "backup_templates", "restore_templates", "upload_device_users"):
        ok, msg = eng.run(job)
        assert not ok and "different scanner" in msg, (job, msg)
    assert not cloud.templates_rows and not cloud.device_users
