from __future__ import annotations

import math
import unittest

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QTextLayout, QTextOption

from mekicopy_screen_regions import PixelRect
from meki_overlayer2 import OverlayCanvas
from meki_overlayer2_layout import (
    DEFAULT_FONT_FAMILY,
    MIN_FONT_PIXELS,
    PADDING,
    LayoutDiagnostics,
    layout_items,
    text_fits,
)

LONG_KO = "이 문장은 원래 영역보다 훨씬 긴 번역문이라서 주변의 빈 공간을 활용해야 합니다."
SCREEN = PixelRect(0, 0, 1920, 1080)


def _line_bands(text: str, font: QFont, width: float) -> list[tuple[float, float]]:
    """Return the y offset and height each wrapped line should occupy."""
    bands: list[tuple[float, float]] = []
    y = 0.0
    for paragraph in text.split("\n"):
        layout = QTextLayout(paragraph, font)
        option = QTextOption()
        option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        layout.setTextOption(option)
        layout.beginLayout()
        while True:
            line = layout.createLine()
            if not line.isValid():
                break
            line.setLineWidth(width)
            height = float(line.height())
            bands.append((y, height))
            y += height
        layout.endLayout()
    return bands


def _opaque_pixel_count(
    image: QImage,
    top: int,
    bottom: int,
    left: int = 0,
    right: int | None = None,
) -> int:
    right = image.width() if right is None else right
    count = 0
    for y in range(max(0, top), min(image.height(), bottom)):
        for x in range(max(0, left), min(image.width(), right)):
            if image.pixelColor(x, y).alpha() > 0:
                count += 1
    return count


