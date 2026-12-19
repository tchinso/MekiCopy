from __future__ import annotations

import unittest
from types import SimpleNamespace

from PIL import Image, ImageDraw
from PySide6.QtCore import QObject, Signal

from mekicopy_screen_capture import (
    CaptureMode,
    ScreenCaptureCoordinator,
    evaluate_probe_frames,
)
from mekicopy_screen_regions import PixelRect

GENERATION = 7
BOUNDS = PixelRect(0, 0, 200, 100)
CLIPS = (("D1", PixelRect(0, 0, 200, 100)),)
DISPLAY = (("D1", 1920, 1080, 1.25),)


class FakeClient(QObject):
    acknowledged = Signal(dict)

    def __init__(self):
        super().__init__()
        self.generation = GENERATION
        self.seq = 0
        self.records = []

    def _record(self, kind, token, **extra):
        self.seq += 1
        record = {"kind": kind, "seq": self.seq, "token": token, **extra}
        self.records.append(record)
        return self.seq

    def probe(self, token, visible):
        return self._record("probe", token, visible=bool(visible))

    def hide_for_capture(self, token):
        return self._record("hide_for_capture", token)

    def resume_after_capture(self, token):
        return self._record("resume_after_capture", token)

    def ack(self, record, *, ok=True, token=None, status=None):
        message = {
            "type": "ack",
            "generation": GENERATION,
            "seq": self.seq + 100,
            "forType": record["kind"],
            "forSeq": record["seq"],
            "ok": ok,
            "token": record["token"] if token is None else token,
        }
        if status is not None:
            message["status"] = status
        self.acknowledged.emit(message)


def _base_image():
    return Image.new("RGB", (200, 100), (230, 232, 238))


def _pattern_image():
    image = _base_image()
    draw = ImageDraw.Draw(image)
    for row in range(8):
        for column in range(8):
            color = (255, 255, 255) if (row + column) % 2 == 0 else (0, 0, 0)
            draw.rectangle(
                [10 + column * 4, 10 + row * 4, 13 + column * 4, 13 + row * 4],
                fill=color,
            )
    return image


class FakeCaptureManager:
    def __init__(self, images, strategy="mss"):
        self.images = list(images)
        self.strategy = strategy
        self.calls = 0
        self.regions = []

    def capture_region(self, region):
        self.calls += 1
        self.regions.append(region)
        image = self.images[min(self.calls - 1, len(self.images) - 1)]
        return SimpleNamespace(
            image=image, status="ok", strategy=self.strategy, region=region, monitors=[],
        )


def _probe_status(devices=("D1",), exclusion_ok=True, hwnd=111, rect=(10, 10, 42, 42), visible=True, unsupported=()):
    windows = [
        {"device": device, "hwnd": hwnd, "rect": list(rect)} for device in devices
    ]
    exclusion_windows = [
        {"device": device, "hwnd": hwnd, "requested": 17,
         "affinity": 17 if exclusion_ok else 0, "ok": exclusion_ok}
        for device in devices
    ]
    return {
        "probe": {"visible": visible, "windows": windows, "unsupported": list(unsupported)},
        "capture_exclusion": {
            "enabled": True, "ok": exclusion_ok, "windows": exclusion_windows,
        },
    }


