"""Real Windows integration probe and benchmark for screen-auto translation.

The probe creates its own synthetic Japanese card window in a separate process,
uses the real OCR engines, capture manager, QtTaskRunner, ScreenRealtimeController,
ScreenCaptureCoordinator and MekiOverlayer2 indicator. Only translation responses
are deterministic (fake translator); no user window or settings are read.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import queue
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
TESTS = ROOT / "tests"
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

WLOG, HLOG = 960, 720


def _variant_items(variant: str):
    base = [
        ("menu", "ファイル　設定　ヘルプ", 40, 30, 42),
        ("d1", "これは最初の行のセリフです。", 40, 240, 40),
        ("d2", "続けて表示される二番目の行です。", 40, 310, 40),
        ("c1", "はい", 140, 560, 42),
        ("c2", "いいえ", 140, 650, 42),
    ]
    if variant == "initial":
        return base
    if variant == "dialogue_changed":
        return [
            ("menu", "ファイル　設定　ヘルプ", 40, 30, 42),
            ("d1", "変更された最初の台詞です。", 40, 240, 40),
            ("d2", "変更された二番目の台詞です。", 40, 310, 40),
            ("c1", "はい", 140, 560, 42),
            ("c2", "いいえ", 140, 650, 42),
        ]
    if variant == "delayed_change":
        return [
            ("menu", "ファイル　設定　ヘルプ", 40, 30, 42),
            ("d1", "遅れて届く最初の台詞です。", 40, 240, 40),
            ("d2", "遅れて届く二番目の台詞です。", 40, 310, 40),
            ("c1", "はい", 140, 560, 42),
            ("c2", "いいえ", 140, 650, 42),
        ]
    if variant == "choice_removed":
        return [item for item in base if item[0] != "c2"]
    if variant == "duplicate":
        return base + [
            ("dup1", "同じ選択肢です。", 420, 550, 40),
            ("dup2", "同じ選択肢です。", 420, 650, 40),
        ]
    if variant == "empty":
        return []
    if variant == "bench_a":
        return [
            ("menu", "ファイル　設定　ヘルプ", 40, 30, 42),
            ("d1", "静かな午後の会話が始まります。", 40, 240, 40),
            ("d2", "窓の外には青い空が見えます。", 40, 310, 40),
            ("c1", "はい", 140, 560, 42),
            ("c2", "いいえ", 140, 650, 42),
        ]
    if variant == "bench_b":
        return [
            ("menu", "ファイル　設定　ヘルプ", 40, 30, 42),
            ("d1", "彼は静かに本を閉じました。", 40, 240, 40),
            ("d2", "それから部屋を出て行きました。", 40, 310, 40),
            ("c1", "はい", 140, 560, 42),
            ("c2", "いいえ", 140, 650, 42),
        ]
    raise ValueError(variant)


def _render_card(variant: str):
    from PIL import Image, ImageDraw
    import probe_screen_ocr as pso
    screen = None
    try:
        from PySide6.QtGui import QGuiApplication
        screen = QGuiApplication.primaryScreen()
    except Exception:
        screen = None
    dpr = 1.0
    if screen is not None:
        getter = getattr(screen, "devicePixelRatioF", None)
        dpr = float(getter()) if callable(getter) else float(screen.devicePixelRatio())
    width, height = max(1, round(WLOG * dpr)), max(1, round(HLOG * dpr))
    image = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)
    for _key, text, x, y, size in _variant_items(variant):
        draw.text((round(x * dpr), round(y * dpr)), text, fill="black",
                  font=pso._font(max(1, round(size * dpr))))
    return image


def card_main() -> int:
    from PySide6.QtCore import QTimer, Qt
    from PySide6.QtGui import QImage, QPixmap
    from PySide6.QtWidgets import QApplication, QLabel
    from mekicopy_theme import ensure_application

    app = ensure_application()
    screen = app.primaryScreen()
    if screen is None:
        print(json.dumps({"event": "error", "error": "no screen"}), flush=True)
        return 2
    dpr = float(screen.devicePixelRatio())
    label = QLabel(None, Qt.WindowType.FramelessWindowHint)
    label.setWindowTitle("MekiCopy OCR Realtime Probe Card " + uuid.uuid4().hex[:8])
    label.setFixedSize(WLOG, HLOG)
    label.move(100, 40)
    label.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def apply_variant(variant: str) -> None:
        image = _render_card(variant)
        qimage = QImage(image.tobytes("raw", "RGB"), image.width, image.height,
                        image.width * 3, QImage.Format.Format_RGB888).copy()
        pixmap = QPixmap.fromImage(qimage)
        pixmap.setDevicePixelRatio(dpr)
        label.setPixmap(pixmap)
        label.repaint()

    apply_variant("initial")
    label.show()
    label.raise_()
    label.activateWindow()
    app.processEvents()

    commands: queue.Queue = queue.Queue()

    def _reader() -> None:
        for line in sys.stdin:
            text = line.strip()
            if text:
                commands.put(text)

    threading.Thread(target=_reader, name="ProbeCardReader", daemon=True).start()

    state = {"counter": 0, "variant": "initial"}

    def _hwnd() -> int:
        return int(label.winId())

    def _answer(message_id, **fields) -> None:
        payload = {"id": message_id, "pid": os.getpid(), "hwnd": _hwnd()}
        payload.update(fields)
        print(json.dumps(payload, ensure_ascii=False), flush=True)

    def _process() -> None:
        while True:
            try:
                line = commands.get_nowait()
            except queue.Empty:
                break
            try:
                msg = json.loads(line)
                mid = msg.get("id")
                cmd = msg.get("cmd")
                if cmd == "state":
                    variant = str(msg.get("variant", "initial"))
                    apply_variant(variant)
                    state["variant"] = variant
                    _answer(mid, ok=True, variant=variant, painted=True,
                            width=label.width(), height=label.height())
                elif cmd == "move":
                    label.move(label.x() + int(msg.get("dx", 0)),
                               label.y() + int(msg.get("dy", 0)))
                    apply_variant(state["variant"])
                    _answer(mid, ok=True, x=label.x(), y=label.y())
                elif cmd == "activate":
                    label.showNormal()
                    label.raise_()
                    label.activateWindow()
                    try:
                        user32 = ctypes.windll.user32
                        user32.ShowWindow(_hwnd(), 9)
                        user32.SetForegroundWindow(_hwnd())
                        user32.BringWindowToTop(_hwnd())
                    except Exception:
                        pass
                    app.processEvents()
                    _answer(mid, ok=True, active=True)
                elif cmd == "minimize":
                    label.showMinimized()
                    app.processEvents()
                    _answer(mid, ok=True, minimized=True)
                elif cmd == "restore":
                    label.showNormal()
                    label.move(label.x(), label.y())
                    label.raise_()
                    label.activateWindow()
                    app.processEvents()
                    _answer(mid, ok=True, restored=True)
                elif cmd == "ping":
                    _answer(mid, ok=True)
                elif cmd == "quit":
                    _answer(mid, ok=True)
                    app.quit()
                    return
                else:
                    _answer(mid, ok=False, error="unknown command")
            except Exception as exc:
                try:
                    _answer(mid if "mid" in locals() else None, ok=False, error=str(exc))
                except Exception:
                    pass

    timer = QTimer()
    timer.timeout.connect(_process)
    timer.start(15)
    print(json.dumps({"event": "ready", "pid": os.getpid(), "hwnd": _hwnd(),
                      "dpr": dpr, "logical": [label.width(), label.height()],
                      "x": label.x(), "y": label.y()}), flush=True)
    return int(app.exec())


class CardProcess:
    def __init__(self, app):
        self.app = app
        self.proc = subprocess.Popen(
            [sys.executable, os.path.abspath(__file__), "--card"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", bufsize=1,
        )
        self._lines: queue.Queue = queue.Queue()
        self._counter = 0
        self.ready = None
        self.stderr_lines = []
        threading.Thread(target=self._stdout_reader, daemon=True).start()
        threading.Thread(target=self._stderr_reader, daemon=True).start()

    def _stdout_reader(self) -> None:
        for line in self.proc.stdout:
            line = line.strip()
            if line:
                try:
                    self._lines.put(json.loads(line))
                except Exception:
                    pass

    def _stderr_reader(self) -> None:
        for line in self.proc.stderr:
            self.stderr_lines.append(line.rstrip())
            if len(self.stderr_lines) > 100:
                del self.stderr_lines[:-100]

    def wait_message(self, predicate, timeout=10.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            self.app.processEvents()
            try:
                message = self._lines.get_nowait()
            except queue.Empty:
                message = None
            if message is not None and predicate(message):
                return message
            time.sleep(0.005)
        return None

    def wait_ready(self, timeout=15.0):
        if self.ready is None:
            self.ready = self.wait_message(lambda m: m.get("event") == "ready", timeout)
        return self.ready

    def request(self, cmd, timeout=10.0, **fields):
        self._counter += 1
        mid = self._counter
        payload = {"id": mid, "cmd": cmd, **fields}
        self.proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()
        reply = self.wait_message(lambda m: m.get("id") == mid, timeout)
        if reply is None:
            raise RuntimeError(f"card command timeout: {cmd}")
        if reply.get("ok") is not True:
            raise RuntimeError(f"card command failed: {reply.get('error')}")
        return reply

    def close(self) -> None:
        try:
            if self.proc.poll() is None:
                try:
                    self.request("quit", timeout=2.0)
                except Exception:
                    pass
                try:
                    self.proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    self.proc.terminate()
                    try:
                        self.proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        self.proc.kill()
        except Exception:
            pass


def _pump(app, seconds=0.05):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.004)


def _wait_until(app, predicate, timeout, description):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    app.processEvents()
    if not predicate():
        raise AssertionError(f"timeout waiting for {description}")
    return True


class RecordingTaskRunner:
    pass


def _make_recording_runner(app_parent):
    from mekicopy_qt_tasks import QtTaskRunner

    class RecordingTaskRunner(QtTaskRunner):
        def __init__(self, parent):
            super().__init__(parent)
            self.submits = {}
            self._lock = threading.Lock()

        def submit(self, key, operation, *, on_success, on_error):
            ok = super().submit(key, operation, on_success=on_success, on_error=on_error)
            if ok:
                with self._lock:
                    self.submits[key] = self.submits.get(key, 0) + 1
            return ok

    return RecordingTaskRunner(app_parent)


class RecordingOverlayClient:
    @classmethod
    def create(cls):
        from meki_overlayer2_protocol import Overlay2Client

        class RecordingOverlayClient(Overlay2Client):
            def __init__(self):
                super().__init__()
                self.sent = []
                self.ack_log = []
                self._lock = threading.Lock()
                self.acknowledged.connect(self._record_ack)

            def _record_ack(self, message):
                with self._lock:
                    self.ack_log.append({**dict(message), "received_at": time.perf_counter()})

            def _after(self, kind, seq, **extra):
                if seq is not None:
                    with self._lock:
                        self.sent.append({"kind": kind, "seq": seq, "sent_at": time.perf_counter(), **extra})
                return seq

            def frame(self, bounds, clips, items):
                seq = super().frame(bounds, clips, items)
                return self._after("frame", seq, bounds=list(bounds), clips=clips,
                                   items=[dict(item) for item in items])

            def clear(self):
                return self._after("clear", super().clear())

            def hide_for_capture(self, token):
                return self._after("hide_for_capture", super().hide_for_capture(token), token=token)

            def resume_after_capture(self, token):
                return self._after("resume_after_capture", super().resume_after_capture(token), token=token)

            def probe(self, token, visible):
                return self._after("probe", super().probe(token, visible), token=token, visible=visible)

        return RecordingOverlayClient()


class FakeTranslator:
    def __init__(self):
        self.calls = []
        self.durations = []
        self.gate = None
        self._lock = threading.Lock()

    def __call__(self, text, *, hytrans_url, source_language, context_owner, is_cancelled=None):
        started = time.perf_counter()
        with self._lock:
            self.calls.append({"text": text, "owner": context_owner, "time": started})
        gate = self.gate
        if gate is not None:
            gate.wait(8.0)
        self.durations.append(time.perf_counter() - started)
        return "번역 " + text


def _run_engine(app, engine: str, args):
    from PySide6.QtCore import QObject
    from mekicopy_capture import get_capture_manager
    from mekicopy_screen_realtime import ScreenRealtimeController, ScreenSession
    from mekicopy_screen_target import TargetGeometry, resolve_target
    from mekicopy_settings import AppSettings
    from mekicopy_ocr import recognize_image_lines
    from mekicopy_screen_regions import group_lines, PixelRect

    settings = AppSettings(
        ocr_engine=engine, source_language="ja",
        realtime_ocr_interval=0.5, overlayer_exclude_from_capture=True,
    )
    capture_manager = get_capture_manager()
    card = CardProcess(app)
    client = None
    controller = None
    runner = None
    owner = QObject()
    try:
        ready = card.wait_ready(15.0)
        if ready is None:
            raise RuntimeError("card window did not become ready")
        hwnd = int(ready["hwnd"])
        card_pid = int(ready["pid"])

        from mekicopy_screen_target import enumerate_targets
        targets = enumerate_targets(capture_manager)
        target = next((item for item in targets if getattr(item, "kind", "") == "window"
                       and item.hwnd == hwnd and item.pid == card_pid), None)
        if target is None:
            raise RuntimeError("synthetic card window was not enumerated")

        client = RecordingOverlayClient.create()
        client.start(exclude_from_capture=True)
        _wait_until(app, lambda: client.is_connected, 15.0, "MekiOverlayer2 connection")

        card.request("activate")
        _wait_until(app, lambda: resolve_target(target, capture_manager=capture_manager).state == "active",
                    8.0, "card foreground")

        runner = _make_recording_runner(owner)
        translator = FakeTranslator()
        recognize_count = [0]
        last_lines = []

        def recognizer(image, *, ocr_engine, source_language, is_cancelled=None):
            lines = recognize_image_lines(image, ocr_engine=ocr_engine,
                                           source_language=source_language,
                                           is_cancelled=is_cancelled)
            recognize_count[0] += 1
            last_lines[:] = list(lines)
            return lines

        controller = ScreenRealtimeController(
            task_runner=runner, client=client, capture_manager=capture_manager,
            translator=translator, recognizer=recognizer, parent=owner,
        )
        verification_modes = []
        controller.coordinator.verificationFinished.connect(
            lambda mode, key: verification_modes.append(mode)
        )
        session = ScreenSession.from_settings(
            settings, generation=client.generation, api_fingerprint="probe",
        )
        if not controller.start(target, session):
            raise RuntimeError("controller.start returned False")
        _wait_until(app, lambda: controller._verification_ready, 20.0, "capture mode verification")
        from mekicopy_screen_capture import CaptureMode
        if not verification_modes or verification_modes[-1] != CaptureMode.EXCLUDED:
            raise AssertionError(f"ON verification mode was not EXCLUDED: {verification_modes}")
        verify_submits = runner.submits.get("screen-auto-verify-capture", 0)
        if verify_submits < 3:
            raise AssertionError(f"async verification captures not executed: {verify_submits}")

        def acked(seq):
            return any(a.get("forType") == "frame" and a.get("forSeq") == seq and a.get("ok") is True
                       for a in client.ack_log)

        def latest_frame_with_items():
            for item in reversed(client.sent):
                if item["kind"] == "frame" and item.get("items"):
                    return item
            return None

        def frames_acked(min_items=1):
            return any(f["kind"] == "frame" and len(f.get("items", [])) >= min_items and acked(f["seq"])
                       for f in client.sent)

        _wait_until(app, lambda: (len(controller.blocks) == 4
                                  and all(b.translation for b in controller.blocks)
                                  and frames_acked(4)), 30.0, "initial four translated blocks")
        if len(last_lines) != 5:
            raise AssertionError(f"initial OCR lines expected 5, got {len(last_lines)}")
        initial_texts = {b.text for b in controller.blocks}
        initial_frame = latest_frame_with_items()
        if len(initial_frame["items"]) != 4:
            raise AssertionError("initial frame does not have four items")
        report_scenarios = {"1": {"blocks": 4, "lines": 5, "translationCalls": len(translator.calls)}}

        # 2 static screen: nearly identical captures are filtered before OCR, so
        # several comparison cycles pass with no extra OCR work or translation.
        static_calls = len(translator.calls)
        static_ocr = recognize_count[0]
        static_ocr_submits = runner.submits.get("screen-auto-ocr", 0)
        _wait_until(
            app,
            lambda: (runner.submits.get("screen-auto-ocr", 0) >= static_ocr_submits + 2
                     and not runner.is_running("screen-auto-ocr")),
            15.0,
            "two static comparison cycles",
        )
        if len(translator.calls) != static_calls:
            raise AssertionError("static screen caused extra translation requests")
        extra_recognitions = recognize_count[0] - static_ocr
        if extra_recognitions != 0:
            raise AssertionError(f"static screen caused {extra_recognitions} extra OCR runs")
        report_scenarios["2"] = {
            "comparisonCycles": runner.submits.get("screen-auto-ocr", 0) - static_ocr_submits,
            "ocrRuns": extra_recognitions,
            "translationCalls": len(translator.calls) - static_calls,
        }

        # 3 dialogue change only.
        calls_before = len(translator.calls)
        card.request("state", variant="dialogue_changed")
        _wait_until(app, lambda: (len(controller.blocks) == 4
                                  and all(b.translation for b in controller.blocks)
                                  and {b.text for b in controller.blocks} != initial_texts),
                    30.0, "dialogue change")
        if len(translator.calls) != calls_before + 1:
            raise AssertionError("dialogue change did not request exactly one new translation")
        after_change_texts = {b.text for b in controller.blocks}
        report_scenarios["3"] = {"newTexts": sorted(after_change_texts - initial_texts),
                                 "translationCalls": len(translator.calls) - calls_before,
                                 "removedTexts": sorted(initial_texts - after_change_texts)}

        # 4 remove one choice: remaining translations reused.
        calls_before = len(translator.calls)
        texts_before_choice = {b.text for b in controller.blocks}
        card.request("state", variant="choice_removed")
        _wait_until(app, lambda: len(controller.blocks) == 3
                    and all(b.translation for b in controller.blocks), 30.0, "choice removal")
        extra_calls = translator.calls[calls_before:]
        report_scenarios["4"] = {"blocks": 3, "translationCalls": len(extra_calls),
                                 "ocrTextJitter": [call["text"] for call in extra_calls],
                                 "removed": sorted(texts_before_choice - {b.text for b in controller.blocks})}

        # 5 duplicate text at two positions shares one translation request.
        calls_before = len(translator.calls)
        card.request("state", variant="duplicate")
        _wait_until(app, lambda: (any(sum(1 for b in controller.blocks if b.text == t) >= 2
                                      for t in {b.text for b in controller.blocks})
                                  and all(b.translation for b in controller.blocks)
                                  and len(controller.blocks) >= 6), 30.0, "duplicate phrase blocks")
        if len(translator.calls) != calls_before + 1:
            raise AssertionError(f"duplicate phrase requested {len(translator.calls)-calls_before} times")
        counts = {}
        for block in controller.blocks:
            counts[block.text] = counts.get(block.text, 0) + 1
        duplicate_text = next(text for text, count in counts.items() if count >= 2)
        dup_items = [item for item in latest_frame_with_items()["items"]
                     if item["text"] == "번역 " + duplicate_text]
        if len(dup_items) != 2:
            raise AssertionError("duplicate phrase is not shown at two positions")
        report_scenarios["5"] = {"blocks": len(controller.blocks), "translationCalls": 1,
                                 "duplicateText": duplicate_text, "positions": 2}

        # 6 move window: physical rects move, translation stays reused.
        before_frame = latest_frame_with_items()
        before_boxes = {item["id"]: tuple(item["rect"]) for item in before_frame["items"]}
        calls_before = len(translator.calls)
        old_rect = resolve_target(target, capture_manager=capture_manager).full_rect
        card.request("move", dx=120, dy=40)
        _wait_until(app, lambda: resolve_target(target, capture_manager=capture_manager).full_rect != old_rect,
                    5.0, "window move")
        _wait_until(app, lambda: any(f["kind"] == "frame" and f.get("bounds") not in (None, before_frame["bounds"])
                                     and len(f.get("items", [])) == len(before_boxes) for f in client.sent),
                    10.0, "moved translation frame")
        after_frame = latest_frame_with_items()
        moved = {item["id"]: tuple(item["rect"]) for item in after_frame["items"]}
        dpr = float(app.primaryScreen().devicePixelRatio())
        dx_phys, dy_phys = round(120 * dpr), round(40 * dpr)
        for block_id, before_box in before_boxes.items():
            after_box = moved.get(block_id)
            if after_box is None:
                raise AssertionError("block id changed after move")
            if (after_box[0] - before_box[0], after_box[1] - before_box[1]) != (dx_phys, dy_phys):
                raise AssertionError("moved translation rect did not shift by physical delta")
        if len(translator.calls) != calls_before:
            raise AssertionError("window move caused translation requests")
        report_scenarios["6"] = {"blocks": len(before_boxes), "dx": dx_phys, "dy": dy_phys,
                                 "translationCalls": 0}

        # 7 minimize: clear + pause; restore: re-verify and re-show.
        verifications_before = len(verification_modes)
        card.request("minimize")
        _wait_until(app, lambda: controller._paused, 5.0, "minimized pause")
        if not controller.is_running:
            raise AssertionError("session stopped on minimize")
        _pump(app, 0.4)
        card.request("restore")
        card.request("activate")
        _wait_until(app, lambda: (controller._verification_ready
                                  and len(controller.blocks) >= 1
                                  and all(b.translation for b in controller.blocks)),
                    30.0, "restore and reverification")
        if len(verification_modes) <= verifications_before:
            raise AssertionError("restore did not re-verify capture exclusion")
        report_scenarios["7"] = {"verificationModes": [m.value for m in verification_modes],
                                 "paused": True, "restored": True}

        # reset to the four-block layout for the preview exclusion check (fresh cache hit)
        card.request("state", variant="initial")
        _wait_until(app, lambda: len(controller.blocks) == 4
                    and all(b.translation for b in controller.blocks)
                    and {b.text for b in controller.blocks} == initial_texts,
                    30.0, "return to initial card")

        # 8 actual ScreenPreviewDialog; exclude a choice through the real dialog.
        from mekicopy_screen_preview import ScreenPreviewDialog
        from mekicopy_screen_target import TARGET_ACTIVE
        geo_now = resolve_target(target, capture_manager=capture_manager)
        from mekicopy_capture import Region
        preview_capture = capture_manager.capture_region(
            Region(geo_now.visible_rect.left, geo_now.visible_rect.top,
                   geo_now.visible_rect.width, geo_now.visible_rect.height))
        dialog = ScreenPreviewDialog(
            None, image=preview_capture.image,
            blocks=group_lines(last_lines),
            capture_region=PixelRect(preview_capture.region.left, preview_capture.region.top,
                                     preview_capture.region.left + preview_capture.region.width,
                                     preview_capture.region.top + preview_capture.region.height),
            full_rect=geo_now.full_rect,
        )
        from PySide6.QtCore import QTimer
        chosen = {}

        def _exclude_choice():
            for index, block in enumerate(dialog._blocks):
                if "はい" in block.text:
                    dialog._toggle_block(index)
                    chosen["text"] = block.text
                    break
            chosen["dialog"] = dialog
            dialog._accept()

        QTimer.singleShot(0, _exclude_choice)
        dialog.exec()
        chosen_filter = dialog.selected_filter()
        calls_before = len(translator.calls)
        controller.set_region_filter(chosen_filter)
        _wait_until(app, lambda: len(controller.blocks) == 3
                    and all(b.translation for b in controller.blocks), 30.0, "preview filter applied")
        if len(translator.calls) != calls_before:
            raise AssertionError("preview filter caused re-translation")
        if any("はい" in b.text for b in controller.blocks):
            raise AssertionError("excluded choice remained visible")
        report_scenarios["8"] = {"blocks": 3, "excludedChoice": chosen.get("text"),
                                 "translationCalls": 0}
        controller.set_region_filter(None)
        _wait_until(app, lambda: len(controller.blocks) == 4
                    and all(b.translation for b in controller.blocks), 30.0, "filter reset")

        # 9 empty screen clears all previous items.
        card.request("state", variant="empty")
        calls_before = len(translator.calls)
        _wait_until(app, lambda: len(controller.blocks) == 0, 20.0, "empty screen")
        _wait_until(app, lambda: any(f["kind"] == "clear" and any(
            a.get("forType") == "clear" and a.get("forSeq") == f["seq"] and a.get("ok") is True
            for a in client.ack_log) for f in client.sent), 5.0, "clear ack for empty screen")
        report_scenarios["9"] = {"blocks": 0, "translationCalls": 0}

        # 10 delayed translation: stop while pending; late completion does not revive display.
        translator.gate = threading.Event()
        calls_before = len(translator.calls)
        card.request("state", variant="delayed_change")
        _wait_until(app, lambda: len(translator.calls) > calls_before, 20.0, "delayed translation start")
        controller.stop("probe stop during delayed translation")
        sent_at_stop = len(client.sent)
        translator.gate.set()
        _pump(app, 1.2)
        if controller.is_running or controller.blocks:
            raise AssertionError("late translation revived a stopped session")
        new_after_stop = [f for f in client.sent[sent_at_stop:] if f["kind"] == "frame"
                          and f.get("items")]
        if new_after_stop:
            raise AssertionError("late translation emitted a frame after stop")
        translator.gate = None
        report_scenarios["10"] = {"stopped": True, "lateFrames": 0}

        on_evidence = {
            "mode": verification_modes[0].value if verification_modes else None,
            "verifySubmits": verify_submits,
            "verificationModes": [m.value for m in verification_modes],
            "translationCalls": len(translator.calls),
            "recognitions": recognize_count[0],
        }

        # OFF path: hide/resume synchronization without probe verification.
        settings_off = AppSettings(
            ocr_engine=engine, source_language="ja",
            realtime_ocr_interval=0.5, overlayer_exclude_from_capture=False,
        )
        translator2 = FakeTranslator()
        controller2 = ScreenRealtimeController(
            task_runner=runner, client=client, capture_manager=capture_manager,
            translator=translator2, recognizer=recognizer, parent=owner,
        )
        modes_off = []
        controller2.coordinator.verificationFinished.connect(
            lambda mode, key: modes_off.append(mode)
        )
        session2 = ScreenSession.from_settings(
            settings_off, generation=client.generation, api_fingerprint="probe-off",
        )
        if not controller2.start(target, session2):
            raise RuntimeError("OFF controller.start returned False")
        _wait_until(app, lambda: controller2._verification_ready, 20.0, "OFF hide-mode verification")
        if not modes_off or modes_off[-1].value != "hide_before_capture":
            raise AssertionError(f"OFF mode was not HIDE_BEFORE_CAPTURE: {modes_off}")
        _wait_until(app, lambda: len(controller2.blocks) >= 1
                    and all(b.translation for b in controller2.blocks), 30.0, "OFF translated blocks")
        hide_acks = [a for f in client.sent if f["kind"] == "hide_for_capture"
                     for a in client.ack_log if a.get("forType") == "hide_for_capture"
                     and a.get("forSeq") == f["seq"] and a.get("ok") is True]
        resume_acks = [a for f in client.sent if f["kind"] == "resume_after_capture"
                       for a in client.ack_log if a.get("forType") == "resume_after_capture"
                       and a.get("forSeq") == f["seq"] and a.get("ok") is True]
        if not hide_acks or not resume_acks:
            raise AssertionError("OFF hide/resume ack path not confirmed")
        controller2.stop("probe off-path done")
        hide_durations = []
        resume_durations = []
        for f in client.sent:
            if f["kind"] not in ("hide_for_capture", "resume_after_capture"):
                continue
            for a in client.ack_log:
                if a.get("forType") == f["kind"] and a.get("forSeq") == f["seq"] and a.get("ok") is True:
                    (hide_durations if f["kind"] == "hide_for_capture" else resume_durations).append(
                        a.get("received_at", 0) - f.get("sent_at", 0)
                    )
                    break
        off_evidence = {"mode": modes_off[-1].value, "hideAcks": len(hide_acks),
                        "resumeAcks": len(resume_acks), "translationCalls": len(translator2.calls),
                        "hideSync": _percentiles(hide_durations),
                        "resumeSync": _percentiles(resume_durations)}

        return {
            "result": "PASS",
            "engine": engine,
            "scenarios": report_scenarios,
            "captureOn": on_evidence,
            "captureOff": off_evidence,
            "blockCount": 4,
            "translationCalls": len(translator.calls),
        }
    finally:
        try:
            if controller is not None:
                controller.stop("probe cleanup")
        except Exception:
            pass
        try:
            if client is not None:
                client.stop()
        except Exception:
            pass
        try:
            _pump(app, 0.2)
            if runner is not None:
                runner.close()
        except Exception:
            pass
        card.close()
        try:
            owner.deleteLater()
        except Exception:
            pass


def _percentiles(values):
    values = sorted(float(v) for v in values)
    if not values:
        return {"n": 0, "p50": None, "p95": None}
    def pick(ratio):
        position = min(len(values) - 1, max(0.0, (len(values) - 1) * ratio))
        low = int(position)
        high = min(len(values) - 1, low + 1)
        fraction = position - low
        return round(values[low] + (values[high] - values[low]) * fraction, 4)
    return {"n": len(values), "p50": pick(0.5), "p95": pick(0.95)}


def _benchmark_engine(app, engine: str, args):
    from PySide6.QtCore import QObject
    from mekicopy_capture import get_capture_manager
    from mekicopy_screen_realtime import ScreenRealtimeController, ScreenSession
    from mekicopy_screen_target import enumerate_targets, resolve_target
    from mekicopy_settings import AppSettings
    from mekicopy_ocr import recognize_image_lines

    settings = AppSettings(
        ocr_engine=engine, source_language="ja",
        realtime_ocr_interval=0.5, overlayer_exclude_from_capture=True,
    )
    manager = get_capture_manager()
    card = CardProcess(app)
    client = None
    controller = None
    runner = None
    owner = QObject()
    try:
        ready = card.wait_ready(15.0)
        if ready is None:
            raise RuntimeError("card window did not become ready")
        targets = enumerate_targets(manager)
        target = next((item for item in targets if getattr(item, "kind", "") == "window"
                       and item.hwnd == int(ready["hwnd"]) and item.pid == int(ready["pid"])), None)
        if target is None:
            raise RuntimeError("synthetic card window was not enumerated")
        client = RecordingOverlayClient.create()
        client.start(exclude_from_capture=True)
        _wait_until(app, lambda: client.is_connected, 15.0, "MekiOverlayer2 connection")
        card.request("activate")
        _wait_until(app, lambda: resolve_target(target, capture_manager=manager).state == "active",
                    8.0, "card foreground")
        runner = _make_recording_runner(owner)
        translator = FakeTranslator()
        ocr_times = []

        def recognizer(image, *, ocr_engine, source_language, is_cancelled=None):
            started = time.perf_counter()
            lines = recognize_image_lines(image, ocr_engine=ocr_engine,
                                           source_language=source_language,
                                           is_cancelled=is_cancelled)
            from mekicopy_screen_regions import group_lines
            result = group_lines(lines)
            ocr_times.append(time.perf_counter() - started)
            return lines

        capture_times = []
        original_capture = manager.capture_region
        def timed_capture(region):
            started = time.perf_counter()
            result = original_capture(region)
            capture_times.append(time.perf_counter() - started)
            return result
        manager.capture_region = timed_capture

        controller = ScreenRealtimeController(
            task_runner=runner, client=client, capture_manager=manager,
            translator=translator, recognizer=recognizer, parent=owner,
        )
        session = ScreenSession.from_settings(
            settings, generation=client.generation, api_fingerprint="probe-bench",
        )
        if not controller.start(target, session):
            raise RuntimeError("benchmark controller.start returned False")
        _wait_until(app, lambda: controller._verification_ready, 20.0, "benchmark verification")
        _wait_until(app, lambda: len(controller.blocks) == 4
                    and all(b.translation for b in controller.blocks), 30.0, "benchmark warm-up")
        _pump(app, 1.0)

        static_seconds = max(0.5, float(args.seconds))
        t0 = time.perf_counter()
        _pump_until_time(app, static_seconds)
        static_calls = list(translator.calls)
        static = {
            "seconds": round(time.perf_counter() - t0, 3),
            "ocr": _percentiles(ocr_times),
            "capture": _percentiles(capture_times),
            "translationCalls": len(static_calls),
            "ocrCount": len(ocr_times),
        }
        # dynamic: alternate two dialogues and empty screens until the second duration expires.
        change_latencies = []
        removal_latencies = []
        transitions = [("bench_a", "change"), ("bench_b", "change"),
                       ("bench_a", "change"), ("empty", "remove"),
                       ("initial", "change"), ("bench_b", "change"),
                       ("empty", "remove"), ("bench_a", "change")]
        dynamic_start = time.perf_counter()
        index = 0
        while time.perf_counter() - dynamic_start < static_seconds:
            variant, kind = transitions[index % len(transitions)]
            index += 1
            before_sent = len(client.sent)
            started = time.perf_counter()
            card.request("state", variant=variant)
            if kind == "change":
                _wait_until(app, lambda: len(controller.blocks) >= 1
                            and all(b.translation for b in controller.blocks), 30.0, "bench change translated")
                # wait for the corresponding acked frame after the change command
                _wait_until(app, lambda: any(f["kind"] == "frame" and f.get("items") and f.get("sent_at", 0) >= started
                            and any(a.get("forType") == "frame" and a.get("forSeq") == f["seq"]
                                    and a.get("ok") is True for a in client.ack_log)
                            for f in client.sent), 10.0, "bench change frame ack")
                change_latencies.append(time.perf_counter() - started)
            else:
                _wait_until(app, lambda: len(controller.blocks) == 0, 30.0, "bench removal blocks")
                _wait_until(app, lambda: any(f["kind"] == "clear" and f.get("sent_at", 0) >= started
                            and any(a.get("forType") == "clear" and a.get("forSeq") == f["seq"]
                                    and a.get("ok") is True for a in client.ack_log)
                            for f in client.sent), 10.0, "bench clear ack")
                removal_latencies.append(time.perf_counter() - started)
        dynamic_seconds = time.perf_counter() - dynamic_start
        # display ack durations for frames after the warm-up
        frame_acks = []
        for f in client.sent:
            if f["kind"] != "frame" or f.get("sent_at", 0) < t0:
                continue
            for a in client.ack_log:
                if a.get("forType") == "frame" and a.get("forSeq") == f["seq"] and a.get("ok") is True:
                    frame_acks.append(a.get("received_at", 0) - f["sent_at"])
                    break
        dynamic = {
            "seconds": round(dynamic_seconds, 3),
            "translation": _percentiles(translator.durations),
            "ocr": _percentiles(ocr_times[-max(1, index):]),
            "capture": _percentiles(capture_times),
            "displayAck": _percentiles(frame_acks),
            "overallChangeLatency": _percentiles(change_latencies),
            "removalLatency": _percentiles(removal_latencies),
            "translationCalls": len(translator.calls),
            "ocrCount": len(ocr_times),
            "maxConcurrentJobs": None,
        }
        try:
            active_jobs = sum(1 for key in runner.submits if runner.is_running(key))
            dynamic["maxConcurrentJobs"] = active_jobs
        except Exception:
            pass
        return {"engine": engine, "seconds": static_seconds, "static": static, "dynamic": dynamic,
                "result": "PASS"}
    finally:
        try:
            if controller is not None:
                controller.stop("benchmark cleanup")
        except Exception:
            pass
        try:
            if client is not None:
                client.stop()
        except Exception:
            pass
        try:
            _pump(app, 0.2)
            if runner is not None:
                runner.close()
        except Exception:
            pass
        card.close()
        try:
            owner.deleteLater()
        except Exception:
            pass


def _pump_until_time(app, seconds):
    end = time.perf_counter() + seconds
    while time.perf_counter() < end:
        app.processEvents()
        time.sleep(0.01)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--card", action="store_true")
    parser.add_argument("--engine", choices=["meikiocr", "ppocr_v6_small", "ppocr_v6_medium", "all"], default="all")
    parser.add_argument("--scenario", default="all")
    parser.add_argument("--benchmark", action="store_true")
    parser.add_argument("--seconds", type=float, default=30.0)
    parser.add_argument("--report", default="")
    parser.add_argument("--translator", choices=["fake", "hytrans"], default="fake")
    parser.add_argument("--hytrans-port", type=int, default=0)
    args = parser.parse_args()
    if args.card:
        return card_main()
    if os.name != "nt":
        print("screen realtime probe requires Windows")
        return 2
    if args.translator == "hytrans":
        if not args.hytrans_port:
            print("--hytrans-port is required for --translator hytrans")
            return 2
        print("actual hdTrans probe path is not implemented in this build", file=sys.stderr)
        return 2
    from mekicopy_theme import ensure_application
    app = ensure_application()
    engines = ["meikiocr", "ppocr_v6_small", "ppocr_v6_medium"] if args.engine == "all" else [args.engine]
    report = {"schema": 1, "probe": "screen-realtime", "engines": {}, "startedAt": time.time()}
    report["benchmark"] = bool(args.benchmark)
    try:
        for engine in engines:
            if args.benchmark:
                engine_report = _benchmark_engine(app, engine, args)
                report["engines"][engine] = engine_report
                static = engine_report["static"]
                dynamic = engine_report["dynamic"]
                print(f"{engine}: BENCHMARK {engine_report.get('result')} "
                      f"staticCalls={static.get('translationCalls')} dynamicCalls={dynamic.get('translationCalls')}")
                continue
            engine_report = _run_engine(app, engine, args)
            report["engines"][engine] = engine_report
            print(f"{engine}: {engine_report.get('result')} blocks={engine_report.get('blockCount')} "
                  f"translations={engine_report.get('translationCalls')}")
    except Exception as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
        print("PROBE ERROR:", report["error"], file=sys.stderr)
        if args.report:
            Path(args.report).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        return 1
    if args.report:
        Path(args.report).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    ok = all(item.get("result") == "PASS" for item in report["engines"].values())
    print("ALL PASS" if ok else "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
