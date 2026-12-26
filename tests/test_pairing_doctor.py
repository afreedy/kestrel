"""Behavioral tests for standalone `kestrel pair` and `kestrel doctor`."""

import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from kestrel import cli, doctor, pairing, state
from kestrel.geometry import ScreenGeometry


class PairingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state_dir = Path(tmp.name) / "state"
        p = patch.dict(os.environ, {"KESTREL_STATE_DIR": str(self.state_dir)})
        p.start()
        self.addCleanup(p.stop)

    async def test_pair_refuses_zero_or_multiple_devices(self):
        none_res = await pairing.pair_device(list_usb=lambda: _coro([]))
        self.assertFalse(none_res.ok)
        self.assertEqual(none_res.error, "no_usb_device")

        multi_res = await pairing.pair_device(
            list_usb=lambda: _coro([pairing.USBDeviceSummary("u1"), pairing.USBDeviceSummary("u2")])
        )
        self.assertFalse(multi_res.ok)
        self.assertEqual(multi_res.error, "multiple_usb_devices")

    async def test_pair_saves_device_json_with_strict_permissions_and_is_idempotent(self):
        geom = ScreenGeometry(402, 874, 3)

        async def list_usb():
            return [pairing.USBDeviceSummary("00008140-TESTDEVICE01")]

        async def lockdown(udid):
            return {
                "udid": udid,
                "name": "Test iPhone",
                "product_type": "iPhone17,1",
                "ios_version": "27.0",
                "developer_mode": True,
            }

        async def probe_display(_udid):
            return geom

        first = await pairing.pair_device(
            list_usb=list_usb, lockdown_pair=lockdown, probe_display=probe_display
        )
        self.assertTrue(first.ok)
        self.assertEqual(first.udid, "00008140-TESTDEVICE01")
        self.assertEqual(first.display["width"], 402)
        self.assertEqual(state.paired_device(), "00008140-TESTDEVICE01")
        self.assertEqual(state.paired_geometry(), geom)

        device_path = self.state_dir / "device.json"
        mode = stat.S_IMODE(device_path.stat().st_mode)
        self.assertEqual(mode, 0o600)

        # Re-running pair is idempotent
        second = await pairing.pair_device(
            list_usb=list_usb, lockdown_pair=lockdown, probe_display=probe_display
        )
        self.assertTrue(second.ok)

        # Unpair removes device.json cleanly
        unpaired = pairing.unpair_device()
        self.assertTrue(unpaired["removed"])
        self.assertFalse(device_path.exists())
        with self.assertRaises(LookupError):
            state.paired_device()

    async def test_pair_reports_device_busy_when_lock_held(self):
        async def list_usb():
            return [pairing.USBDeviceSummary("00008140-TESTDEVICE01")]

        with state.device_lock():
            res = await pairing.pair_device(list_usb=list_usb)
        self.assertFalse(res.ok)
        self.assertEqual(res.error, "device_busy")

    async def test_multi_device_ipad_pair_keeps_default_iphone(self):
        iphone_geom = ScreenGeometry(440, 956, 3)
        ipad_geom = ScreenGeometry(1366, 1024, 2)

        async def pair_one(udid, name, prod, geom, *, set_default=True):
            return await pairing.pair_device(
                udid=udid,
                set_default=set_default,
                list_usb=lambda: _coro([pairing.USBDeviceSummary(udid)]),
                lockdown_pair=lambda u: _coro(
                    {"udid": u, "name": name, "product_type": prod, "ios_version": "27.2", "developer_mode": True}
                ),
                probe_display=lambda _u: _coro(geom),
            )

        r1 = await pair_one("IPHONE-UDID-1", "Owner iPhone", "iPhone18,2", iphone_geom, set_default=True)
        self.assertTrue(r1.ok)
        r2 = await pair_one("IPAD-UDID-1", "Owner iPad", "iPad14,6", ipad_geom, set_default=False)
        self.assertTrue(r2.ok)

        # Default stays iPhone; explicit selectors resolve each device cleanly
        self.assertEqual(state.paired_device(), "IPHONE-UDID-1")
        self.assertEqual(state.paired_device("iphone"), "IPHONE-UDID-1")
        self.assertEqual(state.paired_device("ipad"), "IPAD-UDID-1")
        self.assertEqual(state.paired_device("Owner iPad"), "IPAD-UDID-1")
        self.assertEqual(state.paired_geometry("ipad"), ipad_geom)
        self.assertEqual(state.paired_geometry(), iphone_geom)

        # Per-device app caches do not overwrite each other
        state.write_apps("IPHONE-UDID-1", [("Clock", "com.apple.mobiletimer")])
        state.write_apps("IPAD-UDID-1", [("Kestrel", "dev.mobiledive.test")])
        self.assertEqual(state.read_apps("IPHONE-UDID-1"), [("Clock", "com.apple.mobiletimer")])
        self.assertEqual(state.read_apps("IPAD-UDID-1"), [("Kestrel", "dev.mobiledive.test")])


class DoctorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state_dir = Path(tmp.name) / "state"
        p = patch.dict(os.environ, {"KESTREL_STATE_DIR": str(self.state_dir)})
        p.start()
        self.addCleanup(p.stop)

    async def test_doctor_offline_passes_under_clean_state_dir(self):
        report = await doctor.run_doctor(offline=True)
        self.assertTrue(report["ok"])
        by_name = {c["name"]: c for c in report["checks"]}
        self.assertEqual(by_name["runtime"]["status"], "pass")
        self.assertEqual(by_name["vision_ocr"]["status"], "pass")
        self.assertEqual(by_name["usb_device"]["status"], "skip")
        self.assertEqual(by_name["wifi_tunnel"]["status"], "skip")

    async def test_doctor_surfaces_usb_failure_in_exit_code(self):
        async def failing_usb(_udid):
            return (
                doctor.CheckResult("usb_device", "fail", "Untrusted device"),
                doctor.CheckResult("coredevice_tunnel", "skip", "Skipped"),
            )

        async def skipped_wifi(_udid):
            return doctor.CheckResult("wifi_tunnel", "skip", "Skipped")

        report = await doctor.run_doctor(offline=False, usb_probe=failing_usb, wifi_probe=skipped_wifi)
        self.assertFalse(report["ok"])
        self.assertEqual(report["summary"]["failed"], 1)

    def test_cli_doctor_offline_json(self):
        import io
        from contextlib import redirect_stdout

        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["doctor", "--offline", "--json"])
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertTrue(parsed["ok"])
        self.assertIn("checks", parsed)


async def _coro(value):
    return value


if __name__ == "__main__":
    unittest.main()
