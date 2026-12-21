from __future__ import annotations

import io
import json
import queue
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PySide6.QtWidgets import QWidget
from mekicopy_theme import ensure_application

import mekicopy
import meki_subtitle_window as subtitle_ui
from meki_subtitle_pipeline import SubtitleCancelledError
from mekicopy_settings import AppSettings
from meki_subtitle_window import MekiSubtitleWindow


class SubtitleJobOrderingTests(unittest.TestCase):
    @staticmethod
    def _window() -> SimpleNamespace:
        return SimpleNamespace(
            _wait_for_hytrans_ready=mock.Mock(return_value="http://localhost:6996"),
            _translate=mock.Mock(return_value="한국어"),
            _emit_status=mock.Mock(),
            _emit_log=mock.Mock(),
            _cancel_event=threading.Event(),
            _events=queue.Queue(),
            _wakeup=mock.Mock(),
        )

    def test_local_model_readiness_precedes_any_video_processing(self) -> None:
        window = self._window()
        calls = mock.Mock()
        calls.attach_mock(window._wait_for_hytrans_ready, "ready")
        summary = object()
        with mock.patch.object(subtitle_ui, "process_video", return_value=summary) as process:
            calls.attach_mock(process, "process")
            MekiSubtitleWindow._run_job(
                window, Path("video.mp4"), Path("video.ko.srt"), "parakeet", "int8",
                translate_to_korean=True, wait_for_hytrans_before_stt=True,
            )
        self.assertEqual([call[0] for call in calls.mock_calls], ["ready", "process"])
        window._wait_for_hytrans_ready.assert_called_once_with(progress_ratio=0.0)
        self.assertTrue(process.call_args.kwargs["translate_to_korean"])
        self.assertEqual(window._events.get_nowait(), ("done", summary))

    def test_japanese_only_never_waits_for_or_calls_a_translator(self) -> None:
        window = self._window()
        summary = object()
        with mock.patch.object(subtitle_ui, "process_video", return_value=summary) as process:
            MekiSubtitleWindow._run_job(
                window, Path("video.mp4"), Path("video.ja.srt"), "parakeet", "int8",
                translate_to_korean=False, wait_for_hytrans_before_stt=True,
            )
        window._wait_for_hytrans_ready.assert_not_called()
        window._translate.assert_not_called()
        self.assertIsNone(process.call_args.kwargs["translate"])
        self.assertFalse(process.call_args.kwargs["translate_to_korean"])
        self.assertEqual(window._events.get_nowait(), ("done", summary))

    def test_cancel_during_model_loading_does_not_start_recognition(self) -> None:
        window = self._window()
        window._wait_for_hytrans_ready.side_effect = SubtitleCancelledError("취소됨")
        with mock.patch.object(subtitle_ui, "process_video") as process:
            MekiSubtitleWindow._run_job(
                window, Path("video.mp4"), Path("video.ko.srt"), "parakeet", "int8",
                wait_for_hytrans_before_stt=True,
            )
        process.assert_not_called()
        self.assertEqual(window._events.get_nowait(), ("cancelled", "취소됨"))

    def test_model_loading_timeout_does_not_start_recognition(self) -> None:
        window = self._window()
        window._wait_for_hytrans_ready.side_effect = TimeoutError("모델 준비 시간 초과")
        with mock.patch.object(subtitle_ui, "process_video") as process:
            MekiSubtitleWindow._run_job(
                window, Path("video.mp4"), Path("video.ko.srt"), "parakeet", "int8",
                wait_for_hytrans_before_stt=True,
            )
        process.assert_not_called()
        event = window._events.get_nowait()
        self.assertEqual(event[:2], ("error", "모델 준비 시간 초과"))

    def test_hardsub_job_waits_for_translation_then_uses_only_the_ocr_pipeline(self) -> None:
        window = self._window()
        summary = object()
        hardsub_options = {
            "ocr_engine": "ppocr_v6_small", "bottom_percent": 50,
            "source_language": "en", "translate_to_korean": True,
        }
        with (
            mock.patch.object(subtitle_ui, "process_hardsub_video", return_value=summary) as process,
            mock.patch.object(subtitle_ui, "process_video") as speech,
            mock.patch.object(subtitle_ui, "shared_stt_model_root") as shared_root,
        ):
            MekiSubtitleWindow._run_job(
                window, Path("video.mp4"), Path("video.ko.srt"), "", "int8",
                translate_to_korean=True, wait_for_hytrans_before_stt=True,
                hardsub_options=hardsub_options,
            )
        window._wait_for_hytrans_ready.assert_called_once_with(progress_ratio=0.0)
        speech.assert_not_called()
        shared_root.assert_not_called()
        kwargs = process.call_args.kwargs
        self.assertEqual(kwargs["ocr_engine"], "ppocr_v6_small")
        self.assertEqual(kwargs["bottom_percent"], 50)
        self.assertEqual(kwargs["source_language"], "en")
        self.assertTrue(kwargs["translate_to_korean"])
        self.assertIsNotNone(kwargs["translate"])
        window._translate.assert_not_called()
        self.assertEqual(window._events.get_nowait(), ("done", summary))

    def test_hardsub_job_can_inject_its_own_translation_choice(self) -> None:
        window = self._window()
        options = {
            "ocr_engine": "meikiocr", "bottom_percent": 15,
            "source_language": "ja", "translate_to_korean": False,
        }
        with (
            mock.patch.object(subtitle_ui, "process_hardsub_video", return_value=object()) as process,
            mock.patch.object(subtitle_ui, "process_video") as speech,
        ):
            MekiSubtitleWindow._run_job(
                window, Path("video.mp4"), Path("video.ja.srt"), "", "int8",
                translate_to_korean=True, wait_for_hytrans_before_stt=True,
                hardsub_options=options,
            )
        window._wait_for_hytrans_ready.assert_not_called()
        window._translate.assert_not_called()
        speech.assert_not_called()
        self.assertIsNone(process.call_args.kwargs["translate"])
        self.assertFalse(process.call_args.kwargs["translate_to_korean"])
        self.assertIs(process.call_args.kwargs["log"], window._emit_log)
        self.assertIs(process.call_args.kwargs["status"], window._emit_status)

    def test_hardsub_job_cancelled_while_waiting_for_model_is_not_started(self) -> None:
        window = self._window()
        window._wait_for_hytrans_ready.side_effect = SubtitleCancelledError("취소됨")
        options = {
            "ocr_engine": "meikiocr", "bottom_percent": 15,
            "source_language": "ja", "translate_to_korean": True,
        }
        with mock.patch.object(subtitle_ui, "process_hardsub_video") as process:
            MekiSubtitleWindow._run_job(
                window, Path("video.mp4"), Path("video.ko.srt"), "", "int8",
                wait_for_hytrans_before_stt=True, hardsub_options=options,
            )
        process.assert_not_called()
        self.assertEqual(window._events.get_nowait(), ("cancelled", "취소됨"))


