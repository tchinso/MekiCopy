from __future__ import annotations

import io
import subprocess
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PIL import Image

import audio_capture_core
import meki_hardsub_pipeline as hardsub
import meki_subtitle_pipeline as pipeline
from mekicopy_ocr import OcrCancelledError, OcrError
from meki_subtitle_pipeline import SubtitleCancelledError
from source_languages import HARDSUB_OCR_ENGINES, supports_hardsub_ocr


def _ppm(width: int, height: int, pixels: bytes, maxval: int = 255, magic: bytes = b"P6") -> bytes:
    header = magic + b"\n" + str(width).encode() + b" " + str(height).encode()
    header += b"\n" + str(maxval).encode() + b"\n"
    return header + pixels


class _FakeProcess:
    """Minimal stand-in for the FFmpeg process used by iter_hardsub_frames."""

    def __init__(self, stdout: bytes = b"", stderr: bytes = b"", returncode: int | None = 0) -> None:
        self.stdout = io.BytesIO(stdout)
        self.stderr = io.BytesIO(stderr)
        self.returncode = returncode
        self.terminated = False
        self.killed = False

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None:
            if self.terminated or self.killed:
                self.returncode = 0 if self.terminated else -9
            else:
                raise subprocess.TimeoutExpired("ffmpeg", timeout or 0)
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        if self.returncode is None:
            self.returncode = 0

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9


class HardsubCapabilityTests(unittest.TestCase):
    def test_supported_engine_and_language_matrix(self) -> None:
        self.assertEqual(set(HARDSUB_OCR_ENGINES), {"meikiocr", "ppocr_v6_small", "ppocr_v6_medium"})
        for engine in HARDSUB_OCR_ENGINES:
            for language in ("ja", "en", "zh"):
                expected = language == "ja" if engine == "meikiocr" else True
                with self.subTest(engine=engine, language=language):
                    self.assertEqual(supports_hardsub_ocr(engine, language), expected)
        for engine in ("windows", "unknown"):
            for language in ("ja", "en", "zh"):
                with self.subTest(engine=engine, language=language):
                    self.assertFalse(supports_hardsub_ocr(engine, language))


