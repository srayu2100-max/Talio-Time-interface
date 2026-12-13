"""Scanner drivers, one per brand."""
from __future__ import annotations

from ..config import DeviceConfig
from .base import Driver, NotSupported  # noqa: F401


def make_driver(dev: DeviceConfig) -> Driver:
    if dev.brand == "zkteco":
        from .zkteco import ZKTecoDriver
        return ZKTecoDriver(dev)
    if dev.brand == "hikvision":
        from .hikvision import HikvisionDriver
        return HikvisionDriver(dev)
    if dev.brand == "suprema":
        from .suprema import SupremaDriver
        return SupremaDriver(dev)
    if dev.brand == "anviz":
        from .anviz import AnvizDriver
        return AnvizDriver(dev)
    if dev.brand == "demo":
        from .demo import DemoDriver
        return DemoDriver(dev)
    raise ValueError(f"Unknown brand {dev.brand}")