class SubtitleReadinessTests(unittest.TestCase):
    @staticmethod
    def _window() -> SimpleNamespace:
        cancel_event = mock.Mock()
        cancel_event.is_set.return_value = False
        return SimpleNamespace(
            _hytrans_url=lambda: "http://localhost:6996/",
            _HYTRANS_READY_TIMEOUT_SECONDS=600,
            _cancel_event=cancel_event,
            _emit_status=mock.Mock(),
        )

    def test_local_ready_requires_connected_and_fully_loaded_worker(self) -> None:
        window = self._window()
        payloads = (
            {"backend": "local", "state": "LOADING", "ready": False, "workerConnected": True},
            {"backend": "local", "state": "READY", "ready": True, "workerConnected": False},
            {"backend": "local", "state": "READY", "ready": True, "workerConnected": True},
        )
        responses = [io.BytesIO(json.dumps(payload).encode()) for payload in payloads]
        with mock.patch.object(subtitle_ui, "urlopen", side_effect=responses) as request:
            result = MekiSubtitleWindow._wait_for_hytrans_ready(window, progress_ratio=0.0)
        self.assertEqual(result, "http://localhost:6996")
        self.assertEqual(request.call_count, 3)
        self.assertEqual(window._cancel_event.wait.call_count, 2)
        self.assertTrue(window._emit_status.call_args_list)
        self.assertTrue(all(call.args[0] == 0.0 for call in window._emit_status.call_args_list))

    def test_cancelling_readiness_wait_does_not_contact_hytrans(self) -> None:
        window = self._window()
        window._cancel_event.is_set.return_value = True
        with mock.patch.object(subtitle_ui, "urlopen") as request:
            with self.assertRaises(SubtitleCancelledError):
                MekiSubtitleWindow._wait_for_hytrans_ready(window, progress_ratio=0.0)
        request.assert_not_called()

    def test_native_backend_readiness_does_not_require_browser_worker(self) -> None:
        window = self._window()
        response = io.BytesIO(json.dumps({
            "backend": "hdtrans", "state": "READY", "ready": True, "workerConnected": False,
        }).encode())
        with mock.patch.object(subtitle_ui, "urlopen", return_value=response):
            self.assertEqual(
                MekiSubtitleWindow._wait_for_hytrans_ready(window), "http://localhost:6996"
            )
        window._cancel_event.wait.assert_not_called()


class SubtitleOptionsUiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.application = ensure_application()
        self.root = QWidget()
        self.addCleanup(self.root.deleteLater)
        self.start_hytrans = mock.Mock(return_value=True)
        self.settings = SimpleNamespace(
            audio_stt_precision="int8", audio_stt_model="parakeet",
            audio_chunk_preset="LONG",
            hytrans_backend="local", hytrans_model_id="mt1.5",
        )
        self.window = MekiSubtitleWindow(
            self.root, settings=self.settings,
            hytrans_url=lambda: "http://localhost:6996", start_hytrans=self.start_hytrans,
        )
        self.addCleanup(self.window.deleteLater)

    def _start(self, *, japanese_only: bool, backend: str = "local"):
        self.settings.hytrans_backend = backend
        self.window.skip_translation_check.setChecked(japanese_only)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "video.mp4"
            source.touch()
            self.window.input_entry.setText(str(source))
            self.window.output_entry.setText(str(root / ("video.ja.srt" if japanese_only else "video.ko.srt")))
            with mock.patch.object(subtitle_ui.threading, "Thread") as thread:
                thread.return_value.is_alive.return_value = False
                self.window._start()
            self.assertEqual(thread.call_count, 1)
            thread.return_value.start.assert_called_once_with()
            self.assertEqual(thread.call_args.kwargs["kwargs"]["vad_preset"],
                             self.window.vad_preset_combo.currentText())
            return thread.call_args.kwargs["args"]

    def test_video_preset_is_independent_of_recording_settings(self) -> None:
        combo = self.window.vad_preset_combo
        self.assertEqual([combo.itemText(i) for i in range(combo.count())], ["FAST", "BALANCED", "LONG"])
        self.assertEqual(combo.currentText(), "FAST")
        combo.setCurrentText("BALANCED")
        self.window.refresh_settings(self.settings)
        self.assertEqual(combo.currentText(), "BALANCED")
        self._start(japanese_only=True)
        self.assertFalse(combo.isEnabled())
        self.assertEqual(self.settings.audio_chunk_preset, "LONG")

    def test_japanese_only_start_skips_hytrans_launch(self) -> None:
        args = self._start(japanese_only=True)
        self.start_hytrans.assert_not_called()
        self.assertEqual(args[4:], (False, False))

    def test_korean_local_start_waits_for_model_before_recognition(self) -> None:
        args = self._start(japanese_only=False)
        self.start_hytrans.assert_called_once_with()
        self.assertEqual(args[4:], (True, True))

    def test_korean_api_start_keeps_readiness_at_translation_stage(self) -> None:
        args = self._start(japanese_only=False, backend="groq")
        self.start_hytrans.assert_called_once_with()
        self.assertEqual(args[4:], (True, False))

    def test_hardsub_window_is_separate_from_speech_mode(self) -> None:
        from mekicopy_settings import AppSettings
        settings = AppSettings(ocr_engine="ppocr_v6_small", source_language="en", hardsub_bottom_percent=50)
        window = MekiSubtitleWindow(
            self.root, settings=settings,
            hytrans_url=lambda: "http://localhost:6996", start_hytrans=self.start_hytrans,
            hardsub=True,
        )
        self.addCleanup(window.deleteLater)
        self.assertIn("하드서브", window.windowTitle())
        self.assertNotIn("하드서브", self.window.windowTitle())
        self.assertFalse(window.stt_model_combo.isVisible())
        self.assertFalse(window.vad_preset_combo.isVisible())
        self.assertTrue(window.hardsub_info_label.isVisibleTo(window))
        self.assertIn("PP-OCRv6 small", window.hardsub_info_label.text())
        self.assertIn("영어", window.hardsub_info_label.text())
        self.assertIn("0.5초 간격", window.hardsub_info_label.text())
        self.assertNotIn("하단", window.hardsub_info_label.text())
        self.assertTrue(window.hardsub_bottom_percent.isVisibleTo(window))
        self.assertTrue(window.hardsub_bottom_percent_label.isVisibleTo(window))
        self.assertEqual(window.hardsub_bottom_percent_label.text(), "하단 인식 범위 (%)")
        self.assertEqual(window.hardsub_bottom_percent.minimum(), 1)
        self.assertEqual(window.hardsub_bottom_percent.maximum(), 100)
        self.assertEqual(window.hardsub_bottom_percent.value(), 50)
        self.assertFalse(window.hardsub_bottom_percent.keyboardTracking())
        self.assertEqual(window.hardsub_bottom_percent.accessibleName(), "하단 인식 범위 (%)")
        self.assertEqual(window.hardsub_bottom_percent_label.buddy(), window.hardsub_bottom_percent)
        self.assertIn("50%는 화면 아래쪽 절반", window.hardsub_bottom_percent.toolTip())
        self.assertFalse(self.window.hardsub_bottom_percent.isVisibleTo(self.window))
        self.assertFalse(self.window.hardsub_bottom_percent_label.isVisibleTo(self.window))
        self.assertTrue(window.start_button.isEnabled())
        window.show()
        self.assertTrue(window.hardsub_info_label.isVisible())
        self.assertTrue(window.hardsub_bottom_percent.isVisible())
        self.assertTrue(window.hardsub_bottom_percent_label.isVisible())
        self.assertFalse(window.stt_model_combo.isVisible())

    def test_hardsub_window_disables_start_for_windows_ocr_and_unsupported_language(self) -> None:
        from mekicopy_settings import AppSettings
        settings = AppSettings(ocr_engine="windows", source_language="ja")
        window = MekiSubtitleWindow(
            self.root, settings=settings,
            hytrans_url=lambda: "http://localhost:6996", start_hytrans=self.start_hytrans,
            hardsub=True,
        )
        self.addCleanup(window.deleteLater)
        self.assertFalse(window.start_button.isEnabled())
        self.assertIn("하드서브 자막은 MeikiOCR 또는 PP-OCR을 선택해 주세요.", window.hardsub_info_label.text())
        window.refresh_settings(AppSettings(ocr_engine="meikiocr", source_language="en"))
        self.assertFalse(window.start_button.isEnabled())
        self.assertIn("MeikiOCR에서는 영어 하드서브 자막을 인식할 수 없습니다", window.hardsub_info_label.text())
        window.refresh_settings(AppSettings(ocr_engine="ppocr_v6_medium", source_language="zh"))
        self.assertTrue(window.start_button.isEnabled())
        self.assertIn("PP-OCRv6 medium", window.hardsub_info_label.text())
        self.assertIn("0.5초 간격", window.hardsub_info_label.text())
        self.assertNotIn("하단", window.hardsub_info_label.text())

    def test_hardsub_range_widget_bounds_saved_values_and_sync_without_signals(self) -> None:
        from mekicopy_settings import AppSettings
        settings = AppSettings(ocr_engine="meikiocr", hardsub_bottom_percent=15)
        window = MekiSubtitleWindow(
            self.root, settings=settings,
            hytrans_url=lambda: "http://localhost:6996", start_hytrans=self.start_hytrans,
            hardsub=True,
        )
        self.addCleanup(window.deleteLater)
        self.assertEqual(window.hardsub_bottom_percent.value(), 15)
        window.hardsub_bottom_percent.setValue(1)
        self.assertEqual(window.hardsub_bottom_percent.value(), 1)
        window.hardsub_bottom_percent.setValue(100)
        self.assertEqual(window.hardsub_bottom_percent.value(), 100)
        # Out-of-range requests are constrained by QSpinBox itself.
        window.hardsub_bottom_percent.setValue(0)
        self.assertEqual(window.hardsub_bottom_percent.value(), 1)
        window.hardsub_bottom_percent.setValue(101)
        self.assertEqual(window.hardsub_bottom_percent.value(), 100)
        # A stored value is normalized when reflected and a blocked sync must
        # not look like a user-edit signal to the owner window.
        events: list[int] = []
        window.hardsub_bottom_percent.valueChanged.connect(events.append)
        window.refresh_settings(AppSettings(ocr_engine="meikiocr", hardsub_bottom_percent=77))
        self.assertEqual(window.hardsub_bottom_percent.value(), 77)
        self.assertEqual(events, [])
        window.refresh_settings(AppSettings(ocr_engine="meikiocr", hardsub_bottom_percent=-5))
        self.assertEqual(window.hardsub_bottom_percent.value(), 1)
        window.refresh_settings(AppSettings(ocr_engine="meikiocr", hardsub_bottom_percent=250))
        self.assertEqual(window.hardsub_bottom_percent.value(), 100)
        window.refresh_settings(AppSettings(ocr_engine="meikiocr", hardsub_bottom_percent="bad"))
        self.assertEqual(window.hardsub_bottom_percent.value(), 15)
        self.assertEqual(events, [])
        # A running job keeps its widget and settings sync out of the job.
        window.hardsub_bottom_percent.setValue(60)
        events.clear()
        window._worker = mock.Mock(is_alive=mock.Mock(return_value=True))
        window.refresh_settings(AppSettings(ocr_engine="meikiocr", hardsub_bottom_percent=25))
        self.assertEqual(window.hardsub_bottom_percent.value(), 60)
        self.assertEqual(events, [])
        window._worker = None
        window._set_running(False)
        self.assertEqual(window.hardsub_bottom_percent.value(), 25)
        self.assertEqual(events, [])

    def test_hardsub_start_blocks_invalid_engine_before_hytrans_and_snapshots_options(self) -> None:
        from mekicopy_settings import AppSettings
        settings = AppSettings(
            ocr_engine="ppocr_v6_small", source_language="en",
            hardsub_bottom_percent=50, hardsub_skip_translation=True,
        )
        window = MekiSubtitleWindow(
            self.root, settings=settings,
            hytrans_url=lambda: "http://localhost:6996", start_hytrans=self.start_hytrans,
            hardsub=True,
        )
        self.addCleanup(window.deleteLater)
        self.assertTrue(window.skip_translation_check.isChecked())
        self.assertEqual(window.hardsub_bottom_percent.value(), 50)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "video.mp4"
            source.touch()
            window.input_entry.setText(str(source))
            window.output_entry.setText(str(root / "video.ko.srt"))
            window._set_default_output()
            self.assertIn("video.en.srt", window.output_entry.text())
            window.skip_translation_check.setChecked(False)
            self.assertIn("video.ko.srt", window.output_entry.text())
            # Type a value without committing it: _start must commit the
            # pending editor text instead of using the previously saved 50.
            window.hardsub_bottom_percent.lineEdit().setText("35")
            self.assertEqual(window.hardsub_bottom_percent.value(), 50)
            with mock.patch.object(subtitle_ui.threading, "Thread") as thread:
                thread.return_value.is_alive.return_value = False
                window._start()
            thread.return_value.start.assert_called_once_with()
            args = thread.call_args.kwargs["args"]
            self.assertEqual(args[4:], (True, False))
            options = thread.call_args.kwargs["kwargs"]["hardsub_options"]
            self.assertEqual(options, {
                "ocr_engine": "ppocr_v6_small", "bottom_percent": 35,
                "source_language": "en", "translate_to_korean": True,
            })
            self.assertEqual(thread.call_args.kwargs["kwargs"]["source_language"], "en")
            self.assertNotIn("vad_preset", thread.call_args.kwargs["kwargs"])
            self.assertEqual(window.hardsub_bottom_percent.value(), 35)
            self.assertFalse(window.hardsub_bottom_percent.isEnabled())
            self.assertEqual(settings.hardsub_bottom_percent, 50)
            settings.hardsub_bottom_percent = 100
            settings.ocr_engine = "windows"
            self.assertEqual(options["bottom_percent"], 35)
            self.assertEqual(options["ocr_engine"], "ppocr_v6_small")
            # While a job is running, saved-setting changes must not alter the
            # snapshot or the disabled widget.
            window._worker = mock.Mock(is_alive=mock.Mock(return_value=True))
            window.refresh_settings(settings)
            self.assertEqual(window.hardsub_bottom_percent.value(), 35)
            self.assertFalse(window.hardsub_bottom_percent.isEnabled())
            window._worker = None
            window._set_running(False)
            self.assertEqual(window.hardsub_bottom_percent.value(), 100)
            self.assertTrue(window.hardsub_bottom_percent.isEnabled())

            settings.ocr_engine = "windows"
            window.refresh_settings(settings)
            self.assertFalse(window.start_button.isEnabled())
            with mock.patch.object(subtitle_ui.messagebox, "showerror") as showerror:
                window._start()
            showerror.assert_called_once()
            self.assertIn("MeikiOCR 또는 PP-OCR", showerror.call_args.args[1])
            self.assertEqual(thread.call_count, 1)
            settings.ocr_engine = "meikiocr"
            settings.source_language = "en"
            window.refresh_settings(settings)
            with mock.patch.object(subtitle_ui.messagebox, "showerror") as showerror:
                window._start()
            showerror.assert_called_once()
            self.assertEqual(thread.call_count, 1)

    def test_hardsub_source_only_start_never_launches_hytrans(self) -> None:
        from mekicopy_settings import AppSettings
        settings = AppSettings(
            ocr_engine="meikiocr", source_language="ja",
            hardsub_bottom_percent=15, hardsub_skip_translation=True,
        )
        window = MekiSubtitleWindow(
            self.root, settings=settings,
            hytrans_url=lambda: "http://localhost:6996", start_hytrans=self.start_hytrans,
            hardsub=True,
        )
        self.addCleanup(window.deleteLater)
        self.assertTrue(window.skip_translation_check.isChecked())
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "video.mp4"
            source.touch()
            window.input_entry.setText(str(source))
            window.output_entry.setText(str(root / "video.ko.srt"))
            window.hardsub_bottom_percent.setValue(65)
            with mock.patch.object(subtitle_ui.threading, "Thread") as thread:
                thread.return_value.is_alive.return_value = False
                window._start()
            self.start_hytrans.assert_not_called()
            args = thread.call_args.kwargs["args"]
            self.assertEqual(args[4:], (False, False))
            options = thread.call_args.kwargs["kwargs"]["hardsub_options"]
            self.assertFalse(options["translate_to_korean"])
            self.assertEqual(options["bottom_percent"], 65)
            self.assertEqual(settings.hardsub_bottom_percent, 15)

    def test_hardsub_default_applies_only_to_new_or_refreshed_idle_window(self) -> None:
        from mekicopy_settings import AppSettings
        settings = AppSettings(ocr_engine="meikiocr", hardsub_bottom_percent=15, hardsub_skip_translation=False)
        window = MekiSubtitleWindow(
            self.root, settings=settings,
            hytrans_url=lambda: "http://localhost:6996", start_hytrans=self.start_hytrans,
            hardsub=True,
        )
        self.addCleanup(window.deleteLater)
        self.assertFalse(window.skip_translation_check.isChecked())
        window.skip_translation_check.setChecked(True)
        events: list[int] = []
        window.hardsub_bottom_percent.valueChanged.connect(events.append)
        refreshed = AppSettings(ocr_engine="meikiocr", hardsub_bottom_percent=50, hardsub_skip_translation=False)
        window.refresh_settings(refreshed)
        self.assertTrue(window.skip_translation_check.isChecked())
        self.assertEqual(window.hardsub_bottom_percent.value(), 50)
        self.assertEqual(events, [])
        changed_default = AppSettings(ocr_engine="meikiocr", hardsub_bottom_percent=50, hardsub_skip_translation=True)
        window.refresh_settings(changed_default)
        self.assertTrue(window.skip_translation_check.isChecked())
        window.skip_translation_check.setChecked(False)
        window.refresh_settings(changed_default)
        self.assertFalse(window.skip_translation_check.isChecked())
        changing_only_percent = AppSettings(ocr_engine="meikiocr", hardsub_bottom_percent=70, hardsub_skip_translation=True)
        window.refresh_settings(changing_only_percent)
        self.assertFalse(window.skip_translation_check.isChecked())
        self.assertEqual(window.hardsub_bottom_percent.value(), 70)
        self.assertEqual(events, [])
        window._worker = mock.Mock(is_alive=mock.Mock(return_value=True))
        window._pending_hardsub_skip_default = True
        captured: list[bool] = []
        with mock.patch.object(window.skip_translation_check, "setChecked", side_effect=lambda value: captured.append(value)):
            window.refresh_settings(AppSettings(ocr_engine="meikiocr", hardsub_bottom_percent=15, hardsub_skip_translation=False))
            self.assertEqual(captured, [])
            window._worker = None
            window._apply_pending_hardsub_default()
        self.assertEqual(captured, [False])
        self.assertFalse(window.skip_translation_check.isChecked())

        # A default changed during the job and then reverted before completion
        # must not leave a stale pending value or alter the job's own choice.
        window._worker = mock.Mock(is_alive=mock.Mock(return_value=True))
        window._known_hardsub_skip_default = False
        window.skip_translation_check.setChecked(True)  # this job's own choice
        captured.clear()
        with mock.patch.object(window.skip_translation_check, "setChecked", side_effect=lambda value: captured.append(value)):
            window.refresh_settings(AppSettings(ocr_engine="meikiocr", hardsub_skip_translation=True))
            self.assertTrue(window.skip_translation_check.isChecked())
            window.refresh_settings(AppSettings(ocr_engine="meikiocr", hardsub_skip_translation=False))
            self.assertIsNone(window._pending_hardsub_skip_default)
            window._worker = None
            window._apply_pending_hardsub_default()
        self.assertEqual(captured, [])
        self.assertTrue(window.skip_translation_check.isChecked())

    def test_translation_option_updates_output_language_and_action(self) -> None:
        self.assertFalse(self.window.skip_translation_check.isChecked())
        self.window.output_entry.setText("video.ko.srt")
        self.window.skip_translation_check.setChecked(True)
        self.assertEqual(self.window.output_entry.text(), "video.ja.srt")
        self.assertIn("일본어", self.window.start_button.text())
        self.assertEqual(self.window.translation_model_label.text(), "일본어 SRT만 생성")
        self.window.skip_translation_check.setChecked(False)
        self.assertEqual(self.window.output_entry.text(), "video.ko.srt")
        self.assertIn("한국어", self.window.start_button.text())


