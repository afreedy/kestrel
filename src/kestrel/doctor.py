"""Standalone readiness and connectivity diagnostics (`kestrel doctor`)."""

import asyncio
from dataclasses import dataclass
import io
import os
from pathlib import Path
import platform
import shutil
import sys
import time
from typing import Callable, Literal

from .config import BUILD, VERSION
from .geometry import ScreenGeometry
from .state import device_lock, read_device_record, state_root
from .video import phone_stream_binary

Status = Literal["pass", "warn", "fail", "skip"]


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: Status
    summary: str
    remediation: str | None = None
    details: dict | None = None

    def to_dict(self) -> dict:
        out = {"name": self.name, "status": self.status, "summary": self.summary}
        if self.remediation:
            out["remediation"] = self.remediation
        if self.details:
            out["details"] = self.details
        return out


def check_runtime() -> CheckResult:
    py = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    system = platform.system()
    machine = platform.machine()
    missing = []
    for mod in ("pymobiledevice3", "PIL", "numpy", "Vision"):
        try:
            __import__(mod)
        except Exception:
            missing.append(mod)
    if system != "Darwin":
        return CheckResult(
            "runtime",
            "fail",
            f"Unsupported OS {system} ({machine}); macOS is required.",
            remediation="Run Kestrel on macOS (Apple Silicon recommended).",
        )
    if sys.version_info < (3, 12):
        return CheckResult(
            "runtime",
            "fail",
            f"Python {py} is below required 3.12.",
            remediation="Install Python 3.12 or newer.",
        )
    if missing:
        return CheckResult(
            "runtime",
            "fail",
            f"Missing required Python packages: {', '.join(missing)}",
            remediation="Install pinned Kestrel runtime dependencies.",
            details={"missing": missing},
        )
    status: Status = "pass" if machine == "arm64" else "warn"
    rem = None if machine == "arm64" else "Apple Silicon (arm64) is the primary supported architecture."
    return CheckResult(
        "runtime",
        status,
        f"macOS {platform.mac_ver()[0]} ({machine}), Python {py}, all core packages importable.",
        remediation=rem,
        details={"python": py, "macos": platform.mac_ver()[0], "arch": machine},
    )


def check_native_capture() -> CheckResult:
    precompiled = phone_stream_binary()
    swift_src = Path(__file__).resolve().parent / "native" / "PhoneStream.swift"
    swiftc = shutil.which("swiftc")
    if precompiled is not None:
        return CheckResult(
            "native_capture",
            "pass",
            f"Precompiled phone-stream binary ready ({precompiled.name}).",
            details={"binary": str(precompiled)},
        )
    if swift_src.is_file() and swiftc:
        return CheckResult(
            "native_capture",
            "pass",
            "PhoneStream.swift present and swiftc available for compilation.",
            details={"swiftc": swiftc},
        )
    return CheckResult(
        "native_capture",
        "warn",
        "No precompiled phone-stream binary or swiftc found; USB mirror mode will be used.",
        remediation="Run packaging/build_runtime.py or install Xcode Command Line Tools for AVFoundation fallback.",
    )


def check_vision_ocr() -> CheckResult:
    try:
        from PIL import Image
        from .screen import recognize

        t0 = time.perf_counter()
        buf = io.BytesIO()
        Image.new("RGB", (64, 64), (255, 255, 255)).save(buf, "JPEG")
        recognize(buf.getvalue())
        ms = round((time.perf_counter() - t0) * 1000, 1)
        return CheckResult(
            "vision_ocr",
            "pass",
            f"Apple Vision OCR succeeded in-process ({ms} ms).",
            details={"latency_ms": ms},
        )
    except Exception as exc:
        return CheckResult(
            "vision_ocr",
            "fail",
            f"Apple Vision OCR failed: {type(exc).__name__}",
            remediation="Verify macOS Vision framework and pyobjc-framework-Vision installation.",
        )


def check_state_dir() -> CheckResult:
    root = state_root()
    record = read_device_record()
    try:
        with device_lock():
            locked_ok = True
    except BlockingIOError:
        return CheckResult(
            "state_dir",
            "warn",
            f"Device lock at {root} is currently held by another Kestrel process.",
            remediation="Close active Kestrel sessions before starting a new task.",
        )
    except OSError as exc:
        return CheckResult(
            "state_dir",
            "fail",
            f"Cannot access Kestrel state directory {root}: {exc}",
            remediation="Check permissions on KESTREL_STATE_DIR.",
        )
    if record is None:
        return CheckResult(
            "state_dir",
            "warn",
            f"State directory ready ({root}), no paired iPhone recorded yet.",
            remediation="Connect your iPhone via USB and run `kestrel pair`.",
            details={"paired": False, "lock_available": locked_ok},
        )
    return CheckResult(
        "state_dir",
        "pass",
        f"Paired iPhone recorded ({record.get('name') or 'iPhone'}, iOS {record.get('ios_version') or 'unknown'}).",
        details={
            "paired": True,
            "lock_available": locked_ok,
            "product_type": record.get("product_type"),
            "ios_version": record.get("ios_version"),
            "display": record.get("display"),
        },
    )


