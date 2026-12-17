"""单元测试：当前对话 AI 直连读写便签 + 双平台 Hook + 去掉后台守护与点击才识别。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import runpy
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from plannote import ai_bridge, local_ai, models, paths  # noqa: E402
from plannote.store import Store  # noqa: E402


class AiBridgeAndClickOnlyTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="plannote-bridge-test-")
        self._orig_data = paths.DATA
        self._orig_db = paths.DB
        self._orig_env = os.environ.get("CROSS_PLAN_NOTE_DATA")
        os.environ["CROSS_PLAN_NOTE_DATA"] = self._tmp.name
        paths.DATA = Path(self._tmp.name)
        paths.DB = paths.DATA / "notes.sqlite"
        self.store = Store()

    def tearDown(self) -> None:
        paths.DATA = self._orig_data
        paths.DB = self._orig_db
        if self._orig_env is None:
            os.environ.pop("CROSS_PLAN_NOTE_DATA", None)
        else:
            os.environ["CROSS_PLAN_NOTE_DATA"] = self._orig_env
        self._tmp.cleanup()

    def test_codex_and_antigravity_hooks_only_inject_for_bound_sessions(self) -> None:
        # 未绑定会话静默返回 {}
        self.assertEqual(
            ai_bridge.handle_codex_hook(
                {"hook_event_name": "UserPromptSubmit", "session_id": "thr_unbound"},
                store=self.store,
            ),
            {},
        )
        self.assertEqual(
            ai_bridge.handle_antigravity_hook(
                {"hookEventName": "PreInvocation", "conversationId": "conv-unbound", "invocationNum": 1},
                store=self.store,
            ),
            {},
        )

        # 绑定 Codex 和 Antigravity 会话
        codex_tid = self.store.ensure_independent(
            models.SessionRef("codex", "thr_1234", "Codex 改造任务", "codex://threads/thr_1234")
        )
        self.store.record_manual_change(codex_tid, "purpose", "去掉后台守护", "减少弹窗")
        self.store.record_manual_change(codex_tid, "plan", "改用当前 AI 直连 Hook", "零额外 AI")

        agy_tid = self.store.ensure_independent(
            models.SessionRef("antigravity", "conv-aaaa-bbbb", "Antigravity 协作任务")
        )
        self.store.record_manual_change(agy_tid, "purpose", "防止长对话漂移", "保持总账")

        # Codex UserPromptSubmit 注入总账
        codex_out = ai_bridge.handle_codex_hook(
            {"hook_event_name": "UserPromptSubmit", "session_id": "thr_1234", "turn_id": "turn-9"},
            store=self.store,
        )
        ctx = codex_out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("去掉后台守护", ctx)
        self.assertIn("改用当前 AI 直连 Hook", ctx)
        self.assertIn("update --platform codex --key thr_1234", ctx)
        self.assertIn("--turn turn-9", ctx)

        # 非 UserPromptSubmit 返回 {}
        self.assertEqual(
            ai_bridge.handle_codex_hook(
                {"hook_event_name": "Stop", "session_id": "thr_1234"},
                store=self.store,
            ),
            {},
        )

        # Antigravity PreInvocation invocationNum=1 注入总账
        agy_out = ai_bridge.handle_antigravity_hook(
            {"hookEventName": "PreInvocation", "conversationId": "conv-aaaa-bbbb", "invocationNum": 1},
            store=self.store,
        )
        agy_msg = agy_out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("防止长对话漂移", agy_msg)
        self.assertIn("update --platform antigravity --key conv-aaaa-bbbb", agy_msg)

        # 同一轮 invocationNum > 1 不重复注入
        self.assertEqual(
            ai_bridge.handle_antigravity_hook(
                {"hookEventName": "PreInvocation", "conversationId": "conv-aaaa-bbbb", "invocationNum": 2},
                store=self.store,
            ),
            {},
        )

    def test_apply_ai_update_records_dedupes_and_respects_group_conflict(self) -> None:
        tid = self.store.ensure_independent(
            models.SessionRef("antigravity", "conv-update-1", "方案便签轻量化")
        )
        res1 = ai_bridge.apply_ai_update(
            self.store,
            "antigravity",
            "conv-update-1",
            {
                "purpose": "当前 AI 直连读写便签",
                "plan": "移除 daemon 与 agy 调用",
                "next": "安装双平台 Hook 并验收",
                "reason": "用户拍板 A 方案",
                "quote": "认可这个方向，落实上文的A方案",
            },
        )
        self.assertEqual(len(res1["recorded_ids"]), 3)
        task = self.store.get_task(tid)
        self.assertEqual(task["purpose"], "当前 AI 直连读写便签")
        self.assertEqual(task["plan"], "移除 daemon 与 agy 调用")
        self.assertEqual(task["next"], "安装双平台 Hook 并验收")

        # 相同值再次提交应去重跳过
        res2 = ai_bridge.apply_ai_update(
            self.store,
            "antigravity",
            "conv-update-1",
            {"plan": "移除 daemon 与 agy 调用", "reason": "重复"},
        )
        self.assertEqual(res2["recorded_ids"], [])
        self.assertTrue(any("plan" in s for s in res2["skipped"]))

        # 关联组冲突保护：AI 更新不得覆盖已有共同总账决定
        tid2 = self.store.ensure_independent(models.SessionRef("codex", "thr_other", "另一任务"))
        gid = self.store.associate([tid, tid2])
        self.store.record_manual_change(tid, "plan", "已拍板共同方案", "人工确认")
        ai_bridge.apply_ai_update(
            self.store,
            "antigravity",
            "conv-update-1",
            {"plan": "AI 提议的冲突改法", "reason": "建议"},
        )
        group = self.store.group_for(tid)
        self.assertEqual(group["state"]["plan"], "已拍板共同方案")
        self.assertEqual(len(group["conflicts"]), 1)
        self.assertEqual(group["conflicts"][0]["after_text"], "AI 提议的冲突改法")

        # 当前对话 AI 可直接写入关联总账汇总
        ok = ai_bridge.save_group_summary(self.store, gid, "当前对话 AI 生成的共同汇总")
        self.assertTrue(ok)
        refreshed = self.store.group_for(tid)
        self.assertEqual(json.loads(refreshed["summary_json"])["summary"], "当前对话 AI 生成的共同汇总")

    def test_install_and_uninstall_hooks_preserve_other_entries(self) -> None:
        codex_file = Path(self._tmp.name) / "codex_hooks.json"
        codex_file.write_text(
            json.dumps(
                {
                    "hooks": {
                        "UserPromptSubmit": [
                            {"hooks": [{"type": "command", "command": "echo keep-me"}]}
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )
        ai_bridge.install_codex_hook(remove=False, hooks_path=codex_file)
        ai_bridge.install_codex_hook(remove=False, hooks_path=codex_file)  # 幂等
        data = json.loads(codex_file.read_text(encoding="utf-8"))
        cmds = [
            h["command"]
            for grp in data["hooks"]["UserPromptSubmit"]
            for h in grp["hooks"]
        ]
        self.assertIn("echo keep-me", cmds)
        self.assertEqual(sum("hook-codex" in c for c in cmds), 1)

        ai_bridge.install_codex_hook(remove=True, hooks_path=codex_file)
        data_after = json.loads(codex_file.read_text(encoding="utf-8"))
        cmds_after = [
            h["command"]
            for grp in data_after["hooks"]["UserPromptSubmit"]
            for h in grp["hooks"]
        ]
        self.assertEqual(cmds_after, ["echo keep-me"])

        agy_file = Path(self._tmp.name) / "agy_hooks.json"
        agy_file.write_text(json.dumps({"other-hook": {"PreInvocation": []}}), encoding="utf-8")
        ai_bridge.install_antigravity_hook(remove=False, hooks_path=agy_file)
        agy_data = json.loads(agy_file.read_text(encoding="utf-8"))
        self.assertIn("other-hook", agy_data)
        self.assertIn(ai_bridge.ANTIGRAVITY_HOOK_KEY, agy_data)
        self.assertIn("hook-antigravity", agy_data[ai_bridge.ANTIGRAVITY_HOOK_KEY]["PreInvocation"][0]["command"])

        ai_bridge.install_antigravity_hook(remove=True, hooks_path=agy_file)
        agy_after = json.loads(agy_file.read_text(encoding="utf-8"))
        self.assertIn("other-hook", agy_after)
        self.assertNotIn(ai_bridge.ANTIGRAVITY_HOOK_KEY, agy_after)

    def test_local_ai_disabled_never_calls_agy(self) -> None:
        with self.assertRaises(RuntimeError):
            local_ai.complete([{"role": "user", "content": "hi"}])
        self.assertFalse(local_ai.summarize_group(self.store, 1))

    def test_button_ignores_browser_and_only_detects_local_platforms(self) -> None:
        btn = runpy.run_path(str(ROOT / "plannote" / "button.pyw"))
        with (
            mock.patch.object(btn["codex_detect"], "is_codex_window", return_value=False),
            mock.patch.object(btn["antigravity_detect"], "is_antigravity_window", return_value=False),
            mock.patch.object(btn["deepseek_detect"], "is_deepseek_window", return_value=False),
        ):
            # 浏览器或无关窗口返回 None，不盯地址栏
            self.assertIsNone(btn["detect_window_platform"](9999))

        with (
            mock.patch.object(btn["codex_detect"], "is_codex_window", return_value=True),
            mock.patch.object(btn["antigravity_detect"], "is_antigravity_window", return_value=False),
            mock.patch.object(btn["deepseek_detect"], "is_deepseek_window", return_value=False),
        ):
            self.assertEqual(btn["detect_window_platform"](1234), "codex")

        # 验证 launcher.pyw 不再启动 plannote.daemon
        launcher_src = (ROOT / "launcher.pyw").read_text(encoding="utf-8")
        self.assertNotIn("plannote.daemon", launcher_src)

        # 验证 --flag=value 不会把以短横线开头的标题误判为命令行选项
        args = btn["build_window_launch_args"](
            models.SessionRef("antigravity", "abc-123", "- 开头带短横线的标题")
        )
        self.assertIn("--label=- 开头带短横线的标题", args)

    def test_hook_dedupe_workspace_backfill_and_group_summary_hint(self) -> None:
        from plannote import workspace as ws_mod

        tid = self.store.ensure_independent(
            models.SessionRef("antigravity", "conv-dedupe-1", "去重测试便签")
        )
        self.store.record_manual_change(tid, "purpose", "防止重复刷屏", "体验优化")

        # 第一次 PreInvocation 注入完整总账，并顺手回填 workspacePaths
        out1 = ai_bridge.handle_antigravity_hook(
            {
                "hookEventName": "PreInvocation",
                "conversationId": "CONV-DEDUPE-1",  # 故意大写，测试大小写不敏感匹配
                "invocationNum": 1,
                "initialNumSteps": 2,
                "workspacePaths": ["d:\\总控"],
            },
            store=self.store,
        )
        self.assertTrue(out1.get("injectSteps"))
        self.assertIn("防止重复刷屏", out1["injectSteps"][0]["systemMessage"]["systemMessage"])
        sess = self.store.get_session("antigravity", "conv-dedupe-1")
        self.assertEqual(sess["workspace"], "D:\\总控")

        # 总账未变化、步数未大跨度前进时，再次 invocationNum=1 静默跳过，不再重复刷屏
        out2 = ai_bridge.handle_antigravity_hook(
            {
                "hookEventName": "PreInvocation",
                "conversationId": "conv-dedupe-1",
                "invocationNum": 1,
                "initialNumSteps": 5,
            },
            store=self.store,
        )
        self.assertEqual(out2, {})

        # 跨度 >= 30 步后，仅注入超精简 2 行提醒
        out3 = ai_bridge.handle_antigravity_hook(
            {
                "hookEventName": "PreInvocation",
                "conversationId": "conv-dedupe-1",
                "invocationNum": 1,
                "initialNumSteps": 40,
            },
            store=self.store,
        )
        msg3 = out3["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("方案便签未变更", msg3)

        # 一旦总账发生实质变化，立刻重新注入最新总账
        self.store.record_manual_change(tid, "next", "验证截图", "推进")
        out4 = ai_bridge.handle_antigravity_hook(
            {
                "hookEventName": "PreInvocation",
                "conversationId": "conv-dedupe-1",
                "invocationNum": 1,
                "initialNumSteps": 41,
            },
            store=self.store,
        )
        msg4 = out4["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("验证截图", msg4)

        # 关联组缺少汇总时，Hook 提示 summarize-group 命令
        tid2 = self.store.ensure_independent(models.SessionRef("codex", "thr-ws-2", "另一会话"))
        gid = self.store.associate([tid, tid2])
        out5 = ai_bridge.handle_antigravity_hook(
            {
                "hookEventName": "PreInvocation",
                "conversationId": "conv-dedupe-1",
                "invocationNum": 1,
                "initialNumSteps": 42,
            },
            store=self.store,
        )
        self.assertIn(f"summarize-group --group {gid}", out5["injectSteps"][0]["systemMessage"]["systemMessage"])

        # Codex Hook 第二次未变返回精简提醒，并回填 cwd
        c1 = ai_bridge.handle_codex_hook(
            {"hook_event_name": "UserPromptSubmit", "session_id": "thr-ws-2", "cwd": r"\\?\D:\复习"},
            store=self.store,
        )
        self.assertIn("summarize-group", c1["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(self.store.get_session("codex", "thr-ws-2")["workspace"], "D:\\复习")
        c2 = ai_bridge.handle_codex_hook(
            {"hook_event_name": "UserPromptSubmit", "session_id": "thr-ws-2"},
            store=self.store,
        )
        self.assertIn("方案便签未变更", c2["hookSpecificOutput"]["additionalContext"])

        # CLI update 带 --next 参数时，不得阻塞读取 stdin
        tid_cli = self.store.ensure_independent(models.SessionRef("codex", "thr-cli-nostdin", "CLI 直写验证"))
        with mock.patch.object(ai_bridge, "_read_stdin_json", side_effect=AssertionError("should not read stdin")), \
             mock.patch.object(ai_bridge, "Store", return_value=self.store), \
             mock.patch.object(ai_bridge, "_notify_window_refresh"):
            rc = ai_bridge.main(["update", "--platform", "codex", "--key", "thr-cli-nostdin", "--next", "不读stdin直接写"])
        self.assertEqual(rc, 0)
        self.assertEqual(self.store.get_task(tid_cli)["next"], "不读stdin直接写")

        # workspace 路径规整与标题清洗
        self.assertEqual(ws_mod.normalize_workspace_path('["file:///d%3A/%E6%80%BB%E6%8E%A7"]'), "D:\\总控")
        self.assertEqual(ws_mod.workspace_display_name(r"\\?\D:\示例项目"), "示例项目")
        self.assertEqual(ws_mod.clean_display_title("# Files mentioned by the user:\n\n## codex"), "Codex 对话（codex）")

    def test_reopen_same_session_never_duplicates_and_ideas_confirm_all(self) -> None:
        tid1 = self.store.ensure_independent(models.SessionRef("antigravity", "aaabbb-1111", "原便签"))
        # 大小写变化重开同一个会话，必须命中同一 task_id，绝不新建第二条
        tid2 = self.store.ensure_independent(models.SessionRef("antigravity", "AAABBB-1111", "原便签"))
        self.assertEqual(tid1, tid2)
        self.assertEqual(len(self.store.list_tasks()), 1)

        # AI 写入两条未经检查记录后，可一键全部确认
        ai_bridge.apply_ai_update(
            self.store,
            "antigravity",
            "aaabbb-1111",
            {"purpose": "目的1", "plan": "方案1", "reason": "AI同步"},
        )
        confirmed = self.store.confirm_all_changes(tid1)
        self.assertEqual(confirmed, 2)
        self.assertTrue(all(c["review_state"] == "已确认" for c in self.store.list_changes(tid1)))

        # 随手记想法：增删与转正
        iid = self.store.add_idea(tid1, "把关联弹窗改成按平台和工作空间分类")
        self.assertEqual(len(self.store.list_ideas(tid1)), 1)
        self.store.promote_idea(iid, "next")
        self.assertEqual(len(self.store.list_ideas(tid1)), 0)
        self.assertEqual(self.store.get_task(tid1)["next"], "把关联弹窗改成按平台和工作空间分类")

    def test_antigravity_multi_document_disambiguation(self) -> None:
        from plannote.detect import antigravity as ag

        home = Path(self._tmp.name) / "ag_home"
        home.mkdir(parents=True, exist_ok=True)
        cid_a = "11111111-1111-1111-1111-111111111111"
        cid_b = "22222222-2222-2222-2222-222222222222"
        import sqlite3
        con = sqlite3.connect(home / "conversation_summaries.db")
        con.execute("CREATE TABLE conversation_summaries(conversation_id TEXT, title TEXT)")
        con.executemany(
            "INSERT INTO conversation_summaries VALUES(?, ?)",
            [(cid_a, "继续优化方案便签"), (cid_b, "旧标签页对话")],
        )
        con.commit()
        con.close()

        # 同窗口出现两个回环会话 Document 时，按 OS 窗口标题消歧命中当前激活对话
        ref = ag.resolve_session_from_texts(
            [f"https://127.0.0.1:61445/c/{cid_a}", f"https://127.0.0.1:61445/c/{cid_b}"],
            window_texts=["继续优化方案便签 - 总控 - Antigravity"],
            home=home,
        )
        self.assertIsNotNone(ref)
        self.assertEqual(ref.key, cid_a)

        # 窗口标题未命中时，按唯一可见 Document 消歧
        ref2 = ag.resolve_session_from_texts(
            [f"https://127.0.0.1:61445/c/{cid_a}", f"https://127.0.0.1:61445/c/{cid_b}"],
            window_texts=["总控 - Antigravity"],
            home=home,
            doc_candidates=[
                {"cid": cid_a, "visible": True, "area": 1200 * 900},
                {"cid": cid_b, "visible": False, "area": 0},
            ],
        )
        self.assertIsNotNone(ref2)
        self.assertEqual(ref2.key, cid_a)

    def test_ui_style_cjk_wrapping_and_typo_block(self) -> None:
        import tkinter as tk
        from tkinter import font as tkfont
        from plannote import ui_style

        # 编号要点整理：多条编号自动分段（支持空格与中文分号/全角括号/点号），普通单句与版本号保持不动
        structured = ui_style.format_structured_points("已完成改造：1) 统一内核 2) 精简脚本")
        self.assertEqual(structured.splitlines(), ["已完成改造：", "1) 统一内核", "2) 精简脚本"])
        structured_semi = ui_style.format_structured_points("采用主动研讨：1) 沉淀二级解释；2) 后续优先复用；3) 保持单盘主视图")
        self.assertEqual(
            structured_semi.splitlines(),
            ["采用主动研讨：", "1) 沉淀二级解释；", "2) 后续优先复用；", "3) 保持单盘主视图"],
        )
        structured_dot = ui_style.format_structured_points("最终待拍板方案：1. 入口放顶栏；2. 点击展开研讨抽屉")
        self.assertEqual(
            structured_dot.splitlines(),
            ["最终待拍板方案：", "1. 入口放顶栏；", "2. 点击展开研讨抽屉"],
        )
        self.assertEqual(ui_style.format_structured_points("普通一句话不要拆分"), "普通一句话不要拆分")
        self.assertEqual(
            ui_style.format_structured_points("版本从 1.2 升到 2.0 保持向后兼容"),
            "版本从 1.2 升到 2.0 保持向后兼容",
        )

        root = tk.Tk()
        root.withdraw()
        try:
            f = tkfont.Font(root=root, family=ui_style.pick_font_family(root), size=10)
            sample = (
                "改造现有 AI 协作系统机制：从「互联网节点流水线」转向「AI 原生小创业团队」模式，"
                "发挥大语言模型主观能动性，支持上下级积极反馈与减法决策，防止系统与产物过度膨胀。"
            )
            for max_px in (260, 340, 420):
                lines = ui_style.wrap_cjk_latin(sample, f, max_px)
                self.assertEqual("".join(lines).replace(" ", ""), sample.replace(" ", ""))
                for ln in lines:
                    self.assertLessEqual(f.measure(ln), max_px)
                    self.assertNotIn(ln[0], "，。！？、：；）》」』】")
                    self.assertNotIn(ln[-1], "（【《「『")

            # 超长无空格英文 URL 也必须安全切分，不能撑破 max_px
            long_url = "https://example.com/very/long/path/without/any/spaces/at/all/1234567890"
            url_lines = ui_style.wrap_cjk_latin(long_url, f, 200)
            self.assertGreater(len(url_lines), 1)
            for ln in url_lines:
                self.assertLessEqual(f.measure(ln), 200)

            # TypoBlock 按行精准截断与展开
            long_plan = "已完成全套改造：1) 三端全局规则统一为极简内核（Codex/DSH 保留核心能力） 2) 精简桥接脚本并同步云端成员 3) 完成全链路真实验证"
            tb = ui_style.TypoBlock(
                root,
                ui_style.format_structured_points(long_plan),
                max_lines=2,
                initial_width=240,
            )
            self.assertTrue(tb.is_truncated)
            self.assertEqual(int(tb.cget("height")), 2)
            tb.set_expanded(True)
            self.assertGreater(int(tb.cget("height")), 2)
            self.assertIn("全链路真实验证", tb.get("1.0", "end"))
        finally:
            root.destroy()

    def test_empty_recent_view_updates_store_signature_without_flickering(self) -> None:
        import tkinter as tk
        from plannote.window_manager import WindowManager

        tid = self.store.ensure_independent(models.SessionRef("antigravity", "conv-flicker-1", "稳定渲染测试"))
        self.store.record_manual_change(tid, "plan", "首屏不再每 800ms 重绘闪烁", "修复签名未更新")

        root = tk.Tk()
        root.withdraw()
        try:
            win_mod = runpy.run_path(str(ROOT / "plannote" / "window.pyw"))
            Window = win_mod["PlanNoteWindow"]
            manager = WindowManager(root, self.store, Window)
            manager.dispatch({"action": "clear_session", "platform": "antigravity", "reason": "冷启动测试", "focus": False})
            view = manager.active
            self.assertIsNone(view.current_task_id)
            self.assertEqual(view._last_store_sig, view._current_store_signature())

            # 连续触发定时轮询：库无变化时绝不应重复调用 render_body（零闪烁）
            with mock.patch.object(view, "render_body", wraps=view.render_body) as render_spy:
                view._poll_store_updates()
                view._poll_store_updates()
                self.assertEqual(render_spy.call_count, 0)

                # 后台新增/修改记录后，应仅刷新 1 次并同步最新签名
                self.store.record_manual_change(tid, "next", "后台新增下一步", "验证增量刷新")
                view._poll_store_updates()
                self.assertEqual(render_spy.call_count, 1)
                view._poll_store_updates()
                self.assertEqual(render_spy.call_count, 1)

            for page in list(manager.pages.values()):
                page.close()
        finally:
            root.destroy()

    def test_antigravity_cold_uia_wakeup_retries_and_warm_has_zero_sleep(self) -> None:
        from plannote.detect import antigravity as ag

        cid = "33333333-3333-3333-3333-333333333333"
        url = f"https://127.0.0.1:61445/c/{cid}"
        ready_doc = {"cid": cid, "url": url, "name": "对话 - Antigravity", "visible": True, "area": 1000 * 700}
        cold_zero_doc = {"cid": cid, "url": url, "name": "对话 - Antigravity", "visible": True, "area": 0}

        # 1) 冷启动：第 1 次空树，第 2 次矩形暂为 0，第 3 次就绪 -> 自动重试命中
        with (
            mock.patch.object(
                ag,
                "_read_active_uia_evidence_once",
                side_effect=[
                    ([], [], []),
                    (["对话 - Antigravity"], [url], [cold_zero_doc]),
                    (["对话 - Antigravity"], [url], [ready_doc]),
                ],
            ) as probe_mock,
            mock.patch.object(ag, "_is_window_alive", return_value=True),
            mock.patch.object(ag.time, "sleep") as sleep_mock,
        ):
            win_texts, sess_texts, docs = ag._read_active_uia_evidence(12345, retry_delays=(0.1, 0.2, 0.3))
        self.assertEqual(probe_mock.call_count, 3)
        self.assertEqual(sleep_mock.call_count, 2)
        self.assertEqual(sess_texts, [url])
        self.assertEqual(docs[0]["area"], 1000 * 700)

        # 2) 已预热：第 1 次即就绪 -> 0 次 sleep，无任何额外延迟
        with (
            mock.patch.object(
                ag,
                "_read_active_uia_evidence_once",
                return_value=(["对话 - Antigravity"], [url], [ready_doc]),
            ) as warm_mock,
            mock.patch.object(ag.time, "sleep") as warm_sleep,
        ):
            _, warm_sess, _ = ag._read_active_uia_evidence(12345, retry_delays=(0.1, 0.2))
        self.assertEqual(warm_mock.call_count, 1)
        self.assertEqual(warm_sleep.call_count, 0)
        self.assertEqual(warm_sess, [url])

    def test_empty_ledger_prompts_initial_fill_and_does_not_silently_drop_next_turn(self) -> None:
        tid = self.store.ensure_independent(
            models.SessionRef("antigravity", "conv-empty-init", "新绑定空白便签")
        )

        # 第 1 次注入：三项全空，应给出明确的首次建档约定，而非「无实质变化不必调用」
        out1 = ai_bridge.handle_antigravity_hook(
            {
                "hookEventName": "PreInvocation",
                "conversationId": "conv-empty-init",
                "invocationNum": 1,
                "initialNumSteps": 10,
            },
            store=self.store,
        )
        msg1 = out1["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("首次建档约定", msg1)
        self.assertIn('--purpose "..."', msg1)
        self.assertNotIn("无实质变化不必调用", msg1)

        # 第 2~4 次若仍为空且步数跨度小，不得静默跳过，应发 2 行「待首次建档」提醒
        for step in (12, 14, 16):
            out = ai_bridge.handle_antigravity_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-empty-init",
                    "invocationNum": 1,
                    "initialNumSteps": step,
                },
                store=self.store,
            )
            msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("方案便签待首次建档", msg)
            self.assertIn('--purpose "..."', msg)

        # 超过连续提醒上限后退避静默，避免纯闲聊刷屏
        out_backoff = ai_bridge.handle_antigravity_hook(
            {
                "hookEventName": "PreInvocation",
                "conversationId": "conv-empty-init",
                "invocationNum": 1,
                "initialNumSteps": 18,
            },
            store=self.store,
        )
        self.assertEqual(out_backoff, {})

        # 一旦 AI 写入内容，立即恢复非空总账与正常去重逻辑
        ai_bridge.apply_ai_update(
            self.store,
            "antigravity",
            "conv-empty-init",
            {"purpose": "梳理观星台闭环", "plan": "主动研讨沉淀二级解释", "next": "确认三层结构"},
        )
        out_filled = ai_bridge.handle_antigravity_hook(
            {
                "hookEventName": "PreInvocation",
                "conversationId": "conv-empty-init",
                "invocationNum": 1,
                "initialNumSteps": 20,
            },
            store=self.store,
        )
        msg_filled = out_filled["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("梳理观星台闭环", msg_filled)
        self.assertIn("最终版待拍板方案", msg_filled)
        self.assertIn("纯寒暄或无新收敛时不必调用", msg_filled)

        # 非空且步数跨度小（< 6 步）时静默跳过，避免紧邻回合刷屏
        self.assertEqual(
            ai_bridge.handle_antigravity_hook(
                {
                    "hookEventName": "PreInvocation",
                    "conversationId": "conv-empty-init",
                    "invocationNum": 1,
                    "initialNumSteps": 22,
                },
                store=self.store,
            ),
            {},
        )

        # 围绕某方案细节连续讨论 2~3 轮（跨度达到 6 步）后，唤醒 2 行轻提醒，促使总结最终版待拍板方案
        out_discuss = ai_bridge.handle_antigravity_hook(
            {
                "hookEventName": "PreInvocation",
                "conversationId": "conv-empty-init",
                "invocationNum": 1,
                "initialNumSteps": 20 + ai_bridge.ANTIGRAVITY_RESEND_STEP_DELTA,
            },
            store=self.store,
        )
        msg_discuss = out_discuss["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("方案便签未变更", msg_discuss)
        self.assertIn("最终版待拍板方案", msg_discuss)
        self.assertIn("update --platform antigravity --key conv-empty-init", msg_discuss)

        # 即使三栏均接近上限，完整上下文也不得截断 update 命令
        self.store.record_manual_change(tid, "purpose", "目" * 320, "长文本测试")
        self.store.record_manual_change(tid, "plan", "方" * 540, "长文本测试")
        self.store.record_manual_change(tid, "next", "步" * 320, "长文本测试")
        long_ctx = ai_bridge.build_context_text(self.store, "antigravity", "conv-empty-init") or ""
        self.assertLessEqual(len(long_ctx), ai_bridge.MAX_CONTEXT_CHARS)
        self.assertIn("update --platform antigravity --key conv-empty-init", long_ctx)

        # Codex 侧空白便签第二轮也应给出「待首次建档」而非「未变更」
        self.store.ensure_independent(models.SessionRef("codex", "thr-empty-init", "Codex 空白便签"))
        c1 = ai_bridge.handle_codex_hook(
            {"hook_event_name": "UserPromptSubmit", "session_id": "thr-empty-init"},
            store=self.store,
        )
        self.assertIn("首次建档约定", c1["hookSpecificOutput"]["additionalContext"])
        self.assertIn("最终版待拍板方案", c1["hookSpecificOutput"]["additionalContext"])
        c2 = ai_bridge.handle_codex_hook(
            {"hook_event_name": "UserPromptSubmit", "session_id": "thr-empty-init"},
            store=self.store,
        )
        self.assertIn("方案便签待首次建档", c2["hookSpecificOutput"]["additionalContext"])


if __name__ == "__main__":
    unittest.main()
