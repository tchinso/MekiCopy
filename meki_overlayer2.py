"""MekiOverlayer2: multi-region, click-through translations on the target display."""
from __future__ import annotations

import argparse
import ctypes
import os
import sys
from ctypes import wintypes

from PySide6.QtCore import QCoreApplication, QObject, QPoint, QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QGuiApplication, QPainter
from PySide6.QtNetwork import QLocalSocket
from PySide6.QtWidgets import QApplication, QWidget

from mekicopy_screen_regions import PixelRect
from meki_overlayer2_layout import (
    DEFAULT_FONT_FAMILY,
    PADDING,
    LayoutDiagnostics,
    LayoutItem,
    layout_items,
)
from meki_overlayer2_protocol import (
    APP_NAME,
    MAX_MESSAGE_BYTES,
    PROTOCOL_VERSION,
    MessageDecoder,
    ProtocolError,
    SequenceGate,
    Sequencer,
    encode_message,
    make_hello,
    validate_message,
)

WDA_NONE = 0x00000000
WDA_EXCLUDEFROMCAPTURE = 0x00000011
GWL_EXSTYLE = -20
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_LAYERED = 0x00080000
SWP_NOSIZE = 0x0001
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_SHOWWINDOW = 0x0040
HWND_TOPMOST = -1
SW_SHOWNOACTIVATE = 4


def _screen_dpr(screen) -> float:
    if screen is None:
        return 1.0
    try:
        getter = getattr(screen, "devicePixelRatioF", None)
        if callable(getter):
            return float(getter())
        return float(screen.devicePixelRatio())
    except Exception:
        return 1.0


def _user32():
    return ctypes.WinDLL("user32", use_last_error=True)


def _flush_dwm() -> None:
    if os.name != "nt":
        return
    try:
        ctypes.WinDLL("dwmapi", use_last_error=True).DwmFlush()
    except Exception:
        pass


def set_capture_exclusion(hwnd: int, exclude: bool) -> tuple[bool, int]:
    """Apply and read back WDA_EXCLUDEFROMCAPTURE for one top-level HWND."""
    if os.name != "nt" or not hwnd:
        return (False, 0)
    affinity = WDA_EXCLUDEFROMCAPTURE if exclude else WDA_NONE
    try:
        user32 = _user32()
        setter = user32.SetWindowDisplayAffinity
        setter.argtypes = [wintypes.HWND, wintypes.DWORD]
        setter.restype = wintypes.BOOL
        getter = user32.GetWindowDisplayAffinity
        getter.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        getter.restype = wintypes.BOOL
        handle = wintypes.HWND(hwnd)
        if not setter(handle, affinity):
            return (False, 0)
        actual = wintypes.DWORD(0)
        if not getter(handle, ctypes.byref(actual)):
            return (False, 0)
        return (int(actual.value) == affinity, int(actual.value))
    except Exception:
        return (False, 0)


def query_capture_exclusion(hwnd: int) -> int | None:
    if os.name != "nt" or not hwnd:
        return None
    try:
        user32 = _user32()
        getter = user32.GetWindowDisplayAffinity
        getter.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        getter.restype = wintypes.BOOL
        actual = wintypes.DWORD(0)
        if not getter(wintypes.HWND(hwnd), ctypes.byref(actual)):
            return None
        return int(actual.value)
    except Exception:
        return None


def _window_style_flags() -> Qt.WindowType:
    return (
        Qt.WindowType.FramelessWindowHint
        | Qt.WindowType.WindowStaysOnTopHint
        | Qt.WindowType.Tool
        | Qt.WindowType.WindowDoesNotAcceptFocus
        | Qt.WindowType.WindowTransparentForInput
    )


