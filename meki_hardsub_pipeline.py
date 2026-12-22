"""Headless OCR-to-SRT pipeline for hard-subtitled video files.

The pipeline samples the lower part of a video every 0.5 seconds, runs the
shared MeikiOCR or PP-OCRv6 recognizers, merges identical consecutive
captions, and publishes the same source/Korean SRT pair as MekiSubtitle.
It never loads speech-recognition or VAD models and never uses Windows OCR.
"""

from __future__ import annotations

import json
import math
import os
import queue
import subprocess
import threading
import time
import unicodedata
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

from PIL import Image

from mekicopy_ocr_dedup import frames_similar, texts_similar
from meki_subtitle_paths import MediaTools, resolve_media_tools
from meki_subtitle_pipeline import (
    DEFAULT_TRANSLATION_TIMEOUT_SECONDS,
    LogCallback,
    StatusCallback,
    SubtitleCancelledError,
    SubtitleProcessSummary,
    TranslationCallable,
    _check_cancel,
    _creation_flags,
    _resolve_subtitle_paths,
    _status,
    publish_subtitle_results,
)
from source_languages import (
    DEFAULT_SOURCE_LANGUAGE,
    OCR_ENGINES,
    SOURCE_LANGUAGES,
    normalize_source_language,
    supports_hardsub_ocr,
)


SAMPLE_INTERVAL_MS = 500
DEFAULT_BOTTOM_PERCENT = 15
MAX_PERCENT = 100
MIN_PERCENT = 1
HARDSUB_WINDOWS_OCR_MESSAGE = "하드서브 자막은 MeikiOCR 또는 PP-OCR을 선택해 주세요."
HARDSUB_ENGINE_UNSUPPORTED_MESSAGE = (
    "선택한 OCR 엔진에서는 이 원문 언어의 하드서브 자막을 인식할 수 없습니다. "
    "MeikiOCR 또는 PP-OCR을 선택해 주세요."
)
_FILTER_FPS = "2"


@dataclass(frozen=True)
class HardsubVideoInfo:
    duration: float
    video_stream_index: int
    width: int
    height: int


class _PpmFrameError(RuntimeError):
    """FFmpeg emitted an incomplete or malformed PPM frame."""


def recognize_image(
    image: Image.Image,
    *,
    ocr_engine: str,
    source_language: str,
    is_cancelled: Callable[[], bool] | None = None,
) -> str:
    """Recognize one frame through the shared OCR entry point.

    Imported lazily so this pipeline module itself does not import Qt.
    """

    from mekicopy_ocr import recognize_image as shared_recognize_image

    return shared_recognize_image(
        image,
        ocr_engine=ocr_engine,
        source_language=source_language,
        is_cancelled=is_cancelled,
    )


def normalize_sample_text(text: object) -> str:
    """Normalize sample text exactly like mekicopy_ocr.postprocess_text."""

    return " ".join(str(text).split())


