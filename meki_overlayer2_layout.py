"""Text-fit layout for the multi-region MekiOverlayer2 canvases."""
from __future__ import annotations

from collections import deque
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


def _text_fits_box(
    text: str,
    width: float,
    height: float,
    family: str,
    pixel_size: int,
) -> bool:
    """Like text_fits, but also rejects a single glyph wider than the box."""
    if not text or width <= 0 or height <= 0:
        return False
    if not text_fits(text, width, height, family, pixel_size):
        return False
    font = _font(family, pixel_size)
    pieces, _heights = _wrap(text, font, width)
    metrics = QFontMetricsF(font)
    return all(metrics.horizontalAdvance(piece) <= width + 0.01 for piece in pieces)


def _can_show_min_text(rect: PixelRect, family: str, min_font: int, padding: int) -> bool:
    width, height = _inner_box(rect, padding)
    return _text_fits_box("…", width, height, family, min_font)


def _clamp_into_bounds(rect: PixelRect, bounds: PixelRect) -> PixelRect | None:
    if rect.width <= 0 or rect.height <= 0:
        return None
    if rect.width > bounds.width or rect.height > bounds.height:
        return None
    left = rect.left
    top = rect.top
    if left < bounds.left:
        left = bounds.left
    elif left + rect.width > bounds.right:
        left = bounds.right - rect.width
    if top < bounds.top:
        top = bounds.top
    elif top + rect.height > bounds.bottom:
        top = bounds.bottom - rect.height
    return PixelRect(left, top, left + rect.width, top + rect.height)


def _placement_candidates(
    rect: PixelRect,
    blockers: Sequence[PixelRect],
    bounds: PixelRect,
) -> list[PixelRect]:
    """Same-size placements reachable by snapping to blocker edges."""
    start = _clamp_into_bounds(rect, bounds)
    if start is None:
        return []
    queue = deque([start])
    seen = {start}
    candidates: list[PixelRect] = []
    while queue:
        candidate = queue.popleft()
        conflicts = [
            blocker for blocker in blockers
            if candidate.intersection(blocker) is not None
        ]
        if not conflicts:
            candidates.append(candidate)
            continue
        for blocker in conflicts:
            shifts = (
                PixelRect(candidate.left, blocker.bottom, candidate.right, blocker.bottom + candidate.height),
                PixelRect(candidate.left, blocker.top - candidate.height, candidate.right, blocker.top),
                PixelRect(blocker.right, candidate.top, blocker.right + candidate.width, candidate.bottom),
                PixelRect(blocker.left - candidate.width, candidate.top, blocker.left, candidate.bottom),
            )
            for shifted in shifts:
                shifted = _clamp_into_bounds(shifted, bounds)
                if shifted is not None and shifted not in seen:
                    seen.add(shifted)
                    queue.append(shifted)
    return candidates


def _shrunk_placement_candidates(
    blockers: Sequence[PixelRect],
    bounds: PixelRect,
) -> list[PixelRect]:
    """Maximal free rectangles left between blocker edges and the bounds."""
    if bounds.width <= 0 or bounds.height <= 0:
        return []
    xs = {bounds.left, bounds.right}
    ys = {bounds.top, bounds.bottom}
    for blocker in blockers:
        for value in (blocker.left, blocker.right):
            if bounds.left < value < bounds.right:
                xs.add(value)
        for value in (blocker.top, blocker.bottom):
            if bounds.top < value < bounds.bottom:
                ys.add(value)
    x_edges = sorted(xs)
    y_edges = sorted(ys)
    if len(x_edges) < 2 or len(y_edges) < 2:
        return []
    columns = len(x_edges) - 1
    rows = len(y_edges) - 1
    free = [[True] * columns for _ in range(rows)]
    for row in range(rows):
        for column in range(columns):
            cell = PixelRect(
                x_edges[column], y_edges[row],
                x_edges[column + 1], y_edges[row + 1],
            )
            free[row][column] = not any(
                cell.intersection(blocker) is not None for blocker in blockers
            )
    candidates: list[PixelRect] = []
    seen: set[PixelRect] = set()
    for top in range(rows):
        active = [True] * columns
        for bottom in range(top, rows):
            for column in range(columns):
                active[column] = active[column] and free[bottom][column]
            column = 0
            while column < columns:
                if not active[column]:
                    column += 1
                    continue
                start = column
                while column < columns and active[column]:
                    column += 1
                end = column
                if top > 0 and all(free[top - 1][i] for i in range(start, end)):
                    continue
                if bottom + 1 < rows and all(free[bottom + 1][i] for i in range(start, end)):
                    continue
                candidate = PixelRect(
                    x_edges[start], y_edges[top], x_edges[end], y_edges[bottom + 1]
                )
                if candidate not in seen:
                    seen.add(candidate)
                    candidates.append(candidate)
    return candidates


