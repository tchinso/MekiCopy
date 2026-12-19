"""Local, versioned protocol between MekiCopy and MekiOverlayer2."""
from __future__ import annotations

import ctypes
import json
import os
import random
import struct
import subprocess
import time
from ctypes import wintypes
from typing import Any, Callable

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtNetwork import QLocalServer, QLocalSocket

APP_NAME = "MekiOverlayer2"
PROTOCOL_VERSION = 1
MAX_MESSAGE_BYTES = 4 * 1024 * 1024

MESSAGE_TYPES = (
    "hello", "configure", "frame", "clear", "hide_for_capture",
    "resume_after_capture", "ping", "ack", "shutdown", "probe",
)


class ProtocolError(ValueError):
    """A malformed, oversized or out-of-contract protocol message."""


def encode_message(message: dict) -> bytes:
    if not isinstance(message, dict):
        raise ProtocolError("message must be a JSON object")
    body = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if not body or len(body) > MAX_MESSAGE_BYTES:
        raise ProtocolError("message is outside the allowed size")
    return struct.pack(">I", len(body)) + body


class MessageDecoder:
    """Incremental 4-byte length-prefixed UTF-8 JSON decoder."""

    def __init__(self, max_message_bytes: int = MAX_MESSAGE_BYTES) -> None:
        self._max = int(max_message_bytes)
        self._buffer = bytearray()
        self._expected: int | None = None

    def reset(self) -> None:
        self._buffer.clear()
        self._expected = None

    @property
    def buffered_bytes(self) -> int:
        return len(self._buffer)

    def feed(self, data: bytes) -> list[dict]:
        if data:
            self._buffer.extend(data)
        messages: list[dict] = []
        while True:
            if self._expected is None:
                if len(self._buffer) < 4:
                    break
                self._expected = struct.unpack(">I", bytes(self._buffer[:4]))[0]
                del self._buffer[:4]
                if self._expected <= 0 or self._expected > self._max:
                    self.reset()
                    raise ProtocolError("message length is outside the allowed range")
            if len(self._buffer) < self._expected:
                break
            body = bytes(self._buffer[:self._expected])
            del self._buffer[:self._expected]
            expected = self._expected
            self._expected = None
            try:
                value = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ProtocolError("message body is not valid UTF-8 JSON") from exc
            if not isinstance(value, dict):
                raise ProtocolError("message body must be a JSON object")
            messages.append(value)
        return messages


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_int(message: dict, key: str, *, minimum: int | None = None) -> int:
    value = message.get(key)
    if not _is_int(value):
        raise ProtocolError(f"message field {key!r} must be an integer")
    if minimum is not None and value < minimum:
        raise ProtocolError(f"message field {key!r} is below its minimum")
    return value


def validate_rect_payload(rect: Any) -> tuple[int, int, int, int]:
    if not isinstance(rect, (list, tuple)) or len(rect) != 4:
        raise ProtocolError("rect must contain [left, top, right, bottom]")
    if not all(_is_int(value) for value in rect):
        raise ProtocolError("rect values must be integers")
    left, top, right, bottom = rect
    if right <= left or bottom <= top:
        raise ProtocolError("rect must have a positive area")
    return left, top, right, bottom


