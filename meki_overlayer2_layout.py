"""Text-fit layout for the multi-region MekiOverlayer2 canvases."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Sequence

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont, QFontMetricsF, QTextLayout, QTextOption

from mekicopy_screen_regions import PixelRect


DEFAULT_FONT_FAMILY = "Malgun Gothic"
MIN_FONT_PIXELS = 12
MAX_FONT_PIXELS = 96
PADDING = 4


@dataclass(frozen=True)
class LayoutInput:
    id: str
    rect: PixelRect
    text: str


@dataclass(frozen=True)
class LayoutItem:
    id: str
    rect: PixelRect
    text: str
    font_pixel_size: int
    truncated: bool = False


@dataclass
class LayoutDiagnostics:
    expanded_count: int = 0
    truncated_count: int = 0


def normalize_layout_input(item: LayoutInput | Mapping | Sequence) -> LayoutInput:
    if isinstance(item, LayoutInput):
        return item
    if isinstance(item, Mapping):
        identifier = str(item.get("id", ""))
        rect = item.get("rect")
        text = item.get("text", "")
    else:
        raise TypeError("layout item must be a LayoutInput or mapping")
    if isinstance(rect, PixelRect):
        pixel_rect = rect
    else:
        try:
            left, top, right, bottom = (int(value) for value in rect)
        except (TypeError, ValueError) as exc:
            raise ValueError("layout item rect must be [left, top, right, bottom]") from exc
        pixel_rect = PixelRect(left, top, right, bottom)
    return LayoutInput(identifier, pixel_rect, str(text))


def _font(family: str, pixel_size: int) -> QFont:
    font = QFont(family)
    font.setPixelSize(int(pixel_size))
    font.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)
    return font


def _wrap(text: str, font: QFont, max_width: float) -> tuple[list[str], list[float]]:
    pieces: list[str] = []
    heights: list[float] = []
    if max_width <= 0:
        return pieces, heights
    paragraphs = text.split("\n")
    if text == "":
        paragraphs = []
    for paragraph in paragraphs:
        layout = QTextLayout(paragraph, font)
        option = QTextOption()
        option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
        layout.setTextOption(option)
        layout.beginLayout()
        while True:
            line = layout.createLine()
            if not line.isValid():
                break
            line.setLineWidth(max_width)
            start = line.textStart()
            length = line.textLength()
            pieces.append(paragraph[start:start + length])
            heights.append(float(line.height()))
        layout.endLayout()
    return pieces, heights


def _text_height(text: str, family: str, pixel_size: int, max_width: float) -> float:
    _pieces, heights = _wrap(text, _font(family, pixel_size), max_width)
    return sum(heights)


def text_fits(text: str, width: float, height: float, family: str, pixel_size: int) -> bool:
    if width <= 0 or height <= 0:
        return False
    return _text_height(text, family, pixel_size, width) <= height + 0.01


def _largest_fitting_font(
    text: str,
    width: float,
    height: float,
    family: str,
    low: int,
    high: int,
) -> int | None:
    if low > high or width <= 0 or height <= 0:
        return None
    if not text_fits(text, width, height, family, low):
        return None
    best = low
    lower = low
    upper = high
    while lower <= upper:
        middle = (lower + upper) // 2
        if text_fits(text, width, height, family, middle):
            best = middle
            lower = middle + 1
        else:
            upper = middle - 1
    return best


def _inner_box(rect: PixelRect, padding: int) -> tuple[int, int]:
    return (
        max(0, rect.width - 2 * padding),
        max(0, rect.height - 2 * padding),
    )


def _expansion_candidates(
    rect: PixelRect,
    blockers: Sequence[PixelRect],
    bounds: PixelRect,
    *,
    max_width: int,
    max_height: int,
) -> list[PixelRect]:
    right_limit = bounds.right
    left_limit = bounds.left
    top_limit = bounds.top
    bottom_limit = bounds.bottom
    for blocker in blockers:
        vertical_overlap = blocker.top < rect.bottom and blocker.bottom > rect.top
        horizontal_overlap = blocker.left < rect.right and blocker.right > rect.left
        if vertical_overlap:
            if blocker.left >= rect.right:
                right_limit = min(right_limit, blocker.left)
            if blocker.right <= rect.left:
                left_limit = max(left_limit, blocker.right)
        if horizontal_overlap:
            if blocker.top >= rect.bottom:
                bottom_limit = min(bottom_limit, blocker.top)
            if blocker.bottom <= rect.top:
                top_limit = max(top_limit, blocker.bottom)
    right_limit = min(right_limit, rect.left + max_width)
    left_limit = max(left_limit, rect.right - max_width)
    bottom_limit = min(bottom_limit, rect.top + max_height)
    top_limit = max(top_limit, rect.bottom - max_height)
    candidates: list[PixelRect] = []
    seen: set[PixelRect] = set()
    for mask in range(1, 16):
        left = left_limit if mask & 1 else rect.left
        top = top_limit if mask & 2 else rect.top
        right = right_limit if mask & 4 else rect.right
        bottom = bottom_limit if mask & 8 else rect.bottom
        candidate = PixelRect(left, top, right, bottom)
        if candidate == rect or candidate.area <= rect.area or candidate in seen:
            continue
        if (
            candidate.left < bounds.left
            or candidate.top < bounds.top
            or candidate.right > bounds.right
            or candidate.bottom > bounds.bottom
        ):
            continue
        if any(candidate.intersection(blocker) is not None for blocker in blockers):
            continue
        seen.add(candidate)
        candidates.append(candidate)
    candidates.sort(key=lambda item: (item.area - rect.area, item.top, item.left))
    return candidates


def _ellipsized_text(
    text: str,
    width: int,
    height: int,
    family: str,
    pixel_size: int,
) -> str:
    font = _font(family, pixel_size)
    pieces, heights = _wrap(text, font, width)
    if not pieces:
        return ""
    total = sum(heights)
    if total <= height + 0.01:
        return text
    fit_lines = 0
    used = 0.0
    for line_height in heights:
        if used + line_height > height + 0.01:
            break
        used += line_height
        fit_lines += 1
    metrics = QFontMetricsF(font)
    fit_lines = max(1, fit_lines)
    while fit_lines >= 1:
        prefix = pieces[:fit_lines - 1]
        last_source = pieces[fit_lines - 1].rstrip()
        if fit_lines < len(pieces):
            last_source += "…"
        last = metrics.elidedText(last_source, Qt.TextElideMode.ElideRight, width)
        candidate = "\n".join([*prefix, last])
        _cand_pieces, cand_heights = _wrap(candidate, font, width)
        if sum(cand_heights) <= height + 0.01:
            return candidate
        fit_lines -= 1
    return "…"


def layout_items(
    items: Sequence[LayoutInput | Mapping | Sequence],
    *,
    bounds: PixelRect,
    font_family: str = DEFAULT_FONT_FAMILY,
    min_font: int = MIN_FONT_PIXELS,
    max_font: int = MAX_FONT_PIXELS,
    padding: int = PADDING,
    diagnostics: LayoutDiagnostics | None = None,
) -> tuple[LayoutItem, ...]:
    """Fit each translation near its source rect without covering other text."""
    normalized = [normalize_layout_input(item) for item in items]
    usable = [
        item for item in normalized
        if item.text.strip() and item.rect.area > 0
    ]
    placed: list[PixelRect] = []
    results: list[LayoutItem] = []
    for index, item in enumerate(usable):
        blockers = [
            other.rect for other_index, other in enumerate(usable) if other_index != index
        ] + placed
        rect = item.rect
        width, height = _inner_box(rect, padding)
        high = max(min_font, min(max_font, rect.height))
        fitting = _largest_fitting_font(
            item.text, width, height, font_family, min_font, high
        )
        if fitting is not None:
            results.append(LayoutItem(item.id, rect, item.text, fitting, False))
            placed.append(rect)
            continue
        candidates = _expansion_candidates(
            rect,
            blockers,
            bounds,
            max_width=max(rect.width * 2, 480),
            max_height=max(rect.height * 3, 200),
        )
        expanded: tuple[PixelRect, int] | None = None
        for candidate in candidates:
            candidate_width, candidate_height = _inner_box(candidate, padding)
            if candidate_width <= 0 or candidate_height <= 0:
                continue
            size = _largest_fitting_font(
                item.text,
                candidate_width,
                candidate_height,
                font_family,
                min_font,
                max(min_font, min(max_font, candidate.height)),
            )
            if size is not None:
                expanded = candidate, size
                break
        if expanded is not None:
            candidate, size = expanded
            results.append(LayoutItem(item.id, candidate, item.text, size, False))
            placed.append(candidate)
            if diagnostics is not None:
                diagnostics.expanded_count += 1
            continue
        chosen = self_candidate = candidates[-1] if candidates else rect
        chosen_width, chosen_height = _inner_box(chosen, padding)
        shown = _ellipsized_text(
            item.text, chosen_width, chosen_height, font_family, min_font
        )
        results.append(LayoutItem(item.id, chosen, shown, min_font, True))
        placed.append(chosen)
        if diagnostics is not None:
            diagnostics.truncated_count += 1
    return tuple(results)


__all__ = [
    "LayoutInput",
    "LayoutItem",
    "LayoutDiagnostics",
    "layout_items",
    "normalize_layout_input",
    "text_fits",
    "DEFAULT_FONT_FAMILY",
    "MIN_FONT_PIXELS",
    "MAX_FONT_PIXELS",
    "PADDING",
]
