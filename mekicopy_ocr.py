from __future__ import annotations

import hashlib
from collections import deque
from contextlib import contextmanager
from pathlib import Path
import os
import threading
from functools import lru_cache
from typing import Callable

from PIL import Image
from PySide6.QtWidgets import QWidget
from mekicopy_theme import messagebox
from mekicopy_capture import (
    MIN_SIZE_PX,
    CaptureStatus,
    capture_problem_message as _capture_problem_message,
    capture_region_result,
    configure_capture_runtime,
)
from mekicopy_companions import overlay_config_payload, request_translation_and_show
from mekicopy_settings import AppSettings, load_settings
from mekicopy_runtime import (
    _get_app_dir,
    _cuda_driver_is_usable,
    _register_native_dll_directories,
    _get_resource_dir,
    _prepare_native_runtime_paths,
    _prepare_windowed_streams,
)
from system_logging import log_debug as _system_debug
from system_logging import log_error as _system_error
from system_logging import is_debug_enabled as _system_debug_enabled
from source_languages import (
    DEFAULT_OCR_ENGINE,
    DEFAULT_SOURCE_LANGUAGE,
    OCR_ENGINES,
    SOURCE_LANGUAGES,
    supports_ocr_language,
)
from mekicopy_screen_regions import OcrLine, PixelRect, rect_from_ltrb, rect_from_quad

_OCR_ENGINE = None
_PADDLE_OCR_ENGINE: tuple[str, object] | None = None
_LAST_RECOGNITION: tuple[object, str, tuple[int, int], bytes, str] | None = None
_LAST_LINE_RECOGNITION: tuple[object, str, str, tuple[int, int], bytes, tuple[OcrLine, ...]] | None = None
_SCREEN_OCR_ENGINES = ("meikiocr", "ppocr_v6_small", "ppocr_v6_medium")
_ORT_PRELOAD_READY = False
_ORT_GPU_RUNTIME_AVAILABLE = False
_OCR_PROGRESS: deque[tuple[str, Callable[[], bool] | None]] = deque(maxlen=1)
_OCR_PROGRESS_LOCK = threading.Lock()
_OCR_ENGINE_LOCK = threading.Lock()
_OCR_RUN_LOCK = threading.Lock()
OCR_MODEL_MANIFEST = {
    "meiki.text.detect.v0.1.960x544.onnx": (
        14_503_825,
        "40b6a016667745cae7d3055929ae3b8b1e7716aac795f5904cd3c2c7c3b8404b",
    ),
    "meiki.text.rec.v0.960x32.onnx": (
        18_593_254,
        "3e96bc772fbee9717e536a6353032bb944c3382dd2f6960ef4890decda43b000",
    ),
    "meiki.text.rec.v0.vertical.32x480.onnx": (
        12_872_961,
        "2c2a83a23bc3b7e6c63962175f507ecc6c5e85cc174f17bdec37d9bbd0bf895a",
    ),
}

def postprocess_text(text: str) -> str:
    return " ".join(text.split())


def _meikiocr_lines(results, image_size: tuple[int, int]) -> tuple[OcrLine, ...]:
    """Convert MeikiOCR character boxes to one location-preserving line each."""
    if results is None:
        raise OcrError("MeikiOCR returned no result collection.")
    lines: list[OcrLine] = []
    text_candidates = 0
    unusable = 0
    for order, item in enumerate(results):
        if not isinstance(item, dict):
            raise OcrError("MeikiOCR returned a malformed result item.")
        raw_text = item.get("text")
        if not isinstance(raw_text, str):
            raise OcrError("MeikiOCR result is missing its text.")
        text = postprocess_text(raw_text)
        if not text:
            continue
        text_candidates += 1
        boxes: list[PixelRect] = []
        valid_coordinate_fields = 0
        chars = item.get("chars")
        if isinstance(chars, (list, tuple)):
            for character in chars:
                if not isinstance(character, dict):
                    continue
                bbox = character.get("bbox")
                if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
                    continue
                try:
                    rect = rect_from_ltrb(*bbox, image_size=image_size)
                except (TypeError, ValueError):
                    continue
                valid_coordinate_fields += 1
                if rect is not None:
                    boxes.append(rect)
        if boxes:
            union = boxes[0]
            for rect in boxes[1:]:
                union = union.union(rect)
            lines.append(
                OcrLine(
                    text=text,
                    rect=union,
                    order=order,
                    is_vertical=bool(item.get("is_vertical", False)),
                )
            )
        elif valid_coordinate_fields == 0:
            unusable += 1
    if text_candidates and not lines and unusable == text_candidates:
        raise OcrError("MeikiOCR returned text without usable character coordinates.")
    return tuple(lines)


