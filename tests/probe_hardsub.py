r"""Manual end-to-end probe for hard-subtitle OCR (not part of unittest discovery).

Run from the repository root:
    .\.build-python\Scripts\python.exe .\tests\probe_hardsub.py --engine all

Builds silent synthetic videos with Pillow and verifies them with the real
FFmpeg/FFprobe pair, the real OCR engines, and an injected translation
callable.  No real translation service, user file, or setting is used.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import meki_hardsub_pipeline as hardsub
from meki_subtitle_paths import resolve_media_tools

ENGINES = ("meikiocr", "ppocr_v6_small", "ppocr_v6_medium")
WIDTH, HEIGHT = 960, 540
SIZE = (WIDTH, HEIGHT)
BACKGROUND = "white"

# Each entry is the text shown during one 0.5 s interval, bottom first.
# The expected timeline intentionally includes blank, repeated, replaced,
# blank-separated repeats, and trailing blank sections.
JAPANESE_BOTTOM = (
    "", "", "こんにちは", "こんにちは", "さようなら", "さようなら",
    "", "", "こんにちは", "こんにちは", "さようなら", "さようなら", "",
)
JAPANESE_TOP = "画面上の文字"
ENGLISH_BOTTOM = (
    "", "Hello world", "Hello world", "Second line", "Second line", "",
    "", "Hello world", "", "Second line", "Second line", "Second line", "",
)
ENGLISH_TOP = "Top only text"
CHINESE_BOTTOM = (
    "", "你好世界", "你好世界", "第二句话", "第二句话", "",
    "", "你好世界", "", "第二句话", "第二句话", "第二句话", "",
)
CHINESE_TOP = "屏幕上方文字"
BOTTOM_FONT = "YuGothM.ttc"
TOP_FONT = "YuGothM.ttc"
PHRASES = {
    "ja": (JAPANESE_BOTTOM, JAPANESE_TOP, BOTTOM_FONT, TOP_FONT, 34, 28),
    "en": (ENGLISH_BOTTOM, ENGLISH_TOP, "arial.ttf", "arial.ttf", 34, 28),
    "zh": (CHINESE_BOTTOM, CHINESE_TOP, "msyh.ttc", "msyh.ttc", 34, 28),
}
EXPECTED = {
    # The user-visible rule: a newly recognized phrase is extended back to the
    # preceding blank sample (or the start) and splits a direct replacement at
    # the midpoint between the last same-text sample and the first new sample.
    "ja": [
        (0.5, 1.75, "こんにちは"), (1.75, 3.0, "さようなら"),
        (3.5, 4.75, "こんにちは"), (4.75, 6.0, "さようなら"),
    ],
    "en": [
        (0.0, 1.25, "Hello world"), (1.25, 2.5, "Second line"),
        (3.0, 4.0, "Hello world"), (4.0, 6.0, "Second line"),
    ],
    "zh": [
        (0.0, 1.25, "你好世界"), (1.25, 2.5, "第二句话"),
        (3.0, 4.0, "你好世界"), (4.0, 6.0, "第二句话"),
    ],
}


def _font(name: str, size: int):
    path = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts" / name
    if not path.is_file():
        raise RuntimeError(f"필요한 글꼴이 없습니다: {path}")
    return ImageFont.truetype(str(path), size)


def _render_frame(bottom: str, top: str, language: str) -> Image.Image:
    bottom_phrases, _top_phrase, bottom_font, top_font, bottom_size, top_size = PHRASES[language]
    image = Image.new("RGB", SIZE, BACKGROUND)
    draw = ImageDraw.Draw(image)
    if bottom:
        font = _font(bottom_font, bottom_size)
        box = draw.textbbox((0, 0), bottom, font=font)
        text_w, text_h = box[2] - box[0], box[3] - box[1]
        x = (WIDTH - text_w) // 2
        y = HEIGHT - 24 - text_h - box[1]
        draw.text((x, y), bottom, fill="black", font=font)
    if top:
        font = _font(top_font, top_size)
        box = draw.textbbox((0, 0), top, font=font)
        draw.text((24 - box[0], 18 - box[1]), top, fill="black", font=font)
    return image


def _encode(ffmpeg: Path, frames_dir: Path, target: Path, *, fps: int = 2, extra_input=()) -> None:
    command = [str(ffmpeg), "-y", "-hide_banner", "-loglevel", "error", *extra_input,
               "-framerate", str(fps), "-i", str(frames_dir / "%04d.png"),
               "-c:v", "ffv1", "-pix_fmt", "gbrp"]
    if fps == 2:
        command += ["-r", "2"]
    command.append(str(target))
    completed = subprocess.run(command, capture_output=True, text=True)
    if completed.returncode != 0:
        raise RuntimeError(f"합성 영상 인코딩 실패: {completed.stderr[-2000:]}")


def _write_frames(directory: Path, bottom_items, top: str, language: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for index, text in enumerate(bottom_items):
        _render_frame(text, top, language).save(directory / f"{index:04d}.png")


def _case_files(root: Path, ffmpeg: Path):
    cases = []
    for language in ("ja", "en", "zh"):
        bottom, top, *_ = PHRASES[language]
        frames_dir = root / f"frames-{language}"
        _write_frames(frames_dir, bottom, top, language)
        target = root / f"hardsub-{language}.mkv"
        _encode(ffmpeg, frames_dir, target)
        cases.append((language, target))
    # Fractional duration: 4 fps content, 9 frames = 2.25 seconds.  The OCR
    # pipeline still samples at its fixed 0.5 s interval.
    frames_dir = root / "frames-fractional"
    frames_dir.mkdir(parents=True, exist_ok=True)
    for index in range(9):
        _render_frame(
            JAPANESE_BOTTOM[index // 2], JAPANESE_TOP, "ja",
        ).save(frames_dir / f"{index:04d}.png")
    fractional = root / "hardsub-fractional.mkv"
    _encode(ffmpeg, frames_dir, fractional, fps=4)
    # Rotation metadata only; FFmpeg auto-rotates on display.
    rotated = root / "hardsub-rotated.mkv"
    raw = root / "hardsub-rotated-raw.mkv"
    _write_frames(frames_dir, JAPANESE_BOTTOM, JAPANESE_TOP, "ja")
    _encode(ffmpeg, frames_dir, raw)
    completed = subprocess.run(
        [str(ffmpeg), "-y", "-hide_banner", "-loglevel", "error",
         "-display_rotation", "90", "-i", str(raw), "-c", "copy", str(rotated)],
        capture_output=True, text=True,
    )
    if completed.returncode != 0:
        raise RuntimeError(f"회전 메타데이터 인코딩 실패: {completed.stderr[-2000:]}")
    return {"languages": cases, "fractional": fractional, "rotated": rotated}


def _probe_engine(engine: str, language: str, video: Path, tools, translate_calls: list, * , translate: bool=True):
    started = time.perf_counter()
    def translator(text, **_kwargs):
        translate_calls.append(text)
        return f"[KO] {text}"
    summary = hardsub.process_hardsub_video(
        video,
        video.with_name(f"out-{engine}-{language}{'' if translate else '-source'}.ko.srt"),
        ocr_engine=engine,
        bottom_percent=15,
        source_language=language,
        translate=translator if translate else None,
        translate_to_korean=translate,
        media_tools=tools,
        log=lambda line: print(f"        {line}", flush=True),
    )
    return summary, time.perf_counter() - started


def _running_ffmpeg_pids() -> set[str]:
    completed = subprocess.run(
        ["tasklist", "/FI", "IMAGENAME eq ffmpeg.exe", "/FO", "CSV", "/NH"],
        capture_output=True, text=True, errors="replace",
    )
    pids: set[str] = set()
    for line in completed.stdout.splitlines():
        if "ffmpeg.exe" not in line.lower():
            continue
        parts = next(csv.reader([line]), [])
        if len(parts) > 1 and parts[1].isdigit():
            pids.add(parts[1])
    return pids


def _normalized(text: str) -> str:
    return " ".join(text.split())


def _read_cues(path: Path):
    import re
    text = path.read_text(encoding="utf-8-sig")
    cues = []
    for block in text.strip().split("\n\n") if text.strip() else []:
        lines = block.splitlines()
        match = re.fullmatch(r"(\d\d):(\d\d):(\d\d),(\d\d\d) --> (\d\d):(\d\d):(\d\d),(\d\d\d)", lines[1])
        if match is None:
            raise AssertionError(f"잘못된 SRT 시간: {lines[1]}")
        values = [int(item) for item in match.groups()]
        start = values[0]*3600 + values[1]*60 + values[2] + values[3]/1000
        end = values[4]*3600 + values[5]*60 + values[6] + values[7]/1000
        cues.append((start, end, "\n".join(lines[2:])))
    return cues


def run(selected_engines) -> int:
    tools = resolve_media_tools(download=True)
    print(f"FFmpeg: {tools.ffmpeg}\nFFprobe: {tools.ffprobe}", flush=True)
    failures = []
    with tempfile.TemporaryDirectory(prefix="mekicopy-hardsub-probe-") as temporary:
        root = Path(temporary)
        files = _case_files(root, tools.ffmpeg)
        # ---- Deterministic decoder-only checks (no OCR models) -----------------
        frame_kwargs = {"video_stream_index": 0, "ffmpeg_path": tools.ffmpeg}
        info = hardsub.probe_video(files["languages"][0][1], tools.ffprobe)
        print(f"\n[decoder] ja probe: {info}", flush=True)
        assert info.video_stream_index == 0 and info.width == WIDTH and info.height == HEIGHT
        for language, video in files["languages"]:
            audio_probe = subprocess.run(
                [str(tools.ffprobe), "-v", "error", "-select_streams", "a:0",
                 "-show_entries", "stream=index", "-of", "json", str(video)],
                capture_output=True, text=True, errors="replace",
            )
            assert audio_probe.returncode == 0
            assert json.loads(audio_probe.stdout).get("streams", []) == [], "probe clip must have no audio"
            info = hardsub.probe_video(video, tools.ffprobe)
            frames = list(hardsub.iter_hardsub_frames(
                video, duration=info.duration, bottom_percent=15, cancel_event=None, **frame_kwargs))
            expected_times = list(range(0, 6500, 500))
            assert [t for t, _ in frames] == expected_times, (language, [t for t, _ in frames])
            expected_h = math.ceil(info.height * 15 / 100)
            for timestamp, image in frames:
                assert image.size == (WIDTH, expected_h), image.size
                full = _render_frame(PHRASES[language][0][timestamp // 500], PHRASES[language][1], language)
                crop = full.crop((0, HEIGHT - expected_h, WIDTH, HEIGHT))
                assert image.tobytes() == crop.tobytes(), f"frame mismatch {language} {timestamp}"
                # 15% must not contain the top text drawn at y=18.
                if PHRASES[language][1]:
                    top_crop = full.crop((0, 0, WIDTH, 80))
                    assert top_crop.tobytes() != image.crop((0, 0, WIDTH, 80)).tobytes()
            print(f"[decoder] {language}: {len(frames)} frames, timestamps and 15% crop pixels OK", flush=True)
        for percent, expected_h in ((15, 81), (50, 270), (100, 540)):
            video = files["languages"][0][1]
            frames = list(hardsub.iter_hardsub_frames(
                video, duration=6.5, bottom_percent=percent, cancel_event=None, **frame_kwargs))
            assert {image.size for _, image in frames} == {(WIDTH, expected_h)}
            full = _render_frame("こんにちは", JAPANESE_TOP, "ja")
            expected_crop = full.crop((0, HEIGHT - expected_h, WIDTH, HEIGHT))
            assert frames[2][1].tobytes() == expected_crop.tobytes(), f"bottom {percent}% pixels differ"
            print(f"[decoder] bottom {percent}% -> {WIDTH}x{expected_h} pixels OK", flush=True)
        # Odd height case.
        odd = root / "odd.mkv"
        odd_frames = root / "frames-odd"
        odd_frames.mkdir()
        for index in range(4):
            Image.new("RGB", (321, 181), "white").save(odd_frames / f"{index:04d}.png")
        _encode(tools.ffmpeg, odd_frames, odd)
        odd_info = hardsub.probe_video(odd, tools.ffprobe)
        odd_crops = list(hardsub.iter_hardsub_frames(
            odd, duration=odd_info.duration, bottom_percent=15, cancel_event=None, **frame_kwargs))
        assert all(image.size == (321, math.ceil(181 * 15 / 100)) for _, image in odd_crops)
        print(f"[decoder] odd height 181, 15% -> {odd_crops[0][1].size} OK", flush=True)
        # Fractional duration and rotation.
        frac_info = hardsub.probe_video(files["fractional"], tools.ffprobe)
        frac_frames = list(hardsub.iter_hardsub_frames(
            files["fractional"], duration=frac_info.duration, bottom_percent=15, cancel_event=None, **frame_kwargs))
        assert frac_info.duration == 2.25, frac_info
        assert [t for t, _ in frac_frames] == [0, 500, 1000, 1500, 2000]
        for timestamp, image in frac_frames:
            full_frame = _render_frame(JAPANESE_BOTTOM[timestamp // 500], JAPANESE_TOP, "ja")
            expected_crop = full_frame.crop((0, HEIGHT - math.ceil(HEIGHT * 15 / 100), WIDTH, HEIGHT))
            assert image.tobytes() == expected_crop.tobytes(), timestamp
        print(f"[decoder] fractional duration {frac_info.duration}s -> {[t for t, _ in frac_frames]} OK", flush=True)
        rot_info = hardsub.probe_video(files["rotated"], tools.ffprobe)
        rot_frames = list(hardsub.iter_hardsub_frames(
            files["rotated"], duration=rot_info.duration, bottom_percent=15, cancel_event=None, **frame_kwargs))
        assert rot_frames and rot_frames[0][1].size == (HEIGHT, math.ceil(WIDTH * 15 / 100))
        print(f"[decoder] rotation metadata -> displayed {HEIGHT}x{WIDTH}, cropped {rot_frames[0][1].size} OK", flush=True)
        # Cancellation: no FFmpeg process left behind.
        pids_before = _running_ffmpeg_pids()
        cancel_event = threading.Event()
        generator = hardsub.iter_hardsub_frames(
            files["languages"][0][1], duration=6.5, bottom_percent=15, cancel_event=cancel_event, **frame_kwargs)
        next(generator)
        active_pids = _running_ffmpeg_pids() - pids_before
        assert active_pids, "FFmpeg process was not observed while decoding"
        cancel_event.set()
        try:
            next(generator)
            raise AssertionError("cancellation was not raised")
        except hardsub.SubtitleCancelledError:
            pass
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if not (active_pids & _running_ffmpeg_pids()):
                break
            time.sleep(0.1)
        assert not (active_pids & _running_ffmpeg_pids()), f"FFmpeg processes remain: {active_pids}"
        print(f"[decoder] cancellation closed the decoder; pids {sorted(active_pids)} exited OK", flush=True)
        # ---- Real OCR engines ------------------------------------------------
        for engine in selected_engines:
            print(f"\n===== {engine} =====", flush=True)
            for language in ("ja",) if engine == "meikiocr" else ("ja", "en", "zh"):
                video = dict(files["languages"])[language]
                calls = []
                try:
                    summary, elapsed = _probe_engine(engine, language, video, tools, calls)
                except Exception as exc:
                    failures.append(f"{engine}/{language}: {exc}")
                    print(f"[FAIL] {engine}/{language}: {exc}", flush=True)
                    continue
                cues = _read_cues(summary.output_path)
                print(f"[result] {engine}/{language} in {elapsed:.1f}s recognized={summary.recognized} translated={summary.translated}: {cues}", flush=True)
                expected = EXPECTED[language]
                times_ok = [(round(s, 3), round(e, 3)) for s, e, _ in cues] == [(s, e) for s, e, _ in expected]
                if not times_ok:
                    failures.append(f"{engine}/{language}: cue times {cues} != {expected}")
                if len(calls) != len(cues):
                    failures.append(f"{engine}/{language}: translation calls {len(calls)} != cues {len(cues)}")
                if summary.translated != len(cues):
                    failures.append(f"{engine}/{language}: translated count {summary.translated} != {len(cues)}")
                for start, end, text in cues:
                    print(f"    [{start:.3f}-{end:.3f}] {text!r}", flush=True)
                # The real OCR engines can differ in spacing or punctuation.
                # Compare normalized words; any discrepancy is reported, never hidden.
                for index, ((_start, _end, source_text), (_es, _ee, expected_ja)) in enumerate(zip(cues, expected), 1):
                    actual_source = calls[index - 1] if index <= len(calls) else ""
                    if _normalized(actual_source) != _normalized(expected_ja):
                        failures.append(
                            f"{engine}/{language}: OCR spelling/jitter cue {index}: "
                            f"{actual_source!r} != {expected_ja!r}"
                        )
                source = video.with_name(f"out-{engine}-{language}.{language}.srt")
                # When every translation succeeded, the source checkpoint is removed.
                if summary.translation_failures == 0:
                    assert not source.exists(), source
                # OCR-only mode: no translator must be constructed or called.
                calls2 = []
                summary2, elapsed2 = _probe_engine(engine, language, video, tools, calls2, translate=False)
                assert calls2 == [] and summary2.translated == 0
                assert summary2.output_path.name == f"out-{engine}-{language}-source.{language}.srt"
                cues2 = _read_cues(summary2.output_path)
                print(f"[source-only] {engine}/{language} calls={calls2} cues={cues2}", flush=True)
                if [(round(s, 3), round(e, 3)) for s, e, _ in cues2] != [(s, e) for s, e, _ in expected]:
                    failures.append(f"{engine}/{language}: source-only cue times differ: {cues2}")
                for index, ((_start, _end, actual_ja), (_es, _ee, expected_ja)) in enumerate(zip(cues2, expected), 1):
                    if _normalized(actual_ja) != _normalized(expected_ja):
                        failures.append(
                            f"{engine}/{language}: source-only OCR text cue {index}: {actual_ja!r} != {expected_ja!r}"
                        )
        print("\n===== SUMMARY =====", flush=True)
        if failures:
            print("FAILURES:", flush=True)
            for item in failures:
                print(" -", item, flush=True)
            return 1
        print("PASS", flush=True)
        return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", choices=("all", *ENGINES), default="all")
    args = parser.parse_args()
    selected = ENGINES if args.engine == "all" else (args.engine,)
    return run(selected)


if __name__ == "__main__":
    raise SystemExit(main())
