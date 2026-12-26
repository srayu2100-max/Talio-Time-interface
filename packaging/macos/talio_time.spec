# PyInstaller spec for "Chrono.app" (called Talio Time before v1.6.0) (build on macOS: see packaging/macos/build.sh)
import os

ROOT = os.path.abspath(os.path.join(SPECPATH, "..", ".."))
VERSION = os.environ.get("TALIO_VERSION", "1.0.0")

a = Analysis(
    [os.path.join(SPECPATH, "launch.py")],
    pathex=[ROOT],
    datas=[(os.path.join(ROOT, "talio_interface", "web"), "talio_interface/web"),
           (os.path.join(ROOT, "config.example.yaml"), "."),
           (os.path.join(ROOT, "packaging", "macos", "icon.png"), "packaging/macos")],
    hiddenimports=["talio_interface.drivers.zkteco", "talio_interface.drivers.hikvision",
                   "talio_interface.drivers.suprema", "talio_interface.drivers.anviz",
                   "talio_interface.drivers.demo", "zk", "zk.finger", "webview", "webview.platforms.cocoa"],
    excludes=["tkinter", "pytest"],
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="Chrono", console=False,
          target_arch=os.environ.get("TALIO_ARCH") or None)
coll = COLLECT(exe, a.binaries, a.datas, name="Chrono")
app = BUNDLE(
    coll,
    name="Chrono.app",
    icon=os.path.join(SPECPATH, "TalioTime.icns") if os.path.exists(os.path.join(SPECPATH, "TalioTime.icns")) else None,
    bundle_identifier="com.talio.time",
    version=VERSION,
    info_plist={
        "CFBundleName": "Chrono",
        "CFBundleDisplayName": "Chrono",
        "CFBundleShortVersionString": VERSION,
        "LSUIElement": False,                   # normal app with a Dock icon and its own window
        "LSMinimumSystemVersion": "11.0",
        "NSLocalNetworkUsageDescription": "Chrono connects to fingerprint scanners on your network.",
        "NSHumanReadableCopyright": "Talio",
    },
)
