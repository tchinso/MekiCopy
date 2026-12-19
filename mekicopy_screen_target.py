"""Target selection (monitor or window client area) for screen-auto translation.

The module keeps physical-pixel geometry separate from the Win32 lookups so the
geometry/clip logic can be unit-tested with synthetic values.
"""
from __future__ import annotations

import ctypes
import os
from ctypes import wintypes
from dataclasses import dataclass

from mekicopy_screen_regions import PixelRect


TARGET_KIND_MONITOR = "monitor"
TARGET_KIND_WINDOW = "window"

TARGET_ACTIVE = "active"
TARGET_MINIMIZED = "minimized"
TARGET_WAITING_FOREGROUND = "waiting_foreground"
TARGET_GONE = "gone"
TARGET_DISPLAY_CHANGED = "display_changed"

MESSAGE_WAITING_FOREGROUND = "대상 창이 전면으로 돌아오면 번역을 계속합니다."
MESSAGE_MINIMIZED = "대상 창이 최소화되어 번역을 일시 중지했습니다."
MESSAGE_GONE = "대상 창을 찾을 수 없습니다. 인식 대상을 다시 선택해 주세요."
MESSAGE_DISPLAY_CHANGED = "대상이 있는 모니터를 찾을 수 없습니다. 인식 대상을 다시 선택해 주세요."


@dataclass(frozen=True)
class ScreenTarget:
    kind: str
    key: str
    label: str
    hwnd: int | None = None
    pid: int | None = None
    device: str | None = None
    geometry_hint: PixelRect | None = None


@dataclass(frozen=True)
class MonitorGeometry:
    device: str
    rect: PixelRect


@dataclass(frozen=True)
class WindowSnapshot:
    hwnd: int
    pid: int
    title: str
    rect: PixelRect


@dataclass(frozen=True)
class TargetGeometry:
    target: ScreenTarget
    state: str
    message: str
    full_rect: PixelRect | None
    visible_rect: PixelRect | None
    clips: tuple[MonitorGeometry, ...] = ()
    monitors: tuple[MonitorGeometry, ...] = ()

    @property
    def is_active(self) -> bool:
        return self.state == TARGET_ACTIVE and self.visible_rect is not None


def geometry_signature(geometry: TargetGeometry) -> tuple:
    return (
        geometry.state,
        geometry.full_rect,
        geometry.visible_rect,
        tuple((clip.device, clip.rect) for clip in geometry.clips),
    )


def _union_rect(rects: tuple[PixelRect, ...]) -> PixelRect | None:
    if not rects:
        return None
    result = rects[0]
    for rect in rects[1:]:
        result = result.union(rect)
    return result


def _to_pixel_rect(left: int, top: int, width: int, height: int) -> PixelRect | None:
    if width <= 0 or height <= 0:
        return None
    return PixelRect(int(left), int(top), int(left) + int(width), int(top) + int(height))


def _manager_monitor_geometries(capture_manager) -> tuple[MonitorGeometry, ...]:
    result = []
    for monitor in capture_manager.get_real_monitors():
        rect = PixelRect(monitor.left, monitor.top, monitor.right, monitor.bottom)
        if rect.area <= 0:
            continue
        result.append(MonitorGeometry(f"monitor-{monitor.index}", rect))
    return tuple(result)


