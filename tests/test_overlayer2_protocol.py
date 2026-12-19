from __future__ import annotations

import struct
import unittest
from unittest import mock

import meki_overlayer2
from meki_overlayer2_protocol import (
    APP_NAME,
    MAX_MESSAGE_BYTES,
    PROTOCOL_VERSION,
    MessageDecoder,
    ProtocolError,
    SequenceGate,
    Sequencer,
    encode_message,
    make_hello,
    validate_message,
)


def _frame(seq: int = 2, generation: int = 1, **overrides) -> dict:
    message = {
        "type": "frame",
        "generation": generation,
        "seq": seq,
        "bounds": [0, 0, 800, 600],
        "clips": [{"device": "D1", "rect": [0, 0, 800, 600]}],
        "items": [{"id": "a", "rect": [10, 10, 110, 50], "text": "번역"}],
    }
    message.update(overrides)
    return message


class FramingTests(unittest.TestCase):
    def test_partial_byte_by_byte_feed_returns_complete_message(self):
        message = _frame()
        raw = encode_message(message)
        decoder = MessageDecoder()
        collected = []
        for index in range(len(raw)):
            collected.extend(decoder.feed(raw[index:index + 1]))
        self.assertEqual(collected, [message])

    def test_coalesced_messages_decode_in_order(self):
        first = _frame()
        second = _frame(seq=3, items=[])
        decoder = MessageDecoder()
        result = decoder.feed(encode_message(first) + encode_message(second))
        self.assertEqual(result, [first, second])

    def test_zero_and_oversized_length_prefix_are_rejected(self):
        for length in (0, MAX_MESSAGE_BYTES + 1):
            with self.subTest(length=length):
                decoder = MessageDecoder()
                with self.assertRaises(ProtocolError):
                    decoder.feed(struct.pack(">I", length))

    def test_invalid_json_or_non_object_body_is_rejected(self):
        for body in (b"abc", b"[]"):
            decoder = MessageDecoder()
            raw = struct.pack(">I", len(body)) + body
            with self.subTest(body=body):
                with self.assertRaises(ProtocolError):
                    decoder.feed(raw)

    def test_size_limit_is_four_mib(self):
        self.assertEqual(MAX_MESSAGE_BYTES, 4 * 1024 * 1024)


class ValidationTests(unittest.TestCase):
    def test_valid_messages_are_accepted(self):
        self.assertEqual(validate_message(make_hello(55)), "hello")
        self.assertEqual(validate_message({"type": "configure", "generation": 1, "seq": 1, "exclude_from_capture": True}), "configure")
        self.assertEqual(validate_message(_frame()), "frame")
        for message in (
            {"type": "clear", "generation": 1, "seq": 2},
            {"type": "hide_for_capture", "generation": 1, "seq": 2, "token": "t"},
            {"type": "resume_after_capture", "generation": 1, "seq": 2, "token": "t"},
            {"type": "ping", "generation": 1, "seq": 2, "nonce": 3},
            {"type": "shutdown", "generation": 1, "seq": 2},
            {"type": "ack", "generation": 1, "seq": 2, "forType": "frame", "forSeq": 1, "ok": True},
        ):
            self.assertIsInstance(validate_message(message), str)

    def test_malformed_messages_are_rejected(self):
        invalid = [
            {"type": "unknown", "generation": 1, "seq": 1},
            {"type": "clear", "generation": 1},
            {"type": "clear", "generation": 1, "seq": 0},
            {"type": "clear", "generation": 1, "seq": True},
            {"type": "configure", "generation": 1, "seq": 1, "exclude_from_capture": "yes"},
            _frame(clips=[]),
            _frame(bounds=[0, 0, 0, 10]),
            _frame(clips=[{"device": "D1", "rect": [0, 0, 0, 10]}]),
            _frame(items=[{"id": "a", "rect": [0, 0, 10, 10], "text": "1"}, {"id": "a", "rect": [20, 20, 30, 30], "text": "2"}]),
            _frame(items=[{"id": "a", "rect": [10, 10, 10, 10], "text": "1"}]),
            _frame(items=[{"id": "a", "rect": [10, 10, 20, 20], "text": 1}]),
            {"type": "hide_for_capture", "generation": 1, "seq": 1, "token": ""},
            {"type": "ack", "generation": 1, "seq": 1, "forType": "frame", "forSeq": 1},
            {"type": "hello", "app": "Other", "protocol": 1, "pid": 1},
            {"type": "hello", "app": APP_NAME, "protocol": PROTOCOL_VERSION + 1, "pid": 1},
            {"type": "hello", "app": APP_NAME, "protocol": PROTOCOL_VERSION, "pid": 0},
        ]
        for message in invalid:
            with self.subTest(message=message):
                with self.assertRaises(ProtocolError):
                    validate_message(message)


