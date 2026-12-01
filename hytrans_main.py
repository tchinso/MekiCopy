from __future__ import annotations

import argparse
import configparser
import json
import os
import secrets
import socket
import sys
import threading
import time
from pathlib import Path
from companion_http import urlopen

import uvicorn

from app_identity import set_windows_app_id
from hytrans.app import (
    app,
    configure_shutdown_handler,
    configure_worker_activator,
    configure_worker_interactive_opener,
    configure_worker_opener,
    state,
)
from hytrans.browser import BrowserManager
from hytrans.api_settings import BACKEND_LABELS, BROWSER_BACKENDS
from hytrans.config import (
    DEFAULT_OVERLAY_URL,
    DEFAULT_PORT,
    HOST,
    configure_server,
    supports_source_language,
)
from hytrans.logging_setup import configure_logging, debug, error
from hytrans.model_files import DEFAULT_MODEL_ID, SUPPORTED_MODEL_IDS, normalize_model_id
from runtime_paths import DATA_DIR_ENV, FORCE_DATA_DIR_ENV, app_root, fallback_app_data_dirs
from source_languages import DEFAULT_SOURCE_LANGUAGE, SOURCE_LANGUAGES
from system_logging import capture_windowed_streams, install_exception_hooks

def prepare_windowed_streams() -> None:
    capture_windowed_streams()


