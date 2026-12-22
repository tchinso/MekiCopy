"""Shared image and recognized-text similarity checks for OCR pipelines.

The helpers here are pure functions so the hard-subtitle pipeline and the
full-screen realtime translation controller can share the same decisions
without importing Qt, OCR models, translators, or filesystem helpers.
"""

from __future__ import annotations

from difflib import SequenceMatcher
import re
import unicodedata

from PIL import Image, ImageChops


# Initial thresholds for nearly identical frames.  The mean limit alone would
# miss a small subtitle change in a large frame, so pixel and local-tile
# limits are checked as well.
FRAME_MEAN_DIFF_LIMIT = 2.0
FRAME_CHANGED_PIXEL_LIMIT = 0.001
FRAME_CHANGED_TILE_LIMIT = 0.03
FRAME_CHANGED_PIXEL_DELTA = 20
FRAME_TILE_SIZE = 16

# Short text is compared only exactly; long, nearly equally sized text may
# tolerate a small number of OCR slips.
TEXT_MINIMUM_KEY_LENGTH = 12
TEXT_LENGTH_TOLERANCE = 0.06
TEXT_SIMILARITY_LIMIT = 0.96
_DIGITS = re.compile(r"\d+")


def frames_similar(previous: Image.Image | None, current: Image.Image) -> bool:
    """Return True when *current* is close enough to *previous* to skip OCR.

    Missing or differently sized baselines always return False.  Unsupported
    image states also return False so the caller falls back to normal OCR;
    OCR exceptions are never handled here.
    """

    if previous is None or current is None:
        return False
    try:
        if previous.size != current.size:
            return False
        before = previous.convert("RGB")
        after = current.convert("RGB")
        difference = ImageChops.difference(before, after)
        if difference.getbbox() is None:
            return True
        channels = difference.split()
        strongest = channels[0]
        for channel in channels[1:]:
            strongest = ImageChops.lighter(strongest, channel)
        histogram = strongest.histogram()
        total = strongest.width * strongest.height
        if total <= 0:
            return False
        changed_pixels = total - sum(histogram[:FRAME_CHANGED_PIXEL_DELTA])
        mean_difference = sum(
            value * count for value, count in enumerate(histogram)
        ) / total
        if mean_difference > FRAME_MEAN_DIFF_LIMIT:
            return False
        if changed_pixels / total > FRAME_CHANGED_PIXEL_LIMIT:
            return False
        mask = strongest.point(
            lambda value: 255 if value >= FRAME_CHANGED_PIXEL_DELTA else 0
        )
        tile_size = FRAME_TILE_SIZE
        while tile_size > 1 and (
            mask.width < tile_size or mask.height < tile_size
        ):
            tile_size //= 2
        # Image.reduce normalizes each tile, including partial edge tiles, by
        # the actual number of valid pixels in that tile.
        reduced = mask.reduce(tile_size)
        peak = reduced.getextrema()[1]
        if peak <= 0:
            return True
        return (peak / 255.0) <= FRAME_CHANGED_TILE_LIMIT
    except Exception:
        return False


def comparison_key(text: str) -> str:
    """Return the comparison key: NFKC, case-folded, punctuation/space-free."""

    normalized = unicodedata.normalize("NFKC", str(text)).casefold()
    return "".join(
        character
        for character in normalized
        if not character.isspace()
        and not unicodedata.category(character).startswith("P")
    )


def texts_similar(left: str, right: str) -> bool:
    """Return True when two recognized strings should count as the same text."""

    if left == right:
        return True
    left_key = comparison_key(left)
    right_key = comparison_key(right)
    if not left_key or not right_key:
        return False
    if left_key == right_key:
        return True
    if _DIGITS.findall(left_key) != _DIGITS.findall(right_key):
        return False
    shorter = min(len(left_key), len(right_key))
    longer = max(len(left_key), len(right_key))
    if shorter < TEXT_MINIMUM_KEY_LENGTH:
        return False
    if longer - shorter > longer * TEXT_LENGTH_TOLERANCE:
        return False
    ratio = SequenceMatcher(None, left_key, right_key, autojunk=False).ratio()
    return ratio >= TEXT_SIMILARITY_LIMIT


__all__ = [
    "frames_similar",
    "comparison_key",
    "texts_similar",
    "FRAME_MEAN_DIFF_LIMIT",
    "FRAME_CHANGED_PIXEL_LIMIT",
    "FRAME_CHANGED_TILE_LIMIT",
    "TEXT_MINIMUM_KEY_LENGTH",
    "TEXT_LENGTH_TOLERANCE",
    "TEXT_SIMILARITY_LIMIT",
]
