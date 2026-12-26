# PyInstaller spec for "Chrono.exe" (called Talio Time before v1.6.0) (build on Windows: see .github/workflows/build.yml)
import os

ROOT = os.path.abspath(os.path.join(SPECPATH, "..", ".."))
ICO = os.path.join(SPECPATH, "TalioTime.ico")

a = Analysis(
    [os.path.join(ROOT, "packaging", "macos", "launch.py")],
    pathex=[ROOT],
    datas=[(os.path.join(ROOT, "talio_interface", "web"), "talio_interface/web"),
           (os.path.join(ROOT, "config.example.yaml"), "."),
           (os.path.join(ROOT, "packaging", "macos", "icon.png"), "packaging/macos")],
    hiddenimports=["talio_interface.drivers.zkteco", "talio_interface.drivers.hikvision",
                   "talio_interface.drivers.suprema", "talio_interface.drivers.anviz",
                   "talio_interface.drivers.demo", "zk", "zk.finger", "tzdata", "webview", "webview.platforms.edgechromium", "webview.platforms.winforms", "clr"],
    excludes=["tkinter", "pytest"],
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="Chrono", console=False,
          icon=ICO if os.path.exists(ICO) else None)
coll = COLLECT(exe, a.binaries, a.datas, name="Chrono")
