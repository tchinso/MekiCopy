from __future__ import annotations

import contextlib
import unittest
from types import SimpleNamespace
from unittest import mock

import mekicopy_screen_target as target_module
from mekicopy_screen_regions import PixelRect
from mekicopy_screen_target import (
    TARGET_ACTIVE,
    TARGET_DISPLAY_CHANGED,
    TARGET_GONE,
    TARGET_MINIMIZED,
    TARGET_WAITING_FOREGROUND,
    MonitorGeometry,
    ScreenTarget,
    WindowSnapshot,
    enumerate_targets,
    geometry_signature,
    resolve_target,
)


def _monitor(index, left, top, width, height):
    return SimpleNamespace(
        index=index, left=left, top=top, width=width, height=height,
        right=left + width, bottom=top + height, is_virtual=False,
    )


class EnumerationTests(unittest.TestCase):
    def test_monitor_target_uses_matched_device_name(self):
        manager = SimpleNamespace(get_real_monitors=lambda: [_monitor(1, 0, 0, 1920, 1080)])
        monitor = MonitorGeometry("\\\\.\\DISPLAY2", PixelRect(0, 0, 1920, 1080))
        with mock.patch.object(target_module, "_enum_display_monitors_win32", return_value=(monitor,)), \
             mock.patch.object(target_module, "_enum_windows_win32", return_value=()):
            targets = enumerate_targets(manager)
        self.assertEqual(len(targets), 1)
        self.assertEqual(targets[0].kind, "monitor")
        self.assertEqual(targets[0].device, "\\\\.\\DISPLAY2")
        self.assertEqual(targets[0].key, "monitor:\\\\.\\DISPLAY2")
        self.assertIn("\\\\.\\DISPLAY2", targets[0].label)
        self.assertEqual(targets[0].geometry_hint, PixelRect(0, 0, 1920, 1080))

    def test_monitor_target_falls_back_to_geometry_key_when_device_missing(self):
        manager = SimpleNamespace(get_real_monitors=lambda: [_monitor(1, -1920, 0, 1920, 1080)])
        with mock.patch.object(target_module, "_enum_display_monitors_win32", return_value=()), \
             mock.patch.object(target_module, "_enum_windows_win32", return_value=()):
            targets = enumerate_targets(manager)
        self.assertIsNone(targets[0].device)
        self.assertEqual(targets[0].key, "monitor:rect:-1920,0,1920,1080")

    def test_window_targets_filter_own_process_overlay_title_and_empty_areas(self):
        snapshots = [
            WindowSnapshot(100, 7, "Visible app", PixelRect(0, 0, 800, 600)),
            WindowSnapshot(101, 7, "Visible app", PixelRect(0, 0, 800, 600)),
            WindowSnapshot(102, 7, "MekiOverlayer2", PixelRect(0, 0, 100, 100)),
            WindowSnapshot(103, 7, "MekiOverlayer", PixelRect(0, 0, 100, 100)),
            WindowSnapshot(104, 8, "Own app", PixelRect(0, 0, 100, 100)),
            WindowSnapshot(105, 7, "No area", PixelRect(0, 0, 0, 10)),
        ]
        targets = target_module._window_targets_from_snapshots(snapshots, own_pid=8)
        self.assertEqual(len(targets), 2)
        self.assertEqual({target.hwnd for target in targets}, {100, 101})
        self.assertEqual({target.pid for target in targets}, {7})
        self.assertTrue(all(target.kind == "window" for target in targets))
        self.assertEqual(len({target.key for target in targets}), 2)
        self.assertTrue(all(target.key.startswith("window:") for target in targets))


