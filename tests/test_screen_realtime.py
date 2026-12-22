from __future__ import annotations

import time
import unittest
import uuid

from PIL import Image
from PySide6.QtCore import QObject, Signal

import mekicopy_screen_realtime as screen_rt
from mekicopy_screen_regions import OcrLine, PixelRect
from mekicopy_screen_realtime import (
    CAPTURE_TASK_KEY,
    OCR_TASK_KEY,
    TRANSLATE_TASK_KEY,
    ScreenRealtimeController,
    ScreenSession,
    ScreenTranslationCache,
    TrackedBlock,
)
from mekicopy_screen_target import (
    TARGET_ACTIVE,
    TARGET_GONE,
    TARGET_MINIMIZED,
    MonitorGeometry,
    ScreenTarget,
    TargetGeometry,
)


class FakeClient(QObject):
    acknowledged = Signal(dict)
    connectionChanged = Signal(bool)

    def __init__(self, generation=7):
        super().__init__()
        self.generation = generation
        self.records = []
        self._seq = 0
        self._ack_seq = 0
        self.frame_result = "auto"

    def _record(self, kind, **extra):
        self._seq += 1
        record = {"kind": kind, "seq": self._seq, **extra}
        self.records.append(record)
        return record["seq"]

    def frame(self, bounds, clips, items):
        if self.frame_result is None:
            return None
        return self._record("frame", bounds=list(bounds), clips=clips, items=items)

    def clear(self):
        return self._record("clear")

    def hide_for_capture(self, token):
        return self._record("hide_for_capture", token=token)

    def resume_after_capture(self, token):
        return self._record("resume_after_capture", token=token)

    def probe(self, token, visible):
        return self._record("probe", token=token, visible=visible)

    def ack(self, record, *, ok=True, status=None, token=None, generation=None):
        self._ack_seq += 1
        message = {
            "type": "ack",
            "generation": self.generation if generation is None else generation,
            "seq": self._ack_seq + 1000,
            "forType": record["kind"],
            "forSeq": record["seq"],
            "ok": ok,
        }
        if record.get("token") is not None:
            message["token"] = record["token"] if token is None else token
        if status is not None:
            message["status"] = status
        self.acknowledged.emit(message)


class FakeTaskRunner:
    def __init__(self):
        self.jobs = {}
        self.submitted = []

    def is_running(self, key):
        return key in self.jobs

    def submit(self, key, operation, *, on_success, on_error):
        if key in self.jobs:
            return False
        self.jobs[key] = (operation, on_success, on_error)
        self.submitted.append(key)
        return True

    def run(self, key):
        operation, on_success, on_error = self.jobs.pop(key)
        try:
            result = operation()
        except Exception as exc:
            on_error(exc)
        else:
            on_success(result)


class FakeCaptureManager:
    def __init__(self):
        self.calls = 0
        self.fail = None
        self.status = "ok"
        self.image = None
        self.strategy = "mss"

    def capture_region(self, region):
        self.calls += 1
        if self.fail is not None:
            raise self.fail
        image = self.image
        if image is None:
            image = Image.new("RGB", (region.width, region.height), "white")
        result = _Result(
            image=image,
            strategy=self.strategy,
            region=region,
        )
        result.status = self.status
        return result


class _Result:
    def __init__(self, image, strategy, region):
        self.image = image
        self.strategy = strategy
        self.region = region
        self.status = "ok"
        self.monitors = []


def _geometry(left=0, top=0, state=TARGET_ACTIVE, message="", clips=None):
    full = PixelRect(left, top, left + 400, top + 300)
    if clips is None:
        clips = (MonitorGeometry("D1", full),)
    visible = clips[0].rect if state == TARGET_ACTIVE else None
    return TargetGeometry(
        target=TARGET, state=state, message=message,
        full_rect=full if state == TARGET_ACTIVE else None,
        visible_rect=visible,
        clips=clips if state == TARGET_ACTIVE else (),
        monitors=(MonitorGeometry("D1", PixelRect(0, 0, 1920, 1080)),),
    )


TARGET = ScreenTarget(kind="window", key="window:1:2", label="fake window", hwnd=1, pid=2)


def _pump_app(ms=30):
    app = screen_rt.QApplication.instance() if hasattr(screen_rt, "QApplication") else None
    if app is None:
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance()
    if app is None:
        return
    end = time.monotonic() + ms / 1000.0
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.002)


