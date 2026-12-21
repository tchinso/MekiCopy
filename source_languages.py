from __future__ import annotations


DEFAULT_SOURCE_LANGUAGE = "ja"
SOURCE_LANGUAGES = {"ja": "일본어", "en": "영어", "zh": "중국어"}
DEFAULT_OCR_ENGINE = "meikiocr"
MULTILINGUAL_OCR_ENGINE = "ppocr_v6_small"
OCR_ENGINES = {
    DEFAULT_OCR_ENGINE: "MeikiOCR",
    "ppocr_v6_medium": "PP-OCRv6 medium",
    MULTILINGUAL_OCR_ENGINE: "PP-OCRv6 small",
    "windows": "Windows OCR",
}
# Hard-subtitle OCR deliberately excludes Windows OCR. MeikiOCR handles
# Japanese only; the two PP-OCRv6 models also handle English and Chinese.
HARDSUB_OCR_ENGINES = (DEFAULT_OCR_ENGINE, MULTILINGUAL_OCR_ENGINE, "ppocr_v6_medium")


def normalize_source_language(value: object) -> str:
    key = str(value or "").strip().lower()
    return key if key in SOURCE_LANGUAGES else DEFAULT_SOURCE_LANGUAGE


def supports_ocr_language(engine: str, source_language: str) -> bool:
    return (engine in OCR_ENGINES and source_language in SOURCE_LANGUAGES
            and (engine != DEFAULT_OCR_ENGINE or source_language == DEFAULT_SOURCE_LANGUAGE))


def supports_hardsub_ocr(engine: str, source_language: str) -> bool:
    return engine in HARDSUB_OCR_ENGINES and supports_ocr_language(engine, source_language)


def normalize_ocr_engine(value: object, source_language: str) -> str:
    engine = str(value or "").strip().lower()
    if supports_ocr_language(engine, source_language):
        return engine
    return DEFAULT_OCR_ENGINE if source_language == DEFAULT_SOURCE_LANGUAGE else MULTILINGUAL_OCR_ENGINE
