#!/usr/bin/env python3
"""Phase 0 live probe & comparison harness for Kestrel direct remoteAXService (Items 01-08).

Runs strictly reversible, read-only probes on safe apps (Clock, Settings, Calculator)
using Kestrel's exclusive device lock. Redacts device identifiers and never saves
screenshots or private content.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
from typing import Any

from kestrel.ax_remote import REMOTE_AX_SERVICE, RemoteAXClient, RemoteAXError, probe_remote_ax
from kestrel.config import BUILD, VERSION
from kestrel.session import open_phone, paired_device
from kestrel.state import device_lock
from kestrel.wireless import paired_wifi, select_transport


async def _measure_candidates(rsd, *, transport: str, geometry, test_subscribed: bool) -> dict[str, Any]:
    out: dict[str, Any] = {}
    center = (geometry.width * 0.5, geometry.height * 0.5)

    # Candidate B: targeted hit test
    async with RemoteAXClient(rsd, transport=transport) as ax:
        out["device_api_version"] = ax.device_api_version
        hit_times = []
        hit_sample = None
        for _ in range(3):
            try:
                hit = await ax.hit_test(center, timeout=3.0)
                hit_times.append(round(hit.latency_ms, 1))
                hit_sample = {
                    "pid": hit.pid,
                    "role": hit.node.role if hit.node else None,
                    "has_label": bool(hit.node and hit.node.label),
                    "has_element_token": hit.element_data_token is not None,
                }
            except RemoteAXError as exc:
                out["hit_test_error"] = {"code": exc.code, "detail": str(exc)}
                break
        if hit_times:
            out["candidate_b_hit_test"] = {
                "ok": True,
                "samples_ms": hit_times,
                "median_ms": round(statistics.median(hit_times), 1),
                "sample": hit_sample,
            }

    # Candidate A: explicit AXUserTestingSnapshot
    async with RemoteAXClient(rsd, transport=transport) as ax:
        snap_times = []
        snap_info = None
        for _ in range(3):
            try:
                snap = await ax.capture_explicit_snapshot(geometry=geometry, hit_point=center, timeout=4.0)
                snap_times.append(round(snap.latency_ms, 1))
                snap_info = {
                    "node_count": len(snap.nodes),
                    "truncated": snap.truncated,
                    "warnings": list(snap.warnings),
                    "external_nodes": sum(1 for n in snap.nodes if n.external_process),
                    "labeled_nodes": sum(1 for n in snap.nodes if n.label),
                    "identified_nodes": sum(1 for n in snap.nodes if n.identifier),
                    "app_bundle": snap.apps[0].bundle_id if snap.apps else None,
                }
            except RemoteAXError as exc:
                out["explicit_snapshot_error"] = {"code": exc.code, "detail": str(exc)}
                break
        if snap_times:
            out["candidate_a_explicit_snapshot"] = {
                "ok": True,
                "samples_ms": snap_times,
                "median_ms": round(statistics.median(snap_times), 1),
                "info": snap_info,
            }

    # Candidate C: subscribed two-pass dump
    if test_subscribed:
        async with RemoteAXClient(rsd, transport=transport) as ax:
            try:
                sub = await ax.capture_subscribed_dump(geometry=geometry, timeout=6.0, wait_additional_s=1.2)
                out["candidate_c_subscribed_dump"] = {
                    "ok": True,
                    "latency_ms": round(sub.latency_ms, 1),
                    "mode": sub.mode,
                    "supplemented": sub.supplemented,
                    "node_count": len(sub.nodes),
                    "apps": len(sub.apps),
                    "labeled_nodes": sum(1 for n in sub.nodes if n.label),
                    "identified_nodes": sum(1 for n in sub.nodes if n.identifier),
                    "warnings": list(sub.warnings),
                }
            except RemoteAXError as exc:
                out["candidate_c_subscribed_dump"] = {"ok": False, "code": exc.code, "detail": str(exc)}
    return out


async def run_live_probe(*, safe_apps: bool = False, test_subscribed: bool = True) -> dict[str, Any]:
    serial = paired_device()
    route = await select_transport(serial)
    report: dict[str, Any] = {
        "version": VERSION,
        "build": BUILD,
        "transport": route,
        "service": REMOTE_AX_SERVICE,
    }

    if not safe_apps:
        from pymobiledevice3.remote.core_device.device_info import DeviceInfoService, select_display
        from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel
        from kestrel.geometry import ScreenGeometry

        with device_lock():
            cm = (
                UserspaceRsdTunnel(serial=serial, autopair=False, remotepairing_fallback=False)
                if route == "usb"
                else paired_wifi(serial)
            )
            async with cm as rsd:
                report["ios_version"] = getattr(rsd, "product_version", None)
                async with DeviceInfoService(rsd) as info:
                    geom = ScreenGeometry.from_display_info(select_display(await info.get_display_info()))
                report["geometry"] = geom.to_dict()
                report["probe"] = (
                    await probe_remote_ax(
                        rsd, transport=route, geometry=geom, timeout=5.0, test_subscribed=test_subscribed
                    )
                ).to_dict()
                report["candidates"] = await _measure_candidates(
                    rsd, transport=route, geometry=geom, test_subscribed=test_subscribed
                )
        return report

    # Full shadow comparison with Mirror active on safe apps (Clock, Settings, Calculator)
    apps_to_test = [
        ("Clock", "com.apple.mobiletimer"),
        ("Settings", "com.apple.Preferences"),
        ("Calculator", "com.apple.calculator"),
    ]
    per_app: dict[str, Any] = {}
    t_open = time.monotonic()
    async with open_phone(serial, still=False) as (transport, b):
        report["transport"] = transport
        report["cold_open_ms"] = round((time.monotonic() - t_open) * 1000.0, 1)
        report["geometry"] = b.geometry.to_dict()
        report["ios_version"] = getattr(b.info.rsd, "product_version", None)
        for name, bundle in apps_to_test:
            t_launch = time.monotonic()
            await b.apps.launch_application(bundle, kill_existing=False)
            await asyncio.sleep(0.8)
            frame_before = b.video.count
            t_vis = time.monotonic()
            screen = await asyncio.to_thread(b.video.screen, time.monotonic_ns() - 50_000_000)
            vis_ms = round((time.monotonic() - t_vis) * 1000.0, 1)
            cand = await _measure_candidates(
                b.info.rsd, transport=transport, geometry=b.geometry, test_subscribed=test_subscribed
            )
            frames_during = b.video.count - frame_before
            per_app[name] = {
                "launch_wait_ms": round((time.monotonic() - t_launch) * 1000.0, 1),
                "vision_read_ms": vis_ms,
                "vision_line_count": len(screen.lines),
                "mirror_frames_during_ax": frames_during,
                "mirror_stalls": getattr(getattr(b.video, "mirror", None), "stalls", 0),
                "candidates": cand,
            }
    report["apps"] = per_app
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Kestrel Phase 0 remoteAXService live probe")
    parser.add_argument("--safe-apps", action="store_true", help="Compare AX vs Mirror across Clock, Settings, Calculator")
    parser.add_argument("--no-subscribed", action="store_true", help="Skip Candidate C subscribed two-pass dump")
    args = parser.parse_args()
    result = asyncio.run(run_live_probe(safe_apps=args.safe_apps, test_subscribed=not args.no_subscribed))
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