class SequenceTests(unittest.TestCase):
    def test_sequencer_increments_per_generation(self):
        sequencer = Sequencer(9)
        first = sequencer.build("clear")
        second = sequencer.build("ping")
        self.assertEqual((first["generation"], first["seq"]), (9, 1))
        self.assertEqual((second["generation"], second["seq"]), (9, 2))

    def test_gate_rejects_duplicate_and_older_messages_and_accepts_new_generation(self):
        gate = SequenceGate()
        one = Sequencer(5).build("clear")
        two = Sequencer(5).build("clear")
        two["seq"] = 2
        self.assertTrue(gate.accept(one))
        self.assertFalse(gate.accept(one))
        self.assertTrue(gate.accept(two))
        older_generation = Sequencer(4).build("clear")
        self.assertFalse(gate.accept(older_generation))
        newer_generation = Sequencer(6).build("clear")
        self.assertTrue(gate.accept(newer_generation))
        self.assertFalse(gate.accept(two))
        self.assertEqual(gate.generation, 6)
        self.assertEqual(gate.last_seq, 1)


class FakeCanvas:
    instances = []
    next_hwnd = 50000

    def __init__(self):
        FakeCanvas.next_hwnd += 1
        self._hwnd = FakeCanvas.next_hwnd
        self._items = ()
        self._hidden = False
        self._exclude = False
        self.snapshots = []
        self.visible = False
        self.deleted = False
        FakeCanvas.instances.append(self)

    @property
    def item_count(self):
        return len(self._items)

    @property
    def native_hwnd(self):
        return self._hwnd

    def winId(self):
        return self._hwnd

    def apply_snapshot(self, device, clip_rect, items, *, exclude, hidden, probe_rect=None):
        self.device = device
        self.snapshots.append((device, clip_rect, tuple(items), exclude, hidden))
        self._items = tuple(items)
        self._exclude = exclude
        self._hidden = hidden
        self.probe_rect = probe_rect
        self.visible = (not hidden) and (bool(items) or probe_rect is not None)

    def hide(self):
        self.visible = False

    def _apply_capture_affinity(self):
        return True

    def update(self):
        pass

    def deleteLater(self):
        self.deleted = True


