from __future__ import annotations

import math
import unittest

from mekicopy_screen_regions import (
    OcrLine,
    PixelRect,
    TextBlock,
    group_lines,
    normalized_text,
    rect_from_ltrb,
    rect_from_quad,
)


class PixelRectTests(unittest.TestCase):
    def test_dimensions_center_and_union(self):
        rect = PixelRect(10, 20, 110, 60)
        self.assertEqual((rect.width, rect.height, rect.area), (100, 40, 4000))
        self.assertEqual(rect.center, (60.0, 40.0))
        self.assertEqual(
            rect.union(PixelRect(100, 50, 200, 100)),
            PixelRect(10, 20, 200, 100),
        )

    def test_intersection_iou_and_clipped(self):
        rect = PixelRect(0, 0, 100, 50)
        overlap = PixelRect(50, 25, 150, 75)
        self.assertEqual(rect.intersection(overlap), PixelRect(50, 25, 100, 50))
        self.assertIsNone(PixelRect(0, 0, 10, 10).intersection(PixelRect(10, 0, 20, 10)))
        self.assertAlmostEqual(rect.iou(overlap), 1250 / 8750, places=6)
        self.assertEqual(rect.iou(PixelRect(300, 300, 400, 400)), 0.0)
        self.assertEqual(rect.clipped(80, 40), PixelRect(0, 0, 80, 40))
        self.assertEqual(PixelRect(-10, -10, 20, 20).clipped(100, 100), PixelRect(0, 0, 20, 20))
        self.assertIsNone(PixelRect(200, 200, 300, 300).clipped(100, 100))

    def test_rect_from_ltrb_rounds_outward_and_clips(self):
        self.assertEqual(
            rect_from_ltrb(1.2, 2.8, 10.1, 20.2), PixelRect(1, 2, 11, 21)
        )
        self.assertEqual(
            rect_from_ltrb(1.2, 2.8, 10.1, 20.2, image_size=(20, 15)),
            PixelRect(1, 2, 11, 15),
        )
        self.assertEqual(
            rect_from_ltrb(-4.5, -1.0, 9.0, 4.0, image_size=(20, 20)),
            PixelRect(0, 0, 9, 4),
        )
        self.assertIsNone(rect_from_ltrb(50, 50, 60, 60, image_size=(20, 20)))

    def test_rect_from_ltrb_rejects_inverted_or_degenerate_values_before_rounding(self):
        for values in ((5, 5, 5, 10), (5, 10, 5, 5), (9.5, 0, 9.2, 10), (0, 10, 10, 9.99)):
            with self.subTest(values=values):
                with self.assertRaises(ValueError):
                    rect_from_ltrb(*values)
        for bad in (math.nan, math.inf, -math.inf, "not a number", None, True):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    rect_from_ltrb(bad, 0, 10, 10)

    def test_rect_from_quad_rounds_outward_clips_and_rejects_malformed(self):
        quad = [(0.9, 1.1), (9.9, 1.3), (10.0, 19.2), (0.2, 18.8)]
        self.assertEqual(rect_from_quad(quad), PixelRect(0, 1, 10, 20))
        self.assertEqual(rect_from_quad(quad, image_size=(8, 15)), PixelRect(0, 1, 8, 15))
        self.assertIsNone(
            rect_from_quad([(100, 100), (120, 100), (120, 120), (100, 120)], image_size=(50, 50))
        )
        with self.assertRaises(ValueError):
            rect_from_quad(quad[:3])
        with self.assertRaises(ValueError):
            rect_from_quad([(0, 0), (10, 0), (10, math.nan), (0, 10)])
        with self.assertRaises(ValueError):
            rect_from_quad([(0, 0), (0, 0), (0, 0), (0, 0)])
        with self.assertRaises(ValueError):
            rect_from_quad([(0, 0), (10.0, 0), (10.0, 0), (0, 0)])

    def test_normalized_text_collapses_whitespace(self):
        self.assertEqual(normalized_text("  hello\n   world "), "hello world")


MEIKI_FULL_LINES = (
    OcrLine("ファイル設定ヘルプ", PixelRect(87, 41, 691, 92), 0),
    OcrLine("これは最初の行のセリフです。", PixelRect(365, 442, 1024, 487), 1),
    OcrLine("続けて表示される二番目の行です。", PixelRect(361, 529, 1124, 576), 2),
    OcrLine("はい", PixelRect(761, 884, 862, 927), 3),
    OcrLine("いいえ", PixelRect(763, 978, 907, 1019), 4),
)

MEIKI_HALF_LINES = (
    OcrLine("ファイル設定ヘルプ", PixelRect(42, 20, 345, 46), 0),
    OcrLine("これは最初の行のセリフです。", PixelRect(182, 221, 512, 244), 1),
    OcrLine("続けて表示される二番目の行です。", PixelRect(180, 264, 561, 288), 2),
    OcrLine("はい", PixelRect(380, 442, 430, 463), 3),
    OcrLine("いいえ", PixelRect(381, 488, 453, 509), 4),
)