def validate_message(message: dict) -> str:
    """Validate a decoded message and return its type."""
    if not isinstance(message, dict):
        raise ProtocolError("message must be a JSON object")
    kind = message.get("type")
    if kind not in MESSAGE_TYPES:
        raise ProtocolError("unknown message type")
    if kind == "hello":
        if message.get("app") != APP_NAME:
            raise ProtocolError("unexpected hello application")
        if message.get("protocol") != PROTOCOL_VERSION:
            raise ProtocolError("unsupported protocol version")
        _require_int(message, "pid", minimum=1)
        return kind
    _require_int(message, "generation", minimum=0)
    _require_int(message, "seq", minimum=1)
    if kind == "configure":
        if not isinstance(message.get("exclude_from_capture"), bool):
            raise ProtocolError("configure.exclude_from_capture must be boolean")
    elif kind == "frame":
        validate_rect_payload(message.get("bounds"))
        clips = message.get("clips")
        items = message.get("items")
        if not isinstance(clips, list) or not clips:
            raise ProtocolError("frame.clips must be a non-empty list")
        for clip in clips:
            if not isinstance(clip, dict) or not isinstance(clip.get("device"), str):
                raise ProtocolError("frame clip is malformed")
            validate_rect_payload(clip.get("rect"))
        if not isinstance(items, list):
            raise ProtocolError("frame.items must be a list")
        seen_ids: set[str] = set()
        for item in items:
            if not isinstance(item, dict):
                raise ProtocolError("frame item must be an object")
            identifier = item.get("id")
            if not isinstance(identifier, str) or not identifier:
                raise ProtocolError("frame item id must be a non-empty string")
            if identifier in seen_ids:
                raise ProtocolError("frame item ids must be unique")
            seen_ids.add(identifier)
            if not isinstance(item.get("text"), str):
                raise ProtocolError("frame item text must be a string")
            validate_rect_payload(item.get("rect"))
    elif kind in ("hide_for_capture", "resume_after_capture"):
        token = message.get("token")
        if not isinstance(token, str) or not token:
            raise ProtocolError("capture token must be a non-empty string")
    elif kind == "probe":
        token = message.get("token")
        if not isinstance(token, str) or not token:
            raise ProtocolError("probe token must be a non-empty string")
        if not isinstance(message.get("visible"), bool):
            raise ProtocolError("probe.visible must be boolean")
    elif kind == "ping":
        nonce = message.get("nonce")
        if nonce is not None and not isinstance(nonce, (str, int)):
            raise ProtocolError("ping nonce must be a string or integer")
    elif kind == "ack":
        if not isinstance(message.get("forType"), str):
            raise ProtocolError("ack.forType must be a string")
        _require_int(message, "forSeq", minimum=1)
        if not isinstance(message.get("ok"), bool):
            raise ProtocolError("ack.ok must be boolean")
    return kind


class Sequencer:
    """Create generation-tagged messages with a monotonically increasing seq."""

    def __init__(self, generation: int) -> None:
        self.generation = int(generation)
        self.seq = 0

    def build(self, kind: str, **fields: Any) -> dict:
        if kind not in MESSAGE_TYPES:
            raise ProtocolError("unknown message type")
        self.seq += 1
        message = {
            "type": kind,
            "generation": self.generation,
            "seq": self.seq,
        }
        message.update(fields)
        return message


class SequenceGate:
    """Accept only newer generations or strictly increasing seq values."""

    def __init__(self) -> None:
        self.generation: int | None = None
        self.last_seq = -1

    def accept(self, message: dict) -> bool:
        generation = message.get("generation")
        seq = message.get("seq")
        if not _is_int(generation) or not _is_int(seq) or generation < 0 or seq < 1:
            return False
        if self.generation is None or generation > self.generation:
            self.generation = generation
            self.last_seq = seq
            return True
        if generation < self.generation:
            return False
        if seq <= self.last_seq:
            return False
        self.last_seq = seq
        return True


def make_hello(pid: int) -> dict:
    return {"type": "hello", "app": APP_NAME, "protocol": PROTOCOL_VERSION, "pid": int(pid)}


def new_generation() -> int:
    return random.SystemRandom().randint(1, 2_147_483_647)


def local_socket_peer_pid(socket_descriptor: int) -> int | None:
    if os.name != "nt" or socket_descriptor is None or int(socket_descriptor) < 0:
        return None
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        getter = kernel32.GetNamedPipeClientProcessId
        getter.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.ULONG)]
        getter.restype = wintypes.BOOL
        pid = wintypes.ULONG(0)
        if not getter(wintypes.HANDLE(int(socket_descriptor)), ctypes.byref(pid)):
            return None
        return int(pid.value) or None
    except Exception:
        return None


def is_descendant_process(pid: int, ancestor_pid: int) -> bool:
    """On Windows, check whether pid is a descendant of ancestor_pid."""
    if os.name != "nt" or pid <= 0 or ancestor_pid <= 0:
        return False
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        TH32CS_SNAPPROCESS = 0x2

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_void_p),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", wintypes.LONG),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260),
            ]

        snapshot = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if snapshot == wintypes.HANDLE(-1).value:
            return False
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            parents: dict[int, int] = {}
            if not kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
                return False
            while True:
                parents[int(entry.th32ProcessID)] = int(entry.th32ParentProcessID)
                if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                    break
            current = pid
            for _ in range(16):
                parent = parents.get(current)
                if parent is None or parent == current:
                    return False
                if parent == ancestor_pid:
                    return True
                current = parent
            return False
        finally:
            kernel32.CloseHandle(snapshot)
    except Exception:
        return False


def _pid_expected_child(pid: int, expected_pid: int | None) -> bool:
    if expected_pid is None:
        return False
    if pid == expected_pid:
        return True
    return is_descendant_process(pid, expected_pid)