def _center_distance_squared(first: PixelRect, second: PixelRect) -> float:
    dx = first.left + first.right - second.left - second.right
    dy = first.top + first.bottom - second.top - second.bottom
    return float(dx * dx + dy * dy)


def _direction_preference(
    rect: PixelRect,
    blockers: Sequence[PixelRect],
) -> tuple[str, ...]:
    conflict = next(
        (blocker for blocker in blockers if blocker.intersection(rect) is not None),
        None,
    )
    if conflict is None:
        return ()
    if conflict.center[1] <= rect.center[1] - 0.5:
        return ("below", "above", "right", "left")
    if conflict.center[1] >= rect.center[1] + 0.5:
        return ("above", "below", "right", "left")
    if conflict.center[0] <= rect.center[0]:
        return ("right", "left", "below", "above")
    return ("left", "right", "below", "above")


def _direction_rank(
    candidate: PixelRect,
    rect: PixelRect,
    preference: Sequence[str],
) -> int:
    dx = candidate.left + candidate.right - rect.left - rect.right
    dy = candidate.top + candidate.bottom - rect.top - rect.bottom
    if abs(dy) >= abs(dx) and abs(dy) > 1:
        direction = "below" if dy > 0 else "above"
    elif abs(dx) > 1:
        direction = "right" if dx > 0 else "left"
    else:
        direction = "same"
    return preference.index(direction) if direction in preference else len(preference)


def _choose_placement(
    rect: PixelRect,
    text: str,
    blockers: Sequence[PixelRect],
    soft_blockers: Sequence[PixelRect],
    bounds: PixelRect,
    *,
    font_family: str,
    min_font: int,
    padding: int,
) -> PixelRect | None:
    candidates = _placement_candidates(rect, blockers, bounds)
    if not candidates:
        candidates = _shrunk_placement_candidates(blockers, bounds)
    if not candidates:
        return None
    if soft_blockers:
        preferred = [
            candidate for candidate in candidates
            if not any(candidate.intersection(other) is not None for other in soft_blockers)
        ]
        if preferred:
            candidates = preferred
    whole = [
        candidate for candidate in candidates
        if _text_fits_box(
            text,
            _inner_box(candidate, padding)[0],
            _inner_box(candidate, padding)[1],
            font_family, min_font,
        )
    ]
    if whole:
        pool = whole
    else:
        pool = [
            candidate for candidate in candidates
            if _can_show_min_text(candidate, font_family, min_font, padding)
        ]
        if not pool:
            return None
    preference = _direction_preference(rect, blockers)
    return min(
        pool,
        key=lambda candidate: (
            _center_distance_squared(candidate, rect),
            _direction_rank(candidate, rect, preference),
            candidate.top,
            candidate.left,
            candidate.bottom,
            candidate.right,
        ),
    )


def _try_split_pair(
    first: PixelRect,
    first_key: tuple,
    second: PixelRect,
    second_key: tuple,
    *,
    font_family: str,
    min_font: int,
    padding: int,
) -> tuple[PixelRect, PixelRect] | None:
    overlap = first.intersection(second)
    if overlap is None:
        return None
    width_ratio = overlap.width / min(first.width, second.width)
    height_ratio = overlap.height / min(first.height, second.height)
    if height_ratio <= width_ratio:
        boundary = (overlap.top + overlap.bottom) // 2
        if (first.top, first.left, first.bottom, first.right, first_key) <= (
            second.top, second.left, second.bottom, second.right, second_key,
        ):
            upper, lower = first, second
        else:
            upper, lower = second, first
        new_upper = PixelRect(
            upper.left, upper.top, upper.right, min(upper.bottom, boundary)
        )
        new_lower = PixelRect(
            lower.left, max(lower.top, boundary), lower.right, lower.bottom
        )
        if not _can_show_min_text(new_upper, font_family, min_font, padding):
            return None
        if not _can_show_min_text(new_lower, font_family, min_font, padding):
            return None
        if upper is first:
            return new_upper, new_lower
        return new_lower, new_upper
    boundary = (overlap.left + overlap.right) // 2
    if (first.left, first.top, first.bottom, first.right, first_key) <= (
        second.left, second.top, second.bottom, second.right, second_key,
    ):
        left, right = first, second
    else:
        left, right = second, first
    new_left = PixelRect(
        left.left, left.top, min(left.right, boundary), left.bottom
    )
    new_right = PixelRect(
        max(right.left, boundary), right.top, right.right, right.bottom
    )
    if not _can_show_min_text(new_left, font_family, min_font, padding):
        return None
    if not _can_show_min_text(new_right, font_family, min_font, padding):
        return None
    if left is first:
        return new_left, new_right
    return new_right, new_left


