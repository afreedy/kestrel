import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import kestrel.mcp_server as kestrel_mcp
import kestrel.session as d


class Wired(unittest.IsolatedAsyncioTestCase):
    async def test_only_paired_usb(self):
        for serial, route in [("other", "usb"), ("paired", "wifi"), ("paired", "usb")]:
            tunnel = AsyncMock()
            tunnel.__aenter__.return_value = SimpleNamespace(udid=serial)
            with patch.object(
                d, "UserspaceRsdTunnel", return_value=tunnel
            ) as factory, patch.object(d, "select_transport", return_value=route):
                if serial != "paired" or route != "usb":
                    with self.assertRaises(d.Refused):
                        async with d.wired_tunnel("paired"):
                            self.fail("Unexpected device allowed")
                else:
                    async with d.wired_tunnel("paired") as rsd:
                        self.assertEqual(rsd.udid, "paired")
                factory.assert_called_once_with(
                    serial="paired", autopair=False, remotepairing_fallback=False
                )
                tunnel.__aexit__.assert_awaited_once()

    async def test_normal_capture_selects_mirror_on_both_transports(self):
        for route, tunnel in (("usb", "wired_tunnel"), ("wifi", "paired_wifi")):
            with self.subTest(route=route), patch.dict(d.os.environ), patch.dict(d.STARTUP), \
                    patch.object(d, "device_lock"), patch.object(d, "select_transport", return_value=route), \
                    patch.object(d, tunnel, return_value=AsyncMock()), patch.object(d, "ready_to_capture", side_effect=AssertionError), \
                    patch.object(d, "enter_all", return_value=(Mock(), Mock())), patch.object(d, "check_screen", return_value=Mock()), \
                    patch.object(d, route + "_video", side_effect=RuntimeError("capture selected")) as capture:
                d.os.environ.pop("KESTREL_USB_CAPTURE", None)
                d.STARTUP.clear()
                with self.assertRaisesRegex(RuntimeError, "capture selected"):
                    async with d.open_phone("paired", False):
                        self.fail("Unexpected device access")
                capture.assert_called_once()
                self.assertEqual(d.STARTUP["engine"], "mirror")

    async def test_locked_before_stream(self):
        with patch.dict(d.os.environ, MOBILE_USE_USB_CAPTURE="mirror"), patch.object(
            d, "device_lock"
        ), patch.object(d, "select_transport", return_value="usb"), patch.object(
            d, "wired_tunnel", return_value=AsyncMock()
        ), patch.object(
            d, "enter_all", return_value=(Mock(), Mock())
        ), patch.object(
            d, "check_screen", side_effect=d.Refused(d.LOCKED)
        ), patch.object(
            d, "usb_video"
        ) as capture:
            with self.assertRaises(d.Refused):
                async with d.open_phone("paired", False):
                    self.fail("opened locked phone")
            capture.assert_not_called()

    def test_disconnected_input_is_not_retried(self):
        worker = kestrel_mcp.Worker()
        worker._request = Mock(return_value={"error": "usb_stream_lost"})
        self.assertEqual(worker.request({"op": "batch"})["error"], "usb_stream_lost")
        self.assertEqual(
            worker.request({"op": "tap"})["error"], "fresh_observation_required"
        )
        worker._request.assert_called_once()
