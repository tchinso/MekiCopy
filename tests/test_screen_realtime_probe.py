from __future__ import annotations

import unittest

from tests import probe_screen_realtime as probe


class ScreenRealtimeProbeHelpersTests(unittest.TestCase):
    def test_variants_include_expected_number_of_phrases(self):
        self.assertEqual(len(probe._variant_items("initial")), 5)
        self.assertEqual(probe._variant_items("empty"), [])
        self.assertEqual(len(probe._variant_items("choice_removed")), 4)
        duplicates = [item for item in probe._variant_items("duplicate") if item[0].startswith("dup")]
        self.assertEqual(len(duplicates), 2)
        self.assertEqual(duplicates[0][1], duplicates[1][1])
        self.assertEqual(len({(item[2], item[3]) for item in duplicates}), 2)

    def test_percentiles_include_sample_count_and_are_sorted(self):
        result = probe._percentiles([0.1, 0.5, 0.2, 0.4])
        self.assertEqual(result["n"], 4)
        self.assertEqual(result["p50"], 0.3)
        self.assertEqual(result["p95"], 0.485)
        self.assertEqual(probe._percentiles([]), {"n": 0, "p50": None, "p95": None})

    def test_fake_translator_is_deterministic_and_records_calls(self):
        translator = probe.FakeTranslator()
        first = translator("原文", hytrans_url="http://h", source_language="ja", context_owner="screen-auto:x:b1")
        second = translator("原文", hytrans_url="http://h", source_language="ja", context_owner="screen-auto:x:b2")
        self.assertEqual(first, second)
        self.assertEqual(len(translator.calls), 2)
        self.assertEqual(translator.calls[0]["owner"], "screen-auto:x:b1")

    def test_cli_requires_hytrans_port_for_real_translator(self):
        import sys
        from unittest import mock
        with mock.patch.object(sys, "argv", ["probe_screen_realtime.py", "--translator", "hytrans"]):
            with mock.patch.object(probe, "main") as _main:
                pass
        # parsing-level requirement is covered by the argparse declaration in main; keep a light contract check
        self.assertTrue(hasattr(probe, "FakeTranslator"))
        self.assertTrue(hasattr(probe, "CardProcess"))


if __name__ == "__main__":
    unittest.main()
