from __future__ import annotations

from dataclasses import dataclass
import math
import os
from pathlib import Path

from pydantic import BaseModel

from service_ports import HYTRANS_DEFAULT_PORT, OVERLAYER_DEFAULT_PORT
from source_languages import DEFAULT_SOURCE_LANGUAGE, SOURCE_LANGUAGES

from .api_settings import ApiSettings, PROVIDERS, ProviderSettings, load_api_settings, normalize_backend
from .hdtrans_settings import configure_hdtrans_settings_path

from .model_files import (
    DEFAULT_MODEL_ID,
    MT15_PROFILE,
    ModelProfile,
    active_model_profile,
    configure_model,
    get_model_profile,
    is_complete_model,
    required_model_file_sizes,
)
from .paths import assets_dir, models_dir

DTYPE = MT15_PROFILE.dtype
REQUIRED_MODEL_FILES = tuple(MT15_PROFILE.files)
# Default-model alias; runtime requests read the active profile.
REQUIRED_Q4_MODEL_FILES = REQUIRED_MODEL_FILES
TRANSLATION_LANGUAGE_NAMES = {"ja": "Japanese", "en": "English", "zh": "Chinese", "ko": "Korean"}
TARGET_LANGUAGE = "ko"
SOURCE_LANG = TRANSLATION_LANGUAGE_NAMES[DEFAULT_SOURCE_LANGUAGE]
TARGET_LANG = TRANSLATION_LANGUAGE_NAMES[TARGET_LANGUAGE]
MAX_NEW_TOKENS = 2048
# Bound live speech generation by utterance length to keep the worker responsive.
REALTIME_MIN_NEW_TOKENS = 128
REALTIME_MAX_NEW_TOKENS = 768
HOST = "127.0.0.1"
DEFAULT_PORT = HYTRANS_DEFAULT_PORT
DEFAULT_OVERLAY_URL = f"http://127.0.0.1:{OVERLAYER_DEFAULT_PORT}/show"
# Runtime requests scale conservatively for long input.
TRANSLATE_TIMEOUT_SECONDS = 120
MAX_TRANSLATE_TIMEOUT_SECONDS = 600
MAX_INPUT_CHARS = 8000


def _configured_translate_timeout() -> int | None:
    raw = os.environ.get("HYTRANS_TRANSLATE_TIMEOUT_SECONDS", "").strip()
    if not raw:
        return None
    try:
        return min(MAX_TRANSLATE_TIMEOUT_SECONDS, max(30, int(raw)))
    except ValueError:
        return None


def translation_timeout_seconds(input_chars: int) -> int:
    """Return a bounded timeout suited to the active model and request size."""

    configured = _configured_translate_timeout()
    base = configured or TRANSLATE_TIMEOUT_SECONDS
    # Tokenization and generation cost grows with input size. Add at most three
    # minutes so malformed or stuck workers are still eventually recycled.
    input_allowance = min(180, math.ceil(max(0, input_chars) / 50))
    return min(MAX_TRANSLATE_TIMEOUT_SECONDS, base + input_allowance)


def realtime_max_new_tokens(input_chars: int) -> int:
    """Return a generous, bounded generation budget for spoken utterances."""

    estimated = 64 + max(0, int(input_chars)) * 2
    return min(
        REALTIME_MAX_NEW_TOKENS,
        max(REALTIME_MIN_NEW_TOKENS, estimated),
    )


class RuntimeConfig(BaseModel):
    backend: str = "local"
    modelKey: str
    modelId: str
    revision: str
    dtype: str
    promptTemplate: str
    modelMode: str
    modelFiles: dict[str, int]
    source: str = SOURCE_LANG
    target: str = TARGET_LANG
    sourceLanguage: str = DEFAULT_SOURCE_LANGUAGE
    targetLang: str | None = None
    maxNewTokens: int = MAX_NEW_TOKENS
    hasLocalWasm: bool = False
    debugLog: bool = False


@dataclass
class ServerOptions:
    host: str = HOST
    port: int = DEFAULT_PORT
    overlay_url: str = DEFAULT_OVERLAY_URL
    debug_log: bool = False
    model_id: str = DEFAULT_MODEL_ID
    backend: str = "local"
    api_config: str | None = None
    api_settings: ApiSettings | None = None
    source_language: str = DEFAULT_SOURCE_LANGUAGE


options = ServerOptions()