class ProbeFrameEvaluationTests(unittest.TestCase):
    def test_stable_frames_without_visible_pattern_are_excluded_ok(self):
        image = _base_image()
        analysis = evaluate_probe_frames(
            image, image.copy(), image.copy(),
            probe_rects=[PixelRect(10, 10, 42, 42)], capture_region=BOUNDS,
        )
        self.assertTrue(analysis.excluded_ok)
        self.assertFalse(analysis.pattern_detected)
        self.assertTrue(analysis.background_stable)

    def test_pattern_visible_in_capture_is_detected_as_failure(self):
        analysis = evaluate_probe_frames(
            _base_image(), _pattern_image(), _base_image(),
            probe_rects=[PixelRect(10, 10, 42, 42)], capture_region=BOUNDS,
        )
        self.assertFalse(analysis.excluded_ok)
        self.assertTrue(analysis.pattern_detected)

    def test_changed_background_is_not_stable(self):
        changed = Image.new("RGB", (200, 100), (20, 40, 200))
        analysis = evaluate_probe_frames(
            _base_image(), _base_image(), changed,
            probe_rects=[PixelRect(10, 10, 42, 42)], capture_region=BOUNDS,
        )
        self.assertFalse(analysis.excluded_ok)
        self.assertFalse(analysis.background_stable)

    def test_probe_rect_outside_capture_or_size_mismatch_fails_closed(self):
        image = _base_image()
        analysis = evaluate_probe_frames(
            image, image.copy(), image.copy(),
            probe_rects=[PixelRect(190, 10, 230, 42)], capture_region=BOUNDS,
        )
        self.assertFalse(analysis.excluded_ok)
        analysis = evaluate_probe_frames(
            image, Image.new("RGB", (100, 50)), image.copy(),
            probe_rects=[PixelRect(10, 10, 42, 42)], capture_region=BOUNDS,
        )
        self.assertFalse(analysis.excluded_ok)


class CoordinatorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from mekicopy_theme import ensure_application
        ensure_application()

    def setUp(self):
        self.client = FakeClient()
        self.finished = []
        self.permitted = []
        self.failed = []
        self.discarded = []
        self.stopped = []
        self.modes = []
        self.verifications = []
        self.make_coordinator(_base_image())

    def make_coordinator(self, *images, strategy="mss", timeout_ms=2000):
        self.manager = FakeCaptureManager(images or [_base_image()], strategy=strategy)
        self.coordinator = ScreenCaptureCoordinator(
            self.client, self.manager, timeout_ms=timeout_ms
        )
        self.coordinator.modeChanged.connect(self.modes.append)
        self.coordinator.verificationFinished.connect(lambda mode, key: self.verifications.append((mode, key)))
        self.coordinator.capturePermitted.connect(self.permitted.append)
        self.coordinator.captureFinished.connect(lambda rid, result: self.finished.append((rid, result)))
        self.coordinator.captureFailed.connect(lambda rid, error: self.failed.append((rid, error)))
        self.coordinator.captureDiscarded.connect(lambda rid, reason: self.discarded.append((rid, reason)))
        self.coordinator.stopped.connect(self.stopped.append)
        self.addCleanup(self.coordinator.reset)

    def start_verification(self, exclude=True):
        return self.coordinator.begin_verification(
            exclude_from_capture=exclude, generation=GENERATION,
            display_signature=DISPLAY, bounds=BOUNDS, clips=CLIPS,
        )

    def drive_verification(self, *, during_image=None, after_image=None,
                           show_status=None, clear_status=None):
        during_image = _base_image() if during_image is None else during_image
        after_image = _base_image() if after_image is None else after_image
        self.manager.images = [_base_image(), during_image, after_image]
        self.manager.calls = 0
        self.start_verification(True)
        show_record = self.client.records[-1]
        self.assertEqual(show_record["kind"], "probe")
        self.assertTrue(show_record["visible"])
        self.client.ack(show_record, status=show_status or _probe_status())
        clear_record = self.client.records[-1]
        self.assertEqual(clear_record["kind"], "probe")
        self.assertFalse(clear_record["visible"])
        self.client.ack(clear_record, status=clear_status or _probe_status(visible=False))
        self.assertFalse(self.coordinator.waiting_for_ack)
        self.assertEqual(len(self.verifications), 1)
        return self.verifications[0][0]

    def test_excluded_verification_success_and_direct_capture(self):
        mode = self.drive_verification()
        self.assertEqual(mode, CaptureMode.EXCLUDED)
        self.assertEqual(self.coordinator.mode, CaptureMode.EXCLUDED)
        key = self.coordinator.verification_key
        self.assertIsNotNone(key)
        self.assertEqual(key.strategy, "mss")
        self.assertEqual(key.generation, GENERATION)
        self.assertEqual(key.display_signature, DISPLAY)
        self.assertIn(("D1", 111), key.windows)
        self.assertEqual(self.manager.calls, 3)
        self.assertTrue(self.coordinator.begin_capture("req-1"))
        self.assertEqual(self.permitted, ["req-1"])
        result = SimpleNamespace(strategy="mss", image=_base_image())
        self.coordinator.complete_capture("req-1", result)
        self.assertEqual(self.finished, [("req-1", result)])
        self.assertFalse(any(record["kind"] in ("hide_for_capture", "resume_after_capture") for record in self.client.records))

    def test_settings_off_uses_hide_before_capture_without_probe(self):
        self.assertTrue(self.start_verification(False))
        self.assertEqual(self.coordinator.mode, CaptureMode.HIDE_BEFORE_CAPTURE)
        self.assertEqual(self.client.records, [])
        self.assertEqual(self.manager.calls, 0)
        self.assertTrue(self.coordinator.begin_capture("req-2"))
        hide = self.client.records[-1]
        self.assertEqual(hide["kind"], "hide_for_capture")
        self.client.ack(hide, status={"hidden": True})
        self.assertEqual(self.permitted, ["req-2"])
        result = SimpleNamespace(strategy="gdi_bitblt", image=_base_image())
        self.coordinator.complete_capture("req-2", result)
        resume = self.client.records[-1]
        self.assertEqual(resume["kind"], "resume_after_capture")
        self.assertEqual(resume["token"], hide["token"])
        self.client.ack(resume, status={"hidden": False})
        self.assertEqual(self.finished, [("req-2", result)])
        self.assertEqual(self.failed, [])

    def test_pattern_seen_in_capture_falls_back_to_hide_mode(self):
        mode = self.drive_verification(during_image=_pattern_image())
        self.assertEqual(mode, CaptureMode.HIDE_BEFORE_CAPTURE)
        self.assertIsNone(self.coordinator.verification_key)

    def test_background_change_falls_back_to_hide_mode(self):
        changed = Image.new("RGB", (200, 100), (10, 10, 10))
        mode = self.drive_verification(after_image=changed)
        self.assertEqual(mode, CaptureMode.HIDE_BEFORE_CAPTURE)

    def test_affinity_failure_aborts_probe_and_falls_back_to_hide(self):
        self.manager.images = [_base_image(), _base_image()]
        self.start_verification(True)
        show = self.client.records[-1]
        self.client.ack(show, status=_probe_status(exclusion_ok=False))
        clear = self.client.records[-1]
        self.assertEqual(clear["kind"], "probe")
        self.assertFalse(clear["visible"])
        self.assertEqual(self.verifications, [])
        self.client.ack(clear, status={})
        self.assertEqual(self.verifications[0][0], CaptureMode.HIDE_BEFORE_CAPTURE)
        self.assertEqual(self.coordinator.mode, CaptureMode.HIDE_BEFORE_CAPTURE)

    def test_empty_hwnd_or_probe_windows_falls_back_to_hide(self):
        for status in (_probe_status(devices=()), {
            "probe": {"visible": True, "windows": [], "unsupported": []},
            "capture_exclusion": {"enabled": True, "ok": True, "windows": []},
        }):
            with self.subTest(status=status):
                self.client.records.clear()
                self.verifications.clear()
                self.make_coordinator(_base_image())
                self.manager.images = [_base_image(), _base_image()]
                self.start_verification(True)
                show = self.client.records[-1]
                self.client.ack(show, status=status)
                clear = self.client.records[-1]
                self.assertFalse(clear["visible"])
                self.client.ack(clear, status={})
                self.assertEqual(self.coordinator.mode, CaptureMode.HIDE_BEFORE_CAPTURE)

    def test_strategy_change_discards_frame_and_recaptures_with_hidden_overlay(self):
        self.drive_verification()
        self.assertEqual(self.coordinator.mode, CaptureMode.EXCLUDED)
        self.coordinator.begin_capture("req-3")
        wrong = SimpleNamespace(strategy="gdi_bitblt", image=_base_image())
        self.coordinator.complete_capture("req-3", wrong)
        self.assertEqual(self.coordinator.mode, CaptureMode.HIDE_BEFORE_CAPTURE)
        self.assertTrue(self.discarded)
        hide = self.client.records[-1]
        self.assertEqual(hide["kind"], "hide_for_capture")
        self.client.ack(hide, status={"hidden": True})
        self.assertEqual(self.permitted[-1], "req-3")
        valid = SimpleNamespace(strategy="gdi_bitblt", image=_base_image())
        self.coordinator.complete_capture("req-3", valid)
        resume = self.client.records[-1]
        self.assertEqual(resume["kind"], "resume_after_capture")
        self.client.ack(resume, status={"hidden": False})
        self.assertEqual(self.finished[-1], ("req-3", valid))

    def test_hide_timeout_stops_without_permitting_capture(self):
        self.start_verification(False)
        self.coordinator.begin_capture("req-4")
        self.coordinator._on_timeout()
        self.assertEqual(self.permitted, [])
        self.assertTrue(self.stopped)
        self.assertEqual(self.coordinator.mode, CaptureMode.UNVERIFIED)

    def test_wrong_resume_token_ack_is_ignored_then_timeout_stops(self):
        self.make_coordinator(_base_image(), timeout_ms=20)
        self.start_verification(False)
        self.coordinator.begin_capture("req-5")
        hide = self.client.records[-1]
        self.client.ack(hide, status={"hidden": True})
        self.coordinator.complete_capture("req-5", SimpleNamespace(strategy="mss", image=_base_image()))
        resume = self.client.records[-1]
        self.client.ack(resume, token="wrong-token", status={"hidden": False})
        self.assertFalse(self.finished)
        self.assertTrue(self.coordinator.waiting_for_ack)
        self.coordinator._on_timeout()
        self.assertTrue(self.stopped)
        self.assertFalse(self.finished)

    def test_capture_error_still_resumes_and_reports_failure(self):
        self.start_verification(False)
        self.coordinator.begin_capture("req-6")
        hide = self.client.records[-1]
        self.client.ack(hide, status={"hidden": True})
        self.coordinator.complete_capture("req-6", None, "capture boom")
        resume = self.client.records[-1]
        self.assertEqual(resume["kind"], "resume_after_capture")
        self.client.ack(resume, status={"hidden": False})
        self.assertEqual(self.failed[-1], ("req-6", "capture boom"))
        self.assertEqual(self.finished, [])

    def test_reset_during_resume_drops_late_ack(self):
        self.start_verification(False)
        self.coordinator.begin_capture("req-7")
        hide = self.client.records[-1]
        self.client.ack(hide, status={"hidden": True})
        self.coordinator.complete_capture("req-7", SimpleNamespace(strategy="mss", image=_base_image()))
        resume = self.client.records[-1]
        self.coordinator.reset()
        self.client.ack(resume, status={"hidden": False})
        self.assertEqual(self.finished, [])
        self.assertEqual(self.coordinator.mode, CaptureMode.UNVERIFIED)

    def test_stale_generation_ack_is_ignored(self):
        self.start_verification(False)
        self.coordinator.begin_capture("req-8")
        hide = self.client.records[-1]
        stale = {
            "type": "ack", "generation": GENERATION - 1, "seq": 999,
            "forType": "hide_for_capture", "forSeq": hide["seq"],
            "ok": True, "token": hide["token"],
        }
        self.client.acknowledged.emit(stale)
        self.assertEqual(self.permitted, [])
        self.assertTrue(self.coordinator.waiting_for_ack)


if __name__ == "__main__":
    unittest.main()