class GroupLinesTests(unittest.TestCase):
    def test_measured_meikiocr_full_resolution_groups_into_four_blocks(self):
        blocks = group_lines(MEIKI_FULL_LINES)
        self.assertEqual(len(blocks), 4)
        self.assertEqual([len(block.lines) for block in blocks], [1, 2, 1, 1])
        self.assertEqual(blocks[0].text, "ファイル設定ヘルプ")
        self.assertEqual(
            blocks[1].text,
            "これは最初の行のセリフです。 続けて表示される二番目の行です。",
        )
        self.assertEqual(blocks[2].text, "はい")
        self.assertEqual(blocks[3].text, "いいえ")
        self.assertEqual(blocks[1].rect, PixelRect(361, 442, 1124, 576))
        self.assertEqual(blocks[1].lines, (MEIKI_FULL_LINES[1], MEIKI_FULL_LINES[2]))
        self.assertIsInstance(blocks[0], TextBlock)

    def test_measured_meikiocr_half_resolution_groups_into_four_blocks(self):
        self.assertEqual(
            MEIKI_HALF_LINES[1].rect.union(MEIKI_HALF_LINES[2].rect),
            PixelRect(180, 221, 561, 288),
        )
        blocks = group_lines(MEIKI_HALF_LINES)
        self.assertEqual(len(blocks), 4)
        self.assertEqual([len(block.lines) for block in blocks], [1, 2, 1, 1])
        self.assertEqual(blocks[1].rect, PixelRect(180, 221, 561, 288))
        self.assertEqual(blocks[1].lines, (MEIKI_HALF_LINES[1], MEIKI_HALF_LINES[2]))

    def test_duplicate_detections_are_removed_only_when_text_and_iou_match(self):
        first = OcrLine("同じ台詞です", PixelRect(10, 10, 210, 50), 0)
        duplicate = OcrLine(" 同じ台詞です ", PixelRect(11, 10, 210, 50), 1)
        elsewhere = OcrLine("同じ台詞です", PixelRect(10, 500, 210, 540), 2)
        blocks = group_lines([first, duplicate, elsewhere])
        self.assertEqual(len(blocks), 2)
        self.assertEqual(blocks[0].lines, (first,))
        self.assertEqual(blocks[1].lines, (elsewhere,))

    def test_short_stacked_choices_stay_independent_but_long_lines_merge(self):
        short_blocks = group_lines([
            OcrLine("はい", PixelRect(0, 0, 80, 30), 0),
            OcrLine("いいえ", PixelRect(0, 32, 90, 65), 1),
        ])
        self.assertEqual(len(short_blocks), 2)
        long_blocks = group_lines([
            OcrLine("これは長い行です。", PixelRect(0, 0, 250, 30), 0),
            OcrLine("続けて表示される行です。", PixelRect(0, 32, 270, 65), 1),
        ])
        self.assertEqual(len(long_blocks), 1)
        self.assertEqual(len(long_blocks[0].lines), 2)

    def test_same_row_horizontal_neighbors_are_not_merged(self):
        blocks = group_lines([
            OcrLine("左側の長い項目です", PixelRect(0, 0, 100, 30), 0),
            OcrLine("右側の長い項目です", PixelRect(80, 0, 200, 30), 1),
        ])
        self.assertEqual(len(blocks), 2)

    def test_vertical_and_tall_results_are_never_horizontally_merged(self):
        vertical_blocks = group_lines([
            OcrLine("縦書きの長い文章", PixelRect(200, 0, 250, 40), 0, True),
            OcrLine("続きの長い文章", PixelRect(200, 42, 250, 82), 1, True),
        ])
        self.assertEqual(len(vertical_blocks), 2)
        tall_blocks = group_lines([
            OcrLine("縦長の検出結果", PixelRect(0, 0, 30, 100), 0),
            OcrLine("次の縦長の結果", PixelRect(0, 102, 30, 202), 1),
        ])
        self.assertEqual(len(tall_blocks), 2)

    def test_anchor_alignment_guard_prevents_column_chaining(self):
        first = OcrLine("最初の長い行です", PixelRect(0, 0, 100, 20), 0)
        second = OcrLine("次の長い行です", PixelRect(10, 22, 110, 42), 1)
        third = OcrLine("別の列の長い行です", PixelRect(25, 44, 125, 64), 2)
        blocks = group_lines([first, second, third])
        self.assertEqual(len(blocks), 2)
        self.assertEqual(blocks[0].lines, (first, second))
        self.assertEqual(blocks[1].lines, (third,))

    def test_blank_lines_are_skipped_and_lines_are_ordered_by_order(self):
        blocks = group_lines([
            OcrLine("   ", PixelRect(0, 0, 10, 10), 0),
            OcrLine("later", PixelRect(0, 500, 200, 540), 5),
            OcrLine("first", PixelRect(0, 0, 200, 40), 2),
        ])
        self.assertEqual([block.text for block in blocks], ["first", "later"])
        self.assertEqual(group_lines([]), ())


if __name__ == "__main__":
    unittest.main()
