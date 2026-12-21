"""Offline unit tests for bounded AX archive codec, remoteAXService decoding, and doctor probe."""

import asyncio
import plistlib
import unittest

from kestrel.ax_archive import (
    AXArchiveError,
    AXObject,
    AXPoint,
    AXRect,
    AXTranslationObject,
    decode_archive,
    encode_request,
    parse_point_string,
    parse_rect_string,
)
from kestrel.ax_remote import (
    ATTR_CHILDREN,
    ATTR_ENABLED,
    ATTR_FRAME,
    ATTR_HINT,
    ATTR_IDENTIFIER,
    ATTR_LABEL_PLAIN,
    ATTR_ROLE,
    ATTR_SNAPSHOT,
    ATTR_TRAITS,
    ATTR_VALUE,
    ATTR_VISIBLE_CHILDREN,
    NATIVE_BUNDLE_ID,
    NATIVE_CLASS_NAME,
    NATIVE_FRAME,
    NATIVE_HINT,
    NATIVE_IDENTIFIER,
    NATIVE_LABEL,
    NATIVE_TRAITS,
    NATIVE_VALUE,
    NATIVE_VISIBLE,
    REMOTE_AX_SERVICE,
    RemoteAXError,
    build_tree_from_dump,
    decode_traits,
    parse_explicit_snapshot,
    parse_tree_dump_envelope,
    probe_remote_ax,
    resolve_role,
)
from kestrel.doctor import CheckResult, run_doctor


def _make_archive(objects: list, root_idx: int = 1) -> bytes:
    return plistlib.dumps(
        {
            "$version": 100_000,
            "$archiver": "NSKeyedArchiver",
            "$top": {"root": plistlib.UID(root_idx)},
            "$objects": objects,
        },
        fmt=plistlib.FMT_BINARY,
    )


class TestAXArchive(unittest.TestCase):
    def test_request_roundtrip_snapshot_and_hittest(self):
        tok = AXTranslationObject(pid=420, object_id=9876543210, is_application=True)
        raw = encode_request(2, {"parameter": {"maxDepth": 12}}, translation=tok, attribute_type=ATTR_SNAPSHOT)
        decoded = decode_archive(raw)
        self.assertIsInstance(decoded, AXObject)
        self.assertEqual(decoded.class_name, "AXPTranslatorRequest")
        self.assertEqual(decoded.get("requestType"), 2)
        self.assertEqual(decoded.get("attributeType"), 52)
        self.assertEqual(decoded.get("actionType"), 0)
        self.assertEqual(decoded.get("translation").key, (420, 9876543210))

        hit_raw = encode_request(6, {"point": (220.5, 480.0), "displayId": 0}, wrap_nsdata=True)
        hit_dec = decode_archive(hit_raw)
        self.assertEqual(hit_dec.get("requestType"), 6)
        self.assertEqual(hit_dec.get("parameters")["point"], AXPoint(220.5, 480.0))

    def test_rejects_write_request_types(self):
        tok = AXTranslationObject(pid=1, object_id=1)
        with self.assertRaises(ValueError):
            encode_request(7, {}, translation=tok)

    def test_cycle_and_budget_protection(self):
        # Self-referential object cycle
        objects = [
            "$null",
            {"$class": plistlib.UID(2), "next": plistlib.UID(1), "name": "loop"},
            {"$classname": "Thing", "$classes": ["Thing", "NSObject"]},
        ]
        raw = _make_archive(objects)
        res = decode_archive(raw, strict_cycles=False)
        self.assertIsInstance(res, AXObject)
        self.assertIsNone(res.get("next"))
        self.assertEqual(res.get("name"), "loop")
        with self.assertRaises(AXArchiveError) as ctx:
            decode_archive(raw, strict_cycles=True)
        self.assertEqual(ctx.exception.code, "cycle")

        # Work budget cap
        with self.assertRaises(AXArchiveError) as ctx2:
            decode_archive(raw, max_steps=2)
        self.assertEqual(ctx2.exception.code, "work_limit")

    def test_rect_and_point_parsing(self):
        self.assertEqual(parse_rect_string("{{10.5, 20}, {100, 44.5}}"), AXRect(10.5, 20.0, 100.0, 44.5))
        self.assertIsNone(parse_rect_string("{{inf, inf}, {0, 0}}"))
        self.assertEqual(parse_point_string("{220, 478.5}"), AXPoint(220.0, 478.5))


