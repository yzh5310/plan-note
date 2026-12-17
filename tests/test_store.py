"""Store 数据核心、路径隔离与 window.pyw 无头逻辑自动化测试。"""
from __future__ import annotations

import importlib
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from plannote import models, paths  # noqa: E402
from plannote.store import Store  # noqa: E402


def _load_window_module():
    spec = importlib.util.spec_from_file_location(
        "plannote_window", ROOT / "plannote" / "window.pyw"
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class StoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self._old_env = os.environ.get("CROSS_PLAN_NOTE_DATA")
        os.environ["CROSS_PLAN_NOTE_DATA"] = self.tmpdir.name
        importlib.reload(paths)
        self.db_path = paths.DB
        self.store = Store()

    def tearDown(self) -> None:
        self.store.close()
        if self._old_env is None:
            os.environ.pop("CROSS_PLAN_NOTE_DATA", None)
        else:
            os.environ["CROSS_PLAN_NOTE_DATA"] = self._old_env
        importlib.reload(paths)
        self.tmpdir.cleanup()

    def test_two_tasks_in_same_project_are_isolated(self) -> None:
        """验收第 1 条：同项目下双任务完全隔离，互不串改。"""
        pid = self.store.create_project("跨平台便签")
        t1 = self.store.create_task(pid, "任务A", purpose="目标A")
        t2 = self.store.create_task(pid, "任务B", purpose="目标B")

        self.store.bind_session(
            t1,
            models.SessionRef(
                platform="codex", key="thr_a", label="Codex 会话 A", link="codex://threads/thr_a"
            ),
        )
        self.store.bind_session(
            t2,
            models.SessionRef(
                platform="codex", key="thr_b", label="Codex 会话 B", link="codex://threads/thr_b"
            ),
        )

        self.store.record_change(
            t1,
            models.Change(
                field="plan",
                before=None,
                after="方案A1",
                reason="A的理由",
                quote="采用方案A1",
                turn_id="turn-a1",
            ),
            platform="codex",
            session_key="thr_a",
        )
        self.store.record_change(
            t2,
            models.Change(
                field="plan",
                before=None,
                after="方案B1",
                reason="B的理由",
                quote="采用方案B1",
                turn_id="turn-b1",
            ),
            platform="codex",
            session_key="thr_b",
        )

        task1 = self.store.get_task(t1)
        task2 = self.store.get_task(t2)
        assert task1 is not None and task2 is not None
        self.assertEqual(task1["purpose"], "目标A")
        self.assertEqual(task1["plan"], "方案A1")
        self.assertEqual(task2["purpose"], "目标B")
        self.assertEqual(task2["plan"], "方案B1")
        self.assertEqual(len(self.store.list_changes(t1)), 1)
        self.assertEqual(len(self.store.list_changes(t2)), 1)

    def test_single_task_aggregates_multiple_platforms(self) -> None:
        """验收第 1 条：单任务汇聚多个平台的会话与演变记录。"""
        pid = self.store.create_project("统一项目")
        tid = self.store.create_task(pid, "跨端重构")

        self.store.bind_session(
            tid,
            models.SessionRef(
                platform="codex", key="thr_1", label="Codex", link="codex://threads/thr_1"
            ),
        )
        self.store.bind_session(
            tid,
            models.SessionRef(
                platform="antigravity",
                key="conv_1",
                label="Antigravity",
                link=None,
                link_note="Antigravity 暂不支持直链；会话 ID conv_1",
            ),
        )
        self.store.bind_session(
            tid,
            models.SessionRef(
                platform="multica",
                key="DEMO-4",
                label="Multica DEMO-4",
                link="https://multica.ai/issues/DEMO-4",
            ),
        )

        self.store.record_change(
            tid,
            models.Change(
                field="purpose",
                before=None,
                after="实现四平台方案串联",
                reason="统一工作流",
                quote="实现四平台方案串联",
                turn_id="t1",
            ),
            platform="codex",
            session_key="thr_1",
        )
        self.store.record_change(
            tid,
            models.Change(
                field="plan",
                before=None,
                after="改为独立读取器",
                reason="避免修改各工具 Hook",
                quote="改为独立读取器",
                turn_id="t2",
            ),
            platform="antigravity",
            session_key="conv_1",
        )
        self.store.record_change(
            tid,
            models.Change(
                field="next",
                before=None,
                after="补充自动化测试",
                reason=None,
                quote="补充自动化测试",
                turn_id="c3",
            ),
            platform="multica",
            session_key="DEMO-4",
        )

        task = self.store.get_task(tid)
        assert task is not None
        self.assertEqual(len(task["sessions"]), 3)
        self.assertEqual(task["purpose"], "实现四平台方案串联")
        self.assertEqual(task["plan"], "改为独立读取器")
        self.assertEqual(task["next"], "补充自动化测试")

        timeline = self.store.list_changes(tid)
        self.assertEqual([c["platform"] for c in timeline], ["codex", "antigravity", "multica"])
        self.assertEqual(
            timeline[1]["source_link_note"],
            "Antigravity 暂不支持直链；会话 ID conv_1",
        )

    def test_session_unique_ownership_prevents_cross_contamination(self) -> None:
        """(platform, session_key) 唯一归属，禁止未经允许串记到另一任务。"""
        pid = self.store.create_project("P")
        t1 = self.store.create_task(pid, "T1")
        t2 = self.store.create_task(pid, "T2")
        sess = models.SessionRef(platform="deepseek", key="s1", label="DSH")
        self.store.bind_session(t1, sess)

        with self.assertRaises(ValueError):
            self.store.bind_session(t2, sess)

        with self.assertRaises(ValueError):
            self.store.record_change(
                t2,
                models.Change("plan", None, "误写入", None, "误写入", "u1"),
                platform="deepseek",
                session_key="s1",
            )

    def test_two_plan_changes_and_timeline_fields(self) -> None:
        """验收第 4 条修订：两次方案变化后，目的/当前方案/下一步与时间线一致。"""
        pid = self.store.create_project("P")
        tid = self.store.create_task(pid, "T", purpose="最初目的")
        self.store.bind_session(tid, models.SessionRef("codex", "thr_tl", "TL"))
        self.store.record_change(
            tid,
            models.Change("plan", None, "第一版方案：轮询 Hook", "沿用旧思路", "轮询 Hook", "t1"),
            platform="codex",
            session_key="thr_tl",
        )
        self.store.record_change(
            tid,
            models.Change("plan", "第一版方案：轮询 Hook", "第二版方案：统一读取器", "省额度且免改配置", "统一读取器", "t2"),
            platform="codex",
            session_key="thr_tl",
        )
        self.store.record_change(
            tid,
            models.Change("next", None, "交付 Stage 1 并交复核", None, "交付 Stage 1", "t3"),
            platform="codex",
            session_key="thr_tl",
        )

        task = self.store.get_task(tid)
        assert task is not None
        self.assertEqual(task["purpose"], "最初目的")
        self.assertEqual(task["plan"], "第二版方案：统一读取器")
        self.assertEqual(task["next"], "交付 Stage 1 并交复核")

        timeline = self.store.list_changes(tid)
        self.assertEqual(len(timeline), 3)
        self.assertEqual(timeline[0]["after_text"], "第一版方案：轮询 Hook")
        self.assertEqual(timeline[1]["before_text"], "第一版方案：轮询 Hook")
        self.assertEqual(timeline[1]["after_text"], "第二版方案：统一读取器")
        self.assertIsNone(timeline[2]["reason"])

    def test_auto_change_immediate_effect_and_empty_reason(self) -> None:
        """验收第 5 条：自动记录默认「未经检查」且立即生效；空原因存 None。"""
        pid = self.store.create_project("P")
        tid = self.store.create_task(pid, "T")
        self.store.bind_session(tid, models.SessionRef("codex", "thr_auto", "Auto"))
        cid = self.store.record_change(
            tid,
            models.Change("plan", None, "自动方案X", "   ", "自动方案X", "t1"),
            platform="codex",
            session_key="thr_auto",
            is_auto=True,
        )
        ch = self.store.get_change(cid)
        task = self.store.get_task(tid)
        assert ch is not None and task is not None
        self.assertEqual(ch["review_state"], "未经检查")
        self.assertIsNone(ch["reason"])
        self.assertEqual(task["plan"], "自动方案X")

    def test_correct_change_preserves_original_and_recomputes(self) -> None:
        """验收第 5 条：修正留痕，保留原自动记录内容并重算当前字段。"""
        pid = self.store.create_project("P")
        tid = self.store.create_task(pid, "T")
        self.store.bind_session(tid, models.SessionRef("codex", "thr_corr", "Corr"))
        cid = self.store.record_change(
            tid,
            models.Change("plan", None, "原始误识别方案", None, "原始误识别方案", "t1"),
            platform="codex",
            session_key="thr_corr",
        )
        updated = self.store.correct_change(cid, "人工修正后方案", "原文其实说的是局部替换")
        task = self.store.get_task(tid)
        assert task is not None
        self.assertEqual(updated["review_state"], "已修正")
        self.assertEqual(updated["after_text"], "原始误识别方案")
        self.assertEqual(updated["corrected_after"], "人工修正后方案")
        self.assertEqual(updated["effective_after"], "人工修正后方案")
        self.assertEqual(updated["review_note"], "原文其实说的是局部替换")
        self.assertEqual(task["plan"], "人工修正后方案")

    def test_withdraw_change_rolls_back_and_keeps_trace(self) -> None:
        """验收第 5 条：撤回后当前方案回退到上一有效记录或初始值，且保留撤回痕迹。"""
        pid = self.store.create_project("P")
        tid = self.store.create_task(pid, "T", plan="初始方案P0")
        self.store.bind_session(tid, models.SessionRef("codex", "thr_wd", "WD"))
        c1 = self.store.record_change(
            tid,
            models.Change("plan", "初始方案P0", "方案P1", "第一步", "方案P1", "t1"),
            platform="codex",
            session_key="thr_wd",
        )
        self.store.confirm_change(c1)
        c2 = self.store.record_change(
            tid,
            models.Change("plan", "方案P1", "误记方案P2", None, "误记方案P2", "t2"),
            platform="codex",
            session_key="thr_wd",
        )
        self.assertEqual(self.store.get_task(tid)["plan"], "误记方案P2")

        w2 = self.store.withdraw_change(c2, "AI 理解错了，实际没改")
        self.assertEqual(w2["review_state"], "已撤回")
        self.assertEqual(w2["review_note"], "AI 理解错了，实际没改")
        self.assertEqual(self.store.get_task(tid)["plan"], "方案P1")

        # 再把 c1 也撤回，应回退到初始值
        self.store.withdraw_change(c1, "也撤回")
        self.assertEqual(self.store.get_task(tid)["plan"], "初始方案P0")
        timeline = self.store.list_changes(tid)
        self.assertEqual(len(timeline), 2)
        self.assertTrue(all(c["review_state"] == "已撤回" for c in timeline))

    def test_unbound_rebound_session_cannot_write_auto_changes(self) -> None:
        """从未绑定、解绑后、重绑后的会话均不得向原任务写入自动结果。"""
        pid = self.store.create_project("P")
        t_a = self.store.create_task(pid, "任务A")
        t_b = self.store.create_task(pid, "任务B")
        ch = models.Change("plan", None, "越权方案", None, "越权方案", "t1")

        # 1. 从未绑定
        with self.assertRaises(ValueError):
            self.store.record_change(t_a, ch, platform="codex", session_key="thr_never", is_auto=True)

        # 2. 绑定 A 后解绑，再向 A 和 B 提交自动结果均被拒绝
        sess = models.SessionRef("codex", "thr_unb", "Unb")
        self.store.bind_session(t_a, sess)
        self.assertTrue(self.store.unbind_session("codex", "thr_unb"))
        with self.assertRaises(ValueError):
            self.store.record_change(t_a, ch, platform="codex", session_key="thr_unb", is_auto=True)
        with self.assertRaises(ValueError):
            self.store.record_change(t_b, ch, platform="codex", session_key="thr_unb", is_auto=True)

        # 3. 绑定 A 后重绑到 B，向 A 提交旧结果被拒绝
        self.store.bind_session(t_a, sess)
        self.store.bind_session(t_b, sess, rebind=True)
        with self.assertRaises(ValueError):
            self.store.record_change(t_a, ch, platform="codex", session_key="thr_unb", is_auto=True)
        self.assertEqual(self.store.get_task(t_a)["plan"], "")

    def test_confirm_state_transitions_and_stale_operations(self) -> None:
        """确认不得覆盖已修正值，也不得恢复已撤回的误记。"""
        pid = self.store.create_project("P")
        tid = self.store.create_task(pid, "T", plan="初始")
        self.store.bind_session(tid, models.SessionRef("codex", "thr_st", "ST"))
        c1 = self.store.record_change(
            tid,
            models.Change("plan", "初始", "误记A", None, "误记A", "t1"),
            platform="codex",
            session_key="thr_st",
        )
        self.store.correct_change(c1, "人工修正B", "纠正")
        with self.assertRaises(ValueError):
            self.store.confirm_change(c1)
        self.assertEqual(self.store.get_task(tid)["plan"], "人工修正B")

        c2 = self.store.record_change(
            tid,
            models.Change("plan", "人工修正B", "误记C", None, "误记C", "t2"),
            platform="codex",
            session_key="thr_st",
        )
        self.store.withdraw_change(c2, "撤回误记C")
        self.assertEqual(self.store.get_task(tid)["plan"], "人工修正B")
        with self.assertRaises(ValueError):
            self.store.confirm_change(c2)
        with self.assertRaises(ValueError):
            self.store.correct_change(c2, "企图修正已撤回")
        self.assertEqual(self.store.get_task(tid)["plan"], "人工修正B")

    def test_restart_persistence_full_state(self) -> None:
        """验收第 6 条：关闭并重新打开 SQLite 后所有状态完整保留。"""
        pid = self.store.create_project("持久化项目")
        tid = self.store.create_task(pid, "持久化任务", purpose="初始目的")
        self.store.bind_session(
            tid,
            models.SessionRef(platform="codex", key="thr_keep", label="持久会话", link="codex://threads/thr_keep"),
        )
        self.store.update_cursor("codex", "thr_keep", "cursor-42")
        c1 = self.store.record_change(
            tid,
            models.Change("plan", None, "持久方案", "原因", "持久方案", "t1"),
            platform="codex",
            session_key="thr_keep",
        )
        self.store.confirm_change(c1, "已核对")
        self.store.close()

        reopened = Store(self.db_path)
        try:
            task = reopened.get_task(tid)
            assert task is not None
            self.assertEqual(task["project_name"], "持久化项目")
            self.assertEqual(task["purpose"], "初始目的")
            self.assertEqual(task["plan"], "持久方案")
            sess = reopened.get_session("codex", "thr_keep")
            assert sess is not None
            self.assertEqual(sess["cursor"], "cursor-42")
            changes = reopened.list_changes(tid)
            self.assertEqual(len(changes), 1)
            self.assertEqual(changes[0]["review_state"], "已确认")
            self.assertEqual(changes[0]["review_note"], "已核对")
        finally:
            reopened.close()

    def test_forbidden_paths_rejected(self) -> None:
        """Store 必须在创建目录/建库前拒绝禁用目录及 paths.DB 之外的任意路径，保证零写入。"""
        with tempfile.TemporaryDirectory() as other_dir:
            outside_db = Path(other_dir) / "outside.sqlite"
            with self.assertRaises(RuntimeError):
                Store(outside_db)
            self.assertFalse(outside_db.exists())

        with tempfile.TemporaryDirectory() as fake_root:
            fake_forbidden = Path(fake_root) / "OldCodexPlanNote"
            non_existent_sub = fake_forbidden / "nested_data"
            with mock.patch.object(paths, "FORBIDDEN", (fake_forbidden,)):
                with mock.patch.dict(os.environ, {"CROSS_PLAN_NOTE_DATA": str(non_existent_sub)}):
                    importlib.reload(paths)
                    with mock.patch.object(paths, "FORBIDDEN", (fake_forbidden,)):
                        with self.assertRaises(RuntimeError):
                            paths.ensure_data()
                        self.assertFalse(fake_forbidden.exists())
                        self.assertFalse(non_existent_sub.exists())

                        with self.assertRaises(RuntimeError):
                            Store()
                        self.assertFalse(fake_forbidden.exists())
                        self.assertFalse(non_existent_sub.exists())

                        with self.assertRaises(RuntimeError):
                            Store(non_existent_sub / "notes.sqlite")
                        self.assertFalse(fake_forbidden.exists())
        os.environ["CROSS_PLAN_NOTE_DATA"] = self.tmpdir.name
        importlib.reload(paths)

    def test_concurrent_old_db_migration_and_note_backfill(self) -> None:
        """旧库缺少 correction_note/withdraw_note 列时，多实例并发打开必须原子迁移且不丢失历史修正说明。"""
        import sqlite3
        import threading

        with tempfile.TemporaryDirectory() as legacy_dir:
            legacy_db = Path(legacy_dir) / "notes.sqlite"
            # 构造缺少 correction_note / withdraw_note 的旧版库，并写入一条旧「已修正」记录
            conn = sqlite3.connect(legacy_db)
            conn.executescript(
                """
                CREATE TABLE projects (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    init_purpose TEXT NOT NULL DEFAULT '',
                    init_plan TEXT NOT NULL DEFAULT '',
                    init_next TEXT NOT NULL DEFAULT '',
                    purpose TEXT NOT NULL DEFAULT '',
                    plan TEXT NOT NULL DEFAULT '',
                    next TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE sessions (
                    platform TEXT NOT NULL,
                    session_key TEXT NOT NULL,
                    task_id INTEGER NOT NULL,
                    label TEXT NOT NULL DEFAULT '',
                    link TEXT,
                    link_note TEXT,
                    cursor TEXT,
                    bound_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (platform, session_key)
                );
                CREATE TABLE changes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id INTEGER NOT NULL,
                    field TEXT NOT NULL,
                    before_text TEXT,
                    after_text TEXT NOT NULL,
                    reason TEXT,
                    quote TEXT NOT NULL DEFAULT '',
                    platform TEXT,
                    session_key TEXT,
                    turn_id TEXT,
                    source_label TEXT,
                    source_link TEXT,
                    source_link_note TEXT,
                    is_auto INTEGER NOT NULL DEFAULT 1,
                    review_state TEXT NOT NULL DEFAULT '未经检查',
                    corrected_after TEXT,
                    review_note TEXT,
                    reviewed_at TEXT,
                    created_at TEXT NOT NULL
                );
                INSERT INTO projects(id, name, created_at) VALUES(1, '旧项目', '2026-11-22T00:00:00Z');
                INSERT INTO tasks(id, project_id, title, plan, created_at, updated_at)
                VALUES(1, 1, '旧任务', '修正后方案', '2026-11-22T00:00:00Z', '2026-11-22T00:00:00Z');
                INSERT INTO changes(
                    id, task_id, field, before_text, after_text, quote,
                    review_state, corrected_after, review_note, created_at
                )
                VALUES(
                    1, 1, 'plan', '旧方案', '自动方案', '自动方案',
                    '已修正', '修正后方案', '历史修正说明', '2026-11-22T00:00:00Z'
                );
                """
            )
            conn.commit()
            conn.close()

            with mock.patch.dict(os.environ, {"CROSS_PLAN_NOTE_DATA": legacy_dir}):
                importlib.reload(paths)
                barrier = threading.Barrier(4)
                errors: list[Exception] = []

                def _open_store() -> None:
                    barrier.wait()
                    try:
                        s = Store()
                        s.close()
                    except Exception as exc:
                        errors.append(exc)

                threads = [threading.Thread(target=_open_store) for _ in range(4)]
                for th in threads:
                    th.start()
                for th in threads:
                    th.join(timeout=10.0)
                self.assertEqual(errors, [])

                migrated = Store()
                try:
                    migrated.withdraw_change(1, "后来撤回")
                    ch = migrated.list_changes(1)[0]
                    self.assertEqual(ch["correction_note"], "历史修正说明")
                    self.assertEqual(ch["withdraw_note"], "后来撤回")
                finally:
                    migrated.close()
        os.environ["CROSS_PLAN_NOTE_DATA"] = self.tmpdir.name
        importlib.reload(paths)

    def test_concurrent_unbind_blocks_auto_record(self) -> None:
        """并发竞态回归：连接乙在连接甲入库前解绑会话，甲必须原子感知并拒绝写入。"""
        import sqlite3
        import threading

        pid = self.store.create_project("并发项目")
        tid = self.store.create_task(pid, "并发任务")
        self.store.bind_session(tid, models.SessionRef("codex", "thr_race", "Race"))

        # 乙先开启 BEGIN IMMEDIATE 锁住写事务，然后解绑但不立即提交
        conn_b = sqlite3.connect(self.db_path, timeout=5.0, isolation_level=None)
        conn_b.execute("BEGIN IMMEDIATE")
        conn_b.execute(
            "DELETE FROM sessions WHERE platform = 'codex' AND session_key = 'thr_race'"
        )

        errors: list[Exception] = []

        def _worker_a() -> None:
            store_a = Store()
            try:
                store_a.record_change(
                    tid,
                    models.Change("plan", None, "竞态误写入", None, "竞态误写入", "t1"),
                    platform="codex",
                    session_key="thr_race",
                    is_auto=True,
                )
            except Exception as exc:
                errors.append(exc)
            finally:
                store_a.close()

        t = threading.Thread(target=_worker_a)
        t.start()
        # 稍等让甲进入 BEGIN IMMEDIATE 等待，再由乙提交解绑
        import time
        time.sleep(0.1)
        conn_b.execute("COMMIT")
        conn_b.close()
        t.join(timeout=5.0)

        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ValueError)
        self.assertEqual(self.store.get_task(tid)["plan"], "")
        self.assertEqual(self.store.list_changes(tid), [])

    def test_concurrent_withdraw_blocks_stale_confirm(self) -> None:
        """并发竞态回归：连接乙撤回误记后，连接甲的旧确认不得把记录恢复为已确认。"""
        import sqlite3
        import threading
        import time

        pid = self.store.create_project("并发项目2")
        tid = self.store.create_task(pid, "并发任务2", plan="初始")
        self.store.bind_session(tid, models.SessionRef("codex", "thr_race2", "Race2"))
        cid = self.store.record_change(
            tid,
            models.Change("plan", "初始", "误记内容", None, "误记内容", "t1"),
            platform="codex",
            session_key="thr_race2",
        )

        conn_b = sqlite3.connect(self.db_path, timeout=5.0, isolation_level=None)
        conn_b.execute("BEGIN IMMEDIATE")
        conn_b.execute(
            "UPDATE changes SET review_state = '已撤回', withdraw_note = '乙撤回' WHERE id = ?",
            (cid,),
        )
        conn_b.execute("UPDATE tasks SET plan = '初始' WHERE id = ?", (tid,))

        errors: list[Exception] = []

        def _worker_a() -> None:
            store_a = Store()
            try:
                store_a.confirm_change(cid, "甲迟到的确认")
            except Exception as exc:
                errors.append(exc)
            finally:
                store_a.close()

        t = threading.Thread(target=_worker_a)
        t.start()
        time.sleep(0.1)
        conn_b.execute("COMMIT")
        conn_b.close()
        t.join(timeout=5.0)

        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ValueError)
        self.assertEqual(self.store.get_change(cid)["review_state"], "已撤回")
        self.assertEqual(self.store.get_task(tid)["plan"], "初始")

    def test_correct_then_withdraw_preserves_both_notes(self) -> None:
        """先修正再撤回时，修正说明与撤回说明均独立保留。"""
        pid = self.store.create_project("P")
        tid = self.store.create_task(pid, "T", plan="初版")
        self.store.bind_session(tid, models.SessionRef("codex", "thr_notes", "N"))
        cid = self.store.record_change(
            tid,
            models.Change("plan", "初版", "自动版", None, "自动版", "t1"),
            platform="codex",
            session_key="thr_notes",
        )
        self.store.correct_change(cid, "修正版", "修正说明A")
        ch = self.store.withdraw_change(cid, "撤回说明B")
        self.assertEqual(ch["review_state"], "已撤回")
        self.assertEqual(ch["corrected_after"], "修正版")
        self.assertEqual(ch["correction_note"], "修正说明A")
        self.assertEqual(ch["withdraw_note"], "撤回说明B")