def configure_server(
    *,
    host: str = HOST,
    port: int = DEFAULT_PORT,
    overlay_url: str = DEFAULT_OVERLAY_URL,
    debug_log: bool = False,
    model_id: str = DEFAULT_MODEL_ID,
    backend: str = "local",
    api_config: str | Path | None = None,
    source_language: str = DEFAULT_SOURCE_LANGUAGE,
) -> None:
    if source_language not in SOURCE_LANGUAGES:
        raise ValueError(f"Unsupported source language: {source_language}")
    profile = configure_model(model_id)
    options.host = host
    options.port = port
    options.overlay_url = overlay_url
    options.debug_log = debug_log
    options.model_id = profile.key
    options.backend = normalize_backend(backend)
    options.source_language = source_language
    options.api_config = str(api_config) if api_config else None
    # The frozen controller and HYTrans live in sibling executable folders.
    # Its existing --api-config argument identifies their common user-config
    # directory for native options too, without publishing paths/credentials.
    configure_hdtrans_settings_path(Path(api_config).parent / "hdtrans_settings.json" if api_config else None)
    options.api_settings = load_api_settings(api_config) if options.backend in PROVIDERS else None


def supports_source_language(backend: str, model_id: str, source_language: str) -> bool:
    if source_language not in SOURCE_LANGUAGES:
        return False
    if backend == "hdtrans":
        return source_language == DEFAULT_SOURCE_LANGUAGE
    if backend == "local":
        return source_language in get_model_profile(model_id).source_languages
    return backend == "translator_api" or backend in PROVIDERS


def selected_api_profile() -> ProviderSettings | None:
    if options.backend not in PROVIDERS:
        return None
    settings = options.api_settings or load_api_settings(options.api_config)
    return settings.profiles[options.backend]


def selected_model_profile() -> ModelProfile:
    return active_model_profile()


def _model_path(profile: ModelProfile) -> Path:
    return models_dir().joinpath(*profile.model_id.split("/"))


def detect_model_mode() -> str:
    if options.backend == "hdtrans":
        return "native"
    if options.backend == "translator_api":
        return "on-device"
    if options.backend in PROVIDERS:
        return "api"
    profile = selected_model_profile()
    if is_complete_model(_model_path(profile), profile):
        return "local"
    return "remote"


def has_local_wasm_files() -> bool:
    wasm_dir = assets_dir() / "wasm"
    return all(
        (wasm_dir / filename).is_file()
        for filename in (
            "ort-wasm-simd-threaded.mjs",
            "ort-wasm-simd-threaded.wasm",
            "ort-wasm-simd-threaded.asyncify.mjs",
            "ort-wasm-simd-threaded.asyncify.wasm",
        )
    )


def runtime_config() -> RuntimeConfig:
    language = {
        "source": TRANSLATION_LANGUAGE_NAMES[options.source_language],
        "sourceLanguage": options.source_language,
    }
    if options.backend == "hdtrans":
        from .hdtrans_download import TAG

        return RuntimeConfig(
            backend="hdtrans", modelKey="hdtrans", modelId="hdTrans",
            revision=TAG, dtype="native", promptTemplate="",
            modelMode="native", modelFiles={}, debugLog=options.debug_log, **language,
        )
    if options.backend == "translator_api":
        return RuntimeConfig(
            backend="translator_api",
            modelKey="translator_api",
            modelId="Browser Translator API",
            revision="",
            dtype="browser",
            promptTemplate="",
            modelMode="on-device",
            modelFiles={},
            debugLog=options.debug_log,
            **language,
        )
    if options.backend in PROVIDERS:
        profile = selected_api_profile()
        return RuntimeConfig(
            backend=options.backend,
            modelKey=options.backend,
            modelId=profile.model.strip() if profile else "",
            revision="",
            dtype="api",
            # Credentials and user prompts remain private to the Python API
            # transport. A browser worker is never needed for this backend.
            promptTemplate="",
            modelMode="api",
            modelFiles={},
            debugLog=options.debug_log,
            **language,
        )
    profile = selected_model_profile()
    return RuntimeConfig(
        modelKey=profile.key,
        modelId=profile.model_id,
        revision=profile.revision,
        dtype=profile.dtype,
        promptTemplate=profile.prompt,
        targetLang=profile.target_lang,
        modelMode=(
            "local"
            if is_complete_model(_model_path(profile), profile)
            else "remote"
        ),
        modelFiles=required_model_file_sizes(profile),
        hasLocalWasm=has_local_wasm_files(),
        debugLog=options.debug_log,
        **language,
    )
