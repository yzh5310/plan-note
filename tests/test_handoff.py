import os
from pathlib import Path
import runpy
import socket
import subprocess
import sys
import tempfile
import time
import tkinter as tk
import unittest
from types import SimpleNamespace
from unittest import mock


from plannote import handoff, ipc, models, paths
from plannote.store import Store
from plannote.window_manager import WindowManager

ROOT = Path(__file__).resolve().parents[1]
WINDOW = runpy.run_path(str(ROOT / "plannote/window.pyw"))
BUTTON = runpy.run_path(str(ROOT / "plannote/button.pyw"))


class HandoffTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(mock.patch.object(paths, "DATA", Path(temp.name)))
        self.enterContext(mock.patch.object(paths, "DB", Path(temp.name) / "notes.sqlite"))
        self.store = Store()
        self.a, self.b = [
            self.store.create_task(self.store.create_project(p), "同名", purpose=p)
            for p in ("匿名甲🧪", "匿名乙")
        ]
        self.session = models.SessionRef("codex", "a", "甲")
        self.other = models.SessionRef("multica", "a2", "甲二")
        self.store.bind_session(self.a, self.session)
        self.store.bind_session(self.a, self.other)

    def manager(self):
        root = tk.Tk()
        root.withdraw()
        manager = WindowManager(root, self.store, WINDOW["PlanNoteWindow"])
        def clean():
            for view in manager.pages.values():
                view.close()
            root.destroy()
        self.addCleanup(clean)
        return manager

    def test_snapshot_provenance_rollback_and_privacy(self):
        record = self.store.record_change(
            self.a, models.Change("next", "", "下一步", None, "私聊全文", "01"),
            platform="codex", session_key="a", source_link="https://example.invalid/private",
        )
        snap = lambda: handoff.snapshot(self.store, self.a)
        self.assertIn("未经检查 · Codex 桌面端 #", snap())
        self.assertNotIn("私聊全文", snap())
        self.assertNotIn("https", snap())
        self.assertNotIn("匿名乙", snap())
        self.store.confirm_change(record)
        self.assertIn("下一步〔已确认", snap())
        self.store.correct_change(record, "新值\0🧪\n" + "长" * 1000)
        self.assertIn("下一步〔已修正", snap())
        self.assertIn("新值〔空字符〕🧪", snap())
        self.assertIn("已节选", snap())
        self.assertLessEqual(len(snap()), 2000)
        self.store.withdraw_change(record)
        self.assertIn("下一步〔手动填写 · 初始值〕\n待补充", snap())
        self.store.record_manual_change(self.a, "plan", "token=sample-secret\nD:\\匿名 路径\\任务\n好")
        self.assertNotIn("sample-secret", snap())
        self.assertNotIn("匿名 路径", snap())
        self.assertIn("已隐藏疑似私密内容", snap())

    def test_window_routes_and_frozen_drag(self):
        m = self.manager()
        m.route_session(self.session)
        first = m.active
        self.assertEqual(first.current_task_id, self.a)
        m.route_session(self.other)
        self.assertIs(first, m.active)
        self.assertIn("Multica", first.session_bar_label.cget("text"))
        panel = first.drag_panel
        original = panel.editor.get("1.0", "end-1c")
        event = SimpleNamespace(x_root=10, y_root=20)
        motion = SimpleNamespace(x_root=100, y_root=80)
        panel._press(event)
        def drop(text, closing):
            self.assertFalse(closing())
            self.assertEqual(text, original)
            self.store.record_manual_change(self.a, "next", "后台更新")
            m.dispatch({"task_id": self.b, "focus": False})
            self.assertIs(m.active, first)
            self.assertNotIn("后台更新", text)
            return "请核对"
        with mock.patch.object(handoff, "drag_text", side_effect=drop) as source:
            panel._motion(event)
            source.assert_not_called()
            panel._motion(motion)
            source.assert_called_once()
        self.assertEqual(m.active.current_task_id, self.b)
        self.assertEqual(first.root.state(), "withdrawn")
        m.dispatch({"action": "clear_session", "focus": False})
        self.assertIsNone(m.active.current_task_id)
        self.assertFalse(m.active.drag_panel.winfo_manager())
        m.active._refresh_all()
        self.assertIsNone(m.active.current_task_id)
        m.route_session(models.SessionRef("multica", "unbound", "测试"))
        blank = m.active
        blank.task_combo.current(0)
        blank._on_task_selected(None)
        self.assertIsNone(blank.current_task_id)
        with mock.patch.object(blank, "_establish_session_baseline", return_value=("0", None)):
            blank._bind_selection()
        self.assertIs(m.active, first)
        self.assertEqual(self.store.get_session("multica", "unbound")["task_id"], self.a)
        # The old preview is invalidated when the stored payload changes.
        panel._press(event)
        with mock.patch.object(handoff, "drag_text") as source:
            panel._motion(motion)
            source.assert_not_called()
        self.assertIn("后台更新", panel.editor.get("1.0", "end"))
        panel._press(event)
        def close_source(text, closing):
            m.close_view(first)
            self.assertTrue(closing())
            return "已取消"
        with mock.patch.object(handoff, "drag_text", side_effect=close_source):
            panel._motion(motion)
        self.assertNotIn(first, m.pages.values())