def _ppocr_lines(results, image_size: tuple[int, int]) -> tuple[OcrLine, ...]:
    """Convert PP-OCR boxes to lines using the outward-rounded quad bounds."""
    lines: list[OcrLine] = []
    for order, item in enumerate(results):
        if not isinstance(item, dict):
            raise OcrError("PP-OCR returned a malformed result item.")
        raw_text = item.get("text")
        if not isinstance(raw_text, str):
            raise OcrError("PP-OCR result is missing its text.")
        text = postprocess_text(raw_text)
        if not text:
            continue
        if "quad" not in item:
            raise OcrError("PP-OCR result is missing its detected box.")
        try:
            rect = rect_from_quad(item["quad"], image_size=image_size)
        except (TypeError, ValueError) as exc:
            raise OcrError("PP-OCR returned an invalid detected box.") from exc
        if rect is None:
            continue
        is_vertical = rect.height > rect.width * 1.5
        lines.append(OcrLine(text=text, rect=rect, order=order, is_vertical=is_vertical))
    return tuple(lines)


def _log_runtime_error(stage: str, exc: Exception) -> None:
    _system_error(stage, exc, component="MekiCopy")


def _log_runtime_message(stage: str, message: str) -> None:
    _system_debug(
        stage,
        message,
        component="MekiCopy",
        # Logging configuration is loaded once at startup and updated when
        # settings are saved.  Re-parsing settings.cfg on every diagnostic
        # would add needless disk work to capture/OCR paths.
        enabled=_system_debug_enabled(),
    )


configure_capture_runtime(
    app_dir_provider=_get_app_dir,
    error_logger=_log_runtime_error,
    message_logger=_log_runtime_message,
)


def _publish_ocr_progress(message: str, is_cancelled: Callable[[], bool] | None = None) -> None:
    _check_ocr_cancelled(is_cancelled)
    with _OCR_PROGRESS_LOCK:
        _OCR_PROGRESS.append((message, is_cancelled))
    _log_runtime_message("ocr_runtime", message)


def take_ocr_progress() -> str | None:
    """Consume the newest worker status from the UI thread."""
    with _OCR_PROGRESS_LOCK:
        item = _OCR_PROGRESS.pop() if _OCR_PROGRESS else None
    if item is None:
        return None
    message, is_cancelled = item
    return None if is_cancelled is not None and is_cancelled() else message


def _preload_onnxruntime_gpu_dlls(is_cancelled: Callable[[], bool] | None = None) -> bool:
    """Prepare CUDA only for a usable NVIDIA driver; failures keep OCR on CPU."""
    global _ORT_PRELOAD_READY, _ORT_GPU_RUNTIME_AVAILABLE
    _check_ocr_cancelled(is_cancelled)
    if _ORT_PRELOAD_READY:
        return _ORT_GPU_RUNTIME_AVAILABLE
    _ORT_PRELOAD_READY = True
    _ORT_GPU_RUNTIME_AVAILABLE = False
    if not _cuda_driver_is_usable():
        return False
    try:
        import onnxruntime as ort
        if "CUDAExecutionProvider" not in ort.get_available_providers():
            return False
        from gpu_runtime import prepare_gpu_runtime

        def progress(message: str) -> None:
            _publish_ocr_progress(message, is_cancelled)

        directories = prepare_gpu_runtime(Path(_get_resource_dir()), progress=progress)
        _check_ocr_cancelled(is_cancelled)
        if not directories:
            raise RuntimeError("GPU runtime contains no DLL directories")
        _register_native_dll_directories(directories)
        for directory in directories:
            path = Path(directory)
            has_cuda = any(path.glob("cudart*.dll")) or any(path.glob("cublas*.dll"))
            has_cudnn = any(path.glob("cudnn*.dll"))
            ort.preload_dlls(cuda=has_cuda, cudnn=has_cudnn, msvc=True, directory=str(path))
        _ORT_GPU_RUNTIME_AVAILABLE = True
        _publish_ocr_progress("GPU 준비 완료. OCR 엔진을 시작합니다.", is_cancelled)
    except OcrCancelledError:
        _ORT_PRELOAD_READY = False
        _ORT_GPU_RUNTIME_AVAILABLE = False
        raise
    except Exception as exc:
        _log_runtime_error("prepare_ocr_gpu_runtime", exc)
        if is_cancelled is not None and is_cancelled():
            _ORT_PRELOAD_READY = False
            _check_ocr_cancelled(is_cancelled)
        _publish_ocr_progress("GPU 준비를 완료하지 못해 CPU로 OCR을 시작합니다.", is_cancelled)
    return _ORT_GPU_RUNTIME_AVAILABLE