async def _check_usb_and_tunnel(udid: str | None) -> tuple[CheckResult, CheckResult]:
    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.remote.core_device.device_info import DeviceInfoService, select_display
    from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel
    from pymobiledevice3.usbmux import list_devices

    devices = [d for d in await list_devices() if d.is_usb]
    if not devices:
        return (
            CheckResult(
                "usb_device",
                "warn",
                "No iPhone connected over USB.",
                remediation="Connect your iPhone over USB (or test Wi-Fi with --transport wifi).",
            ),
            CheckResult("coredevice_tunnel", "skip", "Skipped USB tunnel check (no USB device)."),
        )
    if len(devices) > 1:
        return (
            CheckResult(
                "usb_device",
                "fail",
                f"Detected {len(devices)} USB iPhones; Kestrel requires one active device.",
                remediation="Disconnect extra iPhones.",
            ),
            CheckResult("coredevice_tunnel", "skip", "Skipped tunnel check (multiple USB devices)."),
        )
    serial = devices[0].serial
    if udid and serial != udid:
        return (
            CheckResult(
                "usb_device",
                "fail",
                "Connected USB iPhone does not match the paired Kestrel device.",
                remediation="Run `kestrel pair` to switch to this iPhone or connect the paired one.",
            ),
            CheckResult("coredevice_tunnel", "skip", "Skipped tunnel check (device mismatch)."),
        )

    dev_mode = None
    try:
        async with await create_using_usbmux(serial=serial, connection_type="USB", autopair=False) as lockdown:
            dev_mode = await lockdown.get_developer_mode_status()
    except Exception as exc:
        return (
            CheckResult(
                "usb_device",
                "fail",
                f"USB lockdown trust check failed ({type(exc).__name__}).",
                remediation="Unlock the iPhone, tap Trust This Computer, and run `kestrel pair`.",
            ),
            CheckResult("coredevice_tunnel", "skip", "Skipped tunnel check (lockdown unavailable)."),
        )

    if dev_mode is False:
        return (
            CheckResult(
                "usb_device",
                "fail",
                "Developer Mode is disabled on the connected iPhone.",
                remediation="Enable Settings > Privacy & Security > Developer Mode and reboot the iPhone.",
                details={"developer_mode": False},
            ),
            CheckResult("coredevice_tunnel", "skip", "Skipped tunnel check (Developer Mode off)."),
        )

    usb_res = CheckResult(
        "usb_device",
        "pass",
        "Trusted USB iPhone connected with Developer Mode ready.",
        details={"developer_mode": dev_mode},
    )

    try:
        with device_lock():
            async with asyncio.timeout(10), UserspaceRsdTunnel(
                serial=serial, autopair=False, remotepairing_fallback=False
            ) as rsd, DeviceInfoService(rsd) as info:
                display = select_display(await info.get_display_info())
                geom = ScreenGeometry.from_display_info(display)
        tunnel_res = CheckResult(
            "coredevice_tunnel",
            "pass",
            f"USB CoreDevice tunnel active; verified portrait display {geom.width} x {geom.height} @{geom.point_scale}x.",
            details={"geometry": geom.to_dict()},
        )
    except BlockingIOError:
        tunnel_res = CheckResult(
            "coredevice_tunnel",
            "warn",
            "Skipped tunnel probe because another Kestrel session holds the device lock.",
        )
    except Exception as exc:
        tunnel_res = CheckResult(
            "coredevice_tunnel",
            "fail",
            f"USB CoreDevice tunnel/display check failed: {exc}",
            remediation="Unlock the iPhone in portrait orientation and ensure it is awake.",
        )
    return usb_res, tunnel_res


FINDER_WIFI = (
    "With USB connected, open Finder and select your iPhone under Locations. "
    "In General, scroll to Options, enable “Show this iPhone when on Wi-Fi” and click Apply. "
    "Keep both devices on the same Wi-Fi network and your iPhone unlocked."
)