def _enum_display_monitors_win32() -> tuple[MonitorGeometry, ...]:
    if os.name != "nt":
        return ()
    user32 = ctypes.WinDLL("user32", use_last_error=True)

    class MONITORINFOEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
            ("szDevice", wintypes.WCHAR * 32),
        ]

    monitor_proc = ctypes.WINFUNCTYPE(
        wintypes.BOOL,
        wintypes.HMONITOR,
        wintypes.HDC,
        ctypes.POINTER(wintypes.RECT),
        wintypes.LPARAM,
    )
    collected: list[MonitorGeometry] = []

    def callback(hmonitor, _hdc, _rect, _lparam):
        info = MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(MONITORINFOEXW)
        if user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
            rect = PixelRect(
                int(info.rcMonitor.left), int(info.rcMonitor.top),
                int(info.rcMonitor.right), int(info.rcMonitor.bottom),
            )
            if rect.area > 0:
                collected.append(MonitorGeometry(str(info.szDevice), rect))
        return True

    enum_monitors = user32.EnumDisplayMonitors
    enum_monitors.argtypes = [
        wintypes.HDC, ctypes.c_void_p, monitor_proc, wintypes.LPARAM,
    ]
    enum_monitors.restype = wintypes.BOOL
    get_monitor_info = user32.GetMonitorInfoW
    get_monitor_info.argtypes = [wintypes.HMONITOR, ctypes.c_void_p]
    get_monitor_info.restype = wintypes.BOOL
    callback_ref = monitor_proc(callback)
    enum_monitors(None, None, callback_ref, 0)
    del callback_ref
    return tuple(collected)


def _window_client_rect_win32(hwnd: int) -> PixelRect | None:
    if os.name != "nt":
        return None
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    handle = wintypes.HWND(hwnd)
    rect = wintypes.RECT()
    get_client_rect = user32.GetClientRect
    get_client_rect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    get_client_rect.restype = wintypes.BOOL
    if not get_client_rect(handle, ctypes.byref(rect)):
        return None
    width = int(rect.right) - int(rect.left)
    height = int(rect.bottom) - int(rect.top)
    if width <= 0 or height <= 0:
        return None
    point = wintypes.POINT(0, 0)
    client_to_screen = user32.ClientToScreen
    client_to_screen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
    client_to_screen.restype = wintypes.BOOL
    if not client_to_screen(handle, ctypes.byref(point)):
        return None
    return _to_pixel_rect(int(point.x), int(point.y), width, height)


def _is_window_win32(hwnd: int) -> bool:
    if os.name != "nt":
        return False
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL
    return bool(user32.IsWindow(wintypes.HWND(hwnd)))


def _is_window_visible_win32(hwnd: int) -> bool:
    if os.name != "nt":
        return False
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    return bool(user32.IsWindowVisible(wintypes.HWND(hwnd)))


def _is_window_minimized_win32(hwnd: int) -> bool:
    if os.name != "nt":
        return False
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    return bool(user32.IsIconic(wintypes.HWND(hwnd)))


def _get_window_pid_win32(hwnd: int) -> int:
    if os.name != "nt":
        return 0
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    return int(pid.value)


def _foreground_hwnd_win32() -> int:
    if os.name != "nt":
        return 0
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetForegroundWindow.restype = wintypes.HWND
    value = user32.GetForegroundWindow()
    return int(value or 0)


def _root_owner_win32(hwnd: int) -> int:
    if os.name != "nt":
        return 0
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    GA_ROOTOWNER = 3
    get_ancestor = user32.GetAncestor
    get_ancestor.argtypes = [wintypes.HWND, wintypes.UINT]
    get_ancestor.restype = wintypes.HWND
    value = get_ancestor(wintypes.HWND(hwnd), GA_ROOTOWNER)
    return int(value or 0)


def _foreground_belongs_to(hwnd: int) -> bool:
    foreground = _foreground_hwnd_win32()
    if not foreground:
        return False
    if foreground == hwnd:
        return True
    try:
        return _root_owner_win32(foreground) == hwnd
    except Exception:
        return False


def _enum_windows_win32() -> tuple[WindowSnapshot, ...]:
    """Return visible, titled, non-minimized top-level windows in z-order."""
    if os.name != "nt":
        return ()
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    collected: list[WindowSnapshot] = []

    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD

    def callback(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
            return True
        length = int(user32.GetWindowTextLengthW(hwnd))
        if length <= 0:
            return True
        buffer = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buffer, length + 1)
        title = buffer.value.strip()
        if not title:
            return True
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        rect = _window_client_rect_win32(int(hwnd))
        if rect is None:
            return True
        collected.append(WindowSnapshot(int(hwnd), int(pid.value), title, rect))
        return True

    enum_windows = user32.EnumWindows
    enum_windows.argtypes = [enum_proc, wintypes.LPARAM]
    enum_windows.restype = wintypes.BOOL
    callback_ref = enum_proc(callback)
    enum_windows(callback_ref, 0)
    del callback_ref
    return tuple(collected)


