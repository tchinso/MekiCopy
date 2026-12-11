from __future__ import annotations

import http.client
import io
import json
import tempfile
import sys
import threading
import time
import types
import unittest
import wave
from pathlib import Path
from unittest import mock

import numpy as np

import audio_capture_core
import meki_audio_capture
from audio_capture_core import (
    COHERE_MODEL_DIRECTORY,
    DEFAULT_STT_MODEL,
    MODEL_FILE_HASHES,
    MODEL_FILE_SIZES,
    PARAKEET_MODEL_DIRECTORY,
    STT_MODELS,
    VAD_PRESETS,
    create_recognizer,
    effective_stt_precision,
    model_root_candidates,
    normalize_stt_model,
    supports_stt_language,
    validate_tokens_file,
)


class TokenTableTests(unittest.TestCase):
    def test_download_without_content_length_reports_progress_and_cancellation(self):
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary) / "model.onnx"
            response = io.BytesIO(b"model data")
            response.headers = {}
            with mock.patch.object(audio_capture_core.urllib.request, "urlopen", return_value=response):
                with self.assertRaises(InterruptedError):
                    audio_capture_core._download_file(
                        "https://example.invalid/model", target,
                        mock.Mock(side_effect=InterruptedError("cancelled")),
                    )
            self.assertFalse(target.exists())
            self.assertEqual(list(target.parent.iterdir()), [])

    def test_empty_pcm_input_returns_empty_audio(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "empty.wav"
            raw = Path(temporary) / "audio.f32"
            with wave.open(str(source), "wb") as output:
                output.setnchannels(1)
                output.setsampwidth(2)
                output.setframerate(48_000)
            audio = audio_capture_core.wav_to_mono_16k(source, raw)
            self.assertEqual(len(audio), 0)
            self.assertEqual(raw.read_bytes(), b"")

    def test_accepts_contiguous_ids_in_unicode_path(self) -> None:
        with tempfile.TemporaryDirectory(prefix="메키토큰-") as temporary:
            tokens = Path(temporary) / "tokens.txt"
            tokens.write_text("<blk> 0\n<sos/eos> 1\n테스트 2\n", encoding="utf-8")
            self.assertEqual(validate_tokens_file(tokens), 3)

    def test_rejects_missing_id(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            tokens = Path(temporary) / "tokens.txt"
            tokens.write_text("<blk> 0\n테스트 2\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "ID 1"):
                validate_tokens_file(tokens)


class VadPresetTests(unittest.TestCase):
    def test_chunk_boundary_settings(self) -> None:
        expected = {
            "FAST": {
                "threshold": 0.04,
                "min_speech_duration": 0.032,
                "min_silence_duration": 0.224,
                "max_segment_duration": 6.0,
                "pre_padding": 0.224,
                "post_padding": 0.224,
                "forced_cut_overlap": 0.50,
                "release_threshold": 0.045,
                "weak_speech_threshold": 0.08,
                "clear_speech_threshold": 0.15,
                "weak_min_silence_duration": 1.856,
                "weak_pre_padding": 1.216,
                "cut_lookback": 1.152,
                "cut_pause": 0.096,
            },
            "BALANCED": {
                "threshold": 0.08,
                "min_speech_duration": 0.064,
                "min_silence_duration": 0.448,
                "max_segment_duration": 12.0,
                "pre_padding": 0.448,
                "post_padding": 0.448,
                "forced_cut_overlap": 1.00,
                "release_threshold": 0.2125,
                "weak_speech_threshold": 0.225,
                "clear_speech_threshold": 0.25,
                "weak_min_silence_duration": 1.856,
                "weak_pre_padding": 0.448,
                "cut_lookback": 0.576,
                "cut_pause": 0.048,
            },
            "LONG": {
                "threshold": 0.16,
                "min_speech_duration": 0.128,
                "min_silence_duration": 0.672,
                "max_segment_duration": 18.0,
                "pre_padding": 0.672,
                "post_padding": 0.672,
                "forced_cut_overlap": 1.50,
                "release_threshold": 0.35,
                "weak_speech_threshold": 0.35,
                "clear_speech_threshold": 0.35,
                "weak_min_silence_duration": 1.856,
                "weak_pre_padding": 0.672,
                "cut_lookback": 0.0,
                "cut_pause": 0.0,
            },
        }

        for preset_name, values in expected.items():
            with self.subTest(preset=preset_name):
                self.assertEqual(VAD_PRESETS[preset_name], values)

class SttModelTests(unittest.TestCase):
    def test_english_overlap_only_removes_complete_words(self) -> None:
        for previous, current, expected in (
            ("We can breathe", "there is air", "there is air"),
            ("I said the", "their dog", "their dog"),
            ("I saw the dog", "The dog was brown", "was brown"),
            ("I don't", "don't forget", "forget"),
        ):
            with self.subTest(previous=previous, current=current):
                self.assertEqual(
                    audio_capture_core.remove_overlap(previous, current, source_language="en"), expected
                )

    def test_model_compatibility_and_precision(self) -> None:
        self.assertEqual(DEFAULT_STT_MODEL, "parakeet")
        self.assertEqual(set(STT_MODELS), {"parakeet", "cohere"})
        self.assertEqual(effective_stt_precision("parakeet", "fp32"), "int8")
        self.assertEqual(effective_stt_precision("cohere", "fp32"), "int8")
        self.assertTrue(supports_stt_language("parakeet", "ja"))
        self.assertEqual(normalize_stt_model("reazonspeech", "ja"), "parakeet")
        for language in ("ja", "en", "zh"):
            self.assertTrue(supports_stt_language("cohere", language))
        for language in ("en", "zh"):
            self.assertFalse(supports_stt_language("parakeet", language))
            self.assertEqual(normalize_stt_model("parakeet", language), "cohere")

    def test_parakeet_archive_asset_manifest_is_complete(self) -> None:
        model = STT_MODELS["parakeet"]
        self.assertTrue(model.archive_url.endswith(f"{PARAKEET_MODEL_DIRECTORY}.tar.bz2"))
        self.assertEqual(model.required_files, ("tokens.txt", "model.int8.onnx"))
        for filename in model.required_files:
            key = f"{PARAKEET_MODEL_DIRECTORY}/{filename}"
            self.assertIn(key, MODEL_FILE_SIZES)
            self.assertIn(key, MODEL_FILE_HASHES)

    def test_cohere_archive_manifest_requires_external_encoder_weights(self) -> None:
        model = STT_MODELS["cohere"]
        self.assertTrue(model.archive_url.endswith(f"{COHERE_MODEL_DIRECTORY}.tar.bz2"))
        paths = audio_capture_core._model_paths(Path("models"), "cohere")
        self.assertEqual(paths["encoder_data"].name, f"{paths['encoder'].name}.data")
        self.assertEqual({path.name for name, path in paths.items() if name != "vad"}, set(model.required_files))
        for filename in model.required_files:
            key = f"{COHERE_MODEL_DIRECTORY}/{filename}"
            self.assertIn(key, MODEL_FILE_SIZES)
            self.assertIn(key, MODEL_FILE_HASHES)

    def test_recognizer_factory_routes_model_and_language(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            parakeet = root / PARAKEET_MODEL_DIRECTORY
            parakeet.mkdir()
            parakeet_model = parakeet / "model.int8.onnx"
            parakeet_model.touch()
            parakeet_tokens = parakeet / "tokens.txt"
            parakeet_tokens.write_text("<blk> 0\n", encoding="utf-8")

            cohere_paths = audio_capture_core._model_paths(root, "cohere")
            cohere_paths["tokens"].parent.mkdir()
            cohere_paths["tokens"].write_text("<unk> 0\n", encoding="utf-8")

            offline_recognizer = types.SimpleNamespace(
                from_nemo_ctc=mock.Mock(return_value="parakeet-recognizer"),
                from_cohere_transcribe=mock.Mock(return_value="cohere-recognizer"),
            )
            fake_sherpa = types.SimpleNamespace(OfflineRecognizer=offline_recognizer)
            with mock.patch.dict(sys.modules, {"sherpa_onnx": fake_sherpa}):
                self.assertEqual(
                    create_recognizer(
                        {"tokens": parakeet_tokens, "model": parakeet_model},
                        model_key="parakeet",
                        num_threads=2,
                    ),
                    "parakeet-recognizer",
                )
                for language in ("ja", "en", "zh"):
                    self.assertEqual(
                        create_recognizer(cohere_paths, model_key="cohere", source_language=language),
                        "cohere-recognizer",
                    )
                    self.assertEqual(offline_recognizer.from_cohere_transcribe.call_args.kwargs["language"], language)
                with self.assertRaises(ValueError):
                    create_recognizer({}, model_key="parakeet", source_language="en")

            parakeet_call = offline_recognizer.from_nemo_ctc.call_args.kwargs
            self.assertEqual(parakeet_call["model"], str(parakeet_model))
            self.assertEqual(parakeet_call["tokens"], str(parakeet_tokens))
            self.assertEqual(parakeet_call["sample_rate"], 16_000)
            self.assertEqual(parakeet_call["feature_dim"], 80)
            self.assertEqual(parakeet_call["decoding_method"], "greedy_search")
            self.assertEqual(parakeet_call["provider"], "cpu")
            self.assertEqual(
                offline_recognizer.from_cohere_transcribe.call_args.kwargs["encoder"],
                str(cohere_paths["encoder"]),
            )

    def test_explicit_shared_model_root_prevents_subtitle_model_duplication(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            temporary_root = Path(temporary)
            portable = temporary_root / "MekiAudioCapture" / "models"
            cache_parent = temporary_root / "shared-cache" / "MekiAudioCapture"
            with mock.patch.object(
                audio_capture_core,
                "fallback_app_data_dirs",
                return_value=[cache_parent],
            ):
                candidates = model_root_candidates(
                    temporary_root / "MekiSubtitle",
                    temporary_root,
                    model_root=portable,
                )
            self.assertEqual(candidates, [portable, cache_parent / "models"])


class TranslationRequestTests(unittest.TestCase):
    def test_realtime_request_marks_the_hytrans_payload(self) -> None:
        with mock.patch.object(
            audio_capture_core,
            "_post_json",
            return_value={"text": "안녕하세요"},
        ) as post_json:
            actual = audio_capture_core.translate_text(
                "http://hytrans",
                "こんにちは",
                timeout=123,
                realtime=True,
                source_language="en",
            )

        self.assertEqual(actual, "안녕하세요")
        self.assertEqual(
            post_json.call_args.args,
            ("http://hytrans/translate?format=json", {"text": "こんにちは", "realtime": True, "sourceLanguage": "en"}),
        )
        self.assertEqual(post_json.call_args.kwargs, {"timeout": 123})


class CaptureControllerTests(unittest.TestCase):
    @staticmethod
    def _controller() -> meki_audio_capture.CaptureController:
        return meki_audio_capture.CaptureController(
            "int8",
            "BALANCED",
            "http://127.0.0.1:1",
            "http://127.0.0.1:2",
            prepare_models_on_start=False,
        )

    def test_header_only_recording_skips_model_loading(self) -> None:
        controller = self._controller()
        with tempfile.TemporaryDirectory() as temporary:
            session = Path(temporary) / "session"
            session.mkdir()
            wav_path = session / "capture.wav"
            with wave.open(str(wav_path), "wb") as output:
                output.setnchannels(2)
                output.setsampwidth(2)
                output.setframerate(48_000)

            controller.state = "STOPPING"
            controller.wav_path = wav_path
            controller.session_work_dir = session
            controller._models_for_processing = mock.Mock(side_effect=AssertionError("model load"))
            controller._finish_and_process()

        self.assertEqual(controller.state, "READY")
        self.assertEqual(controller.status, "완료: 녹음된 오디오가 없습니다.")
        controller._models_for_processing.assert_not_called()

    def test_no_speech_skips_recognizer(self) -> None:
        controller = self._controller()
        with tempfile.TemporaryDirectory() as temporary:
            session = Path(temporary) / "session"
            session.mkdir()
            controller.state = "STOPPING"
            controller.wav_path = session / "capture.wav"
            controller.session_work_dir = session

            with (
                mock.patch.object(meki_audio_capture, "wav_to_mono_16k", return_value=np.zeros(16_000)),
                mock.patch.object(controller, "_models_for_processing", return_value={"vad": Path("vad.onnx")}),
                mock.patch.object(meki_audio_capture, "collect_subtitle_segments", return_value=(0, [])),
                mock.patch.object(meki_audio_capture, "create_recognizer") as create_recognizer,
            ):
                controller._finish_and_process()

        self.assertEqual(controller.state, "READY")
        self.assertEqual(controller.status, "완료: 인식할 음성이 없습니다.")
        create_recognizer.assert_not_called()

    def test_stale_recording_cannot_overwrite_current_session(self) -> None:
        controller = self._controller()
        controller._session_generation = 2
        controller.state = "RECORDING"
        changed = controller._set_state_for_session(1, "ERROR", "stale")
        self.assertFalse(changed)
        self.assertEqual(controller.state, "RECORDING")

    def test_configuration_waits_for_current_session_and_merges_partial_updates(self) -> None:
        controller = self._controller()
        controller.state = "STARTING"
        controller.session_options = controller._configuration()
        controller.configure({"sourceLanguage": "en", "sttModel": "cohere"})
        controller.configure({"preset": "FAST"})
        self.assertTrue(controller.health()["configurationPending"])
        self.assertEqual(controller.health()["sourceLanguage"], "ja")
        self.assertEqual(controller.stt_model, "parakeet")
        with mock.patch.object(controller, "prepare_models") as prepare_models:
            controller._set_state_for_session(0, "READY", "done")
        prepare_models.assert_called_once()
        self.assertFalse(controller.health()["configurationPending"])
        self.assertEqual(controller.health()["sourceLanguage"], "en")
        self.assertEqual(controller.stt_model, "cohere")
        self.assertEqual(controller.preset, "FAST")
        self.assertEqual(controller.session_options.source_language, "ja")
        self.assertEqual(controller.session_options.stt_model, "parakeet")

    def test_language_only_configuration_selects_a_compatible_model(self) -> None:
        controller = self._controller()
        self.assertEqual(controller.stt_model, "parakeet")
        self.assertEqual(controller.precision, "int8")
        with mock.patch.object(controller, "prepare_models") as prepare_models:
            controller.configure({"sourceLanguage": "zh", "precision": "fp32"})
        self.assertEqual(controller.stt_model, "cohere")
        self.assertEqual(controller.precision, "int8")
        prepare_models.assert_called_once()
        with self.assertRaises(ValueError):
            controller.configure({"sttModel": "parakeet"})
        self.assertEqual(controller.stt_model, "cohere")

    def test_configuration_can_change_models_after_initial_download(self) -> None:
        controller = self._controller()
        started = threading.Event()
        release = threading.Event()
        second_model_started = threading.Event()

        def download(_app_dir, _resource_dir, stt_model, _precision, **_kwargs):
            if stt_model == "parakeet":
                started.set()
                self.assertTrue(release.wait(2))
            else:
                second_model_started.set()
            return {"vad": Path("vad.onnx")}

        with mock.patch.object(meki_audio_capture, "ensure_models", side_effect=download):
            controller.prepare_models()
            self.assertTrue(started.wait(2))
            controller.configure({"sourceLanguage": "zh", "sttModel": "cohere"})
            self.assertTrue(controller.health()["configurationPending"])
            release.set()
            self.assertTrue(second_model_started.wait(2))
            thread = controller.model_thread
            if thread is not None:
                thread.join(2)
        self.assertEqual(controller.state, "READY")
        self.assertEqual(controller.prepared_models_model, "cohere")
        self.assertFalse(controller.health()["configurationPending"])

    def test_cli_defaults_select_parakeet_int8(self) -> None:
        with mock.patch.object(sys, "argv", ["MekiAudioCapture"]):
            args = meki_audio_capture.parse_args()
        self.assertEqual(args.stt_model, "parakeet")
        self.assertEqual(args.precision, "int8")
        self.assertEqual(args.source_language, "ja")
        with mock.patch.object(sys, "argv", ["MekiAudioCapture", "--source-language", "en"]):
            args = meki_audio_capture.parse_args()
        self.assertEqual(args.stt_model, "cohere")

    def test_realtime_start_preparation_does_not_block_the_calling_thread(self) -> None:
        controller = self._controller()
        entered = threading.Event()
        release = threading.Event()

        def hold_start(*_args: object) -> None:
            entered.set()
            release.wait(timeout=2)

        with mock.patch.object(controller, "_start_recording", side_effect=hold_start):
            started = time.monotonic()
            controller.start(realtime_translation=True)
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 0.25)
            self.assertTrue(entered.wait(timeout=1))
            self.assertEqual(controller.state, "STARTING")
            start_thread = controller.start_thread
            self.assertIsNotNone(start_thread)
            release.set()
            assert start_thread is not None
            start_thread.join(timeout=1)
            self.assertFalse(start_thread.is_alive())

    def test_default_start_passes_a_disabled_realtime_flag_to_the_worker(self) -> None:
        controller = self._controller()
        entered = threading.Event()
        release = threading.Event()
        received: list[tuple[int, meki_audio_capture.CaptureOptions]] = []

        def hold_start(
            generation: int,
            session_options: meki_audio_capture.CaptureOptions,
        ) -> None:
            received.append((generation, session_options))
            entered.set()
            release.wait(timeout=2)

        with mock.patch.object(controller, "_start_recording", side_effect=hold_start):
            controller.start()
            self.assertTrue(entered.wait(timeout=1))
            start_thread = controller.start_thread
            self.assertIsNotNone(start_thread)
            release.set()
            assert start_thread is not None
            start_thread.join(timeout=1)

        self.assertEqual(len(received), 1)
        self.assertFalse(received[0][1].realtime_translation)

    def test_standard_start_unpacks_the_realtime_flag_before_using_it(self) -> None:
        controller = self._controller()
        controller._session_generation = 1
        controller.state = "STARTING"
        session_options = controller._configuration()

        with tempfile.TemporaryDirectory() as temporary:
            record_thread = mock.Mock()
            with (
                mock.patch.object(meki_audio_capture, "work_dir", return_value=Path(temporary)),
                mock.patch.object(
                    meki_audio_capture.shutil,
                    "disk_usage",
                    return_value=types.SimpleNamespace(
                        free=meki_audio_capture.MIN_RECORDING_FREE_BYTES
                    ),
                ),
                mock.patch.object(meki_audio_capture.threading, "Thread", return_value=record_thread),
            ):
                controller._start_recording(1, session_options)

        record_thread.start.assert_called_once_with()
        self.assertEqual(controller.state, "RECORDING")
        self.assertIn("컴퓨터 소리를 녹음", controller.status)

    def test_live_start_skips_batch_wav_workspace_and_disk_gate(self) -> None:
        controller = self._controller()
        controller._session_generation = 1
        controller.state = "STARTING"
        session_options = controller._configuration(realtime_translation=True)
        live_session = mock.Mock()
        record_thread = mock.Mock()

        with (
            mock.patch.object(
                controller,
                "_models_for_processing",
                return_value={"vad": Path("vad.onnx")},
            ),
            mock.patch.object(
                meki_audio_capture,
                "RealtimeTranslationSession",
                return_value=live_session,
            ),
            mock.patch.object(
                meki_audio_capture,
                "work_dir",
                side_effect=AssertionError("live mode must not allocate a batch workspace"),
            ) as work_dir,
            mock.patch.object(
                meki_audio_capture.shutil,
                "disk_usage",
                side_effect=AssertionError("live mode must not apply the batch disk gate"),
            ) as disk_usage,
            mock.patch.object(
                meki_audio_capture.threading,
                "Thread",
                return_value=record_thread,
            ) as new_thread,
        ):
            controller._start_recording(1, session_options)

        work_dir.assert_not_called()
        disk_usage.assert_not_called()
        live_session.start.assert_called_once_with()
        self.assertEqual(controller.session_work_dir, None)
        self.assertEqual(controller.wav_path, None)
        self.assertEqual(new_thread.call_args.kwargs["args"][2:], (None, None, live_session))
        record_thread.start.assert_called_once_with()

    def test_new_start_waits_for_an_aborted_live_session_to_exit(self) -> None:
        controller = self._controller()
        previous_session = mock.Mock()
        previous_session.has_active_workers.return_value = True
        controller.realtime_session = previous_session

        controller.start(realtime_translation=True)

        self.assertEqual(controller.state, "READY")
        self.assertIn("이전 실시간 번역 작업", controller.status)

    def test_record_stop_timeout_aborts_and_reaps_live_workers(self) -> None:
        controller = self._controller()
        controller._session_generation = 1
        controller.state = "STOPPING"
        record_thread = mock.Mock()
        record_thread.is_alive.return_value = True
        live_session = mock.Mock()
        session_options = controller._configuration(realtime_translation=True)
        with mock.patch.object(controller, "_reap_unresponsive_recording") as reaper:
            controller._finish_and_process(
                generation=1,
                record_thread=record_thread,
                wav_path=Path("capture.wav"),
                session_work_dir=Path("session"),
                session_id="stalled-live-session",
                session_options=session_options,
                realtime_session=live_session,
            )

        record_thread.join.assert_called_once_with(timeout=5)
        live_session.abort.assert_called_once_with()
        reaper.assert_called_once_with(1, record_thread, Path("session"), live_session)
        self.assertEqual(controller.state, "ERROR")

    def test_stop_during_live_drain_cancels_remaining_translations(self) -> None:
        controller = self._controller()
        controller._session_generation = 1
        controller.state = "PROCESSING"
        live_session = mock.Mock()
        controller.realtime_session = live_session

        controller.stop()

        live_session.abort.assert_called_once_with()
        self.assertEqual(controller.state, "CANCELLING")
        self.assertIn("취소", controller.status)


class ModelTestWavTests(unittest.TestCase):
    def test_model_sample_wav_is_downmixed_and_downsampled_to_16k(self) -> None:
        raw_samples = np.array([0, 32767, -32768, 3000, -3000, 6000], dtype="<i2")
        with tempfile.TemporaryDirectory() as temporary:
            wav_path = Path(temporary) / "sample.wav"
            with wave.open(str(wav_path), "wb") as output:
                output.setnchannels(1)
                output.setsampwidth(2)
                output.setframerate(48_000)
                output.writeframes(raw_samples.tobytes())
            samples = meki_audio_capture._load_model_test_wav(wav_path)

        expected = raw_samples.astype(np.float32).reshape(-1, 3).mean(axis=1) / 32768.0
        np.testing.assert_allclose(samples, expected)


class RealtimeTranslationSessionTests(unittest.TestCase):
    @staticmethod
    def _session(preset: str = "BALANCED") -> meki_audio_capture.RealtimeTranslationSession:
        return meki_audio_capture.RealtimeTranslationSession(
            {"vad": Path("vad.onnx")},
            "parakeet",
            "int8",
            preset,
            "http://script",
            "http://hytrans",
            "live-session",
            lambda _status: None,
        )

    @staticmethod
    def _segment(segment_id: int = 1) -> object:
        return meki_audio_capture.SpeechSegment(
            id=segment_id,
            start_time=0.0,
            end_time=0.032,
            duration=0.032,
            audio=np.zeros(512, dtype=np.float32),
            is_forced_cut=False,
            previous_overlap=0.0,
        )

    @staticmethod
    def _result(segment_id: int = 1) -> object:
        return meki_audio_capture.STTResult(
            segment_id=segment_id,
            start_time=0.0,
            end_time=0.032,
            duration=0.032,
            text="こんにちは",
            is_forced_cut=False,
            stt_latency=0.01,
        )

    def test_translation_queue_has_a_bounded_live_backlog(self) -> None:
        session = self._session()

        self.assertEqual(meki_audio_capture.REALTIME_TRANSLATION_QUEUE_MAX_SEGMENTS, 2048)
        for index in range(32):
            session._enqueue_translation(self._result(index + 1), f"entry-{index + 1}")

        self.assertEqual(session._translation_queue.qsize(), 32)
        self.assertEqual(session._translation_failures, 0)
        self.assertEqual(session._max_translation_backlog, 32)

    def test_finalized_live_vad_chunk_is_appended_then_translated_and_flushed(self) -> None:
        class FakeVad:
            def __init__(self) -> None:
                self.accepted_windows: list[np.ndarray] = []

            def probability(self, samples: np.ndarray) -> float:
                self.accepted_windows.append(np.array(samples, dtype=np.float32, copy=True))
                return 0.9 if len(self.accepted_windows) <= 4 else 0.0

        class FakeStream:
            def __init__(self) -> None:
                self.result = types.SimpleNamespace(text="")
                self.accepted: tuple[int, np.ndarray] | None = None

            def accept_waveform(self, sample_rate: int, samples: np.ndarray) -> None:
                self.accepted = (sample_rate, np.array(samples, copy=True))

        class FakeRecognizer:
            def __init__(self) -> None:
                self.streams: list[FakeStream] = []

            def create_stream(self) -> FakeStream:
                stream = FakeStream()
                self.streams.append(stream)
                return stream

            @staticmethod
            def decode_stream(stream: FakeStream) -> None:
                stream.result.text = "Hello"

        fake_vad = FakeVad()
        fake_recognizer = FakeRecognizer()
        deliveries: list[tuple[str, str, str]] = []
        statuses: list[str] = []
        realtime_options: list[tuple[bool, str]] = []
        append_seen = threading.Event()

        def append(script_url: str, result: object, *, entry_id: str | None = None) -> None:
            deliveries.append(("append", str(entry_id), result.text))
            append_seen.set()

        def translate(
            hytrans_url: str,
            text: str,
            timeout: float,
            *,
            realtime: bool = False,
            context_owner: str | None = None,
            source_language: str = "ja",
        ) -> str:
            realtime_options.append((realtime, source_language))
            deliveries.append(("translate", hytrans_url, text))
            return "안녕하세요"

        def set_translation(
            script_url: str,
            result: object,
            text: str,
            *,
            entry_id: str | None = None,
        ) -> None:
            deliveries.append(("translation", str(entry_id), text))

        session = meki_audio_capture.RealtimeTranslationSession(
            {"vad": Path("vad.onnx")},
            "cohere",
            "int8",
            "BALANCED",
            "http://script",
            "http://hytrans",
            "live-session",
            statuses.append,
            source_language="en",
        )
        # Four clear frames meet BALANCED's minimum speech. Its trailing
        # silence finalizes the utterance before recording is stopped.
        capture_frames = 28 * 512 * (
            audio_capture_core.CAPTURE_SAMPLE_RATE // audio_capture_core.INTERNAL_SAMPLE_RATE
        )
        with (
            mock.patch.object(
                meki_audio_capture,
                "SileroProbabilityModel",
                return_value=fake_vad,
            ) as create_vad,
            mock.patch.object(
                meki_audio_capture,
                "create_recognizer",
                return_value=fake_recognizer,
            ) as create_recognizer,
            mock.patch.object(meki_audio_capture, "append_script_text", side_effect=append),
            mock.patch.object(meki_audio_capture, "translate_text", side_effect=translate),
            mock.patch.object(meki_audio_capture, "set_script_translation", side_effect=set_translation),
        ):
            session.start()
            session.accept_capture_block(np.full((capture_frames, 2), 0.25, dtype=np.float32))
            self.assertTrue(append_seen.wait(timeout=2), "VAD-finalized speech was not published live")
            session.finish_input()
            summary = session.wait_for_completion()

        self.assertEqual(create_vad.call_args.args, (Path("vad.onnx"),))
        self.assertEqual(
            create_vad.call_args.kwargs,
            {"num_threads": meki_audio_capture.REALTIME_VAD_NUM_THREADS},
        )
        create_recognizer.assert_called_once_with(
            {"vad": Path("vad.onnx")},
            model_key="cohere",
            precision="int8",
            num_threads=meki_audio_capture.REALTIME_STT_NUM_THREADS,
            source_language="en",
        )
        self.assertEqual([len(window) for window in fake_vad.accepted_windows], [512] * 28)
        self.assertEqual(
            deliveries,
            [
                ("append", "live-session-1", "Hello"),
                ("translate", "http://hytrans", "Hello"),
                ("translation", "live-session-1", "안녕하세요"),
            ],
        )
        self.assertEqual(summary.recognized, 1)
        self.assertEqual(summary.translation_failures, 0)
        self.assertEqual(summary.delivery_failures, 0)
        self.assertFalse(session._stt_thread.is_alive())
        self.assertFalse(session._translation_thread.is_alive())
        self.assertEqual(realtime_options, [(True, "en")])
        self.assertTrue(any("번역 1개" in status for status in statuses))

    @staticmethod
    def _feed_probability_frames(session, probabilities):
        source = np.arange(len(probabilities) * 512, dtype=np.float32)
        session._vad = types.SimpleNamespace(probability=mock.Mock(side_effect=probabilities))
        session._vad_tracker = meki_audio_capture.VadBoundaryTracker(session._vad_settings)
        for start in range(0, len(source), 512):
            session._accept_vad_window(source[start : start + 512])
        return source

    def test_live_vad_keeps_distinct_chunks_when_padding_overlaps(self) -> None:
        session = self._session("FAST")
        source = self._feed_probability_frames(session, [0.9] * 8 + [0.0] * 7 + [0.9] * 8 + [0.0] * 7)
        session.finish_input()

        first = session._stt_queue.get_nowait()
        second = session._stt_queue.get_nowait()
        self.assertTrue(session._stt_queue.empty())
        self.assertLess(second.start_time, first.end_time)
        self.assertEqual(first.previous_overlap, 0)
        self.assertEqual(second.previous_overlap, 0)
        np.testing.assert_array_equal(first.audio, source[:7680])
        np.testing.assert_array_equal(second.audio, source[4096:15360])

    def test_live_vad_waits_for_preset_silence_before_finalizing(self) -> None:
        session = self._session()
        self._feed_probability_frames(session, [0.9] * 8 + [0.0] * 13)
        self.assertTrue(session._stt_queue.empty())
        session._vad.probability.side_effect = [0.0]
        session._accept_vad_window(np.zeros(512, dtype=np.float32))

        segment = session._stt_queue.get_nowait()
        self.assertTrue(session._stt_queue.empty())
        self.assertEqual(segment.start_time, 0)
        self.assertEqual(segment.end_time, 22 * 512 / 16000)

    def test_live_vad_applies_padding_and_forced_cut_overlap(self) -> None:
        session = self._session("FAST")
        source = self._feed_probability_frames(session, [0.9] * 188 + [0.0] * 7)
        session.finish_input()

        first = session._stt_queue.get_nowait()
        second = session._stt_queue.get_nowait()
        self.assertTrue(session._stt_queue.empty())
        self.assertEqual((first.start_time, first.end_time), (0.0, 6.0))
        self.assertEqual((second.start_time, second.end_time), (5.5, 6.24))
        self.assertTrue(first.is_forced_cut)
        self.assertTrue(second.is_forced_cut)
        self.assertEqual(second.previous_overlap, 0.5)
        np.testing.assert_array_equal(first.audio, source[:96000])
        np.testing.assert_array_equal(second.audio, source[88000:99840])

    def test_failed_translator_with_full_queue_cannot_deadlock_stt_shutdown(self) -> None:
        session = self._session()
        # Simulate a translator that already died after leaving its bounded
        # queue full.  The old terminal-item design blocked forever here.
        session._started = True
        session._translation_thread = threading.Thread(target=lambda: None, daemon=True)
        session._translation_thread.start()
        session._translation_thread.join(timeout=1)
        session._translation_queue = meki_audio_capture.queue.Queue(maxsize=1)
        session._translation_queue.put_nowait((self._result(), "entry-1"))
        session._stt_input_closed.set()
        session._stt_thread = threading.Thread(target=session._run_stt, daemon=True)

        with mock.patch.object(meki_audio_capture, "create_recognizer", return_value=object()):
            started = time.monotonic()
            session._stt_thread.start()
            summary = session.wait_for_completion()
            elapsed = time.monotonic() - started

        self.assertLess(elapsed, 1.0)
        self.assertFalse(session._stt_thread.is_alive())
        self.assertFalse(session._translation_thread.is_alive())
        self.assertEqual(summary.recognized, 0)

    def test_abort_after_decode_suppresses_late_script_publish(self) -> None:
        class FakeStream:
            def __init__(self) -> None:
                self.result = types.SimpleNamespace(text="")

            def accept_waveform(self, _sample_rate: int, _samples: np.ndarray) -> None:
                return

        decode_entered = threading.Event()
        release_decode = threading.Event()

        class FakeRecognizer:
            def create_stream(self) -> FakeStream:
                return FakeStream()

            @staticmethod
            def decode_stream(stream: FakeStream) -> None:
                decode_entered.set()
                release_decode.wait(timeout=2)
                stream.result.text = "こんにちは"

        session = self._session()
        session._started = True
        session._stt_thread = threading.Thread(target=session._run_stt, daemon=True)
        session._translation_thread = threading.Thread(target=session._run_translation, daemon=True)
        with (
            mock.patch.object(meki_audio_capture, "create_recognizer", return_value=FakeRecognizer()),
            mock.patch.object(meki_audio_capture, "append_script_text") as append_script_text,
            mock.patch.object(meki_audio_capture, "set_script_translation") as set_script_translation,
        ):
            session._translation_thread.start()
            session._stt_thread.start()
            session._stt_queue.put_nowait(self._segment())
            try:
                self.assertTrue(decode_entered.wait(timeout=1))
                session.abort()
                release_decode.set()
                session.wait_for_completion()
            finally:
                release_decode.set()
                session.abort()
                session.wait_for_completion()

        append_script_text.assert_not_called()
        set_script_translation.assert_not_called()

    def test_live_translation_has_no_pre_stop_aggregate_deadline(self) -> None:
        session = self._session()
        session._started = True
        session._translation_thread = threading.Thread(target=session._run_translation, daemon=True)
        translated = threading.Event()

        def translate(*_args: object, **_kwargs: object) -> str:
            translated.set()
            return "안녕하세요"

        with (
            mock.patch.object(meki_audio_capture, "translate_text", side_effect=translate) as translate_text,
            mock.patch.object(meki_audio_capture, "set_script_translation"),
        ):
            session._translation_thread.start()
            session._translation_queue.put_nowait((self._result(), "entry-1"))
            self.assertTrue(translated.wait(timeout=1))
            self.assertFalse(hasattr(session, "_translation_deadline"))
            session._translation_input_closed.set()
            session.wait_for_completion()

        translate_text.assert_called_once()

    def test_stopped_live_session_drains_after_long_recording(self) -> None:
        session = self._session()
        session._started = True
        # A former live session set this value during Stop and skipped every
        # remaining item after 30 minutes. The live path must now drain a
        # responsive translator instead.
        session._translation_deadline = time.monotonic() - 1
        delivered: list[str] = []

        def translate(*_args: object, **kwargs: object) -> str:
            self.assertTrue(kwargs.get("realtime"))
            return "안녕하세요"

        def set_translation(
            _script_url: str,
            _result: object,
            text: str,
            *,
            entry_id: str | None = None,
        ) -> None:
            delivered.append(f"{entry_id}:{text}")

        with (
            mock.patch.object(meki_audio_capture, "translate_text", side_effect=translate),
            mock.patch.object(
                meki_audio_capture,
                "set_script_translation",
                side_effect=set_translation,
            ),
        ):
            session._translation_queue.put_nowait((self._result(), "entry-1"))
            session._translation_input_closed.set()
            session._translation_thread.start()
            summary = session.wait_for_completion()

        self.assertEqual(delivered, ["entry-1:안녕하세요"])
        self.assertEqual(summary.translation_failures, 0)

    def test_repeated_translation_failures_skip_remaining_items_and_finish(self) -> None:
        session = self._session()
        session._started = True
        deliveries: list[tuple[str, str]] = []

        def set_translation(
            _script_url: str,
            _result: object,
            text: str,
            *,
            entry_id: str | None = None,
        ) -> None:
            deliveries.append((str(entry_id), text))

        with (
            mock.patch.object(
                meki_audio_capture,
                "translate_text",
                side_effect=RuntimeError("HYTrans unavailable"),
            ) as translate_text,
            mock.patch.object(
                meki_audio_capture,
                "set_script_translation",
                side_effect=set_translation,
            ),
        ):
            for index in range(3):
                session._translation_queue.put_nowait((self._result(index + 1), f"entry-{index + 1}"))
            session._translation_input_closed.set()
            session._translation_thread.start()
            summary = session.wait_for_completion()

        self.assertEqual(translate_text.call_count, 2)
        self.assertEqual(
            deliveries,
            [
                ("entry-1", "[번역 실패] HYTrans unavailable"),
                ("entry-2", "[번역 실패] HYTrans unavailable"),
                (
                    "entry-3",
                    "[번역 건너뜀] HYTrans가 연속으로 응답하지 않아 나머지 요청을 중단했습니다.",
                ),
            ],
        )
        self.assertEqual(summary.translation_failures, 3)
        self.assertFalse(session._translation_thread.is_alive())

    def test_live_finish_waits_for_session_without_entering_batch_pipeline(self) -> None:
        controller = CaptureControllerTests._controller()
        controller._session_generation = 1
        controller.state = "STOPPING"
        live_session = mock.Mock()
        live_session.wait_for_completion.return_value = meki_audio_capture.RealtimeTranslationSummary(
            recognized=2,
            delivery_failures=0,
            translation_failures=0,
            dropped_segments=0,
        )
        controller.realtime_session = live_session
        session_options = controller._configuration(realtime_translation=True)

        with tempfile.TemporaryDirectory() as temporary:
            session_dir = Path(temporary) / "session"
            session_dir.mkdir()
            with (
                mock.patch.object(
                    controller,
                    "_models_for_processing",
                    side_effect=AssertionError("live finish must not load batch models"),
                ) as models_for_processing,
                mock.patch.object(
                    meki_audio_capture,
                    "wav_to_mono_16k",
                    side_effect=AssertionError("live finish must not convert recorded WAV"),
                ) as wav_to_mono_16k,
                mock.patch.object(
                    meki_audio_capture,
                    "collect_subtitle_segments",
                    side_effect=AssertionError("live finish must not run batch VAD"),
                ) as collect_segments,
                mock.patch.object(
                    meki_audio_capture,
                    "create_recognizer",
                    side_effect=AssertionError("live finish must not create a batch recognizer"),
                ) as create_recognizer,
                mock.patch.object(
                    meki_audio_capture,
                    "recognize_segments",
                    side_effect=AssertionError("live finish must not run batch recognition"),
                ) as recognize_segments,
            ):
                controller._finish_and_process(
                    generation=1,
                    record_thread=None,
                    wav_path=session_dir / "capture.wav",
                    session_work_dir=session_dir,
                    session_id="live-session",
                    session_options=session_options,
                    realtime_session=live_session,
                )

        live_session.wait_for_completion.assert_called_once_with()
        for batch_mock in (
            models_for_processing,
            wav_to_mono_16k,
            collect_segments,
            create_recognizer,
            recognize_segments,
        ):
            batch_mock.assert_not_called()
        self.assertEqual(controller.state, "READY")
        self.assertIn("실시간으로 발화 2개", controller.status)
        self.assertIsNone(controller.realtime_session)


class RealtimeTranslationConfigTests(unittest.TestCase):
    def test_stop_thread_start_failure_restores_recoverable_state(self):
        controller = CaptureControllerTests._controller()
        controller.state = "RECORDING"
        controller.record_thread = mock.Mock()
        controller.realtime_session = mock.Mock()
        with (
            mock.patch.object(meki_audio_capture.threading.Thread, "start", side_effect=RuntimeError("no thread")),
            mock.patch.object(controller, "_reap_unresponsive_recording") as reaper,
        ):
            controller.stop()
        self.assertEqual(controller.state, "ERROR")
        self.assertIsNone(controller.process_thread)
        self.assertTrue(controller.stop_event.is_set())
        controller.realtime_session.abort.assert_called_once()
        reaper.assert_called_once()

    def test_nonobject_start_request_is_rejected_without_starting_capture(self):
        controller = types.SimpleNamespace(start=mock.Mock(), health=lambda: {"ok": True})
        server = meki_audio_capture.ThreadingHTTPServer(
            ("127.0.0.1", 0), meki_audio_capture.make_handler(controller),
        )
        server.daemon_threads = True
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=2)
        try:
            connection.request("POST", "/start", body=b"[]")
            response = connection.getresponse()
            self.assertEqual(response.status, 400)
            self.assertFalse(json.loads(response.read())["ok"])
            controller.start.assert_not_called()
        finally:
            connection.close()
            server.shutdown()
            server.server_close()
            worker.join(timeout=2)

    def test_config_endpoint_rejects_realtime_translation_setting(self) -> None:
        controller = CaptureControllerTests._controller()
        before = controller.health()
        server = meki_audio_capture.ThreadingHTTPServer(
            ("127.0.0.1", 0),
            meki_audio_capture.make_handler(controller),
        )
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        try:
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=2)
            connection.request(
                "POST",
                "/config",
                body=json.dumps({"realtimeTranslation": True}).encode("utf-8"),
                headers={"Content-Type": "application/json; charset=utf-8"},
            )
            response = connection.getresponse()
            payload = json.loads(response.read().decode("utf-8"))
            original_socket = connection.sock
            connection.request("GET", "/health")
            health_response = connection.getresponse()
            health_response.read()
            self.assertEqual(response.version, 11)
            self.assertIs(connection.sock, original_socket)
            self.assertEqual(health_response.status, 200)
            connection.close()
        finally:
            server.shutdown()
            server.server_close()
            server_thread.join(timeout=2)

        self.assertEqual(response.status, 409)
        self.assertFalse(payload["ok"])
        self.assertIn("MekiAudioCapture 창의 체크박스", payload["error"])
        self.assertEqual(controller.health(), before)

    def test_start_stop_request_bodies_do_not_corrupt_a_persistent_connection(self) -> None:
        controller = types.SimpleNamespace(
            start=mock.Mock(), stop=mock.Mock(), health=lambda: {"ok": True}
        )
        server = meki_audio_capture.ThreadingHTTPServer(
            ("127.0.0.1", 0), meki_audio_capture.make_handler(controller)
        )
        server.daemon_threads = True
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.start()
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=2)
        try:
            original_socket = None
            for path in ("/start", "/stop"):
                connection.request("POST", path, body=b"{}")
                response = connection.getresponse()
                self.assertEqual(json.loads(response.read()), {"ok": True})
                self.assertEqual(response.status, 200)
                self.assertEqual(response.version, 11)
                if original_socket is None:
                    original_socket = connection.sock
                self.assertIs(connection.sock, original_socket)
        finally:
            connection.close()
            server.shutdown()
            server.server_close()
            server_thread.join(timeout=2)

        controller.start.assert_called_once_with()
        controller.stop.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
