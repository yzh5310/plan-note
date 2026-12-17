"""端到端集成测试（使用模拟整理接口与隔离临时数据目录，不触碰真实桌面/API/旧正式目录）。"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import tkinter as tk
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from plannote import daemon, extract, models, paths, store as store_mod  # noqa: E402


def _load_pyw(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class IntegrationEndToEndTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.data_dir = self.tmp_dir / "data"
        self.db_path = self.data_dir / "notes.sqlite"
        self.status_path = self.data_dir / "daemon_status.json"
        self.config_path = self.tmp_dir / "config.toml"
        self.config_path.write_text(
            '[deepseek]\napi_key = "sk-test-secret-key-999999"\n'
            'base_url = "https://example.invalid"\nmodel = "deepseek-chat"\n\n'
            "[daemon]\npoll_seconds = 15\n",
            encoding="utf-8",
        )
        self._patches = [
            mock.patch.object(paths, "DATA", self.data_dir),
            mock.patch.object(paths, "DB", self.db_path),
            mock.patch.object(paths, "CONFIG", self.config_path),
        ]
        for p in self._patches:
            p.start()
        self.store = store_mod.Store()

    def tearDown(self) -> None:
        self.store.close()
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def test_cross_platform_isolation_baseline_auto_record_review_and_restart(self) -> None:
        """覆盖验收标准 1、3、4、5、6：项目任务隔离、跨平台汇聚、基线不回溯、先记后查撤回与重启保留。"""
        proj_id = self.store.create_project("跨平台方案便签")
        task_a = self.store.create_task(proj_id, "任务A-主流程", purpose="打通四平台记录")
        task_b = self.store.create_task(proj_id, "任务B-独立任务", purpose="独立验证不混记")

        # 同项目双任务隔离；单任务A同时关联 codex 与 antigravity
        self.store.bind_session(
            task_a,
            models.SessionRef(
                platform="codex",
                key="thr_aaa",
                label="Codex 会话",
                link="codex://threads/thr_aaa",
            ),
        )
        self.store.bind_session(
            task_a,
            models.SessionRef(
                platform="antigravity",
                key="ag-111",
                label="AG 会话",
                link=None,
                link_note="Antigravity 暂不支持直链；会话 ID：ag-111",
            ),
        )
        self.store.bind_session(
            task_b,
            models.SessionRef(
                platform="multica",
                key="DEMO-99",
                label="Multica 任务",
                link="https://multica.ai/issues/DEMO-99",
            ),
        )

        # 模拟各平台会话历史与后续新增消息
        session_turns: dict[tuple[str, str], list[models.Turn]] = {
            ("codex", "thr_aaa"): [
                models.Turn("codex", "thr_aaa", "t0", "2026-11-23T10:00:00Z", "user", "历史旧消息：决定用方案零"),
            ],
            ("antigravity", "ag-111"): [],
            ("multica", "DEMO-99"): [],
        }

        def fake_fetch(platform: str, session_key: str, cursor: str | None):
            all_turns = session_turns.get((platform, session_key), [])
            if cursor is None:
                return [], str(len(all_turns))
            idx = int(cursor)
            return all_turns[idx:], str(len(all_turns))

        extract_calls: list[list[models.Turn]] = []

        def fake_transport(payload: dict) -> str:
            user_msg = payload["messages"][1]["content"]
            if "决定改用 SQLite 方案一" in user_msg:
                return json.dumps(
                    {
                        "changes": [
                            {
                                "field": "plan",
                                "after": "改用 SQLite 方案一",
                                "reason": "因为需要本地持久化",
                                "reason_quote": "因为需要本地持久化",
                                "reason_turn_id": "t1",
                                "quote": "决定改用 SQLite 方案一",
                                "turn_id": "t1",
                            }
                        ]
                    },
                    ensure_ascii=False,
                )
            if "下一步先做桌面清单" in user_msg:
                return json.dumps(
                    {
                        "changes": [
                            {
                                "field": "next",
                                "after": "先做桌面清单",
                                "reason": None,
                                "reason_quote": None,
                                "reason_turn_id": None,
                                "quote": "下一步先做桌面清单",
                                "turn_id": "t2",
                            }
                        ]
                    },
                    ensure_ascii=False,
                )
            return '{"changes": []}'

        def spy_extract(current_state, turns, **kwargs):
            extract_calls.append(list(turns))
            return extract.extract_changes(current_state, turns, **kwargs)

        # 第 1 轮：仅建立基线，不调用整理接口，也不把历史旧消息 t0 当成新增
        s1 = daemon.poll_once(
            self.store,
            fetch_fn=fake_fetch,
            extract_fn=spy_extract,
            config_path=self.config_path,
            transport=fake_transport,
            status_path=self.status_path,
        )
        self.assertEqual(s1["baseline_established"], 3)
        self.assertEqual(s1["changes_recorded"], 0)
        self.assertEqual(len(extract_calls), 0)
        self.assertEqual(self.store.list_changes(task_a), [])

        # 第 2 轮：无新消息，不调用整理接口
        s2 = daemon.poll_once(
            self.store,
            fetch_fn=fake_fetch,
            extract_fn=spy_extract,
            config_path=self.config_path,
            transport=fake_transport,
            status_path=self.status_path,
        )
        self.assertEqual(s2["changes_recorded"], 0)
        self.assertEqual(len(extract_calls), 0)

        # 第 3 轮：codex 新增 t1（带原因），antigravity 新增 t2（无原因），未关联会话不被轮询
        session_turns[("codex", "thr_aaa")].append(
            models.Turn("codex", "thr_aaa", "t1", "2026-11-23T10:05:00Z", "user", "因为需要本地持久化，决定改用 SQLite 方案一")
        )
        session_turns[("antigravity", "ag-111")].append(
            models.Turn("antigravity", "ag-111", "t2", "2026-11-23T10:06:00Z", "user", "下一步先做桌面清单")
        )
        session_turns[("deepseek", "unbound-999")] = [
            models.Turn("deepseek", "unbound-999", "u1", "2026-11-23T10:07:00Z", "user", "未关联会话不应被收录")
        ]

        s3 = daemon.poll_once(
            self.store,
            fetch_fn=fake_fetch,
            extract_fn=spy_extract,
            config_path=self.config_path,
            transport=fake_transport,
            status_path=self.status_path,
        )
        self.assertEqual(s3["changes_recorded"], 2)
        self.assertEqual(len(extract_calls), 2)

        # 核对任务A汇聚了两平台记录，且均标为“未经检查”；任务B不受影响
        changes_a = self.store.list_changes(task_a)
        self.assertEqual(len(changes_a), 2)
        self.assertTrue(all(c["review_state"] == "未经检查" for c in changes_a))
        by_plat = {c["platform"]: c for c in changes_a}
        self.assertEqual(set(by_plat), {"codex", "antigravity"})
        self.assertEqual(by_plat["codex"]["source_link"], "codex://threads/thr_aaa")
        self.assertIsNone(by_plat["antigravity"]["source_link"])
        self.assertIn("ag-111", by_plat["antigravity"]["source_link_note"])
        self.assertIsNone(by_plat["antigravity"]["reason"])

        task_a_after = self.store.get_task(task_a)
        self.assertEqual(task_a_after["plan"], "改用 SQLite 方案一")
        self.assertEqual(task_a_after["next"], "先做桌面清单")
        self.assertEqual(self.store.list_changes(task_b), [])

        # 确认 codex 记录，撤回 antigravity 记录 -> 当前 next 回退为空
        self.store.confirm_change(by_plat["codex"]["id"], "核实无误")
        self.store.withdraw_change(by_plat["antigravity"]["id"], "误记撤回")

        # 模拟重启（重新打开 Store）：数据完整保留
        reopened = store_mod.Store()
        try:
            persisted_a = reopened.get_task(task_a)
            self.assertEqual(persisted_a["purpose"], "打通四平台记录")
            self.assertEqual(persisted_a["plan"], "改用 SQLite 方案一")
            self.assertEqual(persisted_a["next"], "")
            persisted_by_plat = {c["platform"]: c for c in reopened.list_changes(task_a)}
            self.assertEqual(persisted_by_plat["codex"]["review_state"], "已确认")
            self.assertEqual(persisted_by_plat["antigravity"]["review_state"], "已撤回")
        finally:
            reopened.close()

    def test_daemon_error_does_not_advance_cursor_or_leak_secret_or_duplicate(self) -> None:
        """缺配置或整理失败时不退出循环、不泄露密钥、不推进游标，恢复后重试不重复写入。"""
        pid = self.store.create_project("容错测试")
        tid = self.store.create_task(pid, "任务1")
        self.store.bind_session(tid, models.SessionRef("deepseek", "ds-1", "DS会话"))
        self.store.update_cursor("deepseek", "ds-1", "0")

        turns = [models.Turn("deepseek", "ds-1", "m1", "2026-11-23T11:00:00Z", "user", "决定采用异步队列")]

        def fake_fetch(platform: str, key: str, cursor: str | None):
            return turns, "1"

        # 1) 缺少 config.toml 时报错，但不崩溃、不推进游标、不泄露密钥
        missing_cfg = self.tmp_dir / "missing.toml"
        s_err = daemon.poll_once(
            self.store,
            fetch_fn=fake_fetch,
            config_path=missing_cfg,
            status_path=self.status_path,
        )
        self.assertTrue(s_err["errors"])
        self.assertNotIn("sk-test-secret-key-999999", s_err["last_error"])
        self.assertEqual(self.store.get_session("deepseek", "ds-1")["cursor"], "0")
        self.assertEqual(self.store.list_changes(tid), [])

        # 2) 配置就绪后，transport 返回合法结果：写入 1 条并推进游标到 "1"
        ok_transport = lambda _: json.dumps(
            {
                "changes": [
                    {
                        "field": "plan",
                        "after": "采用异步队列",
                        "reason": None,
                        "reason_quote": None,
                        "reason_turn_id": None,
                        "quote": "决定采用异步队列",
                        "turn_id": "m1",
                    }
                ]
            },
            ensure_ascii=False,
        )
        s_ok = daemon.poll_once(
            self.store,
            fetch_fn=fake_fetch,
            config_path=self.config_path,
            transport=ok_transport,
            status_path=self.status_path,
        )
        self.assertEqual(s_ok["errors"], [])
        self.assertEqual(s_ok["changes_recorded"], 1)
        self.assertEqual(self.store.get_session("deepseek", "ds-1")["cursor"], "1")

        # 3) 再次轮询（模拟无新消息返回 []）：绝不重复写入
        s_repeat = daemon.poll_once(
            self.store,
            fetch_fn=lambda p, k, c: ([], c),
            config_path=self.config_path,
            transport=ok_transport,
            status_path=self.status_path,
        )
        self.assertEqual(s_repeat["changes_recorded"], 0)
        self.assertEqual(len(self.store.list_changes(tid)), 1)

    def test_window_bind_establishes_baseline_immediately_and_handles_clear_session(self) -> None:
        """验证 window.pyw 关联时立即建基线（不吞关联到首轮询间隙的新消息）及 clear_session 清空上下文。"""
        win_mod = _load_pyw("plannote_window_int", "plannote/window.pyw")
        pid = self.store.create_project("窗口集成")
        tid = self.store.create_task(pid, "任务X", purpose="验证基线与清空")
        root = tk.Tk()
        root.withdraw()
        try:
            app = win_mod.PlanNoteWindow(root, self.store, listen_port=None)
            sess = models.SessionRef("codex", "thr_gap", "间隙测试")
            app.handle_foreground_session(sess)
            self.assertIsNone(app.current_task_id)

            # 关联时刻游标基线为 "5"
            with mock.patch.object(win_mod.collect, "fetch_new", return_value=([], "5")):
                app._bind_unbound_to_task(tid, expected_session=sess)

            bound = self.store.get_session("codex", "thr_gap")
            self.assertIsNotNone(bound)
            self.assertEqual(bound["cursor"], "5")
            self.assertEqual(app.current_task_id, tid)

            # 切到 NoSession（clear_session）必须立即清空上一任务上下文
            app._handle_ipc_payload(
                {"action": "clear_session", "focus": False, "platform": "codex", "reason": "未打开具体聊天"}
            )
            self.assertIsNone(app.current_task_id)
            self.assertIn("已清空上一任务上下文", app.session_bar_label.cget("text"))
        finally:
            app.close()
            root.destroy()

    def test_button_staggered_rect_and_config_poll_seconds(self) -> None:
        """验证标题栏按钮避开右侧预留区域不重叠，且配置读取正确。"""
        btn_mod = _load_pyw("plannote_button_int", "plannote/button.pyw")
        win_rect = (100, 50, 1300, 850)
        new_pos = btn_mod.compute_button_rect(win_rect, dpi=96)
        self.assertIsNotNone(new_pos)
        nx, ny, nw, nh = new_pos
        # 旧按钮位置: (1300 - 244, 54, 86, 23) = (1056, 54, 86, 23)
        old_x = 1300 - 244
        self.assertLess(nx + nw, old_x)
        self.assertEqual(ny, 54)
        self.assertIsNone(btn_mod.compute_button_rect((0, 0, 400, 400), dpi=96))
        self.assertEqual(daemon.load_poll_seconds(self.config_path), 15)
        self.assertEqual(daemon.load_poll_seconds(self.tmp_dir / "none.toml"), 20)

    def test_p0_1_button_clears_context_on_non_session_tab_and_after_codex_click(self) -> None:
        """P0 #1: 切到无可靠会话（空白页/非任务标签页）及 Codex 主动取链失效时必须发清空指令。"""
        btn_mod = _load_pyw("plannote_button_p01", "plannote/button.pyw")
        win_mod = _load_pyw("plannote_window_delivery", "plannote/window.pyw")
        session = models.SessionRef("multica", "DEMO-2", "测试任务")
        task_id = self.store.create_task(self.store.create_project("切换测试"), "任务")
        self.store.bind_session(task_id, session, cursor="0")
        root = tk.Tk()
        self.addCleanup(root.destroy)
        window = win_mod.PlanNoteWindow(root, self.store, listen_port=None)
        self.addCleanup(window.close)
        btn_fake = btn_mod.FloatingButton.__new__(btn_mod.FloatingButton)
        btn_fake.root = mock.MagicMock()
        btn_fake.hwnd = 999
        btn_fake.active_hwnd = 0
        btn_fake.active_session = None
        btn_fake.active_no_session = None
        btn_fake._codex_clicked = None
        btn_fake._last_sync_marker = None
        btn_fake._position = None
        btn_fake._busy = False
        btn_fake._results = btn_mod.queue.Queue()
        btn_fake._ipc_outbox = btn_mod.queue.Queue()
        btn_fake._show_on = mock.MagicMock()
        btn_fake._hide = mock.MagicMock()
        btn_fake._is_own_ui_hwnd = lambda h: False

        btn_fake._sync_serial = 0
        btn_fake._pending_marker = None
        btn_fake._ipc_sender_stop = btn_mod.threading.Event()
        def deliver(payload, **kwargs):
            window._handle_ipc_payload(payload)
            return True

        def send_queued():
            btn_fake._ipc_outbox.put(None)
            btn_fake._ipc_sender_loop()

        with mock.patch.object(btn_mod, "detect_foreground", return_value=(100, session)) as detect:
            with mock.patch.object(btn_mod, "_send_ipc", side_effect=deliver):
                btn_fake.poll()
                send_queued()
                self.assertEqual(window.current_task_id, task_id)
            detect.return_value = (100, None)
            with mock.patch.object(btn_mod, "_send_ipc", return_value=False) as failed:
                btn_fake.poll()
                send_queued()
                self.assertEqual(failed.call_args.args[0]["action"], "clear_session")
                self.assertEqual(window.current_task_id, task_id)

            with mock.patch.object(btn_mod, "_send_ipc", side_effect=deliver) as send:
                btn_fake.poll()
                send_queued()
                self.assertIsNone(window.current_task_id)
                self.assertIn("已清空", window.session_bar_label.cget("text"))
                btn_fake.poll()
                self.assertTrue(btn_fake._ipc_outbox.empty())
                # 清空已送达，再快速切到任务又离开，队列里先前的任务不能覆盖空页面。
                detect.return_value = (100, session)
                btn_fake.poll()
                detect.return_value = (100, None)
                btn_fake.poll()
                send_queued()
                self.assertEqual([c.args[0]["action"] for c in send.call_args_list],
                                 ["clear_session", "clear_session"])

                codex_ref = models.SessionRef("codex", "thr_1", "聊天A")
                btn_fake.active_hwnd = 200
                btn_fake._open_with_session(codex_ref, from_codex_click=True)
                send_queued()
                self.assertEqual(window.foreground_session, codex_ref)
                detect.side_effect = btn_mod.NoSession("codex", "未打开具体本地聊天")
                with mock.patch("win32gui.GetForegroundWindow", return_value=200):
                    btn_fake.poll()
                send_queued()
                self.assertIsNone(window.foreground_session)

    def test_p0_2_window_auto_refreshes_when_store_updated_in_background(self) -> None:
        """P0 #2: 后台写入新自动记录后，已打开的便签窗口自动刷新显示，无需手动点击刷新。"""
        win_mod = _load_pyw("plannote_window_p02", "plannote/window.pyw")
        pid = self.store.create_project("自动刷新项目")
        tid = self.store.create_task(pid, "任务R", plan="首屏旧方案")
        self.store.bind_session(tid, models.SessionRef("codex", "thr_r", "R会话"), cursor="0")

        root = tk.Tk()
        try:
            app = win_mod.PlanNoteWindow(root, self.store, listen_port=None)
            root.update_idletasks()
            def visible_labels(parent):
                for widget in parent.winfo_children():
                    if isinstance(widget, tk.Label):
                        yield widget.cget("text")
                    yield from visible_labels(widget)
            self.assertIn("首屏旧方案", list(visible_labels(app.body)))

            # 后台写入一条“未经检查”的变化
            self.store.apply_auto_changes_and_cursor(
                tid,
                [models.Change("plan", None, "自动更新后的新方案", "因为后台同步", "自动更新后的新方案", "t1")],
                platform="codex",
                session_key="thr_r",
                new_cursor="1",
                expected_cursor="0",
            )
            root.after(1500, root.quit)
            root.mainloop()
            labels = list(visible_labels(app.body))
            self.assertIn("自动更新后的新方案", labels)
            self.assertIn("未经检查", labels)
        finally:
            app.close()
            root.destroy()

    def test_p0_3_daemon_merges_multi_platform_changes_by_turn_timestamp(self) -> None:
        """P0 #3: 同轮发现多平台变化时按 Turn.ts 升序合流，较晚决定覆盖较早决定。"""
        pid = self.store.create_project("跨平台排序")
        tid = self.store.create_task(pid, "双平台任务", plan="方案B")
        # 先绑 antigravity，再绑 codex（antigravity 字典序也靠前）
        self.store.bind_session(tid, models.SessionRef("antigravity", "ag-s", "AG"), cursor="0")
        self.store.bind_session(tid, models.SessionRef("codex", "cx-s", "CX"), cursor="0")

        def fake_fetch(platform: str, key: str, cursor: str | None):
            if platform == "codex":
                return [models.Turn("codex", key, "t_cx", "2026-11-23T10:01:00Z", "user", "决定方案A")], "1"
            return [models.Turn("antigravity", key, "t_ag", "2026-11-23T10:02:00Z", "user", "决定方案B")], "1"

        def fake_transport(payload: dict) -> str:
            txt = payload["messages"][1]["content"]
            if "决定方案A" in txt:
                return json.dumps({"changes": [{"field": "plan", "after": "方案A", "reason": None, "reason_quote": None, "reason_turn_id": None, "quote": "决定方案A", "turn_id": "t_cx"}]}, ensure_ascii=False)
            return json.dumps({"changes": [{"field": "plan", "after": "方案B", "reason": None, "reason_quote": None, "reason_turn_id": None, "quote": "决定方案B", "turn_id": "t_ag"}]}, ensure_ascii=False)

        res = daemon.poll_once(
            self.store,
            fetch_fn=fake_fetch,
            config_path=self.config_path,
            transport=fake_transport,
            status_path=self.status_path,
        )
        self.assertEqual(res["changes_recorded"], 2)
        changes = self.store.list_changes(tid)
        self.assertEqual([c["after_text"] for c in changes], ["方案A", "方案B"])
        self.assertEqual(self.store.get_task(tid)["plan"], "方案B")

    def test_interleaved_decisions_use_evolving_state_and_atomic_cursors(self) -> None:
        tid = self.store.create_task(self.store.create_project("合流"), "毫秒顺序", plan="B")
        by_platform = {
            "antigravity": [("10:01:00.500Z", "B")],
            "codex": [("10:01:00Z", "A"), ("18:02:00+08:00", "B")],
        }
        for platform in by_platform:
            self.store.bind_session(tid, models.SessionRef(platform, platform, platform), cursor="0")

        def fetch(platform, key, cursor):
            turns = [
                models.Turn(platform, key, str(i), "2026-11-23T" + ts, "user",
                            "选定 " + value, "https://example.invalid/" + platform + "/" + str(i))
                for i, (ts, value) in enumerate(by_platform[platform])
            ]
            return turns[int(cursor):], str(len(turns))

        states = []
        def transport(payload):
            data = json.loads(payload["messages"][1]["content"].split("\n", 1)[1])
            states.append(data["task"]["plan"])
            return json.dumps({"changes": [
                {"field": "plan", "after": t["text"][-1], "turn_id": t["turn_id"], "quote": t["text"]}
                for t in data["turns"]
            ]})

        def fail_second(payload):
            if states:
                raise extract.ExtractorRequestError("模拟第二段整理失败")
            return transport(payload)

        def poll(sender):
            return daemon.poll_once(self.store, fetch_fn=fetch, transport=sender,
                                    config_path=self.config_path, status_path=self.status_path)

        self.assertTrue(poll(fail_second)["errors"])
        self.assertEqual(self.store.list_changes(tid), [])
        self.assertEqual([s["cursor"] for s in self.store.list_sessions(tid)], ["0", "0"])
        states.clear()
        self.assertEqual(poll(transport)["changes_recorded"], 2)
        self.assertEqual(states, ["B", "A", "B"])
        rows = self.store.list_changes(tid)
        self.assertEqual([(r["before_text"], r["after_text"]) for r in rows], [("B", "A"), ("A", "B")])
        for row, (platform, value) in zip(rows, [("codex", "A"), ("antigravity", "B")]):
            self.assertEqual((row["platform"], row["session_key"], row["turn_id"]), (platform, platform, "0"))
            self.assertEqual(row["quote"], "选定 " + value)
            self.assertEqual(row["source_link"], "https://example.invalid/" + platform + "/0")
        self.assertEqual(self.store.get_task(tid)["plan"], "B")
        self.assertEqual(poll(transport)["changes_recorded"], 0)

    def _poll_interleaved(self, codex_texts, ag_text, transport):
        tid = self.store.create_task(self.store.create_project("交错讨论"), "存储方案", plan="云端")
        sessions = {"codex": [(1, codex_texts[0]), (3, codex_texts[1])],
                    "antigravity": [(2, ag_text)]}
        for platform in sessions:
            self.store.bind_session(tid, models.SessionRef(platform, "chat", platform), cursor="0")

        def fetch(platform, key, cursor):
            turns = [
                models.Turn(platform, key, str(i), f"2026-11-23T10:00:0{sec}Z", "user", text,
                            f"https://example.invalid/{platform}/{i}")
                for i, (sec, text) in enumerate(sessions[platform])
            ]
            return turns[int(cursor):], str(len(turns))

        def send(payload):
            data = json.loads(payload["messages"][1]["content"].split("\n", 1)[1])
            return json.dumps({"changes": transport(data)})

        result = daemon.poll_once(self.store, fetch_fn=fetch, transport=send,
                                  config_path=self.config_path, status_path=self.status_path)
        self.assertEqual(result["errors"], [])
        self.assertEqual({s["platform"]: s["cursor"] for s in self.store.list_sessions(tid)},
                         {"codex": "2", "antigravity": "1"})
        self.assertEqual(self.store.get_task(tid)["plan"], "SQLite")
        return self.store.list_changes(tid)

    def test_codex_reason_survives_interleaved_greeting(self) -> None:
        reason = "因为规定数据不得离开本机"
        decision = "决定改用 SQLite"
        requests = []

        def transport(data):
            turn = data["turns"][0]
            requests.append((turn["text"], [t["text"] for t in data.get("reason_context", [])]))
            if turn["text"] == decision:
                return [{"field": "plan", "after": "SQLite", "turn_id": "1", "quote": decision,
                         "reason_quote": reason, "reason_turn_id": "0"}]
            return []

        rows = self._poll_interleaved((reason, decision), "早上好", transport)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row["reason"], row["quote"]), (reason, decision))
        self.assertEqual((row["platform"], row["session_key"], row["turn_id"], row["source_link"]),
                         ("codex", "chat", "1", "https://example.invalid/codex/1"))
        self.assertEqual(requests, [(reason, [decision]), ("早上好", []), (decision, [reason])])

    def test_context_decisions_cannot_change_segment_state(self) -> None:
        first, last = "先决定使用 SQLite", "最终决定使用 SQLite"
        foreign_reason = "因为远程访问方便"
        middle = foreign_reason + "，决定回到云端"
        states = []

        def transport(data):
            states.append(data["task"]["plan"])
            if data["turns"][0]["text"] == middle:
                return [{"field": "plan", "after": "云端", "turn_id": "0", "quote": "决定回到云端"}]
            # 每次故意同时返回当前段和另一段的决定，并用另一平台的原话冒充原因。
            return [{"field": "plan", "after": "SQLite", "turn_id": str(i), "quote": quote,
                     "reason_quote": foreign_reason, "reason_turn_id": "0"}
                    for i, quote in enumerate((first, last))]

        rows = self._poll_interleaved((first, last), middle, transport)
        self.assertEqual(states, ["云端", "SQLite", "云端"])
        self.assertEqual([(r["before_text"], r["after_text"], r["quote"]) for r in rows],
                         [("云端", "SQLite", first), ("SQLite", "云端", "决定回到云端"),
                          ("云端", "SQLite", last)])
        self.assertTrue(all(r["reason"] is None for r in rows))

    def test_two_windows_repeat_bind_preserves_first_boundary(self) -> None:
        win_mod = _load_pyw("plannote_window_repeat_bind", "plannote/window.pyw")
        tid = self.store.create_task(self.store.create_project("双窗口"), "关联边界")
        session = models.SessionRef("codex", "repeat", "会话")
        root = tk.Tk()
        self.addCleanup(root.destroy)
        first = win_mod.PlanNoteWindow(root, self.store, session, listen_port=None)
        self.addCleanup(first.close)
        second = win_mod.PlanNoteWindow(tk.Toplevel(root), self.store, session, listen_port=None)
        self.addCleanup(second.close)
        turns = []

        def fetch(platform, key, cursor):
            return (turns[int(cursor):] if cursor is not None else []), str(len(turns))

        with mock.patch.object(win_mod.collect, "fetch_new", side_effect=fetch):
            first._bind_unbound_to_task(tid)
            initial = self.store.get_session("codex", "repeat")
            turns.append(models.Turn("codex", "repeat", "m1", "", "user", "采用新方案"))
            second._bind_unbound_to_task(tid)
        bound = self.store.get_session("codex", "repeat")
        self.assertEqual((bound["cursor"], bound["bound_at"]), ("0", initial["bound_at"]))
        transport = mock.Mock(return_value=json.dumps({"changes": [
            {"field": "plan", "after": "新方案", "turn_id": "m1", "quote": "采用新方案"}
        ]}))
        for expected in (1, 0):
            result = daemon.poll_once(self.store, fetch_fn=fetch, transport=transport,
                                      config_path=self.config_path, status_path=self.status_path)
            self.assertEqual(result["changes_recorded"], expected)
        self.assertEqual(transport.call_count, 1)
        self.assertEqual([row["turn_id"] for row in self.store.list_changes(tid)], ["m1"])

    def test_p0_4_concurrency_cas_and_unbind_before_extract_and_once_mutex(self) -> None:
        """P0 #4: 游标 CAS 防倒退/重记、整理前校验解绑、--once 统一互斥锁。"""
        pid = self.store.create_project("并发校验")
        tid = self.store.create_task(pid, "并发任务")
        self.store.bind_session(tid, models.SessionRef("codex", "thr_cas", "CAS"), cursor="2")
        self.store.update_cursor("codex", "thr_cas", "3", expected_cursor="2", expected_task_id=tid)

        # ① 过时基线/游标 CAS 必须拒绝，绝不倒退回 "1"
        with self.assertRaises(ValueError):
            self.store.update_cursor("codex", "thr_cas", "1", expected_cursor=None, expected_task_id=tid)
        self.assertEqual(self.store.get_session("codex", "thr_cas")["cursor"], "3")

        # ② 写入时游标已变化 -> 拒绝重复写入
        with self.assertRaises(ValueError):
            self.store.apply_auto_changes_and_cursor(
                tid,
                [models.Change("plan", None, "重复方案", None, "重复方案", "t1")],
                platform="codex",
                session_key="thr_cas",
                new_cursor="4",
                expected_cursor="2",
            )
        self.assertEqual(self.store.list_changes(tid), [])

        # ③ 读取返回前解绑会话 -> 不得调用整理接口
        extract_spy = mock.MagicMock()

        def unbind_during_fetch(platform: str, key: str, cursor: str | None):
            self.store.unbind_session(platform, key)
            return [models.Turn(platform, key, "t_u", "2026-11-23T10:05:00Z", "user", "已解绑消息")], "4"

        res = daemon.poll_once(
            self.store,
            fetch_fn=unbind_during_fetch,
            extract_fn=extract_spy,
            config_path=self.config_path,
            status_path=self.status_path,
        )
        self.assertEqual(extract_spy.call_count, 0)
        self.assertEqual(res["changes_recorded"], 0)

        # ④ --once 与常驻共用互斥锁：已被占用时跳过执行
        with mock.patch.object(daemon, "_acquire_mutex", return_value=None):
            rc = daemon.main(["--once"])
        self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