class Overlay2ControllerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from mekicopy_theme import ensure_application
        ensure_application()

    def setUp(self):
        FakeCanvas.instances = []
        FakeCanvas.next_hwnd = 50000
        self.patches = [
            mock.patch.object(meki_overlayer2, "OverlayCanvas", FakeCanvas),
            mock.patch.object(meki_overlayer2, "_flush_dwm"),
            mock.patch.object(meki_overlayer2, "query_capture_exclusion", return_value=None),
        ]
        for patch in self.patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.controller = meki_overlayer2.Overlay2Controller()
        self.addCleanup(self.controller.close_all)
        self.sequencer = Sequencer(41)

    def _ack(self):
        return self.controller.sent_messages[-1]

    def test_frame_apply_replace_stale_and_new_generation(self):
        self.controller.handle_message(self.sequencer.build("configure", exclude_from_capture=True))
        first = self.sequencer.build(
            "frame", bounds=[0, 0, 800, 600],
            clips=[{"device": "D1", "rect": [0, 0, 800, 600]}],
            items=[
                {"id": "a", "rect": [10, 10, 210, 60], "text": "첫 번째"},
                {"id": "b", "rect": [10, 100, 310, 150], "text": "두 번째 번역문"},
            ],
        )
        self.controller.handle_message(first)
        self.controller._flush_pending_frame()
        self.assertEqual(len(self.controller.items), 2)
        self.assertEqual(len(FakeCanvas.instances), 1)
        canvas = FakeCanvas.instances[0]
        self.assertEqual(canvas.item_count, 2)
        self.assertTrue(canvas.visible)
        self.assertEqual(self._ack()["forType"], "frame")
        second = self.sequencer.build(
            "frame", bounds=[0, 0, 800, 600],
            clips=[{"device": "D1", "rect": [0, 0, 800, 600]}],
            items=[{"id": "a", "rect": [10, 10, 210, 60], "text": "교체된 번역"}],
        )
        self.controller.handle_message(second)
        self.controller._flush_pending_frame()
        self.assertEqual([item.text for item in self.controller.items], ["교체된 번역"])
        self.assertEqual(len(FakeCanvas.instances), 1)
        self.assertEqual(canvas.item_count, 1)
        sent_before = len(self.controller.sent_messages)
        self.assertIsNone(self.controller.handle_message(first))
        self.controller._flush_pending_frame()
        self.assertEqual(len(self.controller.sent_messages), sent_before)
        old_generation = Sequencer(40).build("clear")
        self.assertIsNone(self.controller.handle_message(old_generation))
        newer_generation = Sequencer(42).build("clear")
        self.assertEqual(self.controller.handle_message(newer_generation), "clear")
        self.assertEqual(self.controller.items, ())
        self.assertEqual(self._ack()["forType"], "clear")

    def test_only_latest_queued_frame_is_applied(self):
        self.controller.handle_message(self.sequencer.build("configure", exclude_from_capture=False))
        for index, text in enumerate(("old", "newest")):
            message = self.sequencer.build(
                "frame", bounds=[0, 0, 800, 600],
                clips=[{"device": "D1", "rect": [0, 0, 800, 600]}],
                items=[{"id": "a", "rect": [10, 10, 210, 60], "text": text}],
            )
            self.controller.handle_message(message)
        ack_count = sum(1 for message in self.controller.sent_messages if message.get("type") == "ack")
        self.controller._flush_pending_frame()
        self.assertEqual(self.controller.items[0].text, "newest")
        self.assertEqual(
            sum(1 for message in self.controller.sent_messages if message.get("type") == "ack"),
            ack_count + 1,
        )

    def test_clear_cancels_a_queued_frame_and_empty_frame_clears_items(self):
        self.controller.handle_message(self.sequencer.build("configure", exclude_from_capture=False))
        self.controller.handle_message(self.sequencer.build(
            "frame", bounds=[0, 0, 800, 600],
            clips=[{"device": "D1", "rect": [0, 0, 800, 600]}],
            items=[{"id": "a", "rect": [10, 10, 210, 60], "text": "queued"}],
        ))
        self.controller.handle_message(self.sequencer.build("clear"))
        self.controller._flush_pending_frame()
        self.assertEqual(self.controller.items, ())
        self.controller.handle_message(self.sequencer.build(
            "frame", bounds=[0, 0, 800, 600],
            clips=[{"device": "D1", "rect": [0, 0, 800, 600]}],
            items=[{"id": "a", "rect": [10, 10, 210, 60], "text": "shown"}],
        ))
        self.controller._flush_pending_frame()
        self.assertEqual(len(self.controller.items), 1)
        self.controller.handle_message(self.sequencer.build(
            "frame", bounds=[0, 0, 800, 600],
            clips=[{"device": "D1", "rect": [0, 0, 800, 600]}],
            items=[],
        ))
        self.controller._flush_pending_frame()
        self.assertEqual(self.controller.items, ())
        self.assertFalse(FakeCanvas.instances[0].visible)

    def test_hide_for_capture_and_resume_acknowledge_actual_state(self):
        self.controller.handle_message(self.sequencer.build("configure", exclude_from_capture=True))
        self.controller.handle_message(self.sequencer.build(
            "frame", bounds=[0, 0, 800, 600],
            clips=[{"device": "D1", "rect": [0, 0, 800, 600]}],
            items=[{"id": "a", "rect": [10, 10, 210, 60], "text": "text"}],
        ))
        self.controller._flush_pending_frame()
        canvas = FakeCanvas.instances[0]
        self.assertTrue(canvas.visible)
        hide = self.sequencer.build("hide_for_capture", token="cap-1")
        self.assertEqual(self.controller.handle_message(hide), "hide_for_capture")
        self.assertTrue(self.controller.hidden_for_capture)
        self.assertFalse(canvas.visible)
        ack = self._ack()
        self.assertTrue(ack["ok"])
        self.assertEqual(ack["status"]["hidden"], True)
        self.assertEqual(ack["token"], "cap-1")
        resume = self.sequencer.build("resume_after_capture", token="cap-1")
        self.assertEqual(self.controller.handle_message(resume), "resume_after_capture")
        self.assertFalse(self.controller.hidden_for_capture)
        self.assertTrue(canvas.visible)
        self.assertEqual(self._ack()["status"]["hidden"], False)

    def test_capture_exclusion_failure_is_reported_in_configure_ack(self):
        self.controller.handle_message(self.sequencer.build("configure", exclude_from_capture=True))
        self.controller.handle_message(self.sequencer.build(
            "frame", bounds=[0, 0, 800, 600],
            clips=[{"device": "D1", "rect": [0, 0, 800, 600]}],
            items=[{"id": "a", "rect": [10, 10, 210, 60], "text": "text"}],
        ))
        self.controller._flush_pending_frame()
        canvas = FakeCanvas.instances[0]
        with mock.patch.object(meki_overlayer2, "query_capture_exclusion", return_value=0):
            self.controller.handle_message(self.sequencer.build("configure", exclude_from_capture=True))
        status = self._ack()["status"]["capture_exclusion"]
        self.assertTrue(status["enabled"])
        self.assertFalse(status["ok"])
        self.assertEqual(status["windows"][0]["hwnd"], canvas.native_hwnd)
        self.assertEqual(status["windows"][0]["affinity"], 0)
        self.assertEqual(status["windows"][0]["requested"], meki_overlayer2.WDA_EXCLUDEFROMCAPTURE)
        with mock.patch.object(
            meki_overlayer2, "query_capture_exclusion",
            return_value=meki_overlayer2.WDA_EXCLUDEFROMCAPTURE,
        ):
            self.controller.handle_message(self.sequencer.build("configure", exclude_from_capture=True))
        self.assertTrue(self._ack()["status"]["capture_exclusion"]["ok"])

    def test_ping_ack_includes_capture_status_and_shutdown_requests_exit(self):
        events = []
        self.controller.shutdownRequested.connect(lambda: events.append("shutdown"))
        self.controller.handle_message(self.sequencer.build("ping", nonce=77))
        ack = self._ack()
        self.assertEqual(ack["forType"], "ping")
        self.assertEqual(ack["nonce"], 77)
        self.assertIn("capture_exclusion", ack["status"])
        self.assertEqual(self.controller.handle_message(self.sequencer.build("shutdown")), "shutdown")
        self.assertTrue(self.controller.shutdown_requested)
        self.assertEqual(events, ["shutdown"])
        self.assertEqual(self._ack()["forType"], "shutdown")

    def test_invalid_message_is_ignored_without_ack(self):
        before = len(self.controller.sent_messages)
        self.assertIsNone(self.controller.handle_message({"type": "frame"}))
        self.assertIsNone(self.controller.handle_message({"type": "bogus"}))
        self.assertEqual(len(self.controller.sent_messages), before)

    def test_multiple_devices_create_one_canvas_each(self):
        self.controller.handle_message(self.sequencer.build("configure", exclude_from_capture=False))
        self.controller.handle_message(self.sequencer.build(
            "frame", bounds=[0, 0, 2880, 1080],
            clips=[
                {"device": "D1", "rect": [0, 0, 1920, 1080]},
                {"device": "D2", "rect": [1920, 0, 2880, 1080]},
            ],
            items=[{"id": "a", "rect": [100, 100, 300, 160], "text": "text"}],
        ))
        self.controller._flush_pending_frame()
        self.assertEqual(self.controller.canvas_count, 2)
        self.assertEqual([canvas.device for canvas in FakeCanvas.instances], ["D1", "D2"])
        self.assertEqual([canvas.snapshots[-1][0] for canvas in FakeCanvas.instances], ["D1", "D2"])
        self.controller.handle_message(self.sequencer.build(
            "frame", bounds=[0, 0, 1920, 1080],
            clips=[{"device": "D1", "rect": [0, 0, 1920, 1080]}],
            items=[],
        ))
        self.controller._flush_pending_frame()
        self.assertEqual(self.controller.canvas_count, 1)


    def test_frame_ack_includes_capture_exclusion_status_with_device(self):
        self.controller.handle_message(self.sequencer.build("configure", exclude_from_capture=True))
        self.controller.handle_message(self.sequencer.build(
            "frame", bounds=[0, 0, 800, 600],
            clips=[{"device": "D1", "rect": [0, 0, 800, 600]}],
            items=[{"id": "a", "rect": [10, 10, 210, 60], "text": "text"}],
        ))
        with mock.patch.object(
            meki_overlayer2, "query_capture_exclusion",
            return_value=meki_overlayer2.WDA_EXCLUDEFROMCAPTURE,
        ):
            self.controller._flush_pending_frame()
        ack = self._ack()
        self.assertEqual(ack["forType"], "frame")
        capture = ack["status"]["capture_exclusion"]
        self.assertTrue(capture["ok"])
        self.assertEqual(capture["windows"][0]["device"], "D1")
        self.assertEqual(capture["windows"][0]["affinity"], 17)

    def test_resume_with_stale_token_is_rejected_and_stays_hidden(self):
        self.controller.handle_message(self.sequencer.build("configure", exclude_from_capture=True))
        self.controller.handle_message(self.sequencer.build(
            "frame", bounds=[0, 0, 800, 600],
            clips=[{"device": "D1", "rect": [0, 0, 800, 600]}],
            items=[{"id": "a", "rect": [10, 10, 210, 60], "text": "text"}],
        ))
        self.controller._flush_pending_frame()
        self.controller.handle_message(self.sequencer.build("hide_for_capture", token="cap-1"))
        stale = self.sequencer.build("resume_after_capture", token="cap-old")
        self.controller.handle_message(stale)
        self.assertFalse(self._ack()["ok"])
        self.assertTrue(self.controller.hidden_for_capture)
        self.assertFalse(FakeCanvas.instances[0].visible)
        valid = self.sequencer.build("resume_after_capture", token="cap-1")
        self.controller.handle_message(valid)
        self.assertTrue(self._ack()["ok"])
        self.assertFalse(self.controller.hidden_for_capture)
        self.assertTrue(FakeCanvas.instances[0].visible)

    def test_clear_resets_capture_token_and_hidden_state(self):
        self.controller.handle_message(self.sequencer.build("configure", exclude_from_capture=True))
        self.controller.handle_message(self.sequencer.build(
            "frame", bounds=[0, 0, 800, 600],
            clips=[{"device": "D1", "rect": [0, 0, 800, 600]}],
            items=[{"id": "a", "rect": [10, 10, 210, 60], "text": "text"}],
        ))
        self.controller._flush_pending_frame()
        self.controller.handle_message(self.sequencer.build("hide_for_capture", token="cap-1"))
        self.controller.handle_message(self.sequencer.build("clear"))
        self.assertFalse(self.controller.hidden_for_capture)
        self.assertIsNone(self.controller._capture_token)
        self.controller.handle_message(self.sequencer.build("resume_after_capture", token="cap-1"))
        self.assertFalse(self._ack()["ok"])
        self.controller.handle_message(self.sequencer.build(
            "frame", bounds=[0, 0, 800, 600],
            clips=[{"device": "D1", "rect": [0, 0, 800, 600]}],
            items=[{"id": "a", "rect": [10, 10, 210, 60], "text": "new"}],
        ))
        self.controller._flush_pending_frame()
        self.assertTrue(FakeCanvas.instances[0].visible)

    def test_client_ignores_ack_from_another_generation(self):
        from meki_overlayer2_protocol import Overlay2Client, Sequencer as ClientSequencer
        client = Overlay2Client()
        self.addCleanup(client.deleteLater)
        acks = []
        client.acknowledged.connect(acks.append)
        client._sequencer = ClientSequencer(77)
        mismatched = {
            "type": "ack", "generation": 76, "seq": 1,
            "forType": "frame", "forSeq": 2, "ok": True,
        }
        client._handle_ack(mismatched)
        self.assertEqual(acks, [])
        self.assertIsNone(client.last_ack)
        matched = dict(mismatched, generation=77)
        client._handle_ack(matched)
        self.assertEqual(acks, [matched])
        self.assertIs(client.last_ack, matched)


if __name__ == "__main__":
    unittest.main()
