"""Talio Time updates itself from the GitHub releases of this project (Mac and Windows apps).

Safety:
- downloads only the file for this computer from the latest *published* release of REPO, over HTTPS;
- refuses to install unless its SHA-256 matches SHA256SUMS.txt attached to the same release (made by the build);
- Mac: the new app's code signature must verify before it replaces the old one;
- the old app is kept until the new one is fully copied, and put back if copying fails;
- the settings, scans and staff are in the user's data folder, not in the app, so they are never touched.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import re
import shlex
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import requests

from . import __version__

log = logging.getLogger(__name__)

REPO = "srayu2100-max/Talio-Time-interface"
API = f"https://api.github.com/repos/{REPO}/releases/latest"
SUMS = "SHA256SUMS.txt"
HEADERS = {"Accept": "application/vnd.github+json", "User-Agent": f"TalioTime/{__version__}"}


class UpdateError(RuntimeError):
    pass


def parse_version(v: str) -> tuple:
    nums = [int(x) for x in re.findall(r"\d+", str(v))[:3]]
    return tuple(nums + [0] * (3 - len(nums)))


def asset_name(version: str) -> str | None:
    if sys.platform == "darwin":
        arch = "arm64" if platform.machine() in ("arm64", "aarch64") else "x86_64"
        return f"Chrono-{version}-macOS-{arch}.dmg"
    if os.name == "nt":
        return f"Chrono-{version}-Windows-x64.zip"
    return None


def app_location() -> Path:
    exe = Path(sys.executable).resolve()
    if sys.platform == "darwin":
        return exe.parents[2]                 # …/Chrono.app/Contents/MacOS/Chrono  (or the old Talio Time.app)
    return exe.parent                         # …\Chrono\Chrono.exe  (or the old …\Talio Time\Talio Time.exe)


def _writable(folder: Path) -> bool:
    try:
        with tempfile.NamedTemporaryFile(dir=folder, prefix=".talio-write-test-"):
            return True
    except OSError:
        return False


def can_self_update() -> tuple[bool, str]:
    if not getattr(sys, "frozen", False):
        return False, "Running from the source code: update with git pull."
    if sys.platform != "darwin" and os.name != "nt":
        return False, "Linux: update with the installer (install/linux/install.sh)."
    where = app_location()
    folder = where.parent if sys.platform == "darwin" else where
    if not _writable(folder):
        return False, (f"This computer doesn't allow Talio Time to change {folder}. "
                       "Install the new version by hand, or move Talio Time to a folder you can write to.")
    return True, ""


def check(timeout: float = 15) -> dict:
    """The latest published release and whether it is newer than this app."""
    r = requests.get(API, headers=HEADERS, timeout=timeout)
    if r.status_code == 404:
        return {"current": __version__, "latest": None, "newer": False, "error": "No release published yet"}
    r.raise_for_status()
    rel = r.json()
    latest = str(rel.get("tag_name") or "").lstrip("vV")
    assets = {a["name"]: a["browser_download_url"] for a in rel.get("assets") or []}
    name = asset_name(latest)
    ok, reason = can_self_update()
    info = {"current": __version__, "latest": latest, "newer": parse_version(latest) > parse_version(__version__),
            "page": rel.get("html_url"), "published_at": rel.get("published_at"),
            "asset": name, "asset_url": assets.get(name or ""), "sums_url": assets.get(SUMS),
            "can_install": ok, "reason": reason}
    if info["newer"] and ok and not info["asset_url"]:
        info.update(can_install=False, reason="The new version is still being built on GitHub: try again in a few minutes.")
    elif info["newer"] and ok and not info["sums_url"]:
        info.update(can_install=False, reason="This release has no checksum file, so it can't be installed safely by itself.")
    return info


def _expected_hash(sums_url: str, name: str) -> str:
    r = requests.get(sums_url, headers=HEADERS, timeout=30)
    r.raise_for_status()
    for line in r.text.splitlines():
        parts = line.strip().split()
        if len(parts) == 2 and parts[1].lstrip("*").split("/")[-1] == name and re.fullmatch(r"[0-9a-f]{64}", parts[0]):
            return parts[0]
    raise UpdateError(f"{name} is not in {SUMS}")


def download(info: dict, folder: Path) -> Path:
    want = _expected_hash(info["sums_url"], info["asset"])
    out = folder / info["asset"]
    h = hashlib.sha256()
    with requests.get(info["asset_url"], headers={"User-Agent": HEADERS["User-Agent"]}, stream=True, timeout=60) as r:
        r.raise_for_status()
        with open(out, "wb") as f:
            for chunk in r.iter_content(1 << 20):
                f.write(chunk)
                h.update(chunk)
    if h.hexdigest() != want:
        out.unlink(missing_ok=True)
        raise UpdateError("The downloaded file doesn't match the release checksum: not installed.")
    return out


def _mac_script(pkg: Path, app: Path, work: Path, data_dir: Path) -> str:
    """Swap the app. An old "Talio Time.app" becomes "Chrono.app" in the same folder (the app was renamed in v1.6.0)."""
    q = shlex.quote
    target = app.parent / "Chrono.app"
    return f"""#!/bin/bash
