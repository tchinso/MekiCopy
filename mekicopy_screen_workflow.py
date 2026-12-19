"""UI-independent execution state for the experimental screen-auto workflow."""
from __future__ import annotations

import threading
import time

from PySide6.QtCore import QObject, QTimer, Signal

from mekicopy_screen_capture import CaptureMode
from mekicopy_screen_realtime import (
    SCREEN_OCR_ENGINES,
    ScreenRealtimeController,
    ScreenSession,
)
from mekicopy_screen_regions import PixelRect, group_lines
from mekicopy_screen_target import (
    TARGET_ACTIVE,
    TARGET_DISPLAY_CHANGED,
    TARGET_GONE,
    TARGET_MINIMIZED,
    TARGET_WAITING_FOREGROUND,
    enumerate_targets,
    resolve_target,
)

WINDOWS_OCR_MESSAGE = (
    "Windows OCR은 화면 전체 번역에서 사용할 수 없습니다. "
    "MeikiOCR 또는 PP-OCRv6를 선택해 주세요."
)
CHECK_TASK_KEY = "screen-auto-connection-check"
PREVIEW_TASK_KEY = "screen-auto-preview-capture"
ACK_TIMEOUT_MS = 2000
PING_RETRY_MS = 50
FOREGROUND_WAIT_MS = 200
FOREGROUND_WAIT_TICKS = 75
RESUME_WAIT_MS = 100
RESUME_WAIT_TICKS = 20


