from __future__ import annotations

import unittest
from unittest import mock

from mekicopy_screen_preview import ScreenRegionFilter
from mekicopy_screen_regions import PixelRect
from mekicopy_screen_target import TARGET_ACTIVE, ScreenTarget
from mekicopy_screen_workflow import (
    WINDOWS_OCR_MESSAGE,
    ScreenWorkflowController,
)
from mekicopy_settings import AppSettings


def _target(key, label="target"):
    return ScreenTarget(kind="monitor", key=key, label=label)


class ScreenWorkflowControllerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from mekicopy_theme import ensure_application
        ensure_application()

    def _controller(self, settings=None):
        current = settings or AppSettings(ocr_engine="meikiocr")
        workflow = ScreenWorkflowController(
            None, task_runner=mock.Mock(), capture_manager=mock.Mock(),
            settings_provider=lambda: current,
            api_fingerprint_provider=lambda: "fp",
        )
        self.addCleanup(workflow.close)
        return workflow, current

    def test_refresh_targets_preserves_selection_by_key_and_never_switches_windows(self):
        workflow, _ = self._controller()
        first, second = _target("monitor:A"), _target("window:1:2")
        with mock.patch("mekicopy_screen_workflow.enumerate_targets", return_value=[first, second]):
            workflow.refresh_targets()
        self.assertIs(workflow.selected_target, first)
        workflow.select_target(second)
        self.assertIs(workflow.selected_target, second)
        with mock.patch("mekicopy_screen_workflow.enumerate_targets", return_value=[second]):
            workflow.refresh_targets()
        self.assertEqual(workflow.selected_target.key, second.key)
        with mock.patch("mekicopy_screen_workflow.enumerate_targets", return_value=[first]):
            workflow.refresh_targets()
        self.assertIsNone(workflow.selected_target)

    def test_changing_target_clears_region_filter(self):
        workflow, _ = self._controller()
        first, second = _target("a"), _target("b")
        workflow._filter = ScreenRegionFilter(excluded=((0.0, 0.0, 0.5, 0.5),))
        with mock.patch("mekicopy_screen_workflow.enumerate_targets", return_value=[first, second]):
            workflow.refresh_targets()
        workflow._filter = ScreenRegionFilter(excluded=((0.0, 0.0, 0.5, 0.5),))
        workflow.select_target(second)
        self.assertIsNone(workflow.region_filter)

    def test_windows_ocr_blocks_start_with_exact_message(self):
        workflow, settings = self._controller(AppSettings(ocr_engine="windows"))
        with mock.patch("mekicopy_screen_workflow.enumerate_targets", return_value=[_target("a")]):
            workflow.refresh_targets()
        self.assertFalse(workflow.start())
        self.assertEqual(workflow.message, WINDOWS_OCR_MESSAGE)
        self.assertFalse(workflow.is_running)

    def test_start_requires_connected_indicator_and_selected_target(self):
        workflow, _ = self._controller()
        with mock.patch("mekicopy_screen_workflow.enumerate_targets", return_value=[_target("a")]):
            workflow.refresh_targets()
        self.assertFalse(workflow.start())
        self.assertIn("MekiOverlayer2", workflow.message)
        workflow.select_target(None)
        self.assertFalse(workflow.start())
        self.assertIn("모니터나 창", workflow.message)

    def test_check_connections_and_leave_clear_state(self):
        workflow, _ = self._controller()
        with mock.patch("mekicopy_screen_workflow.enumerate_targets", return_value=[_target("a")]):
            workflow.refresh_targets()
        self.assertFalse(workflow.check_connections())
        self.assertIn("MekiOverlayer2", workflow.message)
        workflow._filter = ScreenRegionFilter(excluded=((0.1, 0.1, 0.2, 0.2),))
        workflow.leave()
        self.assertIsNone(workflow.region_filter)
        self.assertEqual(workflow.message, "")



from PySide6.QtCore import QObject, Signal