class PreviewEntryTests(unittest.TestCase):
    def test_ole_control_and_feedback_in_ui_apartment(self):
        subprocess.run([sys.executable, str(ROOT / "tests/ole_control_probe.py")],
                       cwd=ROOT, check=True, timeout=8)

    def test_unresponsive_owner_times_out_without_second_window(self):
        from plannote.daemon import _acquire_mutex
        with tempfile.TemporaryDirectory() as temp, mock.patch.dict(os.environ, LOCALAPPDATA=temp):
            data = Path(temp) / "CrossPlanNote-HandoffPreview"
            with mock.patch.object(paths, "DATA", data):
                owner = _acquire_mutex(ipc.mutex_name())
            self.addCleanup(owner.Close)
            result = subprocess.run([sys.executable, "preview.py", "window"], cwd=ROOT,
                                    capture_output=True, timeout=8)
            self.assertEqual(result.returncode, 2)
            self.assertFalse(data.exists())

    def test_concurrent_normal_entries_restart_stop_and_port_collision(self):
        with tempfile.TemporaryDirectory() as temp, mock.patch.dict(os.environ, LOCALAPPDATA=temp):
            data = Path(temp) / "CrossPlanNote-HandoffPreview"
            # Avoid interacting with a real preview. A foreign listener is a failure to start.
            with socket.socket() as guard:
                guard.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                try:
                    guard.bind(("127.0.0.1", 48781))
                except OSError:
                    self.skipTest("预览端口已在使用")
                failed = subprocess.run([sys.executable, "preview.py", "window"], cwd=ROOT,
                                        capture_output=True, timeout=6)
                self.assertEqual(failed.returncode, 2)
                self.assertFalse(data.exists())
            with mock.patch.object(paths, "DATA", data), mock.patch.object(paths, "PORT", 48781):
                launch = [sys.executable, str(ROOT / "preview.py")]
                owners = []
                def start(*args):
                    p = subprocess.Popen(launch + list(args), cwd=ROOT)
                    owners.append(p)
                    return p
                def check(payload):
                    answer = ipc.request(payload, timeout=1.5)
                    self.assertTrue(answer.get("ok"), answer)
                    return answer
                try:
                    first, second = start("sample"), start("sample")
                    deadline = time.monotonic() + 10
                    while time.monotonic() < deadline and all(p.poll() is None for p in (first, second)):
                        time.sleep(.05)
                    self.assertEqual(sorted(str(p.poll()) for p in (first, second)), ["0", "None"])
                    self.assertEqual(start("window").wait(5), 0)
                    self.assertEqual(check({"action": "ping"})["windows"], 1)
                    a = check({"action": "ping"})["task_id"]
                    self.assertTrue(BUTTON["_send_ipc"](BUTTON["session_to_ipc_payload"](
                        models.SessionRef("multica", "sample-a2", "另一端")), port=48781, timeout=1))
                    self.assertEqual(check({"action": "ping"})["task_id"], a)
                    self.assertEqual(start("window", "--platform", "deepseek", "--key", "sample-b").wait(5), 0)
                    self.assertEqual(check({"action": "ping"})["windows"], 2)
                    self.assertNotEqual(check({"action": "ping"})["task_id"], a)
                    self.assertIsNone(check({"action": "clear_session", "focus": False})["task_id"])
                    self.assertEqual(start("stop").wait(5), 0)
                    for p in owners:
                        self.assertEqual(p.wait(5), 0)
                    self.assertFalse(BUTTON["_send_ipc"]({"action": "clear_session", "focus": False}, port=48781))
                    start("window", "--task-id", str(a))
                    deadline = time.monotonic() + 6
                    while time.monotonic() < deadline and not ipc.request({"action": "ping"}):
                        time.sleep(.05)
                    self.assertEqual(check({"action": "ping"})["task_id"], a)
                    self.assertIn("匿名方案甲", handoff.snapshot(Store(), a))
                    check({"action": "stop_preview"})
                finally:
                    for p in owners:
                        if p.poll() is None:
                            try:
                                p.wait(2)
                            except subprocess.TimeoutExpired:
                                p.terminate()
                                p.wait(3)
