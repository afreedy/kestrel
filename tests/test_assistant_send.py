import unittest

from kestrel import readback
from kestrel.config import ASSISTANT_GUARD, needs_review
from kestrel.readback import field_matches
from kestrel.screen import Line, Screen
from kestrel.targeting import find_text_lines
from kestrel.validator import simplify, validate

BASE = {"op": "prepare_message", "frame": "f1", "text": "Hi there",
        "field_box": [20, 770, 380, 830], "x": 405, "y": 850}


class AssistantSendTests(unittest.TestCase):
    def test_recipient_optional_maps_to_assistant_scope(self):
        validate(dict(BASE))
        step = simplify(dict(BASE))
        self.assertEqual(step["op"], "verify_field")
        self.assertTrue(readback.assistant_scope(step))

    def test_recipient_kept_for_people(self):
        step = simplify(dict(BASE, recipient="Sam"))
        self.assertEqual(step["guard"], "Sam")
        self.assertFalse(readback.assistant_scope(step))

    def test_send_flag_and_close(self):
        validate(dict(BASE, send=True, close=True))
        with self.assertRaises(ValueError):
            validate(dict(BASE, close=True))
        self.assertNotIn("send", simplify(dict(BASE, send=True)))

    def test_guard_sentinel_cannot_be_supplied(self):
        with self.assertRaises(ValueError):
            validate(dict(BASE, recipient=ASSISTANT_GUARD))

    def test_assistant_needs_verified_bundle(self):
        a = dict(simplify(dict(BASE)), _assistant_app="net.whatsapp.WhatsApp")
        class Screen:
            frame = None
            size = [440, 956]
        try:
            miss = readback.protected_target(Screen(), Screen(), a)
        except Exception:
            self.fail("bundle check should fail closed before reading pixels")
        self.assertEqual(getattr(miss, "reason", None), "assistant_app_unverified")

    def test_review_list_trimmed(self):
        for label in ("Share", "Like", "Follow", "Allow", "Accept", "Sign in", "Log in"):
            self.assertFalse(needs_review(label), label)
        for label in ("Send", "Buy", "Pay", "Delete", "Post", "Transfer"):
            self.assertTrue(needs_review(label), label)


    def test_send_placeholder_is_typable(self):
        validate({"op": "batch", "steps": [{"op": "type", "label": "Send a message", "text": "hi"}]})
        with self.assertRaises(ValueError):
            validate({"op": "batch", "steps": [{"op": "tap", "label": "Send"}]})

    def test_wrapped_draft_grows_upward(self):
        rows = (("Quick Kestrel send test from Pico, no reply", (28, 778, 352, 799)),
                ("needed. Just checking that the composer clears.", (28, 802, 400, 824)),
                ("+ 6.3 Astra Light", (24, 840, 172, 862)))
        s = Screen(None, tuple(Line(t, b, 1) for t, b in rows))
        a = {"label": "Send a message", "text": "Quick Kestrel send test from Pico, no reply needed. "
                                                 "Just checking that the composer clears."}
        self.assertTrue(field_matches(s, a, (133, 851)))
        self.assertFalse(field_matches(s, dict(a, text="needed. Just checking"), (133, 851)))

    def test_copied_truncated_placeholder_matches(self):
        s = Screen(None, (Line("- Second Kestrel send test from Pico,....", (60, 840, 340, 862), 1),))
        tier, hits = find_text_lines(s, "Second Kestrel send test from Pico,...")
        self.assertEqual((tier, len(hits)), ("ocr_normalized", 1))

    def test_box_hint_keeps_full_width(self):
        with self.assertRaises(ValueError) as caught:
            validate(dict(BASE, field_box=[14, 762, 428, 872]))
        self.assertIn("[14, 762, 428, 833]", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