class Overlay2Client(QObject):
    """Owns the QLocalServer, the launched indicator process and its messages."""

    connectionChanged = Signal(bool)
    acknowledged = Signal(dict)
    failed = Signal(str)
    stopped = Signal()

    STARTUP_TIMEOUT_MS = 10000
    PING_INTERVAL_MS = 2000
    PING_TIMEOUT_MS = 6000
    MAX_BUFFERED_SOCKET_BYTES = 2 * 1024 * 1024

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._server: QLocalServer | None = None
        self._socket: QLocalSocket | None = None
        self._decoder = MessageDecoder()
        self._process: subprocess.Popen | None = None
        self._expected_pid: int | None = None
        self._sequencer: Sequencer | None = None
        self._connected = False
        self._awaiting_hello = False
        self._closing = False
        self._exclude_from_capture = False
        self.last_ack: dict | None = None
        self._ping_seq: int | None = None
        self._start_timer = QTimer(self)
        self._start_timer.setSingleShot(True)
        self._start_timer.timeout.connect(self._on_start_timeout)
        self._ping_timer = QTimer(self)
        self._ping_timer.setInterval(self.PING_INTERVAL_MS)
        self._ping_timer.timeout.connect(self._on_ping_timer)
        self._ping_deadline = QTimer(self)
        self._ping_deadline.setSingleShot(True)
        self._ping_deadline.timeout.connect(self._on_ping_timeout)
        self._stop_timer = QTimer(self)
        self._stop_timer.setInterval(50)
        self._stop_timer.timeout.connect(self._poll_stop)
        self._stop_started_at = 0.0
        self._stop_terminated = False
        self._stop_notified = False

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def ping_pending(self) -> bool:
        return self._ping_seq is not None

    @property
    def expected_pid(self) -> int | None:
        return self._expected_pid

    @property
    def generation(self) -> int | None:
        return self._sequencer.generation if self._sequencer is not None else None

    @property
    def server_name(self) -> str:
        return self._server.fullServerName() if self._server is not None else ""

    def start(self, exclude_from_capture: bool = False) -> bool:
        if self._connected:
            self.configure(exclude_from_capture)
            return True
        self._cleanup_socket_and_server()
        self._closing = False
        self._exclude_from_capture = bool(exclude_from_capture)
        from mekicopy_companions import (
            _find_companion_executable,
            _startupinfo_for_background,
        )

        command = _find_companion_executable(APP_NAME, "meki_overlayer2.py")
        if not command:
            self.failed.emit("MekiOverlayer2 실행 파일을 찾을 수 없습니다.")
            return False
        server = QLocalServer(self)
        server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        name = f"MekiCopy-Overlay2-{os.getpid()}-{new_generation()}"
        if not server.listen(name):
            self.failed.emit(f"MekiOverlayer2 연결 서버를 열지 못했습니다: {server.errorString()}")
            server.deleteLater()
            return False
        self._server = server
        server.newConnection.connect(self._on_new_connection)
        try:
            startupinfo = _startupinfo_for_background()
            creationflags = 0
            if os.name == "nt":
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            self._process = subprocess.Popen(
                [*command, "--server-name", server.fullServerName()],
                cwd=os.getcwd(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                startupinfo=startupinfo,
                creationflags=creationflags,
            )
        except Exception as exc:
            self.failed.emit(f"MekiOverlayer2를 실행하지 못했습니다: {exc}")
            self._cleanup_process()
            self._shutdown_server()
            return False
        self._expected_pid = int(self._process.pid)
        self._start_timer.start(self.STARTUP_TIMEOUT_MS)
        return True

    def _on_start_timeout(self) -> None:
        if not self._connected:
            self.failed.emit("MekiOverlayer2가 제한 시간 안에 연결하지 않았습니다.")
            self.stop()

    def _on_new_connection(self) -> None:
        if self._server is None:
            return
        while self._server.hasPendingConnections():
            socket = self._server.nextPendingConnection()
            if socket is None:
                continue
            if self._socket is not None:
                socket.abort()
                socket.deleteLater()
                continue
            self._socket = socket
            self._decoder = MessageDecoder()
            self._awaiting_hello = True
            socket.readyRead.connect(self._on_ready_read)
            socket.disconnected.connect(self._on_socket_disconnected)

    def _on_ready_read(self) -> None:
        if self._socket is None:
            return
        data = bytes(self._socket.readAll())
        try:
            messages = self._decoder.feed(data)
        except ProtocolError as exc:
            self.failed.emit(f"MekiOverlayer2 메시지 형식 오류: {exc}")
            self._disconnect_current()
            return
        for message in messages:
            try:
                kind = validate_message(message)
            except ProtocolError as exc:
                self.failed.emit(f"MekiOverlayer2 메시지 필드 오류: {exc}")
                self._disconnect_current()
                return
            if self._awaiting_hello:
                if kind != "hello":
                    self.failed.emit("MekiOverlayer2가 hello로 연결을 시작하지 않았습니다.")
                    self._disconnect_current()
                    return
                if not _pid_expected_child(int(message.get("pid", 0)), self._expected_pid):
                    self._disconnect_current()
                    return
                descriptor = -1
                try:
                    descriptor = int(self._socket.socketDescriptor())
                except Exception:
                    descriptor = -1
                peer_pid = local_socket_peer_pid(descriptor)
                if peer_pid is not None and not _pid_expected_child(peer_pid, self._expected_pid):
                    self._disconnect_current()
                    return
                self._accept_connection()
                continue
            if kind == "ack":
                self._handle_ack(message)
            elif kind == "hello":
                self.failed.emit("MekiOverlayer2가 중복 hello를 보냈습니다.")
                self._disconnect_current()
                return

    def _accept_connection(self) -> None:
        self._awaiting_hello = False
        self._connected = True
        self._start_timer.stop()
        self._stop_notified = False
        self._sequencer = Sequencer(new_generation())
        self._ping_timer.start()
        self.connectionChanged.emit(True)
        self.configure(self._exclude_from_capture)
        self._send_ping()

    def _handle_ack(self, message: dict) -> None:
        if message.get("generation") != self.generation:
            return
        self.last_ack = message
        if message.get("forType") == "ping" and message.get("forSeq") == self._ping_seq:
            self._ping_seq = None
            self._ping_deadline.stop()
        self.acknowledged.emit(message)
        if message.get("ok") is not True:
            self._ping_timer.stop()
            self.failed.emit(str(message.get("error") or "MekiOverlayer2가 작업을 거부했습니다."))

    def _disconnect_current(self) -> None:
        socket = self._socket
        if socket is not None:
            try:
                socket.abort()
            except Exception:
                pass
            socket.deleteLater()
        self._socket = None
        self._awaiting_hello = False
        self._sequencer = None
        self._connected = False

    def _on_socket_disconnected(self) -> None:
        was_connected = self._connected
        socket = self._socket
        self._socket = None
        self._connected = False
        self._awaiting_hello = False
        self._sequencer = None
        self._start_timer.stop()
        self._ping_timer.stop()
        self._ping_deadline.stop()
        if socket is not None:
            socket.deleteLater()
        if was_connected:
            self._stop_notified = True
            self.connectionChanged.emit(False)
            if not self._closing:
                self.failed.emit("MekiOverlayer2 연결이 끊어졌습니다.")

    def _send(self, message: dict) -> bool:
        if self._socket is None or not self._connected:
            return False
        try:
            self._socket.write(encode_message(message))
            self._socket.flush()
            return True
        except Exception as exc:
            self.failed.emit(f"MekiOverlayer2 메시지를 보내지 못했습니다: {exc}")
            return False

    def configure(self, exclude_from_capture: bool) -> int | None:
        if self._sequencer is None:
            return None
        self._exclude_from_capture = bool(exclude_from_capture)
        message = self._sequencer.build(
            "configure", exclude_from_capture=bool(exclude_from_capture)
        )
        return message["seq"] if self._send(message) else None

    def frame(
        self,
        bounds: list | tuple,
        clips: list[dict],
        items: list[dict],
    ) -> int | None:
        if self._sequencer is None:
            return None
        if self._socket is not None and self._socket.bytesToWrite() > self.MAX_BUFFERED_SOCKET_BYTES:
            return None
        message = self._sequencer.build(
            "frame",
            bounds=list(bounds),
            clips=clips,
            items=items,
        )
        try:
            validate_message(message)
        except ProtocolError:
            return None
        return message["seq"] if self._send(message) else None

    def clear(self) -> int | None:
        if self._sequencer is None:
            return None
        message = self._sequencer.build("clear")
        return message["seq"] if self._send(message) else None

    def probe(self, token: str, visible: bool) -> int | None:
        if self._sequencer is None:
            return None
        message = self._sequencer.build("probe", token=str(token), visible=bool(visible))
        return message["seq"] if self._send(message) else None

    def hide_for_capture(self, token: str) -> int | None:
        if self._sequencer is None:
            return None
        message = self._sequencer.build("hide_for_capture", token=str(token))
        return message["seq"] if self._send(message) else None

    def resume_after_capture(self, token: str) -> int | None:
        if self._sequencer is None:
            return None
        message = self._sequencer.build("resume_after_capture", token=str(token))
        return message["seq"] if self._send(message) else None

    def ping(self, nonce: str | int | None = None) -> int | None:
        if self._sequencer is None or self._ping_seq is not None:
            return None
        message = self._sequencer.build(
            "ping", nonce=os.getpid() if nonce is None else nonce
        )
        self._ping_seq = message["seq"]
        if not self._send(message):
            self._ping_seq = None
            return None
        self._ping_deadline.start(self.PING_TIMEOUT_MS)
        return message["seq"]

    def _send_ping(self) -> None:
        self.ping()

    def _on_ping_timer(self) -> None:
        self._send_ping()

    def _on_ping_timeout(self) -> None:
        if self._connected and self._ping_seq is not None:
            self.failed.emit("MekiOverlayer2가 ping에 응답하지 않습니다.")
            self._disconnect_current()

    def shutdown_child(self) -> None:
        if self._sequencer is not None:
            self._send(self._sequencer.build("shutdown"))
        self._closing = True

    def stop(self) -> None:
        """Request an asynchronous shutdown; never block the GUI event loop."""
        if self._stop_timer.isActive():
            return
        self._closing = True
        self._start_timer.stop()
        self._ping_timer.stop()
        self._ping_deadline.stop()
        if self._socket is not None and self._connected and self._sequencer is not None:
            try:
                self._socket.write(encode_message(self._sequencer.build("shutdown")))
                self._socket.flush()
            except Exception:
                pass
        socket = self._socket
        if socket is not None:
            try:
                socket.disconnectFromServer()
            except Exception:
                pass
        self._shutdown_server()
        self._stop_started_at = time.monotonic()
        self._stop_terminated = False
        self._stop_notified = False
        self._stop_timer.start()
        self._poll_stop()

    def _poll_stop(self) -> None:
        elapsed = time.monotonic() - self._stop_started_at
        process = self._process
        if process is not None and process.poll() is None:
            if elapsed >= 1.5 and not self._stop_terminated:
                self._stop_terminated = True
                try:
                    process.terminate()
                except Exception:
                    pass
            elif elapsed >= 2.5:
                try:
                    process.kill()
                except Exception:
                    pass
        if process is not None and process.poll() is None and elapsed < 3.0:
            return
        self._stop_timer.stop()
        self._finish_stop()

    def _finish_stop(self) -> None:
        socket = self._socket
        self._socket = None
        if socket is not None:
            try:
                socket.abort()
            except Exception:
                pass
            socket.deleteLater()
        self._connected = False
        self._awaiting_hello = False
        self._sequencer = None
        self._shutdown_server()
        process = self._process
        self._process = None
        self._expected_pid = None
        if process is not None and process.poll() is None:
            try:
                process.kill()
            except Exception:
                pass
        if not self._stop_notified:
            self._stop_notified = True
            self.connectionChanged.emit(False)
        self.stopped.emit()

    def _shutdown_server(self) -> None:
        server = self._server
        self._server = None
        if server is not None:
            try:
                server.close()
            except Exception:
                pass
            server.deleteLater()

    def _cleanup_process(self) -> None:
        process = self._process
        self._process = None
        self._expected_pid = None
        if process is None:
            return
        if process.poll() is None:
            try:
                process.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                try:
                    process.terminate()
                    process.wait(timeout=1.0)
                except Exception:
                    try:
                        process.kill()
                    except Exception:
                        pass

    def _cleanup_socket_and_server(self) -> None:
        self._shutdown_server()
        if self._socket is not None:
            try:
                self._socket.abort()
            except Exception:
                pass
            self._socket.deleteLater()
        self._socket = None
        self._connected = False
        self._awaiting_hello = False
        self._sequencer = None
        self._cleanup_process()


__all__ = [
    "APP_NAME", "PROTOCOL_VERSION", "MAX_MESSAGE_BYTES", "MESSAGE_TYPES",
    "ProtocolError", "encode_message", "MessageDecoder", "validate_message",
    "validate_rect_payload", "Sequencer", "SequenceGate", "make_hello",
    "new_generation", "local_socket_peer_pid", "is_descendant_process", "Overlay2Client",
]
