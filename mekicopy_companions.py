from __future__ import annotations

import ctypes
import json
import math
import os
import platform
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
from ctypes import wintypes
from typing import TYPE_CHECKING, Callable
import uuid

from mekicopy_runtime import _get_app_dir
from companion_http import urlopen
from runtime_paths import writable_app_subdir

if TYPE_CHECKING:
    from mekicopy_settings import AppSettings

DETACHED_WINDOW_TITLE = "MekiCopy - 분리 버튼"
MAGPIE_RELEASE_API_URL = "https://api.github.com/repos/Blinue/Magpie/releases/latest"


def overlay_config_payload(
    settings: AppSettings, *, include_debug_log: bool = True
) -> dict:
    """Snapshot overlay settings before dispatching background work."""
    payload = {
        "topmost": settings.overlayer_always_on_top,
        "hide_titlebar": settings.overlayer_hide_titlebar,
        "fixed_size": settings.overlayer_fixed_size,
        "exclude_from_capture": settings.overlayer_exclude_from_capture,
        "bg_color": settings.overlayer_bg_color,
        "opacity": settings.overlayer_bg_opacity,
        "text_color": settings.overlayer_text_color,
        "text_size": settings.overlayer_text_size,
        "text_font": settings.overlayer_text_font,
    }
    if include_debug_log:
        payload["debug_log"] = settings.debug_logging
    return payload


def _json_request(
    url: str,
    payload: dict | None = None,
    timeout: float = 5.0,
    method: str | None = None,
    headers: dict[str, str] | None = None,
) -> dict:
    data = None
    request_headers = {"Accept": "application/json"}
    if headers:
        request_headers.update(headers)
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request_headers["Content-Type"] = "application/json; charset=utf-8"
    request = urllib.request.Request(
        url,
        data=data,
        headers=request_headers,
        method=method,
    )
    with urlopen(request, timeout=timeout) as response:
        raw = response.read().decode("utf-8")
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        preview = raw[:200].replace("\n", " ").replace("\r", " ")
        raise RuntimeError(
            f"{url}에서 JSON이 아닌 응답을 받았습니다: {preview}"
        ) from exc


def _validate_service_health(expected_app: str, payload: dict) -> str:
    if payload.get("ok") is not True:
        raise RuntimeError(f"{expected_app}가 정상 상태를 반환하지 않았습니다.")
    actual_app = payload.get("app")
    if actual_app != expected_app:
        raise RuntimeError(
            f"예상한 {expected_app} 대신 {actual_app or '알 수 없는 서비스'}가 응답했습니다."
        )
    state = str(payload.get("state") or payload.get("server") or "연결됨")
    if state.upper() == "ERROR":
        detail = payload.get("status") or payload.get("error") or "오류 상태"
        raise RuntimeError(f"{expected_app} 오류: {detail}")
    return state


def _probe_service(expected_app: str, base_url: str, timeout: float = 2.0, *, health: dict | None = None) -> str:
    if health is None:
        health = _json_request(f"{base_url.rstrip('/')}/health", timeout=timeout)
    state = _validate_service_health(expected_app, health)
    if expected_app != "HYTrans":
        return state

    ready = _json_request(f"{base_url.rstrip('/')}/ready", timeout=timeout)
    backend = str(ready.get("backend") or health.get("backend") or "local")
    if backend in {"local", "translator_api"} and ready.get("workerConnected") is not True:
        raise RuntimeError("HYTransWorker가 연결되어 있지 않습니다.")
    if ready.get("ready") is not True:
        worker_state = ready.get("state") or "모델 준비 중"
        detail = ready.get("error") or ready.get("loadingMessage")
        suffix = f" ({detail})" if detail else ""
        raise RuntimeError(f"HYTrans 번역 모델이 준비되지 않았습니다: {worker_state}{suffix}")
    state = str(ready.get("state") or "READY")
    details: list[str] = []
    if backend == "translator_api":
        details.append("Browser Translator API")
    elif backend == "hdtrans":
        details.append("hdTrans (네이티브)")
    elif backend != "local":
        details.append(f"API={backend}")
        details.append(f"model={ready.get('model') or health.get('model') or ''}")
    device = str(ready.get("device") or "").strip()
    device_detail = str(ready.get("deviceDetail") or "").strip()
    warning = str(ready.get("warning") or "").strip()
    if device:
        details.append(f"device={device}")
    if device_detail:
        details.append(f"adapter={device_detail}")
    if warning:
        details.append(warning)
    return f"{state} ({'; '.join(details)})" if details else state