class OverlayCanvas(QWidget):
    """One transparent top-level window covering one physical monitor clip."""

    def __init__(self) -> None:
        super().__init__(None, _window_style_flags())
        self.setWindowTitle(APP_NAME)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._device = ""
        self._clip_rect: PixelRect | None = None
        self._items: tuple[LayoutItem, ...] = ()
        self._dpr = 1.0
        self._native_hwnd = 0
        self._exclude = False
        self._hidden = False
        self._probe_rect: PixelRect | None = None
        self._last_geometry: tuple | None = None

    @property
    def device(self) -> str:
        return self._device

    @property
    def item_count(self) -> int:
        return len(self._items)

    @property
    def native_hwnd(self) -> int:
        try:
            return int(self.winId())
        except Exception:
            return 0

    def _find_screen(self):
        for screen in QGuiApplication.screens():
            if screen.name() == self._device:
                return screen
        return QGuiApplication.primaryScreen()

    def apply_snapshot(
        self,
        device: str,
        clip_rect: PixelRect,
        items: tuple[LayoutItem, ...],
        *,
        exclude: bool,
        hidden: bool,
        probe_rect: PixelRect | None = None,
    ) -> None:
        self._device = device
        self._clip_rect = clip_rect
        self._items = items
        self._exclude = bool(exclude)
        self._probe_rect = probe_rect
        screen = self._find_screen()
        dpr = _screen_dpr(screen)
        self._dpr = dpr if dpr > 0 else 1.0
        logical_width = max(1, round(clip_rect.width / self._dpr))
        logical_height = max(1, round(clip_rect.height / self._dpr))
        target_size = QSize(logical_width, logical_height)
        if self.size() != target_size:
            self.setFixedSize(target_size)
        self._hidden = bool(hidden) or (not items and probe_rect is None)
        if not self._hidden:
            self.show()
            self._apply_native_geometry()
            self._apply_capture_affinity()
        else:
            self._apply_capture_affinity()
            self.hide()
        self.update()

    def _apply_native_geometry(self) -> None:
        if os.name != "nt" or self._clip_rect is None:
            return
        try:
            user32 = _user32()
            hwnd = int(self.winId())
            self._native_hwnd = hwnd
            get_long = user32.GetWindowLongPtrW
            get_long.argtypes = [wintypes.HWND, ctypes.c_int]
            get_long.restype = ctypes.c_longlong
            set_long = user32.SetWindowLongPtrW
            set_long.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_longlong]
            set_long.restype = ctypes.c_longlong
            style = int(get_long(wintypes.HWND(hwnd), GWL_EXSTYLE))
            desired = style | WS_EX_NOACTIVATE | WS_EX_TRANSPARENT | WS_EX_LAYERED
            if desired != style:
                set_long(wintypes.HWND(hwnd), GWL_EXSTYLE, desired)
            set_position = user32.SetWindowPos
            set_position.argtypes = [
                wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                ctypes.c_int, ctypes.c_int, wintypes.UINT,
            ]
            set_position.restype = wintypes.BOOL
            set_position(
                wintypes.HWND(hwnd), wintypes.HWND(HWND_TOPMOST),
                self._clip_rect.left, self._clip_rect.top,
                self._clip_rect.width, self._clip_rect.height,
                SWP_NOACTIVATE | SWP_SHOWWINDOW | SWP_FRAMECHANGED,
            )
            show_window = user32.ShowWindow
            show_window.argtypes = [wintypes.HWND, ctypes.c_int]
            show_window(hwnd, SW_SHOWNOACTIVATE)
        except Exception:
            pass

    def _apply_capture_affinity(self) -> bool:
        hwnd = self.native_hwnd
        if not hwnd:
            return False
        ok, _actual = set_capture_exclusion(hwnd, self._exclude)
        return ok

    def paintEvent(self, event) -> None:  # noqa: N802 (Qt override)
        if self._clip_rect is None or (not self._items and self._probe_rect is None):
            return
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.scale(1.0 / self._dpr, 1.0 / self._dpr)
            clip_left = self._clip_rect.left
            clip_top = self._clip_rect.top
            for item in self._items:
                rectangle = item.rect
                local_rect = QRectF(
                    rectangle.left - clip_left,
                    rectangle.top - clip_top,
                    rectangle.width,
                    rectangle.height,
                )
                background = QColor(9, 11, 16, 232)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(background)
                radius = max(2.0, min(8.0, rectangle.height / 5.0))
                painter.drawRoundedRect(local_rect, radius, radius)
                painter.setPen(QColor(250, 249, 245))
                font = QFont(DEFAULT_FONT_FAMILY)
                font.setPixelSize(max(1, int(item.font_pixel_size)))
                font.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)
                text_rect = local_rect.adjusted(PADDING, PADDING, -PADDING, -PADDING)
                self._draw_multiline(painter, item.text, text_rect, font)
            probe = self._probe_rect
            if probe is not None:
                probe_local = QRectF(
                    probe.left - clip_left, probe.top - clip_top,
                    probe.width, probe.height,
                )
                painter.save()
                painter.setClipRect(probe_local)
                cell = max(1.0, probe.width / 8.0)
                rows = max(1, round(probe.height / cell))
                columns = max(1, round(probe.width / cell))
                for row in range(rows):
                    for column in range(columns):
                        color = QColor(255, 255, 255) if (row + column) % 2 == 0 else QColor(0, 0, 0)
                        painter.fillRect(
                            QRectF(
                                probe_local.left() + column * cell,
                                probe_local.top() + row * cell,
                                cell, cell,
                            ),
                            color,
                        )
                painter.restore()
        finally:
            painter.end()

    @staticmethod
    def _draw_multiline(painter: QPainter, text: str, rect: QRectF, font: QFont) -> None:
        from PySide6.QtGui import QTextLayout, QTextOption

        if rect.isEmpty():
            return
        painter.save()
        try:
            painter.setClipRect(rect, Qt.ClipOperation.IntersectClip)
            y = rect.top()
            for paragraph in text.split("\n"):
                if y >= rect.bottom():
                    break
                layout = QTextLayout(paragraph, font)
                option = QTextOption()
                option.setWrapMode(QTextOption.WrapMode.WrapAtWordBoundaryOrAnywhere)
                layout.setTextOption(option)
                layout.beginLayout()
                heights = 0.0
                while True:
                    line = layout.createLine()
                    if not line.isValid():
                        break
                    line.setLineWidth(rect.width())
                    line.setPosition(QPointF(0.0, heights))
                    heights += line.height()
                layout.endLayout()
                layout.draw(painter, QPointF(rect.left(), y))
                y += heights
        finally:
            painter.restore()


