from __future__ import annotations

import inspect
import unittest
import uuid
from unittest import mock

import mekicopy_companions as companions


def _owner(block="block-1"):
    return f"screen-auto:{uuid.uuid4()}:{block}"


class ScreenTranslationRequestTests(unittest.TestCase):
    def test_posts_independent_reset_context_payload_to_format_json(self):
        owner = _owner()
        with mock.patch.object(
            companions, "_json_request", return_value={"ok": True, "text": " 번역문 "}
        ) as request:
            translated = companions.request_screen_translation(
                "원문", hytrans_url="http://127.0.0.1:6996/",
                source_language="ja", context_owner=owner, timeout=42.0,
            )
        self.assertEqual(translated, "번역문")
        args, kwargs = request.call_args
        self.assertEqual(args[0], "http://127.0.0.1:6996/translate?format=json")
        self.assertEqual(args[1], {
            "text": "원문",
            "sourceLanguage": "ja",
            "realtime": True,
            "contextOwner": owner,
            "resetContext": True,
        })
        self.assertEqual(kwargs["method"], "POST")
        self.assertEqual(kwargs["timeout"], 42.0)
        self.assertNotIn("overlayer", inspect.signature(companions.request_screen_translation).parameters)
        self.assertNotIn("overlayer_url", inspect.signature(companions.request_screen_translation).parameters)

    def test_invalid_context_owner_rejected_before_request(self):
        bad = [
            "", "other:prefix:block", "screen-auto:not-a-uuid:block",
            "screen-auto:" + str(uuid.uuid4()) + ":",
            "screen-auto:" + str(uuid.uuid4()) + ":a:b",
            "screen-auto:" + str(uuid.uuid4()) + ":" + "x" * 300,
        ]
        for owner in bad:
            with self.subTest(owner=owner):
                with mock.patch.object(companions, "_json_request") as request:
                    with self.assertRaises(ValueError):
                        companions.request_screen_translation(
                            "원문", hytrans_url="http://h", source_language="ja", context_owner=owner
                        )
                request.assert_not_called()

    def test_cancellation_is_checked_before_and_after_request(self):
        owner = _owner()
        with mock.patch.object(companions, "_json_request") as request:
            with self.assertRaises(RuntimeError):
                companions.request_screen_translation(
                    "원문", hytrans_url="http://h", source_language="ja",
                    context_owner=owner, is_cancelled=lambda: True,
                )
        request.assert_not_called()

        event = [False]
        def response(*args, **kwargs):
            event[0] = True
            return {"ok": True, "text": "번역"}
        with mock.patch.object(companions, "_json_request", side_effect=response):
            with self.assertRaises(RuntimeError):
                companions.request_screen_translation(
                    "원문", hytrans_url="http://h", source_language="ja",
                    context_owner=owner, is_cancelled=lambda: event[0],
                )

    def test_failed_or_empty_translation_is_rejected(self):
        for payload in ({"ok": False, "text": "x"}, {"ok": True, "text": "  "}):
            with self.subTest(payload=payload):
                with mock.patch.object(companions, "_json_request", return_value=payload):
                    with self.assertRaises(RuntimeError):
                        companions.request_screen_translation(
                            "원문", hytrans_url="http://h", source_language="ja",
                            context_owner=_owner(),
                        )

    def test_every_block_receives_its_own_context_owner_and_resets_context(self):
        owners = [_owner(f"block-{index}") for index in range(3)]
        with mock.patch.object(
            companions, "_json_request", return_value={"ok": True, "text": "ok"}
        ) as request:
            for owner in owners:
                companions.request_screen_translation(
                    "원문", hytrans_url="http://h", source_language="ja", context_owner=owner
                )
        self.assertEqual(request.call_count, 3)
        for call, owner in zip(request.call_args_list, owners):
            self.assertTrue(call.args[1]["resetContext"])
            self.assertEqual(call.args[1]["contextOwner"], owner)
        self.assertEqual(len({call.args[1]["contextOwner"] for call in request.call_args_list}), 3)


if __name__ == "__main__":
    unittest.main()
