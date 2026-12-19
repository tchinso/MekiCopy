"""Display-capture safety coordination for MekiCopy screen-auto translation.

The module contains no OCR or translation logic. It verifies that the
MekiOverlayer2 windows are excluded from capture; when exclusion is off or
cannot be verified it uses the acknowledged hide/resume synchronization.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from enum import Enum

import numpy as np
from PySide6.QtCore import QObject, QTimer, Signal

from mekicopy_screen_regions import PixelRect


class CaptureMode(Enum):
    UNVERIFIED = "unverified"
    EXCLUDED = "excluded"
    HIDE_BEFORE_CAPTURE = "hide_before_capture"


@dataclass(frozen=True)
class CaptureVerificationKey:
    generation: int
    strategy: str
    windows: tuple
    display_signature: tuple


@dataclass(frozen=True)
class ProbeFrameAnalysis:
    excluded_ok: bool
    pattern_detected: bool
    background_stable: bool
    probe_change_ratio: float
    background_change_ratio: float


PROBE_SIZE = 32
PATTERN_DETECTION_RATIO = 0.15
BACKGROUND_STABILITY_RATIO = 0.10
WDA_EXCLUDEFROMCAPTURE = 0x00000011
VERIFY_CAPTURE_TASK_KEY = "screen-auto-verify-capture"


def _changed_mask(before, after) -> np.ndarray:
    first = np.asarray(before.convert("RGB"), dtype=np.int16)
    second = np.asarray(after.convert("RGB"), dtype=np.int16)
    return np.max(np.abs(second - first), axis=2) > 32


def evaluate_probe_frames(
    before,
    during,
    after,
    *,
    probe_rects,
    capture_region: PixelRect,
) -> ProbeFrameAnalysis:
    """Compare before/pattern-shown/after frames from the same capture region."""
    if before.size != during.size or before.size != after.size:
        return ProbeFrameAnalysis(False, False, False, 1.0, 1.0)
    width, height = before.size
    mask = np.zeros((height, width), dtype=bool)
    for rect in probe_rects:
        left = rect.left - capture_region.left
        top = rect.top - capture_region.top
        right = rect.right - capture_region.left
        bottom = rect.bottom - capture_region.top
        if left < 0 or top < 0 or right > width or bottom > height or right <= left or bottom <= top:
            return ProbeFrameAnalysis(False, False, False, 1.0, 1.0)
        mask[top:bottom, left:right] = True
    if not bool(mask.any()):
        return ProbeFrameAnalysis(False, False, False, 1.0, 1.0)
    before_to_during = _changed_mask(before, during)
    before_to_after = _changed_mask(before, after)
    probe_change_ratio = float(before_to_during[mask].mean())
    outside = ~mask
    outside_change_ratio = float(before_to_during[outside].mean()) if bool(outside.any()) else 0.0
    background_change_ratio = float(before_to_after.mean())
    pattern_detected = (
        probe_change_ratio >= PATTERN_DETECTION_RATIO
        or outside_change_ratio >= BACKGROUND_STABILITY_RATIO
    )
    background_stable = background_change_ratio < BACKGROUND_STABILITY_RATIO
    return ProbeFrameAnalysis(
        excluded_ok=(not pattern_detected) and background_stable,
        pattern_detected=pattern_detected,
        background_stable=background_stable,
        probe_change_ratio=probe_change_ratio,
        background_change_ratio=background_change_ratio,
    )


class ScreenCaptureCoordinator(QObject):
    """Verify exclusion once per context and synchronize every safe capture."""

    modeChanged = Signal(object)
    verificationFinished = Signal(object, object)
    capturePermitted = Signal(str)
    captureFinished = Signal(str, object)
    captureFailed = Signal(str, str)
    captureDiscarded = Signal(str, str)
    stopped = Signal(str)

    def __init__(self, client, capture_manager, *, timeout_ms: int = 2000, parent=None, task_runner=None) -> None:
        super().__init__(parent)
        self._client = client
        self._capture_manager = capture_manager
        self._task_runner = task_runner
        self._verify_capture_retries = 0
        self._timeout_ms = int(timeout_ms)
        self._mode = CaptureMode.UNVERIFIED
        self._key: CaptureVerificationKey | None = None
        self._context: dict | None = None
        self._phase = "idle"
        self._waiting: dict | None = None
        self._ack_timer = QTimer(self)
        self._ack_timer.setSingleShot(True)
        self._ack_timer.timeout.connect(self._on_timeout)
        self._verify: dict | None = None
        self._request_id: str | None = None
        self._using_hide = False
        self._pending_result = None
        self._pending_error: str | None = None
        self._hide_token: str | None = None
        client.acknowledged.connect(self._on_ack)

    @property
    def mode(self) -> CaptureMode:
        return self._mode

    @property
    def verification_key(self) -> CaptureVerificationKey | None:
        return self._key

    @property
    def waiting_for_ack(self) -> bool:
        return self._waiting is not None

    @property
    def busy(self) -> bool:
        return self._phase != "idle" or self._waiting is not None

    def _set_mode(self, mode: CaptureMode) -> None:
        if mode == self._mode:
            return
        self._mode = mode
        self.modeChanged.emit(mode)

    def _start_wait(self, kind: str, for_type: str, seq: int | None, token: str) -> bool:
        if seq is None:
            self._stop("MekiOverlayer2에 메시지를 보내지 못했습니다.")
            return False
        self._waiting = {"kind": kind, "for_type": for_type, "seq": int(seq), "token": token}
        self._ack_timer.start(self._timeout_ms)
        return True

    def _stop(self, reason: str) -> None:
        self._ack_timer.stop()
        self._waiting = None
        self._phase = "idle"
        self._request_id = None
        self._pending_result = None
        self._pending_error = None
        self._key = None
        self._verify = None
        self._set_mode(CaptureMode.UNVERIFIED)
        self.stopped.emit(reason)

    def reset(self) -> None:
        """Abandon an in-flight operation when the session stops."""
        self._ack_timer.stop()
        self._waiting = None
        self._phase = "idle"
        self._request_id = None
        self._pending_result = None
        self._pending_error = None
        self._verify = None
        self._hide_token = None
        self._key = None
        self._set_mode(CaptureMode.UNVERIFIED)

    def invalidate(self, reason: str = "") -> None:
        if self._key is None and self._mode == CaptureMode.UNVERIFIED:
            return
        self._key = None
        self._set_mode(CaptureMode.UNVERIFIED)

    def _region_for_bounds(self, bounds: PixelRect):
        from mekicopy_capture import Region
        return Region(bounds.left, bounds.top, bounds.width, bounds.height)

    def _capture_region(self):
        context = self._context
        assert context is not None
        try:
            result = self._capture_manager.capture_region(
                self._region_for_bounds(context["bounds"])
            )
        except Exception:
            return None
        if result is None or result.image is None or result.strategy == "none":
            return None
        return result

    def begin_verification(
        self,
        *,
        exclude_from_capture: bool,
        generation: int,
        display_signature: tuple,
        bounds: PixelRect,
        clips,
    ) -> bool:
        if self._phase != "idle":
            return False
        self._verify = None
        self._key = None
        clip_list = []
        for clip in clips:
            device = getattr(clip, "device", None)
            rect = getattr(clip, "rect", None)
            if device is None and isinstance(clip, (tuple, list)) and len(clip) == 2:
                device, rect = clip
            if not isinstance(rect, PixelRect) or not isinstance(device, str):
                continue
            clip_list.append((device, rect))
        self._context = {
            "generation": int(generation),
            "display_signature": tuple(display_signature),
            "bounds": bounds,
            "clips": tuple(clip_list),
            "exclude": bool(exclude_from_capture),
        }
        self._set_mode(CaptureMode.UNVERIFIED)
        if not exclude_from_capture:
            self._set_mode(CaptureMode.HIDE_BEFORE_CAPTURE)
            self.verificationFinished.emit(self._mode, None)
            return True
        token = uuid.uuid4().hex
        self._verify = {
            "token": token,
            "before": None,
            "during": None,
            "after": None,
        }
        self._phase = "verifying"
        self._verify_capture_retries = 0
        return self._start_verify_capture("before")

    def _start_verify_capture(self, step: str) -> bool:
        context = self._context
        verify = self._verify
        if context is None or verify is None:
            return False
        self._phase = "verifying"
        token = verify.get("token")
        generation = context.get("generation")
        if self._task_runner is None:
            result = self._capture_region()
            self._verify_capture_done(step, result, None, generation, token)
            return True

        def operation():
            return self._capture_manager.capture_region(
                self._region_for_bounds(context["bounds"])
            )

        def success(result):
            self._verify_capture_done(step, result, None, generation, token)

        def error(exc):
            self._verify_capture_done(step, None, str(exc), generation, token)

        if not self._task_runner.submit(VERIFY_CAPTURE_TASK_KEY, operation,
                                       on_success=success, on_error=error):
            self._verify_capture_retries += 1
            if self._verify_capture_retries >= 3:
                if self._probe_was_shown():
                    self._verification_abort("verification capture task busy")
                else:
                    self._finish_verification(CaptureMode.HIDE_BEFORE_CAPTURE, None)
            else:
                QTimer.singleShot(50, lambda: self._retry_verify_capture(step, generation, token))
            return True
        self._verify_capture_retries = 0
        return True

    def _probe_was_shown(self) -> bool:
        verify = self._verify or {}
        return verify.get("probe_rects") is not None

    def _retry_verify_capture(self, step: str, generation, token) -> None:
        context = self._context
        verify = self._verify
        if context is None or verify is None:
            return
        if context.get("generation") != generation or verify.get("token") != token:
            return
        self._start_verify_capture(step)

    def _verify_capture_done(self, step: str, result, error, generation, token) -> None:
        context = self._context
        verify = self._verify
        if context is None or verify is None:
            return
        if context.get("generation") != generation or verify.get("token") != token:
            return
        valid = (
            error is None and result is not None
            and getattr(result, "image", None) is not None
            and str(getattr(result, "strategy", "")) not in ("", "none")
        )
        if step == "before":
            if not valid:
                self._finish_verification(CaptureMode.HIDE_BEFORE_CAPTURE, None)
                return
            verify["before"] = result
            seq = self._client.probe(token, True)
            self._start_wait("verify_probe_show", "probe", seq, token)
            return
        if step == "during":
            before = verify.get("before")
            if not valid or before is None or str(result.strategy) != str(before.strategy):
                self._verification_abort("probe capture failed or strategy changed")
                return
            verify["during"] = result
            seq = self._client.probe(token, False)
            self._start_wait("verify_probe_clear", "probe", seq, token)
            return
        if step == "after":
            before = verify.get("before")
            during = verify.get("during")
            if (
                not valid or before is None or during is None
                or str(result.strategy) != str(before.strategy)
                or str(during.strategy) != str(before.strategy)
                or verify.get("probe_rects") is None
            ):
                self._finish_verification(CaptureMode.HIDE_BEFORE_CAPTURE, None)
                return
            analysis = evaluate_probe_frames(
                before.image, during.image, result.image,
                probe_rects=verify["probe_rects"], capture_region=before.region,
            )
            if analysis.excluded_ok:
                windows = tuple(sorted(verify.get("hwnd_set") or ()))
                key = CaptureVerificationKey(
                    generation=context["generation"],
                    strategy=before.strategy,
                    windows=windows,
                    display_signature=context["display_signature"],
                )
                self._finish_verification(CaptureMode.EXCLUDED, key)
            else:
                self._finish_verification(CaptureMode.HIDE_BEFORE_CAPTURE, None)
            return

    def _validate_probe_ack(self, message: dict) -> tuple[bool, list[PixelRect], str]:
        status = message.get("status") or {}
        probe = status.get("probe") or {}
        if probe.get("visible") is not True:
            return False, [], "probe not visible"
        if probe.get("unsupported"):
            return False, [], "probe unsupported on a canvas"
        windows = probe.get("windows") or []
        if not windows:
            return False, [], "probe windows empty"
        context = self._context or {}
        expected_devices = {device for device, _rect in context.get("clips", ())}
        rects: list[PixelRect] = []
        seen: set[str] = set()
        hwnd_by_device: dict[str, int] = {}
        for entry in windows:
            device = entry.get("device")
            hwnd = entry.get("hwnd")
            rect = entry.get("rect")
            if device not in expected_devices or device in seen:
                return False, [], "probe device mismatch"
            if not isinstance(hwnd, int) or hwnd <= 0:
                return False, [], "probe hwnd missing"
            try:
                left, top, right, bottom = (int(value) for value in rect)
            except Exception:
                return False, [], "probe rect malformed"
            if right <= left or bottom <= top:
                return False, [], "probe rect empty"
            seen.add(device)
            hwnd_by_device[device] = hwnd
            rects.append(PixelRect(left, top, right, bottom))
        if seen != expected_devices:
            return False, [], "probe device coverage incomplete"
        exclusion = status.get("capture_exclusion") or {}
        if exclusion.get("enabled") is not True or exclusion.get("ok") is not True:
            return False, [], "capture exclusion is not verified"
        exclusion_windows = exclusion.get("windows") or []
        if len(exclusion_windows) < len(expected_devices):
            return False, [], "capture exclusion window list empty"
        exclusion_devices: set[str] = set()
        for entry in exclusion_windows:
            if entry.get("ok") is not True or entry.get("affinity") != WDA_EXCLUDEFROMCAPTURE:
                return False, [], "capture exclusion affinity failed"
            if not isinstance(entry.get("hwnd"), int) or entry.get("hwnd") <= 0:
                return False, [], "capture exclusion hwnd missing"
            device = entry.get("device")
            if device not in hwnd_by_device or entry.get("hwnd") != hwnd_by_device[device]:
                return False, [], "capture exclusion hwnd mismatch"
            exclusion_devices.add(device)
        if exclusion_devices != expected_devices:
            return False, [], "capture exclusion device set mismatch"
        return True, rects, ""

    def _finish_verification(self, mode: CaptureMode, key: CaptureVerificationKey | None) -> None:
        self._waiting = None
        self._phase = "idle"
        self._verify = None
        self._key = key
        self._set_mode(mode)
        self.verificationFinished.emit(self._mode, key)

    def _verification_abort(self, reason: str) -> None:
        verify = self._verify
        if not verify:
            self._finish_verification(CaptureMode.HIDE_BEFORE_CAPTURE, None)
            return
        token = verify["token"]
        seq = self._client.probe(token, False)
        self._phase = "verifying"
        self._start_wait("verify_abort_clear", "probe", seq, token)

    def _on_ack(self, message: dict) -> None:
        wait = self._waiting
        context = self._context
        if wait is None or context is None:
            return
        if message.get("generation") != context.get("generation"):
            return
        if message.get("forType") != wait["for_type"] or message.get("forSeq") != wait["seq"]:
            return
        if message.get("token") != wait["token"]:
            return
        self._ack_timer.stop()
        self._waiting = None
        kind = wait["kind"]
        ok = message.get("ok") is True
        if kind == "verify_probe_show":
            if not ok:
                self._verification_abort("probe rejected")
                return
            valid, rects, reason = self._validate_probe_ack(message)
            if not valid:
                self._verification_abort(reason)
                return
            status = message.get("status") or {}
            exclusion_windows = (status.get("capture_exclusion") or {}).get("windows") or []
            hwnd_set = frozenset(
                (entry.get("device"), entry.get("hwnd"))
                for entry in exclusion_windows
                if isinstance(entry.get("hwnd"), int)
            )
            if self._verify is not None:
                self._verify["probe_rects"] = rects
                self._verify["hwnd_set"] = hwnd_set
            self._start_verify_capture("during")
            return
        if kind == "verify_probe_clear":
            if not ok:
                self._stop("MekiOverlayer2가 검사용 패턴을 지우지 못했습니다.")
                return
            status = message.get("status") or {}
            exclusion_windows = (status.get("capture_exclusion") or {}).get("windows") or []
            clear_set = frozenset(
                (entry.get("device"), entry.get("hwnd"))
                for entry in exclusion_windows
                if isinstance(entry.get("hwnd"), int)
            )
            verify = self._verify or {}
            if clear_set != verify.get("hwnd_set"):
                self._finish_verification(CaptureMode.HIDE_BEFORE_CAPTURE, None)
                return
            self._start_verify_capture("after")
            return
        if kind == "verify_abort_clear":
            if ok:
                self._finish_verification(CaptureMode.HIDE_BEFORE_CAPTURE, None)
            else:
                self._stop("MekiOverlayer2가 검사용 패턴을 지우지 못했습니다.")
            return
        if kind == "hide":
            if not ok:
                self._stop("MekiOverlayer2가 숨김 요청을 확인하지 못했습니다.")
                return
            self._phase = "await_capture_result"
            self.capturePermitted.emit(self._request_id or "")
            return
        if kind == "resume":
            if not ok:
                self._stop("MekiOverlayer2가 복원 요청을 확인하지 못했습니다.")
                return
            request_id = self._request_id or ""
            result = self._pending_result
            error = self._pending_error
            self._phase = "idle"
            self._request_id = None
            self._pending_result = None
            self._pending_error = None
            if error or result is None:
                self.captureFailed.emit(request_id, error or "화면 캡처에 실패했습니다.")
            else:
                self.captureFinished.emit(request_id, result)
            return

    def _on_timeout(self) -> None:
        wait = self._waiting
        if wait is None:
            return
        self._waiting = None
        if wait["kind"] == "verify_probe_show":
            self._verification_abort("probe ack timeout")
        elif wait["kind"] == "verify_abort_clear":
            self._stop("MekiOverlayer2 캡처 제외 검증 중 응답 시간 초과")
        elif wait["kind"] == "hide":
            self._stop("MekiOverlayer2 숨김 응답 시간 초과")
        elif wait["kind"] == "resume":
            self._stop("MekiOverlayer2 복원 응답 시간 초과")
        elif wait["kind"] == "verify_probe_clear":
            self._stop("MekiOverlayer2 캡처 제외 검증 중 응답 시간 초과")
        else:
            self._stop("MekiOverlayer2 응답 시간 초과")

    def begin_capture(self, request_id: str) -> bool:
        if self._phase != "idle":
            return False
        self._request_id = request_id
        self._pending_result = None
        self._pending_error = None
        if self._mode == CaptureMode.EXCLUDED:
            self._using_hide = False
            self._phase = "await_capture_result"
            self.capturePermitted.emit(request_id)
            return True
        if self._mode == CaptureMode.HIDE_BEFORE_CAPTURE:
            token = uuid.uuid4().hex
            self._hide_token = token
            seq = self._client.hide_for_capture(token)
            self._using_hide = True
            self._phase = "hide_wait"
            if not self._start_wait("hide", "hide_for_capture", seq, token):
                return False
            return True
        self._request_id = None
        self.captureFailed.emit(request_id, "화면 캡처 제외 검증이 완료되지 않았습니다.")
        return False

    def complete_capture(self, request_id: str, result=None, error: str | None = None) -> bool:
        if request_id != self._request_id or self._phase != "await_capture_result":
            return False
        if self._using_hide:
            self._pending_result = result
            self._pending_error = error
            token = self._hide_token or ""
            seq = self._client.resume_after_capture(token)
            self._phase = "resume_wait"
            return self._start_wait("resume", "resume_after_capture", seq, token)
        if error or result is None:
            self._phase = "idle"
            self._request_id = None
            self.captureFailed.emit(request_id, error or "화면 캡처에 실패했습니다.")
            return True
        strategy = getattr(result, "strategy", "")
        if self._key is None or strategy != self._key.strategy:
            self._key = None
            self._set_mode(CaptureMode.HIDE_BEFORE_CAPTURE)
            self.captureDiscarded.emit(request_id, "capture strategy changed")
            self._phase = "idle"
            self._request_id = None
            self.begin_capture(request_id)
            return True
        self._phase = "idle"
        self._request_id = None
        self.captureFinished.emit(request_id, result)
        return True


__all__ = [
    "CaptureMode",
    "CaptureVerificationKey",
    "ProbeFrameAnalysis",
    "ScreenCaptureCoordinator",
    "evaluate_probe_frames",
    "PROBE_SIZE",
    "PATTERN_DETECTION_RATIO",
    "BACKGROUND_STABILITY_RATIO", "VERIFY_CAPTURE_TASK_KEY",
    "WDA_EXCLUDEFROMCAPTURE",
]
