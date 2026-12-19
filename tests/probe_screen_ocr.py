"""Explicit synthetic diagnostic for location-preserving OCR (no desktop capture).

Run from the repository root:
    .\\.build-python\\Scripts\\python.exe tests\\probe_screen_ocr.py

The script renders a 1920x1080 synthetic test card with distant Japanese menu,
two-line dialogue and choices, then reports what the real OCR engines return.
Only synthetic images are used; no user screen contents or settings are read.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


PHRASES = (
    ("menu", "ファイル　設定　ヘルプ", (80, 40), 56),
    ("dialogue_1", "これは最初の行のセリフです。", (360, 440), 50),
    ("dialogue_2", "続けて表示される二番目の行です。", (360, 528), 50),
    ("choice_1", "はい", (760, 880), 52),
    ("choice_2", "いいえ", (760, 972), 52),
)


def _font(size: int):
    from PIL import ImageFont
    fonts = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    for name in ("YuGothM.ttc", "meiryo.ttc", "msgothic.ttc", "malgun.ttf"):
        path = fonts / name
        if path.exists():
            return ImageFont.truetype(str(path), size)
    raise RuntimeError("no CJK font available for synthetic probe")


def build_probe_image(scale: float = 1.0):
    from PIL import Image, ImageDraw

    width, height = round(1920 * scale), round(1080 * scale)
    image = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)
    records = {}
    for key, text, (x, y), size in PHRASES:
        origin = (round(x * scale), round(y * scale))
        font = _font(max(1, round(size * scale)))
        draw.text(origin, text, fill="black", font=font)
        records[key] = {
            "text": text,
            "draw_at": origin,
            "bbox": list(draw.textbbox(origin, text, font=font)),
            "font_size": max(1, round(size * scale)),
        }
    return image, records


def _bgr_array(image):
    import numpy as np

    rgb = image if image.mode == "RGB" else image.convert("RGB")
    pixels = rgb.tobytes("raw", "BGR")
    return np.frombuffer(pixels, dtype=np.uint8).reshape(image.height, image.width, 3)


def _print_json(label, value, limit=12000):
    text = json.dumps(value, ensure_ascii=False, indent=2, default=str)
    if len(text) > limit:
        text = text[:limit] + "\n... (truncated)"
    print(f"\n=== {label} ===")
    print(text)


def _summarize(value, depth=0):
    if depth > 4:
        return type(value).__name__
    if isinstance(value, dict):
        return {str(k): _summarize(v, depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return {
            "type": type(value).__name__,
            "len": len(value),
            "items": [_summarize(v, depth + 1) for v in list(value)[:25]],
        }
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    shape = getattr(value, "shape", None)
    if shape is not None:
        try:
            return {"type": type(value).__name__, "shape": list(map(int, shape)), "dtype": str(getattr(value, "dtype", "")), "tolist": value.tolist()}
        except Exception:
            pass
    return {"type": type(value).__name__, "repr": repr(value)[:500]}


def _meiki_compact(result):
    out = []
    for item in result:
        chars = list(item.get("chars") or [])
        entry = {
            "keys": sorted(str(k) for k in item.keys()),
            "text": item.get("text"),
            "is_vertical": item.get("is_vertical"),
            "char_count": len(chars),
        }
        for key in ("bbox", "box", "rect", "quad", "polygon", "confidence", "score"):
            if key in item:
                entry[key] = item[key]
        if chars:
            entry["char_keys"] = sorted(str(k) for k in chars[0].keys())
            entry["first_char"] = chars[0]
            entry["last_char"] = chars[-1]
            boxes = [c.get("bbox") for c in chars if c.get("bbox")]
            if boxes:
                entry["bbox_union"] = [
                    min(b[0] for b in boxes), min(b[1] for b in boxes),
                    max(b[2] for b in boxes), max(b[3] for b in boxes),
                ]
        out.append(entry)
    return out


def run_meikiocr_probe(scale: float = 1.0):
    import mekicopy_ocr

    image, records = build_probe_image(scale)
    engine = mekicopy_ocr._get_ocr_engine()
    print(f"\nMeikiOCR engine: {type(engine).__name__}; active_provider={getattr(engine, 'active_provider', 'unknown')}")
    print(f"input size: {image.size}; image mode: {image.mode}")
    result = engine.run_ocr(_bgr_array(image))
    print(f"run_ocr return type: {type(result).__name__}; len={len(result) if hasattr(result, '__len__') else 'n/a'}")
    compact = _meiki_compact(result)
    _print_json(f"meikiocr compact result (scale={scale})", compact)
    print("\n--- one-line summary: text | union bbox | vertical ---")
    for entry in compact:
        print(json.dumps([entry.get("text"), entry.get("bbox_union"), entry.get("is_vertical")], ensure_ascii=False))
    print("\n--- expected synthetic phrase boxes ---")
    _print_json("expected", records)
    return result, records


def _pp_summary(boxes):
    summary = []
    for box in boxes:
        arr = box
        try:
            arr = box.tolist()
        except Exception:
            pass
        summary.append({"type": type(box).__name__, "shape": list(getattr(box, "shape", [])), "corners": arr})
    return summary


def run_ppocr_probe(ocr_engine: str, scale: float = 1.0):
    import mekicopy_ocr
    from mekicopy_ppocr import PaddleOcrEngine, _crop_box

    image, records = build_probe_image(scale)
    engine = mekicopy_ocr._get_ppocr_engine(ocr_engine, None)
    array = _bgr_array(image)
    boxes = engine._detect(array)
    print(f"\n=== {ocr_engine} _detect scale={scale} ===")
    print(f"input size: {image.size}; boxes: {len(boxes)}")
    _print_json(f"{ocr_engine} _detect boxes", _pp_summary(boxes), limit=16000)
    recognized = []
    for box in boxes:
        text = engine._recognize(_crop_box(array, box))
        recognized.append({"text": text, "corners": box.tolist(), "corners_type": type(box).__name__, "corners_shape": list(getattr(box, 'shape', []))})
    _print_json(f"{ocr_engine} _detect + _crop_box + _recognize", recognized, limit=16000)
    print("expected:", json.dumps(records, ensure_ascii=False))
    return recognized


VERIFY_ENGINES = ("meikiocr", "ppocr_v6_small", "ppocr_v6_medium")


def _union_of(lines):
    result = lines[0].rect
    for line in lines[1:]:
        result = result.union(line.rect)
    return result


def _matches_region(expected, actual) -> bool:
    if expected.area <= 0 or actual.area <= 0:
        return False
    overlap = expected.intersection(actual)
    if overlap is None:
        return False
    iou = expected.iou(actual)
    if iou >= 0.5:
        return True
    coverage = overlap.area / expected.area
    dx = abs(expected.center[0] - actual.center[0])
    dy = abs(expected.center[1] - actual.center[1])
    return (
        iou >= 0.40
        and coverage >= 0.95
        and dx <= expected.width * 0.15
        and dy <= expected.height * 0.15
    )


def _region_detail(expected, actual) -> dict:
    overlap = expected.intersection(actual)
    coverage = 0.0 if overlap is None else overlap.area / expected.area
    return {
        "iou": round(expected.iou(actual), 3),
        "coverage": round(coverage, 3),
        "dx": round(abs(expected.center[0] - actual.center[0]), 1),
        "dy": round(abs(expected.center[1] - actual.center[1]), 1),
    }


def verify_regions(engines, scales) -> bool:
    """Run the public line-preserving API and grouping on the synthetic card."""
    from mekicopy_ocr import recognize_image_lines
    from mekicopy_screen_regions import PixelRect, group_lines

    all_ok = True
    for engine in engines:
        for scale in scales:
            label = f"{engine} @ {round(1920 * scale)}x{round(1080 * scale)}"
            print(f"\n=== verify-regions {label} ===")
            try:
                image, records = build_probe_image(scale)
                lines = recognize_image_lines(image, ocr_engine=engine, source_language="ja")
                blocks = group_lines(lines)
            except Exception as exc:
                print(f"ERROR: {type(exc).__name__}: {exc}")
                all_ok = False
                continue
            if not lines:
                print("FAIL: no OCR lines were returned")
                all_ok = False
                continue
            rects = {key: PixelRect(*value["bbox"]) for key, value in records.items()}
            line_ious = {
                key: max(rect.iou(line.rect) for line in lines) for key, rect in rects.items()
            }
            line_matches = {
                key: [index for index, line in enumerate(lines) if _matches_region(rect, line.rect)]
                for key, rect in rects.items()
            }
            matched_line_indices = [
                indices[0] for indices in line_matches.values() if len(indices) == 1
            ]
            unique_line_match = (
                all(len(indices) == 1 for indices in line_matches.values())
                and len(matched_line_indices) == len(rects)
                and len(set(matched_line_indices)) == len(rects)
            )
            clusters = {
                "menu": rects["menu"],
                "dialogue": rects["dialogue_1"].union(rects["dialogue_2"]),
                "choice_1": rects["choice_1"],
                "choice_2": rects["choice_2"],
            }
            expected_counts = {"menu": 1, "dialogue": 2, "choice_1": 1, "choice_2": 1}
            matched = {}
            matched_ious = {}
            for index, block in enumerate(blocks):
                key = max(clusters, key=lambda name: clusters[name].iou(block.rect))
                matched[index] = key
                matched_ious[index] = clusters[key].iou(block.rect)
            in_bounds = all(
                line.rect.left >= 0
                and line.rect.top >= 0
                and line.rect.right <= image.width
                and line.rect.bottom <= image.height
                and line.rect.area > 0
                for line in lines
            )
            checks = {
                "five OCR lines": len(lines) == 5,
                "four text blocks": len(blocks) == 4,
                "each phrase maps to exactly one distinct line (region match)": unique_line_match,
                "line region match (IoU>=0.5 or coverage/center rule)": all(
                    len(indices) == 1 for indices in line_matches.values()
                ),
                "blocks cover all four clusters": sorted(matched.values()) == sorted(clusters),
                "block line counts are 1/2/1/1": len(blocks) == 4 and all(
                    len(blocks[index].lines) == expected_counts[key]
                    for index, key in matched.items()
                ),
                "block rects equal their line union": all(
                    block.rect == _union_of(block.lines) for block in blocks
                ),
                "block region match (IoU>=0.5 or coverage/center rule)": all(
                    _matches_region(clusters[key], blocks[index].rect)
                    for index, key in matched.items()
                ),
                "all coordinates stay inside the image": in_bounds,
            }
            dialogue_index = next((i for i, key in matched.items() if key == "dialogue"), None)
            checks["dialogue block holds both dialogue lines"] = (
                dialogue_index is not None
                and len(blocks[dialogue_index].lines) == 2
                and all(
                    any(_matches_region(rect, line.rect) for line in blocks[dialogue_index].lines)
                    for rect in (rects["dialogue_1"], rects["dialogue_2"])
                )
            )
            print("line IoU:", json.dumps(
                {key: round(value, 3) for key, value in line_ious.items()}, ensure_ascii=False
            ))
            for key, indices in line_matches.items():
                if len(indices) == 1:
                    detail = _region_detail(rects[key], lines[indices[0]].rect)
                    if detail["iou"] < 0.5:
                        print(f"  line {key}: extra criteria match {json.dumps(detail)}")
            for index, block in enumerate(blocks):
                print(
                    f"  block {index}: lines={len(block.lines)} "
                    f"rect={block.rect.left, block.rect.top, block.rect.right, block.rect.bottom} "
                    f"cluster={matched.get(index)} iou={matched_ious.get(index, 0.0):.3f}"
                )
                if index in matched and matched_ious[index] < 0.5:
                    detail = _region_detail(clusters[matched[index]], block.rect)
                    print(f"    block extra criteria match {json.dumps(detail)}")
            for name, passed in checks.items():
                print(f"  [{'PASS' if passed else 'FAIL'}] {name}")
            ok = all(checks.values())
            all_ok = all_ok and ok
            print(f"RESULT: {'PASS' if ok else 'FAIL'}")
    print("\nALL REGION VERIFICATION COMBINATIONS PASS" if all_ok else "\nREGION VERIFICATION FAILED")
    return all_ok


def main() -> None:
    import argparse

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", choices=["meikiocr", "ppocr_v6_small", "ppocr_v6_medium", "all"], default="all")
    parser.add_argument("--scale", type=float, default=None)
    parser.add_argument("--verify-regions", action="store_true")
    args = parser.parse_args()

    scales = [args.scale] if args.scale is not None else [1.0, 0.5]
    if args.verify_regions:
        selected = list(VERIFY_ENGINES) if args.engine == "all" else [args.engine]
        raise SystemExit(0 if verify_regions(selected, scales) else 1)
    if args.engine in ("meikiocr", "all"):
        for scale in scales:
            run_meikiocr_probe(scale)
    if args.engine == "all":
        run_ppocr_probe("ppocr_v6_small", 1.0)
        run_ppocr_probe("ppocr_v6_medium", 1.0)
        run_ppocr_probe("ppocr_v6_small", 0.5)
        run_ppocr_probe("ppocr_v6_medium", 0.5)
    elif args.engine != "meikiocr":
        for scale in scales:
            run_ppocr_probe(args.engine, scale)


if __name__ == "__main__":
    main()