class HardsubMergeTests(unittest.TestCase):
    def test_near_duplicate_cues_merge_into_one_span_and_keep_clean_text(self) -> None:
        samples = [
            (0, "Miku, I finished a song—could you give it a sing?"),
            (500, "Miku, I finished a songcould you give it a sing?"),
            (1000, "Miku,Ifinished a songcould you give it a sing?"),
            (1500, "Miku,I finished a songcould you give it a sing?"),
            (2000, "Miku, I finished a song—could you give it a sing?"),
            (2500, "Ehh? I don't wanna sing such a lousy song"),
        ]
        self.assertEqual(
            hardsub.merge_hardsub_samples(samples, 3000),
            [
                (0.0, 2.25, "Miku, I finished a song—could you give it a sing?"),
                (2.25, 3.0, "Ehh? I don't wanna sing such a lousy song"),
            ],
        )

    def test_similar_long_phrase_ignores_a_trailing_ocr_slip(self) -> None:
        samples = [
            (0, "VOCALOID If you want me to sing it, come to my room and beg on your knees"),
            (500, "VOCALOID If you wantme to sing it, come to my room andbeg on your kneesd"),
            (1000, "VOCALOID If you want me to sing it, come to my room and beg on your knees"),
            (1500, "VOCALOID If you want me to sing it, come to myroom and beg on your kneesd"),
        ]
        cues = hardsub.merge_hardsub_samples(samples, 2000)
        self.assertEqual(len(cues), 1)
        self.assertEqual(cues[0][:2], (0.0, 2.0))
        self.assertEqual(cues[0][2], "VOCALOID If you want me to sing it, come to my room and beg on your knees")

    def test_representative_prefers_more_frequent_then_cleaner_spacing(self) -> None:
        tie = [
            (0, "Hello world, again!"),
            (500, "Helloworld, again!"),
        ]
        self.assertEqual(
            hardsub.merge_hardsub_samples(tie, 1000),
            [(0.0, 1.0, "Hello world, again!")],
        )
        frequent = [
            (0, "Hello world, again!"),
            (500, "Helloworld again"),
            (1000, "Helloworld again"),
        ]
        self.assertEqual(
            hardsub.merge_hardsub_samples(frequent, 1500),
            [(0.0, 1.5, "Helloworld again")],
        )

    def test_different_numbers_and_short_changes_stay_separate(self) -> None:
        self.assertEqual(
            hardsub.merge_hardsub_samples(
                [(0, "Room 101 is ready now"), (500, "Room 102 is ready now")], 1000
            ),
            [(0.0, 0.25, "Room 101 is ready now"), (0.25, 1.0, "Room 102 is ready now")],
        )
        self.assertEqual(
            hardsub.merge_hardsub_samples([(0, "はい"), (500, "いいえ")], 1000),
            [(0.0, 0.25, "はい"), (0.25, 1.0, "いいえ")],
        )

    def test_changed_sign_or_decimal_point_keeps_two_separate_cues(self) -> None:
        pairs = (
            ("1.5초", "15초"),
            ("-5도", "5도"),
        )
        for first, second in pairs:
            with self.subTest(first=first, second=second):
                self.assertEqual(
                    hardsub.merge_hardsub_samples([(0, first), (500, second)], 1000),
                    [(0.0, 0.25, first), (0.25, 1.0, second)],
                )

    def test_similarity_chain_does_not_glue_unrelated_final_phrase(self) -> None:
        samples = [
            (0, "The quick brown fox jumps over the lazy dog"),
            (500, "The quick brown fox jumps overthe lazy dog"),
            (1000, "A completely different sentence appears here"),
            (1500, "A completelydifferentsentence appears here"),
        ]
        cues = hardsub.merge_hardsub_samples(samples, 2000)
        self.assertEqual(len(cues), 2)
        self.assertEqual(cues[0][2], "The quick brown fox jumps over the lazy dog")
        self.assertEqual(cues[1][2], "A completely different sentence appears here")

    def test_blank_between_similar_phrases_produces_two_cues(self) -> None:
        samples = [
            (0, "A long sentence repeats near enough"),
            (500, "A long sentence repeats nearenough"),
            (1000, ""),
            (1500, "A long sentence repeats near enough"),
        ]
        cues = hardsub.merge_hardsub_samples(samples, 2000)
        self.assertEqual(
            cues,
            [
                (0.0, 1.0, "A long sentence repeats near enough"),
                (1.0, 2.0, "A long sentence repeats near enough"),
            ],
        )
    def test_user_example_splits_the_replacement_at_its_midpoint(self) -> None:
        samples = [(0, ""), (500, ""), (1000, "AAA"), (1500, "AAA"), (2000, "BBB")]
        self.assertEqual(
            hardsub.merge_hardsub_samples(samples, 2500),
            [(0.5, 1.75, "AAA"), (1.75, 2.5, "BBB")],
        )

    def test_first_phrase_extends_to_start_when_no_previous_sample_exists(self) -> None:
        self.assertEqual(
            hardsub.merge_hardsub_samples([(500, "AAA")], 1000),
            [(0.0, 1.0, "AAA")],
        )
        self.assertEqual(
            hardsub.merge_hardsub_samples([(0, "AAA"), (500, "BBB")], 1000),
            [(0.0, 0.25, "AAA"), (0.25, 1.0, "BBB")],
        )

    def test_blank_samples_move_the_backfill_limit_to_the_latest_blank(self) -> None:
        samples = [(0, ""), (500, ""), (1000, ""), (1500, "AAA")]
        self.assertEqual(
            hardsub.merge_hardsub_samples(samples, 2000),
            [(1.0, 2.0, "AAA")],
        )

    def test_identical_consecutive_text_merges_and_updates_last_seen(self) -> None:
        samples = [(0, "AAA"), (500, "AAA"), (1000, "AAA"), (1500, "BBB")]
        self.assertEqual(
            hardsub.merge_hardsub_samples(samples, 2000),
            [(0.0, 1.25, "AAA"), (1.25, 2.0, "BBB")],
        )

    def test_blank_closes_active_cue_and_same_text_after_blank_is_separate(self) -> None:
        samples = [(0, "AAA"), (500, ""), (1000, "AAA")]
        self.assertEqual(
            hardsub.merge_hardsub_samples(samples, 1500),
            [(0.0, 0.5, "AAA"), (0.5, 1.5, "AAA")],
        )

    def test_trailing_active_cue_ends_at_video_end_and_fractional_duration(self) -> None:
        self.assertEqual(
            hardsub.merge_hardsub_samples([(0, "AAA"), (500, "AAA")], 2250),
            [(0.0, 2.25, "AAA")],
        )
        self.assertEqual(
            hardsub.merge_hardsub_samples([(0, "AAA")], 300),
            [(0.0, 0.3, "AAA")],
        )

    def test_single_sample_phrase_and_blank_only_input(self) -> None:
        self.assertEqual(hardsub.merge_hardsub_samples([(0, "AAA")], 700), [(0.0, 0.7, "AAA")])
        self.assertEqual(hardsub.merge_hardsub_samples([(0, ""), (500, "")], 1000), [])
        self.assertEqual(hardsub.merge_hardsub_samples([], 1000), [])

    def test_whitespace_is_normalized_before_comparison(self) -> None:
        samples = [(0, "  AAA   BBB "), (500, "AAA\nBBB")]
        self.assertEqual(
            hardsub.merge_hardsub_samples(samples, 1000),
            [(0.0, 1.0, "AAA BBB")],
        )

    def test_cues_stay_inside_duration_and_never_overlap_or_have_zero_length(self) -> None:
        self.assertEqual(
            hardsub.merge_hardsub_samples([(0, "AAA"), (0, "BBB")], 1000),
            [(0.0, 1.0, "BBB")],
        )
        cues = hardsub.merge_hardsub_samples([(0, "AAA"), (500, "BBB"), (1000, "CCC")], 1200)
        self.assertEqual(cues, [(0.0, 0.25, "AAA"), (0.25, 0.75, "BBB"), (0.75, 1.2, "CCC")])
        for first, second in zip(cues, cues[1:]):
            self.assertLessEqual(first[1], second[0])
        for start, end, _text in cues:
            self.assertGreater(end, start)
            self.assertGreaterEqual(start, 0.0)
            self.assertLessEqual(end, 1.2)

    def test_samples_beyond_duration_are_clamped(self) -> None:
        self.assertEqual(
            hardsub.merge_hardsub_samples([(0, "AAA"), (500, "BBB")], 100),
            [(0.0, 0.05, "AAA"), (0.05, 0.1, "BBB")],
        )