@lru_cache(maxsize=16)
def _valid_bundled_model(path: str, filename: str) -> bool:
    expected = OCR_MODEL_MANIFEST.get(filename)
    if expected is None:
        return False
    try:
        if os.path.getsize(path) != expected[0]:
            return False
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest() == expected[1]
    except OSError:
        return False


def _find_bundled_model(filename: str) -> str | None:
    candidate_dirs = [
        os.path.join(_get_app_dir(), "runtime_models"),
        os.path.join(_get_app_dir(), "runtime_models", "meikiocr"),
        os.path.join(_get_resource_dir(), "runtime_models"),
        os.path.join(_get_resource_dir(), "runtime_models", "meikiocr"),
    ]
    for directory in candidate_dirs:
        candidate = os.path.join(directory, filename)
        if _valid_bundled_model(candidate, filename):
            return candidate
    return None


def _patch_meikiocr_model_loader(meikiocr_ocr) -> None:
    if getattr(meikiocr_ocr, "_mekicopy_patched", False):
        return

    original_get_model_path = meikiocr_ocr._get_model_path

    def _local_first_model_path(repo_id: str, filename: str) -> str:
        local_path = _find_bundled_model(filename)
        if local_path:
            return local_path
        return original_get_model_path(repo_id, filename)

    meikiocr_ocr._get_model_path = _local_first_model_path
    meikiocr_ocr._mekicopy_patched = True


def _get_available_ort_providers() -> list[str]:
    try:
        import onnxruntime as ort
    except Exception as exc:
        _log_runtime_error("get_available_ort_providers", exc)
        return []
    try:
        return list(ort.get_available_providers())
    except Exception as exc:
        _log_runtime_error("get_available_ort_providers", exc)
        return []


def _engine_session_providers(engine) -> dict[str, list[str]]:
    """Return each MeikiOCR session's actual provider list when available."""

    result: dict[str, list[str]] = {}
    for name in ("det_session", "rec_session", "vrec_session"):
        session = getattr(engine, name, None)
        get_providers = getattr(session, "get_providers", None)
        if not callable(get_providers):
            continue
        try:
            result[name] = list(get_providers())
        except Exception as exc:
            _log_runtime_error(f"get_meikiocr_{name}_providers", exc)
    return result


def _create_meikiocr_engine(meikiocr_ocr, provider: str):
    engine = meikiocr_ocr.MeikiOCR(provider=provider)
    active_provider = getattr(engine, "active_provider", provider)
    session_providers = _engine_session_providers(engine)
    session_details = "\n".join(
        f"{name}: {', '.join(providers)}"
        for name, providers in session_providers.items()
    )
    _log_runtime_message(
        "create_meikiocr_engine",
        (
            f"requested_provider: {provider}\n"
            f"active_provider: {active_provider}\n"
            f"{session_details or 'session providers: unavailable'}"
        ),
    )

    if provider == "CUDAExecutionProvider":
        missing_cuda_sessions = [
            name
            for name, providers in session_providers.items()
            if "CUDAExecutionProvider" not in providers
        ]
        if active_provider != "CUDAExecutionProvider" or missing_cuda_sessions:
            # Each OCR stage uses an independent session. Keep successfully
            # accelerated stages when another stage falls back to CPU.
            if len(session_providers) == 3 and all(
                providers and providers[0] in ("CUDAExecutionProvider", "CPUExecutionProvider")
                for providers in session_providers.values()
            ) and any(providers[0] == "CUDAExecutionProvider" for providers in session_providers.values()):
                _log_runtime_message("mixed_meikiocr_providers", session_details)
                return engine
            complete_cpu_fallback = (
                active_provider == "CPUExecutionProvider"
                and all(
                    providers
                    and providers[0] == "CPUExecutionProvider"
                    and "CUDAExecutionProvider" not in providers
                    for providers in session_providers.values()
                )
            )
            if complete_cpu_fallback:
                _log_runtime_message(
                    "cuda_meikiocr_cpu_fallback",
                    "CUDA session creation fell back to CPU; reusing the verified CPU engine",
                )
                return engine

            detail = (
                "ONNX Runtime created the OCR engine without CUDA; "
                f"active_provider={active_provider}; "
                f"sessions_without_cuda={', '.join(missing_cuda_sessions) or 'none'}"
            )
            raise RuntimeError(detail)
    return engine


