"""Screen-auto realtime state: tracking, OCR scheduling, translation reuse and display."""
from __future__ import annotations

import math
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field

from PySide6.QtCore import QObject, QTimer, Signal

from mekicopy_ocr_dedup import frames_similar, texts_similar
from mekicopy_screen_regions import OcrLine, PixelRect, TextBlock, group_lines
from mekicopy_screen_target import (
    TARGET_ACTIVE,
    TARGET_DISPLAY_CHANGED,
    TARGET_GONE,
    TARGET_MINIMIZED,
    TARGET_WAITING_FOREGROUND,
    ScreenTarget,
    TargetGeometry,
    geometry_signature,
    resolve_target,
)
from mekicopy_screen_capture import CaptureMode, ScreenCaptureCoordinator, VERIFY_CAPTURE_TASK_KEY


SCREEN_OCR_ENGINES = ("meikiocr", "ppocr_v6_small", "ppocr_v6_medium")
CAPTURE_TASK_KEY = "screen-auto-capture"
OCR_TASK_KEY = "screen-auto-ocr"
TRANSLATE_TASK_KEY = "screen-auto-translate"
TARGET_POLL_INTERVAL_MS = 100


def _normalized(text: str) -> str:
    return " ".join(str(text).split())


@dataclass
class ScreenSession:
    session_id: str
    generation: int
    ocr_engine: str
    source_language: str
    hytrans_url: str
    hytrans_backend: str
    hytrans_model_id: str
    api_fingerprint: str
    target_language: str = "ko"
    interval: float = 1.0
    exclude_from_capture: bool = True
    settings_snapshot: dict = field(default_factory=dict)
    cancelled: threading.Event = field(default_factory=threading.Event)

    def is_cancelled(self) -> bool:
        return self.cancelled.is_set()

    def cache_key(self, text: str) -> tuple:
        return (
            self.hytrans_backend,
            self.hytrans_model_id,
            self.api_fingerprint,
            self.source_language,
            self.target_language,
            _normalized(text),
        )

    @classmethod
    def from_settings(cls, settings, *, generation: int, api_fingerprint: str) -> "ScreenSession":
        from mekicopy_realtime import normalize_interval

        return cls(
            session_id=str(uuid.uuid4()),
            generation=int(generation),
            ocr_engine=settings.ocr_engine,
            source_language=settings.source_language,
            hytrans_url=f"http://127.0.0.1:{settings.hytrans_port}",
            hytrans_backend=settings.hytrans_backend,
            hytrans_model_id=settings.hytrans_model_id,
            api_fingerprint=str(api_fingerprint),
            target_language="ko",
            interval=normalize_interval(settings.realtime_ocr_interval),
            exclude_from_capture=bool(settings.overlayer_exclude_from_capture),
            settings_snapshot={
                "ocr_engine": settings.ocr_engine,
                "source_language": settings.source_language,
                "hytrans_port": settings.hytrans_port,
                "hytrans_backend": settings.hytrans_backend,
                "hytrans_model_id": settings.hytrans_model_id,
                "realtime_ocr_interval": normalize_interval(settings.realtime_ocr_interval),
                "overlayer_exclude_from_capture": bool(settings.overlayer_exclude_from_capture),
            },
        )


@dataclass
class TrackedBlock:
    id: str
    text: str
    local_rect: PixelRect
    order: int
    translation: str | None = None
    translation_state: str = "pending"
    retry_count: int = 0
    next_attempt_at: float = 0.0


class ScreenTranslationCache:
    """A small LRU cache keyed without position or block id."""

    def __init__(self, max_entries: int = 512) -> None:
        self.max_entries = int(max_entries)
        self._entries: OrderedDict[tuple, str] = OrderedDict()

    def get(self, key: tuple) -> str | None:
        if key not in self._entries:
            return None
        self._entries.move_to_end(key)
        return self._entries[key]

    def put(self, key: tuple, value: str) -> None:
        self._entries[key] = value
        self._entries.move_to_end(key)
        while len(self._entries) > self.max_entries:
            self._entries.popitem(last=False)

    def __len__(self) -> int:
        return len(self._entries)

    def clear(self) -> None:
        self._entries.clear()


class _PreparedBlock:
    __slots__ = ("text", "rect", "order", "lines")

    def __init__(self, text: str, rect: PixelRect, order: int, lines) -> None:
        self.text = text
        self.rect = rect
        self.order = order
        self.lines = lines


def _block_order(block_id: str) -> int:
    try:
        return int(str(block_id).lstrip("b"))
    except ValueError:
        return 0


def _relative_clips(geometry: TargetGeometry) -> tuple:
    if geometry.full_rect is None:
        return ()
    origin = geometry.full_rect
    return tuple(sorted(
        (clip.device, (
            clip.rect.left - origin.left, clip.rect.top - origin.top,
            clip.rect.right - origin.left, clip.rect.bottom - origin.top,
        )) for clip in geometry.clips
    ))


