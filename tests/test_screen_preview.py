from __future__ import annotations

import unittest

from PIL import Image

from mekicopy_screen_preview import (
    ScreenPreviewDialog,
    ScreenRegionFilter,
    map_view_to_image_point,
)
from mekicopy_screen_regions import OcrLine, PixelRect, TextBlock


def _block(text, rect):
    return TextBlock(text, rect, (OcrLine(text, rect, 0),))


class ScreenRegionFilterTests(unittest.TestCase):
    def test_default_filter_includes_everything_and_exclusion_wins(self):
        full = PixelRect(0, 0, 400, 200)
        local = PixelRect(10, 10, 110, 40)
        none = ScreenRegionFilter()
        self.assertTrue(none.admits(local, full))
        zone = ScreenRegionFilter.normalize_rect(local, full)
        excluded = ScreenRegionFilter(excluded=(zone,))
        self.assertFalse(excluded.admits(local, full))
        restricted = ScreenRegionFilter(included=(zone,), excluded=(zone,))
        self.assertFalse(restricted.admits(local, full))
        self.assertFalse(ScreenRegionFilter(included=()).admits(local, full))

    def test_center_point_controls_membership(self):
        full = PixelRect(0, 0, 400, 200)
        left = PixelRect(10, 10, 110, 40)
        right = PixelRect(300, 140, 390, 190)
        zone = ScreenRegionFilter.normalize_rect(left, full)
        filter_ = ScreenRegionFilter(included=(zone,))
        self.assertTrue(filter_.admits(left, full))
        self.assertFalse(filter_.admits(right, full))
        self.assertFalse(filter_.admits(PixelRect(0, 0, 0, 0), full))

    def test_view_to_image_mapping_accounts_for_letterboxing(self):
        # 400x200 image in a 400x400 view is letterboxed vertically at y=100..300.
        self.assertEqual(map_view_to_image_point(200, 200, 400, 200, 400, 400), (200.0, 100.0))
        self.assertEqual(map_view_to_image_point(0, 100, 400, 200, 400, 400), (0.0, 0.0))
        self.assertIsNone(map_view_to_image_point(200, 50, 400, 200, 400, 400))
        self.assertIsNone(map_view_to_image_point(399, 399, 400, 200, 400, 400))


class ScreenPreviewDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from mekicopy_theme import ensure_application
        ensure_application()

    def _dialog(self, initial=None):
        image = Image.new("RGB", (400, 200), "white")
        blocks = (
            _block("first", PixelRect(10, 10, 110, 40)),
            _block("second", PixelRect(20, 80, 200, 120)),
            _block("third", PixelRect(250, 120, 390, 170)),
        )
        return ScreenPreviewDialog(
            None, image=image, blocks=blocks,
            capture_region=PixelRect(0, 0, 400, 200),
            full_rect=PixelRect(0, 0, 400, 200), initial_filter=initial,
        )

    def test_default_all_included_and_click_toggles_exclusion(self):
        dialog = self._dialog()
        self.assertTrue(all(dialog._is_admitted(index) for index in range(3)))
        dialog._toggle_block(1)
        self.assertFalse(dialog._is_admitted(1))
        self.assertTrue(dialog._is_admitted(0))
        dialog._accept()
        result = dialog.selected_filter()
        self.assertIsNone(result.included)
        self.assertEqual(len(result.excluded), 1)
        self.assertFalse(result.admits(PixelRect(20, 80, 200, 120), PixelRect(0, 0, 400, 200)))
        self.assertTrue(result.admits(PixelRect(10, 10, 110, 40), PixelRect(0, 0, 400, 200)))

    def test_reset_and_initial_filter_roundtrip(self):
        initial = ScreenRegionFilter(excluded=((0.025, 0.05, 0.275, 0.2),))
        dialog = self._dialog(initial)
        self.assertFalse(dialog._is_admitted(0))
        dialog._reset()
        self.assertTrue(all(dialog._is_admitted(index) for index in range(3)))
        dialog._toggle_block(0)
        dialog._toggle_block(2)
        dialog._use_selected_only()
        self.assertTrue(dialog._is_admitted(1))
        self.assertFalse(dialog._is_admitted(0))
        self.assertFalse(dialog._is_admitted(2))


if __name__ == "__main__":
    unittest.main()