def _create_best_meikiocr_engine(meikiocr_ocr, *, allow_cuda: bool = True):
    available_providers = _get_available_ort_providers()
    _log_runtime_message(
        "onnxruntime_providers",
        "available_providers: " + ", ".join(available_providers),
    )

    if allow_cuda and "CUDAExecutionProvider" in available_providers:
        try:
            return _create_meikiocr_engine(meikiocr_ocr, "CUDAExecutionProvider")
        except Exception as exc:
            _log_runtime_error("create_cuda_meikiocr_engine", exc)
    else:
        _log_runtime_message(
            "cuda_provider_unavailable",
            "CUDA is unavailable for this session; using CPUExecutionProvider",
        )

    return _create_meikiocr_engine(meikiocr_ocr, "CPUExecutionProvider")


def _get_ocr_engine(is_cancelled: Callable[[], bool] | None = None):
    global _OCR_ENGINE
    with _ocr_lock(_OCR_ENGINE_LOCK, is_cancelled):
        if _OCR_ENGINE is not None:
            return _OCR_ENGINE

        _prepare_windowed_streams()
        _prepare_native_runtime_paths()
        os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
        os.environ.setdefault("TQDM_DISABLE", "1")
        os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")
        allow_cuda = _preload_onnxruntime_gpu_dlls(is_cancelled)
        import meikiocr.ocr as meikiocr_ocr

        _patch_meikiocr_model_loader(meikiocr_ocr)
        _OCR_ENGINE = _create_best_meikiocr_engine(meikiocr_ocr, allow_cuda=allow_cuda)
        return _OCR_ENGINE


class OcrError(RuntimeError):
    """A recoverable OCR engine or input failure."""


class OcrCancelledError(OcrError):
    """OCR initialization was cancelled before native inference started."""


def _check_ocr_cancelled(is_cancelled: Callable[[], bool] | None) -> None:
    if is_cancelled is not None and is_cancelled():
        raise OcrCancelledError("OCR 작업이 취소되었습니다.")


@contextmanager
def _ocr_lock(lock, is_cancelled: Callable[[], bool] | None):
    while True:
        _check_ocr_cancelled(is_cancelled)
        if lock.acquire(timeout=0.1):
            break
    try:
        _check_ocr_cancelled(is_cancelled)
        yield
    finally:
        lock.release()


def _get_ppocr_engine(ocr_engine: str, is_cancelled: Callable[[], bool] | None):
    from mekicopy_ppocr import PaddleOcrEngine, ensure_ppocr_models

    def progress(message: str) -> None:
        _publish_ocr_progress(message, is_cancelled)

    def check_cancel() -> None:
        _check_ocr_cancelled(is_cancelled)

    global _PADDLE_OCR_ENGINE
    if _PADDLE_OCR_ENGINE is None or _PADDLE_OCR_ENGINE[0] != ocr_engine:
        model_dir = ensure_ppocr_models(
            ocr_engine,
            bundled_roots=(
                Path(_get_app_dir()) / "runtime_models",
                Path(_get_resource_dir()) / "runtime_models",
            ),
            progress=progress,
            check_cancel=check_cancel,
        )
        allow_cuda = _preload_onnxruntime_gpu_dlls(is_cancelled)
        try:
            engine = PaddleOcrEngine(model_dir, allow_cuda=allow_cuda)
        except Exception as exc:
            if not allow_cuda:
                raise
            _log_runtime_error("create_cuda_ppocr_engine", exc)
            check_cancel()
            engine = PaddleOcrEngine(model_dir)
        check_cancel()
        _PADDLE_OCR_ENGINE = ocr_engine, engine
    return _PADDLE_OCR_ENGINE[1]