async def _check_wifi(udid: str | None) -> CheckResult:
    if not udid:
        return CheckResult("wifi_tunnel", "skip", "No paired iPhone recorded for Wi-Fi check.")
    from .wireless import WirelessUnavailable, paired_wifi, select_transport

    try:
        route = await select_transport(udid)
    except Exception as exc:
        return CheckResult("wifi_tunnel", "warn", f"Transport check reported: {exc}")
    if route == "usb":
        return CheckResult(
            "wifi_tunnel",
            "skip",
            "USB is connected (USB takes priority). Disconnect USB to verify paired Wi-Fi.",
        )
    try:
        with device_lock():
            async with paired_wifi(udid) as rsd:
                from pymobiledevice3.remote.core_device.device_info import DeviceInfoService, select_display

                async with DeviceInfoService(rsd) as info:
                    geom = ScreenGeometry.from_display_info(select_display(await info.get_display_info()))
        return CheckResult(
            "wifi_tunnel",
            "pass",
            f"Paired Wi-Fi tunnel reachable; portrait display {geom.width} x {geom.height} @{geom.point_scale}x.",
            details={"geometry": geom.to_dict()},
        )
    except WirelessUnavailable:
        return CheckResult(
            "wifi_tunnel",
            "fail",
            "Paired Wi-Fi tunnel unreachable.",
            remediation=FINDER_WIFI,
        )
    except Exception as exc:
        return CheckResult("wifi_tunnel", "fail", f"Wi-Fi check failed: {exc}")


async def _check_remote_ax(udid: str | None, active_transport: str | None) -> CheckResult:
    if not udid or active_transport not in ("usb", "wifi"):
        return CheckResult("remote_ax", "skip", "Skipped direct AX probe (no active device tunnel).")
    from pymobiledevice3.remote.core_device.device_info import DeviceInfoService, select_display
    from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel
    from .ax_remote import probe_remote_ax
    from .wireless import paired_wifi

    try:
        with device_lock():
            if active_transport == "usb":
                cm = UserspaceRsdTunnel(serial=udid, autopair=False, remotepairing_fallback=False)
            else:
                cm = paired_wifi(udid)
            async with asyncio.timeout(10), cm as rsd:
                geom = None
                try:
                    async with DeviceInfoService(rsd) as info:
                        geom = ScreenGeometry.from_display_info(select_display(await info.get_display_info()))
                except Exception:
                    geom = None
                probe = await probe_remote_ax(rsd, transport=active_transport, geometry=geom, timeout=4.5)
    except BlockingIOError:
        return CheckResult("remote_ax", "warn", "Skipped direct AX probe because device lock is held.")
    except Exception as exc:
        return CheckResult(
            "remote_ax",
            "warn",
            f"Direct AX probe could not open tunnel: {type(exc).__name__}",
            details={"status": "error", "transport": active_transport},
        )

    if probe.status == "available":
        return CheckResult(
            "remote_ax",
            "pass",
            f"Direct remoteAXService available over {active_transport} ({round(probe.latency_ms)} ms, API v{probe.device_api_version}).",
            details=probe.to_dict(),
        )
    return CheckResult(
        "remote_ax",
        "warn",
        f"Direct remoteAXService {probe.status} over {active_transport}; Vision + Mirror remains available.",
        details=probe.to_dict(),
    )


async def run_doctor(
    *,
    offline: bool = False,
    transport: str = "auto",
    usb_probe: Callable | None = None,
    wifi_probe: Callable | None = None,
    ax_probe: Callable | None = None,
) -> dict:
    """Run all Kestrel diagnostics and return a structured report."""
    checks: list[CheckResult] = [
        check_runtime(),
        check_native_capture(),
        check_vision_ocr(),
        check_state_dir(),
    ]
    record = read_device_record()
    udid = record["udid"] if record else None

    if offline:
        checks.append(CheckResult("usb_device", "skip", "Skipped in --offline mode."))
        checks.append(CheckResult("coredevice_tunnel", "skip", "Skipped in --offline mode."))
        checks.append(CheckResult("wifi_tunnel", "skip", "Skipped in --offline mode."))
        checks.append(CheckResult("remote_ax", "skip", "Skipped in --offline mode."))
    else:
        active_transport: str | None = None
        if transport in ("auto", "usb"):
            usb_fn = usb_probe or _check_usb_and_tunnel
            usb_res, tunnel_res = await usb_fn(udid)
            checks.extend([usb_res, tunnel_res])
            if tunnel_res.status == "pass":
                active_transport = "usb"
        if transport in ("auto", "wifi"):
            wifi_fn = wifi_probe or _check_wifi
            wifi_res = await wifi_fn(udid)
            checks.append(wifi_res)
            if active_transport is None and wifi_res.status == "pass":
                active_transport = "wifi"
        if ax_probe is not None:
            checks.append(await ax_probe(udid, active_transport))
        elif usb_probe is None and wifi_probe is None:
            checks.append(await _check_remote_ax(udid, active_transport))

    failed = [c for c in checks if c.status == "fail"]
    warned = [c for c in checks if c.status == "warn"]
    return {
        "ok": len(failed) == 0,
        "version": VERSION,
        "build": BUILD,
        "summary": {
            "passed": sum(c.status == "pass" for c in checks),
            "warned": len(warned),
            "failed": len(failed),
            "skipped": sum(c.status == "skip" for c in checks),
        },
        "checks": [c.to_dict() for c in checks],
    }