def default_display_signature(geometry: TargetGeometry) -> tuple:
    signature = tuple(
        (monitor.device, monitor.rect.left, monitor.rect.top, monitor.rect.width, monitor.rect.height)
        for monitor in geometry.monitors
    )
    screens = []
    try:
        from PySide6.QtGui import QGuiApplication
        for screen in QGuiApplication.screens():
            ratio_getter = getattr(screen, "devicePixelRatioF", None)
            ratio = float(ratio_getter()) if callable(ratio_getter) else float(screen.devicePixelRatio())
            geometry_ = screen.geometry()
            screens.append((
                screen.name(), geometry_.x(), geometry_.y(), geometry_.width(),
                geometry_.height(), round(ratio, 3),
            ))
    except Exception:
        screens = []
    return signature + tuple(screens)


class ScreenRealtimeController(QObject):
    statusChanged = Signal(str)
    runningChanged = Signal(bool)
    stopped = Signal(str)
    blocksChanged = Signal()

    def __init__(
        self,
        *,
        task_runner,
        client,
        capture_manager=None,
        parent=None,
        translator=None,
        recognizer=None,
        resolver=None,
        display_signature_provider=None,
        region_filter=None,
    ) -> None:
        super().__init__(parent)
        self._region_filter = region_filter
        self._task_runner = task_runner
        self._client = client
        if capture_manager is None:
            from mekicopy_capture import get_capture_manager
            capture_manager = get_capture_manager()
        self._capture_manager = capture_manager
        if translator is None:
            from mekicopy_companions import request_screen_translation
            translator = request_screen_translation
        if recognizer is None:
            from mekicopy_ocr import recognize_image_lines
            recognizer = recognize_image_lines
        self._translator = translator
        self._recognizer = recognizer
        self._resolver = resolver or resolve_target
        self._display_signature_provider = display_signature_provider or default_display_signature
        self._coordinator = ScreenCaptureCoordinator(client, capture_manager, parent=self, task_runner=task_runner)
        self._coordinator.verificationFinished.connect(self._on_verification_finished)
        self._coordinator.capturePermitted.connect(self._on_capture_permitted)
        self._coordinator.captureFinished.connect(self._on_capture_finished)
        self._coordinator.captureFailed.connect(self._on_capture_failed)
        self._coordinator.captureDiscarded.connect(self._on_capture_discarded)
        self._coordinator.stopped.connect(self._on_coordinator_stopped)
        self._client.acknowledged.connect(self._on_client_ack)
        self._client.connectionChanged.connect(self._on_client_connection_changed)
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(TARGET_POLL_INTERVAL_MS)
        self._poll_timer.timeout.connect(self._poll_geometry)
        self._cycle_timer = QTimer(self)
        self._cycle_timer.setSingleShot(True)
        self._cycle_timer.timeout.connect(self._on_cycle_timer)
        self._running = False
        self._paused = False
        self._verification_ready = False
        self._session: ScreenSession | None = None
        self._target: ScreenTarget | None = None
        self._geometry: TargetGeometry | None = None
        self._blocks: dict[str, TrackedBlock] = {}
        self._next_block_number = 0
        self._translation_cache = ScreenTranslationCache()
        self._active_translation: dict | None = None
        self._translation_attempts: dict[str, int] = {}
        self._translation_retry_at: dict[str, float] = {}
        self._pending_text_since: dict[str, float] = {}
        self._epoch = 0
        self._cycle_running = False
        self._cycle_scheduled = False
        self._cycle_number = 0
        self._current_request: str | None = None
        self._capture_failures = 0
        self._last_snapshot_signature = None
        self._snapshot_pending = False
        self._verify_frame_seq: int | None = None
        self._verify_epoch: int | None = None
        self._status_text = ""
        self._suspended_state: str | None = None
        self._last_display_signature: tuple | None = None
        self._geometry_failure_count = 0
        self._capture_geometries: dict[str, TargetGeometry] = {}
        self._service_probe_needed = False
        self._last_ocr_image = None
        self._last_ocr_context: tuple | None = None
        self._filter_generation = 0

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def status_text(self) -> str:
        return self._status_text

    @property
    def blocks(self) -> tuple[TrackedBlock, ...]:
        return tuple(self._blocks.values())

    @property
    def coordinator(self) -> ScreenCaptureCoordinator:
        return self._coordinator

    def set_region_filter(self, region_filter) -> None:
        self._region_filter = region_filter
        self._filter_generation += 1
        self._reset_ocr_baseline()

    def _reset_ocr_baseline(self) -> None:
        self._last_ocr_image = None
        self._last_ocr_context = None

    def _ocr_context(self, geometry: TargetGeometry, strategy: object) -> tuple | None:
        full_rect = geometry.full_rect
        if full_rect is None:
            return None
        visible_rect = geometry.visible_rect
        region = None
        if visible_rect is not None:
            region = (
                visible_rect.left - full_rect.left,
                visible_rect.top - full_rect.top,
                visible_rect.width,
                visible_rect.height,
            )
        return (
            region,
            (full_rect.width, full_rect.height),
            _relative_clips(geometry),
            str(strategy or ""),
            self._filter_generation,
        )

    def has_pending_tasks(self) -> bool:
        try:
            return any(
                self._task_runner.is_running(key)
                for key in (
                    CAPTURE_TASK_KEY, OCR_TASK_KEY,
                    TRANSLATE_TASK_KEY, VERIFY_CAPTURE_TASK_KEY,
                )
            )
        except Exception:
            return False

    def _set_status(self, text: str) -> None:
        self._status_text = text
        self.statusChanged.emit(text)

    def start(self, target: ScreenTarget, session: ScreenSession) -> bool:
        if self._running:
            return False
        if session.ocr_engine not in SCREEN_OCR_ENGINES:
            self._set_status("Windows OCR은 화면 전체 번역에서 사용할 수 없습니다. MeikiOCR 또는 PP-OCRv6를 선택해 주세요.")
            return False
        if self.has_pending_tasks():
            self._set_status("이전 화면 전체 번역 작업이 아직 끝나지 않았습니다.")
            return False
        self._session = session
        self._target = target
        self._running = True
        self._paused = False
        self._verification_ready = False
        self._blocks = {}
        self._next_block_number = 0
        self._translation_cache = ScreenTranslationCache()
        self._active_translation = None
        self._translation_attempts = {}
        self._translation_retry_at = {}
        self._pending_text_since = {}
        self._epoch += 1
        self._cycle_running = False
        self._cycle_scheduled = False
        self._cycle_number = 0
        self._current_request = None
        self._capture_failures = 0
        self._last_snapshot_signature = None
        self._snapshot_pending = False
        self._verify_frame_seq = None
        self._verify_epoch = None
        self._geometry = None
        self._suspended_state = None
        self._last_display_signature = None
        self._geometry_failure_count = 0
        self._capture_geometries = {}
        self._service_probe_needed = False
        self._reset_ocr_baseline()
        self._poll_timer.start()
        self.runningChanged.emit(True)
        self._set_status("화면 전체 번역을 준비하는 중…")
        self._handle_geometry(self._resolve_geometry(), initial=True)
        return True

    def stop(self, reason: str | None = None) -> int | None:
        if not self._running:
            return None
        if self._session is not None:
            self._session.cancelled.set()
        self._running = False
        self._epoch += 1
        self._poll_timer.stop()
        self._cycle_timer.stop()
        self._cycle_scheduled = False
        self._cycle_running = False
        self._verification_ready = False
        self._verify_frame_seq = None
        self._current_request = None
        self._coordinator.reset()
        clear_seq = None
        if self._client is not None:
            try:
                clear_seq = self._client.clear()
            except Exception:
                clear_seq = None
        self._blocks = {}
        self._active_translation = None
        self._last_snapshot_signature = None
        self._snapshot_pending = False
        self._session = None
        self._geometry = None
        self._paused = False
        self._suspended_state = None
        self._last_display_signature = None
        self._capture_geometries = {}
        self._reset_ocr_baseline()
        self.runningChanged.emit(False)
        self._set_status(reason or "화면 전체 번역을 중지했습니다.")
        self.stopped.emit(reason or "")
        return clear_seq

    def _resolve_geometry(self) -> TargetGeometry | None:
        if self._target is None:
            return None
        try:
            return self._resolver(self._target, capture_manager=self._capture_manager)
        except Exception as exc:
            return None

    def _display_signature(self, geometry: TargetGeometry) -> tuple:
        try:
            return tuple(self._display_signature_provider(geometry))
        except Exception:
            return tuple(
                (monitor.device, monitor.rect.left, monitor.rect.top, monitor.rect.width, monitor.rect.height)
                for monitor in geometry.monitors
            )

    def _handle_geometry(self, geometry: TargetGeometry | None, *, initial: bool = False) -> None:
        if not self._running or geometry is None:
            return
        previous = self._geometry
        self._geometry = geometry
        if geometry.state in (TARGET_WAITING_FOREGROUND, TARGET_MINIMIZED):
            self._pause_for_geometry(geometry)
            return
        if geometry.state in (TARGET_GONE, TARGET_DISPLAY_CHANGED):
            self.stop(geometry.message or "인식 대상을 찾을 수 없습니다. 인식 대상을 다시 선택해 주세요.")
            return
        if geometry.state != TARGET_ACTIVE or geometry.visible_rect is None:
            return
        current_display_signature = self._display_signature(geometry)
        if self._last_display_signature is None:
            self._last_display_signature = current_display_signature
        elif current_display_signature != self._last_display_signature:
            self._last_display_signature = current_display_signature
            self._restart_for_geometry_change(geometry)
            return
        if self._paused:
            self._paused = False
            self._suspended_state = None
            self._start_verification(geometry)
            return
        if initial or previous is None or previous.state != TARGET_ACTIVE:
            self._start_verification(geometry)
            return
        if geometry_signature(previous) == geometry_signature(geometry):
            return
        if self._is_translation_only_move(previous, geometry):
            self._send_snapshot(force=True)
            return
        self._restart_for_geometry_change(geometry)

    def _is_translation_only_move(self, previous: TargetGeometry, geometry: TargetGeometry) -> bool:
        if previous.full_rect is None or geometry.full_rect is None:
            return False
        return (
            previous.full_rect.width == geometry.full_rect.width
            and previous.full_rect.height == geometry.full_rect.height
            and _relative_clips(previous) == _relative_clips(geometry)
            and self._verification_ready
        )

    def _pause_for_geometry(self, geometry: TargetGeometry) -> None:
        if self._paused:
            return
        self._paused = True
        self._suspended_state = geometry.state
        self._epoch += 1
        self._cycle_timer.stop()
        self._cycle_scheduled = False
        self._cycle_running = False
        self._verification_ready = False
        self._verify_frame_seq = None
        self._current_request = None
        self._coordinator.reset()
        try:
            self._client.clear()
        except Exception:
            pass
        self._blocks = {}
        self._active_translation = None
        self._capture_geometries = {}
        self._last_snapshot_signature = None
        self._snapshot_pending = False
        self._reset_ocr_baseline()
        if geometry.message:
            self._set_status(geometry.message)

    def _restart_for_geometry_change(self, geometry: TargetGeometry) -> None:
        self._paused = False
        self._suspended_state = None
        self._epoch += 1
        self._cycle_timer.stop()
        self._cycle_scheduled = False
        self._cycle_running = False
        self._verification_ready = False
        self._verify_frame_seq = None
        self._current_request = None
        self._coordinator.reset()
        try:
            self._client.clear()
        except Exception:
            pass
        self._blocks = {}
        self._active_translation = None
        self._capture_geometries = {}
        self._last_snapshot_signature = None
        self._snapshot_pending = False
        self._reset_ocr_baseline()
        self._start_verification(geometry)

    def _clips_payload(self, geometry: TargetGeometry) -> list[dict]:
        return [
            {"device": clip.device, "rect": [clip.rect.left, clip.rect.top, clip.rect.right, clip.rect.bottom]}
            for clip in geometry.clips
        ]

    def _start_verification(self, geometry: TargetGeometry) -> None:
        if not self._running or geometry.visible_rect is None:
            return
        self._verification_ready = False
        self._verify_epoch = self._epoch
        bounds = geometry.visible_rect
        self._verify_frame_seq = self._client.frame(
            [bounds.left, bounds.top, bounds.right, bounds.bottom],
            self._clips_payload(geometry),
            [],
        )
        if self._verify_frame_seq is None:
            QTimer.singleShot(50, self._retry_verification_frame)
            return
        self._set_status("화면 캡처 안전성을 확인하는 중…")

    def _retry_verification_frame(self) -> None:
        if not self._running or self._verification_ready or self._verify_frame_seq is not None:
            return
        if self._geometry is not None and self._geometry.state == TARGET_ACTIVE and not self._paused:
            self._start_verification(self._geometry)

    def _begin_coordinator_verification(self) -> None:
        if not self._running or self._paused or self._session is None or self._geometry is None:
            return
        geometry = self._geometry
        bounds = geometry.visible_rect
        if bounds is None:
            return
        self._coordinator.begin_verification(
            exclude_from_capture=self._session.exclude_from_capture,
            generation=self._session.generation,
            display_signature=self._display_signature(geometry),
            bounds=bounds,
            clips=[(clip.device, clip.rect) for clip in geometry.clips],
        )

    def _capture_status_matches_key(self, message: dict) -> bool | None:
        status = message.get("status")
        if not isinstance(status, dict):
            return None
        exclusion = status.get("capture_exclusion")
        if not isinstance(exclusion, dict):
            return None
        key = self._coordinator.verification_key
        if key is None or self._coordinator.mode != CaptureMode.EXCLUDED:
            return None
        if exclusion.get("enabled") is not True or exclusion.get("ok") is not True:
            return False
        windows = exclusion.get("windows") or []
        if not isinstance(windows, list):
            return False
        pairs = []
        for entry in windows:
            if not isinstance(entry, dict):
                return False
            hwnd = entry.get("hwnd")
            if not isinstance(hwnd, int) or hwnd <= 0:
                return False
            if entry.get("ok") is not True or entry.get("affinity") != 0x11:
                return False
            pairs.append((entry.get("device"), hwnd))
        return tuple(sorted(pairs)) == tuple(sorted(key.windows))

    def _on_client_ack(self, message: dict) -> None:
        if not self._running:
            return
        seq = message.get("forSeq")
        if (
            self._verify_frame_seq is not None
            and message.get("forType") == "frame"
            and seq == self._verify_frame_seq
        ):
            self._verify_frame_seq = None
            if message.get("ok") is True and self._verify_epoch == self._epoch:
                self._begin_coordinator_verification()
            return
        if (
            self._verification_ready
            and self._coordinator.mode == CaptureMode.EXCLUDED
            and self._capture_status_matches_key(message) is False
        ):
            geometry = self._geometry
            if geometry is not None and self._running:
                self._set_status("캡처 제외 상태가 바뀌어 화면 캡처 안전성을 다시 확인합니다.")
                self._restart_for_geometry_change(geometry)
            return
        if message.get("ok") is True and self._snapshot_pending:
            self._snapshot_pending = False
            self._send_snapshot()

    def _on_client_connection_changed(self, connected: bool) -> None:
        if not connected and self._running:
            self.stop("MekiOverlayer2 연결이 끊어졌습니다. 화면 전체 번역을 중지했습니다.")

    def _on_verification_finished(self, mode, key) -> None:
        if not self._running or self._paused:
            return
        if mode == CaptureMode.UNVERIFIED:
            self.stop("화면 캡처 안전성을 확인하지 못했습니다.")
            return
        self._verification_ready = True
        self._set_status("화면 전체 번역 중 · 캡처 제외 검증됨" if mode == CaptureMode.EXCLUDED else "화면 전체 번역 중 · 캡처 시 표시기를 잠시 숨김")
        if self._blocks:
            self._send_snapshot(force=True)
        self._schedule_cycle(0.0)

    def _on_coordinator_stopped(self, reason: str) -> None:
        if self._running:
            self.stop(reason or "화면 캡처 안전성 확인에 실패했습니다.")

    def _poll_geometry(self) -> None:
        if not self._running:
            return
        geometry = self._resolve_geometry()
        if geometry is None:
            self._geometry_failure_count += 1
            if self._geometry_failure_count == 1:
                self._epoch += 1
                self._cycle_timer.stop()
                self._cycle_scheduled = False
                self._cycle_running = False
                self._verification_ready = False
                self._verify_frame_seq = None
                self._current_request = None
                self._coordinator.reset()
                try:
                    self._client.clear()
                except Exception:
                    pass
                self._blocks = {}
                self._active_translation = None
                self._capture_geometries = {}
                self._last_snapshot_signature = None
                self._snapshot_pending = False
                self._paused = True
                self._reset_ocr_baseline()
                self._set_status("화면 정보를 확인하지 못해 다시 시도하는 중…")
            if self._geometry_failure_count >= 3:
                self.stop("화면 정보를 3회 연속 확인하지 못했습니다. 실시간 번역을 중지했습니다.")
            return
        self._geometry_failure_count = 0
        self._handle_geometry(geometry)

    def _schedule_cycle(self, delay: float) -> None:
        if not self._running or self._paused or not self._verification_ready:
            return
        if self._cycle_scheduled or self._cycle_running:
            return
        self._cycle_scheduled = True
        self._cycle_timer.start(max(0, int(delay * 1000)))

    def _on_cycle_timer(self) -> None:
        self._cycle_scheduled = False
        self._begin_cycle()

    def _begin_cycle(self) -> None:
        if not self._running or self._paused or not self._verification_ready:
            return
        if self._cycle_running:
            return
        geometry = self._geometry
        if geometry is None or geometry.state != TARGET_ACTIVE or geometry.visible_rect is None:
            return
        if self._session is None:
            return
        self._cycle_running = True
        self._cycle_number += 1
        request_id = f"{self._session.session_id}:{self._epoch}:{self._cycle_number}"
        self._current_request = request_id
        if not self._coordinator.begin_capture(request_id):
            # begin_capture emits captureFailed for an unverified mode; otherwise retry.
            self._cycle_running = False

    def _on_capture_permitted(self, request_id: str) -> None:
        if not self._running or request_id != self._current_request:
            return
        geometry = self._geometry
        if geometry is None or geometry.visible_rect is None:
            self._on_capture_failed(request_id, "대상 화면이 사라졌습니다.")
            return
        bounds = geometry.visible_rect
        epoch = self._epoch
        self._capture_geometries[request_id] = geometry

        def operation():
            from mekicopy_capture import Region
            return self._capture_manager.capture_region(
                Region(bounds.left, bounds.top, bounds.width, bounds.height)
            )

        def success(result):
            if epoch != self._epoch or request_id != self._current_request:
                return
            self._coordinator.complete_capture(request_id, result)

        def error(exc):
            if epoch != self._epoch or request_id != self._current_request:
                return
            self._coordinator.complete_capture(request_id, None, error=f"화면 캡처 실패: {exc}")

        if not self._task_runner.submit(
            CAPTURE_TASK_KEY, operation, on_success=success, on_error=error
        ):
            self._coordinator.complete_capture(request_id, None, error="화면 캡처 작업을 예약하지 못했습니다.")

    def _on_capture_finished(self, request_id: str, result) -> None:
        if not self._running or request_id != self._current_request:
            return
        snapshot_geometry = self._capture_geometries.pop(request_id, None)
        if snapshot_geometry is None:
            self._on_capture_failed(request_id, "캡처 시점의 대상 정보가 없습니다.")
            return
        if result is None or getattr(result, "image", None) is None:
            self._on_capture_failed(request_id, "화면 캡처 이미지가 없습니다.")
            return
        from mekicopy_capture import CaptureStatus
        if getattr(result, "status", "") in (
            CaptureStatus.SIZE_MISMATCH, CaptureStatus.CAPTURE_EXCEPTION,
            CaptureStatus.REGION_OUT_OF_BOUNDS, CaptureStatus.BLACK_FRAME_SUSPECTED,
        ):
            self._on_capture_failed(request_id, "화면 캡처 상태가 정상이 아닙니다.")
            return
        region_obj = getattr(result, "region", None)
        if region_obj is None:
            self._on_capture_failed(request_id, "캡처 영역 정보가 없습니다.")
            return
        image = result.image
        if image.width != region_obj.width or image.height != region_obj.height:
            self._on_capture_failed(request_id, "캡처 이미지 크기가 반환된 영역과 일치하지 않습니다.")
            return
        geometry = self._geometry
        if geometry is None or geometry.state != TARGET_ACTIVE or geometry.visible_rect is None:
            self._cycle_running = False
            self._reset_ocr_baseline()
            return
        if geometry.full_rect != snapshot_geometry.full_rect:
            self._cycle_running = False
            self._reset_ocr_baseline()
            self._set_status("창 위치가 바뀌어 화면 캡처를 다시 시도하는 중…")
            self._schedule_cycle(0.0)
            return
        if self._session is None:
            return
        epoch = self._epoch
        session = self._session
        capture_region = PixelRect(
            region_obj.left, region_obj.top,
            region_obj.left + region_obj.width, region_obj.top + region_obj.height,
        )
        capture_strategy = str(getattr(result, "strategy", ""))
        capture_context = self._ocr_context(snapshot_geometry, capture_strategy)
        baseline_image = self._last_ocr_image
        baseline_context = self._last_ocr_context
        filter_generation = self._filter_generation

        def operation():
            if (
                baseline_image is not None
                and baseline_context is not None
                and baseline_context == capture_context
                and frames_similar(baseline_image, image)
            ):
                return True, None
            lines = self._recognizer(
                image,
                ocr_engine=session.ocr_engine,
                source_language=session.source_language,
                is_cancelled=session.is_cancelled,
            )
            return False, group_lines(lines)

        def success(ocr_result):
            if epoch != self._epoch or request_id != self._current_request:
                return
            if filter_generation != self._filter_generation:
                self._cycle_running = False
                self._schedule_cycle(0.0)
                return
            skipped, blocks = ocr_result
            if skipped:
                self._on_ocr_skipped(request_id, snapshot_geometry)
                return
            if self._geometry is None or self._geometry.full_rect is None:
                return
            current_context = self._ocr_context(self._geometry, capture_strategy)
            self._last_ocr_image = image
            self._last_ocr_context = (
                capture_context if capture_context == current_context else None
            )
            self._on_ocr_success(request_id, blocks, capture_region, snapshot_geometry)

        def error(exc):
            if epoch != self._epoch or request_id != self._current_request:
                return
            self._on_ocr_error(request_id, exc)

        if not self._task_runner.submit(OCR_TASK_KEY, operation, on_success=success, on_error=error):
            self._cycle_running = False
            self._set_status("OCR 작업을 다시 예약하는 중…")
            self._schedule_cycle(min(session.interval, 0.5))

    def _on_ocr_skipped(self, request_id: str, snapshot_geometry: TargetGeometry) -> None:
        if not self._running or request_id != self._current_request:
            return
        geometry = self._geometry
        if (
            geometry is None
            or geometry.state != TARGET_ACTIVE
            or geometry.full_rect is None
            or geometry.visible_rect is None
        ):
            return
        self._capture_failures = 0
        self._cycle_running = False
        if self._snapshot_pending:
            self._snapshot_pending = False
            self._send_snapshot(force=True)
        self._start_next_translation()
        interval = self._session.interval if self._session is not None else 1.0
        self._schedule_cycle(interval)

    def _on_ocr_success(self, request_id: str, blocks, capture_region: PixelRect, snapshot_geometry: TargetGeometry) -> None:
        if not self._running or request_id != self._current_request:
            return
        if self._geometry is None or self._geometry.full_rect is None:
            return
        self._capture_failures = 0
        self._cycle_running = False
        if self._snapshot_pending:
            self._snapshot_pending = False
        self._apply_blocks(blocks, capture_region, snapshot_geometry.full_rect, snapshot_geometry)
        interval = self._session.interval if self._session is not None else 1.0
        self._schedule_cycle(interval)

    def _apply_blocks(self, blocks, capture_region: PixelRect, full_rect: PixelRect, geometry: TargetGeometry) -> None:
        clip_local = []
        for clip in geometry.clips:
            clip_local.append((
                clip.rect.left - full_rect.left, clip.rect.top - full_rect.top,
                clip.rect.right - full_rect.left, clip.rect.bottom - full_rect.top,
            ))
        prepared = []
        for block in blocks:
            local = PixelRect(
                block.rect.left + capture_region.left - full_rect.left,
                block.rect.top + capture_region.top - full_rect.top,
                block.rect.right + capture_region.left - full_rect.left,
                block.rect.bottom + capture_region.top - full_rect.top,
            )
            if local.area <= 0:
                continue
            if self._region_filter is not None and not self._region_filter.admits(
                local, PixelRect(0, 0, full_rect.width, full_rect.height)
            ):
                continue
            centre_x, centre_y = local.center
            if not any(
                left <= centre_x < right and top <= centre_y < bottom
                for left, top, right, bottom in clip_local
            ):
                continue
            prepared.append(_PreparedBlock(block.text, local, block.lines[0].order if block.lines else 0, block.lines))
        previous = list(self._blocks.values())
        candidates = []
        for old_index, old in enumerate(previous):
            for new_index, block in enumerate(prepared):
                if old.text != block.text:
                    continue
                overlap = old.local_rect.iou(block.rect)
                old_x, old_y = old.local_rect.center
                new_x, new_y = block.rect.center
                distance = math.hypot(old_x - new_x, old_y - new_y)
                candidates.append((-overlap, distance, _block_order(old.id), old_index, new_index))
        candidates.sort(key=lambda item: (item[0], item[1], item[2], item[4]))
        used_old: set[int] = set()
        used_new: set[int] = set()
        for _neg_overlap, _distance, _order, old_index, new_index in candidates:
            if old_index in used_old or new_index in used_new:
                continue
            old = previous[old_index]
            block = prepared[new_index]
            old.local_rect = block.rect
            old.order = block.order
            used_old.add(old_index)
            used_new.add(new_index)
        similar_candidates = []
        for old_index, old in enumerate(previous):
            if old_index in used_old:
                continue
            for new_index, block in enumerate(prepared):
                if new_index in used_new:
                    continue
                overlap = old.local_rect.iou(block.rect)
                if overlap < 0.5:
                    continue
                if not texts_similar(old.text, block.text):
                    continue
                old_x, old_y = old.local_rect.center
                new_x, new_y = block.rect.center
                distance = math.hypot(old_x - new_x, old_y - new_y)
                similar_candidates.append(
                    (-overlap, distance, _block_order(old.id), new_index, old_index)
                )
        similar_candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3]))
        for _neg_overlap, _distance, _order, new_index, old_index in similar_candidates:
            if old_index in used_old or new_index in used_new:
                continue
            old = previous[old_index]
            block = prepared[new_index]
            old.local_rect = block.rect
            old.order = block.order
            used_old.add(old_index)
            used_new.add(new_index)
        new_blocks: dict[str, TrackedBlock] = {}
        for old_index, old in enumerate(previous):
            if old_index in used_old:
                new_blocks[old.id] = old
        for new_index, block in enumerate(prepared):
            if new_index in used_new:
                continue
            self._next_block_number += 1
            block_id = f"b{self._next_block_number}"
            new_blocks[block_id] = TrackedBlock(
                id=block_id, text=block.text, local_rect=block.rect, order=block.order,
            )
        self._blocks = new_blocks
        active_texts = {block.text for block in self._blocks.values()}
        for text in list(self._pending_text_since):
            if text not in active_texts:
                self._pending_text_since.pop(text, None)
                self._translation_retry_at.pop(text, None)
        for text in list(self._translation_attempts):
            if text not in active_texts:
                self._translation_attempts.pop(text, None)
        for block in self._blocks.values():
            if block.translation is None:
                cached = self._translation_cache.get(self._cache_key(block.text))
                if cached is not None:
                    block.translation = cached
                    block.translation_state = "translated"
        self.blocksChanged.emit()
        self._send_snapshot(force=True)
        self._start_next_translation()

    def _cache_key(self, text: str) -> tuple:
        if self._session is None:
            return (text,)
        return self._session.cache_key(text)

    def _on_ocr_error(self, request_id: str, error: Exception) -> None:
        if not self._running or request_id != self._current_request:
            return
        self._cycle_running = False
        self.stop(f"화면 OCR 실행 실패: {error}")

    def _on_capture_failed(self, request_id: str, error: str) -> None:
        if not self._running or request_id != self._current_request:
            return
        self._cycle_running = False
        self._capture_failures += 1
        self._reset_ocr_baseline()
        self._blocks = {}
        self._last_snapshot_signature = None
        try:
            self._client.clear()
        except Exception:
            pass
        if self._capture_failures >= 3:
            self.stop(f"화면 캡처에 3회 연속 실패했습니다: {error}")
            return
        self._set_status(f"화면 캡처 재시도 중 ({self._capture_failures}/3) · {error}")
        interval = self._session.interval if self._session is not None else 1.0
        self._schedule_cycle(interval)

    def _on_capture_discarded(self, request_id: str, reason: str) -> None:
        self._reset_ocr_baseline()
        if self._running and request_id == self._current_request:
            self._set_status("캡처 전략이 바뀌어 표시기를 숨기고 다시 캡처합니다.")

    def _send_snapshot(self, *, force: bool = False) -> None:
        if not self._running or self._session is None or not self._verification_ready or self._paused:
            return
        if self._coordinator.busy:
            self._snapshot_pending = True
            return
        geometry = self._geometry
        if geometry is None or geometry.state != TARGET_ACTIVE or geometry.visible_rect is None:
            return
        bounds = geometry.visible_rect
        clips = self._clips_payload(geometry)
        items = []
        for block in self._blocks.values():
            if not block.translation:
                continue
            items.append({
                "id": block.id,
                "rect": [
                    block.local_rect.left + geometry.full_rect.left,
                    block.local_rect.top + geometry.full_rect.top,
                    block.local_rect.right + geometry.full_rect.left,
                    block.local_rect.bottom + geometry.full_rect.top,
                ],
                "text": block.translation,
            })
        signature = (
            tuple((item["id"], tuple(item["rect"]), item["text"]) for item in items),
            tuple((clip["device"], tuple(clip["rect"])) for clip in clips),
            (bounds.left, bounds.top, bounds.right, bounds.bottom),
        )
        if not force and signature == self._last_snapshot_signature:
            return
        if not items:
            self._client.clear()
            self._last_snapshot_signature = signature
            return
        seq = self._client.frame(
            [bounds.left, bounds.top, bounds.right, bounds.bottom], clips, items
        )
        if seq is None:
            self._snapshot_pending = True
            return
        self._last_snapshot_signature = signature

    def _pending_text_groups(self) -> dict[str, list[TrackedBlock]]:
        groups: dict[str, list[TrackedBlock]] = {}
        for block in self._blocks.values():
            if block.translation is None:
                groups.setdefault(block.text, []).append(block)
        return groups

    def _start_next_translation(self) -> None:
        if not self._running or self._paused or self._active_translation is not None:
            return
        if self._session is None:
            return
        now = time.monotonic()
        groups = self._pending_text_groups()
        if not groups:
            return
        for text in groups:
            self._pending_text_since.setdefault(text, now)
        ready = [text for text in groups if self._translation_retry_at.get(text, 0.0) <= now]
        if not ready:
            earliest = min(self._translation_retry_at.get(text, 0.0) for text in groups)
            self._arm_translation_retry(max(0.0, earliest - now))
            return
        text = min(ready, key=lambda value: (self._pending_text_since.get(value, now), value))
        if self._translation_attempts.get(text, 0) >= 3 and self._service_probe_needed:
            self._start_service_probe()
            return
        blocks = groups[text]
        owner = f"screen-auto:{self._session.session_id}:{blocks[0].id}"
        cache_key = self._cache_key(text)
        epoch = self._epoch
        session = self._session

        def operation():
            return self._translator(
                text,
                hytrans_url=session.hytrans_url,
                source_language=session.source_language,
                context_owner=owner,
                is_cancelled=session.is_cancelled,
            )

        def success(translated):
            self._on_translation_success(epoch, text, cache_key, translated)

        def error(exc):
            self._on_translation_error(epoch, text, exc)

        self._active_translation = {
            "text": text, "owner": owner, "cache_key": cache_key, "epoch": epoch,
        }
        if not self._task_runner.submit(
            TRANSLATE_TASK_KEY, operation, on_success=success, on_error=error
        ):
            self._active_translation = None

    def _start_service_probe(self) -> None:
        if self._active_translation is not None or self._session is None:
            return
        epoch = self._epoch
        session = self._session

        def operation():
            from mekicopy_companions import _probe_service
            return _probe_service("HYTrans", session.hytrans_url, timeout=2.0)

        def success(_state):
            if epoch != self._epoch:
                return
            self._active_translation = None
            self._service_probe_needed = False
            self._start_next_translation()

        def error(exc):
            if epoch != self._epoch:
                return
            self._active_translation = None
            self._service_probe_needed = True
            for pending in self._pending_text_groups():
                self._translation_retry_at[pending] = time.monotonic() + 4.0
            self._set_status(f"HYTrans 연결 확인 실패 · 번역을 잠시 멈춥니다: {exc}")
            self._arm_translation_retry(4.0)

        self._active_translation = {"probe": True, "epoch": epoch}
        if not self._task_runner.submit(
            TRANSLATE_TASK_KEY, operation, on_success=success, on_error=error
        ):
            self._active_translation = None
            self._arm_translation_retry(1.0)

    def _arm_translation_retry(self, delay: float) -> None:
        epoch = self._epoch
        QTimer.singleShot(int(delay * 1000) + 20, lambda: self._translation_retry_tick(epoch))

    def _translation_retry_tick(self, epoch: int) -> None:
        if self._running and not self._paused and epoch == self._epoch:
            self._start_next_translation()

    def _on_translation_success(self, epoch: int, text: str, cache_key: tuple, translated: str) -> None:
        if epoch != self._epoch or not self._running or self._session is None:
            return
        self._active_translation = None
        if not isinstance(translated, str) or not translated.strip():
            self._on_translation_error(epoch, text, RuntimeError("빈 번역 결과"))
            return
        self._translation_cache.put(cache_key, translated)
        self._translation_attempts.pop(text, None)
        self._translation_retry_at.pop(text, None)
        self._pending_text_since.pop(text, None)
        for block in self._blocks.values():
            if block.text == text:
                block.translation = translated
                block.translation_state = "translated"
        self.blocksChanged.emit()
        self._send_snapshot()
        self._start_next_translation()

    def _on_translation_error(self, epoch: int, text: str, error: Exception) -> None:
        if epoch != self._epoch or not self._running:
            return
        self._active_translation = None
        attempts = self._translation_attempts.get(text, 0) + 1
        self._translation_attempts[text] = attempts
        delay = min(4.0, float(2 ** min(attempts - 1, 2)))
        self._translation_retry_at[text] = time.monotonic() + delay
        if attempts >= 3:
            self._service_probe_needed = True
        for block in self._blocks.values():
            if block.text == text:
                block.translation_state = "retry"
                block.retry_count = attempts
        self._set_status(f"번역 재시도 대기 중 · {error}")
        self._arm_translation_retry(delay)
        self._start_next_translation()


__all__ = [
    "ScreenSession", "TrackedBlock", "ScreenTranslationCache", "ScreenRealtimeController",
    "SCREEN_OCR_ENGINES", "CAPTURE_TASK_KEY", "OCR_TASK_KEY", "TRANSLATE_TASK_KEY",
    "default_display_signature",
]