class HardsubProbeTests(unittest.TestCase):
    @staticmethod
    def _completed(stdout: str, returncode: int = 0, stderr: str = ""):
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

    def test_video_stream_probe_uses_v0_and_container_duration_fallback(self) -> None:
        completed = self._completed(
            '{"streams":[{"index":2,"width":1280,"height":720,"duration":"N/A"}],'
            '"format":{"duration":"4.25"}}'
        )
        with mock.patch.object(hardsub.subprocess, "run", return_value=completed) as run:
            info = hardsub.probe_video(Path("clip.mkv"), Path("ffprobe.exe"))
        self.assertEqual((info.duration, info.video_stream_index, info.width, info.height), (4.25, 2, 1280, 720))
        command = run.call_args.args[0]
        self.assertIn("-select_streams", command)
        self.assertEqual(command[command.index("-select_streams") + 1], "V:0")
        self.assertEqual(command[command.index("-show_entries") + 1], "stream=index,width,height,duration:format=duration")
        self.assertEqual(run.call_args.kwargs["timeout"], 60)

    def test_video_stream_duration_takes_priority_over_container_duration(self) -> None:
        completed = self._completed(
            '{"streams":[{"index":0,"width":640,"height":360,"duration":"3.5"}],'
            '"format":{"duration":"10"}}'
        )
        with mock.patch.object(hardsub.subprocess, "run", return_value=completed):
            info = hardsub.probe_video(Path("clip.mp4"), Path("ffprobe.exe"))
        self.assertEqual(info.duration, 3.5)

    def test_probe_rejects_missing_stream_or_invalid_size_or_duration(self) -> None:
        payloads = (
            '{"streams":[],"format":{"duration":"3"}}',
            '{"streams":[{"index":0,"width":0,"height":360,"duration":"3"}]}',
            '{"streams":[{"index":0,"width":640,"height":360,"duration":"N/A"}],"format":{}}',
            '{"streams":[{"index":0,"width":640,"height":360,"duration":"nan"}]}',
            "not json",
        )
        for stdout in payloads:
            with self.subTest(stdout=stdout), mock.patch.object(
                hardsub.subprocess, "run", return_value=self._completed(stdout)
            ):
                with self.assertRaisesRegex(RuntimeError, "영상 스트림 정보를 확인할 수 없습니다"):
                    hardsub.probe_video(Path("clip.mp4"), Path("ffprobe.exe"))

    def test_probe_reports_ffprobe_failure_detail(self) -> None:
        with mock.patch.object(
            hardsub.subprocess, "run", return_value=self._completed("", 1, "invalid data found\n")
        ):
            with self.assertRaisesRegex(RuntimeError, "invalid data found"):
                hardsub.probe_video(Path("clip.mp4"), Path("ffprobe.exe"))


