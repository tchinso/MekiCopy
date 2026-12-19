from __future__ import annotations

import unittest

from mekicopy_screen_regions import PixelRect
from meki_overlayer2_layout import (
    DEFAULT_FONT_FAMILY,
    MIN_FONT_PIXELS,
    LayoutDiagnostics,
    layout_items,
    text_fits,
)

LONG_KO = "이 문장은 원래 영역보다 훨씬 긴 번역문이라서 주변의 빈 공간을 활용해야 합니다."
SCREEN = PixelRect(0, 0, 1920, 1080)


class Overlay2LayoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from mekicopy_theme import ensure_application
        ensure_application()

    def test_short_text_uses_large_font_in_original_rect(self):
        diagnostics = LayoutDiagnostics()
        result = layout_items(
            [{"id": "a", "rect": [100, 100, 500, 170], "text": "안녕하세요"}],
            bounds=SCREEN, diagnostics=diagnostics,
        )
        self.assertEqual(len(result), 1)
        item = result[0]
        self.assertEqual(item.id, "a")
        self.assertEqual(item.rect, PixelRect(100, 100, 500, 170))
        self.assertEqual(item.text, "안녕하세요")
        self.assertFalse(item.truncated)
        self.assertGreater(item.font_pixel_size, MIN_FONT_PIXELS)
        self.assertTrue(text_fits(
            item.text, item.rect.width - 8, item.rect.height - 8,
            DEFAULT_FONT_FAMILY, item.font_pixel_size,
        ))
        self.assertEqual(diagnostics.expanded_count, 0)
        self.assertEqual(diagnostics.truncated_count, 0)

    def test_long_translation_expands_into_nearby_free_space(self):
        rect = PixelRect(100, 100, 260, 140)
        self.assertFalse(
            text_fits(LONG_KO, rect.width - 8, rect.height - 8, DEFAULT_FONT_FAMILY, MIN_FONT_PIXELS)
        )
        diagnostics = LayoutDiagnostics()
        item = layout_items(
            [{"id": "a", "rect": rect, "text": LONG_KO}],
            bounds=SCREEN, diagnostics=diagnostics,
        )[0]
        self.assertFalse(item.truncated)
        self.assertGreater(item.rect.area, rect.area)
        self.assertGreaterEqual(item.font_pixel_size, MIN_FONT_PIXELS)
        self.assertGreaterEqual(item.rect.left, SCREEN.left)
        self.assertLessEqual(item.rect.right, SCREEN.right)
        self.assertEqual(item.text, LONG_KO)
        self.assertEqual(diagnostics.expanded_count, 1)
        self.assertEqual(diagnostics.truncated_count, 0)

    def test_insufficient_space_ellipsizes_last_line_and_records_it(self):
        rect = PixelRect(100, 100, 260, 140)
        diagnostics = LayoutDiagnostics()
        item = layout_items(
            [{"id": "a", "rect": rect, "text": LONG_KO}],
            bounds=rect, diagnostics=diagnostics,
        )[0]
        self.assertTrue(item.truncated)
        self.assertEqual(item.rect, rect)
        self.assertEqual(item.font_pixel_size, MIN_FONT_PIXELS)
        self.assertTrue(item.text.rstrip().endswith("…"))
        self.assertLess(len(item.text), len(LONG_KO))
        self.assertEqual(diagnostics.truncated_count, 1)

    def test_unbroken_long_text_wraps_without_truncation(self):
        item = layout_items(
            [{"id": "a", "rect": [100, 100, 500, 170], "text": "A" * 200}],
            bounds=SCREEN,
        )[0]
        self.assertFalse(item.truncated)
        self.assertEqual(item.text, "A" * 200)
        self.assertGreater(item.rect.area, PixelRect(100, 100, 500, 170).area)

    def test_translations_never_intrude_other_sources_or_previous_placements(self):
        inputs = [
            {"id": "a", "rect": [100, 100, 300, 140], "text": LONG_KO},
            {"id": "b", "rect": [100, 200, 300, 240], "text": "짧은 선택지"},
            {"id": "c", "rect": [100, 400, 300, 440], "text": LONG_KO},
        ]
        originals = [PixelRect(*item["rect"]) for item in inputs]
        results = layout_items(inputs, bounds=SCREEN)
        self.assertEqual([item.id for item in results], ["a", "b", "c"])
        for index, item in enumerate(results):
            for other_index, original in enumerate(originals):
                if index == other_index:
                    continue
                self.assertIsNone(item.rect.intersection(original), (index, other_index))
        for first in range(len(results)):
            for second in range(first + 1, len(results)):
                self.assertIsNone(results[first].rect.intersection(results[second].rect))

    def test_expansion_respects_blocker_and_screen_edge(self):
        rect = PixelRect(1200, 100, 1360, 140)
        blocker = PixelRect(1360, 100, 1800, 140)
        results = layout_items(
            [
                {"id": "a", "rect": rect, "text": LONG_KO},
                {"id": "b", "rect": blocker, "text": "옆 텍스트"},
            ],
            bounds=PixelRect(0, 0, 1920, 1080),
        )
        self.assertEqual(len(results), 2)
        self.assertIsNone(results[0].rect.intersection(blocker))
        self.assertLessEqual(results[0].rect.right, 1920)
        self.assertLessEqual(results[1].rect.right, 1920)

    def test_empty_text_and_zero_area_are_skipped(self):
        results = layout_items(
            [
                {"id": "a", "rect": [0, 0, 100, 40], "text": "   "},
                {"id": "b", "rect": [0, 0, 0, 0], "text": "hello"},
                {"id": "c", "rect": [10, 10, 210, 60], "text": "ok"},
            ],
            bounds=SCREEN,
        )
        self.assertEqual([item.id for item in results], ["c"])


if __name__ == "__main__":
    unittest.main()