def _validate_bottom_percent(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("하단 인식 범위는 1~100 사이의 정수여야 합니다.")
    if not MIN_PERCENT <= value <= MAX_PERCENT:
        raise ValueError("하단 인식 범위는 1~100 사이의 정수여야 합니다.")
    return value


def _validate_ocr_support(ocr_engine: object, source_language: str) -> str:
    engine = str(ocr_engine or "").strip().lower()
    if engine == "windows":
        raise ValueError(HARDSUB_WINDOWS_OCR_MESSAGE)
    if not supports_hardsub_ocr(engine, source_language):
        engine_label = OCR_ENGINES.get(engine, engine or "선택한 OCR 엔진")
        language_label = SOURCE_LANGUAGES.get(source_language, source_language)
        raise ValueError(
            f"{engine_label}에서 {language_label} 하드서브 자막을 인식할 수 없습니다. "
            "MeikiOCR 또는 PP-OCR을 선택해 주세요."
        )
    return engine


def probe_video(input_path: str | Path, ffprobe_path: str | Path) -> HardsubVideoInfo:
    """Inspect the first non-attached-picture video stream without audio."""

    command = [
        str(ffprobe_path),
        "-v", "error",
        "-select_streams", "V:0",
        "-show_entries", "stream=index,width,height,duration:format=duration",
        "-of", "json",
        str(input_path),
    ]
    completed = subprocess.run(
        command,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=_creation_flags(),
        check=False,
        timeout=60,
    )
    if completed.returncode != 0:
        detail = completed.stderr.strip() or "FFprobe가 파일을 읽지 못했습니다."
        raise RuntimeError(detail)
    try:
        payload = json.loads(completed.stdout)
        if not isinstance(payload, dict):
            raise ValueError("not an object")
        streams = payload.get("streams") or []
        if not streams or not isinstance(streams[0], dict):
            raise ValueError("video stream missing")
        stream = streams[0]
        width = int(stream.get("width"))
        height = int(stream.get("height"))
        if width <= 0 or height <= 0:
            raise ValueError("invalid frame size")
        duration = 0.0
        for raw_duration in (stream.get("duration"), (payload.get("format") or {}).get("duration")):
            try:
                candidate = float(raw_duration)
            except (ValueError, TypeError):
                continue
            if math.isfinite(candidate) and candidate > 0:
                duration = candidate
                break
        if duration <= 0:
            raise ValueError("invalid duration")
        return HardsubVideoInfo(
            duration=duration,
            video_stream_index=int(stream.get("index", 0)),
            width=width,
            height=height,
        )
    except (TypeError, ValueError, KeyError, AttributeError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            "영상에서 하드서브 자막을 인식할 영상 스트림 정보를 확인할 수 없습니다."
        ) from exc


def _build_hardsub_filter(bottom_percent: int) -> str:
    percent = _validate_bottom_percent(bottom_percent)
    return (
        "setpts=PTS-STARTPTS,"
        f"fps=fps={_FILTER_FPS}:start_time=0:round=up:eof_action=pass,"
        "format=rgb24,"
        f"crop=w=iw:h=ceil(ih*{percent}/100):x=0:y=ih-oh:exact=1"
    )


def _read_ppm_token(stream) -> bytes | None:
    token = bytearray()
    while True:
        byte = stream.read(1)
        if not byte:
            if token:
                raise _PpmFrameError("FFmpeg PPM 헤더가 잘렸습니다.")
            return None
        if byte in b" \t\r\n":
            if token:
                return bytes(token)
            continue
        if byte == b"#":
            while True:
                comment_byte = stream.read(1)
                if not comment_byte:
                    if token:
                        raise _PpmFrameError("FFmpeg PPM 헤더가 잘렸습니다.")
                    return None
                if comment_byte in b"\r\n":
                    break
            continue
        token.extend(byte)


def _read_ppm_header(stream) -> tuple[int, int] | None:
    magic = _read_ppm_token(stream)
    if magic is None:
        return None
    if magic != b"P6":
        raise _PpmFrameError("FFmpeg PPM 프레임 형식이 올바르지 않습니다.")
    width_token = _read_ppm_token(stream)
    height_token = _read_ppm_token(stream)
    maxval_token = _read_ppm_token(stream)
    if width_token is None or height_token is None or maxval_token is None:
        raise _PpmFrameError("FFmpeg PPM 헤더가 잘렸습니다.")
    try:
        width = int(width_token)
        height = int(height_token)
        maxval = int(maxval_token)
    except ValueError as exc:
        raise _PpmFrameError("FFmpeg PPM 헤더가 올바르지 않습니다.") from exc
    if width <= 0 or height <= 0 or maxval != 255:
        raise _PpmFrameError("FFmpeg PPM 프레임 크기 또는 maxval이 올바르지 않습니다.")
    return width, height


def _read_exact(stream, size: int) -> bytes | None:
    buffer = bytearray()
    while len(buffer) < size:
        chunk = stream.read(size - len(buffer))
        if not chunk:
            return None
        buffer.extend(chunk)
    return bytes(buffer)


def _build_hardsub_command(
    input_path: str | Path,
    video_stream_index: int,
    ffmpeg_path: str | Path,
    bottom_percent: int,
) -> list[str]:
    return [
        str(ffmpeg_path),
        "-nostdin",
        "-hide_banner",
        "-loglevel", "error",
        "-i", str(input_path),
        "-map", f"0:{int(video_stream_index)}",
        "-an", "-sn", "-dn",
        "-vf", _build_hardsub_filter(bottom_percent),
        "-fps_mode", "passthrough",
        "-c:v", "ppm",
        "-f", "image2pipe",
        "pipe:1",
    ]


def iter_hardsub_frames(
    input_path: str | Path,
    *,
    video_stream_index: int,
    ffmpeg_path: str | Path,
    duration: float,
    bottom_percent: int = DEFAULT_BOTTOM_PERCENT,
    cancel_event: Any = None,
) -> Iterator[tuple[int, Image.Image]]:
    """Decode the cropped lower area into (sample timestamp ms, RGB image).

    One FFmpeg process writes a P6 PPM stream.  A small bounded queue keeps
    decoding pipelined with OCR while cancellation remains responsive.
    """

    percent = _validate_bottom_percent(bottom_percent)
    duration_ms = max(0, int(math.floor(float(duration) * 1000.0 + 0.5)))
    command = _build_hardsub_command(input_path, video_stream_index, ffmpeg_path, percent)
    process = subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=_creation_flags(),
    )
    assert process.stdout is not None and process.stderr is not None
    frames: queue.Queue[tuple[int, Image.Image] | Exception | None] = queue.Queue(maxsize=2)
    stop_event = threading.Event()
    diagnostics: deque[str] = deque(maxlen=8)

    def send(item) -> bool:
        while not stop_event.is_set():
            try:
                frames.put(item, timeout=0.1)
                return True
            except queue.Full:
                pass
        return False

    def read_frames() -> None:
        frame_index = 0
        try:
            while not stop_event.is_set():
                header = _read_ppm_header(process.stdout)
                if header is None:
                    break
                width, height = header
                payload = _read_exact(process.stdout, width * height * 3)
                if payload is None:
                    raise _PpmFrameError("FFmpeg PPM 프레임 데이터가 잘렸습니다.")
                image = Image.frombytes("RGB", (width, height), payload)
                timestamp_ms = frame_index * SAMPLE_INTERVAL_MS
                frame_index += 1
                if not send((timestamp_ms, image)):
                    return
        except Exception as exc:  # noqa: BLE001 - forwarded to the consumer
            send(exc)
        finally:
            send(None)

    def read_stderr() -> None:
        try:
            while True:
                line = process.stderr.readline()
                if not line:
                    break
                decoded = line.decode("utf-8", errors="replace").strip()
                if decoded:
                    diagnostics.append(decoded)
        except Exception:
            pass

    reader = threading.Thread(target=read_frames, name="hardsub-frames", daemon=True)
    stderr_reader = threading.Thread(target=read_stderr, name="hardsub-stderr", daemon=True)
    reader.start()
    stderr_reader.start()
    received = 0
    eof_reached = False
    try:
        while True:
            _check_cancel(cancel_event)
            try:
                item = frames.get(timeout=0.1)
            except queue.Empty:
                continue
            if item is None:
                eof_reached = True
                break
            if isinstance(item, Exception):
                raise RuntimeError(f"FFmpeg 프레임을 읽지 못했습니다: {item}") from item
            timestamp_ms, image = item
            if timestamp_ms >= duration_ms:
                break
            received += 1
            yield timestamp_ms, image
        if eof_reached:
            return_code = None
            while return_code is None:
                _check_cancel(cancel_event)
                return_code = process.poll()
                if return_code is None:
                    try:
                        process.wait(timeout=0.1)
                    except subprocess.TimeoutExpired:
                        pass
            stderr_reader.join(timeout=1.0)
            if return_code != 0:
                detail = "\n".join(diagnostics).strip()
                raise RuntimeError(
                    detail or f"FFmpeg 하드서브 프레임 추출에 실패했습니다 (종료 코드 {return_code})."
                )
            if received == 0:
                raise RuntimeError("영상에서 하드서브 자막을 판독할 프레임을 캡처하지 못했습니다.")
        elif received == 0:
            raise RuntimeError("영상에서 하드서브 자막을 판독할 프레임을 캡처하지 못했습니다.")
    finally:
        stop_event.set()
        if process.poll() is None:
            try:
                process.terminate()
            except OSError:
                pass
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    process.kill()
                except OSError:
                    pass
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
        reader.join(timeout=2.0)
        for stream in (process.stdout, process.stderr):
            try:
                stream.close()
            except Exception:
                pass
        reader.join(timeout=0.2)
        stderr_reader.join(timeout=2.0)