class HardsubFrameTests(unittest.TestCase):
    def test_filter_uses_rounded_up_crop_bottom_for_each_percent(self) -> None:
        for percent in (1, 15, 50, 100):
            with self.subTest(percent=percent):
                expression = hardsub._build_hardsub_filter(percent)
                self.assertIn(f"crop=w=iw:h=ceil(ih*{percent}/100):x=0:y=ih-oh:exact=1", expression)
                self.assertIn("fps=fps=2:start_time=0:round=up:eof_action=pass", expression)
        for invalid in (0, 101, -1, True, 15.0, "15"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                hardsub._build_hardsub_filter(invalid)  # type: ignore[arg-type]

    def test_command_maps_the_selected_absolute_stream_and_uses_ppm_pipe(self) -> None:
        command = hardsub._build_hardsub_command(Path("in.mp4"), 3, Path("ffmpeg.exe"), 15)
        self.assertEqual(command[0], "ffmpeg.exe")
        self.assertEqual(command[command.index("-map") + 1], "0:3")
        for flag in ("-an", "-sn", "-dn"):
            self.assertIn(flag, command)
        self.assertEqual(command[command.index("-c:v") + 1], "ppm")
        self.assertEqual(command[command.index("-f") + 1], "image2pipe")
        self.assertEqual(command[-1], "pipe:1")
        self.assertNotIn("-noautorotate", command)

    @contextmanager
    def _iterate(self, fake: _FakeProcess, *, duration: float = 2.0, percent: int = 15,
                 stream_index: int = 0, cancel_event=None):
        with mock.patch.object(hardsub.subprocess, "Popen", return_value=fake) as popen_mock:
            generator = hardsub.iter_hardsub_frames(
                Path("in.mp4"), video_stream_index=stream_index, ffmpeg_path=Path("ffmpeg.exe"),
                duration=duration, bottom_percent=percent, cancel_event=cancel_event,
            )
            yield generator, popen_mock

    def test_frames_are_decoded_with_sample_timestamps_and_pixels_are_exact(self) -> None:
        first = _ppm(2, 2, bytes(range(12)))
        second = _ppm(1, 1, b"\n \t")
        fake = _FakeProcess(first + second, returncode=0)
        with self._iterate(fake, duration=1.0, percent=50, stream_index=2) as (generator, open_mock):
            frames = list(generator)
        self.assertEqual([timestamp for timestamp, _image in frames], [0, 500])
        self.assertEqual(frames[0][1].size, (2, 2))
        self.assertEqual(frames[0][1].getpixel((0, 0)), (0, 1, 2))
        self.assertEqual(frames[1][1].getpixel((0, 0)), (10, 32, 9))
        open_mock.assert_called_once()
        command = open_mock.call_args.args[0]
        self.assertEqual(command[command.index("-map") + 1], "0:2")
        self.assertIn("h=ceil(ih*50/100)", command[command.index("-vf") + 1])

    def test_decoder_is_stopped_at_the_duration_boundary(self) -> None:
        frame = _ppm(1, 1, b"\x01\x02\x03")
        fake = _FakeProcess(frame * 3, returncode=None)
        with self._iterate(fake, duration=0.6) as (generator, _open_mock):
            timestamps = []
            for timestamp, _image in generator:
                timestamps.append(timestamp)
        self.assertEqual(timestamps, [0, 500])
        self.assertTrue(fake.terminated)

    def test_cancel_and_early_close_terminate_the_decoder(self) -> None:
        frame = _ppm(1, 1, b"\x01\x02\x03")
        cancel_event = threading.Event()
        fake = _FakeProcess(frame * 4, returncode=None)
        with self._iterate(fake, duration=5.0, cancel_event=cancel_event) as (generator, _open_mock):
            timestamp, _image = next(generator)
            self.assertEqual(timestamp, 0)
            cancel_event.set()
            with self.assertRaises(SubtitleCancelledError):
                next(generator)
        self.assertTrue(fake.terminated)
        self.assertFalse(fake.killed)

        fake = _FakeProcess(frame * 4, returncode=None)
        with self._iterate(fake, duration=5.0) as (generator, _open_mock):
            next(generator)
            generator.close()
        self.assertTrue(fake.terminated)

    def test_truncated_header_frame_and_invalid_maxval_are_rejected(self) -> None:
        cases = (
            (b"P6\n10 10\n", "헤더가 잘렸습니다"),
            (b"P6\n2 2\n255\n\x00\x01", "프레임 데이터가 잘렸습니다"),
            (_ppm(2, 2, b"\x00" * 12, maxval=100), "maxval"),
            (b"P3\n2 2\n255\n" + b"\x00" * 12, "프레임 형식"),
        )
        for payload, message in cases:
            with self.subTest(message=message):
                fake = _FakeProcess(payload, returncode=0)
                with self._iterate(fake, duration=2.0) as (generator, _open_mock):
                    with self.assertRaisesRegex(RuntimeError, message):
                        list(generator)

    def test_zero_frames_and_ffmpeg_failure_are_errors(self) -> None:
        fake = _FakeProcess(b"", returncode=0)
        with self._iterate(fake) as (generator, _open_mock):
            with self.assertRaisesRegex(RuntimeError, "프레임을 캡처하지 못했습니다"):
                list(generator)

        fake = _FakeProcess(b"", stderr=b"Invalid data found when processing input\n", returncode=1)
        with self._iterate(fake) as (generator, _open_mock):
            with self.assertRaisesRegex(RuntimeError, "Invalid data found"):
                list(generator)

    def test_cancel_before_first_frame_terminates_decoder(self) -> None:
        frame = _ppm(1, 1, b"\x01\x02\x03")
        cancel_event = threading.Event()
        cancel_event.set()
        fake = _FakeProcess(frame * 2, returncode=None)
        with self._iterate(fake, duration=2.0, cancel_event=cancel_event) as (generator, _open_mock):
            with self.assertRaises(SubtitleCancelledError):
                list(generator)
        self.assertTrue(fake.terminated)


class HardsubProcessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.video = self.root / "video.mp4"
        self.video.write_bytes(b"fake video")
        self.tools = pipeline.MediaTools(self.root / "ffmpeg.exe", self.root / "ffprobe.exe")
        self.image = Image.new("RGB", (4, 4), "white")

    def _frame_for(self, marker: int) -> Image.Image:
        image = Image.new("RGB", (8, 8), "white")
        if marker > 0:
            image.putpixel((marker % 8, marker // 8 % 8), (0, 0, 0))
        return image

    def _run(
        self,
        frames,
        texts,
        *,
        images=None,
        duration: float = 2.0,
        output_name: str = "video.ko.srt",
        ocr_engine: str = "meikiocr",
        source_language: str = "ja",
        translate_to_korean: bool = True,
        translate=None,
        translation_url=None,
        bottom_percent: int = 15,
        status=None,
        log=None,
        cancel_event=None,
        recognize=None,
    ):
        output = self.root / output_name
        info = hardsub.HardsubVideoInfo(duration=duration, video_stream_index=0, width=320, height=180)
        if images is None:
            frame_items = [
                (timestamp, self._frame_for(index))
                for index, timestamp in enumerate(frames)
            ]
        else:
            if len(images) != len(frames):
                raise AssertionError("images and frames must have the same length")
            frame_items = list(zip(frames, images))
        if recognize is None:
            replies = iter(texts)
            recognize = mock.Mock(side_effect=lambda *_args, **_kwargs: next(replies))
        with (
            mock.patch.object(hardsub, "probe_video", return_value=info),
            mock.patch.object(hardsub, "iter_hardsub_frames", return_value=iter(frame_items)),
            mock.patch.object(hardsub, "recognize_image", recognize),
        ):
            summary = hardsub.process_hardsub_video(
                self.video,
                output,
                ocr_engine=ocr_engine,
                bottom_percent=bottom_percent,
                source_language=source_language,
                translate=translate,
                translation_url=translation_url,
                translate_to_korean=translate_to_korean,
                media_tools=self.tools,
                status=status,
                log=log,
                cancel_event=cancel_event,
            )
        return summary, summary.output_path, recognize

    def test_translates_merged_cues_and_saves_source_before_translation(self) -> None:
        source_path = self.root / "video.ja.srt"
        korean_path = self.root / "video.ko.srt"

        def translate(text, **_kwargs):
            source = source_path.read_text(encoding="utf-8-sig")
            self.assertIn("AAA", source)
            self.assertIn("BBB", source)
            self.assertFalse(korean_path.exists())
            return f"번역:{text}"

        translator = mock.Mock(side_effect=translate)
        summary, output, recognize = self._run(
            [0, 500, 1000], ["AAA", "AAA", "BBB"], duration=1.5, translate=translator,
        )
        self.assertEqual(output, korean_path)
        self.assertEqual(summary.output_path, korean_path)
        self.assertEqual((summary.recognized, summary.translated, summary.translation_failures), (2, 2, 0))
        self.assertEqual(summary.vad_intervals, 0)
        self.assertEqual([call.args[0] for call in translator.call_args_list], ["AAA", "BBB"])
        contents = korean_path.read_text(encoding="utf-8-sig")
        self.assertIn("1\n00:00:00,000 --> 00:00:00,750\n번역:AAA", contents)
        self.assertIn("2\n00:00:00,750 --> 00:00:01,500\n번역:BBB", contents)
        self.assertFalse(source_path.exists())
        self.assertEqual(recognize.call_count, 3)
        kwargs = recognize.call_args.kwargs
        self.assertEqual(kwargs["ocr_engine"], "meikiocr")
        self.assertEqual(kwargs["source_language"], "ja")

    def test_source_only_never_creates_or_calls_a_translator(self) -> None:
        translator = mock.Mock(side_effect=AssertionError("must not translate"))
        statuses = []
        with mock.patch.object(pipeline, "_translation_callable") as create_translator:
            summary, output, _recognize = self._run(
                [0, 500, 1000], ["AAA", "AAA", "BBB"], duration=1.5,
                translate_to_korean=False, translate=translator,
                translation_url="http://127.0.0.1:6996",
                status=lambda ratio, message: statuses.append((ratio, message)),
            )
        self.assertEqual(output, self.root / "video.ja.srt")
        self.assertEqual(summary.output_path, self.root / "video.ja.srt")
        self.assertEqual((summary.recognized, summary.translated, summary.translation_failures), (2, 0, 0))
        self.assertFalse((self.root / "video.ko.srt").exists())
        contents = output.read_text(encoding="utf-8-sig")
        self.assertIn("00:00:00,000 --> 00:00:00,750\nAAA", contents)
        self.assertIn("00:00:00,750 --> 00:00:01,500\nBBB", contents)
        create_translator.assert_not_called()
        translator.assert_not_called()
        self.assertEqual(statuses[-1], (1.0, "완료: 일본어 자막 2개를 저장했습니다."))

    def test_never_touches_speech_recognition_or_vad(self) -> None:
        with (
            mock.patch.object(pipeline, "prepare_stt_models", side_effect=AssertionError("stt")),
            mock.patch.object(pipeline, "collect_subtitle_segments", side_effect=AssertionError("vad")),
            mock.patch.object(pipeline, "extract_original_audio", side_effect=AssertionError("audio")),
            mock.patch.object(audio_capture_core, "create_recognizer", side_effect=AssertionError("recognizer")),
        ):
            summary, output, _recognize = self._run(
                [0, 500], ["AAA", "BBB"], duration=1.0, translate_to_korean=False,
            )
        self.assertEqual(summary.recognized, 2)
        self.assertTrue(output.is_file())

    def test_engine_and_language_are_validated_before_any_media_tool(self) -> None:
        with mock.patch.object(hardsub, "resolve_media_tools") as resolve, mock.patch.object(
            hardsub, "probe_video"
        ) as probe:
            with self.assertRaisesRegex(ValueError, "하드서브 자막은 MeikiOCR 또는 PP-OCR을 선택해 주세요."):
                hardsub.process_hardsub_video(
                    self.video, self.root / "out.ko.srt", ocr_engine="windows", media_tools=self.tools,
                )
            with self.assertRaises(ValueError):
                hardsub.process_hardsub_video(
                    self.video, self.root / "out.ko.srt", ocr_engine="meikiocr",
                    source_language="en", media_tools=self.tools,
                )
            with self.assertRaises(ValueError):
                hardsub.process_hardsub_video(
                    self.video, self.root / "out.ko.srt", ocr_engine="ppocr_v6_small",
                    bottom_percent=0, media_tools=self.tools,
                )
        resolve.assert_not_called()
        probe.assert_not_called()

    def test_ppocr_engines_accept_english_and_chinese(self) -> None:
        for engine in ("ppocr_v6_small", "ppocr_v6_medium"):
            for language, text in (("en", "Hello"), ("zh", "你好")):
                with self.subTest(engine=engine, language=language):
                    summary, output, _recognize = self._run(
                        [0], [text], duration=1.0, ocr_engine=engine,
                        source_language=language, translate_to_korean=False,
                        output_name="video.ko.srt",
                    )
                    self.assertEqual(output, self.root / f"video.{language}.srt")
                    self.assertEqual(summary.source_language, language)
                    self.assertIn(text, output.read_text(encoding="utf-8-sig"))

    def test_empty_recognition_writes_source_or_empty_korean_with_ocr_message(self) -> None:
        translate = mock.Mock(side_effect=AssertionError("must not translate"))
        statuses = []
        summary, output, _recognize = self._run(
            [0, 500], ["", "  "], duration=1.0, translate=translate,
            status=lambda ratio, message: statuses.append((ratio, message)),
        )
        self.assertEqual(output, self.root / "video.ko.srt")
        self.assertEqual(output.read_text(encoding="utf-8-sig"), "")
        self.assertFalse((self.root / "video.ja.srt").exists())
        self.assertEqual((summary.recognized, summary.translated, summary.translation_failures), (0, 0, 0))
        self.assertEqual(statuses[-1], (1.0, "인식된 하드서브 자막이 없어 빈 SRT를 저장했습니다."))
        translate.assert_not_called()
        output.unlink()

        summary, output, _recognize = self._run(
            [0, 500], ["", ""], duration=1.0, translate_to_korean=False,
            output_name="video.ko.srt",
        )
        self.assertEqual(output, self.root / "video.ja.srt")
        self.assertEqual(output.read_text(encoding="utf-8-sig"), "")
        self.assertFalse((self.root / "video.ko.srt").exists())
        self.assertEqual(summary.output_path, output)
        self.assertEqual((summary.recognized, summary.translated), (0, 0))

    def test_translation_failure_keeps_complete_source_and_marks_korean(self) -> None:
        translator = mock.Mock(side_effect=RuntimeError("translation failed"))
        with mock.patch.object(pipeline.time, "sleep"):
            summary, output, _recognize = self._run(
                [0, 500], ["AAA", "BBB"], duration=1.0, translate=translator,
            )
        self.assertEqual((summary.recognized, summary.translated, summary.translation_failures), (2, 0, 2))
        source = (self.root / "video.ja.srt").read_text(encoding="utf-8-sig")
        self.assertIn("AAA", source)
        self.assertIn("BBB", source)
        korean = output.read_text(encoding="utf-8-sig")
        self.assertIn("[번역 실패] AAA", korean)
        self.assertIn("[번역 실패] BBB", korean)

    def test_translation_cancel_preserves_source_and_existing_korean(self) -> None:
        destination = self.root / "video.ko.srt"
        destination.write_text("previous Korean", encoding="utf-8")
        translator = mock.Mock(side_effect=SubtitleCancelledError("취소"))
        with self.assertRaises(SubtitleCancelledError):
            self._run([0, 500], ["AAA", "BBB"], duration=1.0, translate=translator)
        self.assertEqual(destination.read_text(encoding="utf-8"), "previous Korean")
        source = (self.root / "video.ja.srt").read_text(encoding="utf-8-sig")
        self.assertIn("AAA", source)
        self.assertIn("BBB", source)
        translator.assert_called_once()

    def test_failed_korean_publication_preserves_source_and_previous_korean(self) -> None:
        destination = self.root / "video.ko.srt"
        destination.write_text("previous Korean", encoding="utf-8")
        original_write = pipeline.write_srt_atomic

        def write(entries, path):
            if Path(path) == destination:
                raise PermissionError("output is open")
            return original_write(entries, path)

        with mock.patch.object(pipeline, "write_srt_atomic", side_effect=write):
            with self.assertRaises(PermissionError):
                self._run([0, 500], ["AAA", "BBB"], duration=1.0, translate=lambda text: "한국어")
        self.assertEqual(destination.read_text(encoding="utf-8"), "previous Korean")
        source = (self.root / "video.ja.srt").read_text(encoding="utf-8-sig")
        self.assertIn("AAA", source)
        self.assertIn("BBB", source)

    def test_ocr_cancel_during_recognition_raises_without_publishing(self) -> None:
        cancel_event = threading.Event()
        calls = []

        def recognize(*_args, **_kwargs):
            calls.append(1)
            cancel_event.set()
            return "AAA"

        with self.assertRaises(SubtitleCancelledError):
            self._run(
                [0, 500, 1000], [], duration=1.5, cancel_event=cancel_event, recognize=recognize,
            )
        self.assertEqual(len(calls), 1)
        self.assertFalse((self.root / "video.ja.srt").exists())
        self.assertFalse((self.root / "video.ko.srt").exists())

    def test_ocr_exception_converts_cancel_and_reports_timestamp_for_errors(self) -> None:
        recognize = mock.Mock(side_effect=OcrCancelledError("OCR 작업이 취소되었습니다."))
        with self.assertRaises(SubtitleCancelledError):
            self._run([0], [], duration=1.0, recognize=recognize)

        recognize = mock.Mock(side_effect=[OcrError("bad frame")])
        with self.assertRaisesRegex(RuntimeError, "0.0초 프레임의 하드서브 자막 인식에 실패했습니다: bad frame"):
            self._run([0], [], duration=1.0, recognize=recognize)

    def test_options_are_forwarded_to_probe_frames_and_ocr(self) -> None:
        info = hardsub.HardsubVideoInfo(duration=2.0, video_stream_index=4, width=1280, height=720)
        frame_kwargs = {}
        logs = []

        def fake_frames(*args, **kwargs):
            frame_kwargs.update(kwargs)
            return iter([(0, self.image)])

        recognize = mock.Mock(return_value="자막")
        with (
            mock.patch.object(hardsub, "probe_video", return_value=info),
            mock.patch.object(hardsub, "iter_hardsub_frames", side_effect=fake_frames),
            mock.patch.object(hardsub, "recognize_image", recognize),
        ):
            summary = hardsub.process_hardsub_video(
                self.video,
                self.root / "video.ko.srt",
                ocr_engine="ppocr_v6_medium",
                bottom_percent=50,
                source_language="zh",
                translate_to_korean=False,
                media_tools=self.tools,
                log=logs.append,
            )
        self.assertEqual(summary.source_language, "zh")
        self.assertEqual(frame_kwargs["video_stream_index"], 4)
        self.assertEqual(frame_kwargs["bottom_percent"], 50)
        self.assertEqual(frame_kwargs["duration"], 2.0)
        self.assertEqual(frame_kwargs["ffmpeg_path"], self.tools.ffmpeg)
        recognize.assert_called_once()
        self.assertEqual(recognize.call_args.kwargs["ocr_engine"], "ppocr_v6_medium")
        self.assertEqual(recognize.call_args.kwargs["source_language"], "zh")
        joined = "\n".join(logs)
        self.assertIn("PP-OCRv6 medium", joined)
        self.assertIn("하단 50%", joined)
        self.assertIn("자막", joined)

    def test_identical_frames_skip_ocr_and_keep_progress_and_midpoint(self) -> None:
        frames = [0, 500, 1000, 1500]
        images = [self.image, self.image.copy(), self.image.copy(), self._frame_for(1)]
        translator = mock.Mock(side_effect=lambda text, **_kwargs: f"번역:{text}")
        statuses = []
        summary, _output, recognize = self._run(
            frames, ["AAA", "BBB"], duration=2.0, images=images, translate=translator,
            status=lambda ratio, message: statuses.append((ratio, message)),
        )
        self.assertEqual(recognize.call_count, 2)
        self.assertEqual((summary.recognized, summary.translated), (2, 2))
        self.assertEqual([call.args[0] for call in translator.call_args_list], ["AAA", "BBB"])
        contents = summary.output_path.read_text(encoding="utf-8-sig")
        self.assertIn("00:00:00,000 --> 00:00:01,250\n번역:AAA", contents)
        self.assertIn("00:00:01,250 --> 00:00:02,000\n번역:BBB", contents)
        progress = [message for _ratio, message in statuses if "하드서브 자막 인식 중" in message]
        self.assertEqual(len(progress), 4)
        self.assertTrue(any("1.5초 / 2.0초" in message for message in progress))

    def test_blank_screen_recognition_is_reused_for_similar_frames(self) -> None:
        frames = [0, 500, 1000, 1500]
        images = [self.image, self.image.copy(), self.image.copy(), self._frame_for(1)]
        summary, _output, recognize = self._run(
            frames, ["", "AAA"], duration=2.0, images=images, translate_to_korean=False,
        )
        self.assertEqual(recognize.call_count, 2)
        self.assertEqual(summary.recognized, 1)
        contents = self.root.joinpath("video.ja.srt").read_text(encoding="utf-8-sig")
        self.assertIn("00:00:01,000 --> 00:00:02,000\nAAA", contents)

    def test_slightly_different_recognitions_become_one_translation(self) -> None:
        frames = [0, 500, 1000]
        images = [self._frame_for(1), self._frame_for(2), self._frame_for(3)]
        texts = ["Hello world, again!", "Helloworld, again!", "Hello world, again!"]
        translator = mock.Mock(side_effect=lambda text, **_kwargs: f"번역:{text}")
        summary, output, recognize = self._run(
            frames, texts, duration=1.5, images=images, translate=translator,
        )
        self.assertEqual(recognize.call_count, 3)
        self.assertEqual(summary.recognized, 1)
        translator.assert_called_once()
        self.assertEqual(translator.call_args.args[0], "Hello world, again!")
        contents = output.read_text(encoding="utf-8-sig")
        self.assertEqual(contents.count("-->"), 1)
        self.assertIn("00:00:00,000 --> 00:00:01,500", contents)
        self.assertIn("번역:Hello world, again!", contents)

    def test_similar_source_only_texts_never_create_a_translator(self) -> None:
        frames = [0, 500, 1000]
        images = [self._frame_for(1), self._frame_for(2), self._frame_for(3)]
        texts = ["Hello world, again!", "Helloworld, again!", "Hello world, again!"]
        with mock.patch.object(pipeline, "_translation_callable") as create_translator:
            summary, output, _recognize = self._run(
                frames, texts, duration=1.5, images=images, translate_to_korean=False,
            )
        create_translator.assert_not_called()
        self.assertEqual((summary.recognized, summary.translated), (1, 0))
        contents = output.read_text(encoding="utf-8-sig")
        self.assertEqual(contents.count("-->"), 1)
        self.assertIn("Hello world, again!", contents)

    def test_cancel_is_honored_before_a_skipped_frame(self) -> None:
        cancel_event = threading.Event()
        frames = [0, 500]
        images = [self.image, self.image.copy()]

        def report(ratio, message):
            if "0.0초 /" in message:
                cancel_event.set()

        with self.assertRaises(SubtitleCancelledError):
            self._run(
                frames, ["AAA"], duration=1.0, images=images, cancel_event=cancel_event,
                status=report,
            )

    def test_changed_frame_ocr_error_reports_its_own_timestamp(self) -> None:
        frames = [0, 500]
        images = [self.image, self._frame_for(1)]
        recognize = mock.Mock(side_effect=["AAA", OcrError("bad frame")])
        with self.assertRaisesRegex(RuntimeError, "0.5초 프레임의 하드서브 자막 인식에 실패했습니다: bad frame"):
            self._run(
                frames, [], duration=1.0, images=images, recognize=recognize,
            )
        self.assertEqual(recognize.call_count, 2)

    def test_frame_generator_is_closed_when_ocr_raises(self) -> None:
        closed = []

        class Frames:
            def __iter__(self):
                return self

            def __next__(self):
                return 0, self.image  # type: ignore[attr-defined]

            def close(self):
                closed.append(True)

        frames = Frames()
        frames.image = self.image
        info = hardsub.HardsubVideoInfo(duration=2.0, video_stream_index=0, width=16, height=16)
        with (
            mock.patch.object(hardsub, "probe_video", return_value=info),
            mock.patch.object(hardsub, "iter_hardsub_frames", return_value=frames),
            mock.patch.object(hardsub, "recognize_image", side_effect=OcrError("boom")),
        ):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                hardsub.process_hardsub_video(
                    self.video, self.root / "out.ko.srt", ocr_engine="meikiocr",
                    media_tools=self.tools,
                )
        self.assertEqual(closed, [True])


if __name__ == "__main__":
    unittest.main()