def _window_targets_from_snapshots(
    snapshots: tuple[WindowSnapshot, ...] | list[WindowSnapshot],
    *,
    own_pid: int | None = None,
) -> list[ScreenTarget]:
    if own_pid is None:
        own_pid = os.getpid()
    targets: list[ScreenTarget] = []
    seen: set[tuple[int, int]] = set()
    for snapshot in snapshots:
        title = " ".join(snapshot.title.split())
        if not title or snapshot.pid == own_pid:
            continue
        if title.lower().startswith("mekioverlayer"):
            continue
        if snapshot.rect.area <= 0:
            continue
        identity = (snapshot.hwnd, snapshot.pid)
        if identity in seen:
            continue
        seen.add(identity)
        label = f"창 · {title[:70]} · {snapshot.rect.width}×{snapshot.rect.height}"
        targets.append(
            ScreenTarget(
                kind=TARGET_KIND_WINDOW,
                key=f"window:{snapshot.hwnd}:{snapshot.pid}",
                label=label,
                hwnd=snapshot.hwnd,
                pid=snapshot.pid,
            )
        )
    return targets


def _monitor_targets(
    manager_monitors, win_monitors: tuple[MonitorGeometry, ...]
) -> list[ScreenTarget]:
    targets: list[ScreenTarget] = []
    for position, monitor in enumerate(manager_monitors):
        rect = PixelRect(monitor.left, monitor.top, monitor.right, monitor.bottom)
        if rect.area <= 0:
            continue
        device = next((item.device for item in win_monitors if item.rect == rect), None)
        if device:
            key = f"monitor:{device}"
        else:
            key = f"monitor:rect:{rect.left},{rect.top},{rect.width},{rect.height}"
        size_label = f"모니터 {position + 1} · {rect.width}×{rect.height}"
        label = f"{size_label} ({device})" if device else size_label
        targets.append(
            ScreenTarget(
                kind=TARGET_KIND_MONITOR,
                key=key,
                label=label,
                device=device,
                geometry_hint=rect,
            )
        )
    return targets


def enumerate_targets(capture_manager=None) -> list[ScreenTarget]:
    """Enumerate selectable monitors first, then visible application windows."""
    from mekicopy_capture import enable_dpi_awareness, get_capture_manager

    enable_dpi_awareness()
    manager = capture_manager if capture_manager is not None else get_capture_manager()
    try:
        win_monitors = _enum_display_monitors_win32()
    except Exception:
        win_monitors = ()
    manager_monitors = manager.get_real_monitors()
    monitor_targets = _monitor_targets(manager_monitors, win_monitors)
    if not monitor_targets and win_monitors:
        # Fall back to the Win32 monitor list when the capture manager is empty.
        for item in win_monitors:
            monitor_targets.append(
                ScreenTarget(
                    kind=TARGET_KIND_MONITOR,
                    key=f"monitor:{item.device}",
                    label=f"모니터 · {item.rect.width}×{item.rect.height} ({item.device})",
                    device=item.device,
                    geometry_hint=item.rect,
                )
            )
    try:
        windows = _enum_windows_win32()
    except Exception:
        windows = ()
    return monitor_targets + _window_targets_from_snapshots(windows)


def _current_monitors(capture_manager=None) -> tuple[MonitorGeometry, ...]:
    try:
        monitors = _enum_display_monitors_win32()
    except Exception:
        monitors = ()
    if monitors:
        return monitors
    if capture_manager is not None:
        return _manager_monitor_geometries(capture_manager)
    return ()


