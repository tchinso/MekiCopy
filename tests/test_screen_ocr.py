from __future__ import annotations

import json
import threading
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

import mekicopy_ocr
import mekicopy_ppocr
from mekicopy_ocr import OcrError, _meikiocr_lines, _ppocr_lines, recognize_image_lines
from mekicopy_ppocr import PaddleOcrEngine
from mekicopy_screen_regions import OcrLine, PixelRect, group_lines


FIXTURE_PATH = Path(__file__).with_name("fixtures") / "screen_ocr_meikiocr.json"
FIXTURE = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))

MEIKI_EXPECTED_FULL = (
    ("ファイル設定ヘルプ", PixelRect(87, 41, 691, 92)),
    ("これは最初の行のセリフです。", PixelRect(365, 442, 1024, 487)),
    ("続けて表示される二番目の行です。", PixelRect(361, 529, 1124, 576)),
    ("はい", PixelRect(761, 884, 862, 927)),
    ("いいえ", PixelRect(763, 978, 907, 1019)),
)
MEIKI_EXPECTED_HALF = (
    ("ファイル設定ヘルプ", PixelRect(42, 20, 345, 46)),
    ("これは最初の行のセリフです。", PixelRect(182, 221, 512, 244)),
    ("続けて表示される二番目の行です。", PixelRect(180, 264, 561, 288)),
    ("はい", PixelRect(380, 442, 430, 463)),
    ("いいえ", PixelRect(381, 488, 453, 509)),
)


def _meiki_result(text, bbox, *, is_vertical=False):
    return {
        "text": text,
        "chars": [{"char": text[:1], "bbox": list(bbox), "conf": 0.9}],
        "is_vertical": is_vertical,
    }


class MeikiOCRLineAdapterTests(unittest.TestCase):
    def test_measured_fixture_converts_to_exact_lines_full_and_half(self):
        for scale, size, expected in (
            ("1.0", (1920, 1080), MEIKI_EXPECTED_FULL),
            ("0.5", (960, 540), MEIKI_EXPECTED_HALF),
        ):
            with self.subTest(scale=scale):
                lines = _meikiocr_lines(FIXTURE[scale]["results"], size)
                self.assertEqual(len(lines), 5)
                self.assertEqual([line.text for line in lines], [text for text, _ in expected])
                self.assertEqual([line.rect for line in lines], [rect for _, rect in expected])
                self.assertEqual([line.order for line in lines], [0, 1, 2, 3, 4])
                self.assertTrue(all(not line.is_vertical for line in lines))

    def test_measured_fixture_groups_into_menu_dialogue_and_two_choices(self):
        for scale, size, expected_rect in (
            ("1.0", (1920, 1080), PixelRect(361, 442, 1124, 576)),
            ("0.5", (960, 540), PixelRect(180, 221, 561, 288)),
        ):
            with self.subTest(scale=scale):
                blocks = group_lines(_meikiocr_lines(FIXTURE[scale]["results"], size))
                self.assertEqual(len(blocks), 4)
                self.assertEqual([len(block.lines) for block in blocks], [1, 2, 1, 1])
                self.assertEqual(blocks[1].rect, expected_rect)
                self.assertEqual(
                    blocks[1].text,
                    "これは最初の行のセリフです。 続けて表示される二番目の行です。",
                )
                self.assertEqual(blocks[2].text, "はい")
                self.assertEqual(blocks[3].text, "いいえ")

    def test_character_boxes_are_clipped_before_union(self):
        raw = [{
            "text": "hello",
            "chars": [
                {"char": "h", "bbox": [0, 0, 80, 20]},
                {"char": "e", "bbox": [70, 0, 150, 20]},
                {"char": "l", "bbox": [140, 0, 120, 20]},
            ],
            "is_vertical": False,
        }]
        lines = _meikiocr_lines(raw, (100, 100))
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0].rect, PixelRect(0, 0, 100, 20))
        self.assertEqual(lines[0].text, "hello")

    def test_engine_text_is_kept_and_malformed_characters_skipped_individually(self):
        raw = [{
            "text": "engine text",
            "chars": [
                {"char": "x", "bbox": None},
                {"char": "y", "bbox": [10, 10, 40, 30]},
                {"char": "z", "bbox": [1, 2, 3]},
            ],
            "is_vertical": False,
        }]
        lines = _meikiocr_lines(raw, (200, 200))
        self.assertEqual(lines[0].text, "engine text")
        self.assertEqual(lines[0].rect, PixelRect(10, 10, 40, 30))

    def test_all_malformed_text_lines_raise_ocr_error(self):
        for raw in ([{"text": "abc", "chars": [{"bbox": None}]}], [{"text": "abc"}]):
            with self.subTest(raw=raw):
                with self.assertRaises(OcrError):
                    _meikiocr_lines(raw, (100, 100))
        self.assertEqual(_meikiocr_lines([], (100, 100)), ())

    def test_boxes_outside_image_are_a_normal_empty_result(self):
        raw = [_meiki_result("outside", (-50, -50, -10, -10))]
        self.assertEqual(_meikiocr_lines(raw, (100, 100)), ())
        raw = [_meiki_result("partly", (-50, 10, 30, 40))]
        self.assertEqual(_meikiocr_lines(raw, (100, 100))[0].rect, PixelRect(0, 10, 30, 40))

    def test_blank_text_skipped_and_vertical_flag_preserved(self):
        raw = [
            {"text": "   ", "chars": []},
            _meiki_result("縦書き", (10, 10, 70, 40), is_vertical=True),
        ]
        lines = _meikiocr_lines(raw, (200, 200))
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].is_vertical)
        self.assertEqual(lines[0].order, 1)
        self.assertEqual(_meikiocr_lines([{"text": " \n "}], (100, 100)), ())


