"""The backup folder: daily attendance files and nightly database copies."""
import csv
import sqlite3
from datetime import datetime, timedelta

from .test_engine import make


def test_attendance_file_per_day_after_download(cfg):
    eng, _ = make(cfg)
    assert cfg.backup_folder == cfg.data_dir / "backup"        # no Documents folder in the test home
    eng.run("download_attendance")
    eng.run("download_attendance")                           # the same scans again: file has no duplicates
    today = datetime.now(cfg.tz).date()
    f = cfg.backup_folder / f"{today:%Y}" / f"{today:%m}" / f"TA_{today.isoformat()}.csv"
    rows = list(csv.reader(open(f, encoding="utf-8-sig")))
    assert rows[0][0] == "employee_no"
    n_db = len(eng.store.punches_between_local(today.isoformat(), (today + timedelta(days=1)).isoformat()))
    assert len(rows) - 1 == n_db > 0
    assert len({tuple(r) for r in rows[1:]}) == len(rows) - 1


def test_database_copy_and_old_ones_removed(cfg):
    eng, _ = make(cfg)
    eng.run("download_attendance")
    old = cfg.backup_folder / "Database" / "talio-interface-2020-01-01.db"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"x")
    ok, msg = eng.run("backup_database")
    assert ok, msg
    today = datetime.now(cfg.tz).date()
    copy = cfg.backup_folder / "Database" / f"talio-interface-{today.isoformat()}.db"
    n = sqlite3.connect(copy).execute("select count(*) from punches").fetchone()[0]
    assert n == eng.store.find_punches()[1] > 0
    assert not old.exists() and "older than 30 days removed" in msg


def test_attendance_files_can_be_turned_off(cfg):
    cfg.backup_attendance = False
    eng, _ = make(cfg)
    eng.run("download_attendance")
    assert not list(cfg.backup_folder.rglob("TA_*.csv"))
    cfg.backup_logs = False
    import shutil
    shutil.rmtree(cfg.backup_folder)
    eng.run("download_attendance")
    assert not cfg.backup_folder.exists()


def test_upload_log_and_activity_log(cfg):
    eng, cloud = make(cfg)
    eng.run("download_attendance")                    # downloads and uploads straight away
    now = datetime.now(cfg.tz)
    logs = cfg.backup_folder / "Logs" / f"{now:%Y}" / f"{now:%m}"
    up = list(csv.reader(open(logs / f"upload_{now:%Y-%m-%d}.csv", encoding="utf-8-sig")))
    assert up[0][:2] == ["uploaded_at", "employee_no"] and len(up) - 1 == len(cloud.punches) > 0
    eng.run("upload_attendance")                      # nothing new: no duplicate lines
    assert len(list(csv.reader(open(logs / f"upload_{now:%Y-%m-%d}.csv", encoding="utf-8-sig")))) == len(up)
    act = (logs / f"activity_{now:%Y-%m-%d}.txt").read_text(encoding="utf-8-sig")
    assert "Attendance: scanner" in act and "sent" in act