class TestAXHierarchyAndFreshness(unittest.TestCase):
    def test_explicit_snapshot_handles_webview_unknowns_and_truncation(self):
        root = AXTranslationObject(pid=100, object_id=1, is_application=True)
        btn = AXTranslationObject(pid=100, object_id=2)
        web = AXTranslationObject(pid=250, object_id=9)
        snapshot = {
            "UIAccessibilitySnapshotKeyElement": root,
            "UIAccessibilitySnapshotKeyChildrenCount": 2,
            "UIAccessibilitySnapshotKeyAttributes": {
                NATIVE_LABEL: "Telegram",
                NATIVE_BUNDLE_ID: "ph.telegra.Telegraph",
                NATIVE_FRAME: AXRect(0, 0, 440, 956),
            },
            "UIAccessibilitySnapshotKeyChildren": [
                {
                    "UIAccessibilitySnapshotKeyElement": btn,
                    "UIAccessibilitySnapshotKeyChildrenCount": 0,
                    "UIAccessibilitySnapshotKeyAttributes": {
                        NATIVE_LABEL: "Send",
                        NATIVE_IDENTIFIER: "composer.send",
                        NATIVE_TRAITS: 1 << 0,
                        NATIVE_FRAME: AXRect(380, 520, 44, 44),
                        NATIVE_VISIBLE: True,
                    },
                    "UIAccessibilitySnapshotKeyChildren": [],
                },
                {
                    "UIAccessibilitySnapshotKeyElement": web,
                    "UIAccessibilitySnapshotKeyChildrenCount": 1,  # truncated child
                    "UIAccessibilitySnapshotKeyAttributes": {
                        NATIVE_CLASS_NAME: "AXRemoteElement",
                        NATIVE_VALUE: "",  # empty string distinct from None!
                    },
                    "UIAccessibilitySnapshotKeyChildren": [],
                },
            ],
        }
        tree = parse_explicit_snapshot(snapshot, root)
        self.assertEqual(len(tree.nodes), 3)
        self.assertTrue(tree.truncated)
        self.assertIn("snapshot_children_truncated", tree.warnings)
        self.assertEqual(tree.apps[0].bundle_id, "ph.telegra.Telegraph")
        send_node = tree.nodes[1]
        self.assertEqual(send_node.role, "button")
        self.assertEqual(send_node.label, "Send")
        self.assertEqual(send_node.identifier, "composer.send")
        self.assertTrue(send_node.enabled)
        web_node = tree.nodes[2]
        self.assertTrue(web_node.external_process)
        self.assertEqual(web_node.pid, 250)
        self.assertEqual(web_node.app_pid, 100)
        self.assertEqual(web_node.value, "")
        self.assertIsNone(web_node.enabled)  # unknown stays None, never fabricated False

    def test_subscribed_dump_two_pass_merge_and_mismatch_rejection(self):
        app = AXTranslationObject(pid=50, object_id=1, is_application=True)
        field = AXTranslationObject(pid=50, object_id=2)
        env1 = {
            "resultData": {
                "treeDumpType": "AXPTreeDumpTypeInitialDump",
                "treeDump": [
                    {"associatedRequestType": 4, "resultData": app},
                    {
                        "associatedRequestType": 5,
                        "associatedTranslationObject": app,
                        "resultData": {
                            ATTR_LABEL_PLAIN: "Clock",
                            ATTR_FRAME: AXRect(0, 0, 440, 956),
                            ATTR_VISIBLE_CHILDREN: [field],
                        },
                    },
                    {
                        "associatedRequestType": 5,
                        "associatedTranslationObject": field,
                        "resultData": {
                            ATTR_LABEL_PLAIN: "Search",
                            ATTR_VALUE: "Oslo",
                            ATTR_TRAITS: (1 << 10) | (1 << 18) | (1 << 21),
                            ATTR_FRAME: AXRect(16, 110, 408, 36),
                            ATTR_ENABLED: 1,
                        },
                    },
                ],
            }
        }
        env2 = {
            "resultData": {
                "treeDumpType": "AXPTreeDumpTypeAdditionalData",
                "treeDump": [
                    {"associatedRequestType": 4, "resultData": app},
                    {"associatedRequestType": 5, "associatedTranslationObject": app, "resultData": {}},
                    {
                        "associatedRequestType": 5,
                        "associatedTranslationObject": field,
                        "resultData": {ATTR_IDENTIFIER: "clock.city.search", ATTR_HINT: "Search cities"},
                    },
                ],
            }
        }
        d1 = parse_tree_dump_envelope(env1)
        d2 = parse_tree_dump_envelope(env2)
        self.assertIsNotNone(d1)
        self.assertIsNotNone(d2)
        self.assertTrue(d1.same_elements(d2))
        merged = d1.absorb(d2)
        tree = build_tree_from_dump(merged, mode="subscribed_full")
        self.assertEqual(len(tree.nodes), 2)
        search = tree.nodes[1]
        self.assertEqual(search.role, "search_field")
        self.assertEqual(search.identifier, "clock.city.search")
        self.assertEqual(search.hint, "Search cities")
        self.assertTrue(search.focused)
        self.assertEqual(search.value, "Oslo")

    def test_role_and_traits_decoding(self):
        self.assertIn("toggle", decode_traits(1 << 53))
        role, inferred = resolve_role(3, 1 << 53)
        self.assertEqual((role, inferred), ("switch", False))
        role2, inferred2 = resolve_role(None, None, has_text=True)
        self.assertEqual((role2, inferred2), ("text", True))

    def test_probe_missing_service_and_doctor_integration(self):
        class FakeRsd:
            product_version = "27.2.1"
            peer_info = {"Services": {}}

        res = asyncio.run(probe_remote_ax(FakeRsd(), transport="wifi"))
        self.assertEqual(res.status, "missing")
        self.assertEqual(res.service, REMOTE_AX_SERVICE)

        report = asyncio.run(run_doctor(offline=True))
        names = [c["name"] for c in report["checks"]]
        self.assertIn("remote_ax", names)

        async def fake_ax(_udid, _tr):
            return CheckResult("remote_ax", "pass", "Available")

        async def fake_usb(_udid):
            return CheckResult("usb_device", "pass", "ok"), CheckResult("coredevice_tunnel", "pass", "ok")

        async def fake_wifi(_udid):
            return CheckResult("wifi_tunnel", "skip", "usb")

        report2 = asyncio.run(run_doctor(offline=False, usb_probe=fake_usb, wifi_probe=fake_wifi, ax_probe=fake_ax))
        self.assertTrue(report2["ok"])
        self.assertTrue(any(c["name"] == "remote_ax" and c["status"] == "pass" for c in report2["checks"]))


if __name__ == "__main__":
    unittest.main()