class Overlay2LayoutTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from mekicopy_theme import ensure_application
        ensure_application()

    def _assert_fits_inside(self, item, bounds: PixelRect) -> None:
        self.assertGreaterEqual(item.rect.left, bounds.left)
        self.assertGreaterEqual(item.rect.top, bounds.top)
        self.assertLessEqual(item.rect.right, bounds.right)
        self.assertLessEqual(item.rect.bottom, bounds.bottom)
        self.assertFalse(item.truncated)
        self.assertTrue(text_fits(
            item.text, item.rect.width - 2 * PADDING, item.rect.height - 2 * PADDING,
            DEFAULT_FONT_FAMILY, item.font_pixel_size,
        ), item)

    def _assert_no_overlap(self, results) -> None:
        for index, item in enumerate(results):
            self.assertGreater(item.rect.area, 0)
            for other in results[index + 1:]:
                self.assertIsNone(
                    item.rect.intersection(other.rect), (item.id, other.id, item.rect, other.rect)
                )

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

    def test_overlapping_name_and_dialogue_are_separated_without_losing_text(self):
        inputs = [
            {"id": "name", "rect": [100, 100, 270, 144], "text": "아리"},
            {"id": "dialogue", "rect": [100, 136, 640, 198], "text": "오늘은 어디로 갈까요?"},
        ]
        diagnostics = LayoutDiagnostics()
        results = layout_items(inputs, bounds=SCREEN, diagnostics=diagnostics)
        self.assertEqual([item.id for item in results], ["name", "dialogue"])
        self.assertEqual([item.text for item in results], ["아리", "오늘은 어디로 갈까요?"])
        by_id = {item.id: item for item in results}
        self.assertEqual(by_id["name"].rect.bottom, 140)
        self.assertEqual(by_id["dialogue"].rect.top, 140)
        self.assertLessEqual(by_id["name"].rect.bottom, by_id["dialogue"].rect.top)
        self._assert_no_overlap(results)
        for item in results:
            self._assert_fits_inside(item, SCREEN)
        self.assertEqual(diagnostics.expanded_count, 0)
        self.assertEqual(diagnostics.truncated_count, 0)

        reversed_results = layout_items(list(reversed(inputs)), bounds=SCREEN)
        self.assertEqual([item.id for item in reversed_results], ["dialogue", "name"])
        self._assert_no_overlap(reversed_results)
        for item in reversed_results:
            self.assertEqual(item.rect, by_id[item.id].rect)
            self.assertEqual(item.font_pixel_size, by_id[item.id].font_pixel_size)
            self.assertEqual(item.text, by_id[item.id].text)

    def test_three_overlapping_items_form_a_nonoverlapping_chain(self):
        results = layout_items(
            [
                {"id": "a", "rect": [100, 100, 500, 160], "text": "첫 번째 이름"},
                {"id": "b", "rect": [100, 140, 500, 200], "text": "두 번째 대사입니다"},
                {"id": "c", "rect": [100, 180, 500, 240], "text": "세 번째 대사입니다"},
            ],
            bounds=SCREEN,
        )
        self.assertEqual([item.id for item in results], ["a", "b", "c"])
        self._assert_no_overlap(results)
        for item in results:
            self._assert_fits_inside(item, SCREEN)

    def test_identical_source_rects_both_remain_readable(self):
        rect = [100, 100, 500, 220]
        results = layout_items(
            [
                {"id": "a", "rect": rect, "text": "같은 자리의 번역 하나"},
                {"id": "b", "rect": rect, "text": "같은 자리의 번역 둘"},
            ],
            bounds=SCREEN,
        )
        self.assertEqual([item.id for item in results], ["a", "b"])
        self.assertEqual(results[0].text, "같은 자리의 번역 하나")
        self.assertEqual(results[1].text, "같은 자리의 번역 둘")
        self.assertNotEqual(results[0].rect, results[1].rect)
        self._assert_no_overlap(results)
        for item in results:
            self._assert_fits_inside(item, SCREEN)

    def test_horizontally_overlapping_choices_are_split_left_and_right(self):
        results = layout_items(
            [
                {"id": "left", "rect": [100, 300, 300, 360], "text": "선택지 하나"},
                {"id": "right", "rect": [280, 300, 520, 360], "text": "선택지 둘"},
            ],
            bounds=SCREEN,
        )
        self.assertEqual(results[0].rect.right, 290)
        self.assertEqual(results[1].rect.left, 290)
        self._assert_no_overlap(results)
        for item in results:
            self._assert_fits_inside(item, SCREEN)

    def test_touching_name_and_long_dialogue_keep_boundary_and_expand_safely(self):
        name_rect = PixelRect(100, 100, 270, 144)
        results = layout_items(
            [
                {"id": "name", "rect": name_rect, "text": "아리"},
                {"id": "dialogue", "rect": [100, 144, 640, 198], "text": LONG_KO},
            ],
            bounds=SCREEN,
        )
        self.assertEqual(results[0].rect, name_rect)
        self.assertEqual([item.text for item in results], ["아리", LONG_KO])
        self._assert_no_overlap(results)
        for item in results:
            self._assert_fits_inside(item, SCREEN)

    def test_negative_origin_bounds_clip_sources_and_separate_overlaps(self):
        bounds = PixelRect(-320, -180, 800, 500)
        results = layout_items(
            [
                {"id": "name", "rect": [-100, -80, 100, -30], "text": "아리"},
                {"id": "dialogue", "rect": [-100, -40, 400, 40], "text": LONG_KO},
                {"id": "edge", "rect": [-400, 100, 50, 160], "text": "화면 밖"},
            ],
            bounds=bounds,
        )
        self.assertEqual([item.id for item in results], ["name", "dialogue", "edge"])
        self._assert_no_overlap(results)
        for item in results:
            self._assert_fits_inside(item, bounds)
        self.assertEqual(results[2].rect.left, bounds.left)

    def test_tiny_bounds_drop_item_that_cannot_show_even_ellipsis(self):
        bounds = PixelRect(0, 0, 30, 20)
        self.assertFalse(text_fits(
            "…", bounds.width - 2 * PADDING, bounds.height - 2 * PADDING,
            DEFAULT_FONT_FAMILY, MIN_FONT_PIXELS,
        ))
        diagnostics = LayoutDiagnostics()
        results = layout_items(
            [{"id": "gone", "rect": [0, 0, 30, 20], "text": "표시할 수 없는 긴 번역"}],
            bounds=bounds, diagnostics=diagnostics,
        )
        self.assertEqual(results, ())
        self.assertEqual(diagnostics.truncated_count, 1)
        self.assertEqual(diagnostics.expanded_count, 0)

    def test_render_multiline_autowrap_uses_distinct_line_bands(self):
        font = QFont(DEFAULT_FONT_FAMILY)
        font.setPixelSize(24)
        font.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)
        text = "가나다라마바사" * 12
        width = 240
        bands = _line_bands(text, font, width)
        self.assertGreaterEqual(len(bands), 2)
        height = math.ceil(bands[-1][0] + bands[-1][1]) + 8
        image = QImage(width, height, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(QColor(0, 0, 0, 0))
        painter = QPainter(image)
        try:
            painter.setPen(QColor(255, 255, 255, 255))
            OverlayCanvas._draw_multiline(painter, text, QRectF(0, 0, width, height), font)
        finally:
            painter.end()
        for index, (top, line_height) in enumerate(bands[:2]):
            self.assertGreater(
                _opaque_pixel_count(image, math.ceil(top), math.floor(top + line_height)),
                0,
                f"wrapped line {index} was not painted in its own band",
            )

    def test_render_multiline_mixed_explicit_newlines_and_autowrap(self):
        font = QFont(DEFAULT_FONT_FAMILY)
        font.setPixelSize(24)
        font.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)
        text = "제목\n" + "가나다라마바사" * 12
        width = 240
        bands = _line_bands(text, font, width)
        self.assertGreaterEqual(len(bands), 3)
        height = math.ceil(bands[-1][0] + bands[-1][1]) + 8
        image = QImage(width, height, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(QColor(0, 0, 0, 0))
        painter = QPainter(image)
        try:
            painter.setPen(QColor(255, 255, 255, 255))
            OverlayCanvas._draw_multiline(painter, text, QRectF(0, 0, width, height), font)
        finally:
            painter.end()
        for index, (top, line_height) in enumerate(bands[:3]):
            self.assertGreater(
                _opaque_pixel_count(image, math.ceil(top), math.floor(top + line_height)),
                0,
                f"mixed line {index} was not painted in its own band",
            )

    def test_render_multiline_clips_text_to_one_line_height_rect(self):
        font = QFont(DEFAULT_FONT_FAMILY)
        font.setPixelSize(24)
        font.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)
        text = "가나다라마바사" * 12
        width = 240
        bands = _line_bands(text, font, width)
        self.assertGreaterEqual(len(bands), 2)
        left, top = 20, 30
        height = math.ceil(bands[0][1])
        rect = QRectF(left, top, width, height)
        image = QImage(width + 40, height + 70, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(QColor(0, 0, 0, 0))
        painter = QPainter(image)
        try:
            painter.setPen(QColor(255, 255, 255, 255))
            OverlayCanvas._draw_multiline(painter, text, rect, font)
        finally:
            painter.end()
        self.assertGreater(_opaque_pixel_count(image, top, top + height, left, left + width), 0)
        for y in range(image.height()):
            for x in range(image.width()):
                inside = left <= x < left + width and top <= y < top + height
                if not inside:
                    self.assertEqual(
                        image.pixelColor(x, y).alpha(), 0,
                        f"text painted outside its rect at {(x, y)}",
                    )


if __name__ == "__main__":
    unittest.main()