class WindowLogicTest(unittest.TestCase):
    def test_window_module_imports_and_helpers(self) -> None:
        win = _load_window_module()
        self.assertEqual(win.format_reason(None), "未说明")
        self.assertEqual(win.format_reason("   "), "未说明")
        self.assertEqual(win.format_reason(" 性能更好 "), "性能更好")
        summary = win.format_source_summary(
            {
                "platform": "antigravity",
                "source_label": "工作区会话",
                "session_key": "conv-9",
                "turn_id": "u3",
            }
        )
        self.assertIn("Antigravity 桌面端", summary)
        self.assertIn("conv-9", summary)

    def test_window_unbound_session_clears_previous_task_context(self) -> None:
        """验收第 2 条修订：切到未关联会话时必须清空上一任务上下文并提示关联。"""
        import tkinter as tk

        win_mod = _load_window_module()
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"当前环境无法创建 Tk 窗口：{exc}")
            return

        root.withdraw()
        tmpdir = tempfile.TemporaryDirectory()
        old_env = os.environ.get("CROSS_PLAN_NOTE_DATA")
        os.environ["CROSS_PLAN_NOTE_DATA"] = tmpdir.name
        importlib.reload(paths)
        try:
            st = Store()
            pid = st.create_project("项目1")
            tid = st.create_task(pid, "任务1", purpose="秘密目的A", plan="秘密方案A")
            bound_sess = models.SessionRef(
                platform="codex", key="thr_bound", label="已关联会话", link="codex://threads/thr_bound"
            )
            st.bind_session(tid, bound_sess)

            app = win_mod.PlanNoteWindow(
                root, st, initial_session=bound_sess, listen_port=None
            )
            root.update_idletasks()
            self.assertEqual(app.current_task_id, tid)
            self.assertIsNone(app.unbound_session)

            # 切换到同平台未关联会话
            unbound_sess = models.SessionRef(
                platform="codex", key="thr_unbound", label="新开未关联会话"
            )
            app.handle_foreground_session(unbound_sess)
            root.update_idletasks()

            self.assertIsNone(app.current_task_id)
            self.assertEqual(app.unbound_session, unbound_sess)

            # 收集 body 中所有可见 Label 文本，确认上一任务内容已清空且出现未关联提示
            texts: list[str] = []

            def _collect(widget: tk.Misc) -> None:
                if isinstance(widget, tk.Label):
                    texts.append(str(widget.cget("text")))
                for child in widget.winfo_children():
                    _collect(child)

            _collect(app.body)
            joined = "\n".join(texts)
            self.assertIn("当前会话尚未关联到任何任务", joined)
            self.assertNotIn("秘密目的A", joined)
            self.assertNotIn("秘密方案A", joined)
            app.close()
        finally:
            root.destroy()
            if old_env is None:
                os.environ.pop("CROSS_PLAN_NOTE_DATA", None)
            else:
                os.environ["CROSS_PLAN_NOTE_DATA"] = old_env
            importlib.reload(paths)
            tmpdir.cleanup()

    def test_ipc_bad_payload_does_not_break_subsequent_focus(self) -> None:
        """单条坏消息（含 1e999 溢出）不得中断监听/轮询；拆包发送与 ok=false 校验必须正确。"""
        import json
        import socket
        import time
        import tkinter as tk

        win_mod = _load_window_module()
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"当前环境无法创建 Tk 窗口：{exc}")
            return

        root.withdraw()
        tmpdir = tempfile.TemporaryDirectory()
        old_env = os.environ.get("CROSS_PLAN_NOTE_DATA")
        os.environ["CROSS_PLAN_NOTE_DATA"] = tmpdir.name
        importlib.reload(paths)

        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]

        try:
            st = Store()
            pid = st.create_project("IPC项目")
            tid = st.create_task(pid, "IPC目标任务", purpose="IPC目的")
            sess = models.SessionRef("codex", "thr_ipc_ok", "合法IPC会话")
            st.bind_session(tid, sess)

            app = win_mod.PlanNoteWindow(root, st, listen_port=port)
            root.update()

            # 1. 发送缺少 key 的坏消息，send_focus_command 必须返回 False
            self.assertFalse(
                win_mod.send_focus_command(
                    {"action": "focus", "session": {"platform": "codex"}},
                    port=port,
                )
            )

            # 2. 发送 {"task_id": 1e999}，服务端必须返回 ok=false 且线程不崩溃
            with socket.create_connection(("127.0.0.1", port), timeout=1.0) as sock:
                sock.sendall(b'{"task_id":1e999}\n')
                resp = json.loads(sock.recv(1024).decode("utf-8"))
                self.assertFalse(resp["ok"])

            # 3. 拆成两次 TCP 写入发送一条合法 JSON，必须完整读取并切换成功
            part1 = b'{"action":"focus","session":{"platform":"codex",'
            part2 = b'"key":"thr_ipc_ok","label":"\xe5\x90\x88\xe6\xb3\x95IPC\xe4\xbc\x9a\xe8\xaf\x9d"}}\n'
            with socket.create_connection(("127.0.0.1", port), timeout=1.0) as sock:
                sock.sendall(part1)
                time.sleep(0.05)
                sock.sendall(part2)
                resp = json.loads(sock.recv(1024).decode("utf-8"))
                self.assertTrue(resp["ok"])

            deadline = time.time() + 1.5
            while time.time() < deadline and app.current_task_id != tid:
                root.update()
                time.sleep(0.03)
            self.assertEqual(app.current_task_id, tid)
            app.close()
        finally:
            root.destroy()
            if old_env is None:
                os.environ.pop("CROSS_PLAN_NOTE_DATA", None)
            else:
                os.environ["CROSS_PLAN_NOTE_DATA"] = old_env
            importlib.reload(paths)
            tmpdir.cleanup()

    def test_dialog_session_switch_cancels_bind(self) -> None:
        """打开新建任务并关联对话框期间若前台会话切换，必须取消关联，不得绑错对象。"""
        import tkinter as tk

        win_mod = _load_window_module()
        try:
            root = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(f"当前环境无法创建 Tk 窗口：{exc}")
            return

        root.withdraw()
        tmpdir = tempfile.TemporaryDirectory()
        old_env = os.environ.get("CROSS_PLAN_NOTE_DATA")
        os.environ["CROSS_PLAN_NOTE_DATA"] = tmpdir.name
        importlib.reload(paths)
        try:
            st = Store()
            sess_a = models.SessionRef("codex", "thr_a", "未关联A")
            sess_b = models.SessionRef("codex", "thr_b", "未关联B")
            app = win_mod.PlanNoteWindow(
                root, st, initial_session=sess_a, listen_port=None
            )
            root.update_idletasks()

            class FakeDialog:
                def __init__(self, *_args, **_kwargs) -> None:
                    # 模拟在对话框打开期间 IPC 切到了未关联会话 B
                    app.handle_foreground_session(sess_b)
                    self.project_name = "新项目"
                    self.task_title = "为A建的任务"
                    self.purpose = ""

            with mock.patch.object(win_mod, "NewTaskDialog", FakeDialog), mock.patch.object(
                win_mod.messagebox, "showwarning"
            ) as warn_mock:
                app._create_task_and_bind_unbound()

            warn_mock.assert_called_once()
            self.assertIsNone(st.get_session("codex", "thr_a"))
            self.assertIsNone(st.get_session("codex", "thr_b"))
            self.assertEqual(st.list_tasks(), [])
            app.close()
        finally:
            root.destroy()
            if old_env is None:
                os.environ.pop("CROSS_PLAN_NOTE_DATA", None)
            else:
                os.environ["CROSS_PLAN_NOTE_DATA"] = old_env
            importlib.reload(paths)
            tmpdir.cleanup()


if __name__ == "__main__":
    unittest.main()