def _describe_translation_status(payload: object, backend: str, model: str | None) -> str:
    if not isinstance(payload, dict) or payload.get("ok") is not True or payload.get("app") != "HYTrans":
        return "번역 서버 응답을 확인할 수 없음"
    if payload.get("backend") != backend or (model and payload.get("model") != model):
        return "선택한 엔진으로 다시 실행 필요"

    state = payload.get("state")
    detail = payload.get("error")
    if state == "BUSY":
        text, detail = "번역 중", None
    elif state == "STOPPING":
        text, detail = "종료 중", None
    elif state == "WORKER_TIMEOUT":
        text = "번역 엔진 응답 시간 초과"
    elif state == "ERROR":
        text = "엔진 오류"
    elif state in ("WORKER_CONNECTED", "WORKER_LOADING"):
        text = "엔진 준비 중" if backend == "translator_api" else "모델 로드 중"
        detail = payload.get("loadingMessage")
    elif payload.get("ready") is not True:
        text = "엔진 시작 중"
    elif payload.get("providerConnection") == "ERROR":
        text, detail = "API 연결 실패", payload.get("providerError")
    elif detail:
        text = "최근 번역 실패"
        if payload.get("providerConnection") == "CONNECTED":
            text += " · API 연결 확인됨"
    elif payload.get("providerConnection") == "CHECKING":
        text = "API 연결 확인 중"
    elif payload.get("providerConnection") == "CONNECTED":
        text = "API 연결 확인됨"
    else:
        text = "준비 완료"

    if detail:
        shown = " ".join(str(detail).split())
        text += f" · {shown[:100]}{'…' if len(shown) > 100 else ''}"
    return text


