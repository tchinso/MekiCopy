"""Pixel geometry and text-block grouping for location-preserving OCR.

This module is intentionally free of Qt, HTTP and OCR-engine imports so the
geometry can be unit-tested with synthetic OCR results.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable, Sequence


HEIGHT_RATIO_MIN = 0.6
HEIGHT_RATIO_MAX = 1.7
OVERLAP_RATIO_MIN = 0.55
GAP_RATIO_MAX = 1.10
SHORT_LINE_MAX_CHARS = 4
DUPLICATE_IOU = 0.8
TALL_ASPECT_RATIO = 1.5


@dataclass(frozen=True)
class PixelRect:
    """Half-open pixel rectangle: (left, top) inclusive, (right, bottom) exclusive."""

    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return max(0, self.right - self.left)

    @property
    def height(self) -> int:
        return max(0, self.bottom - self.top)

    @property
    def area(self) -> int:
        return self.width * self.height

    @property
    def center(self) -> tuple[float, float]:
        return (
            (self.left + self.right) / 2.0,
            (self.top + self.bottom) / 2.0,
        )

    def intersection(self, other: "PixelRect") -> "PixelRect | None":
        left = max(self.left, other.left)
        top = max(self.top, other.top)
        right = min(self.right, other.right)
        bottom = min(self.bottom, other.bottom)
        if right <= left or bottom <= top:
            return None
        return PixelRect(left, top, right, bottom)

    def union(self, other: "PixelRect") -> "PixelRect":
        return PixelRect(
            min(self.left, other.left),
            min(self.top, other.top),
            max(self.right, other.right),
            max(self.bottom, other.bottom),
        )

    def iou(self, other: "PixelRect") -> float:
        overlap = self.intersection(other)
        if overlap is None:
            return 0.0
        union_area = self.area + other.area - overlap.area
        if union_area <= 0:
            return 0.0
        return overlap.area / union_area

    def clipped(self, width: int, height: int) -> "PixelRect | None":
        bounds = _bounds(image_size=(width, height))
        if bounds is None:
            raise ValueError("image_size must contain finite positive width and height")
        bounds_width, bounds_height = bounds
        left = max(self.left, 0)
        top = max(self.top, 0)
        right = min(self.right, bounds_width)
        bottom = min(self.bottom, bounds_height)
        if right <= left or bottom <= top:
            return None
        return PixelRect(left, top, right, bottom)


@dataclass(frozen=True)
class OcrLine:
    text: str
    rect: PixelRect
    order: int
    is_vertical: bool = False


@dataclass(frozen=True)
class TextBlock:
    text: str
    rect: PixelRect
    lines: tuple[OcrLine, ...]


def _finite(value: object, *, label: str = "coordinate") -> float:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a finite number")
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be a finite number") from exc
    if not math.isfinite(number):
        raise ValueError(f"{label} must be a finite number")
    return number


def _bounds(image_size: tuple[int, int] | None) -> tuple[int, int] | None:
    if image_size is None:
        return None
    try:
        width, height = image_size
    except (TypeError, ValueError) as exc:
        raise ValueError("image_size must contain width and height") from exc
    if isinstance(width, bool) or isinstance(height, bool):
        raise ValueError("image_size must contain finite positive width and height")
    if not math.isfinite(float(width)) or not math.isfinite(float(height)):
        raise ValueError("image_size must contain finite positive width and height")
    width = int(width)
    height = int(height)
    if width <= 0 or height <= 0:
        raise ValueError("image_size must contain finite positive width and height")
    return width, height


def rect_from_ltrb(
    left: float,
    top: float,
    right: float,
    bottom: float,
    *,
    image_size: tuple[int, int] | None = None,
) -> PixelRect | None:
    """Build a rectangle from float LTRB edges, clipped to the image when given.

    Malformed or inverted values raise ValueError; a well-formed rectangle that
    lies entirely outside the image returns None. Coordinates are rounded
    outwards (floor the minimum edge, ceil the maximum edge).
    """
    values = [_finite(v) for v in (left, top, right, bottom)]
    if values[2] <= values[0] or values[3] <= values[1]:
        raise ValueError("LTRB rectangle has no positive area")
    floored_left = math.floor(values[0])
    floored_top = math.floor(values[1])
    ceiled_right = math.ceil(values[2])
    ceiled_bottom = math.ceil(values[3])
    if ceiled_right <= floored_left or ceiled_bottom <= floored_top:
        raise ValueError("LTRB rectangle has no positive area")
    rect = PixelRect(floored_left, floored_top, ceiled_right, ceiled_bottom)
    bounds = _bounds(image_size)
    if bounds is None:
        return rect
    width, height = bounds
    left = max(rect.left, 0)
    top = max(rect.top, 0)
    right = min(rect.right, width)
    bottom = min(rect.bottom, height)
    if right <= left or bottom <= top:
        return None
    return PixelRect(left, top, right, bottom)


def rect_from_quad(
    points: Sequence[Sequence[float]],
    *,
    image_size: tuple[int, int] | None = None,
) -> PixelRect | None:
    """Return the outward-rounded bounding rectangle of four quad points.

    A malformed point list raises ValueError. A valid quad that does not
    intersect the image returns None.
    """
    try:
        point_list = list(points)
    except TypeError as exc:
        raise ValueError("quad must be a sequence of four points") from exc
    if len(point_list) != 4:
        raise ValueError("quad must contain exactly four points")
    xs: list[float] = []
    ys: list[float] = []
    for point in point_list:
        try:
            coordinates = list(point)
        except TypeError as exc:
            raise ValueError("quad point must contain x and y") from exc
        if len(coordinates) != 2:
            raise ValueError("quad point must contain x and y")
        xs.append(_finite(coordinates[0]))
        ys.append(_finite(coordinates[1]))
    if max(xs) <= min(xs) or max(ys) <= min(ys):
        raise ValueError("quad has no positive area")
    left = math.floor(min(xs))
    top = math.floor(min(ys))
    right = math.ceil(max(xs))
    bottom = math.ceil(max(ys))
    rect = PixelRect(left, top, right, bottom)
    bounds = _bounds(image_size)
    if bounds is None:
        return rect
    return rect.clipped(*bounds)


def normalized_text(text: str) -> str:
    return " ".join(str(text).split())


def _effective_char_count(text: str) -> int:
    return sum(1 for character in str(text) if not character.isspace())


def _is_horizontal(line: OcrLine) -> bool:
    if line.is_vertical:
        return False
    return line.rect.height <= line.rect.width * TALL_ASPECT_RATIO


def _line_union(lines: Iterable[OcrLine]) -> PixelRect:
    iterator = iter(lines)
    result = next(iterator).rect
    for line in iterator:
        result = result.union(line.rect)
    return result


def _dedupe(lines: list[OcrLine]) -> list[OcrLine]:
    kept: list[OcrLine] = []
    for line in lines:
        if not normalized_text(line.text) or line.rect.area <= 0:
            continue
        duplicate = False
        for existing in kept:
            if (
                normalized_text(existing.text) == normalized_text(line.text)
                and existing.rect.iou(line.rect) >= DUPLICATE_IOU
            ):
                duplicate = True
                break
        if not duplicate:
            kept.append(line)
    return kept


def _height_ratio_ok(a: int, b: int) -> bool:
    if a <= 0 or b <= 0:
        return False
    ratio = a / b
    return HEIGHT_RATIO_MIN <= ratio <= HEIGHT_RATIO_MAX


def _merge_score(upper: tuple[OcrLine, ...], lower: tuple[OcrLine, ...]) -> float | None:
    """Return the vertical gap when two horizontal blocks can be joined."""
    if not upper or not lower:
        return None
    anchor = upper[0]
    candidate = lower[0]
    if not _is_horizontal(anchor) or not _is_horizontal(candidate):
        return None
    if any(not _is_horizontal(line) for line in upper) or any(
        not _is_horizontal(line) for line in lower
    ):
        return None
    last_line = upper[-1]
    upper_bottom = max(line.rect.bottom for line in upper)
    gap = candidate.rect.top - upper_bottom
    if gap < 0:
        return None
    if not _height_ratio_ok(anchor.rect.height, candidate.rect.height):
        return None
    if not _height_ratio_ok(last_line.rect.height, candidate.rect.height):
        return None
    overlap = min(anchor.rect.right, candidate.rect.right) - max(
        anchor.rect.left, candidate.rect.left
    )
    shorter_width = min(anchor.rect.width, candidate.rect.width)
    if shorter_width <= 0 or overlap < OVERLAP_RATIO_MIN * shorter_width:
        return None
    representative_height = max(anchor.rect.height, candidate.rect.height)
    for reference in (anchor, last_line):
        alignment_shift = min(
            abs(reference.rect.left - candidate.rect.left),
            abs(reference.rect.center[0] - candidate.rect.center[0]),
        )
        if alignment_shift > representative_height:
            return None
    if gap > GAP_RATIO_MAX * min(last_line.rect.height, candidate.rect.height):
        return None
    if (
        _effective_char_count(last_line.text) <= SHORT_LINE_MAX_CHARS
        and _effective_char_count(candidate.text) <= SHORT_LINE_MAX_CHARS
    ):
        return None
    return float(gap)


def _make_block(lines: tuple[OcrLine, ...]) -> TextBlock:
    ordered = tuple(sorted(lines, key=lambda line: line.order))
    text = " ".join("\n".join(line.text for line in ordered).split())
    return TextBlock(text=text, rect=_line_union(ordered), lines=ordered)


def group_lines(lines: Iterable[OcrLine]) -> tuple[TextBlock, ...]:
    """Group related OCR lines into blocks without mixing unrelated rows.

    Deduplication requires identical normalized text and IoU >= 0.8. Horizontal
    lines are merged using nearest-mutual candidates only, with conservative
    alignment, overlap, height and short-line guards.
    """
    kept = _dedupe(list(lines))
    if not kept:
        return ()
    blocks: list[tuple[OcrLine, ...]] = [(line,) for line in kept]
    while True:
        candidates: dict[tuple[int, int], float] = {}
        for i in range(len(blocks)):
            for j in range(i + 1, len(blocks)):
                score = _merge_score(blocks[i], blocks[j])
                if score is None:
                    score = _merge_score(blocks[j], blocks[i])
                if score is not None:
                    candidates[(i, j)] = score
        if not candidates:
            break
        best: dict[int, tuple[tuple[float, int], int]] = {}
        for (i, j), score in candidates.items():
            for source, other in ((i, j), (j, i)):
                key = (score, other)
                if source not in best or key < best[source][0]:
                    best[source] = (key, other)
        mutual: list[tuple[float, int, int]] = []
        for i, (_, other) in best.items():
            partner = best.get(other)
            if partner is not None and partner[1] == i:
                pair = (min(i, other), max(i, other))
                mutual.append((candidates[pair], pair[0], pair[1]))
        if not mutual:
            break
        _, i, j = min(mutual)
        merged = tuple(sorted(blocks[i] + blocks[j], key=lambda line: line.order))
        blocks = [block for index, block in enumerate(blocks) if index not in (i, j)]
        blocks.append(merged)
    result = [_make_block(block) for block in blocks]
    result.sort(key=lambda block: (block.lines[0].order, block.rect.top, block.rect.left))
    return tuple(result)


__all__ = [
    "PixelRect",
    "OcrLine",
    "TextBlock",
    "rect_from_ltrb",
    "rect_from_quad",
    "normalized_text",
    "group_lines",
]