class Overlay2Controller(QObject):
    """Protocol state machine, layout and canvas lifecycle for the indicator."""

    shutdownRequested = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._canvases: dict[str, OverlayCanvas] = {}
        self._items: tuple[LayoutItem, ...] = ()
        self._bounds: PixelRect | None = None
        self._clip_specs: list[tuple[str, PixelRect]] = []
        self._gate = SequenceGate()
        self._pending_frame: dict | None = None
        self._pending_frame_scheduled = False
        self._hidden_for_capture = False
        self.exclude_from_capture = False
        self._ack_seq = 0
        self.sent_messages: list[dict] = []
        self._socket: QLocalSocket | None = None
        self._decoder: MessageDecoder | None = None
        self._shutdown_requested = False
        self._last_diagnostics = LayoutDiagnostics()
        self._capture_token: str | None = None
        self._probe_visible = False
        self._probe_token: str | None = None
        self._probe_rects: dict[str, PixelRect] = {}

    @property
    def items(self) -> tuple[LayoutItem, ...]:
        return self._items

    @property
    def canvas_count(self) -> int:
        return len(self._canvases)

    @property
    def hidden_for_capture(self) -> bool:
        return self._hidden_for_capture

    @property
    def shutdown_requested(self) -> bool:
        return self._shutdown_requested

    def _transmit(self, message: dict) -> bool:
        self.sent_messages.append(message)
        socket = self._socket
        if socket is None:
            return False
        try:
            socket.write(encode_message(message))
            socket.flush()
            return True
        except Exception:
            return False

    def _next_seq(self) -> int:
        self._ack_seq += 1
        return self._ack_seq

    def _ack(self, request: dict, *, ok: bool = True, status: dict | None = None, error: str | None = None, **extra) -> dict:
        message = {
            "type": "ack",
            "generation": int(request.get("generation", 0)),
            "seq": self._next_seq(),
            "forType": request.get("type"),
            "forSeq": int(request.get("seq", 0)),
            "ok": bool(ok),
        }
        if status is not None:
            message["status"] = status
        if error:
            message["error"] = error
        message.update(extra)
        self._transmit(message)
        return message

    def capture_exclusion_status(self) -> dict:
        windows = []
        for canvas in self._canvases.values():
            hwnd = canvas.native_hwnd
            if not hwnd:
                continue
            actual = query_capture_exclusion(hwnd)
            expected = WDA_EXCLUDEFROMCAPTURE if self.exclude_from_capture else WDA_NONE
            windows.append({
                "hwnd": hwnd,
                "device": getattr(canvas, "device", ""),
                "requested": expected,
                "affinity": actual,
                "ok": actual == expected,
            })
        return {
            "enabled": bool(self.exclude_from_capture),
            "windows": windows,
            "ok": all(item["ok"] for item in windows) if windows else True,
        }

    def _handle_configure(self, message: dict) -> None:
        self.exclude_from_capture = bool(message.get("exclude_from_capture"))
        for canvas in self._canvases.values():
            canvas._exclude = self.exclude_from_capture
            if int(canvas.winId()):
                canvas._apply_capture_affinity()
        status = self.capture_exclusion_status()
        self._ack(message, status={"capture_exclusion": status})

    def _handle_frame(self, message: dict) -> None:
        self._apply_frame(message)

    def _queue_frame(self, message: dict) -> None:
        self._pending_frame = message
        if not self._pending_frame_scheduled:
            self._pending_frame_scheduled = True
            QTimer.singleShot(0, self._flush_pending_frame)

    def _flush_pending_frame(self) -> None:
        self._pending_frame_scheduled = False
        message = self._pending_frame
        self._pending_frame = None
        if message is not None:
            self._handle_frame(message)

    def _apply_frame(self, message: dict) -> None:
        bounds = PixelRect(*message["bounds"])
        clips = [
            (str(clip["device"]), PixelRect(*clip["rect"]))
            for clip in message.get("clips", [])
        ]
        self._bounds = bounds
        self._clip_specs = clips
        diagnostics = LayoutDiagnostics()
        self._last_diagnostics = diagnostics
        self._items = layout_items(
            message.get("items", []), bounds=bounds, diagnostics=diagnostics
        )
        self._sync_canvases()
        self._ack(
            message,
            status={
                "items": len(self._items),
                "truncated": diagnostics.truncated_count,
                "expanded": diagnostics.expanded_count,
                "capture_exclusion": self.capture_exclusion_status(),
            },
        )

    def _merged_clip_rects(self) -> dict[str, PixelRect]:
        merged: dict[str, PixelRect] = {}
        for device, rect in self._clip_specs:
            if device in merged:
                merged[device] = merged[device].union(rect)
            else:
                merged[device] = rect
        return merged

    def _sync_canvases(self) -> None:
        merged = self._merged_clip_rects()
        for device in list(self._canvases):
            if device not in merged:
                canvas = self._canvases.pop(device)
                canvas.hide()
                canvas.deleteLater()
        for device, rect in merged.items():
            canvas = self._canvases.get(device)
            if canvas is None:
                canvas = OverlayCanvas()
                self._canvases[device] = canvas
            canvas.apply_snapshot(
                device,
                rect,
                self._items,
                exclude=self.exclude_from_capture,
                hidden=self._hidden_for_capture,
                probe_rect=self._probe_rects.get(device) if self._probe_visible else None,
            )
        _flush_dwm()

    def _cancel_pending_frame(self) -> None:
        self._pending_frame = None
        self._pending_frame_scheduled = False

    def _clear_items(self) -> None:
        self._items = ()
        self._cancel_pending_frame()
        self._probe_visible = False
        self._probe_token = None
        self._probe_rects = {}
        for canvas in self._canvases.values():
            canvas._items = ()
            canvas._probe_rect = None
            canvas.hide()
        _flush_dwm()

    def _handle_clear(self, message: dict) -> None:
        self._cancel_pending_frame()
        self._hidden_for_capture = False
        self._capture_token = None
        self._clear_items()
        self._ack(message, status={"cleared": True})

    def _handle_hide_for_capture(self, message: dict) -> None:
        self._hidden_for_capture = True
        self._capture_token = str(message.get("token"))
        for canvas in self._canvases.values():
            canvas._hidden = True
            canvas.hide()
        _flush_dwm()
        self._ack(
            message,
            status={"hidden": True, "token": self._capture_token},
            token=self._capture_token,
        )

    def _handle_resume_after_capture(self, message: dict) -> None:
        token = message.get("token")
        if self._capture_token is None or token != self._capture_token:
            self._ack(message, ok=False, error="stale capture token")
            return
        self._hidden_for_capture = False
        self._capture_token = None
        self._sync_canvases()
        self._ack(
            message,
            status={"hidden": False},
            token=message.get("token"),
        )

    def _choose_probe_rect(self, clip_rect: PixelRect) -> PixelRect | None:
        size = 32
        margin = 8
        if clip_rect.width < size + 2 * margin or clip_rect.height < size + 2 * margin:
            return None
        lefts = [clip_rect.left + margin, clip_rect.left + (clip_rect.width - size) // 2, clip_rect.right - margin - size]
        tops = [clip_rect.top + margin, clip_rect.top + (clip_rect.height - size) // 2, clip_rect.bottom - margin - size]
        for top in tops:
            for left in lefts:
                candidate = PixelRect(left, top, left + size, top + size)
                if candidate.left < clip_rect.left or candidate.top < clip_rect.top:
                    continue
                if candidate.right > clip_rect.right or candidate.bottom > clip_rect.bottom:
                    continue
                if any(candidate.intersection(item.rect) is not None for item in self._items):
                    continue
                return candidate
        return None

    def _handle_probe(self, message: dict) -> None:
        token = str(message.get("token"))
        visible = bool(message.get("visible"))
        if visible:
            if self._hidden_for_capture:
                self._ack(message, ok=False, error="capture hidden", token=token)
                return
            patterns: dict[str, PixelRect] = {}
            unsupported: list[str] = []
            for device, clip_rect in self._merged_clip_rects().items():
                pattern = self._choose_probe_rect(clip_rect)
                if pattern is None:
                    unsupported.append(device)
                else:
                    patterns[device] = pattern
            self._probe_visible = True
            self._probe_token = token
            self._probe_rects = patterns
            self._sync_canvases()
            for canvas in self._canvases.values():
                try:
                    canvas.repaint()
                except Exception:
                    pass
            _flush_dwm()
            windows = []
            for device, pattern in patterns.items():
                canvas = self._canvases.get(device)
                hwnd = canvas.native_hwnd if canvas is not None else 0
                windows.append({
                    "device": device,
                    "hwnd": int(hwnd),
                    "rect": [pattern.left, pattern.top, pattern.right, pattern.bottom],
                })
            self._ack(
                message,
                status={
                    "probe": {"visible": True, "windows": windows, "unsupported": unsupported},
                    "capture_exclusion": self.capture_exclusion_status(),
                },
                token=token,
            )
            return
        if self._probe_visible and self._probe_token != token:
            self._ack(message, ok=False, error="stale probe token", token=token)
            return
        self._probe_visible = False
        self._probe_token = None
        self._probe_rects = {}
        self._sync_canvases()
        for canvas in self._canvases.values():
            try:
                canvas.repaint()
            except Exception:
                pass
        _flush_dwm()
        self._ack(
            message,
            status={"probe": {"visible": False}, "capture_exclusion": self.capture_exclusion_status()},
            token=token,
        )

    def _handle_ping(self, message: dict) -> None:
        self._ack(
            message,
            status={"capture_exclusion": self.capture_exclusion_status()},
            nonce=message.get("nonce"),
        )

    def _handle_shutdown(self, message: dict) -> None:
        self._ack(message, status={"shutdown": True})
        self._shutdown_requested = True
        self._cancel_pending_frame()
        self._clear_items()
        self.shutdownRequested.emit()

    def handle_message(self, message: dict) -> str | None:
        """Apply one validated protocol message; return its type if accepted."""
        try:
            kind = validate_message(message)
        except ProtocolError:
            return None
        if kind == "hello":
            return "hello"
        if not self._gate.accept(message):
            return None
        if kind == "configure":
            self._handle_configure(message)
        elif kind == "frame":
            self._queue_frame(message)
        elif kind == "clear":
            self._handle_clear(message)
        elif kind == "hide_for_capture":
            self._handle_hide_for_capture(message)
        elif kind == "resume_after_capture":
            self._handle_resume_after_capture(message)
        elif kind == "probe":
            self._handle_probe(message)
        elif kind == "ping":
            self._handle_ping(message)
        elif kind == "shutdown":
            self._handle_shutdown(message)
        elif kind == "ack":
            return kind
        else:
            return None
        return kind

    def close_all(self) -> None:
        self._cancel_pending_frame()
        for canvas in list(self._canvases.values()):
            for attempt in (canvas.hide,):
                try:
                    attempt()
                except Exception:
                    pass
            try:
                canvas.deleteLater()
            except Exception:
                pass
        self._canvases.clear()
        self._items = ()
        if self._socket is not None:
            try:
                self._socket.abort()
            except Exception:
                pass
            self._socket = None
        _flush_dwm()

    # -- QLocalSocket integration ---------------------------------------
    def connect_to_server(self, server_name: str) -> bool:
        socket = QLocalSocket(self)
        self._socket = socket
        self._decoder = MessageDecoder()
        socket.connected.connect(self._on_connected)
        socket.readyRead.connect(self._on_ready_read)
        socket.disconnected.connect(self._on_disconnected)
        socket.errorOccurred.connect(self._on_socket_error)
        socket.connectToServer(server_name)
        return True

    def _on_connected(self) -> None:
        if self._socket is None:
            return
        self._socket.write(encode_message(make_hello(os.getpid())))
        self._socket.flush()

    def _on_ready_read(self) -> None:
        if self._socket is None or self._decoder is None:
            return
        data = bytes(self._socket.readAll())
        try:
            messages = self._decoder.feed(data)
        except ProtocolError:
            self._fail_connection()
            return
        for message in messages:
            try:
                validate_message(message)
            except ProtocolError:
                self._fail_connection()
                return
            if message.get("type") == "hello":
                continue
            self.handle_message(message)
            if self._shutdown_requested:
                QTimer.singleShot(0, self._finish_shutdown)
                return

    def _finish_shutdown(self) -> None:
        if self._socket is not None:
            try:
                self._socket.flush()
                self._socket.waitForBytesWritten(200)
                self._socket.disconnectFromServer()
            except Exception:
                pass
        QCoreApplication.quit()

    def _fail_connection(self) -> None:
        if self._socket is not None:
            try:
                self._socket.abort()
            except Exception:
                pass
        self._clear_items()
        QCoreApplication.quit()

    def _on_disconnected(self) -> None:
        self.close_all()
        QCoreApplication.quit()

    def _on_socket_error(self, error) -> None:
        if self._socket is not None and self._socket.state() != QLocalSocket.LocalSocketState.ConnectedState:
            QCoreApplication.quit()


def run_self_test() -> int:
    from mekicopy_theme import ensure_application

    app = ensure_application()
    controller = Overlay2Controller()
    primary = QGuiApplication.primaryScreen()
    if primary is None:
        print("MekiOverlayer2 self-test: no screen available")
        return 2
    dpr = max(1.0, _screen_dpr(primary))
    geometry = primary.geometry()
    left = round(geometry.left() * dpr)
    top = round(geometry.top() * dpr)
    width = round(geometry.width() * dpr)
    height = round(geometry.height() * dpr)
    clip = PixelRect(left, top, left + width, top + height)
    device = primary.name()
    bounds = [clip.left, clip.top, clip.right, clip.bottom]
    clips = [{"device": device, "rect": bounds}]
    base_left = clip.left + min(80, max(10, width // 20))
    base_top = clip.top + min(80, max(10, height // 20))
    first_items = [
        {"id": "a", "rect": [base_left, base_top, base_left + min(420, width // 2), base_top + min(70, height // 8)], "text": "첫 번째 번역문 테스트"},
        {"id": "b", "rect": [base_left, base_top + min(160, height // 4), base_left + min(520, width // 2), base_top + min(230, height // 4 + 70)], "text": "두 번째 번역문 테스트는 조금 더 길게"},
        {"id": "c", "rect": [base_left, base_top + min(330, height // 2), base_left + min(250, width // 3), base_top + min(390, height // 2 + 60)], "text": "세 번째 번역문"},
    ]
    sequencer = Sequencer(101)
    configure = sequencer.build("configure", exclude_from_capture=True)
    frame_one = sequencer.build("frame", bounds=bounds, clips=clips, items=first_items)
    frame_two = sequencer.build(
        "frame", bounds=bounds, clips=clips,
        items=[
            {"id": "a", "rect": first_items[0]["rect"], "text": "교체된 번역문"},
            {"id": "c", "rect": first_items[2]["rect"], "text": "세 번째 번역문"},
        ],
    )
    clear_message = sequencer.build("clear")
    shutdown_message = sequencer.build("shutdown")
    failures: list[str] = []

    def check(condition: bool, message: str) -> None:
        if not condition:
            failures.append(message)

    controller.handle_message(configure)
    controller.handle_message(frame_one)
    for _ in range(4):
        app.processEvents()
    check(len(controller.items) == 3, "first frame should produce 3 layout items")
    check(controller.canvas_count >= 1, "first frame should create a canvas")
    check(all(canvas.item_count == 3 for canvas in controller._canvases.values()), "canvas item count")
    check(any(canvas.isVisible() for canvas in controller._canvases.values()), "canvas should be visible")
    controller.handle_message(frame_two)
    for _ in range(4):
        app.processEvents()
    check(len(controller.items) == 2, "replacement frame should have 2 items")
    check(all(item.text != "첫 번째 번역문 테스트" for item in controller.items), "old item should be gone")
    controller.handle_message(clear_message)
    for _ in range(4):
        app.processEvents()
    check(len(controller.items) == 0, "clear should remove all items")
    check(not any(canvas.isVisible() for canvas in controller._canvases.values()), "clear should hide canvases")
    controller.handle_message(shutdown_message)
    for _ in range(4):
        app.processEvents()
    check(controller.shutdown_requested, "shutdown should be requested")
    acks = [message for message in controller.sent_messages if message.get("type") == "ack"]
    check(len(acks) >= 5, "every change should produce an ack")
    check(all(message.get("ok") is True for message in acks), "all self-test acks should be ok")
    canvas_count_before_close = controller.canvas_count
    controller.close_all()
    if failures:
        for failure in failures:
            print("SELF-TEST FAIL:", failure, file=sys.stderr)
        return 1
    print(f"MekiOverlayer2 self-test OK ({len(acks)} acks, {canvas_count_before_close} canvases before close)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MekiOverlayer2 multiregion overlay")
    parser.add_argument("--server-name", default="")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)
    if args.self_test:
        return run_self_test()
    if not args.server_name:
        print("MekiOverlayer2: --server-name is required", file=sys.stderr)
        return 2
    from mekicopy_theme import ensure_application

    app = ensure_application()
    controller = Overlay2Controller()
    controller.connect_to_server(args.server_name)
    app.aboutToQuit.connect(controller.close_all)
    return int(app.exec())


if __name__ == "__main__":
    raise SystemExit(main())