def _frame(marker: int) -> Image.Image:
    image = Image.new("RGB", (400, 300), "white")
    if marker:
        left = 20 + (marker % 4) * 80
        top = 20 + (marker // 4 % 4) * 60
        for x in range(left, left + 30):
            for y in range(top, top + 30):
                image.putpixel((x, y), (0, 0, 0))
    return image


def mock_translator_failing(text, **kwargs):
    raise RuntimeError("translation failed")


class ScreenRealtimeControllerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from mekicopy_theme import ensure_application
        ensure_application()

    def setUp(self):
        self.client = FakeClient()
        self.runner = FakeTaskRunner()
        self.manager = FakeCaptureManager()
        self.geometry = _geometry()
        self.geometry_provider = lambda target, capture_manager=None: self.geometry
        self.recognized = [
            OcrLine("メニュー", PixelRect(20, 10, 120, 40), 0),
            OcrLine("中央の台詞です", PixelRect(20, 100, 220, 140), 1),
            OcrLine("下の選択肢です", PixelRect(20, 220, 200, 262), 2),
        ]
        self.recognizer_calls = 0

        def recognize(image, *, ocr_engine, source_language, is_cancelled=None):
            self.recognizer_calls += 1
            return list(self.recognized)

        def translate(text, *, hytrans_url, source_language, context_owner, is_cancelled=None):
            return f"T[{text}]"

        self.translator = translate
        self.controller = ScreenRealtimeController(
            task_runner=self.runner, client=self.client,
            capture_manager=self.manager,
            recognizer=recognize, translator=translate,
            resolver=self.geometry_provider,
            display_signature_provider=lambda geo: (("test-screen", 1.0),),
        )
        self.session = ScreenSession(
            session_id=str(uuid.uuid4()), generation=7,
            ocr_engine="meikiocr", source_language="ja",
            hytrans_url="http://127.0.0.1:1", hytrans_backend="hdtrans",
            hytrans_model_id="model", api_fingerprint="fp", interval=1.0,
            exclude_from_capture=False,
        )

    def tearDown(self):
        if self.controller.is_running:
            self.controller.stop()

    def last(self, kind):
        for record in reversed(self.client.records):
            if record["kind"] == kind:
                return record
        return None

    def start_ready(self):
        self.assertTrue(self.controller.start(TARGET, self.session))
        frame = self.client.records[-1]
        self.assertEqual(frame["kind"], "frame")
        self.assertEqual(frame["items"], [])
        self.client.ack(frame)
        self.assertTrue(self.controller._verification_ready)

    def begin_cycle_to_capture(self):
        self.controller._cycle_timer.stop()
        self.controller._cycle_scheduled = False
        self.controller._begin_cycle()
        hide = self.last("hide_for_capture")
        self.assertIsNotNone(hide)
        self.client.ack(hide, status={"hidden": True})
        self.assertIn(CAPTURE_TASK_KEY, self.runner.jobs)
        self.runner.run(CAPTURE_TASK_KEY)
        resume = self.last("resume_after_capture")
        self.client.ack(resume, status={"hidden": False})
        self.assertIn(OCR_TASK_KEY, self.runner.jobs)
        self.runner.run(OCR_TASK_KEY)

    def run_all_translations(self, limit=10):
        count = 0
        while TRANSLATE_TASK_KEY in self.runner.jobs and count < limit:
            self.runner.run(TRANSLATE_TASK_KEY)
            count += 1
        return count

    def test_full_cycle_translates_three_positions_separately(self):
        self.start_ready()
        self.begin_cycle_to_capture()
        blocks = self.controller.blocks
        self.assertEqual(len(blocks), 3)
        self.assertEqual({block.text for block in blocks}, {line.text for line in self.recognized})
        self.assertIn(TRANSLATE_TASK_KEY, self.runner.jobs)
        count = self.run_all_translations()
        self.assertEqual(count, 3)
        for block in self.controller.blocks:
            self.assertEqual(block.translation, f"T[{block.text}]")
        frame = self.last("frame")
        self.assertIsNotNone(frame["items"]) if "items" in frame else None
        item_texts = {item["text"] for item in frame["items"]}
        self.assertEqual(item_texts, {f"T[{line.text}]" for line in self.recognized})

    def test_same_text_at_two_locations_shares_one_translation_request(self):
        self.recognized = [
            OcrLine("同じ選択肢です", PixelRect(20, 20, 220, 60), 0),
            OcrLine("同じ選択肢です", PixelRect(20, 200, 220, 240), 1),
        ]
        self.start_ready()
        self.begin_cycle_to_capture()
        self.assertEqual(len(self.controller.blocks), 2)
        self.runner.run(TRANSLATE_TASK_KEY)
        self.assertEqual(self.runner.submitted.count(TRANSLATE_TASK_KEY), 1)
        for block in self.controller.blocks:
            self.assertEqual(block.translation, "T[同じ選択肢です]")
        items = self.last("frame")["items"]
        self.assertEqual(len(items), 2)
        self.assertEqual(len({item["id"] for item in items}), 2)
        self.assertEqual({tuple(item["rect"]) for item in items}, {
            (20, 20, 220, 60), (20, 200, 220, 240),
        })
        self.begin_cycle_to_capture()
        self.assertNotIn(TRANSLATE_TASK_KEY, self.runner.jobs)
        self.assertEqual(self.runner.submitted.count(TRANSLATE_TASK_KEY), 1)

    def test_changed_text_discards_pending_translation_and_moved_block_keeps_it(self):
        self.recognized = [OcrLine("最初の文章です", PixelRect(20, 20, 220, 60), 0)]
        self.manager.image = _frame(1)
        self.start_ready()
        self.begin_cycle_to_capture()
        first_block_id = self.controller.blocks[0].id
        self.recognized = [OcrLine("変更後の文章です", PixelRect(20, 20, 220, 60), 0)]
        self.manager.image = _frame(2)
        self.begin_cycle_to_capture()
        self.assertEqual([b.text for b in self.controller.blocks], ["変更後の文章です"])
        self.assertNotEqual(self.controller.blocks[0].id, first_block_id)
        self.assertEqual(self.controller.blocks[0].translation, None)
        self.runner.run(TRANSLATE_TASK_KEY)  # the vanished text's result is discarded
        self.assertEqual(self.controller.blocks[0].translation, None)
        self.assertIn(TRANSLATE_TASK_KEY, self.runner.jobs)
        self.runner.run(TRANSLATE_TASK_KEY)
        self.assertEqual(self.controller.blocks[0].translation, "T[変更後の文章です]")
        moved_id = self.controller.blocks[0].id
        self.recognized = [OcrLine("変更後の文章です", PixelRect(120, 120, 320, 160), 0)]
        self.manager.image = _frame(3)
        self.begin_cycle_to_capture()
        self.assertEqual(self.controller.blocks[0].id, moved_id)
        self.assertEqual(self.controller.blocks[0].translation, "T[変更後の文章です]")
        self.assertEqual(tuple(self.last("frame")["items"][0]["rect"]), (120, 120, 320, 160))
        self.recognized = []
        self.manager.image = _frame(4)
        self.begin_cycle_to_capture()
        self.assertEqual(self.controller.blocks, ())
        self.assertEqual(self.last("clear")["seq"], self.client._seq)

    def test_cached_translation_is_reused_when_same_text_reappears(self):
        self.recognized = [OcrLine("キャッシュされる文章", PixelRect(20, 20, 220, 60), 0)]
        self.manager.image = _frame(1)
        self.start_ready()
        self.begin_cycle_to_capture()
        self.runner.run(TRANSLATE_TASK_KEY)
        self.recognized = []
        self.manager.image = _frame(2)
        self.begin_cycle_to_capture()
        self.recognized = [OcrLine("キャッシュされる文章", PixelRect(20, 20, 220, 60), 0)]
        self.manager.image = _frame(3)
        self.begin_cycle_to_capture()
        self.assertNotIn(TRANSLATE_TASK_KEY, self.runner.jobs)
        self.assertEqual(self.controller.blocks[0].translation, "T[キャッシュされる文章]")
        self.assertEqual(self.runner.submitted.count(TRANSLATE_TASK_KEY), 1)

    def test_minimized_pauses_and_clears_then_active_restarts_verification(self):
        self.start_ready()
        self.geometry = _geometry(state=TARGET_MINIMIZED, message="최소화")
        self.controller._poll_geometry()
        self.assertTrue(self.controller._paused)
        self.assertFalse(self.controller._verification_ready)
        self.assertEqual(self.client.records[-1]["kind"], "clear")
        self.assertEqual(self.controller.blocks, ())
        self.geometry = _geometry()
        self.controller._poll_geometry()
        self.assertFalse(self.controller._paused)
        self.assertEqual(self.client.records[-1]["kind"], "frame")
        self.assertIsNotNone(self.controller._verify_frame_seq)

    def test_gone_target_stops_session_with_reason(self):
        self.start_ready()
        reasons = []
        self.controller.stopped.connect(reasons.append)
        self.geometry = TargetGeometry(
            target=TARGET, state=TARGET_GONE, message="대상 창을 찾을 수 없습니다.",
            full_rect=None, visible_rect=None,
        )
        self.controller._poll_geometry()
        self.assertFalse(self.controller.is_running)
        self.assertEqual(reasons[-1], "대상 창을 찾을 수 없습니다.")
        self.assertEqual(self.client.records[-1]["kind"], "clear")

    def test_stop_ignores_late_task_callbacks(self):
        self.start_ready()
        self.begin_cycle_to_capture()
        self.assertIn(TRANSLATE_TASK_KEY, self.runner.jobs)
        queued = dict(self.runner.jobs)
        self.controller.stop("사용자 중지")
        self.assertFalse(self.controller.is_running)
        self.runner.jobs = queued
        for key in list(self.runner.jobs):
            self.runner.run(key)
        self.assertEqual(self.controller.blocks, ())
        self.assertEqual(self.controller.status_text, "사용자 중지")

    def test_negative_origin_and_partial_offscreen_geometry_maps_to_global_pixels(self):
        clipped = PixelRect(-1200, 0, -800, 200)
        self.geometry = TargetGeometry(
            target=TARGET, state=TARGET_ACTIVE, message="",
            full_rect=PixelRect(-1200, -100, -800, 200),
            visible_rect=clipped,
            clips=(MonitorGeometry("D1", clipped),),
            monitors=(MonitorGeometry("D1", PixelRect(-1920, 0, 0, 1080)),),
        )
        self.recognized = [OcrLine("음수 좌표 문장입니다", PixelRect(10, 10, 200, 40), 0)]
        self.start_ready()
        self.begin_cycle_to_capture()
        self.runner.run(TRANSLATE_TASK_KEY)
        item = self.last("frame")["items"][0]
        self.assertEqual(tuple(item["rect"]), (-1190, 10, -1000, 40))

    def test_buffer_limited_snapshot_retries_latest_snapshot_after_ack(self):
        self.start_ready()
        self.begin_cycle_to_capture()
        self.run_all_translations()
        frames = len([r for r in self.client.records if r["kind"] == "frame"])
        self.client.frame_result = None
        self.controller._send_snapshot(force=True)
        self.assertTrue(self.controller._snapshot_pending)
        self.assertEqual(len([r for r in self.client.records if r["kind"] == "frame"]), frames)
        self.client.frame_result = "auto"
        self.client.acknowledged.emit({
            "type": "ack", "generation": 7, "seq": 2000, "forType": "ping",
            "forSeq": 1, "ok": True,
        })
        self.assertFalse(self.controller._snapshot_pending)
        self.assertEqual(len([r for r in self.client.records if r["kind"] == "frame"]), frames + 1)
        self.assertEqual(self.client.records[-1]["kind"], "frame")
        self.assertEqual(len(self.client.records[-1]["items"]), 3)

    def test_capture_exception_clears_display_and_schedules_retry(self):
        self.start_ready()
        self.controller._cycle_timer.stop()
        self.controller._cycle_scheduled = False
        self.controller._begin_cycle()
        hide = self.last("hide_for_capture")
        self.client.ack(hide, status={"hidden": True})
        self.manager.fail = RuntimeError("capture boom")
        self.runner.run(CAPTURE_TASK_KEY)
        resume = self.last("resume_after_capture")
        self.client.ack(resume, status={"hidden": False})
        self.assertTrue(self.controller.is_running)
        self.assertEqual(self.controller._capture_failures, 1)
        self.assertIn("재시도", self.controller.status_text)

    def test_cache_key_ignores_position_and_includes_settings(self):
        cache = ScreenTranslationCache(max_entries=2)
        cache.put(("k", 1), "a")
        cache.put(("k", 2), "b")
        self.assertEqual(cache.get(("k", 1)), "a")
        cache.put(("k", 3), "c")
        self.assertIsNone(cache.get(("k", 2)))
        session = self.session
        self.assertEqual(session.cache_key("同じ 文"), session.cache_key("同じ   文"))
        self.assertNotEqual(session.cache_key("同じ文"), "block-id-or-position")
        changed = ScreenSession(
            session_id=session.session_id, generation=session.generation,
            ocr_engine=session.ocr_engine, source_language=session.source_language,
            hytrans_url=session.hytrans_url, hytrans_backend=session.hytrans_backend,
            hytrans_model_id=session.hytrans_model_id, api_fingerprint="other-fp",
        )
        self.assertNotEqual(session.cache_key("text"), changed.cache_key("text"))

    def test_static_screen_skips_ocr_and_translation_after_first_cycle(self):
        self.manager.image = _frame(1)
        self.start_ready()
        self.begin_cycle_to_capture()
        self.run_all_translations()
        block_ids = [block.id for block in self.controller.blocks]
        frames_before = len([r for r in self.client.records if r["kind"] == "frame"])
        clears_before = len([r for r in self.client.records if r["kind"] == "clear"])
        self.assertEqual(self.recognizer_calls, 1)
        for _ in range(3):
            self.begin_cycle_to_capture()
        self.assertEqual(self.recognizer_calls, 1)
        self.assertEqual(self.runner.submitted.count(OCR_TASK_KEY), 4)
        self.assertEqual(self.runner.submitted.count(TRANSLATE_TASK_KEY), 3)
        self.assertEqual([block.id for block in self.controller.blocks], block_ids)
        self.assertTrue(all(block.translation for block in self.controller.blocks))
        frames_after = len([r for r in self.client.records if r["kind"] == "frame"])
        self.assertEqual(frames_after, frames_before)
        self.assertEqual(len([r for r in self.client.records if r["kind"] == "clear"]), clears_before)

    def test_minor_frame_noise_is_skipped_without_dropping_translations(self):
        self.manager.image = _frame(1)
        self.start_ready()
        self.begin_cycle_to_capture()
        self.run_all_translations()
        noisy = _frame(1).copy()
        for x in range(0, 400, 23):
            noisy.putpixel((x, 3), (252, 252, 252))
        self.manager.image = noisy
        self.begin_cycle_to_capture()
        self.assertEqual(self.recognizer_calls, 1)
        self.assertTrue(all(block.translation for block in self.controller.blocks))
        self.assertEqual(len(self.controller.blocks), 3)

    def test_background_change_runs_ocr_but_similar_text_keeps_block_and_translation(self):
        self.recognized = [OcrLine("これは長いテスト文章ですね", PixelRect(20, 20, 300, 60), 0)]
        self.manager.image = _frame(1)
        self.start_ready()
        self.begin_cycle_to_capture()
        self.run_all_translations()
        block = self.controller.blocks[0]
        self.assertEqual(block.translation, "T[これは長いテスト文章ですね]")
        frames = len([r for r in self.client.records if r["kind"] == "frame"])
        clears = len([r for r in self.client.records if r["kind"] == "clear"])
        self.recognized = [OcrLine("これは長いテスト文章ですね。", PixelRect(20, 20, 300, 60), 0)]
        self.manager.image = _frame(2)
        self.begin_cycle_to_capture()
        self.assertEqual(self.recognizer_calls, 2)
        self.assertEqual(len(self.controller.blocks), 1)
        self.assertEqual(self.controller.blocks[0].id, block.id)
        self.assertEqual(self.controller.blocks[0].text, "これは長いテスト文章ですね")
        self.assertEqual(self.controller.blocks[0].translation, "T[これは長いテスト文章ですね]")
        self.assertNotIn(TRANSLATE_TASK_KEY, self.runner.jobs)
        self.assertEqual(self.runner.submitted.count(TRANSLATE_TASK_KEY), 1)
        self.assertEqual(len([r for r in self.client.records if r["kind"] == "frame"]), frames)
        self.assertEqual(len([r for r in self.client.records if r["kind"] == "clear"]), clears)

    def test_text_jitter_while_translation_pending_keeps_original_request_key(self):
        self.recognized = [OcrLine("これは長いテスト文章ですね", PixelRect(20, 20, 300, 60), 0)]
        self.manager.image = _frame(1)
        self.start_ready()
        self.begin_cycle_to_capture()
        self.assertIn(TRANSLATE_TASK_KEY, self.runner.jobs)
        block = self.controller.blocks[0]
        self.recognized = [OcrLine("これは長いテスト文章ですね!", PixelRect(20, 20, 300, 60), 0)]
        self.manager.image = _frame(2)
        self.begin_cycle_to_capture()
        self.assertEqual(self.controller.blocks[0].id, block.id)
        self.assertEqual(self.controller.blocks[0].text, "これは長いテスト文章ですね")
        self.assertEqual(self.runner.submitted.count(TRANSLATE_TASK_KEY), 1)
        self.assertIn(TRANSLATE_TASK_KEY, self.runner.jobs)
        self.run_all_translations()
        self.assertEqual(self.controller.blocks[0].translation, "T[これは長いテスト文章ですね]")
        self.assertEqual(self.runner.submitted.count(TRANSLATE_TASK_KEY), 1)

    def test_retry_state_survives_similar_text_recognition(self):
        self.recognized = [OcrLine("これは長いテスト文章ですね", PixelRect(20, 20, 300, 60), 0)]
        self.manager.image = _frame(1)
        self.start_ready()
        self.begin_cycle_to_capture()
        self.controller._translator = mock_translator_failing
        self.runner.run(TRANSLATE_TASK_KEY)
        block = self.controller.blocks[0]
        self.assertEqual(block.translation_state, "retry")
        self.assertEqual(block.retry_count, 1)
        self.recognized = [OcrLine("これは長いテスト文章ですね。", PixelRect(20, 20, 300, 60), 0)]
        self.manager.image = _frame(2)
        self.begin_cycle_to_capture()
        self.assertEqual(self.controller.blocks[0].id, block.id)
        self.assertEqual(self.controller.blocks[0].translation_state, "retry")
        self.assertEqual(self.controller.blocks[0].retry_count, 1)
        self.assertNotIn(TRANSLATE_TASK_KEY, self.runner.jobs)

    def test_changed_number_and_short_text_create_new_blocks_and_translations(self):
        self.recognized = [OcrLine("Room 101 is ready now", PixelRect(20, 20, 300, 60), 0)]
        self.manager.image = _frame(1)
        self.start_ready()
        self.begin_cycle_to_capture()
        self.run_all_translations()
        first_id = self.controller.blocks[0].id
        self.recognized = [OcrLine("Room 102 is ready now", PixelRect(20, 20, 300, 60), 0)]
        self.manager.image = _frame(2)
        self.begin_cycle_to_capture()
        self.assertNotEqual(self.controller.blocks[0].id, first_id)
        self.assertEqual(self.controller.blocks[0].text, "Room 102 is ready now")
        self.assertIn(TRANSLATE_TASK_KEY, self.runner.jobs)
        self.run_all_translations()
        self.assertEqual(self.controller.blocks[0].translation, "T[Room 102 is ready now]")
        self.assertEqual(self.runner.submitted.count(TRANSLATE_TASK_KEY), 2)
        self.recognized = [OcrLine("はい", PixelRect(20, 20, 300, 60), 0)]
        self.manager.image = _frame(3)
        self.begin_cycle_to_capture()
        self.assertEqual(self.controller.blocks[0].text, "はい")
        self.recognized = [OcrLine("いいえ", PixelRect(20, 20, 300, 60), 0)]
        self.manager.image = _frame(4)
        self.begin_cycle_to_capture()
        self.assertEqual(self.controller.blocks[0].text, "いいえ")
        self.run_all_translations()
        self.assertEqual(self.runner.submitted.count(TRANSLATE_TASK_KEY), 4)

    def test_empty_ocr_result_clears_and_later_identical_empty_frames_skip(self):
        self.manager.image = _frame(1)
        self.start_ready()
        self.begin_cycle_to_capture()
        self.run_all_translations()
        self.assertEqual(len(self.controller.blocks), 3)
        self.recognized = []
        self.manager.image = _frame(2)
        self.begin_cycle_to_capture()
        self.assertEqual(self.controller.blocks, ())
        self.assertEqual(self.last("clear")["seq"], self.client._seq)
        self.assertEqual(self.recognizer_calls, 2)
        frames = len([r for r in self.client.records if r["kind"] == "frame"])
        self.begin_cycle_to_capture()
        self.assertEqual(self.recognizer_calls, 2)
        self.assertEqual(self.controller.blocks, ())
        self.assertEqual(len([r for r in self.client.records if r["kind"] == "frame"]), frames)

    def test_similar_text_at_two_positions_is_not_merged_globally(self):
        self.recognized = [
            OcrLine("同じ選択肢です", PixelRect(20, 20, 220, 60), 0),
            OcrLine("同じ選択肢です", PixelRect(20, 200, 220, 240), 1),
        ]
        self.manager.image = _frame(1)
        self.start_ready()
        self.begin_cycle_to_capture()
        self.run_all_translations()
        ids = [block.id for block in self.controller.blocks]
        self.recognized = [
            OcrLine("同じ選択肢です。", PixelRect(20, 20, 220, 60), 0),
            OcrLine("同じ選択肢です!", PixelRect(20, 200, 220, 240), 1),
        ]
        self.manager.image = _frame(2)
        self.begin_cycle_to_capture()
        self.assertEqual([block.id for block in self.controller.blocks], ids)
        self.assertEqual({block.text for block in self.controller.blocks}, {"同じ選択肢です"})
        self.assertEqual(self.runner.submitted.count(TRANSLATE_TASK_KEY), 1)
        self.assertEqual(len(self.controller.blocks), 2)

    def test_region_filter_change_resets_image_baseline(self):
        class Filter:
            def admits(self, local, full):
                return local.top >= 100

        self.manager.image = _frame(1)
        self.start_ready()
        self.begin_cycle_to_capture()
        self.run_all_translations()
        self.assertEqual(self.recognizer_calls, 1)
        self.controller.set_region_filter(Filter())
        self.assertIsNone(self.controller._last_ocr_image)
        self.begin_cycle_to_capture()
        self.assertEqual(self.recognizer_calls, 2)
        self.assertEqual([block.text for block in self.controller.blocks], ["中央の台詞です", "下の選択肢です"])
        self.assertEqual(self.runner.submitted.count(TRANSLATE_TASK_KEY), 3)
        self.controller.set_region_filter(None)
        self.begin_cycle_to_capture()
        self.assertEqual(self.recognizer_calls, 3)
        self.assertEqual(len(self.controller.blocks), 3)
        self.assertEqual(self.runner.submitted.count(TRANSLATE_TASK_KEY), 3)
        # After resetting the baseline once, a static frame is skipped again.
        self.begin_cycle_to_capture()
        self.assertEqual(self.recognizer_calls, 3)

    def test_capture_failure_discards_image_baseline(self):
        self.manager.image = _frame(1)
        self.start_ready()
        self.begin_cycle_to_capture()
        self.run_all_translations()
        self.assertEqual(self.recognizer_calls, 1)
        self.manager.fail = RuntimeError("capture boom")
        self.controller._begin_cycle()
        self.client.ack(self.last("hide_for_capture"), status={"hidden": True})
        self.runner.run(CAPTURE_TASK_KEY)
        self.client.ack(self.last("resume_after_capture"), status={"hidden": False})
        self.assertIsNone(self.controller._last_ocr_image)
        self.manager.fail = None
        self.begin_cycle_to_capture()
        self.assertEqual(self.recognizer_calls, 2)
        self.assertEqual(len(self.controller.blocks), 3)
        self.assertEqual(self.runner.submitted.count(TRANSLATE_TASK_KEY), 3)

    def test_pending_snapshot_and_waiting_translation_continue_on_skip(self):
        self.manager.image = _frame(1)
        self.start_ready()
        self.begin_cycle_to_capture()
        # A translation that is still pending when OCR is skipped must keep its job.
        self.assertIn(TRANSLATE_TASK_KEY, self.runner.jobs)
        self.begin_cycle_to_capture()
        self.assertEqual(self.recognizer_calls, 1)
        self.assertIn(TRANSLATE_TASK_KEY, self.runner.jobs)
        self.run_all_translations()
        self.assertTrue(all(block.translation for block in self.controller.blocks))
        # A pending snapshot flush is still delivered after a skipped OCR cycle.
        self.controller._cycle_timer.stop()
        self.controller._cycle_scheduled = False
        self.controller._begin_cycle()
        self.client.ack(self.last("hide_for_capture"), status={"hidden": True})
        self.runner.run(CAPTURE_TASK_KEY)
        self.client.ack(self.last("resume_after_capture"), status={"hidden": False})
        self.controller._snapshot_pending = True
        frames = len([r for r in self.client.records if r["kind"] == "frame"])
        self.runner.run(OCR_TASK_KEY)
        self.assertEqual(self.recognizer_calls, 1)
        self.assertFalse(self.controller._snapshot_pending)
        self.assertEqual(len([r for r in self.client.records if r["kind"] == "frame"]), frames + 1)
        self.assertNotIn(TRANSLATE_TASK_KEY, self.runner.jobs)

    def test_failed_snapshot_is_retried_after_a_successful_ocr_cycle(self):
        self.manager.image = _frame(1)
        self.start_ready()
        self.begin_cycle_to_capture()
        self.run_all_translations()
        frames = len([r for r in self.client.records if r["kind"] == "frame"])
        translations = self.runner.submitted.count(TRANSLATE_TASK_KEY)
        # Reach the OCR task of the second cycle, then fail a forced send so the
        # resume acknowledgement cannot consume the retry first.
        self.controller._cycle_timer.stop()
        self.controller._cycle_scheduled = False
        self.controller._begin_cycle()
        self.client.ack(self.last("hide_for_capture"), status={"hidden": True})
        self.manager.image = _frame(2)
        self.runner.run(CAPTURE_TASK_KEY)
        self.client.ack(self.last("resume_after_capture"), status={"hidden": False})
        self.assertIn(OCR_TASK_KEY, self.runner.jobs)
        self.client.frame_result = None
        self.controller._send_snapshot(force=True)
        self.assertTrue(self.controller._snapshot_pending)
        self.assertEqual(len([r for r in self.client.records if r["kind"] == "frame"]), frames)
        self.client.frame_result = "auto"
        self.runner.run(OCR_TASK_KEY)
        self.assertFalse(self.controller._snapshot_pending)
        self.assertEqual(len([r for r in self.client.records if r["kind"] == "frame"]), frames + 1)
        self.assertEqual(self.runner.submitted.count(TRANSLATE_TASK_KEY), translations)

    def test_numeric_punctuation_changes_create_new_blocks_and_translations(self):
        texts = ("1.5초", "15초", "-5도", "5도")
        self.manager.image = _frame(1)
        self.start_ready()
        previous_id = None
        for index, text in enumerate(texts, start=1):
            if index > 1:
                self.manager.image = _frame(index)
            self.recognized = [OcrLine(text, PixelRect(20, 20, 300, 60), 0)]
            self.begin_cycle_to_capture()
            block = self.controller.blocks[0]
            self.assertEqual(block.text, text)
            self.assertNotEqual(block.id, previous_id)
            self.assertIn(TRANSLATE_TASK_KEY, self.runner.jobs)
            self.run_all_translations()
            self.assertEqual(block.translation, f"T[{text}]")
            self.assertEqual(
                {item["text"] for item in self.last("frame")["items"]},
                {f"T[{text}]"},
            )
            previous_id = block.id
        self.assertEqual(self.recognizer_calls, 4)
        self.assertEqual(self.runner.submitted.count(TRANSLATE_TASK_KEY), 4)

    def test_restart_forgets_previous_ocr_baseline(self):
        self.manager.image = _frame(1)
        self.start_ready()
        self.begin_cycle_to_capture()
        self.run_all_translations()
        self.assertEqual(self.recognizer_calls, 1)
        self.controller.stop("restart")
        self.assertIsNone(self.controller._last_ocr_image)
        self.controller._last_ocr_image = _frame(1)
        self.assertTrue(self.controller.start(TARGET, self.session))
        self.assertIsNone(self.controller._last_ocr_image)

    def test_late_ocr_callback_after_stop_does_not_establish_baseline(self):
        self.manager.image = _frame(1)
        self.start_ready()
        self.controller._cycle_timer.stop()
        self.controller._cycle_scheduled = False
        self.controller._begin_cycle()
        self.client.ack(self.last("hide_for_capture"), status={"hidden": True})
        self.runner.run(CAPTURE_TASK_KEY)
        self.client.ack(self.last("resume_after_capture"), status={"hidden": False})
        queued = dict(self.runner.jobs)
        self.controller.stop("stop during OCR")
        self.runner.jobs = queued
        for key in list(self.runner.jobs):
            self.runner.run(key)
        self.assertIsNone(self.controller._last_ocr_image)
        self.assertEqual(self.controller.blocks, ())

    def test_filter_change_during_ocr_discards_result_and_recycles(self):
        class Filter:
            def admits(self, local, full):
                return local.top >= 100

        self.manager.image = _frame(1)
        self.start_ready()
        self.controller._cycle_timer.stop()
        self.controller._cycle_scheduled = False
        self.controller._begin_cycle()
        self.client.ack(self.last("hide_for_capture"), status={"hidden": True})
        self.runner.run(CAPTURE_TASK_KEY)
        self.client.ack(self.last("resume_after_capture"), status={"hidden": False})
        self.assertEqual(self.recognizer_calls, 0)
        self.controller.set_region_filter(Filter())
        self.runner.run(OCR_TASK_KEY)
        self.assertEqual(self.recognizer_calls, 1)
        self.assertEqual(self.controller.blocks, ())
        self.assertIsNone(self.controller._last_ocr_image)
        self.assertTrue(self.controller._cycle_scheduled or self.controller._cycle_timer.isActive())

    def test_window_translation_only_move_keeps_baseline_context(self):
        self.manager.image = _frame(1)
        self.start_ready()
        self.begin_cycle_to_capture()
        self.run_all_translations()
        context = self.controller._last_ocr_context
        self.assertIsNotNone(context)
        self.assertEqual(self.recognizer_calls, 1)
        before_frames = len([r for r in self.client.records if r["kind"] == "frame"])
        before_bounds = tuple(self.last("frame")["bounds"])
        before_rects = {
            item["id"]: tuple(item["rect"]) for item in self.last("frame")["items"]
        }
        before_blocks = [(block.id, block.text, block.translation) for block in self.controller.blocks]
        self.geometry = _geometry(left=60)
        self.controller._poll_geometry()
        self.assertEqual(self.controller._last_ocr_context, context)
        self.assertIsNotNone(self.controller._last_ocr_image)
        self.assertEqual(len(self.controller.blocks), len(before_blocks))
        self.assertEqual(
            [(block.id, block.text, block.translation) for block in self.controller.blocks],
            before_blocks,
        )
        self.assertEqual(len([r for r in self.client.records if r["kind"] == "frame"]), before_frames + 1)
        moved = self.last("frame")
        self.assertEqual(
            tuple(moved["bounds"]),
            (before_bounds[0] + 60, before_bounds[1], before_bounds[2] + 60, before_bounds[3]),
        )
        moved_rects = {item["id"]: tuple(item["rect"]) for item in moved["items"]}
        self.assertEqual(set(moved_rects), set(before_rects))
        for block_id, rect in before_rects.items():
            self.assertEqual(
                moved_rects[block_id], (rect[0] + 60, rect[1], rect[2] + 60, rect[3]),
            )
        frames_after_move = len([r for r in self.client.records if r["kind"] == "frame"])
        self.begin_cycle_to_capture()
        self.assertEqual(self.recognizer_calls, 1)
        self.assertEqual(self.runner.submitted.count(TRANSLATE_TASK_KEY), 3)
        self.assertEqual(
            len([r for r in self.client.records if r["kind"] == "frame"]), frames_after_move,
        )


    def test_stop_sets_session_cancelled_event(self):
        self.start_ready()
        self.assertFalse(self.session.cancelled.is_set())
        self.controller.stop()
        self.assertTrue(self.session.cancelled.is_set())

    def test_dpi_display_signature_change_restarts_verification_even_if_geometry_same(self):
        signature = [("sig", 1.0)]
        self.controller._display_signature_provider = lambda geo: signature[0]
        self.start_ready()
        signature[0] = ("sig", 1.25)
        self.controller._poll_geometry()
        self.assertFalse(self.controller._verification_ready)
        self.assertIsNotNone(self.controller._verify_frame_seq)
        self.assertEqual(self.client.records[-1]["kind"], "frame")

    def test_window_move_during_capture_discards_result_and_recaptures(self):
        self.start_ready()
        self.controller._cycle_timer.stop()
        self.controller._cycle_scheduled = False
        self.controller._begin_cycle()
        hide = self.last("hide_for_capture")
        self.client.ack(hide, status={"hidden": True})
        self.assertIn(CAPTURE_TASK_KEY, self.runner.jobs)
        self.geometry = _geometry(left=60)
        self.controller._poll_geometry()
        self.controller._begin_cycle() if False else None
        self.runner.run(CAPTURE_TASK_KEY)
        resume = self.last("resume_after_capture")
        self.client.ack(resume, status={"hidden": False})
        self.assertEqual(self.recognizer_calls, 0)
        self.assertFalse(self.controller._cycle_running)
        self.assertTrue(self.controller._cycle_scheduled or self.controller._cycle_timer.isActive())

    def test_failed_capture_status_with_image_is_not_passed_to_ocr(self):
        self.start_ready()
        self.controller._cycle_timer.stop()
        self.controller._cycle_scheduled = False
        self.controller._begin_cycle()
        hide = self.last("hide_for_capture")
        self.client.ack(hide, status={"hidden": True})
        self.manager.status = "black_frame_suspected"
        self.runner.run(CAPTURE_TASK_KEY)
        self.client.ack(self.last("resume_after_capture"), status={"hidden": False})
        self.assertEqual(self.recognizer_calls, 0)
        self.assertEqual(self.controller._capture_failures, 1)
        self.assertTrue(self.controller.is_running)
        self.assertEqual(self.controller.blocks, ())

    def test_changed_capture_exclusion_evidence_invalidates_verification(self):
        from mekicopy_screen_capture import CaptureMode, CaptureVerificationKey
        self.start_ready()
        self.controller._verification_ready = True
        self.controller._coordinator._mode = CaptureMode.EXCLUDED
        self.controller._coordinator._key = CaptureVerificationKey(
            generation=7, strategy="mss", windows=(("D1", 111),),
            display_signature=(("test-screen", 1.0),),
        )
        self.client.acknowledged.emit({
            "type": "ack", "generation": 7, "seq": 5000, "forType": "frame",
            "forSeq": 99999, "ok": True,
            "status": {"capture_exclusion": {
                "enabled": True, "ok": True,
                "windows": [{"device": "D1", "hwnd": 999, "affinity": 17, "ok": True}],
            }},
        })
        self.assertFalse(self.controller._verification_ready)
        self.assertIsNotNone(self.controller._verify_frame_seq)


if __name__ == "__main__":
    unittest.main()