def merge_hardsub_samples(
    samples: Iterable[tuple[int, object]],
    duration_ms: int,
) -> list[tuple[float, float, str]]:
    """Merge 0.5 s OCR samples into non-overlapping source cues.

    Cue boundaries are computed in integer milliseconds.  A newly recognized
    phrase extends back to the most recent blank sample (or the video start)
    when nothing was shown before.  When it directly replaces a different
    phrase, the two share the gap equally: the previous cue ends at the
    midpoint between its last recognition and the new phrase first being seen.
    """

    try:
        limit_ms = max(0, int(duration_ms))
    except (TypeError, ValueError) as exc:
        raise ValueError("영상 재생 시간(밀리초)이 올바르지 않습니다.") from exc
    cues: list[tuple[int, int, str]] = []
    last_end_ms = 0
    blank_sample_ms: int | None = None
    active_reference: str | None = None
    active_candidates: dict[str, int] = {}
    active_start_ms = 0
    active_last_seen_ms = 0

    def display_quality(text: str) -> int:
        return sum(
            1
            for character in text
            if character.isspace() or unicodedata.category(character).startswith("P")
        )

    def representative_text() -> str:
        return max(
            active_candidates,
            key=lambda candidate: (
                active_candidates[candidate],
                display_quality(candidate),
            ),
        )

    def close_cue(start_ms: int, end_ms: int, text: str) -> None:
        nonlocal last_end_ms
        start = max(0, min(int(start_ms), limit_ms))
        end = max(0, min(int(end_ms), limit_ms))
        start = max(start, last_end_ms)
        if end <= start or not text:
            return
        cues.append((start, end, text))
        last_end_ms = end

    for raw_timestamp, raw_text in samples:
        try:
            timestamp_ms = max(0, min(limit_ms, int(raw_timestamp)))
        except (TypeError, ValueError) as exc:
            raise ValueError("하드서브 샘플 시각이 올바르지 않습니다.") from exc
        text = normalize_sample_text(raw_text)
        if not text:
            if active_reference is not None:
                close_cue(active_start_ms, timestamp_ms, representative_text())
                active_reference = None
                active_candidates.clear()
            blank_sample_ms = timestamp_ms
            continue
        if active_reference is not None and texts_similar(active_reference, text):
            active_candidates[text] = active_candidates.get(text, 0) + 1
            active_last_seen_ms = max(active_last_seen_ms, timestamp_ms)
            continue
        if active_reference is not None:
            boundary_ms = (active_last_seen_ms + timestamp_ms) // 2
            close_cue(active_start_ms, boundary_ms, representative_text())
            active_start_ms = max(last_end_ms, min(boundary_ms, limit_ms))
            active_reference = text
            active_candidates = {text: 1}
            active_last_seen_ms = timestamp_ms
            blank_sample_ms = None
            continue
        if blank_sample_ms is not None:
            start_ms = blank_sample_ms
        else:
            start_ms = last_end_ms
        active_reference = text
        active_candidates = {text: 1}
        active_start_ms = max(last_end_ms, min(start_ms, limit_ms))
        active_last_seen_ms = timestamp_ms
        blank_sample_ms = None

    if active_reference is not None:
        close_cue(active_start_ms, limit_ms, representative_text())
    return [(start / 1000.0, end / 1000.0, text) for start, end, text in cues]


