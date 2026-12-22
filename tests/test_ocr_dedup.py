from __future__ import annotations

import unittest

from PIL import Image, ImageDraw

from mekicopy_ocr_dedup import comparison_key, frames_similar, texts_similar


def _white(size=(320, 180)) -> Image.Image:
    return Image.new("RGB", size, "white")


def _with_glyphs(image: Image.Image, text: str, origin=(10, 10)) -> Image.Image:
    draw = ImageDraw.Draw(image)
    draw.text(origin, text, fill="black")
    return image


class FrameSimilarityTests(unittest.TestCase):
    def test_identical_images_and_same_object_are_similar(self) -> None:
        frame = _white()
        self.assertTrue(frames_similar(frame, frame))
        self.assertTrue(frames_similar(frame, frame.copy()))

    def test_missing_baseline_or_different_size_is_not_similar(self) -> None:
        self.assertFalse(frames_similar(None, _white()))
        self.assertFalse(frames_similar(_white((320, 180)), _white((320, 181))))

    def test_tiny_noise_is_similar(self) -> None:
        frame = _white()
        noisy = frame.copy()
        for x in range(0, 320, 17):
            noisy.putpixel((x, 5), (250, 250, 250))
        self.assertTrue(frames_similar(frame, noisy))

    def test_small_high_contrast_subtitle_region_changes_the_frame(self) -> None:
        frame = _with_glyphs(_white((640, 360)), "hello", origin=(40, 300))
        changed = _with_glyphs(frame.copy(), "world", origin=(40, 300))
        self.assertFalse(frames_similar(frame, changed))

    def test_small_new_text_on_an_empty_screen_is_detected(self) -> None:
        frame = _white((1280, 720))
        changed = frame.copy()
        ImageDraw.Draw(changed).rectangle((1000, 650, 1200, 690), fill="black")
        self.assertFalse(frames_similar(frame, changed))

    def test_gradual_changes_eventually_force_ocr(self) -> None:
        frame = _white((320, 180))
        current = frame.copy()
        for step in range(1, 8):
            current = current.copy()
            ImageDraw.Draw(current).rectangle((step * 20, 0, step * 20 + 10, 179), fill="black")
            self.assertFalse(frames_similar(frame, current))

    def test_rgba_and_grayscale_inputs_compare_as_rgb(self) -> None:
        rgb = _with_glyphs(_white(), "x")
        self.assertTrue(frames_similar(rgb, rgb.convert("RGBA")))
        self.assertTrue(frames_similar(_white(), _white().convert("L")))

    def test_unsupported_image_state_is_not_similar(self) -> None:
        self.assertFalse(frames_similar(object(), _white()))  # type: ignore[arg-type]
        self.assertFalse(frames_similar(_white(), object()))  # type: ignore[arg-type]

    def test_edge_tiles_count_partial_area(self) -> None:
        frame = _white((25, 25))
        changed = frame.copy()
        ImageDraw.Draw(changed).rectangle((16, 16, 24, 24), fill="black")
        self.assertFalse(frames_similar(frame, changed))


