"""WiFi failures and batch checkpoints. No device needed."""
import unittest
from unittest.mock import AsyncMock, Mock, patch

import kestrel.mcp_server as mcp
from kestrel.session import Session


class Recovery(unittest.TestCase):
    @patch("kestrel.worker.time.sleep")
    def test_plain_observation_batch_recovers(self, sleep):
        worker = mcp.Worker()
        worker._request = Mock(side_effect=[
            {"error": "wifi_stream_lost"},
            {"transport": "wifi", "frame": "new", "jpeg": "fresh"},
        ])
        result = worker.request({"op": "batch", "steps": [{"op": "observe"}]})
        self.assertEqual(result.get("frame"), "new")

    def test_never_replay_dependent_reads_or_input(self):
        for steps in [[{"op": "observe", "changed": True}],
                      [{"op": "observe"}, {"op": "tap", "label": "OK"}]]:
            worker = mcp.Worker()
            worker._request = Mock(return_value={"error": "wifi_stream_lost"})
            worker.request({"op": "batch", "steps": steps})
            worker._request.assert_called_once()


    @patch("kestrel.worker.time.sleep")
    def test_startup_stream_loss_can_retry_a_read_once(self, sleep):
        worker = mcp.Worker()
        worker._request = Mock(side_effect=[
            {"error": "wifi_stream_lost"},
            {"transport": "wifi", "frame": "new", "jpeg": "fresh"},
        ])
        self.assertEqual(worker.request({"op": "observe"})["frame"], "new")

    @patch("kestrel.worker.time.sleep")
    def test_second_disconnect_stays_a_read_failure(self, sleep):
        worker = mcp.Worker()
        worker.transport = "wifi"
        worker._request = Mock(side_effect=[EOFError(), BrokenPipeError()])
        result = worker.request({"op": "observe"})
        self.assertEqual(result["error"], "worker_disconnected")
        self.assertFalse(result["uncertain"])
        self.assertTrue(result["capture_retried"])
        self.assertFalse(worker.request({"op": "tap", "label": "Back"})["executed"])
        self.assertEqual(worker._request.call_count, 2)


class Batch(unittest.IsolatedAsyncioTestCase):
    def test_wait_for_region_inside_plan(self):
        plan = dict(op="batch", steps=[dict(op="launch", app="Clock"),
                    dict(op="wait_for", expect="World Clock", region="top")])
        mcp.validate(plan)
        self.assertEqual(mcp.simplify(plan)["steps"][1],
                         dict(op="observe", expect="World Clock", wait_region="top"))

    def test_reject_unknown_variable_before_first_action(self):
        for step in [dict(op="observe", use="cost"),
                     dict(op="observe", save="diff", prefix="Total", subtract="cost")]:
            with self.assertRaisesRegex(ValueError, "Step 2"):
                mcp.validate(dict(op="batch", steps=[dict(op="launch", app="Clock"), step]))

    async def test_connection_loss_during_condition_keeps_prior_action(self):
        session = Session(Mock(phase="result"))
        session.run = AsyncMock(return_value=dict(jpeg="first", executed=True, verified=True))
        with patch("kestrel.session.unlocked", side_effect=ConnectionResetError()):
            result = await session.batch(dict(steps=[
                dict(op="launch", app="Clock"), dict(op="tap", label="Skip", when="Skip"),
                dict(op="observe")]))
        self.assertEqual(result["stopped_at"], 2)
        self.assertEqual(result["checkpoint"]["verified"], [1])
        self.assertEqual(result["checkpoint"]["unattempted_after_stop"], 1)
        self.assertFalse(result["checkpoint"]["uncertain"])
        self.assertFalse(result["steps"][1]["executed"])
        self.assertEqual(result["error"], "ConnectionResetError")
        session.run.assert_awaited_once()

    async def test_reads_are_distinct_from_verified_actions(self):
        session = Session(Mock())
        session.run = AsyncMock(side_effect=[
            dict(jpeg="a", executed=False, verified=False),
            dict(jpeg="b", executed=True, verified=False),
        ])
        result = await session.batch(dict(steps=[dict(op="observe"),dict(op="tap", label="Back")]))
        self.assertEqual(result["checkpoint"]["observed"], [1])
        self.assertEqual(result["checkpoint"]["executed"], [2])
        self.assertEqual(result["checkpoint"]["unverified"], [2])
        self.assertEqual(result["checkpoint"]["verified"], [])


class ReadBarrier(unittest.IsolatedAsyncioTestCase):
    async def test_slow_display_check_cannot_release_an_old_frame(self):
        from kestrel.bridge import Bridge
        b = Bridge(None, None, None, None, Mock())
        b._display = AsyncMock()
        b.video.screen.side_effect = lambda since: Mock(arrived_ns=since+1, lines=[])
        def ready(screen):
            return True
        ready.need = 1
        with patch("kestrel.bridge.time.monotonic_ns", return_value=900_000_000):
            for start, expected in [(None,900_000_000),(100,800_000_000),(875_000_000,875_000_000)]:
                screen = await b.wait(ready, 1, since_ns=start)
                self.assertEqual(screen.arrived_ns, expected+1)


class RetryLimits(unittest.TestCase):
    @patch("kestrel.worker.time.sleep")
    def test_cancellation_during_backoff_stops_retry(self, sleep):
        worker = mcp.Worker()
        worker._request = Mock(return_value={"error": "wifi_stream_lost"})
        with patch("kestrel.worker.Path.exists", return_value=False):
            result = worker.request(dict(op="observe", _marker="cancelled"))
        self.assertEqual(result, dict(error="interrupted", executed=False))
        worker._request.assert_called_once()

    def test_startup_loss_never_replays_a_batch(self):
        worker = mcp.Worker()
        worker._request = Mock(return_value={"error": "wifi_stream_lost"})
        self.assertEqual(worker.request(dict(op="batch"))["error"], "wifi_stream_lost")
        worker._request.assert_called_once()
