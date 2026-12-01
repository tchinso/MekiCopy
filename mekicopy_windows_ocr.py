"""Local OCR through the Windows.Media.Ocr WinRT API."""
from __future__ import annotations

import asyncio
import os
import re
from concurrent.futures import ThreadPoolExecutor

from source_languages import SOURCE_LANGUAGES


_LANGUAGE_TAGS = {
    "ja": ("ja", "ja-jp"),
    "en": ("en-us", "en-gb", "en"),
    "zh": ("zh-hans", "zh-cn", "zh-hant", "zh-tw", "zh"),
}
_OCR_WORKER = ThreadPoolExecutor(max_workers=1, thread_name_prefix="WindowsOCR")
_CJK = "[\u3000-\u30ff\u3400-\u9fff\uf900-\ufaff\uff01-\uff60\uff66-\uff9f\U00020000-\U000323af]"
_CJK_SPACING = re.compile(rf"(?<={_CJK})[ \t]+(?={_CJK})")


def _language_tags(source_language: str, installed_tags) -> list[str]:
    preferred = _LANGUAGE_TAGS[source_language]
    tags = {tag.lower(): tag for tag in installed_tags}
    selected = [tags[tag] for tag in preferred if tag in tags]
    selected.extend(
        original for tag, original in tags.items()
        if tag.startswith(f"{source_language}-") and tag not in preferred
    )
    return selected


def recognize_windows(image, source_language: str) -> list[dict[str, str]]:
    if os.name != "nt":
        raise RuntimeError("Windows OCR은 Windows에서만 사용할 수 있습니다.")
    # The single WinRT thread uses MTA regardless of the COM mode of the
    # caller, including the Qt GUI thread and the realtime capture worker.
    return _OCR_WORKER.submit(_recognize, image, source_language).result()


def _recognize(image, source_language: str) -> list[dict[str, str]]:
    import cv2
    from winrt.runtime import ApartmentType, init_apartment, uninit_apartment
    from winrt.windows.foundation import AsyncStatus  # noqa: F401 - WinRT async projection
    from winrt.windows.foundation import collections  # noqa: F401 - WinRT line/language vectors
    from winrt.windows.globalization import Language
    from winrt.windows.graphics.imaging import BitmapPixelFormat, SoftwareBitmap
    from winrt.windows.media.ocr import OcrEngine
    from winrt.windows.storage.streams import Buffer  # noqa: F401 - WinRT bitmap buffers

    init_apartment(ApartmentType.MULTI_THREADED)
    try:
        tags = _language_tags(
            source_language,
            (item.language_tag for item in OcrEngine.available_recognizer_languages),
        )
        for tag in tags:
            engine = OcrEngine.try_create_from_language(Language(tag))
            if engine is not None:
                break
        else:
            label = SOURCE_LANGUAGES[source_language]
            raise RuntimeError(
                f"Windows {label} OCR 기능을 찾을 수 없습니다. "
                "Windows 설정 → 시간 및 언어 → 언어 및 지역에서 해당 언어의 광학 문자 인식(OCR)을 설치하세요."
            )

        height, width = image.shape[:2]
        max_side = OcrEngine.max_image_dimension
        if max(height, width) > max_side:
            scale = max_side / max(height, width)
            width, height = max(1, round(width * scale)), max(1, round(height * scale))
            image = cv2.resize(image, (width, height), interpolation=cv2.INTER_AREA)
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        bitmap = SoftwareBitmap.create_copy_from_buffer(gray, BitmapPixelFormat.GRAY8, width, height)
        try:
            async def read_lines() -> list[dict[str, str]]:
                result = await engine.recognize_async(bitmap)
                return [{"text": _CJK_SPACING.sub("", line.text)} for line in result.lines]

            return asyncio.run(read_lines())
        finally:
            bitmap.close()
    finally:
        uninit_apartment()
