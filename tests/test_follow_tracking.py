"""多窗口按钮跟随回归：每个受支持平台窗口各自一个按钮，随宿主移动/隐藏/销毁，且不抢焦点。"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import runpy
import sys
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent


@unittest.skipUnless(sys.platform == "win32", "Windows window tracking only")
class FollowTrackingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        try:
            ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        except Exception:
            pass
        cls._data_tmp = tempfile.TemporaryDirectory(prefix="pn-follow-data-")
        cls._old_data = os.environ.get("CROSS_PLAN_NOTE_DATA")
        os.environ["CROSS_PLAN_NOTE_DATA"] = cls._data_tmp.name
        cls.button_mod = runpy.run_path(str(ROOT / "plannote" / "button.pyw"))

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._old_data is None:
            os.environ.pop("CROSS_PLAN_NOTE_DATA", None)
        else:
            os.environ["CROSS_PLAN_NOTE_DATA"] = cls._old_data
        cls._data_tmp.cleanup()

    def setUp(self) -> None:
        import win32con
        import win32gui

        self.wg = win32gui
        self.wc = win32con
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self._destroy_root)
        self.targets: dict[int, tk.Toplevel] = {}
        for i, (x, y) in enumerate(((120, 120), (700, 260)), start=1):
            top = tk.Toplevel(self.root)
            top.geometry(f"1200x760+{x}+{y}")
            top.update()
            hwnd = win32gui.GetAncestor(top.winfo_id(), win32con.GA_ROOT)
            self.targets[hwnd] = top
        self.hwnds = set(self.targets)
        self._detect_patch = mock.patch.dict(
            self.button_mod["detect_window_platform"].__globals__,
            {"detect_window_platform": lambda h: "codex" if h in self.hwnds else None},
        )
        self._detect_patch.start()
        self.addCleanup(self._detect_patch.stop)
        self.button = self.button_mod["FloatingButton"](self.root)

    def _destroy_root(self) -> None:
        try:
            self.button.shutdown()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass

    def _pump_until(self, predicate, timeout: float = 1.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.root.update()
            if predicate():
                return True
            time.sleep(0.004)
        self.root.update()
        return bool(predicate())

    def _expected_pos(self, target_hwnd: int):
        rect = self.button._target_rect(target_hwnd)
        dpi = self.button._user32.GetDpiForWindow(wintypes.HWND(target_hwnd)) or 96
        return self.button_mod["compute_button_rect"](rect, dpi=dpi)

    def _native_rect(self, hwnd: int):
        left, top, right, bottom = self.wg.GetWindowRect(hwnd)
        return (left, top, right - left, bottom - top)

    def test_each_target_window_gets_its_own_button_and_follows_independently(self) -> None:
        button = self.button
        wg = self.wg
        self.assertTrue(self._pump_until(lambda: set(button.entries) == self.hwnds))
        first, second = sorted(self.hwnds)
        e1, e2 = button.entries[first], button.entries[second]
        self.assertIsNot(e1.hwnd, e2.hwnd)
        self.assertTrue(self._pump_until(lambda: wg.IsWindowVisible(e1.hwnd) and wg.IsWindowVisible(e2.hwnd)))
        self.assertTrue(self._pump_until(
            lambda: e1.position == self._expected_pos(first) and e2.position == self._expected_pos(second)
        ))
        self.assertEqual(self._native_rect(e1.hwnd), e1.position)
        self.assertEqual(self._native_rect(e2.hwnd), e2.position)
        # Native-like occlusion: each button sits directly above its own host, not topmost over everything.
        for target, entry in ((first, e1), (second, e2)):
            self.assertEqual(wg.GetWindowLong(entry.hwnd, self.wc.GWL_EXSTYLE) & self.wc.WS_EX_TOPMOST, 0)
            self.assertEqual(wg.GetWindow(target, self.wc.GW_HWNDPREV), entry.hwnd)

        # Moving one window only moves its own button.
        other_pos = e2.position
        wg.SetWindowPos(
            first, 0, 320, 210, 0, 0,
            self.wc.SWP_NOSIZE | self.wc.SWP_NOZORDER | self.wc.SWP_NOACTIVATE,
        )
        moved = self._expected_pos(first)
        self.assertTrue(self._pump_until(lambda: e1.position == moved))
        self.assertEqual(e2.position, other_pos)
        self.assertEqual(self._native_rect(e1.hwnd), moved)

        # Raising a host (as Windows does on activation) must leave its button directly above it.
        wg.SetWindowPos(first, self.wc.HWND_TOP, 0, 0, 0, 0,
                        self.wc.SWP_NOMOVE | self.wc.SWP_NOSIZE | self.wc.SWP_NOACTIVATE)
        button._on_win_event(0x0003, first, 0, 0)
        self.assertTrue(self._pump_until(lambda: wg.GetWindow(first, self.wc.GW_HWNDPREV) == e1.hwnd))

        # Shrinking one host hides only that button; the other stays visible.
        wg.SetWindowPos(
            second, 0, 0, 0, 300, 300,
            self.wc.SWP_NOMOVE | self.wc.SWP_NOZORDER | self.wc.SWP_NOACTIVATE,
        )
        self.assertTrue(self._pump_until(lambda: e2.position is None and not wg.IsWindowVisible(e2.hwnd)))
        self.assertTrue(wg.IsWindowVisible(e1.hwnd))

        # Closing one host removes only its button.
        self.targets[first].destroy()
        self.assertTrue(self._pump_until(lambda: first not in button.entries and second in button.entries))
        self.assertFalse(wg.IsWindow(e1.hwnd))
        self.assertTrue(wg.IsWindow(e2.hwnd))

    def test_hidden_button_already_above_host_becomes_visible_again(self) -> None:
        entry = next(iter(self.button.entries.values()))
        self.assertTrue(self._pump_until(
            lambda: self.wg.GetWindow(entry.target_hwnd, self.wc.GW_HWNDPREV) == entry.hwnd
            and self.wg.IsWindowVisible(entry.hwnd)))
        self.button._hide_entry(entry)
        self.assertFalse(self.wg.IsWindowVisible(entry.hwnd))
        self.assertEqual(self.wg.GetWindow(entry.target_hwnd, self.wc.GW_HWNDPREV), entry.hwnd)
        self.button._follow_entry(entry)
        self.assertTrue(self.wg.IsWindowVisible(entry.hwnd))

    def test_foreground_callback_defers_tk_work_until_poll(self) -> None:
        button = self.button
        with mock.patch.object(button, "_reconcile", wraps=button._reconcile) as reconcile:
            for hwnd in list(self.targets) * 10:
                button._hook_cb(None, 3, hwnd, 0, 0, 0, 0)
            reconcile.assert_not_called()
            self.assertTrue(self._pump_until(lambda: reconcile.called))
            self.assertEqual(set(button.entries), self.hwnds)

    def test_click_on_each_button_resolves_its_own_host(self) -> None:
        button = self.button
        self.assertTrue(self._pump_until(lambda: set(button.entries) == self.hwnds))
        first, second = sorted(self.hwnds)
        calls: list[tuple[int, str]] = []
        done = __import__("threading").Event()

        def fake_resolve(target_hwnd: int, platform: str) -> None:
            calls.append((target_hwnd, platform))
            if len(calls) >= 2:
                done.set()

        with (
            mock.patch.object(self.wg, "SetForegroundWindow"),
            mock.patch.object(button, "_resolve_click", side_effect=fake_resolve),
        ):
            button.entries[first].button.invoke()
            self.assertTrue(self._pump_until(lambda: button.entries[first].busy))
            # One busy button must not block clicking the other window's button.
            button.entries[second].button.invoke()
            self.assertTrue(self._pump_until(done.is_set, timeout=2.0))
        self.assertEqual({call[0] for call in calls}, {first, second})
        self.assertTrue(all(call[1] == "codex" for call in calls))

    def test_shutdown_removes_hooks_and_all_buttons(self) -> None:
        self.assertTrue(self._pump_until(lambda: set(self.button.entries) == self.hwnds))
        handles = [entry.hwnd for entry in self.button.entries.values()]
        self.button.shutdown()
        self.assertEqual(self.button.entries, {})
        self.assertEqual(self.button._hook_handles, [])
        self.assertEqual(self.button._pid_hooks, {})
        for hwnd in handles:
            self.assertFalse(self.wg.IsWindow(hwnd))


if __name__ == "__main__":
    unittest.main()