class WfFakeClient(QObject):
    acknowledged = Signal(dict)
    connectionChanged = Signal(bool)
    failed = Signal(str)

    def __init__(self, generation=7):
        super().__init__()
        self.generation = generation
        self.is_connected = True
        self.ping_pending = False
        self.records = []
        self._seq = 0

    def _rec(self, kind, **extra):
        self._seq += 1
        record = {"kind": kind, "seq": self._seq, **extra}
        self.records.append(record)
        return record["seq"]

    def configure(self, exclude_from_capture):
        return self._rec("configure", exclude=exclude_from_capture)

    def ping(self):
        if self.ping_pending:
            return None
        return self._rec("ping")

    def clear(self):
        return self._rec("clear")

    def frame(self, bounds, clips, items):
        return self._rec("frame")

    def hide_for_capture(self, token):
        return self._rec("hide_for_capture", token=token)

    def resume_after_capture(self, token):
        return self._rec("resume_after_capture", token=token)

    def probe(self, token, visible):
        return self._rec("probe", token=token, visible=visible)

    def stop(self):
        self.is_connected = False

    def start(self, exclude_from_capture=False):
        return True

    def ack(self, record, *, ok=True, generation=None):
        message = {
            "type": "ack", "generation": self.generation if generation is None else generation,
            "seq": self._seq + 500, "forType": record["kind"], "forSeq": record["seq"],
            "ok": ok,
        }
        self.acknowledged.emit(message)


class PreflightControllerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from mekicopy_theme import ensure_application
        ensure_application()

    def _make(self, settings=None, api_model="", connected=True):
        from tests.test_screen_realtime import FakeTaskRunner
        from mekicopy_screen_target import MonitorGeometry, ScreenTarget, TargetGeometry
        self.settings = settings or AppSettings(ocr_engine="meikiocr")
        self.client = WfFakeClient()
        self.client.is_connected = connected
        self.runner = FakeTaskRunner()
        self.geo = TargetGeometry(
            target=ScreenTarget(kind="window", key="window:1:2", label="t", hwnd=1, pid=2),
            state=TARGET_ACTIVE, message="",
            full_rect=PixelRect(0, 0, 400, 300), visible_rect=PixelRect(0, 0, 400, 300),
            clips=(MonitorGeometry("D1", PixelRect(0, 0, 400, 300)),),
            monitors=(MonitorGeometry("D1", PixelRect(0, 0, 1920, 1080)),),
        )
        self.manual_stops = []
        def stop_manual():
            self.manual_stops.append(True)
            return None
        self.wf = ScreenWorkflowController(
            None, task_runner=self.runner, capture_manager=object(),
            settings_provider=lambda: self.settings,
            api_fingerprint_provider=lambda: "fp",
            api_model_provider=lambda: api_model,
            stop_manual_realtime=stop_manual, client=self.client,
        )
        self.wf._selected = self.geo.target
        self.resolve_patch = mock.patch(
            "mekicopy_screen_workflow.resolve_target", return_value=self.geo
        )
        self.resolve_patch.start()
        self.addCleanup(self.resolve_patch.stop)
        self.addCleanup(self._cleanup_workflow)
        self.started_sessions = []
        self.start_patch = mock.patch.object(
            self.wf._realtime, "start", side_effect=self._fake_realtime_start
        )
        self.start_patch.start()
        self.addCleanup(self.start_patch.stop)
        import mekicopy_companions as companions
        self.json_patch = mock.patch.object(companions, "_json_request")
        self.mock_json = self.json_patch.start()
        self.addCleanup(self.json_patch.stop)
        self.probe_patch = mock.patch.object(companions, "_probe_service")
        self.mock_probe = self.probe_patch.start()
        self.addCleanup(self.probe_patch.stop)
        return self.wf

    def _fake_realtime_start(self, target, session):
        self.started_sessions.append(session)
        self.wf._realtime._running = True
        return True

    def _cleanup_workflow(self):
        self.wf._realtime._running = False
        try:
            self.wf._cancel_operations("")
        except Exception:
            pass
        self.wf._client.deleteLater()

    @staticmethod
    def _health(backend="hdtrans", model="hdTrans", language="ja", dtype=None):
        health = {"ok": True, "app": "HYTrans", "backend": backend,
                  "model": model, "sourceLanguage": language}
        if dtype is not None:
            health["dtype"] = dtype
        return health

    def _run_worker_and_configure(self, health, state="READY", accepted=True):
        self.mock_json.return_value = health
        self.mock_probe.return_value = state
        self.runner.run("screen-auto-connection-check")
        self.json_call = self.mock_json
        self.probe_call = self.mock_probe
        return self.client.records[-1] if self.client.records else None

    def test_hdtrans_preflight_configure_ping_then_start_only_after_ack(self):
        self._make(AppSettings(ocr_engine="meikiocr", hytrans_backend="hdtrans"))
        self.assertTrue(self.wf.start())
        self.assertTrue(self.wf.is_preparing)
        health = self._health()
        configure = self._run_worker_and_configure(health)
        self.assertIsNotNone(configure)
        self.assertEqual(configure["kind"], "configure")
        self.assertEqual(self.manual_stops, [])
        self.assertEqual(self.json_call.call_args.args[0], f"http://127.0.0.1:{self.settings.hytrans_port}/health")
        self.assertEqual(self.probe_call.call_args.kwargs.get("health"), health)
        self.assertEqual(self.probe_call.call_count, 1)
        self.assertEqual(self.json_call.call_count, 1)
        self.client.ack(configure)
        ping = self.client.records[-1]
        self.assertEqual(ping["kind"], "ping")
        self.assertEqual(self.manual_stops, [])
        self.client.ack(ping)
        self.assertEqual(self.manual_stops, [True])
        self.assertTrue(self.wf.is_running)
        self.assertFalse(self.wf.is_preparing)
        self.assertEqual(len(self.started_sessions), 1)
        self.assertEqual(self.started_sessions[0].generation, 7)
        self.assertEqual(self.started_sessions[0].api_fingerprint, "fp")

    def test_check_only_does_not_stop_manual_realtime_or_start_session(self):
        self._make()
        self.assertTrue(self.wf.check_connections())
        configure = self._run_worker_and_configure(self._health(), state="READY (cpu)")
        self.client.ack(configure)
        self.client.ack(self.client.records[-1])
        self.assertEqual(self.manual_stops, [])
        self.assertEqual(self.started_sessions, [])
        self.assertFalse(self.wf.is_preparing)
        self.assertIn("연결 정상", self.wf.message)

    def test_hdtrans_model_mismatch_is_rejected(self):
        self._make(AppSettings(ocr_engine="meikiocr", hytrans_backend="hdtrans"))
        self.assertTrue(self.wf.start())
        self._run_worker_and_configure(self._health(model="wrong"))
        self.assertFalse(self.wf.is_preparing)
        self.assertEqual([r for r in self.client.records if r["kind"] == "configure"], [])
        self.assertIn("모델", self.wf.message)

    def test_local_model_dtype_must_match(self):
        from hytrans.model_files import get_model_profile
        settings = AppSettings(ocr_engine="meikiocr", hytrans_backend="local")
        profile = get_model_profile(settings.hytrans_model_id)
        self._make(settings)
        self.assertTrue(self.wf.start())
        self._run_worker_and_configure(
            self._health("local", profile.model_id, "ja", "not-" + profile.dtype)
        )
        self.assertFalse(self.wf.is_preparing)
        self.assertIn("dtype", self.wf.message)

    def test_external_api_model_comes_from_provider(self):
        settings = AppSettings(ocr_engine="meikiocr", hytrans_backend="groq")
        self._make(settings, api_model="chosen-model")
        self.assertTrue(self.wf.start())
        configure = self._run_worker_and_configure(self._health("groq", "chosen-model"))
        self.assertIsNotNone(configure)
        self.assertEqual(configure["kind"], "configure")

    def test_unknown_response_backend_rejected(self):
        self._make(AppSettings(ocr_engine="meikiocr", hytrans_backend="hdtrans"))
        self.assertTrue(self.wf.start())
        self._run_worker_and_configure(self._health("bogus", "hdTrans"))
        self.assertFalse(self.wf.is_preparing)
        self.assertIn("backend", self.wf.message)

    def test_configure_rejection_and_timeout_clear_preparing(self):
        self._make()
        self.assertTrue(self.wf.start())
        configure = self._run_worker_and_configure(self._health())
        self.client.ack(configure, ok=False)
        self.assertFalse(self.wf.is_preparing)
        self.assertEqual([r for r in self.client.records if r["kind"] == "ping"], [])
        self.assertEqual(self.started_sessions, [])
        self.assertTrue(self.wf.start())
        self._run_worker_and_configure(self._health())
        self.wf._on_preflight_timeout()
        self.assertFalse(self.wf.is_preparing)
        self.assertIn("시간", self.wf.message)

    def test_heartbeat_conflict_waits_then_sends_own_ping(self):
        self._make()
        self.assertTrue(self.wf.start())
        configure = self._run_worker_and_configure(self._health())
        self.client.ping_pending = True
        self.client.ack(configure)
        self.assertEqual([r for r in self.client.records if r["kind"] == "ping"], [])
        self.assertEqual(self.wf._preflight["stage"], "ping_wait")
        self.client.ping_pending = False
        self.wf._attempt_preflight_ping()
        ping = self.client.records[-1]
        self.assertEqual(ping["kind"], "ping")
        self.client.ack(ping)
        self.assertTrue(self.wf.is_running)

    def test_cancel_ignores_late_worker_success(self):
        self._make()
        self.assertTrue(self.wf.start())
        self.wf.stop("사용자 취소")
        self.assertFalse(self.wf.is_preparing)
        self._run_worker_and_configure(self._health())
        self.assertEqual([r for r in self.client.records if r["kind"] == "configure"], [])
        self.assertEqual(self.started_sessions, [])

    def test_preflight_requires_connection(self):
        self._make(connected=False)
        self.assertFalse(self.wf.start())
        self.assertIn("MekiOverlayer2", self.wf.message)
        self.assertFalse(self.wf.is_preparing)


