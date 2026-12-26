"""Standalone iPhone pairing for Kestrel (`kestrel pair`)."""

import asyncio
from dataclasses import dataclass
from typing import Callable

from .geometry import ScreenGeometry
from .state import DEVICE_FILE, state_root, clear_paired_device, device_lock, read_device_record, save_paired_device


@dataclass(frozen=True)
class USBDeviceSummary:
    udid: str
    connection_type: str = "USB"


@dataclass(frozen=True)
class PairingOutcome:
    ok: bool
    udid: str | None = None
    name: str | None = None
    product_type: str | None = None
    ios_version: str | None = None
    developer_mode: bool | None = None
    display: dict | None = None
    state_path: str | None = None
    error: str | None = None
    remediation: str | None = None

    def to_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items() if v is not None}


async def _default_list_usb() -> list[USBDeviceSummary]:
    from pymobiledevice3.usbmux import list_devices

    devices = await list_devices()
    return [USBDeviceSummary(udid=d.serial) for d in devices if d.is_usb]


async def _default_lockdown_pair(udid: str) -> dict:
    from pymobiledevice3.lockdown import create_using_usbmux

    lockdown = await create_using_usbmux(serial=udid, connection_type="USB", autopair=True, pair_timeout=30)
    try:
        vals = getattr(lockdown, "all_values", {}) or {}
        dev_mode = await lockdown.get_developer_mode_status()
        return {
            "udid": udid,
            "name": vals.get("DeviceName"),
            "product_type": vals.get("ProductType"),
            "ios_version": vals.get("ProductVersion"),
            "developer_mode": bool(dev_mode) if dev_mode is not None else None,
        }
    finally:
        close = getattr(lockdown, "close", None)
        if callable(close):
            res = close()
            if asyncio.iscoroutine(res):
                await res


async def _default_probe_display(udid: str) -> ScreenGeometry | None:
    from pymobiledevice3.remote.core_device.device_info import DeviceInfoService, select_display
    from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel

    async with asyncio.timeout(12), UserspaceRsdTunnel(
        serial=udid, autopair=False, remotepairing_fallback=False
    ) as rsd:
        async with DeviceInfoService(rsd) as info:
            display = select_display(await info.get_display_info())
            return ScreenGeometry.from_display_info(display)


async def list_usb_devices(list_usb: Callable | None = None) -> list[dict]:
    fn = list_usb or _default_list_usb
    devices = await fn()
    return [{"udid": d.udid, "connection_type": d.connection_type} for d in devices]


async def pair_device(
    *,
    udid: str | None = None,
    verify_display: bool = True,
    first_only: bool = False,
    set_default: bool = True,
    list_usb: Callable | None = None,
    lockdown_pair: Callable | None = None,
    probe_display: Callable | None = None,
) -> PairingOutcome:
    """Pair and pin one trusted USB iPhone or iPad to Kestrel's local state directory."""
    list_fn = list_usb or _default_list_usb
    pair_fn = lockdown_pair or _default_lockdown_pair
    display_fn = probe_display or _default_probe_display

    devices = await list_fn()
    if not devices:
        return PairingOutcome(
            ok=False,
            error="no_usb_device",
            remediation="Connect one iPhone over USB, unlock it, and tap Trust This Computer.",
        )
    if first_only and len(devices) != 1:
        return PairingOutcome(ok=False, error="multiple_usb_devices")
    if udid:
        matches = [d for d in devices if d.udid == udid]
        if not matches:
            return PairingOutcome(
                ok=False,
                error="udid_not_found",
                remediation=f"Requested UDID {udid} is not connected over USB.",
            )
        chosen = matches[0]
    elif len(devices) > 1:
        return PairingOutcome(
            ok=False,
            error="multiple_usb_devices",
            remediation="Disconnect extra iPhones or pass --udid <UDID>.",
        )
    else:
        chosen = devices[0]

    try:
        with device_lock():
            if first_only and (state_root() / DEVICE_FILE).exists():
                return PairingOutcome(ok=False, error="pairing_changed")
            meta = await pair_fn(chosen.udid)
            geometry: ScreenGeometry | None = None
            display_warning: str | None = None
            if verify_display:
                try:
                    geometry = await display_fn(chosen.udid)
                except Exception as exc:
                    display_warning = str(exc)
            path = save_paired_device(
                chosen.udid,
                name=meta.get("name"),
                product_type=meta.get("product_type"),
                ios_version=meta.get("ios_version"),
                display=geometry,
                set_default=set_default,
            )
    except BlockingIOError:
        return PairingOutcome(
            ok=False,
            udid=chosen.udid,
            error="device_busy",
            remediation="Another Kestrel session is holding the device lock. Close it and retry.",
        )
    except Exception as exc:
        return PairingOutcome(
            ok=False,
            udid=chosen.udid,
            error=type(exc).__name__,
            remediation=f"Unlock the iPhone, tap Trust, and retry ({exc}).",
        )

    remediation = None
    if meta.get("developer_mode") is False:
        remediation = "Enable Developer Mode on the iPhone (Settings > Privacy & Security > Developer Mode)."
    elif display_warning:
        remediation = f"Device paired, but display check did not finish ({display_warning}). Unlock the iPhone and run `kestrel doctor`."

    return PairingOutcome(
        ok=True,
        udid=chosen.udid,
        name=meta.get("name"),
        product_type=meta.get("product_type"),
        ios_version=meta.get("ios_version"),
        developer_mode=meta.get("developer_mode"),
        display=geometry.to_dict() if geometry else None,
        state_path=str(path),
        remediation=remediation,
    )


def unpair_device() -> dict:
    existing = read_device_record()
    removed = clear_paired_device()
    return {
        "ok": True,
        "removed": removed,
        "previous_udid": existing.get("udid") if existing else None,
    }