def resolve_target(target: ScreenTarget, *, capture_manager=None) -> TargetGeometry:
    """Re-read the target state and return fresh physical-pixel geometry."""
    from mekicopy_capture import enable_dpi_awareness

    enable_dpi_awareness()
    monitors = _current_monitors(capture_manager)
    monitor_tuple = tuple(monitors)
    if target.kind == TARGET_KIND_MONITOR:
        match = None
        if target.device:
            match = next((item for item in monitor_tuple if item.device == target.device), None)
        elif target.geometry_hint is not None:
            # Geometry-only fallback is allowed only when the target never had a device name.
            match = next((item for item in monitor_tuple if item.rect == target.geometry_hint), None)
        if match is None:
            return TargetGeometry(
                target=target, state=TARGET_DISPLAY_CHANGED,
                message=MESSAGE_DISPLAY_CHANGED,
                full_rect=None, visible_rect=None, monitors=monitor_tuple,
            )
        return TargetGeometry(
            target=target, state=TARGET_ACTIVE, message="",
            full_rect=match.rect, visible_rect=match.rect,
            clips=(match,), monitors=monitor_tuple,
        )
    if target.kind != TARGET_KIND_WINDOW or target.hwnd is None:
        return TargetGeometry(
            target=target, state=TARGET_GONE, message=MESSAGE_GONE,
            full_rect=None, visible_rect=None, monitors=monitor_tuple,
        )
    hwnd = target.hwnd
    if not _is_window_win32(hwnd) or _get_window_pid_win32(hwnd) != target.pid:
        return TargetGeometry(
            target=target, state=TARGET_GONE, message=MESSAGE_GONE,
            full_rect=None, visible_rect=None, monitors=monitor_tuple,
        )
    if not _is_window_visible_win32(hwnd):
        return TargetGeometry(
            target=target, state=TARGET_GONE, message=MESSAGE_GONE,
            full_rect=None, visible_rect=None, monitors=monitor_tuple,
        )
    if _is_window_minimized_win32(hwnd):
        return TargetGeometry(
            target=target, state=TARGET_MINIMIZED, message=MESSAGE_MINIMIZED,
            full_rect=None, visible_rect=None, monitors=monitor_tuple,
        )
    full_rect = _window_client_rect_win32(hwnd)
    if full_rect is None:
        return TargetGeometry(
            target=target, state=TARGET_MINIMIZED, message=MESSAGE_MINIMIZED,
            full_rect=None, visible_rect=None, monitors=monitor_tuple,
        )
    clips = tuple(
        MonitorGeometry(monitor.device, clipped)
        for monitor in monitor_tuple
        if (clipped := monitor.rect.intersection(full_rect)) is not None
    )
    if not clips:
        return TargetGeometry(
            target=target, state=TARGET_DISPLAY_CHANGED,
            message=MESSAGE_DISPLAY_CHANGED,
            full_rect=full_rect, visible_rect=None, monitors=monitor_tuple,
        )
    visible_rect = _union_rect(tuple(clip.rect for clip in clips))
    waiting = not _foreground_belongs_to(hwnd)
    return TargetGeometry(
        target=target,
        state=TARGET_WAITING_FOREGROUND if waiting else TARGET_ACTIVE,
        message=MESSAGE_WAITING_FOREGROUND if waiting else "",
        full_rect=full_rect,
        visible_rect=visible_rect,
        clips=clips,
        monitors=monitor_tuple,
    )


__all__ = [
    "ScreenTarget",
    "MonitorGeometry",
    "WindowSnapshot",
    "TargetGeometry",
    "enumerate_targets",
    "resolve_target",
    "geometry_signature",
    "TARGET_KIND_MONITOR",
    "TARGET_KIND_WINDOW",
    "TARGET_ACTIVE",
    "TARGET_MINIMIZED",
    "TARGET_WAITING_FOREGROUND",
    "TARGET_GONE",
    "TARGET_DISPLAY_CHANGED",
]