def _is_loopback_port_open(port: int, timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _validated_translation_text(payload: dict) -> str:
    if payload.get("ok") is not True:
        raise RuntimeError("HYTrans가 번역 실패 상태를 반환했습니다.")
    text = str(payload.get("text") or "").strip()
    if not text:
        raise RuntimeError("HYTrans가 빈 번역 결과를 반환했습니다.")
    return text


def request_translation_and_show(
    text: str,
    *,
    hytrans_url: str,
    overlayer_url: str,
    overlayer_config: dict | None = None,
    timeout: float = 650.0,
    request_id: str | None = None,
    is_cancelled: Callable[[], bool] | None = None,
    wait_for_display: bool = False,
    context_owner: str = "ocr",
    source_language: str | None = None,
) -> str | dict:
    """Translate text through HYTrans and publish it to a verified overlay.

    This is deliberately UI-free so desktop windows can run the network wait
    outside the GUI event loop. All URLs are captured by the caller before a
    background task starts, preventing settings edits from changing a request
    midway through execution. The default exceeds HYTrans's bounded 600-second
    server timeout so a slow translation receives the server's real response
    instead of failing first in the client.
    """
    hytrans_base = hytrans_url.rstrip("/")
    overlayer_base = overlayer_url.rstrip("/")
    payload = {"text": text, "contextOwner": context_owner}
    if source_language is not None:
        payload["sourceLanguage"] = source_language
    def check_cancelled() -> None:
        if is_cancelled is not None and is_cancelled():
            raise RuntimeError("실시간 OCR 요청이 취소되었습니다.")

    check_cancelled()
    _probe_service("HYTrans", hytrans_base)
    _probe_service("MekiOverlayer", overlayer_base)
    if overlayer_config is not None:
        _json_request(
            f"{overlayer_base}/config",
            overlayer_config,
            timeout=3,
            method="POST",
        )
    check_cancelled()
    if wait_for_display:
        # Translate first so an obsolete OCR generation can discard its result
        # before any display request is sent. Native execution itself remains
        # owned by HYTrans until the DLL returns.
        response = _json_request(
            f"{hytrans_base}/translate?format=json",
            payload,
            timeout=timeout, method="POST",
        )
        translated = _validated_translation_text(response)
        check_cancelled()
        display_id = request_id or uuid.uuid4().hex
        finished = threading.Event()

        def cancel_display_when_obsolete() -> None:
            while not finished.wait(0.025):
                if is_cancelled is not None and is_cancelled():
                    try:
                        _json_request(f"{overlayer_base}/cancel-display",
                                      {"requestId": display_id}, timeout=2, method="POST")
                    except Exception:
                        pass
                    return

        monitor = None
        if is_cancelled is not None:
            monitor = threading.Thread(target=cancel_display_when_obsolete,
                                       name="MekiCopyDisplayCancellation", daemon=True)
            monitor.start()
        try:
            check_cancelled()
            shown = _json_request(f"{overlayer_base}/show", {
                "text": translated, "requestId": display_id, "waitForDisplay": True,
            }, timeout=7, method="POST")
            displayed_at = shown.get("displayedMonotonic")
            check_cancelled()
            if shown.get("ok") is not True or shown.get("displayed") is not True:
                raise RuntimeError(str(shown.get("error") or "오버레이 표시 완료를 확인하지 못했습니다."))
            # On Windows Python's monotonic clock is shared across processes.
            # Use the overlay paint timestamp, so network latency never adds another
            # display hold after the two scheduling deadlines have elapsed.
            if (not isinstance(displayed_at, (int, float)) or isinstance(displayed_at, bool)
                    or not math.isfinite(displayed_at) or displayed_at < 0
                    or displayed_at > time.monotonic()):
                raise RuntimeError("오버레이의 표시 완료 시각이 올바르지 않습니다.")
            return {"text": translated, "displayedMonotonic": float(displayed_at)}
        finally:
            finished.set()
    response = _json_request(
        f"{hytrans_base}/translate-and-show",
        {**payload, "overlayUrl": f"{overlayer_base}/show"},
        timeout=timeout,
        method="POST",
    )
    return _validated_translation_text(response)


def _validated_screen_context_owner(context_owner: str) -> str:
    value = str(context_owner)
    if len(value) > 200:
        raise ValueError("screen translation context_owner is too long")
    parts = value.split(":")
    if len(parts) != 3 or parts[0] != "screen-auto":
        raise ValueError("screen translation context_owner must be screen-auto:<uuid>:<block_id>")
    try:
        uuid.UUID(parts[1])
    except ValueError as exc:
        raise ValueError("screen translation context_owner has an invalid session UUID") from exc
    if not parts[2].strip():
        raise ValueError("screen translation context_owner has an empty block id")
    return value


def request_screen_translation(
    text: str,
    *,
    hytrans_url: str,
    source_language: str,
    context_owner: str,
    is_cancelled: Callable[[], bool] | None = None,
    timeout: float = 650.0,
) -> str:
    """Translate one screen-auto text block as an independent context.

    Uses POST /translate?format=json with resetContext=True so unrelated menu,
    dialogue and choice blocks never share hdTrans context. This function never
    talks to MekiOverlayer; MekiOverlayer2 frames are sent by the screen-auto
    controller after translation.
    """
    owner = _validated_screen_context_owner(context_owner)

    def check_cancelled() -> None:
        if is_cancelled is not None and is_cancelled():
            raise RuntimeError("화면 전체 번역 요청이 취소되었습니다.")

    check_cancelled()
    payload = {
        "text": text,
        "sourceLanguage": source_language,
        "realtime": True,
        "contextOwner": owner,
        "resetContext": True,
    }
    response = _json_request(
        f"{hytrans_url.rstrip('/')}/translate?format=json",
        payload,
        timeout=timeout,
        method="POST",
    )
    check_cancelled()
    if not isinstance(response, dict):
        raise RuntimeError("HYTrans 번역 응답이 올바르지 않습니다.")
    return _validated_translation_text(response)


def _is_process_alive(process: subprocess.Popen | None) -> bool:
    return bool(process and process.poll() is None)


def _terminate_process_tree(process: subprocess.Popen | None) -> None:
    if not _is_process_alive(process):
        return
    assert process is not None
    if os.name == "nt":
        try:
            completed = subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.TimeoutExpired):
            completed = None
        if completed is not None and completed.returncode == 0:
            try:
                process.wait(timeout=5)
                return
            except (OSError, subprocess.TimeoutExpired):
                pass
    try:
        process.terminate()
        process.wait(timeout=5)
        return
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        process.kill()
        process.wait(timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _mekicopy_process_command(*arguments: str) -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, *arguments]
    entrypoint = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mekicopy.py")
    return [sys.executable, entrypoint, *arguments]