APP={q(str(app))}; TARGET={q(str(target))}; DMG={q(str(pkg))}; WORK={q(str(work))}
OLDEXE="$APP/Contents/MacOS/$(/usr/libexec/PlistBuddy -c 'Print :CFBundleExecutable' "$APP/Contents/Info.plist" 2>/dev/null || basename "$APP" .app)"
NEWEXE="$TARGET/Contents/MacOS/Chrono"
FAIL={q(str(data_dir / "last-update-error.txt"))}
exec >>"$WORK/update.log" 2>&1
fail() {{ echo "$1" > "$FAIL"; [ -d "$WORK/mnt" ] && hdiutil detach "$WORK/mnt" -quiet; restart_old; exit 1; }}
restart_old() {{ if [ "$WINDOW" = 1 ]; then open "$APP"; else nohup "$OLDEXE" --service >/dev/null 2>&1 & fi; }}
restart_new() {{ if [ "$WINDOW" = 1 ]; then open "$TARGET"; else nohup "$NEWEXE" --service >/dev/null 2>&1 & fi; }}
WINDOW=0
ps -axo command= | grep -F "$OLDEXE" | grep -v -e "--service" -e grep >/dev/null && WINDOW=1
for i in $(seq 1 40); do pgrep -f -- "$OLDEXE --service" >/dev/null || break; sleep 1; done
pkill -f -- "$OLDEXE"; sleep 2; pkill -9 -f -- "$OLDEXE"
mkdir -p "$WORK/mnt"
hdiutil attach -nobrowse -readonly -noautoopen -mountpoint "$WORK/mnt" "$DMG" || fail "Could not open the update file"
NEW=$(find "$WORK/mnt" -maxdepth 1 -name "*.app" | head -1)
[ -n "$NEW" ] || fail "The update file has no app inside"
codesign --verify --deep "$NEW" || fail "The new app's signature didn't verify: not installed"
mv "$APP" "$APP.old-update" || fail "Could not move the old app aside"
[ "$TARGET" != "$APP" ] && [ -e "$TARGET" ] && mv "$TARGET" "$TARGET.old-update-2"
if ditto "$NEW" "$TARGET"; then
  rm -rf "$APP.old-update" "$TARGET.old-update-2"
else
  rm -rf "$TARGET"; [ -e "$TARGET.old-update-2" ] && mv "$TARGET.old-update-2" "$TARGET"
  mv "$APP.old-update" "$APP"; fail "Copying the new app failed: the old version was put back"
fi
xattr -dr com.apple.quarantine "$TARGET" 2>/dev/null
hdiutil detach "$WORK/mnt" -quiet
rm -f "$FAIL"
restart_new
"""


def _win_script(pkg: Path, app: Path, work: Path, data_dir: Path) -> str:
    """Swap the app folder's contents. An old "Talio Time.exe" becomes "Chrono.exe" (renamed in v1.6.0); shortcuts
    to the old .exe are pointed at the new one."""
    def q(p):
        return "'" + str(p).replace("'", "''") + "'"
    return f"""$ErrorActionPreference = 'Continue'
