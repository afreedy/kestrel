import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from kestrel import adoption
from kestrel.mcp_server import MCPServer

import adoption_report


class AdoptionLog(unittest.TestCase):
    def test_skipped_semantic_actions_do_not_count(self):
        report = adoption_report.summarize([dict(op="goal", target="goal", error="not_attempted")])
        self.assertEqual(report["input_steps"], 0)
        self.assertIsNone(report["world_model_share"])

    def test_records_kinds_and_codes_without_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "adoption.jsonl"
            args = {"op": "batch", "steps": [
                {"op": "launch", "app": "Reminders"},
                {"op": "tap", "label": "Packing Test"},
                {"op": "type", "label": "Name", "text": "secret passport number"},
                {"op": "tap", "x": 33, "y": 327},
            ]}
            data = {"steps": [
                {"executed": True},
                {"executed": True, "verified": True, "routed": "ax"},
                {"executed": True, "verified": False, "routed": "ocr:target_not_found",
                 "error": "Step 3: Packing Test is not visible"},
            ]}
            with patch.dict(os.environ, {"KESTREL_ADOPTION_LOG": "1"}):
                adoption.record(args, data, client="Codex-MCP Client", path=path)
            raw = path.read_text()
            for private in ("Packing", "passport", "Reminders", "327", "Name"):
                self.assertNotIn(private, raw)
            rows = [json.loads(l) for l in raw.splitlines()]
            self.assertEqual([r["target"] for r in rows], [None, "label", "label", "xy"])
            self.assertEqual(rows[2]["error"], "message")
            self.assertEqual(rows[3]["error"], "not_attempted")
            self.assertEqual(rows[0]["client"], "codex_mcp_client")
            report = adoption_report.summarize(adoption_report.load(path, None, None, None))
            self.assertEqual(report["input_steps"], 2)
            self.assertEqual(report["world_model_share"], 0.5)

    def test_server_only_records_while_serving(self):
        self.assertFalse(MCPServer(Mock()).record_adoption)


if __name__ == "__main__":
    unittest.main()