def _detached_process_creation_flags() -> int:
    if os.name != "nt":
        return 0
    return (
        getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        | getattr(subprocess, "DETACHED_PROCESS", 0)
    )


def _launch_detached_button_process() -> subprocess.Popen:
    return subprocess.Popen(
        _mekicopy_process_command("--detached-button"),
        cwd=_get_app_dir(),
        close_fds=True,
        creationflags=_detached_process_creation_flags(),
    )


class _WindowsNamedMutex:
    ERROR_ALREADY_EXISTS = 183

    def __init__(self, name: str) -> None:
        self.handle: int | None = None
        self.already_exists = False
        if os.name != "nt":
            return
        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.SetLastError(0)
        self.handle = kernel32.CreateMutexW(None, False, name)
        if not self.handle:
            raise ctypes.WinError(kernel32.GetLastError())
        self.already_exists = kernel32.GetLastError() == self.ERROR_ALREADY_EXISTS

    def close(self) -> None:
        if self.handle and os.name == "nt":
            kernel32 = ctypes.windll.kernel32
            kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
            kernel32.CloseHandle.restype = wintypes.BOOL
            kernel32.CloseHandle(self.handle)
            self.handle = None


def _find_detached_window() -> int | None:
    if os.name != "nt":
        return None
    user32 = ctypes.windll.user32
    user32.FindWindowW.restype = wintypes.HWND
    user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    hwnd = user32.FindWindowW(None, DETACHED_WINDOW_TITLE)
    return int(hwnd) if hwnd else None


def _activate_detached_window() -> bool:
    hwnd = _find_detached_window()
    if not hwnd:
        return False
    user32 = ctypes.windll.user32
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    user32.SetForegroundWindow(hwnd)
    return True


def _close_detached_window() -> bool:
    hwnd = _find_detached_window()
    if not hwnd:
        return False
    user32 = ctypes.windll.user32
    user32.PostMessageW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    ]
    user32.PostMessageW.restype = wintypes.BOOL
    return bool(user32.PostMessageW(hwnd, 0x0010, 0, 0))  # WM_CLOSE


def _find_companion_executable(app_name: str, script_name: str) -> list[str] | None:
    exe_name = f"{app_name}.exe"
    app_dir = _get_app_dir()
    candidates = [
        os.path.join(app_dir, exe_name),
        os.path.join(os.path.dirname(app_dir), "MekiDisplay", exe_name),
        os.path.join(os.path.dirname(app_dir), app_name, exe_name),
        os.path.join(os.path.dirname(os.path.dirname(app_dir)), app_name, exe_name),
    ]
    for candidate in candidates:
        if os.path.exists(candidate):
            return [candidate]

    script_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), script_name)
    if os.path.exists(script_path):
        return [sys.executable, script_path]
    return None


def _startupinfo_for_background() -> subprocess.STARTUPINFO | None:
    if os.name != "nt":
        return None
    startupinfo = subprocess.STARTUPINFO()
    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startupinfo.wShowWindow = 0
    return startupinfo


def _magpie_install_dir() -> str:
    return str(writable_app_subdir("MekiCopy", "MagPie"))