$zip = {q(pkg)}; $dir = {q(app)}; $work = {q(work)}; $fail = {q(data_dir / 'last-update-error.txt')}
Start-Transcript -Path (Join-Path $work 'update.log') | Out-Null
$exe = Join-Path $dir 'Chrono.exe'
$oldExe = Join-Path $dir 'Talio Time.exe'
$names = @('Chrono.exe', 'Talio Time.exe')
function Restart-App($file) {{ if ($script:hadWindow) {{ Start-Process -FilePath $file }} else {{ Start-Process -FilePath $file -ArgumentList '--service' -WindowStyle Hidden }} }}
function Fail($m) {{ Set-Content -Path $fail -Value $m; if (Test-Path $oldExe) {{ Restart-App $oldExe }} else {{ Restart-App $exe }}; exit 1 }}
$procs = @(Get-CimInstance Win32_Process | Where-Object {{ $names -contains $_.Name }})
$script:hadWindow = [bool]($procs | Where-Object {{ $_.CommandLine -notmatch '--service' }})
for ($i = 0; $i -lt 40; $i++) {{
  if (-not (Get-CimInstance Win32_Process | Where-Object {{ ($names -contains $_.Name) -and ($_.CommandLine -match '--service') }})) {{ break }}
  Start-Sleep 1 }}
Get-Process -Name 'Chrono', 'Talio Time' -ErrorAction SilentlyContinue | Stop-Process -Force
Start-Sleep 2
try {{ Expand-Archive -Path $zip -DestinationPath (Join-Path $work 'new') -Force }} catch {{ Fail 'Could not open the update file' }}
$new = Join-Path $work 'new\\Chrono'
if (-not (Test-Path (Join-Path $new 'Chrono.exe'))) {{ Fail 'The update file has no app inside' }}
$bak = Join-Path $work 'old'
robocopy $dir $bak /MIR /R:2 /W:1 /NFL /NDL /NJH /NJS | Out-Null
if ($LASTEXITCODE -ge 8) {{ Fail 'Could not back up the old version: not installed' }}
robocopy $new $dir /MIR /R:3 /W:2 /NFL /NDL /NJH /NJS | Out-Null
if ($LASTEXITCODE -ge 8) {{ robocopy $bak $dir /MIR /R:3 /W:2 | Out-Null; Fail 'Copying the new version failed: the old version was put back' }}
try {{
  $sh = New-Object -ComObject WScript.Shell
  foreach ($f in @([Environment]::GetFolderPath('Desktop'), [Environment]::GetFolderPath('Programs'), [Environment]::GetFolderPath('Startup'))) {{
    Get-ChildItem -Path $f -Filter *.lnk -Recurse -ErrorAction SilentlyContinue | ForEach-Object {{
      $l = $sh.CreateShortcut($_.FullName)
      if ($l.TargetPath -ieq $oldExe) {{
        $l.TargetPath = $exe; $l.WorkingDirectory = $dir; $l.IconLocation = $exe; $l.Save()
        if ($_.BaseName -eq 'Talio Time') {{ Rename-Item -Path $_.FullName -NewName 'Chrono.lnk' -ErrorAction SilentlyContinue }}
      }} }} }}
}} catch {{ }}
Remove-Item -Path $fail -ErrorAction SilentlyContinue
Restart-App $exe
"""


def install(info: dict, data_dir: Path, quit_fn) -> str:
    """Download, check and hand over to a small helper that swaps the app once Talio Time has stopped."""
    ok, reason = can_self_update()
    if not ok:
        raise UpdateError(reason)
    if not info.get("newer"):
        raise UpdateError("Already up to date")
    if not info.get("asset_url") or not info.get("sums_url"):
        raise UpdateError(info.get("reason") or "No file for this computer in the release")
    work = Path(tempfile.mkdtemp(prefix="talio-update-"))
    pkg = download(info, work)
    app = app_location()
    kw = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
    if sys.platform == "darwin":
        script = work / "update.sh"
        script.write_text(_mac_script(pkg, app, work, Path(data_dir)))
        subprocess.Popen(["/bin/bash", str(script)], start_new_session=True, **kw)
    else:
        script = work / "update.ps1"
        script.write_text(_win_script(pkg, app, work, Path(data_dir)), encoding="utf-8-sig")
        subprocess.Popen(["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden",
                          "-File", str(script)], creationflags=0x00000008 | 0x00000200 | 0x08000000, **kw)
    log.info("update to %s handed over to %s", info["latest"], script)
    threading.Timer(1.0, quit_fn).start()
    return f"Installing version {info['latest']}: Talio Time restarts by itself in about a minute"


def take_last_error(data_dir: Path) -> str | None:
    """The reason the last update failed, once (the helper writes it), or None."""
    p = Path(data_dir) / "last-update-error.txt"
    try:
        msg = p.read_text(encoding="utf-8", errors="replace").strip()
        p.unlink()
        return msg or None
    except OSError:
        return None