class ScreenWorkflowController(QObject):
    stateChanged = Signal()
    targetsChanged = Signal()
    messageChanged = Signal(str)

    def __init__(
        self,
        parent=None,
        *,
        task_runner,
        capture_manager,
        settings_provider,
        api_fingerprint_provider,
        stop_manual_realtime=None,
        api_model_provider=None,
        client=None,
    ) -> None:
        super().__init__(parent)
        from meki_overlayer2_protocol import Overlay2Client

        self._task_runner = task_runner
        self._capture_manager = capture_manager
        self._settings_provider = settings_provider
        self._api_fingerprint_provider = api_fingerprint_provider
        self._api_model_provider = api_model_provider or (lambda: None)
        self._stop_manual_realtime = stop_manual_realtime
        self._client = client if client is not None else Overlay2Client(self)
        self._realtime = ScreenRealtimeController(
            task_runner=task_runner, client=self._client,
            capture_manager=capture_manager, parent=self,
        )
        self._client.connectionChanged.connect(self._on_connection_changed)
        self._client.acknowledged.connect(self._on_client_ack)
        self._client.failed.connect(self._on_client_failed)
        self._realtime.statusChanged.connect(self._set_message)
        self._realtime.runningChanged.connect(self._on_realtime_running)
        self._targets: list = []
        self._selected = None
        self._filter = None
        self._message = ""
        self._active_key = None
        self._op_counter = 0

        self._preflight: dict | None = None
        self._ack_timer = QTimer(self)
        self._ack_timer.setSingleShot(True)
        self._ack_timer.timeout.connect(self._on_preflight_timeout)
        self._ping_retry_timer = QTimer(self)
        self._ping_retry_timer.setSingleShot(True)
        self._ping_retry_timer.timeout.connect(self._attempt_preflight_ping)

        self._preview: dict | None = None
        self._preview_clear_timer = QTimer(self)
        self._preview_clear_timer.setSingleShot(True)
        self._preview_clear_timer.timeout.connect(self._on_preview_clear_timeout)
        self._preview_foreground_timer = QTimer(self)
        self._preview_foreground_timer.setInterval(FOREGROUND_WAIT_MS)
        self._preview_foreground_timer.timeout.connect(self._poll_preview_foreground)
        self._resume_wait: dict | None = None
        self._resume_timer = QTimer(self)
        self._resume_timer.setInterval(RESUME_WAIT_MS)
        self._resume_timer.timeout.connect(self._poll_resume_wait)

    @property
    def client(self):
        return self._client

    @property
    def realtime(self):
        return self._realtime

    @property
    def is_running(self) -> bool:
        return self._realtime.is_running

    @property
    def is_preparing(self) -> bool:
        return self._preflight is not None

    @property
    def is_previewing(self) -> bool:
        return self._preview is not None or self._resume_wait is not None

    @property
    def is_busy(self) -> bool:
        return self.is_preparing or self.is_previewing

    @property
    def message(self) -> str:
        return self._message

    @property
    def selected_target(self):
        return self._selected

    @property
    def targets(self) -> list:
        return list(self._targets)

    @property
    def region_filter(self):
        return self._filter

    @property
    def overlay_connected(self) -> bool:
        return bool(self._client.is_connected)

    def _set_message(self, text: str) -> None:
        self._message = str(text or "")
        self.messageChanged.emit(self._message)

    def _emit_state(self) -> None:
        self.stateChanged.emit()

    def _provide_api_model(self) -> str:
        try:
            return str(self._api_model_provider() or "").strip()
        except Exception:
            return ""

    @staticmethod
    def _normalize_backend_value(value) -> str:
        from hytrans.api_settings import normalize_backend
        return normalize_backend(value)

    def _active_settings_key(self, settings, fingerprint, api_model: str | None = None) -> tuple:
        from mekicopy_realtime import normalize_interval
        if api_model is None:
            api_model = self._provide_api_model()
        try:
            backend = self._normalize_backend_value(settings.hytrans_backend)
        except Exception:
            backend = str(settings.hytrans_backend or "")
        return (
            settings.ocr_engine,
            settings.source_language,
            backend,
            settings.hytrans_model_id,
            settings.hytrans_port,
            normalize_interval(settings.realtime_ocr_interval),
            self._provide_api_model() if api_model is None else str(api_model or "").strip(),
            bool(settings.overlayer_exclude_from_capture),
            str(fingerprint),
        )

    # -- targets ------------------------------------------------------

    def refresh_targets(self) -> None:
        if self.is_running or self.is_busy:
            return
        old_target = self._selected
        old_key = old_target.key if old_target is not None else None
        had_selection = old_target is not None
        try:
            targets = enumerate_targets(self._capture_manager)
        except Exception as exc:
            self._targets = []
            self._selected = None
            self._filter = None
            self._realtime.set_region_filter(None)
            self._set_message(f"인식 대상을 열거하지 못했습니다: {exc}")
            self.targetsChanged.emit()
            self._emit_state()
            return
        self._targets = list(targets)
        selected = None
        if old_key is not None:
            selected = next((target for target in targets if target.key == old_key), None)
        elif not had_selection and targets:
            selected = targets[0]
        if selected is None or old_key != getattr(selected, "key", None):
            self._filter = None
            self._realtime.set_region_filter(None)
        self._selected = selected
        self.targetsChanged.emit()
        self._emit_state()

    def select_target(self, target) -> None:
        new_key = getattr(target, "key", None) if target is not None else None
        old_key = self._selected.key if self._selected is not None else None
        if new_key == old_key:
            if target is not None:
                self._selected = target
            self.targetsChanged.emit()
            self._emit_state()
            return
        if self.is_running or self.is_busy:
            self._cancel_operations("실행 중에는 인식 대상을 바꿀 수 없습니다.")
            if self._realtime.is_running:
                self._realtime.stop("인식 대상이 변경되어 화면 전체 번역을 중지했습니다.")
            self._active_key = None
        self._selected = target if new_key is not None else None
        self._filter = None
        self._realtime.set_region_filter(None)
        self.targetsChanged.emit()
        self._emit_state()

    def _resolve_for_start(self, target_ok: bool = True):
        """Return (geometry, error_message)."""
        if self._selected is None:
            return None, "인식할 모니터나 창을 먼저 선택해 주세요."
        try:
            geometry = resolve_target(self._selected, capture_manager=self._capture_manager)
        except Exception as exc:
            return None, f"인식 대상을 확인하지 못했습니다: {exc}"
        state = geometry.state
        if state in (TARGET_GONE, TARGET_DISPLAY_CHANGED):
            return None, geometry.message or "인식 대상을 찾을 수 없습니다. 다시 선택해 주세요."
        if state == TARGET_ACTIVE and geometry.visible_rect is None:
            return None, "인식할 화면 영역이 없습니다. 대상을 다시 선택해 주세요."
        if state not in (TARGET_ACTIVE, TARGET_MINIMIZED, TARGET_WAITING_FOREGROUND):
            return None, "인식 대상을 지금 사용할 수 없습니다."
        return geometry, None

    # -- unified preflight -------------------------------------------

    @staticmethod
    def _valid_health_backends() -> set[str]:
        from hytrans.api_settings import BROWSER_BACKENDS, NATIVE_BACKENDS, PROVIDERS
        return {"local", *BROWSER_BACKENDS, *NATIVE_BACKENDS, *PROVIDERS}

    def check_connections(self) -> bool:
        return self._begin_preflight(start_after=False)

    def start(self) -> bool:
        return self._begin_preflight(start_after=True)

    def _begin_preflight(self, start_after: bool) -> bool:
        if self.is_busy:
            self._set_message("이미 준비 작업이 진행 중입니다.")
            return False
        if start_after and self.is_running:
            return False
        settings = self._settings_provider()
        if settings.ocr_engine not in SCREEN_OCR_ENGINES:
            self._set_message(WINDOWS_OCR_MESSAGE)
            return False
        from source_languages import supports_ocr_language
        if not supports_ocr_language(settings.ocr_engine, settings.source_language):
            self._set_message("선택한 OCR 엔진에서 이 원문 언어를 사용할 수 없습니다.")
            return False
        if self._selected is None:
            self._set_message("인식할 모니터나 창을 먼저 선택해 주세요.")
            return False
        if not self._client.is_connected or self._client.generation is None:
            self._set_message("MekiOverlayer2가 연결되어 있지 않습니다. 번역 결과 표시기 실행을 눌러 주세요.")
            return False
        geometry, error = self._resolve_for_start()
        if error:
            self._set_message(error)
            return False
        fingerprint = self._api_fingerprint_provider()
        api_model = self._provide_api_model()
        try:
            backend = self._normalize_backend_value(settings.hytrans_backend)
        except Exception as exc:
            self._set_message(f"번역 backend 설정이 올바르지 않습니다: {exc}")
            return False
        settings_key = self._active_settings_key(settings, fingerprint, api_model)
        if start_after and self._realtime.has_pending_tasks():
            self._set_message("이전 화면 전체 번역 작업이 아직 끝나지 않았습니다.")
            return False
        snapshot = {
            "ocr_engine": settings.ocr_engine,
            "source_language": settings.source_language,
            "hytrans_port": int(settings.hytrans_port),
            "hytrans_backend": backend,
            "hytrans_model_id": settings.hytrans_model_id,
            "api_model": api_model,
            "exclude": bool(settings.overlayer_exclude_from_capture),
        }
        self._op_counter += 1
        op_id = self._op_counter
        event = threading.Event()
        self._preflight = {
            "id": op_id,
            "start_after": bool(start_after),
            "event": event,
            "snapshot": snapshot,
            "settings_key": settings_key,
            "fingerprint": str(fingerprint),
            "target_key": self._selected.key,
            "generation": int(self._client.generation),
            "stage": "worker",
            "seq": None,
            "ping_seq": None,
            "ping_deadline": 0.0,
            "state": "",
        }
        self._set_message("모든 도구의 연결 상태를 확인하는 중…" if not start_after else "실시간 번역을 준비하는 중…")
        self._emit_state()
        self._submit_preflight_worker(op_id, snapshot, event)
        return True

    def _submit_preflight_worker(self, op_id: int, snapshot: dict, event: threading.Event) -> None:
        from mekicopy_companions import _json_request, _probe_service, _validate_service_health

        def work():
            if event.is_set():
                raise RuntimeError("연결 확인이 취소되었습니다.")
            base = f"http://127.0.0.1:{snapshot['hytrans_port']}"
            health = _json_request(f"{base}/health", timeout=2.0)
            if event.is_set():
                raise RuntimeError("연결 확인이 취소되었습니다.")
            if not isinstance(health, dict):
                raise RuntimeError("HYTrans /health 응답이 올바르지 않습니다.")
            _validate_service_health("HYTrans", health)
            response_backend = health.get("backend")
            if not isinstance(response_backend, str) or not response_backend.strip():
                raise RuntimeError("HYTrans 응답에 backend 정보가 없습니다.")
            try:
                valid_backends = self._valid_health_backends()
            except Exception:
                valid_backends = {"local", "translator_api", "hdtrans"}
            if response_backend not in valid_backends:
                raise RuntimeError(f"HYTrans 응답 backend를 알 수 없습니다: {response_backend}")
            from hytrans.api_settings import normalize_backend
            if normalize_backend(response_backend) != snapshot["hytrans_backend"]:
                raise RuntimeError("실행 중인 HYTrans의 backend가 선택한 설정과 다릅니다.")
            language = str(health.get("sourceLanguage") or "ja")
            if language != snapshot["source_language"]:
                raise RuntimeError("실행 중인 HYTrans의 원문 언어가 선택한 설정과 다릅니다.")
            backend = snapshot["hytrans_backend"]
            if backend == "local":
                from hytrans.model_files import get_model_profile
                profile = get_model_profile(snapshot["hytrans_model_id"])
                expected_model = profile.model_id
                if health.get("dtype") != profile.dtype:
                    raise RuntimeError("실행 중인 HYTrans의 dtype이 선택한 모델과 다릅니다.")
            elif backend == "translator_api":
                expected_model = "Browser Translator API"
            elif backend == "hdtrans":
                expected_model = "hdTrans"
            else:
                expected_model = str(snapshot.get("api_model") or "").strip()
                if not expected_model:
                    raise RuntimeError("선택한 API 번역 프로필의 모델이 비어 있습니다.")
            if str(health.get("model") or "") != expected_model:
                raise RuntimeError("실행 중인 HYTrans의 모델이 선택한 설정과 다릅니다.")
            if event.is_set():
                raise RuntimeError("연결 확인이 취소되었습니다.")
            state = _probe_service("HYTrans", base, timeout=2.0, health=health)
            if event.is_set():
                raise RuntimeError("연결 확인이 취소되었습니다.")
            return state

        def success(state):
            self._on_preflight_worker_success(op_id, state)

        def error(exc):
            self._on_preflight_worker_error(op_id, exc)

        try:
            accepted = self._task_runner.submit(
                CHECK_TASK_KEY, work, on_success=success, on_error=error,
            )
        except Exception as exc:
            self._fail_preflight(op_id, f"연결 확인을 시작하지 못했습니다: {exc}")
            return
        if not accepted:
            self._fail_preflight(op_id, "이미 연결 상태를 확인하고 있습니다.")

    def _preflight_current(self, op_id: int) -> dict | None:
        current = self._preflight
        if current is None or current.get("id") != op_id:
            return None
        if current["event"].is_set():
            return None
        return current

    def _on_preflight_worker_success(self, op_id: int, state) -> None:
        current = self._preflight_current(op_id)
        if current is None:
            return
        current["state"] = str(state)
        if not self._revalidate_preflight_context(current):
            return
        seq = None
        try:
            seq = self._client.configure(current["snapshot"]["exclude"])
        except Exception:
            seq = None
        if seq is None:
            self._fail_preflight(op_id, "MekiOverlayer2 설정 메시지를 보내지 못했습니다.")
            return
        current["stage"] = "configure"
        current["seq"] = int(seq)
        current["ping_seq"] = None
        self._ack_timer.start(ACK_TIMEOUT_MS)

    def _on_preflight_worker_error(self, op_id: int, exc) -> None:
        if self._preflight_current(op_id) is None:
            return
        self._fail_preflight(op_id, f"연결 확인 실패: {exc}")

    def _current_settings_match(self, current: dict) -> bool:
        try:
            settings = self._settings_provider()
            key = self._active_settings_key(settings, self._api_fingerprint_provider())
            target = self._selected
            return (
                key == current["settings_key"]
                and target is not None
                and target.key == current["target_key"]
                and self._client.is_connected
                and self._client.generation == current["generation"]
            )
        except Exception:
            return False

    def _revalidate_preflight_context(self, current: dict) -> bool:
        if not self._current_settings_match(current):
            self._fail_preflight(current["id"], "설정 또는 인식 대상이 변경되어 준비를 취소했습니다.")
            return False
        _geometry, error = self._resolve_for_start()
        if error:
            self._fail_preflight(current["id"], error)
            return False
        return True

    def _fail_preflight(self, op_id: int, message: str) -> None:
        current = self._preflight
        if current is None or current.get("id") != op_id:
            return
        current["event"].set()
        self._ack_timer.stop()
        self._ping_retry_timer.stop()
        self._preflight = None
        self._set_message(message)
        self._emit_state()

    def _on_preflight_timeout(self) -> None:
        current = self._preflight
        if current is None:
            return
        self._fail_preflight(current["id"], "MekiOverlayer2 응답 시간이 초과되었습니다.")

    def _attempt_preflight_ping(self) -> None:
        current = self._preflight
        if current is None or current.get("stage") not in ("ping_wait", "ping"):
            return
        if current["event"].is_set():
            return
        now = time.monotonic()
        if now >= current["ping_deadline"]:
            self._fail_preflight(current["id"], "MekiOverlayer2 ping 응답 시간이 초과되었습니다.")
            return
        try:
            seq = self._client.ping()
        except Exception:
            seq = None
        if seq is None:
            try:
                if bool(getattr(self._client, "ping_pending", False)):
                    self._ping_retry_timer.start(PING_RETRY_MS)
                    return
            except Exception:
                pass
            self._fail_preflight(current["id"], "MekiOverlayer2 ping을 보내지 못했습니다.")
            return
        current["ping_seq"] = int(seq)
        current["stage"] = "ping"
        remaining = max(1, int((current["ping_deadline"] - time.monotonic()) * 1000))
        self._ack_timer.start(remaining)

    def _on_preflight_configure_ack(self, current: dict, message: dict) -> None:
        if message.get("ok") is not True:
            self._fail_preflight(current["id"], "MekiOverlayer2 설정 적용이 거부되었습니다.")
            return
        current["stage"] = "ping_wait"
        current["ping_deadline"] = time.monotonic() + ACK_TIMEOUT_MS / 1000.0
        self._attempt_preflight_ping()

    def _on_preflight_ping_ack(self, current: dict, message: dict) -> None:
        if message.get("ok") is not True:
            self._fail_preflight(current["id"], "MekiOverlayer2 ping 확인이 거부되었습니다.")
            return
        self._ack_timer.stop()
        self._ping_retry_timer.stop()
        if not self._current_settings_match(current):
            self._fail_preflight(current["id"], "설정 또는 인식 대상이 변경되어 준비를 취소했습니다.")
            return
        _geometry, error = self._resolve_for_start()
        if error:
            self._fail_preflight(current["id"], error)
            return
        if current["event"].is_set():
            return
        if current["start_after"]:
            self._finish_preflight_start(current)
        else:
            self._preflight = None
            self._set_message(
                f"연결 정상 · HYTrans {current.get('state') or 'READY'} · MekiOverlayer2 연결됨 · "
                f"OCR {current['snapshot']['ocr_engine']}"
            )
            self._emit_state()

    def _finish_preflight_start(self, current: dict) -> None:
        op_id = current["id"]
        if self._realtime.has_pending_tasks():
            self._fail_preflight(op_id, "이전 화면 전체 번역 작업이 남아 있어 시작하지 못했습니다.")
            return
        if self._stop_manual_realtime is not None:
            try:
                problem = self._stop_manual_realtime()
            except Exception as exc:
                problem = str(exc)
            if problem:
                self._fail_preflight(op_id, str(problem))
                return
        if self._preflight_current(op_id) is None:
            return
        try:
            settings = self._settings_provider()
            session = ScreenSession.from_settings(
                settings, generation=current["generation"],
                api_fingerprint=current["fingerprint"],
            )
            self._realtime.set_region_filter(self._filter)
            started = self._realtime.start(self._selected, session)
        except Exception as exc:
            self._fail_preflight(op_id, f"화면 전체 번역을 시작하지 못했습니다: {exc}")
            return
        if not started or not self._realtime.is_running:
            self._active_key = None
            self._fail_preflight(op_id, self._message or "화면 전체 번역을 시작하지 못했습니다.")
            return
        self._active_key = current["settings_key"]
        self._preflight = None
        self._emit_state()

    # -- overlay acks -------------------------------------------------

    def _on_client_ack(self, message: dict) -> None:
        current = self._preflight
        if current is not None:
            if message.get("generation") != current["generation"]:
                pass
            elif current["stage"] == "configure":
                if (message.get("forType") == "configure"
                        and message.get("forSeq") == current["seq"]):
                    self._ack_timer.stop()
                    self._on_preflight_configure_ack(current, message)
                    return
            elif current["stage"] == "ping":
                if (message.get("forType") == "ping"
                        and message.get("forSeq") == current["ping_seq"]):
                    self._on_preflight_ping_ack(current, message)
                    return
        preview = self._preview
        if preview is not None and preview.get("stage") == "clear_wait":
            if (
                message.get("generation") == preview.get("generation")
                and message.get("forType") == "clear"
                and message.get("forSeq") == preview.get("clear_seq")
            ):
                if message.get("ok") is True:
                    self._preview_clear_timer.stop()
                    preview["stage"] = "after_clear"
                    self._preview_begin_target_check(preview["id"])
                else:
                    self._preview_clear_timer.stop()
                    self._finish_preview(preview["id"], "화면 지우기 요청이 거부되어 미리보기를 취소했습니다.", resume=False)
                return

    # -- preview ------------------------------------------------------

    def preview(self) -> bool:
        if self.is_busy:
            return False
        settings = self._settings_provider()
        if settings.ocr_engine not in SCREEN_OCR_ENGINES:
            self._set_message(WINDOWS_OCR_MESSAGE)
            return False
        from source_languages import supports_ocr_language
        if not supports_ocr_language(settings.ocr_engine, settings.source_language):
            self._set_message("선택한 OCR 엔진에서 이 원문 언어를 사용할 수 없습니다.")
            return False
        if self._selected is None:
            self._set_message("인식할 모니터나 창을 먼저 선택해 주세요.")
            return False
        self._op_counter += 1
        op_id = self._op_counter
        was_running = self._realtime.is_running
        preview = {
            "id": op_id,
            "event": threading.Event(),
            "stage": "start",
            "resume_requested": bool(was_running),
            "generation": self._client.generation if self._client.is_connected else None,
            "clear_seq": None,
            "foreground_waits": 0,
            "dialog": None,
            "settings_key": self._active_settings_key(settings, self._api_fingerprint_provider()),
            "target_key": self._selected.key,
            "geometry": None,
            "snapshot": None,
        }
        self._preview = preview
        self._set_message("탐지 영역 미리보기를 준비하는 중…")
        self._emit_state()
        if was_running:
            try:
                clear_seq = self._realtime.stop("탐지 영역 미리보기를 준비하는 중…")
            except Exception:
                clear_seq = None
            self._active_key = None
        else:
            clear_seq = None
            if self._client.is_connected:
                try:
                    clear_seq = self._client.clear()
                except Exception:
                    clear_seq = None
        if self._client.is_connected:
            if clear_seq is None:
                self._finish_preview(op_id, "화면을 지우지 못해 미리보기를 취소했습니다.", resume=False)
                return False
            preview["clear_seq"] = int(clear_seq)
            preview["stage"] = "clear_wait"
            self._preview_clear_timer.start(ACK_TIMEOUT_MS)
            return True
        self._preview_begin_target_check(op_id)
        return True

    def _preview_current(self, op_id: int) -> dict | None:
        preview = self._preview
        if preview is None or preview.get("id") != op_id:
            return None
        if preview["event"].is_set():
            return None
        return preview

    def _on_preview_clear_timeout(self) -> None:
        preview = self._preview
        if preview is None or preview.get("stage") != "clear_wait":
            return
        self._finish_preview(preview["id"], "화면 지우기 응답 시간이 초과되어 미리보기를 취소했습니다.", resume=False)

    def _preview_begin_target_check(self, op_id: int) -> None:
        if self._preview_current(op_id) is None:
            return
        self._preview_start_geometry_check(op_id)

    def _preview_start_geometry_check(self, op_id: int) -> None:
        preview = self._preview_current(op_id)
        if preview is None or self._selected is None:
            return
        try:
            geometry = resolve_target(self._selected, capture_manager=self._capture_manager)
        except Exception as exc:
            self._finish_preview(op_id, f"인식 대상을 확인하지 못했습니다: {exc}", resume=False)
            return
        if geometry.state in (TARGET_GONE, TARGET_DISPLAY_CHANGED):
            self._finish_preview(op_id, geometry.message or "대상 화면을 찾을 수 없습니다.", resume=False)
            return
        if geometry.state == TARGET_ACTIVE and geometry.visible_rect is not None and geometry.full_rect is not None:
            self._begin_preview_capture(op_id, geometry)
            return
        preview["foreground_waits"] = 0
        self._preview_foreground_timer.start()
        self._set_message("대상 화면이 활성화되면 미리보기를 계속합니다…")

    def _poll_preview_foreground(self) -> None:
        preview = self._preview
        if preview is None:
            self._preview_foreground_timer.stop()
            return
        if preview["event"].is_set() or self._selected is None:
            self._preview_foreground_timer.stop()
            return
        preview["foreground_waits"] += 1
        if preview["foreground_waits"] > FOREGROUND_WAIT_TICKS:
            self._preview_foreground_timer.stop()
            self._finish_preview(preview["id"], "대상 창이 전면으로 돌아오지 않아 미리보기를 취소했습니다.", resume=False)
            return
        try:
            geometry = resolve_target(self._selected, capture_manager=self._capture_manager)
        except Exception as exc:
            self._preview_foreground_timer.stop()
            self._finish_preview(preview["id"], f"인식 대상을 확인하지 못했습니다: {exc}", resume=False)
            return
        if geometry.state in (TARGET_GONE, TARGET_DISPLAY_CHANGED):
            self._preview_foreground_timer.stop()
            self._finish_preview(preview["id"], geometry.message or "대상 화면을 찾을 수 없습니다.", resume=False)
            return
        if geometry.state == TARGET_ACTIVE and geometry.visible_rect is not None and geometry.full_rect is not None:
            self._preview_foreground_timer.stop()
            self._begin_preview_capture(preview["id"], geometry)

    def _begin_preview_capture(self, op_id: int, geometry) -> None:
        preview = self._preview_current(op_id)
        if preview is None:
            return
        boundary = geometry.visible_rect
        full_rect = geometry.full_rect
        if boundary is None or full_rect is None:
            self._finish_preview(op_id, "인식할 화면 영역이 없어 미리보기를 취소했습니다.", resume=False)
            return
        settings = self._settings_provider()
        snapshot = {
            "ocr_engine": settings.ocr_engine,
            "source_language": settings.source_language,
        }
        event = preview["event"]
        preview["stage"] = "capturing"
        preview["geometry"] = geometry
        preview["snapshot"] = snapshot
        preview["settings_key"] = self._active_settings_key(settings, self._api_fingerprint_provider())
        preview["target_key"] = self._selected.key

        def work():
            if event.is_set():
                raise RuntimeError("미리보기 작업이 취소되었습니다.")
            from mekicopy_capture import CaptureStatus
            result = self._capture_manager.capture_region(boundary)
            if event.is_set():
                raise RuntimeError("미리보기 작업이 취소되었습니다.")
            if result is None or getattr(result, "image", None) is None or getattr(result, "region", None) is None:
                raise RuntimeError("화면을 캡처하지 못했습니다.")
            if str(getattr(result, "status", "")) not in (CaptureStatus.OK, CaptureStatus.REGION_CLAMPED):
                raise RuntimeError(f"화면 캡처 상태가 정상이 아닙니다: {getattr(result, 'status', '')}")
            region_obj = result.region
            region = PixelRect(
                int(region_obj.left), int(region_obj.top),
                int(region_obj.left) + int(region_obj.width),
                int(region_obj.top) + int(region_obj.height),
            )
            if (region.width <= 0 or region.height <= 0
                    or result.image.width != region.width or result.image.height != region.height):
                raise RuntimeError("캡처 이미지 크기가 반환된 영역과 일치하지 않습니다.")
            if region.intersection(boundary) != region:
                raise RuntimeError("캡처 영역이 요청한 대상 범위를 벗어났습니다.")
            if region.intersection(full_rect) != region:
                raise RuntimeError("캡처 영역이 대상 창 범위를 벗어났습니다.")
            if event.is_set():
                raise RuntimeError("미리보기 작업이 취소되었습니다.")
            from mekicopy_ocr import recognize_image_lines
            lines = recognize_image_lines(
                result.image, ocr_engine=snapshot["ocr_engine"],
                source_language=snapshot["source_language"],
                is_cancelled=event.is_set,
            )
            if event.is_set():
                raise RuntimeError("미리보기 작업이 취소되었습니다.")
            return result, group_lines(lines), region

        def success(payload):
            self._on_preview_capture_success(op_id, payload)

        def error(exc):
            self._on_preview_capture_error(op_id, exc)

        try:
            accepted = self._task_runner.submit(
                PREVIEW_TASK_KEY, work, on_success=success, on_error=error,
            )
        except Exception as exc:
            self._finish_preview(op_id, f"탐지 영역 미리보기 실패: {exc}", resume=False)
            return
        if not accepted:
            self._finish_preview(op_id, "이미 미리보기 작업이 진행 중입니다.", resume=False)

    def _on_preview_capture_error(self, op_id: int, exc) -> None:
        if self._preview_current(op_id) is None:
            return
        self._finish_preview(op_id, f"탐지 영역 미리보기 실패: {exc}", resume=False)

    def _on_preview_capture_success(self, op_id: int, payload) -> None:
        preview = self._preview_current(op_id)
        if preview is None:
            return
        try:
            settings = self._settings_provider()
            if (self._selected is None or self._selected.key != preview["target_key"]
                    or self._active_settings_key(settings, self._api_fingerprint_provider()) != preview["settings_key"]):
                self._finish_preview(op_id, "대상 또는 설정이 변경되어 미리보기를 취소했습니다.", resume=False)
                return
            if self._client.is_connected != (preview["generation"] is not None):
                self._finish_preview(op_id, "표시기 연결 상태가 바뀌어 미리보기를 취소했습니다.", resume=False)
                return
            if preview["generation"] is not None and self._client.generation != preview["generation"]:
                self._finish_preview(op_id, "표시기 연결이 바뀌어 미리보기를 취소했습니다.", resume=False)
                return
            geometry = resolve_target(self._selected, capture_manager=self._capture_manager)
            if (geometry.state != TARGET_ACTIVE
                    or geometry.full_rect != preview["geometry"].full_rect
                    or geometry.visible_rect != preview["geometry"].visible_rect):
                self._finish_preview(op_id, "대상 화면이 바뀌어 미리보기를 취소했습니다.", resume=False)
                return
            result, blocks, region = payload
            self._show_preview(op_id, result.image, blocks, region, geometry.full_rect)
        except Exception as exc:
            self._finish_preview(op_id, f"탐지 영역 미리보기 실패: {exc}", resume=False)

    def _show_preview(self, op_id: int, image, blocks, capture_region: PixelRect, full_rect: PixelRect) -> None:
        preview = self._preview_current(op_id)
        if preview is None:
            return
        from mekicopy_screen_preview import ScreenPreviewDialog
        dialog = ScreenPreviewDialog(
            self.parent(), image=image, blocks=blocks,
            capture_region=capture_region, full_rect=full_rect,
            initial_filter=self._filter,
        )
        preview["dialog"] = dialog
        preview["stage"] = "dialog"
        try:
            accepted = dialog.exec() == dialog.DialogCode.Accepted
        finally:
            preview["dialog"] = None
        if self._preview is not preview or preview["event"].is_set() or preview["id"] != op_id:
            return
        if accepted:
            try:
                self._filter = dialog.selected_filter()
                self._realtime.set_region_filter(self._filter)
            except Exception:
                pass
        message = "탐지 영역 선택을 적용했습니다." if accepted else "탐지 영역 선택을 취소했습니다."
        self._finish_preview(op_id, message, resume=True)

    def _finish_preview(self, op_id: int, message: str, *, resume: bool) -> None:
        preview = self._preview
        if preview is None or preview.get("id") != op_id:
            return
        preview["event"].set()
        dialog = preview.get("dialog")
        preview["dialog"] = None
        self._preview_clear_timer.stop()
        self._preview_foreground_timer.stop()
        self._preview = None
        if dialog is not None:
            try:
                dialog.reject()
            except Exception:
                pass
        self._set_message(message)
        if resume and preview.get("resume_requested"):
            self._start_resume_wait()
        else:
            self._emit_state()

    def _start_resume_wait(self) -> None:
        if self._realtime.is_running:
            self._emit_state()
            return
        self._resume_wait = {
            "ticks": 0,
        }
        self._set_message("이전 작업이 끝나기를 기다린 뒤 화면 전체 번역을 다시 시작합니다…")
        self._resume_timer.start()
        self._emit_state()

    def _poll_resume_wait(self) -> None:
        if self._resume_wait is None:
            self._resume_timer.stop()
            return
        self._resume_wait["ticks"] += 1
        if self._realtime.has_pending_tasks():
            if self._resume_wait["ticks"] >= RESUME_WAIT_TICKS:
                self._resume_timer.stop()
                self._resume_wait = None
                self._set_message("이전 작업이 끝나지 않아 자동으로 다시 시작하지 않았습니다. 다시 시작해 주세요.")
                self._emit_state()
            return
        self._resume_timer.stop()
        self._resume_wait = None
        self._emit_state()
        self._begin_preflight(start_after=True)

    # -- cancellation / state changes --------------------------------

    def _cancel_operations(self, message: str) -> None:
        self._ack_timer.stop()
        self._ping_retry_timer.stop()
        self._preview_clear_timer.stop()
        self._preview_foreground_timer.stop()
        self._resume_timer.stop()
        if self._preflight is not None:
            self._preflight["event"].set()
            self._preflight = None
        dialog = None
        if self._preview is not None:
            self._preview["event"].set()
            dialog = self._preview.get("dialog")
            self._preview["dialog"] = None
            self._preview = None
        self._resume_wait = None
        if dialog is not None:
            try:
                dialog.reject()
            except Exception:
                pass
        if message:
            self._set_message(message)
        self._emit_state()

    def stop(self, reason: str | None = None) -> None:
        had_operation = self.is_busy
        if had_operation:
            self._cancel_operations(reason or "진행 중인 작업을 취소했습니다.")
        if self._realtime.is_running:
            self._realtime.stop(reason)
            self._active_key = None
        elif reason and not had_operation:
            self._set_message(reason)
        self._emit_state()

    def apply_settings(self, settings, api_fingerprint) -> bool:
        if self.is_running and self._active_key is not None:
            if self._active_settings_key(settings, api_fingerprint) != self._active_key:
                self.stop("설정이 변경되어 화면 전체 번역을 중지했습니다.")
                return False
        if self.is_busy:
            active = self._preflight or self._preview
            if active is not None:
                key = active.get("settings_key")
                if key is not None and self._active_settings_key(settings, api_fingerprint) != key:
                    self._cancel_operations("설정이 변경되어 진행 중인 작업을 취소했습니다.")
            return True
        if self._client.is_connected:
            try:
                self._client.configure(bool(settings.overlayer_exclude_from_capture))
            except Exception:
                pass
        return True

    def leave(self) -> None:
        if self.is_busy:
            self._cancel_operations("화면 전체 번역에서 나갔습니다.")
        if self._realtime.is_running:
            self._realtime.stop("화면 전체 번역에서 나갔습니다.")
        self._active_key = None
        self._filter = None
        self._realtime.set_region_filter(None)
        self._set_message("")
        if self._client.is_connected:
            try:
                self._client.stop()
            except Exception:
                pass
        self._emit_state()

    def close(self) -> None:
        if self.is_busy:
            self._cancel_operations("MekiCopy를 종료합니다.")
        if self._realtime.is_running:
            self._realtime.stop("MekiCopy를 종료합니다.")
        self._active_key = None
        self._preview_clear_timer.stop()
        self._preview_foreground_timer.stop()
        self._resume_timer.stop()
        try:
            self._client.stop()
        except Exception:
            pass

    def launch_overlay(self) -> bool:
        settings = self._settings_provider()
        if self._client.is_connected:
            self._client.configure(bool(settings.overlayer_exclude_from_capture))
            self._set_message("MekiOverlayer2가 이미 연결되어 있습니다.")
            return True
        self._set_message("MekiOverlayer2를 실행하는 중…")
        return self._client.start(exclude_from_capture=bool(settings.overlayer_exclude_from_capture))

    # -- connection events -------------------------------------------

    def _on_connection_changed(self, connected: bool) -> None:
        if connected:
            preview = self._preview
            if preview is not None and preview.get("generation") is None:
                self._cancel_operations("표시기 연결 상태가 바뀌어 미리보기를 취소했습니다.")
            self._set_message("MekiOverlayer2에 연결되었습니다.")
        else:
            if self._preflight is not None or self._preview is not None:
                self._cancel_operations("MekiOverlayer2 연결이 끊어졌습니다.")
            elif self._realtime.is_running:
                # Realtime handles its own connection loss; keep active state clean here too.
                pass
            self._set_message("MekiOverlayer2 연결이 끊어졌습니다.")
        self._emit_state()

    def _on_client_failed(self, message: str) -> None:
        self._set_message(str(message))
        if self.is_busy:
            self._cancel_operations(str(message))
        self._emit_state()

    def _on_realtime_running(self, running: bool) -> None:
        if not running:
            self._active_key = None
        self._emit_state()


__all__ = [
    "ScreenWorkflowController", "WINDOWS_OCR_MESSAGE",
    "CHECK_TASK_KEY", "PREVIEW_TASK_KEY",
]