def recognize_image(
    image: Image.Image,
    *,
    ocr_engine: str = DEFAULT_OCR_ENGINE,
    source_language: str = DEFAULT_SOURCE_LANGUAGE,
    is_cancelled: Callable[[], bool] | None = None,
) -> str:
    """Recognize a capture, reusing successful inference for an identical frame."""
    global _LAST_RECOGNITION
    try:
        _check_ocr_cancelled(is_cancelled)
        _prepare_native_runtime_paths()
        import numpy as np

        if not image.width or not image.height:
            raise OcrError("captured image is empty")
        if not supports_ocr_language(ocr_engine, source_language):
            engine_label = OCR_ENGINES.get(ocr_engine, ocr_engine)
            language_label = SOURCE_LANGUAGES.get(source_language, source_language)
            raise OcrError(f"{engine_label}에서 {language_label} OCR을 사용할 수 없습니다.")
        with _ocr_lock(_OCR_RUN_LOCK, is_cancelled):
            if ocr_engine == DEFAULT_OCR_ENGINE:
                engine = _get_ocr_engine(is_cancelled)
            elif ocr_engine == "windows":
                from mekicopy_windows_ocr import recognize_windows
                engine = recognize_windows
            else:
                engine = _get_ppocr_engine(ocr_engine, is_cancelled)
            _check_ocr_cancelled(is_cancelled)
            rgb = image if image.mode == "RGB" else image.convert("RGB")
            pixels = rgb.tobytes("raw", "BGR")
            digest = hashlib.sha256(pixels).digest()
            previous = _LAST_RECOGNITION
            cache_key = (source_language, image.size, digest)
            if previous and previous[0] is engine and previous[1:4] == cache_key:
                return previous[4]
            image_data = np.frombuffer(pixels, dtype=np.uint8).reshape(image.height, image.width, 3)
            if ocr_engine == DEFAULT_OCR_ENGINE:
                results = engine.run_ocr(image_data)
            elif ocr_engine == "windows":
                results = engine(image_data, source_language)
            else:
                def check_cancel() -> None:
                    _check_ocr_cancelled(is_cancelled)

                results = engine.run_ocr(image_data, check_cancel=check_cancel)
            _check_ocr_cancelled(is_cancelled)
            text = postprocess_text("\n".join(line["text"] for line in results if line.get("text")))
            _LAST_RECOGNITION = engine, *cache_key, text
            return text
    except OcrError:
        raise
    except Exception as exc:
        _log_runtime_error("recognize_image", exc)
        raise OcrError(str(exc) or type(exc).__name__) from exc


def recognize_image_lines(
    image: Image.Image,
    *,
    ocr_engine: str,
    source_language: str,
    is_cancelled: Callable[[], bool] | None = None,
) -> tuple[OcrLine, ...]:
    """Recognize a capture into separate, location-preserving OCR lines.

    Windows OCR is deliberately unsupported in this path. The existing
    ``recognize_image`` string contract is left untouched.
    """
    global _LAST_LINE_RECOGNITION
    try:
        _check_ocr_cancelled(is_cancelled)
        if ocr_engine == "windows":
            raise OcrError(
                "Windows OCR은 화면 전체 번역에서 사용할 수 없습니다. "
                "MeikiOCR 또는 PP-OCRv6를 선택해 주세요."
            )
        if ocr_engine not in _SCREEN_OCR_ENGINES:
            raise OcrError(f"화면 전체 번역에서 지원하지 않는 OCR 엔진입니다: {ocr_engine}")
        if not supports_ocr_language(ocr_engine, source_language):
            engine_label = OCR_ENGINES.get(ocr_engine, ocr_engine)
            language_label = SOURCE_LANGUAGES.get(source_language, source_language)
            raise OcrError(f"{engine_label}에서 {language_label} OCR을 사용할 수 없습니다.")
        _prepare_native_runtime_paths()
        import numpy as np

        if not image.width or not image.height:
            raise OcrError("captured image is empty")
        with _ocr_lock(_OCR_RUN_LOCK, is_cancelled):
            if ocr_engine == DEFAULT_OCR_ENGINE:
                engine = _get_ocr_engine(is_cancelled)
            else:
                engine = _get_ppocr_engine(ocr_engine, is_cancelled)
            _check_ocr_cancelled(is_cancelled)
            rgb = image if image.mode == "RGB" else image.convert("RGB")
            pixels = rgb.tobytes("raw", "BGR")
            digest = hashlib.sha256(pixels).digest()
            cache_key = (engine, ocr_engine, source_language, image.size, digest)
            previous = _LAST_LINE_RECOGNITION
            if (
                previous
                and previous[0] is engine
                and previous[1:5] == cache_key[1:]
            ):
                return previous[5]
            image_data = np.frombuffer(pixels, dtype=np.uint8).reshape(
                image.height, image.width, 3
            )
            if ocr_engine == DEFAULT_OCR_ENGINE:
                results = engine.run_ocr(image_data)
                lines = _meikiocr_lines(results, image.size)
            else:
                def check_cancel() -> None:
                    _check_ocr_cancelled(is_cancelled)

                results = engine.run_ocr_with_boxes(image_data, check_cancel=check_cancel)
                lines = _ppocr_lines(results, image.size)
            _check_ocr_cancelled(is_cancelled)
            _LAST_LINE_RECOGNITION = (*cache_key, lines)
            return lines
    except OcrError:
        raise
    except Exception as exc:
        _log_runtime_error("recognize_image_lines", exc)
        raise OcrError(str(exc) or type(exc).__name__) from exc