def process_hardsub_video(
    input_path: str | Path,
    output_path: str | Path,
    *,
    ocr_engine: str,
    bottom_percent: int = DEFAULT_BOTTOM_PERCENT,
    source_language: str = DEFAULT_SOURCE_LANGUAGE,
    translate: TranslationCallable | None = None,
    translation_url: str | None = None,
    translate_to_korean: bool = True,
    translation_timeout: float = DEFAULT_TRANSLATION_TIMEOUT_SECONDS,
    media_tools: MediaTools | None = None,
    status: StatusCallback | None = None,
    log: LogCallback | None = None,
    cancel_event: Any = None,
) -> SubtitleProcessSummary:
    """Sample, OCR, merge, and publish the SRT pair for a hard-subtitled video."""

    from mekicopy_ocr import OcrCancelledError, OcrError

    started = time.perf_counter()
    source_language = normalize_source_language(source_language)
    engine = _validate_ocr_support(ocr_engine, source_language)
    percent = _validate_bottom_percent(bottom_percent)
    source, destination, source_destination = _resolve_subtitle_paths(
        input_path,
        output_path,
        source_language=source_language,
        translate_to_korean=translate_to_korean,
    )
    tools = media_tools or resolve_media_tools(
        download=True,
        progress=lambda ratio, message: _status(status, ratio * 0.01, message),
        check_cancel=lambda: _check_cancel(cancel_event),
    )
    _check_cancel(cancel_event)
    _status(status, 0.01, "영상의 하드서브 자막 영역을 확인하고 있습니다.")
    video = probe_video(source, tools.ffprobe)
    _check_cancel(cancel_event)
    engine_label = OCR_ENGINES[engine]
    language_label = SOURCE_LANGUAGES[source_language]
    if log:
        log(
            f"영상 스트림 #{video.video_stream_index} ({video.width}x{video.height}), "
            f"영상 길이 {video.duration:.2f}초"
        )
        log(
            f"하드서브 OCR: {engine_label}, {language_label}, 하단 {percent}%, "
            f"{SAMPLE_INTERVAL_MS / 1000:.1f}초 간격"
        )
    _status(status, 0.02, f"{engine_label} 하드서브 자막 인식을 준비하고 있습니다.")
    duration_ms = max(0, int(math.floor(video.duration * 1000.0 + 0.5)))
    if duration_ms <= 0:
        raise RuntimeError("영상 길이가 너무 짧아 하드서브 자막을 만들 수 없습니다.")
    frames = iter_hardsub_frames(
        source,
        video_stream_index=video.video_stream_index,
        ffmpeg_path=tools.ffmpeg,
        duration=video.duration,
        bottom_percent=percent,
        cancel_event=cancel_event,
    )

    def recognized_samples() -> Iterator[tuple[int, str]]:
        try:
            previous_image: Image.Image | None = None
            previous_text: str = ""
            for timestamp_ms, image in frames:
                _check_cancel(cancel_event)
                if previous_image is not None and frames_similar(previous_image, image):
                    text = previous_text
                else:
                    try:
                        text = recognize_image(
                            image,
                            ocr_engine=engine,
                            source_language=source_language,
                            is_cancelled=cancel_event.is_set if cancel_event is not None else None,
                        )
                    except OcrCancelledError as exc:
                        raise SubtitleCancelledError("사용자가 자막 생성을 취소했습니다.") from exc
                    except OcrError as exc:
                        raise RuntimeError(
                            f"영상 {timestamp_ms / 1000.0:.1f}초 프레임의 하드서브 자막 인식에 실패했습니다: {exc}"
                        ) from exc
                    previous_image = image
                    previous_text = text
                del image
                processed_ms = min(duration_ms, timestamp_ms + SAMPLE_INTERVAL_MS)
                _status(
                    status,
                    0.02 + 0.60 * (processed_ms / duration_ms),
                    f"하드서브 자막 인식 중 ({timestamp_ms / 1000.0:.1f}초 / {video.duration:.1f}초)",
                )
                yield timestamp_ms, text
        finally:
            close = getattr(frames, "close", None)
            if close is not None:
                close()

    stream = recognized_samples()
    try:
        results = merge_hardsub_samples(stream, duration_ms)
    finally:
        stream.close()
    _check_cancel(cancel_event)
    if log:
        log(f"하드서브 자막 병합 결과: {len(results)}개")
    _status(status, 0.64, "하드서브 자막 시간을 정리했습니다.")
    return publish_subtitle_results(
        results,
        destination=destination,
        source_destination=source_destination,
        source_language=source_language,
        media_duration=video.duration,
        vad_intervals=0,
        started=started,
        translate=translate,
        translation_url=translation_url,
        translate_to_korean=translate_to_korean,
        translation_timeout=translation_timeout,
        status=status,
        log=log,
        cancel_event=cancel_event,
        empty_message="인식된 하드서브 자막이 없어 빈 SRT를 저장했습니다.",
    )