class SubtitleWindowOwnershipTests(unittest.TestCase):
    @staticmethod
    def _make_window(_parent, **kwargs):
        percent_changed = mock.MagicMock()
        percent_widget = SimpleNamespace(
            valueChanged=SimpleNamespace(connect=percent_changed),
        )
        window = SimpleNamespace(
            _hardsub=bool(kwargs.get("hardsub", False)),
            is_running=False,
            show=mock.Mock(),
            hardsub_bottom_percent=percent_widget,
        )

        def close() -> None:
            callback = kwargs.get("on_destroy")
            if callback is not None:
                callback()

        window.close = close
        return window

    @staticmethod
    def _owner(window):
        return SimpleNamespace(
            subtitle_window=window,
            settings=AppSettings(),
            _hytrans_base_url=lambda: "http://localhost:6996",
            _on_start_hytrans=mock.Mock(return_value=True),
            _on_hardsub_bottom_percent_changed=mock.Mock(),
            _bring_forward=mock.Mock(),
        )

    def _open(self, owner, *, hardsub: bool):
        with (
            mock.patch.object(mekicopy, "MekiSubtitleWindow", side_effect=self._make_window) as window_cls,
            mock.patch.object(mekicopy, "_set_window_icon"),
        ):
            mekicopy.MainWindow._open_subtitle_window(owner, hardsub=hardsub)
        return window_cls

    def test_same_mode_brings_the_existing_window_forward(self) -> None:
        existing = SimpleNamespace(_hardsub=True, is_running=False, close=mock.Mock())
        owner = self._owner(existing)
        window_cls = self._open(owner, hardsub=True)
        window_cls.assert_not_called()
        owner._bring_forward.assert_called_once_with(existing)
        existing.close.assert_not_called()

    def test_switching_idle_modes_closes_the_old_window_and_opens_new(self) -> None:
        existing = SimpleNamespace(_hardsub=False, is_running=False, close=mock.Mock())
        owner = self._owner(existing)
        window_cls = self._open(owner, hardsub=True)
        existing.close.assert_called_once_with()
        window_cls.assert_called_once()
        self.assertTrue(window_cls.call_args.kwargs["hardsub"])
        created = owner.subtitle_window
        self.assertTrue(created._hardsub)
        created.show.assert_called_once_with()

        existing_hardsub = SimpleNamespace(_hardsub=True, is_running=False, close=mock.Mock())
        owner = self._owner(existing_hardsub)
        window_cls = self._open(owner, hardsub=False)
        existing_hardsub.close.assert_called_once_with()
        self.assertFalse(window_cls.call_args.kwargs["hardsub"])

    def test_range_signal_is_connected_only_for_newly_created_hardsub_window(self) -> None:
        owner = self._owner(None)
        self._open(owner, hardsub=True)
        created_hardsub = owner.subtitle_window
        created_hardsub.hardsub_bottom_percent.valueChanged.connect.assert_called_once_with(
            owner._on_hardsub_bottom_percent_changed
        )
        self._open(owner, hardsub=True)
        created_hardsub.hardsub_bottom_percent.valueChanged.connect.assert_called_once()

        owner = self._owner(None)
        self._open(owner, hardsub=False)
        created_speech = owner.subtitle_window
        created_speech.hardsub_bottom_percent.valueChanged.connect.assert_not_called()

    def test_running_other_mode_is_forwarded_without_new_window_or_close(self) -> None:
        existing = SimpleNamespace(_hardsub=False, is_running=True, close=mock.Mock())
        owner = self._owner(existing)
        with (
            mock.patch.object(mekicopy, "MekiSubtitleWindow") as window_cls,
            mock.patch.object(mekicopy.messagebox, "showinfo") as showinfo,
        ):
            mekicopy.MainWindow._open_subtitle_window(owner, hardsub=True)
        window_cls.assert_not_called()
        existing.close.assert_not_called()
        owner._bring_forward.assert_called_once_with(existing)
        showinfo.assert_called_once()
        self.assertIs(owner.subtitle_window, existing)


class HardsubRangeOwnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.application = ensure_application()
        self.root = QWidget()
        self.addCleanup(self.root.deleteLater)
        self.start_hytrans = mock.Mock(return_value=True)
        self.settings = AppSettings(ocr_engine="ppocr_v6_small", source_language="en", hardsub_bottom_percent=15)
        self.window = MekiSubtitleWindow(
            self.root, settings=self.settings,
            hytrans_url=lambda: "http://localhost:6996", start_hytrans=self.start_hytrans,
            hardsub=True,
        )
        self.addCleanup(self.window.deleteLater)

    @staticmethod
    def _owner(settings):
        owner = SimpleNamespace(
            settings=settings,
            _refresh_hardsub_ui=mock.Mock(),
        )
        owner._hardsub_available = lambda value: mekicopy.MainWindow._hardsub_available(owner, value)
        return owner

    def test_value_change_updates_shared_settings_and_main_status(self) -> None:
        owner = self._owner(self.settings)
        self.window.hardsub_bottom_percent.valueChanged.connect(
            lambda value: mekicopy.MainWindow._on_hardsub_bottom_percent_changed(owner, value)
        )
        self.window.hardsub_bottom_percent.setValue(50)
        self.assertEqual(self.settings.hardsub_bottom_percent, 50)
        owner._refresh_hardsub_ui.assert_called_once_with()
        status = mekicopy.MainWindow._hardsub_status_text(owner, self.settings)
        self.assertIn("하단 50%", status)

    def test_same_or_out_of_range_values_are_normalized_and_debounced(self) -> None:
        owner = self._owner(self.settings)
        handler = lambda value: mekicopy.MainWindow._on_hardsub_bottom_percent_changed(owner, value)
        mekicopy.MainWindow._on_hardsub_bottom_percent_changed(owner, 15)
        owner._refresh_hardsub_ui.assert_not_called()
        mekicopy.MainWindow._on_hardsub_bottom_percent_changed(owner, 150)
        mekicopy.MainWindow._on_hardsub_bottom_percent_changed(owner, 100)
        self.assertEqual(self.settings.hardsub_bottom_percent, 100)
        owner._refresh_hardsub_ui.assert_called_once()
        self.window.hardsub_bottom_percent.setValue(1)
        self.window.hardsub_bottom_percent.valueChanged.connect(handler)
        # A blocked settings refresh must not write back through the handler.
        # apply_settings swaps the owner's settings object before refreshing.
        owner._refresh_hardsub_ui.reset_mock()
        replacement = AppSettings(
            ocr_engine="ppocr_v6_small", source_language="en", hardsub_bottom_percent=30,
        )
        owner.settings = replacement
        self.window.refresh_settings(replacement)
        self.assertEqual(self.window.hardsub_bottom_percent.value(), 30)
        self.assertEqual(replacement.hardsub_bottom_percent, 30)
        owner._refresh_hardsub_ui.assert_not_called()
        # Subsequent edits follow the new settings object.
        self.window.hardsub_bottom_percent.setValue(45)
        self.assertEqual(owner.settings.hardsub_bottom_percent, 45)
        self.assertEqual(self.settings.hardsub_bottom_percent, 100)
        owner._refresh_hardsub_ui.assert_called_once_with()

    def test_reopening_hardsub_tool_keeps_tool_changed_range(self) -> None:
        self.window.hardsub_bottom_percent.setValue(80)
        owner = self._owner(self.settings)
        mekicopy.MainWindow._on_hardsub_bottom_percent_changed(owner, 80)
        reopened = MekiSubtitleWindow(
            self.root, settings=self.settings,
            hytrans_url=lambda: "http://localhost:6996", start_hytrans=self.start_hytrans,
            hardsub=True,
        )
        self.addCleanup(reopened.deleteLater)
        self.assertEqual(reopened.hardsub_bottom_percent.value(), 80)
        speech = MekiSubtitleWindow(
            self.root, settings=self.settings,
            hytrans_url=lambda: "http://localhost:6996", start_hytrans=self.start_hytrans,
        )
        self.addCleanup(speech.deleteLater)
        self.assertFalse(speech.hardsub_bottom_percent.isVisibleTo(speech))
        self.assertIn("하단 80%", mekicopy.MainWindow._hardsub_status_text(owner, self.settings))


if __name__ == "__main__":
    unittest.main()