class PPOCRLineAdapterTests(unittest.TestCase):
    def test_float_quad_rounds_outward_and_clips(self):
        raw = [{"text": " héllo ", "quad": [[9.2, 5.5], [50.9, 5.0], [51.0, 25.05], [9.1, 25.0]]}]
        lines = _ppocr_lines(raw, (40, 30))
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0].text, "héllo")
        self.assertEqual(lines[0].rect, PixelRect(9, 5, 40, 26))
        self.assertFalse(lines[0].is_vertical)
        self.assertEqual(lines[0].order, 0)

    def test_tall_quad_is_excluded_from_horizontal_grouping(self):
        raw = [{"text": "vertical", "quad": [[0, 0], [10, 0], [10, 40], [0, 40]]}]
        lines = _ppocr_lines(raw, (100, 100))
        self.assertTrue(lines[0].is_vertical)
        self.assertEqual(group_lines(lines)[0].lines, tuple(lines))
        self.assertEqual(len(group_lines(lines)), 1)

    def test_invalid_quad_or_missing_box_raises_ocr_error(self):
        bad = [
            {"text": "abc"},
            {"text": "abc", "quad": [[0, 0], [1, 1], [2, 2]]},
            {"text": "abc", "quad": [[0, 0], [0, 0], [0, 0], [0, 0]]},
        ]
        for raw in bad:
            with self.subTest(raw=raw):
                with self.assertRaises(OcrError):
                    _ppocr_lines([raw], (100, 100))

    def test_quad_fully_outside_image_is_skipped(self):
        raw = [{"text": "abc", "quad": [[200, 200], [220, 200], [220, 220], [200, 220]]}]
        self.assertEqual(_ppocr_lines(raw, (100, 100)), ())


class _QuadBox:
    def __init__(self, corners):
        self._corners = corners

    def tolist(self):
        return self._corners


class PaddleBoxPreservationTests(unittest.TestCase):
    def test_run_ocr_with_boxes_keeps_quads_and_run_ocr_returns_text_only(self):
        engine = PaddleOcrEngine.__new__(PaddleOcrEngine)
        corners = [[0.0, 0.0], [100.0, 0.0], [100.0, 20.0], [0.0, 20.0]]
        second = [[0.0, 30.0], [80.0, 30.0], [80.0, 50.0], [0.0, 50.0]]
        engine._detect = mock.Mock(return_value=[_QuadBox(corners), _QuadBox(second)])
        engine._recognize = mock.Mock(side_effect=["first", "second"])
        cancel = mock.Mock()
        with mock.patch.object(mekicopy_ppocr, "_crop_box", side_effect=lambda image, box: box):
            rich = engine.run_ocr_with_boxes("image", check_cancel=cancel)
        self.assertEqual(
            rich,
            [{"text": "first", "quad": corners}, {"text": "second", "quad": second}],
        )
        self.assertGreaterEqual(cancel.call_count, 2)
        engine._recognize = mock.Mock(side_effect=["first", "second"])
        with mock.patch.object(mekicopy_ppocr, "_crop_box", side_effect=lambda image, box: box):
            legacy = engine.run_ocr("image")
        self.assertEqual(legacy, [{"text": "first"}, {"text": "second"}])
        for item in legacy:
            self.assertEqual(set(item), {"text"})