def _saved_model_id() -> str:
    override = os.environ.get(DATA_DIR_ENV)
    forced = os.environ.get(FORCE_DATA_DIR_ENV, "").strip().lower() in {"1", "true", "yes", "on"}
    if override and forced:
        directories = [Path(override).expanduser() / "MekiCopy"]
    else:
        root = app_root()
        controller = root
        if getattr(sys, "frozen", False) and root.name.casefold() == "hytrans":
            controller = root.parent / "MekiCopy"
        directories = [controller]
        for directory in fallback_app_data_dirs("MekiCopy"):
            if directory == root / "runtime_data" / "MekiCopy":
                directory = controller / "runtime_data" / "MekiCopy"
            directories.append(directory)

    for directory in directories:
        parser = configparser.ConfigParser(interpolation=None)
        try:
            with (directory / "settings.cfg").open(encoding="utf-8-sig") as stream:
                parser.read_file(stream)
        except OSError:
            continue
        except (UnicodeError, configparser.Error):
            return DEFAULT_MODEL_ID
        return normalize_model_id(parser.get("settings", "hytrans_model_id", fallback=DEFAULT_MODEL_ID))
    return DEFAULT_MODEL_ID


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="HYTrans Japanese, English, and Chinese to Korean server")
    parser.add_argument("--host", default=HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--overlay-url", default=DEFAULT_OVERLAY_URL)
    parser.add_argument("--backend", choices=tuple(BACKEND_LABELS), default="local")
    parser.add_argument("--source-language", choices=tuple(SOURCE_LANGUAGES), default=DEFAULT_SOURCE_LANGUAGE)
    parser.add_argument("--api-config", help="path to encrypted translation API settings; never pass keys on the command line")
    parser.add_argument("--self-test-api", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--self-test-hdtrans", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument(
        "--model",
        "--model-id",
        dest="model_id",
        choices=SUPPORTED_MODEL_IDS,
    )
    parser.add_argument("--debug-log", action="store_true")
    parser.add_argument(
        "--no-browser",
        "--no-worker",
        dest="no_browser",
        action="store_true",
        help="start only the loopback server; do not launch the private worker",
    )
    args = parser.parse_args()
    if args.model_id is None:
        args.model_id = _saved_model_id()
    if not supports_source_language(args.backend, args.model_id, args.source_language):
        parser.error(f"{BACKEND_LABELS[args.backend]} does not support source language {args.source_language}")
    return args


def ensure_port_available(host: str, port: int) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind((host, port))
        except OSError as exc:
            raise RuntimeError(
                f"HYTrans could not start because port {port} is already in use."
            ) from exc


def wait_server_ready(host: str, port: int, timeout: float = 15.0) -> bool:
    url = f"http://{host}:{port}/health"
    start = time.time()
    while time.time() - start < timeout:
        try:
            with urlopen(url, timeout=1) as response:
                if response.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(0.25)
    return False


def main() -> int:
    set_windows_app_id("HYTrans")
    args = parse_args()
    if args.self_test_hdtrans:
        try:
            from hytrans.hdtrans_selftest import run_hdtrans_self_test

            result = run_hdtrans_self_test()
            if sys.stdout is not None:
                print(json.dumps(result, ensure_ascii=True))
            return 0
        except Exception as exc:
            error("self_test_hdtrans", exc)
            if sys.stderr is not None:
                print(str(exc), file=sys.stderr)
            return 1
    if args.self_test_api:
        try:
            from hytrans.api_selftest import run_api_self_test

            result = run_api_self_test()
            if sys.stdout is not None:
                print(json.dumps(result, ensure_ascii=True))
            return 0
        except Exception as exc:
            error("self_test_api", exc)
            if sys.stderr is not None:
                print(str(exc), file=sys.stderr)
            return 1
    configure_server(
        host=args.host,
        port=args.port,
        overlay_url=args.overlay_url,
        debug_log=args.debug_log,
        model_id=args.model_id,
        backend=args.backend,
        api_config=args.api_config,
        source_language=args.source_language,
    )
    configure_logging(args.debug_log)
    install_exception_hooks()
    prepare_windowed_streams()

    browser = BrowserManager()
    server: uvicorn.Server | None = None
    server_thread: threading.Thread | None = None
    shutdown_requested = threading.Event()
    worker_page = (
        "translator_api_worker.html" if args.backend == "translator_api" else "worker.html"
    )
    worker_url = f"http://{args.host}:{args.port}/{worker_page}"
    if args.backend == "translator_api":
        worker_url += f"?sourceLanguage={args.source_language}"
    configure_worker_opener(
        lambda: browser.start(worker_url, translator_api=args.backend == "translator_api")
        if args.backend in BROWSER_BACKENDS else None
    )
    configure_worker_activator(
        lambda: browser.activate_translator_api(worker_url)
        if args.backend == "translator_api" else None
    )
    configure_worker_interactive_opener(
        lambda: browser.start(worker_url, translator_api=True, interactive=True)
        if args.backend == "translator_api" else None
    )
    try:
        ensure_port_available(args.host, args.port)
        config = uvicorn.Config(
            app,
            host=args.host,
            port=args.port,
            log_level="warning",
            access_log=False,
            timeout_graceful_shutdown=5,
            # Windows Proactor socket teardown can report WinError 10022 after
            # a complete loopback response. HYTrans uses Popen for its browser,
            # so it does not need Proactor's async subprocess support.
            loop="asyncio:SelectorEventLoop" if sys.platform == "win32" else "auto",
        )
        server = uvicorn.Server(config)
        configure_shutdown_handler(
            shutdown_requested.set,
            secrets.token_urlsafe(32),
        )
        server_thread = threading.Thread(
            target=server.run,
            name="HYTransServer",
            daemon=True,
        )
        server_thread.start()

        if not wait_server_ready(args.host, args.port):
            raise RuntimeError("HYTrans server failed to start")

        if args.backend in BROWSER_BACKENDS and not args.no_browser:
            state.state = "WORKER_STARTING"
            browser.start(worker_url, translator_api=args.backend == "translator_api")

        debug("main", f"server running on {args.host}:{args.port}")
        browser_stopped_for_shutdown = False
        while server_thread.is_alive():
            if shutdown_requested.is_set() and not browser_stopped_for_shutdown:
                # Release the private worker profile and ONNX resources before the
                # listening port disappears. MekiCopy waits for that port to
                # close before launching the replacement HYTrans instance.
                if browser.stop():
                    browser_stopped_for_shutdown = True
                    debug("shutdown", "private browser stopped")
                    server.should_exit = True
                else:
                    debug(
                        "shutdown",
                        "browser process is still alive; keeping the server "
                        "open so the restart controller can force-stop it",
                    )
            time.sleep(0.5)
        debug("shutdown", "HYTrans server thread exited")
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        error("main", exc)
        return 1
    finally:
        if server:
            server.should_exit = True
        if server_thread and server_thread.is_alive():
            server_thread.join(timeout=10)
        browser.stop()
        configure_shutdown_handler(None)
        configure_worker_activator(None)
        configure_worker_interactive_opener(None)
        configure_worker_opener(None)


if __name__ == "__main__":
    raise SystemExit(main())