def _reading_order(items: Sequence[LayoutInput]) -> list[int]:
    return sorted(
        range(len(items)),
        key=lambda index: (
            items[index].rect.top,
            items[index].rect.left,
            items[index].rect.bottom,
            items[index].rect.right,
            items[index].id,
            index,
        ),
    )


def _resolve_source_rects(
    items: Sequence[LayoutInput],
    bounds: PixelRect,
    order: Sequence[int],
    *,
    font_family: str,
    min_font: int,
    padding: int,
) -> list[PixelRect | None]:
    """Reserve non-overlapping source rects while keeping the text areas."""
    resolved: list[PixelRect | None] = [item.rect for item in items]
    keys = [
        (item.rect.top, item.rect.left, item.rect.bottom, item.rect.right, item.id, index)
        for index, item in enumerate(items)
    ]
    for position, index in enumerate(order):
        rect = resolved[index]
        if rect is None:
            continue
        prior = [j for j in order[:position] if resolved[j] is not None]
        current = rect
        relocation = False
        while True:
            conflicts = [
                j for j in prior
                if resolved[j].intersection(current) is not None
            ]
            if not conflicts:
                break
            applied = False
            for j in conflicts:
                split = _try_split_pair(
                    current,
                    keys[index],
                    resolved[j],
                    keys[j],
                    font_family=font_family,
                    min_font=min_font,
                    padding=padding,
                )
                if split is None:
                    continue
                current, resolved[j] = split
                applied = True
                break
            if not applied:
                relocation = True
                break
        if relocation:
            blockers = [resolved[j] for j in prior]
            soft_blockers = [
                resolved[j]
                for j in order[position + 1:]
                if resolved[j] is not None and rect.intersection(resolved[j]) is None
            ]
            resolved[index] = _choose_placement(
                rect,
                items[index].text,
                blockers,
                soft_blockers,
                bounds,
                font_family=font_family,
                min_font=min_font,
                padding=padding,
            )
        else:
            resolved[index] = current
    return resolved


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
        LayoutInput(item.id, clipped, item.text)
        for item in normalized
        if item.text.strip() and item.rect.area > 0
        if (clipped := item.rect.intersection(bounds)) is not None and clipped.area > 0
    ]
    order = _reading_order(usable)
    resolved = _resolve_source_rects(
        usable, bounds, order,
        font_family=font_family, min_font=min_font, padding=padding,
    )
    placed: list[PixelRect] = []
    results: list[LayoutItem | None] = [None] * len(usable)
    for index in order:
        item = usable[index]
        rect = resolved[index]
        if rect is None:
            if diagnostics is not None:
                diagnostics.truncated_count += 1
            continue
        blockers = [
            resolved[other_index]
            for other_index in range(len(usable))
            if other_index != index and resolved[other_index] is not None
        ] + placed
        width, height = _inner_box(rect, padding)
        high = max(min_font, min(max_font, rect.height))
        fitting = _largest_fitting_font(
            item.text, width, height, font_family, min_font, high
        )
        if fitting is not None:
            results[index] = LayoutItem(item.id, rect, item.text, fitting, False)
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
            results[index] = LayoutItem(item.id, candidate, item.text, size, False)
            placed.append(candidate)
            if diagnostics is not None:
                diagnostics.expanded_count += 1
            continue
        chosen: PixelRect | None = None
        shown = ""
        for candidate in reversed(candidates) if candidates else [rect]:
            chosen_width, chosen_height = _inner_box(candidate, padding)
            if chosen_width <= 0 or chosen_height <= 0:
                continue
            candidate_text = _ellipsized_text(
                item.text, chosen_width, chosen_height, font_family, min_font
            )
            if _text_fits_box(
                candidate_text, chosen_width, chosen_height, font_family, min_font
            ):
                chosen = candidate
                shown = candidate_text
                break
        if chosen is None:
            if diagnostics is not None:
                diagnostics.truncated_count += 1
            continue
        results[index] = LayoutItem(item.id, chosen, shown, min_font, True)
        placed.append(chosen)
        if diagnostics is not None:
            diagnostics.truncated_count += 1
    return tuple(item for item in results if item is not None)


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
