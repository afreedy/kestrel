"""Offline tests for Kestrel Harness Bridge and agent-driven iOS app setup."""

import io
import json
import sys
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout

from kestrel.cli import main as cli_main
from kestrel.harness_bridge import (
    HARNESS_BRIDGE_VERSION,
    HarnessBridgeConfig,
    HarnessBridgeServer,
    build_pairing_uri,
)
from kestrel.ios_setup import build_and_install_ios_app, derive_bundle_prefix, diagnose_ios_setup


class TestIosHarnessBridgeAndSetup(unittest.TestCase):
    def test_pairing_uri_encodes_kind_url_token_and_model(self):
        uri = build_pairing_uri(
            name="Local Harness",
            url="http://192.168.1.20:8787/",
            kind="kestrel_bridge",
            token="tok_secret",
            model="any-model-1",
        )
        self.assertTrue(uri.startswith("kestrel://link?"))
        self.assertIn("kind=kestrel_bridge", uri)
        self.assertIn("model=any-model-1", uri)
        self.assertIn("token=tok_secret", uri)

    def test_harness_bridge_info_plan_stop_and_auth(self):
        planner_script = (
            "import json, os, sys; "
            "req = json.loads(sys.stdin.read()); "
            "print(json.dumps({'op':'tap','target':'Stopwatch','rationale': f\"model={os.environ.get('KESTREL_HARNESS_MODEL')} effort={os.environ.get('KESTREL_HARNESS_REASONING_EFFORT')} goal={req['goal']}\"}))"
        )
        cfg = HarnessBridgeConfig(
            name="Test Harness",
            bind_host="127.0.0.1",
            port=0,
            token="kht_test_token",
            upstream_kind="command",
            planner_command=[sys.executable, "-c", planner_script],
            models=[
                {"id": "fast-model", "display_name": "Fast Model"},
                {"id": "deep-model", "display_name": "Deep Model"},
            ],
            default_model="fast-model",
            advertise_bonjour=False,
        )
        server = HarnessBridgeServer(cfg)
        server.start_background()
        try:
            base = f"http://127.0.0.1:{server.port}"

            # 1. Missing auth token is rejected
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"{base}/v1/harness/info", timeout=3.0)
            self.assertEqual(ctx.exception.code, 401)

            # 2. Authorized /v1/harness/info advertises all harness models
            req = urllib.request.Request(
                f"{base}/v1/harness/info",
                headers={"Authorization": "Bearer kht_test_token"},
            )
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                info = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(info["harness_name"], "Test Harness")
            self.assertEqual(info["protocol_version"], HARNESS_BRIDGE_VERSION)
            self.assertEqual([m["id"] for m in info["models"]], ["fast-model", "deep-model"])

            # 3. Authorized /v1/harness/plan forwards the chosen model to the harness command
            plan_body = json.dumps(
                {
                    "goal": "open stopwatch",
                    "model": "deep-model",
                    "reasoning_effort": "high",
                    "observation_id": "r1",
                    "screen_summary": "obs=r1 controls=1",
                }
            ).encode("utf-8")
            plan_req = urllib.request.Request(
                f"{base}/v1/harness/plan",
                data=plan_body,
                headers={"Authorization": "Bearer kht_test_token", "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(plan_req, timeout=5.0) as resp:
                planned = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(planned["model"], "deep-model")
            self.assertEqual(planned["reasoning_effort"], "high")
            self.assertEqual(planned["step"]["op"], "tap")
            self.assertEqual(planned["step"]["target"], "Stopwatch")
            self.assertIn("model=deep-model", planned["step"]["rationale"])
            self.assertIn("effort=high", planned["step"]["rationale"])

            # 4. /v1/harness/stop succeeds cleanly
            stop_req = urllib.request.Request(
                f"{base}/v1/harness/stop",
                data=b"{}",
                headers={"Authorization": "Bearer kht_test_token", "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(stop_req, timeout=3.0) as resp:
                stopped = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(stopped["stopped"])
        finally:
            server.stop()

    def test_harness_bridge_run_endpoint_with_executor_command(self):
        exec_script = (
            "import json, os, sys; "
            "req = json.loads(sys.stdin.read()); "
            "print(json.dumps({'ok': True, 'summary': f\"ran {req['goal']} via {os.environ.get('KESTREL_HARNESS_MODEL')}:{os.environ.get('KESTREL_HARNESS_REASONING_EFFORT')}\", 'steps_completed': 2}))"
        )
        cfg = HarnessBridgeConfig(
            name="Run Harness",
            bind_host="127.0.0.1",
            port=0,
            token="kht_run_tok",
            executor_command=[sys.executable, "-c", exec_script],
            advertise_bonjour=False,
        )
        server = HarnessBridgeServer(cfg)
        server.start_background()
        try:
            body = json.dumps({"goal": "open Clock", "model": "Codex:gpt-6.3-astra", "reasoning_effort": "low"}).encode("utf-8")
            req = urllib.request.Request(
                f"http://127.0.0.1:{server.port}/v1/harness/run",
                data=body,
                headers={"Authorization": "Bearer kht_run_tok", "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                out = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(out["ok"])
            self.assertEqual(out["steps_completed"], 2)
            self.assertIn("Codex:gpt-6.3-astra:low", out["summary"])

            # Async job mode returns 202 + job_id immediately and completes on GET /v1/harness/jobs/<id>
            async_body = json.dumps({"goal": "open Settings", "model": "Claude:haiku", "async": True}).encode("utf-8")
            async_req = urllib.request.Request(
                f"http://127.0.0.1:{server.port}/v1/harness/run",
                data=async_body,
                headers={"Authorization": "Bearer kht_run_tok", "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(async_req, timeout=5.0) as resp:
                self.assertEqual(resp.status, 202)
                started = json.loads(resp.read().decode("utf-8"))
            job_id = started["job_id"]
            final = None
            import time
            for _ in range(30):
                poll_req = urllib.request.Request(
                    f"http://127.0.0.1:{server.port}/v1/harness/jobs/{job_id}",
                    headers={"Authorization": "Bearer kht_run_tok"},
                )
                with urllib.request.urlopen(poll_req, timeout=3.0) as resp:
                    cur = json.loads(resp.read().decode("utf-8"))
                if cur["status"] != "running":
                    final = cur
                    break
                time.sleep(0.05)
            self.assertIsNotNone(final)
            self.assertEqual(final["status"], "completed")
            self.assertTrue(final["ok"])
        finally:
            server.stop()

    def test_ios_setup_diagnostics_and_dry_run_never_leak_personal_info(self):
        prefix = derive_bundle_prefix("TEAM123456")
        self.assertEqual(prefix, "dev.kestrel.team123456")

        diag = diagnose_ios_setup()
        self.assertTrue(diag["optional"])
        self.assertFalse(diag["required_for_mac_mcp"])
        self.assertNotIn("@", json.dumps(diag))

        dry = build_and_install_ios_app(
            harness_name="Local Harness",
            harness_url="http://127.0.0.1:8787",
            harness_model="fast-model",
            dry_run=True,
        )
        self.assertTrue(dry["dry_run"])
        self.assertTrue(dry["pairing_uri_generated"])
        self.assertTrue(dry["bundle_id"].endswith(".phone"))

    def test_cli_harness_bridge_once_json(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(
                [
                    "harness-bridge",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    "0",
                    "--name",
                    "CLI Test",
                    "--models",
                    "m1,m2",
                    "--no-bonjour",
                    "--once",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["status"], "listening")
        self.assertTrue(parsed["pairing_uri"].startswith("kestrel://link?"))


if __name__ == "__main__":
    unittest.main()