class TextSimilarityTests(unittest.TestCase):
    def test_whitespace_dash_and_quote_shifts_match(self) -> None:
        self.assertTrue(texts_similar(
            "Miku, I finished a song—could you give it a sing?",
            "Miku,Ifinished a songcould you give it a sing?",
        ))
        self.assertTrue(texts_similar('He said "hello"', "He said hello"))
        self.assertTrue(texts_similar("VOCALOID If you want me to sing it", "VOCALOID If you wantme to sing it"))

    def test_full_width_half_width_and_case_normalize(self) -> None:
        self.assertTrue(texts_similar("Ｈｅｌｌｏ　ｗｏｒｌｄ", "hello world"))
        self.assertTrue(texts_similar("ABC DEF", "abc def"))

    def test_long_sentence_with_one_ocr_slip_matches(self) -> None:
        self.assertTrue(texts_similar(
            "If you want me to sing it, VOCALOID come to my room and beg on your knees",
            "If you want me to sing it, VOCALOID come to my room and beg on your kneesd",
        ))

    def test_changed_number_is_never_similar(self) -> None:
        self.assertFalse(texts_similar("Room 101 is ready now", "Room 102 is ready now"))
        self.assertFalse(texts_similar("Score: 100 points", "Score: 10 points"))

    def test_sign_and_decimal_point_changes_are_never_similar(self) -> None:
        pairs = (
            ("1.5초", "15초"),
            ("-5도", "5도"),
            ("+5도", "5도"),
            ("-5도", "+5도"),
            ("1.05", "105"),
            ("1,5", "15"),
            (".5", "5"),
            ("Room 1.5 is ready now", "Room 15 is ready now"),
            ("온도는 -5도입니다", "온도는 5도입니다"),
            ("The reactor output stabilised at 1.5 kilowatts today",
             "The reactor output stabilised at 15 kilowatts today"),
            ("The forecast expects a low of -5 degrees in the valley",
             "The forecast expects a low of 5 degrees in the valley"),
        )
        for left, right in pairs:
            with self.subTest(left=left, right=right):
                self.assertFalse(texts_similar(left, right))

    def test_equivalent_numeric_notation_still_matches(self) -> None:
        pairs = (
            ("－５．５度", "-5.5度"),
            ("−5도", "-5도"),
            ("- 5도", "-5도"),
            ("15초。", "15초"),
        )
        for left, right in pairs:
            with self.subTest(left=left, right=right):
                self.assertTrue(texts_similar(left, right))

    def test_short_phrases_changed_by_one_character_stay_different(self) -> None:
        self.assertFalse(texts_similar("はい", "いいえ"))
        self.assertFalse(texts_similar("你好吗", "你很好"))
        self.assertFalse(texts_similar("Hello world", "Hello worlds"))

    def test_partial_containment_and_word_order_changes_do_not_match(self) -> None:
        self.assertFalse(texts_similar(
            "This is a complete sentence",
            "This is a complete sentence with extra words",
        ))
        self.assertFalse(texts_similar(
            "The quick brown fox jumps over the lazy dog",
            "The lazy dog jumps over the quick brown fox",
        ))

    def test_empty_or_punctuation_only_strings_do_not_match_different_text(self) -> None:
        self.assertTrue(texts_similar("", ""))
        self.assertTrue(texts_similar("...", "..."))
        self.assertFalse(texts_similar("", "..."))
        self.assertFalse(texts_similar("...", "---"))

    def test_key_drops_space_and_punctuation_but_keeps_meaningful_symbols(self) -> None:
        self.assertEqual(comparison_key("Hello, World!"), "helloworld")
        self.assertEqual(comparison_key("100 + 5"), "100+5")
        self.assertEqual(comparison_key("$12 = ¥13"), "$12=¥13")
        self.assertEqual(comparison_key("A—B"), "ab")

    def test_key_preserves_numeric_sign_and_decimal_point(self) -> None:
        self.assertEqual(comparison_key("1.5초"), "1.5초")
        self.assertEqual(comparison_key("-5도"), "-5도")

    def test_similarity_chain_is_bounded_by_first_reference(self) -> None:
        first = "The quick brown fox jumps over the lazy dog"
        middle = "The quick brown fox jumps overthe lazy dogg"
        drifted = "The quick brown fox jumps overthe lazy dog"
        self.assertTrue(texts_similar(first, middle))
        self.assertTrue(texts_similar(middle, drifted))
        # The caller pins the reference to the first text; a drifting chain must
        # not compare only adjacent samples forever.
        last = "A completely different sentence appears here"
        self.assertTrue(texts_similar(middle, drifted))
        self.assertFalse(texts_similar(first, last))


if __name__ == "__main__":
    unittest.main()
