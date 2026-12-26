"""The app only installs an update whose file matches the release checksum."""
import hashlib
import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from talio_interface import updater


@pytest.fixture
def gh(monkeypatch):
    files = {}

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            body = files.get(self.path)
            if body is None:
                self.send_response(404); self.end_headers(); return
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(200); self.send_header("Content-Length", str(len(data))); self.end_headers()
            self.wfile.write(data)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    monkeypatch.setattr(updater, "API", base + "/latest")
    monkeypatch.setattr(updater, "asset_name", lambda v: f"TalioTime-{v}-Windows-x64.zip")
    yield base, files
    srv.shutdown()


def _release(base, files, version, payload, sums=None):
    name = f"TalioTime-{version}-Windows-x64.zip"
    files["/f/" + name] = payload
    files["/f/SHA256SUMS.txt"] = (sums if sums is not None else
                                  f"{hashlib.sha256(payload).hexdigest()}  {name}\n").encode()
    files["/latest"] = {"tag_name": f"v{version}", "html_url": base + "/page", "assets": [
        {"name": name, "browser_download_url": base + "/f/" + name},
        {"name": "SHA256SUMS.txt", "browser_download_url": base + "/f/SHA256SUMS.txt"}]}


def test_versions_compare_as_numbers():
    assert updater.parse_version("v1.3.10") > updater.parse_version("1.3.9")
    assert updater.parse_version("1.4") == (1, 4, 0)


def test_check_and_download_verified(gh, tmp_path):
    base, files = gh
    _release(base, files, "99.0.0", b"new app")
    info = updater.check()
    assert info["newer"] and info["latest"] == "99.0.0"
    assert not info["can_install"] and "source" in info["reason"]     # tests don't run as the installed app
    got = updater.download(info, tmp_path)
    assert got.read_bytes() == b"new app"


def test_tampered_file_is_refused(gh, tmp_path):
    base, files = gh
    _release(base, files, "99.0.0", b"new app", sums=f"{'0' * 64}  TalioTime-99.0.0-Windows-x64.zip\n")
    with pytest.raises(updater.UpdateError, match="checksum"):
        updater.download(updater.check(), tmp_path)
    assert not list(tmp_path.iterdir())


def test_same_version_is_not_newer(gh):
    base, files = gh
    _release(base, files, updater.__version__, b"x")
    assert not updater.check()["newer"]


def test_install_refused_when_not_the_installed_app(gh, tmp_path):
    base, files = gh
    _release(base, files, "99.0.0", b"x")
    with pytest.raises(updater.UpdateError):
        updater.install(updater.check(), tmp_path, lambda: None)


@pytest.mark.skipif(sys.platform == "win32", reason="needs a real bash (Mac and Linux)")
def test_mac_helper_script_is_valid_bash(tmp_path):
    s = updater._mac_script(Path("/tmp/x it's.dmg"), Path("/Applications/Talio Time.app"), tmp_path, tmp_path)
    (tmp_path / "u.sh").write_text(s)
    assert subprocess.run(["bash", "-n", str(tmp_path / "u.sh")]).returncode == 0
    assert "codesign --verify --deep" in s and "old-update" in s


def test_failed_update_reason_is_shown_once(tmp_path):
    (tmp_path / "last-update-error.txt").write_text("Copying failed")
    assert updater.take_last_error(tmp_path) == "Copying failed"
    assert updater.take_last_error(tmp_path) is None


def test_new_name_downloads_and_old_installs_move_to_chrono(tmp_path, monkeypatch):
    """v1.6.0: the app is Chrono. Its updater takes the Chrono files; an old Talio Time install becomes Chrono."""
    monkeypatch.setattr(updater.sys, "platform", "darwin")
    monkeypatch.setattr(updater.platform, "machine", lambda: "arm64")
    assert updater.asset_name("1.6.0") == "Chrono-1.6.0-macOS-arm64.dmg"
    from pathlib import PurePosixPath, PureWindowsPath                # the same on every computer that runs the tests
    m = updater._mac_script(PurePosixPath("/tmp/u.dmg"), PurePosixPath("/Applications/Talio Time.app"),
                            PurePosixPath("/tmp/w"), PurePosixPath("/tmp/d"))
    assert "TARGET=/Applications/Chrono.app" in m and 'NEWEXE="$TARGET/Contents/MacOS/Chrono"' in m
    assert "CFBundleExecutable" in m                       # the old app's own executable is stopped, whatever its name
    w = updater._win_script(PureWindowsPath("C:/t/u.zip"), PureWindowsPath("C:/Apps/Talio Time"), PureWindowsPath("C:/t"),
                            PureWindowsPath("C:/d"))
    assert "'Chrono.exe'" in w and "'Talio Time.exe'" in w and "WScript.Shell" in w and "new\\Chrono" in w
