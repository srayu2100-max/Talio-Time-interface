# PyInstaller spec for the Linux command-line build (talio-interface run / check / test-device)
import os

ROOT = os.path.abspath(os.path.join(SPECPATH, "..", ".."))

a = Analysis(
    [os.path.join(SPECPATH, "cli.py")],
    pathex=[ROOT],
    datas=[(os.path.join(ROOT, "talio_interface", "web"), "talio_interface/web")],
    hiddenimports=["talio_interface.drivers.zkteco", "talio_interface.drivers.hikvision",
                   "talio_interface.drivers.suprema", "talio_interface.drivers.anviz",
                   "talio_interface.drivers.demo", "zk", "zk.finger", "tzdata"],
    excludes=["tkinter", "pytest"],
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="talio-interface", console=True)
coll = COLLECT(exe, a.binaries, a.datas, name="talio-interface")
