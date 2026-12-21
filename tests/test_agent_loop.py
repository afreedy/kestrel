"""Offline tests for Phase 2 streaming parser, speech speculation, corrections, and providers (Items 30-34)."""

import unittest

from kestrel.agent_loop import (
    ActionStreamParser,
    AgentBudget,
    AgentRuntimeConfig,
    ProviderSpec,
    SpeechSpeculator,
    TaskContext,
    VoiceCorrectionController,
    match_local_voice_command,
)
from kestrel.approval import ApprovalManager
from kestrel.execution import SingleInputDriverGuard
from kestrel.geometry import DEFAULT_GEOMETRY
from kestrel.interrupt import InterruptController
from kestrel.snapshot import ControlNode, ScreenSnapshot


def _snap(obs_id: str) -> ScreenSnapshot:
    c = ControlNode(ref=f"{obs_id}:1", role="button", label="Attach", visible=True, visible_bounds=(8, 508, 48, 548))
    return ScreenSnapshot(
        observation_id=obs_id,
        observation_seq=int(obs_id[1:]),
        input_generation=1,
        frame_id="f1",
        geometry=DEFAULT_GEOMETRY,
        app={"bundle_id": "com.apple.mobiletimer"},
        timestamps={},
        keyboard_visible=False,
        keyboard_bounds=None,
        modal_state="none",
        interruptions=(),
        coverage_warnings=(),
        sources_used=("ax",),
        controls=(c,),
        compact_refs=(c.ref,),
    )


class TestAgentLoopPhase2(unittest.TestCase):
    def test_streaming_parser_emits_completed_lines_and_drops_stale_or_cancelled(self):
        ic = InterruptController()
        snap = _snap("s42")
        parser = ActionStreamParser(interrupts=ic, expected_observation_id="s42")

        # Partial delta emits nothing until newline completes
        self.assertEqual(parser.feed('{"op":"tap","re', current_snapshot=snap), [])
        out = parser.feed('f":"s42:1"}\n', current_snapshot=snap)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].status, "accepted")
        self.assertEqual(out[0].action["ref"], "s42:1")

        # Stale ref on older observation dropped
        out_stale = parser.feed('{"op":"tap","ref":"s41:1"}\n', current_snapshot=snap)
        self.assertEqual(out_stale[0].status, "dropped_stale")

        # Incomplete trailing JSON dropped on finish
        parser.feed('{"op":"tap","label":"Oslo', current_snapshot=snap)
        fin = parser.finish(current_snapshot=snap, drop_incomplete=True)
        self.assertEqual(fin[0].status, "dropped_invalid")
        self.assertEqual(fin[0].reason, "incomplete_trailing_json")

        # Interrupt immediately drops subsequent lines
        parser2 = ActionStreamParser(interrupts=ic, expected_observation_id="s42")
        ic.stop("user_stop")
        self.assertEqual(parser2.feed('{"op":"tap","ref":"s42:1"}\n', current_snapshot=snap), [])

    def test_partial_speech_speculation_holds_typing_and_consequential(self):
        apps = [("Clock", "com.apple.mobiletimer"), ("Settings", "com.apple.Preferences"), ("Telegram", "ph.telegra.Telegraph")]
        spec = SpeechSpeculator(apps, speculative_navigation=True)

        # Safe unambiguous navigation allowed on partial when enabled
        p1 = spec.evaluate_partial("open Clock", is_final=False)
        self.assertTrue(p1.prepare_observation)
        self.assertEqual(p1.permitted_action, {"op": "launch", "bundle": "com.apple.mobiletimer"})

        # Consequential / typing speech held for final transcript
        p2 = spec.evaluate_partial("open Telegram and send hello", is_final=False)
        self.assertIsNone(p2.permitted_action)
        self.assertEqual(p2.held_reason, "held_for_final_transcript")

        # Disabled speculative nav holds launch until final
        spec_off = SpeechSpeculator(apps, speculative_navigation=False)
        p3 = spec_off.evaluate_partial("open Settings", is_final=False)
        self.assertIsNone(p3.permitted_action)
        self.assertEqual(p3.held_reason, "speculative_navigation_disabled")

    def test_local_commands_corrections_and_independent_stop(self):
        self.assertEqual(match_local_voice_command("Please stop stop!"), "stop")
        self.assertEqual(match_local_voice_command("um go home"), "home")
        self.assertEqual(match_local_voice_command("scroll down"), "scroll_down")
        self.assertIsNone(match_local_voice_command("stop the timer"))

        ic = InterruptController()
        am = ApprovalManager()
        rec = am.request_approval("sess1", "f1", {"op": "tap", "label": "Send"})
        self.assertEqual(len(am.pending_records()), 1)

        ctrl = VoiceCorrectionController(interrupts=ic, approvals=am, speculator=SpeechSpeculator([("Clock", "com.apple.mobiletimer")]))
        res = ctrl.handle_transcript("actually open Clock", is_final=True)
        self.assertTrue(res["interrupted_prior_plan"])
        self.assertEqual(len(am.pending_records()), 0)  # pending approval revoked!
        self.assertEqual(ctrl.context.selected_app, "com.apple.mobiletimer")

        # Independent UI stop bypasses speech recognition
        stop_res = ctrl.trigger_independent_stop("hardware_button")
        self.assertTrue(stop_res["stopped"])
        self.assertEqual(stop_res["source"], "independent_ui_stop")

    def test_provider_config_budget_caps_and_input_reconciliation(self):
        guard = SingleInputDriverGuard("hid")
        cfg = AgentRuntimeConfig(budget=AgentBudget(max_actions=2, max_cost_usd=0.05), input_guard=guard)
        cloud = ProviderSpec(name="remote_model", kind="action_model", local_only=False, sends_screenshots=True, sends_text=True)

        # Consent required before switching to off-device cloud provider
        with self.assertRaises(PermissionError):
            cfg.switch_provider(cloud)

        cfg.grant_consent("remote_model")
        # Pending uncertain touch blocks switch until reconciled
        guard.begin_touch("hid")
        guard.mark_touch_uncertain()
        with self.assertRaises(RuntimeError):
            cfg.switch_provider(cloud, observed_reconciled=False)

        out = cfg.switch_provider(cloud, observed_reconciled=True)
        self.assertTrue(out["switched"])
        self.assertEqual(cfg.action_model.name, "remote_model")

        cfg.budget.record_action()
        cfg.budget.record_action()
        ok, reason = cfg.budget.check()
        self.assertFalse(ok)
        self.assertEqual(reason, "max_actions_exceeded")

    def test_ephemeral_task_context_privacy(self):
        ctx = TaskContext(goal="Check Oslo time")
        ctx.update_draft(app_bundle="ph.telegra.Telegraph", recipient_label="Sam", text_length=18, control_ref="s1:3")
        ctx.record_step("launch", verified=True, target_summary="Clock")
        summary = ctx.safe_summary()
        self.assertTrue(summary["ephemeral_only"])
        self.assertTrue(summary["has_unsent_draft"])
        self.assertEqual(summary["completed_steps"], 1)


if __name__ == "__main__":
    unittest.main()