def run_meikiocr(image_path: str) -> str:
    try:
        with Image.open(image_path) as source:
            return recognize_image(source)
    except OcrError:
        raise
    except Exception as exc:
        _log_runtime_error("run_meikiocr", exc)
        raise OcrError(str(exc) or type(exc).__name__) from exc


def capture_region(left: int, top: int, width: int, height: int) -> Image.Image:
    result = capture_region_result(left, top, width, height)
    if result.image is None:
        raise RuntimeError(_capture_problem_message(result))
    return result.image


def capture_ocr_image(left: int, top: int, width: int, height: int) -> Image.Image:
    """Capture a valid OCR frame without presenting a dialog."""
    if width < MIN_SIZE_PX or height < MIN_SIZE_PX:
        raise OcrError("OCR capture region is too small")
    result = capture_region_result(left, top, width, height)
    if result.status in (
        CaptureStatus.REGION_OUT_OF_BOUNDS,
        CaptureStatus.BLACK_FRAME_SUSPECTED,
        CaptureStatus.CAPTURE_EXCEPTION,
        CaptureStatus.SIZE_MISMATCH,
    ) or result.image is None:
        raise OcrError(_capture_problem_message(result))
    return result.image


def ocr_region(
    left: int,
    top: int,
    width: int,
    height: int,
    parent: QWidget | None = None,
    *,
    settings: AppSettings | None = None,
) -> str | None:
    if width < MIN_SIZE_PX or height < MIN_SIZE_PX:
        messagebox.showerror("MekiCopy", "캡처 영역이 너무 작습니다.", parent=parent)
        return None
    result = capture_region_result(left, top, width, height)
    if result.status in (
        CaptureStatus.REGION_OUT_OF_BOUNDS,
        CaptureStatus.BLACK_FRAME_SUSPECTED,
        CaptureStatus.CAPTURE_EXCEPTION,
        CaptureStatus.SIZE_MISMATCH,
    ):
        messagebox.showwarning("MekiCopy", _capture_problem_message(result), parent=parent)
        return None
    if result.image is None:
        messagebox.showwarning("MekiCopy", _capture_problem_message(result), parent=parent)
        return None
    try:
        active_settings = settings if settings is not None else load_settings()
        return recognize_image(
            result.image,
            ocr_engine=active_settings.ocr_engine,
            source_language=active_settings.source_language,
        )
    except OcrError as exc:
        messagebox.showerror("MekiCopy", f"OCR 실행 실패:\n{exc}", parent=parent)
        return None


def ocr_and_translate(
    left: int,
    top: int,
    width: int,
    height: int,
    notify: bool = True,
    parent: QWidget | None = None,
    on_translation_complete: Callable[[], None] | None = None,
) -> None:
    """Translate a one-shot CLI/bookmark capture with the saved tool settings."""
    settings = load_settings()
    text = ocr_region(left, top, width, height, parent=parent, settings=settings)
    if text is None:
        return
    if not text.strip():
        messagebox.showwarning("MekiCopy", "인식된 텍스트가 없습니다.", parent=parent)
        return
    try:
        request_translation_and_show(
            text,
            hytrans_url=f"http://127.0.0.1:{settings.hytrans_port}",
            overlayer_url=f"http://127.0.0.1:{settings.overlayer_port}",
            overlayer_config=overlay_config_payload(settings),
            source_language=settings.source_language,
        )
    except Exception as exc:
        _log_runtime_error("ocr_and_translate", exc)
        messagebox.showerror("MekiCopy", f"번역 표시 실패:\n{exc}", parent=parent)
        return
    if on_translation_complete:
        on_translation_complete()
    if notify and not settings.simple_copy_complete:
        messagebox.showinfo("MekiCopy", "번역 결과를 표시했습니다.", parent=parent)
