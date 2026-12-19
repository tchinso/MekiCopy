"""Manual real-display diagnostic for MekiOverlayer2 (Windows, interactive only).

Run from the repository root:
    .\\.build-python\\Scripts\\python.exe tests\\probe_overlayer2_display.py

The script temporarily shows synthetic translation boxes on the desktop and
checks capture exclusion, click-through styles, focus preservation, and the
hide/resume capture synchronization. It prints masked numeric measurements only.
"""
from __future__ import annotations

import ctypes
import os
import sys
import time
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def main() -> int:
    if os.name != "nt":
        print("real display verification requires Windows")
        return 2
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
    from mekicopy_theme import ensure_application

    app = ensure_application()
    import numpy as np
    from mekicopy_capture import Region, get_capture_manager
    from mekicopy_screen_target import enumerate_targets, resolve_target, TARGET_ACTIVE
    from meki_overlayer2_protocol import Overlay2Client

    manager = get_capture_manager()
    targets = enumerate_targets(manager)
    monitor_target = next(target for target in targets if target.kind == "monitor")
    geometry = resolve_target(monitor_target, capture_manager=manager)
    if geometry.state != TARGET_ACTIVE or not geometry.clips:
        print("no active monitor geometry")
        return 2
    clip = geometry.clips[0]
    device = clip.device
    monitor_rect = clip.rect
    region = Region(monitor_rect.left, monitor_rect.top, monitor_rect.width, monitor_rect.height)
    print("monitor device:", device, "physical rect:", monitor_rect, "qt-dpr:",
          app.primaryScreen().devicePixelRatio(), "qt-logical:", app.primaryScreen().geometry())

    width, height = monitor_rect.width, monitor_rect.height
    base_x = monitor_rect.left + min(160, width // 10)
    base_y = monitor_rect.top + min(150, height // 8)
    item_specs = [
        ("a", [base_x, base_y, base_x + min(520, width // 2), base_y + min(90, height // 8)], "첫 번째 번역문 테스트입니다"),
        ("b", [base_x, base_y + min(300, height // 4), base_x + min(640, width // 2), base_y + min(380, height // 4 + 80)], "가운데 대사 번역문이 표시되어야 합니다"),
        ("c", [base_x, base_y + min(640, height * 3 // 5), base_x + min(420, width // 2), base_y + min(710, height * 3 // 5 + 70)], "세 번째 선택지"),
    ]
    bounds = [monitor_rect.left, monitor_rect.top, monitor_rect.right, monitor_rect.bottom]
    clips = [{"device": device, "rect": bounds}]
    items = [{"id": key, "rect": rect, "text": text} for key, rect, text in item_specs]
    item_rects = [rect for _key, rect, _text in item_specs]

    strategies = ["mss", "pillow_imagegrab", "gdi_bitblt"]

    def capture(strategy):
        try:
            image = manager._capture_with_strategy(strategy, region)
            return image.convert("RGB")
        except Exception as exc:
            return "ERROR: %s: %s" % (type(exc).__name__, exc)

    def mask_for(rects):
        mask = np.zeros((height, width), dtype=bool)
        for rect in rects:
            left = max(0, rect[0] - monitor_rect.left)
            top = max(0, rect[1] - monitor_rect.top)
            right = min(width, rect[2] - monitor_rect.left)
            bottom = min(height, rect[3] - monitor_rect.top)
            mask[top:bottom, left:right] = True
        return mask

    inside_mask = mask_for(item_rects)

    def diff(before_image, after_image):
        if isinstance(before_image, str) or isinstance(after_image, str):
            return None
        before = np.asarray(before_image, dtype=np.int16)
        after = np.asarray(after_image, dtype=np.int16)
        changed = np.max(np.abs(after - before), axis=2) > 16
        return {
            "inside_changed": int(changed[inside_mask].sum()),
            "inside_total": int(inside_mask.sum()),
            "outside_changed": int(changed[~inside_mask].sum()),
        }

    baseline = {strategy: capture(strategy) for strategy in strategies}
    for strategy, image in baseline.items():
        print("baseline", strategy, "ok" if not isinstance(image, str) else image)

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetForegroundWindow.restype = wintypes.HWND
    foreground_before = int(user32.GetForegroundWindow() or 0)
    print("foreground before:", foreground_before)

    acks = []
    failures = []
    client = Overlay2Client()
    client.acknowledged.connect(lambda message: acks.append(message))
    client.failed.connect(lambda message: failures.append(message))

    def pump_until(predicate, timeout=12.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            app.processEvents()
            if predicate():
                return True
            time.sleep(0.02)
        app.processEvents()
        return bool(predicate())

    def wait_for_ack(for_type, for_seq=None, timeout=12.0):
        index = len(acks)
        def found():
            for message in acks[index:]:
                if message.get("forType") == for_type and (for_seq is None or message.get("forSeq") == for_seq):
                    return True
            return False
        return pump_until(found, timeout)

    if not client.start(exclude_from_capture=True):
        print("client.start failed")
        return 1
    connected = pump_until(lambda: client.is_connected, 15.0)
    print("connected:", connected, "failures:", failures)
    if not connected:
        client.stop()
        return 1
    wait_for_ack("configure")
    print("configure acks so far:", [m.get("status") for m in acks if m.get("forType") == "configure"])

    seq = client.frame(bounds, clips, items)
    frame_acked = wait_for_ack("frame", seq, 12.0)
    print("frame seq:", seq, "acked:", frame_acked)
    for _ in range(20):
        app.processEvents()
        time.sleep(0.01)

    def find_overlay_hwnds():
        for message in reversed(acks):
            if message.get("forType") == "ping":
                status = message.get("status") or {}
                windows = (status.get("capture_exclusion") or {}).get("windows") or []
                if windows:
                    return [entry["hwnd"] for entry in windows]
        return []

    if not find_overlay_hwnds():
        client.ping("probe-hwnd")
        pump_until(lambda: bool(find_overlay_hwnds()), 5.0)
    overlay_hwnds = find_overlay_hwnds()
    print("overlay windows from ping ack:", overlay_hwnds)
    get_long = user32.GetWindowLongPtrW
    get_long.argtypes = [wintypes.HWND, ctypes.c_int]
    get_long.restype = ctypes.c_longlong
    for hwnd in overlay_hwnds:
        style = int(get_long(wintypes.HWND(hwnd), -20))
        print(
            "hwnd", hwnd, "exstyle", hex(style),
            "NOACTIVATE", bool(style & 0x08000000),
            "TRANSPARENT", bool(style & 0x20),
            "LAYERED", bool(style & 0x80000),
        )

    class POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]
    user32.WindowFromPoint.argtypes = [POINT]
    user32.WindowFromPoint.restype = wintypes.HWND
    child_pid = client.expected_pid
    for key, rect, _text in item_specs:
        point = POINT((rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2)
        hit = int(user32.WindowFromPoint(point) or 0)
        hit_pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(wintypes.HWND(hit), ctypes.byref(hit_pid))
        print("hit test", key, "hwnd", hit, "pid", hit_pid.value, "is_overlay", hit in overlay_hwnds)

    foreground_after = int(user32.GetForegroundWindow() or 0)
    print("foreground after:", foreground_after, "unchanged:", foreground_after == foreground_before)

    print("\n-- capture exclusion ON (configured already) --")
    for strategy in strategies:
        after = capture(strategy)
        stats = diff(baseline[strategy], after)
        print("ON", strategy, stats)

    seq = client.configure(False)
    wait_for_ack("configure", seq)
    print("\n-- capture exclusion OFF --")
    for strategy in strategies:
        after = capture(strategy)
        print("OFF", strategy, diff(baseline[strategy], after))

    seq = client.hide_for_capture("probe-1")
    wait_for_ack("hide_for_capture", seq)
    print("\n-- hide_for_capture (exclude OFF) --")
    for strategy in strategies:
        after = capture(strategy)
        print("HIDDEN", strategy, diff(baseline[strategy], after))

    seq = client.resume_after_capture("probe-1")
    wait_for_ack("resume_after_capture", seq)
    print("\n-- resumed --")
    for strategy in strategies:
        after = capture(strategy)
        print("RESUMED", strategy, diff(baseline[strategy], after))

    seq = client.configure(True)
    wait_for_ack("configure", seq)
    print("\n-- capture exclusion back ON --")
    for strategy in strategies:
        after = capture(strategy)
        print("ON-again", strategy, diff(baseline[strategy], after))

    seq = client.ping("probe")
    if seq is not None:
        wait_for_ack("ping", seq)
    print("last ping ack status:", acks[-1].get("status") if acks else None)
    print("all failures:", failures)
    client.stop()
    pump_until(lambda: not client.is_connected, 2.0)
    print("client stopped; failures after stop:", failures)

    # ---- Automatic ScreenCaptureCoordinator verification path ----
    from mekicopy_screen_capture import CaptureMode, ScreenCaptureCoordinator

    auto_client = Overlay2Client()
    auto_acks = []
    auto_failures = []
    auto_client.acknowledged.connect(auto_acks.append)
    auto_client.failed.connect(auto_failures.append)
    if not auto_client.start(True):
        print("auto client start failed")
        return 1
    if not pump_until(lambda: auto_client.is_connected, 15.0):
        print("auto client did not connect:", auto_failures)
        auto_client.stop()
        return 1

    def await_auto_ack(for_type, for_seq=None, timeout=10.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            app.processEvents()
            for item in auto_acks:
                if item.get("forType") == for_type and (for_seq is None or item.get("forSeq") == for_seq):
                    return item
            time.sleep(0.01)
        app.processEvents()
        return None

    await_auto_ack("configure")
    seq = auto_client.frame(bounds, clips, [])
    await_auto_ack("frame", seq)
    fresh_pre = manager.capture_region(region)
    print("auto baseline captured:", fresh_pre.image is not None, "strategy:", fresh_pre.strategy)

    verification_events = []
    auto_coord = ScreenCaptureCoordinator(auto_client, manager, timeout_ms=2000)
    auto_coord.verificationFinished.connect(lambda mode, key: verification_events.append((mode, key)))
    auto_coord.stopped.connect(lambda reason: verification_events.append(("stopped", reason)))
    auto_permits = []
    auto_finished = []
    auto_coord.capturePermitted.connect(auto_permits.append)
    auto_coord.captureFinished.connect(lambda rid, result: auto_finished.append(rid))
    started = auto_coord.begin_verification(
        exclude_from_capture=True,
        generation=auto_client.generation,
        display_signature=(("probe", device),),
        bounds=monitor_rect,
        clips=[(device, monitor_rect)],
    )
    pump_until(lambda: bool(verification_events), 15.0)
    print("auto verification events:", [(str(mode), bool(key)) for mode, key in verification_events])
    if not verification_events or verification_events[-1][0] != CaptureMode.EXCLUDED:
        print("FAIL: ON automatic verification did not conclude EXCLUDED")
        auto_client.stop()
        return 1
    print("ON automatic mode: EXCLUDED; key:", auto_coord.verification_key)

    seq = auto_client.frame(bounds, clips, items)
    auto_ack = await_auto_ack("frame", seq)
    print("translated frame acked:", bool(auto_ack))
    if not auto_coord.begin_capture("auto-on-capture"):
        print("FAIL: EXCLUDED capture was not permitted")
        auto_client.stop()
        return 1
    pump_until(lambda: bool(auto_permits), 2.0)
    auto_result = manager.capture_region(region)
    auto_coord.complete_capture("auto-on-capture", auto_result)
    print("EXCLUDED auto capture diff:", diff(fresh_pre.image, auto_result.image))
    print("EXCLUDED capture finished:", "auto-on-capture" in auto_finished)
    auto_coord.reset()
    seq = auto_client.configure(False)
    await_auto_ack("configure", seq)
    print("configured overlay exclusion OFF for the manual OFF coordinator path")

    off_events = []
    off_permits = []
    off_finished = []
    off_coord = ScreenCaptureCoordinator(auto_client, manager, timeout_ms=2000)
    off_coord.verificationFinished.connect(lambda mode, key: off_events.append(mode))
    off_coord.capturePermitted.connect(off_permits.append)
    off_coord.captureFinished.connect(lambda rid, result: off_finished.append(rid))
    off_coord.begin_verification(
        exclude_from_capture=False,
        generation=auto_client.generation,
        display_signature=(("probe", device),),
        bounds=monitor_rect,
        clips=[(device, monitor_rect)],
    )
    print("OFF automatic verification mode:", off_events)
    if not off_events or off_events[-1] != CaptureMode.HIDE_BEFORE_CAPTURE:
        print("FAIL: OFF did not select HIDE_BEFORE_CAPTURE")
        auto_client.stop()
        return 1
    if not off_coord.begin_capture("auto-off-capture"):
        print("FAIL: OFF capture could not begin")
        auto_client.stop()
        return 1
    pump_until(lambda: bool(off_permits), 5.0)
    if not off_permits:
        print("FAIL: OFF hide ack did not permit capture")
        auto_client.stop()
        return 1
    hidden_capture = manager.capture_region(region)
    print("HIDE path capture diff vs baseline:", diff(fresh_pre.image, hidden_capture.image))
    off_coord.complete_capture("auto-off-capture", hidden_capture)
    pump_until(lambda: bool(off_finished), 5.0)
    print("HIDE path capture finished:", "auto-off-capture" in off_finished)
    shown_again = manager.capture_region(region)
    print("after resume capture diff (overlay should be visible again):", diff(fresh_pre.image, shown_again.image))

    print("auto failures:", auto_failures)
    auto_client.stop()
    pump_until(lambda: not auto_client.is_connected, 2.0)
    print("automatic coordinator check complete")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