class ResolveTargetTests(unittest.TestCase):
    def setUp(self):
        self.monitors = (
            MonitorGeometry("D1", PixelRect(0, 0, 1920, 1080)),
            MonitorGeometry("D2", PixelRect(1920, 60, 3840, 1080)),
        )
        self.monitor_target = ScreenTarget(
            kind="monitor", key="monitor:D2", label="monitor", device="D2",
            geometry_hint=PixelRect(1920, 60, 3840, 1080),
        )
        self.window_target = ScreenTarget(
            kind="window", key="window:555:77", label="window", hwnd=555, pid=77,
        )
        self.window_patches = {
            "_is_window_win32": True,
            "_get_window_pid_win32": 77,
            "_is_window_visible_win32": True,
            "_is_window_minimized_win32": False,
            "_window_client_rect_win32": PixelRect(1500, 100, 2500, 500),
            "_foreground_belongs_to": True,
        }
        self.patch = mock.patch.object(
            target_module, "_enum_display_monitors_win32", return_value=self.monitors
        )
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def _resolve_window(self, **overrides):
        patches = dict(self.window_patches)
        patches.update(overrides)
        with contextlib.ExitStack() as stack:
            for name, value in patches.items():
                stack.enter_context(mock.patch.object(target_module, name, return_value=value))
            return resolve_target(self.window_target)

    def test_monitor_resolves_to_active_physical_rect(self):
        geometry = resolve_target(self.monitor_target)
        self.assertEqual(geometry.state, TARGET_ACTIVE)
        self.assertTrue(geometry.is_active)
        self.assertEqual(geometry.full_rect, PixelRect(1920, 60, 3840, 1080))
        self.assertEqual(geometry.visible_rect, geometry.full_rect)
        self.assertEqual(geometry.clips, (MonitorGeometry("D2", geometry.full_rect),))

    def test_monitor_removed_or_replaced_is_display_changed(self):
        with mock.patch.object(target_module, "_enum_display_monitors_win32", return_value=(self.monitors[0],)):
            self.assertEqual(resolve_target(self.monitor_target).state, TARGET_DISPLAY_CHANGED)
        changed = (MonitorGeometry("D1", self.monitors[0].rect), MonitorGeometry("D2", PixelRect(1920, 0, 3840, 1080)))
        with mock.patch.object(target_module, "_enum_display_monitors_win32", return_value=changed):
            geometry = resolve_target(self.monitor_target)
        self.assertEqual(geometry.state, TARGET_ACTIVE)
        self.assertEqual(geometry.visible_rect, PixelRect(1920, 0, 3840, 1080))

    def test_named_monitor_missing_is_not_replaced_by_same_rect_other_device(self):
        changed = (self.monitors[0], MonitorGeometry("OTHER", self.monitors[1].rect))
        with mock.patch.object(target_module, "_enum_display_monitors_win32", return_value=changed):
            self.assertEqual(resolve_target(self.monitor_target).state, TARGET_DISPLAY_CHANGED)

    def test_geometry_hint_matches_monitor_when_device_is_unknown(self):
        target = ScreenTarget(
            kind="monitor", key="monitor:rect:1920,60,1920,1020", label="monitor",
            device=None, geometry_hint=PixelRect(1920, 60, 3840, 1080),
        )
        geometry = resolve_target(target)
        self.assertEqual(geometry.state, TARGET_ACTIVE)
        self.assertEqual(geometry.visible_rect, PixelRect(1920, 60, 3840, 1080))

    def test_window_client_area_clips_across_two_monitors(self):
        geometry = self._resolve_window()
        self.assertEqual(geometry.state, TARGET_ACTIVE)
        self.assertEqual(geometry.full_rect, PixelRect(1500, 100, 2500, 500))
        self.assertEqual(
            geometry.clips,
            (
                MonitorGeometry("D1", PixelRect(1500, 100, 1920, 500)),
                MonitorGeometry("D2", PixelRect(1920, 100, 2500, 500)),
            ),
        )
        self.assertEqual(geometry.visible_rect, PixelRect(1500, 100, 2500, 500))
        self.assertEqual(len(geometry.monitors), 2)

    def test_window_partly_offscreen_and_negative_origin_monitor(self):
        monitors = (
            MonitorGeometry("LEFT", PixelRect(-1920, 0, 0, 1080)),
            MonitorGeometry("RIGHT", PixelRect(0, 0, 1920, 1080)),
        )
        with mock.patch.object(target_module, "_enum_display_monitors_win32", return_value=monitors):
            geometry = self._resolve_window(_window_client_rect_win32=PixelRect(-2100, 100, 200, 600))
        self.assertEqual(geometry.state, TARGET_ACTIVE)
        self.assertEqual(geometry.full_rect, PixelRect(-2100, 100, 200, 600))
        self.assertEqual(geometry.clips, (MonitorGeometry("LEFT", PixelRect(-1920, 100, 0, 600)), MonitorGeometry("RIGHT", PixelRect(0, 100, 200, 600))))
        self.assertEqual(geometry.visible_rect, PixelRect(-1920, 100, 200, 600))

    def test_window_states_are_reported_without_losing_identity(self):
        cases = {
            TARGET_GONE: ({"_is_window_win32": False}, TARGET_GONE),
            "pid changed": ({"_get_window_pid_win32": 999}, TARGET_GONE),
            "hidden": ({"_is_window_visible_win32": False}, TARGET_GONE),
            "minimized": ({"_is_window_minimized_win32": True}, TARGET_MINIMIZED),
            "zero client": ({"_window_client_rect_win32": None}, TARGET_MINIMIZED),
            "offscreen": ({"_window_client_rect_win32": PixelRect(9000, 9000, 9100, 9100)}, TARGET_DISPLAY_CHANGED),
            "not foreground": ({"_foreground_belongs_to": False}, TARGET_WAITING_FOREGROUND),
        }
        for name, (overrides, expected_state) in cases.items():
            with self.subTest(name=name):
                geometry = self._resolve_window(**overrides)
                self.assertEqual(geometry.state, expected_state)
                self.assertEqual(geometry.target, self.window_target)
                if expected_state == TARGET_WAITING_FOREGROUND:
                    self.assertEqual(geometry.full_rect, PixelRect(1500, 100, 2500, 500))
                    self.assertTrue(geometry.message)
                if expected_state == TARGET_GONE:
                    self.assertIsNone(geometry.visible_rect)

    def test_geometry_signature_changes_with_state_or_rect(self):
        active = self._resolve_window()
        waiting = self._resolve_window(_foreground_belongs_to=False)
        moved = self._resolve_window(_window_client_rect_win32=PixelRect(1400, 100, 2400, 500))
        self.assertNotEqual(geometry_signature(active), geometry_signature(waiting))
        self.assertNotEqual(geometry_signature(active), geometry_signature(moved))
        self.assertEqual(geometry_signature(active), geometry_signature(self._resolve_window()))


if __name__ == "__main__":
    unittest.main()