class _PreviewCaptureManager:
    def __init__(self, width=400, height=300, status="ok"):
        self.width = width
        self.height = height
        self.status = status
        self.calls = 0

    def capture_region(self, region):
        from types import SimpleNamespace
        from PIL import Image
        self.calls += 1
        return SimpleNamespace(
            image=Image.new("RGB", (self.width, self.height), "white"),
            status=self.status,
            region=SimpleNamespace(
                left=region.left, top=region.top,
                width=region.width, height=region.height,
            ),
            strategy="mss",
        )


class PreviewControllerTests(PreflightControllerTests):
    def _activate_preview_manager(self, **kwargs):
        self.manager = _PreviewCaptureManager(**kwargs)
        self.wf._capture_manager = self.manager
        return self.manager

    def _run_preview_worker(self, dialog_result=1, dialog_hook=None):
        from types import SimpleNamespace
        from mekicopy_screen_regions import OcrLine
        from mekicopy_screen_preview import ScreenRegionFilter
        import mekicopy_ocr
        import mekicopy_screen_preview as preview_module
        from unittest import mock as _mock

        created = []
        owner = self

        class FakeDialog:
            DialogCode = SimpleNamespace(Accepted=1)
            def __init__(self, *args, **kwargs):
                self.args = args
                self.kwargs = kwargs
                self.rejected = False
                created.append(self)
            def exec(self):
                if dialog_hook is not None:
                    return dialog_hook(owner, self)
                return dialog_result
            def selected_filter(self):
                return ScreenRegionFilter()
            def reject(self):
                self.rejected = True

        recognizer = _mock.Mock(return_value=[
            OcrLine("テスト", PixelRect(10, 10, 200, 40), 0),
        ])
        with _mock.patch.object(mekicopy_ocr, "recognize_image_lines", recognizer), \
             _mock.patch.object(preview_module, "ScreenPreviewDialog", FakeDialog):
            self.runner.run("screen-auto-preview-capture")
        self.fake_dialogs = created
        self.preview_recognizer = recognizer
        return created

    def test_preview_works_without_indicator_connection(self):
        self._make(connected=False)
        self._activate_preview_manager()
        self.assertTrue(self.wf.preview())
        self.assertTrue(self.wf.is_previewing)
        self.assertIn("screen-auto-preview-capture", self.runner.jobs)
        created = self._run_preview_worker()
        self.assertEqual(len(created), 1)
        self.assertFalse(self.wf.is_previewing)
        self.assertIn("적용", self.wf.message)
        self.assertEqual(self.manager.calls, 1)
        self.preview_recognizer.assert_called_once()
        self.assertEqual(self.preview_recognizer.call_args.kwargs.get("ocr_engine"), "meikiocr")

    def test_preview_waits_for_exact_clear_ack_and_does_not_send_twice(self):
        self._make(connected=True)
        self._activate_preview_manager()
        self.assertTrue(self.wf.preview())
        clears = [r for r in self.client.records if r["kind"] == "clear"]
        self.assertEqual(len(clears), 1)
        clear = clears[0]
        self.assertEqual(self.wf._preview["stage"], "clear_wait")
        self.client.acknowledged.emit({
            "type": "ack", "generation": 7, "seq": 9999,
            "forType": "clear", "forSeq": clear["seq"] + 100, "ok": True,
        })
        self.assertEqual(self.wf._preview["stage"], "clear_wait")
        self.client.ack(clear)
        self.assertIn("screen-auto-preview-capture", self.runner.jobs)
        self.assertEqual(len([r for r in self.client.records if r["kind"] == "clear"]), 1)

    def test_invalid_capture_size_is_rejected_before_ocr(self):
        self._make(connected=False)
        self._activate_preview_manager(width=399)
        self.assertTrue(self.wf.preview())
        self._run_preview_worker()
        self.assertIsNone(self.wf._preview)
        self.assertIn("미리보기 실패", self.wf.message)
        self.assertFalse(self.preview_recognizer.called)

    def test_stop_during_dialog_does_not_apply_filter_or_resume(self):
        self._make(connected=False)
        self._activate_preview_manager()
        self.assertTrue(self.wf.preview())

        def hook(owner, dialog):
            owner.wf.stop("사용자 취소")
            return 1

        created = self._run_preview_worker(dialog_hook=hook)
        self.assertEqual(len(created), 1)
        self.assertTrue(created[0].rejected)
        self.assertIsNone(self.wf.region_filter)
        self.assertIsNone(self.wf._preview)
        self.assertFalse(self.wf.is_running)
        self.assertIn("사용자 취소", self.wf.message)

    def test_target_title_refresh_keeps_selection_and_filter(self):
        self._make(connected=False)
        from mekicopy_screen_target import ScreenTarget
        first = ScreenTarget(kind="window", key="window:1:2", label="old title", hwnd=1, pid=2)
        renamed = ScreenTarget(kind="window", key="window:1:2", label="new title", hwnd=1, pid=2)
        self.wf._selected = first
        self.wf._filter = ScreenRegionFilter(included=((0.1, 0.1, 0.5, 0.5),))
        with mock.patch("mekicopy_screen_workflow.enumerate_targets", return_value=[renamed]):
            self.wf.refresh_targets()
        self.assertIs(self.wf.selected_target, renamed)
        self.assertIsNotNone(self.wf.region_filter)


if __name__ == "__main__":
    unittest.main()
