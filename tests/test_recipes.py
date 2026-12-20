import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import kestrel.mcp_server as mcp
from kestrel.recipes import Recipes

STEPS = [
    {"op": "tap", "label": "World Clock", "guard": "Alarms"},
    {"op": "type", "label": "Search", "guard": "World Clock", "text": "Oslo", "expect": "Oslo, Norway"},
]
OK = {"steps": [{"op": "tap", "executed": True}, {"op": "type", "executed": True, "verified": True}],
      "checkpoint": {"uncertain": False, "unattempted_after_stop": 0}}
MISSED = {"error": "expectation_missed", "recoverable": True, "executed": True,
          "steps": [{"op": "tap", "executed": True}, {"op": "type", "error": "expectation_missed"}],
          "checkpoint": {"uncertain": False, "unattempted_after_stop": 0}}


class RecipeFlow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.worker = Mock()
        self.server = mcp.MCPServer(
            self.worker,
            recipes=Recipes(self.dir / "recipes.sqlite3"),
            enforce_approvals=False,
        )
        self.ids = 0

    def call(self, reply, **args):
        self.worker.request.return_value = dict(reply)
        params = {"name": mcp.TOOL_NAME, "arguments": args}
        if args["op"] == "batch":
            self.ids += 1
            self.server.interrupts.create_marker(str(self.ids))
            params["_batch_id"] = self.ids
        res = self.server.handle_rpc({"jsonrpc": "2.0", "id": self.ids + 100, "method": "tools/call", "params": params})
        return json.loads(res["result"]["content"][0]["text"])

    def launch(self):
        return self.call({"launch_hint": "com.apple.mobiletimer", "frame": "f1"}, op="launch", app="Clock")

    def test_batch_after_launch_is_offered_on_next_launch(self):
        self.assertNotIn("recipes", self.launch())
        self.call(OK, op="batch", frame="f1", steps=STEPS)
        offered = self.launch()["recipes"]
        self.assertEqual(offered[0]["steps"], STEPS)
        self.assertEqual(offered[0]["uses"], 1)

    def test_launch_inside_batch_starts_the_recipe(self):
        records = [{"op": "launch", "launch_hint": "com.apple.mobiletimer"}, *OK["steps"]]
        self.call({**OK, "steps": records}, op="batch", steps=[{"op": "launch", "app": "Clock"}, *STEPS])
        self.assertEqual(self.launch()["recipes"][0]["steps"], STEPS)

    def test_template_does_not_store_bound_text(self):
        self.launch()
        plan = [STEPS[0], dict(STEPS[1], text="$1", expect="$1")]
        result = self.call(OK, op="batch", steps=plan, inputs=["private test query"])
        self.assertIsNotNone(result["adapter_ms"]["gap"])
        self.assertEqual(self.worker.request.call_args.args[0]["steps"][1]["text"], "private test query")
        recipe = self.launch()["recipes"][0]
        self.assertEqual(recipe["required_inputs"], 1)
        self.assertNotIn("private test query", json.dumps(recipe))
        self.assertEqual(recipe["steps"], plan)

    def test_unknown_start_screen_is_not_saved(self):
        self.call({"frame": "f0"}, op="observe")
        self.call(OK, op="batch", steps=STEPS)
        self.launch()
        self.call({}, op="tap", label="World Clock", guard="Alarms")
        self.call(OK, op="batch", steps=STEPS)
        self.assertNotIn("recipes", self.launch())

    def test_observe_between_launch_and_batch_keeps_the_start(self):
        self.launch()
        self.call({"frame": "f2"}, op="observe")
        self.call(OK, op="batch", steps=STEPS)
        self.assertIn("recipes", self.launch())

    def test_failed_or_no_change_batches_are_not_saved(self):
        for reply in (MISSED, {**OK, "steps": [{"op": "tap", "no_visible_change": True}, OK["steps"][1]]}):
            self.launch()
            self.call(reply, op="batch", steps=STEPS)
        self.assertNotIn("recipes", self.launch())

    def test_recipe_is_dropped_after_two_failures_in_a_row(self):
        self.launch()
        self.call(OK, op="batch", steps=STEPS)
        self.launch()
        self.call(MISSED, op="batch", steps=STEPS)
        self.launch()
        self.call(OK, op="batch", steps=STEPS)
        self.launch()
        self.call(MISSED, op="batch", steps=STEPS)
        self.assertEqual(self.launch()["recipes"][0]["uses"], 2)
        self.call(MISSED, op="batch", steps=STEPS)
        self.assertNotIn("recipes", self.launch())

    def test_close_forgets_the_start_screen(self):
        self.launch()
        self.call({}, op="close")
        self.call(OK, op="batch", steps=STEPS)
        self.assertNotIn("recipes", self.launch())

    def test_batch_frame_stays_out_of_the_recipe(self):
        steps = [{"op": "tap", "x": 40, "y": 200, "guard": "Alarms"}, STEPS[1]]
        self.launch()
        self.call(OK, op="batch", frame="f1", steps=steps)
        self.assertEqual(self.launch()["recipes"][0]["steps"], steps)


if __name__ == "__main__":
    unittest.main()