def _magpie_install_candidates() -> list[str]:
    # Search executable-adjacent, suite-root and writable fallback locations.
    candidates = [
        _magpie_install_dir(),
        os.path.join(os.path.dirname(_get_app_dir()), "MagPie"),
    ]
    seen: set[str] = set()
    result: list[str] = []
    for candidate in candidates:
        key = os.path.normcase(os.path.abspath(candidate))
        if key not in seen:
            seen.add(key)
            result.append(candidate)
    return result


def _find_magpie_executable(directory: str | None = None) -> str | None:
    install_dirs = [directory] if directory else _magpie_install_candidates()
    for install_dir in install_dirs:
        direct_path = os.path.join(install_dir, "MagPie.exe")
        if os.path.isfile(direct_path):
            return direct_path
        if not os.path.isdir(install_dir):
            continue
        for root, _dirs, files in os.walk(install_dir):
            for filename in files:
                if filename.casefold() == "magpie.exe":
                    return os.path.join(root, filename)
    return None


def _select_magpie_release_asset(release: dict) -> dict:
    assets = [
        asset
        for asset in release.get("assets", [])
        if str(asset.get("name", "")).lower().endswith(".zip")
        and asset.get("browser_download_url")
    ]
    machine = platform.machine().lower()
    architecture = "arm64" if machine in {"arm64", "aarch64"} else "x64"
    for asset in assets:
        if architecture in str(asset.get("name", "")).lower():
            return asset
    raise RuntimeError(f"{architecture}용 MagPie 최신 릴리스 ZIP 파일이 없습니다.")


def _safe_extract_zip(archive_path: str, destination: str) -> None:
    destination_real = os.path.realpath(destination)
    with zipfile.ZipFile(archive_path) as archive:
        for info in archive.infolist():
            member_path = os.path.realpath(os.path.join(destination, info.filename))
            if os.path.commonpath([destination_real, member_path]) != destination_real:
                raise RuntimeError("MagPie 압축 파일에 안전하지 않은 경로가 포함되어 있습니다.")
        archive.extractall(destination)


def _install_latest_magpie() -> str:
    request = urllib.request.Request(
        MAGPIE_RELEASE_API_URL,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "MekiCopy-MagPie-Installer",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        release = json.loads(response.read().decode("utf-8"))
    asset = _select_magpie_release_asset(release)
    install_dir = _magpie_install_dir()
    # The writable-path policy probes the concrete MagPie child directory, so
    # keep staging under that verified directory instead of assuming its parent
    # accepts new children as well.
    os.makedirs(install_dir, exist_ok=True)
    staging_dir = tempfile.mkdtemp(prefix=".magpie-install-", dir=install_dir)
    try:
        archive_path = os.path.join(staging_dir, "MagPie.zip")
        download_request = urllib.request.Request(
            str(asset["browser_download_url"]),
            headers={"User-Agent": "MekiCopy-MagPie-Installer"},
        )
        with urllib.request.urlopen(download_request, timeout=120) as response:
            with open(archive_path, "wb") as archive_file:
                shutil.copyfileobj(response, archive_file)

        extracted_dir = os.path.join(staging_dir, "extracted")
        os.makedirs(extracted_dir, exist_ok=True)
        _safe_extract_zip(archive_path, extracted_dir)
        staged_executable = _find_magpie_executable(extracted_dir)
        if not staged_executable:
            raise RuntimeError("다운로드한 MagPie 압축 파일에서 MagPie.exe를 찾지 못했습니다.")

        source_root = os.path.dirname(staged_executable)
        os.makedirs(install_dir, exist_ok=True)
        for entry in os.scandir(source_root):
            destination = os.path.join(install_dir, entry.name)
            if entry.is_dir():
                shutil.copytree(entry.path, destination, dirs_exist_ok=True)
            else:
                shutil.copy2(entry.path, destination)

        installed_executable = _find_magpie_executable(install_dir)
        if not installed_executable:
            raise RuntimeError("MagPie 설치 후 실행 파일을 찾지 못했습니다.")
        return installed_executable
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)