class RecognizeImageLinesTests(unittest.TestCase):
    def setUp(self):
        mekicopy_ocr._LAST_LINE_RECOGNITION = None
        mekicopy_ocr._LAST_RECOGNITION = None
        self.prepare_patch = mock.patch.object(mekicopy_ocr, "_prepare_native_runtime_paths")
        self.prepare_patch.start()
        self.addCleanup(self.prepare_patch.stop)
        log_patch = mock.patch.object(mekicopy_ocr, "_log_runtime_error")
        log_patch.start()
        self.addCleanup(log_patch.stop)

    def test_meiki_lines_are_returned_and_identical_frame_is_cached(self):
        engine = mock.Mock()
        engine.run_ocr.return_value = [
            _meiki_result("first", (10, 10, 120, 40)),
            _meiki_result("second", (10, 100, 220, 140)),
        ]
        image = Image.new("RGB", (320, 180), "white")
        with mock.patch.object(mekicopy_ocr, "_get_ocr_engine", return_value=engine) as get_engine:
            first = recognize_image_lines(image, ocr_engine="meikiocr", source_language="ja")
            second = recognize_image_lines(image.copy(), ocr_engine="meikiocr", source_language="ja")
            third = recognize_image_lines(image.convert("RGBA"), ocr_engine="meikiocr", source_language="ja")
        self.assertEqual(first, second)
        self.assertEqual(second, third)
        self.assertEqual([line.text for line in first], ["first", "second"])
        self.assertEqual(engine.run_ocr.call_count, 1)
        self.assertEqual(get_engine.call_count, 3)
        image.putpixel((0, 0), (0, 0, 0))
        with mock.patch.object(mekicopy_ocr, "_get_ocr_engine", return_value=engine):
            recognize_image_lines(image, ocr_engine="meikiocr", source_language="ja")
        self.assertEqual(engine.run_ocr.call_count, 2)

    def test_engine_replacement_invalidates_cache(self):
        engine_one = mock.Mock()
        engine_one.run_ocr.return_value = [_meiki_result("one", (10, 10, 100, 40))]
        engine_two = mock.Mock()
        engine_two.run_ocr.return_value = [_meiki_result("two", (10, 10, 100, 40))]
        image = Image.new("RGB", (200, 100), "white")
        with mock.patch.object(
            mekicopy_ocr, "_get_ocr_engine", side_effect=[engine_one, engine_two]
        ):
            first = recognize_image_lines(image, ocr_engine="meikiocr", source_language="ja")
            second = recognize_image_lines(image, ocr_engine="meikiocr", source_language="ja")
        self.assertEqual(first[0].text, "one")
        self.assertEqual(second[0].text, "two")
        self.assertEqual(engine_one.run_ocr.call_count, 1)
        self.assertEqual(engine_two.run_ocr.call_count, 1)

    def test_empty_result_is_cached_but_failure_is_not(self):
        engine = mock.Mock()
        image = Image.new("RGB", (64, 32), "white")
        engine.run_ocr.side_effect = [[], []]
        with mock.patch.object(mekicopy_ocr, "_get_ocr_engine", return_value=engine):
            self.assertEqual(
                recognize_image_lines(image, ocr_engine="meikiocr", source_language="ja"), ()
            )
            self.assertEqual(
                recognize_image_lines(image, ocr_engine="meikiocr", source_language="ja"), ()
            )
        self.assertEqual(engine.run_ocr.call_count, 1)
        mekicopy_ocr._LAST_LINE_RECOGNITION = None
        engine.run_ocr.side_effect = [RuntimeError("boom"), [_meiki_result("ok", (1, 1, 20, 20))]]
        with mock.patch.object(mekicopy_ocr, "_get_ocr_engine", return_value=engine):
            with self.assertRaises(OcrError):
                recognize_image_lines(image, ocr_engine="meikiocr", source_language="ja")
            lines = recognize_image_lines(image, ocr_engine="meikiocr", source_language="ja")
        self.assertEqual(lines[0].text, "ok")
        self.assertEqual(engine.run_ocr.call_count, 3)

    def test_cancelled_result_is_not_cached(self):
        event = threading.Event()
        triggered = [False]
        engine = mock.Mock()

        def run_ocr(data):
            if not triggered[0]:
                triggered[0] = True
                event.set()
            return [_meiki_result("cancelled", (1, 1, 20, 20))]

        engine.run_ocr.side_effect = run_ocr
        image = Image.new("RGB", (64, 32), "white")
        with mock.patch.object(mekicopy_ocr, "_get_ocr_engine", return_value=engine):
            with self.assertRaises(mekicopy_ocr.OcrCancelledError):
                recognize_image_lines(
                    image, ocr_engine="meikiocr", source_language="ja", is_cancelled=event.is_set
                )
            self.assertIsNone(mekicopy_ocr._LAST_LINE_RECOGNITION)
            event.clear()
            lines = recognize_image_lines(
                image, ocr_engine="meikiocr", source_language="ja", is_cancelled=event.is_set
            )
        self.assertEqual(lines[0].text, "cancelled")
        self.assertEqual(engine.run_ocr.call_count, 2)
        with mock.patch.object(mekicopy_ocr, "_get_ocr_engine") as get_engine:
            with self.assertRaises(mekicopy_ocr.OcrCancelledError):
                recognize_image_lines(
                    image, ocr_engine="meikiocr", source_language="ja",
                    is_cancelled=lambda: True,
                )
        get_engine.assert_not_called()

    def test_windows_ocr_and_unknown_engines_are_rejected_before_initialization(self):
        with mock.patch.object(mekicopy_ocr, "_get_ocr_engine") as get_engine, \
             mock.patch.object(mekicopy_ocr, "_get_ppocr_engine") as get_pp, \
             mock.patch.object(mekicopy_ocr, "_prepare_native_runtime_paths") as prepare:
            with self.assertRaisesRegex(OcrError, "Windows OCR"):
                recognize_image_lines(
                    Image.new("RGB", (10, 10)), ocr_engine="windows", source_language="ja",
                )
            with self.assertRaises(OcrError):
                recognize_image_lines(
                    Image.new("RGB", (10, 10)), ocr_engine="unknown", source_language="ja",
                )
            with self.assertRaisesRegex(OcrError, "영어"):
                recognize_image_lines(
                    Image.new("RGB", (10, 10)), ocr_engine="meikiocr", source_language="en",
                )
        get_engine.assert_not_called()
        get_pp.assert_not_called()
        prepare.assert_not_called()

    def test_ppocr_path_uses_box_api_with_cancel_and_cache_key_includes_language(self):
        pp_engine = mock.Mock()
        pp_engine.run_ocr_with_boxes.return_value = [
            {"text": "hello", "quad": [[10.2, 20.1], [120.9, 20.0], [120.2, 44.7], [10.1, 44.9]]}
        ]
        image = Image.new("RGB", (300, 200), "white")
        with mock.patch.object(
            mekicopy_ocr, "_get_ppocr_engine", return_value=pp_engine
        ) as get_pp:
            lines = recognize_image_lines(image, ocr_engine="ppocr_v6_small", source_language="en")
            recognize_image_lines(image, ocr_engine="ppocr_v6_small", source_language="zh")
        self.assertEqual(lines[0].text, "hello")
        self.assertEqual(lines[0].rect, PixelRect(10, 20, 121, 45))
        self.assertEqual(pp_engine.run_ocr_with_boxes.call_count, 2)
        _args, kwargs = pp_engine.run_ocr_with_boxes.call_args
        self.assertIn("check_cancel", kwargs)
        self.assertEqual(get_pp.call_count, 2)

    def test_legacy_recognize_image_string_contract_is_unchanged(self):
        engine = mock.Mock()
        engine.run_ocr.return_value = [{"text": "Hello"}, {"text": "World"}]
        with mock.patch.object(mekicopy_ocr, "_get_ocr_engine", return_value=engine):
            text = mekicopy_ocr.recognize_image(
                Image.new("RGB", (50, 50), "white"), ocr_engine="meikiocr", source_language="ja"
            )
        self.assertEqual(text, "Hello World")
        self.assertIsNone(mekicopy_ocr._LAST_LINE_RECOGNITION)


if __name__ == "__main__":
    unittest.main()
