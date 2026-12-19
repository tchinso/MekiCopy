from __future__ import annotations

import unittest

from mekicopy_screen_regions import PixelRect
from tests import probe_screen_ocr as probe


class MatchesRegionTests(unittest.TestCase):
    def test_identical_rect_matches(self):
        rect = PixelRect(10, 10, 110, 60)
        self.assertTrue(probe._matches_region(rect, rect))

    def test_iou_at_least_half_matches(self):
        expected = PixelRect(0, 0, 100, 50)
        actual = PixelRect(10, 0, 100, 50)
        self.assertGreaterEqual(expected.iou(actual), 0.5)
        self.assertTrue(probe._matches_region(expected, actual))

    def test_measured_medium_half_size_choice_passes_with_extra_criteria(self):
        expected = PixelRect(380, 443, 432, 464)
        actual = PixelRect(376, 435, 436, 472)
        self.assertLess(expected.iou(actual), 0.5)
        self.assertTrue(probe._matches_region(expected, actual))
        detail = probe._region_detail(expected, actual)
        self.assertGreaterEqual(detail["coverage"], 0.95)
        self.assertLessEqual(detail["dx"], expected.width * 0.15)
        self.assertLessEqual(detail["dy"], expected.height * 0.15)

    def test_same_size_rectangle_shifted_to_adjacent_choice_fails(self):
        expected = PixelRect(380, 443, 432, 464)
        shifted = PixelRect(388, 480, 448, 517)
        self.assertEqual(shifted.width, 60)
        self.assertEqual(shifted.height, 37)
        self.assertFalse(probe._matches_region(expected, shifted))

    def test_centered_but_too_large_rectangle_fails(self):
        expected = PixelRect(0, 0, 100, 50)
        huge = PixelRect(-50, -50, 150, 100)
        self.assertEqual(expected.center, huge.center)
        self.assertFalse(probe._matches_region(expected, huge))

    def test_partial_containment_below_half_iou_fails(self):
        expected = PixelRect(0, 0, 100, 50)
        actual = PixelRect(40, 0, 140, 50)
        self.assertLess(expected.iou(actual), 0.5)
        self.assertFalse(probe._matches_region(expected, actual))

    def test_zero_area_or_disjoint_rectangles_fail(self):
        expected = PixelRect(0, 0, 100, 50)
        self.assertFalse(probe._matches_region(expected, PixelRect(0, 0, 0, 0)))
        self.assertFalse(probe._matches_region(expected, PixelRect(200, 200, 300, 300)))
        self.assertFalse(probe._matches_region(PixelRect(0, 0, 0, 0), expected))


if __name__ == "__main__":
    unittest.main()
