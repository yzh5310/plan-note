"""三个平台读取器（codex / antigravity / multica）与统一分发的单元测试。

全部使用本地临时目录与模拟接口，不联网、不调用真实 Codex / Multica、不写任何工具配置。
运行方式：`python tests\\test_collectors.py`（也兼容 pytest）。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import typing
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from plannote import collect  # noqa: E402
from plannote.collect import antigravity, codex, multica  # noqa: E402


# --------------------------------------------------------------------------- #
# Antigravity：真实文件格式的本地夹具
# --------------------------------------------------------------------------- #
class AntigravityCollectorTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.brain = Path(self._tmp.name) / "brain"
        self.session = "11111111-2222-3333-4444-555555555555"
        self.log = self.brain / self.session / ".system_generated" / "logs" / "transcript.jsonl"
        self.log.parent.mkdir(parents=True)
        self._env = mock.patch.dict(os.environ, {antigravity.BRAIN_ENV: str(self.brain)})
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def write(self, *records: dict) -> None:
        with self.log.open("a", encoding="utf-8") as fh:
            for record in records:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")

    @staticmethod
    def line(step: int, kind: str, content: str, ts: str = "2026-11-22T14:00:00Z") -> dict:
        return {"step_index": step, "type": kind, "content": content, "created_at": ts,
                "status": "DONE", "source": "USER_EXPLICIT"}

    def test_first_association_returns_empty_with_cursor(self) -> None:
        self.write(self.line(0, "USER_INPUT", "先记录这个方案"),
                   self.line(1, "PLANNER_RESPONSE", "好的，我记下来了"))
        turns, cursor = antigravity.fetch_new(self.session, None)
        self.assertEqual(turns, [])
        self.assertIsNotNone(cursor)
        self.assertEqual(json.loads(cursor), {"step": 1, "n": 1})  # 不回溯历史

    def test_empty_session_cursor_delivers_first_message_exactly_once(self) -> None:
        # 空 transcript 关联：必须返回可持久化游标，而不是 None
        self.log.touch()
        turns, cursor = antigravity.fetch_new(self.session, None)
        self.assertEqual(turns, [])
        self.assertIsNotNone(cursor)
        self.assertEqual(json.loads(cursor), {"step": 0, "n": 0})

        # 关联后出现的第一条消息：只交付一次
        self.write(self.line(0, "USER_INPUT", "关联后的第一句"))
        turns, new_cursor = antigravity.fetch_new(self.session, cursor)
        self.assertEqual([t.text for t in turns], ["关联后的第一句"])
        self.assertNotEqual(new_cursor, cursor)

        # 再读一次：无新消息，游标原样返回
        turns, same_cursor = antigravity.fetch_new(self.session, new_cursor)
        self.assertEqual(turns, [])
        self.assertEqual(same_cursor, new_cursor)

    def test_incremental_only_returns_new_messages(self) -> None:
        self.write(self.line(0, "USER_INPUT", "旧消息"),
                   self.line(1, "PLANNER_RESPONSE", "旧回复"))
        _, cursor = antigravity.fetch_new(self.session, None)
        self.write(self.line(2, "USER_INPUT", "改成先做探针", "2026-11-22T14:10:00Z"),
                   self.line(3, "PLANNER_RESPONSE", "明白，先做探针再写代码", "2026-11-22T14:10:05Z"))
        turns, new_cursor = antigravity.fetch_new(self.session, cursor)
        self.assertEqual([t.text for t in turns], ["改成先做探针", "明白，先做探针再写代码"])
        self.assertEqual([t.role for t in turns], ["user", "ai"])
        self.assertEqual(turns[0].platform, "antigravity")
        self.assertEqual(turns[0].session_key, self.session)
        self.assertEqual(turns[0].ts, "2026-11-22T14:10:00Z")
        self.assertIsNone(turns[0].link)
        self.assertEqual([t.turn_id for t in turns], ["2:0", "3:0"])
        self.assertNotEqual(new_cursor, cursor)

    def test_second_call_without_new_messages_is_empty(self) -> None:
        self.write(self.line(0, "USER_INPUT", "只有一条"))
        _, cursor = antigravity.fetch_new(self.session, None)
        turns, same_cursor = antigravity.fetch_new(self.session, cursor)
        self.assertEqual(turns, [])
        self.assertEqual(same_cursor, cursor)

    def test_ignores_tool_steps_and_blank_content(self) -> None:
        self.write(self.line(0, "GENERIC", "工具输出"),
                   self.line(1, "PLANNER_RESPONSE", "   "),
                   self.line(2, "SYSTEM_MESSAGE", "系统提示"),
                   self.line(3, "USER_INPUT", "真正的提问"))
        _, cursor = antigravity.fetch_new(self.session, None)
        turns, _ = antigravity.fetch_new(self.session, cursor)
        self.assertEqual(turns, [])

    def test_multiple_messages_in_same_step_are_not_lost(self) -> None:
        self.write(self.line(0, "USER_INPUT", "同一 step 的第一条"),
                   self.line(0, "PLANNER_RESPONSE", "同一 step 的第二条"))
        _, cursor = antigravity.fetch_new(self.session, None)
        self.assertEqual(json.loads(cursor), {"step": 0, "n": 2})
        # 同一 step 再追加一条：游标里的 n 让新消息不会被漏掉
        self.write(self.line(0, "USER_INPUT", "同一 step 的第三条"))
        turns, _ = antigravity.fetch_new(self.session, cursor)
        self.assertEqual([t.text for t in turns], ["同一 step 的第三条"])

    def test_malformed_lines_and_missing_session_are_safe(self) -> None:
        with self.log.open("a", encoding="utf-8") as fh:
            fh.write("{坏行\n\n")
        # 文件存在但全是坏行：视为“成功读取的空会话”，返回可持久化游标
        self.assertEqual(antigravity.fetch_new(self.session, None),
                         ([], antigravity._encode_cursor(0, 0)))
        # 会话根本不存在：读取失败，保留传入游标（首次关联仍是 None）
        self.assertEqual(antigravity.fetch_new("不存在的会话", None), ([], None))
        self.assertEqual(antigravity.fetch_new("不存在的会话", "老游标"), ([], "老游标"))

    def test_invalid_session_key_is_rejected(self) -> None:
        for key in ("", "..", "../x", "a/b", 'a:b'):
            self.assertEqual(antigravity.fetch_new(key, None), ([], None), key)
        self.assertIsNone(antigravity.transcript_path("..\\evil"))

    def test_broken_cursor_is_treated_as_first_association(self) -> None:
        self.write(self.line(0, "USER_INPUT", "内容"))
        turns, cursor = antigravity.fetch_new(self.session, "这不是 JSON")
        self.assertEqual(turns, [])
        self.assertEqual(json.loads(cursor), {"step": 0, "n": 1})


# --------------------------------------------------------------------------- #
# Multica：模拟 `multica issue comment list` 的 JSON 输出
# --------------------------------------------------------------------------- #
class MulticaCollectorTest(unittest.TestCase):
    def setUp(self) -> None:
        self.comments: list[dict] = []
        self.commands: list[list[str]] = []

    def call(self, cursor):
        """调用 fetch_new，同时记录底层 CLI 参数（json.dumps 结果按原样返回）。"""
        payload = json.dumps(self.comments, ensure_ascii=False)

        def fake_run(args):
            self.commands.append(list(args))
            return payload

        with mock.patch.object(multica, "_run_cli", side_effect=fake_run):
            return multica.fetch_new("DEMO-2", cursor)

    @staticmethod
    def comment(cid: str, ts: str, author: str, content: str, **extra) -> dict:
        item = {"id": cid, "created_at": ts, "author_type": author, "content": content,
                "author_id": "x", "revision": 1, "type": "comment"}
        item.update(extra)
        return item

    def test_first_association_returns_empty_and_cursor(self) -> None:
        self.comments = [self.comment("c1", "2026-11-22T10:00:00Z", "member", "需求"),
                         self.comment("c2", "2026-11-22T10:05:00Z", "agent", "收到")]
        turns, cursor = self.call(None)
        self.assertEqual(turns, [])
        self.assertEqual(json.loads(cursor), {"ts": "2026-11-22T10:05:00Z", "ids": ["c2"]})
        self.assertEqual(self.commands[0], ["issue", "comment", "list", "DEMO-2", "--output", "json", "--full"])

    def test_empty_task_cursor_delivers_first_comment_exactly_once(self) -> None:
        # 零评论任务关联：必须返回可持久化游标，而不是 None
        turns, cursor = self.call(None)
        self.assertEqual(turns, [])
        self.assertIsNotNone(cursor)
        self.assertEqual(json.loads(cursor), {"ts": "", "ids": []})

        self.comments = [self.comment("c1", "2026-11-22T10:00:00Z", "member", "关联后的第一条评论")]
        turns, new_cursor = self.call(cursor)
        self.assertEqual([t.turn_id for t in turns], ["c1"])
        self.assertEqual(json.loads(new_cursor), {"ts": "2026-11-22T10:00:00Z", "ids": ["c1"]})

        turns, same_cursor = self.call(new_cursor)
        self.assertEqual(turns, [])
        self.assertEqual(same_cursor, new_cursor)

    def test_incremental_returns_only_new_comments_in_order(self) -> None:
        self.comments = [self.comment("c1", "2026-11-22T10:00:00Z", "member", "旧需求")]
        _, cursor = self.call(None)
        self.comments.append(self.comment("c2", "2026-11-22T11:00:00Z", "agent", "新方案"))
        self.comments.append(self.comment("c3", "2026-11-22T11:01:00Z", "member", "同意，开工"))
        turns, new_cursor = self.call(cursor)
        self.assertEqual([t.turn_id for t in turns], ["c2", "c3"])
        self.assertEqual([t.role for t in turns], ["ai", "user"])
        self.assertEqual([t.text for t in turns], ["新方案", "同意，开工"])
        self.assertEqual(turns[0].platform, "multica")
        self.assertEqual(turns[0].session_key, "DEMO-2")
        self.assertIsNone(turns[0].link)
        self.assertEqual(json.loads(new_cursor),
                         {"ts": "2026-11-22T11:01:00Z", "ids": ["c3"]})

    def test_second_call_without_new_comments_is_empty(self) -> None:
        self.comments = [self.comment("c1", "2026-11-22T10:00:00Z", "member", "需求")]
        _, cursor = self.call(None)
        turns, same = self.call(cursor)
        self.assertEqual(turns, [])
        self.assertEqual(same, cursor)

    def test_same_timestamp_comments_do_not_leak_or_repeat(self) -> None:
        ts = "2026-11-22T10:00:00Z"
        self.comments = [self.comment("c1", ts, "member", "甲"),
                         self.comment("c2", ts, "agent", "乙")]
        _, cursor = self.call(None)
        self.assertEqual(json.loads(cursor), {"ts": ts, "ids": ["c1", "c2"]})
        self.comments.append(self.comment("c3", ts, "member", "丙"))
        turns, new_cursor = self.call(cursor)
        self.assertEqual([t.turn_id for t in turns], ["c3"])
        self.assertEqual(json.loads(new_cursor), {"ts": ts, "ids": ["c1", "c2", "c3"]})

    def test_deleted_newest_comment_does_not_regress_cursor(self) -> None:
        c3 = self.comment("c3", "2026-11-22T10:02:00Z", "agent", "最新结论")
        self.comments = [self.comment("c1", "2026-11-22T10:00:00Z", "member", "甲"),
                         self.comment("c2", "2026-11-22T10:01:00Z", "agent", "乙"),
                         c3]
        _, cursor = self.call(None)
        self.assertEqual(json.loads(cursor), {"ts": "2026-11-22T10:02:00Z", "ids": ["c3"]})

        # 隐藏最新评论：无新消息，游标必须原样保留（不能回退到 c2）
        c3["deleted_at"] = "2026-11-22T10:03:00Z"
        turns, same = self.call(cursor)
        self.assertEqual(turns, [])
        self.assertEqual(same, cursor)
        self.assertEqual(json.loads(same)["ts"], "2026-11-22T10:02:00Z")

        # 恢复可见：旧评论不能被当成新评论重读
        c3.pop("deleted_at")
        turns, same = self.call(cursor)
        self.assertEqual(turns, [])
        self.assertEqual(same, cursor)

    def test_same_timestamp_hide_and_restore_does_not_repeat(self) -> None:
        ts = "2026-11-22T10:00:00Z"
        second = self.comment("c2", ts, "agent", "同一秒的乙")
        self.comments = [self.comment("c1", ts, "member", "同一秒的甲"), second]
        _, cursor = self.call(None)
        self.assertEqual(json.loads(cursor), {"ts": ts, "ids": ["c1", "c2"]})

        second["deleted_at"] = "2026-11-22T10:05:00Z"
        self.assertEqual(self.call(cursor), ([], cursor))

        second.pop("deleted_at")
        self.assertEqual(self.call(cursor), ([], cursor))

    def test_same_timestamp_cursor_merges_ids_when_a_comment_temporarily_missing(self) -> None:
        # 复核场景：A、B 同一时间戳建游标；下次查询暂时没返回 B，同时新增同时间戳的 C
        ts = "2026-11-22T10:00:00Z"
        a = self.comment("c1", ts, "member", "甲")
        b = self.comment("c2", ts, "agent", "乙")
        self.comments = [a, b]
        _, cursor1 = self.call(None)
        self.assertEqual(json.loads(cursor1), {"ts": ts, "ids": ["c1", "c2"]})

        c = self.comment("c3", ts, "member", "丙")
        self.comments = [a, c]  # B 暂时缺失
        turns, cursor2 = self.call(cursor1)
        self.assertEqual([t.turn_id for t in turns], ["c3"])  # 只交付新增的 C
        # 游标必须合并历史已读 ID，而不是被 [c1,c3] 替换掉 c2
        self.assertEqual(json.loads(cursor2), {"ts": ts, "ids": ["c1", "c2", "c3"]})

        # B 恢复可见：不得被当成新评论重新交付
        self.comments = [a, b, c]
        turns, cursor3 = self.call(cursor2)
        self.assertEqual(turns, [])
        self.assertEqual(cursor3, cursor2)

    def test_system_event_after_cursor_does_not_advance_or_repeat(self) -> None:
        self.comments = [self.comment("c1", "2026-11-22T10:00:00Z", "member", "需求")]
        _, cursor = self.call(None)
        # 平台系统事件（author_type=agent、type=system）不是对话内容
        self.comments.append({"id": "s1", "created_at": "2026-11-22T10:05:00Z",
                              "author_type": "agent", "type": "system",
                              "content": "Individual quota reached"})
        turns, same = self.call(cursor)
        self.assertEqual(turns, [])
        self.assertEqual(same, cursor)

        self.comments.append(self.comment("c2", "2026-11-22T10:06:00Z", "agent", "真正的回复"))
        turns, new_cursor = self.call(cursor)
        self.assertEqual([t.turn_id for t in turns], ["c2"])
        self.assertEqual(json.loads(new_cursor), {"ts": "2026-11-22T10:06:00Z", "ids": ["c2"]})

    def test_skips_deleted_blank_and_non_conversational_comments(self) -> None:
        self.comments = [
            self.comment("c1", "2026-11-22T10:00:00Z", "member", "已删除", deleted_at="2026-11-22T10:01:00Z"),
            self.comment("c2", "2026-11-22T10:00:01Z", "agent", "   "),
            {"id": "c3", "created_at": "2026-11-22T10:00:02Z", "author_type": "system",
             "content": "Individual quota reached"},
            self.comment("c4", "2026-11-22T10:00:03Z", "member", "真正的评论"),
        ]
        turns, cursor = self.call(None)
        self.assertEqual(turns, [])
        self.assertEqual(json.loads(cursor), {"ts": "2026-11-22T10:00:03Z", "ids": ["c4"]})
        turns, _ = self.call(cursor)
        self.assertEqual(turns, [])

    def test_cli_failure_and_bad_key_are_safe(self) -> None:
        with mock.patch.object(multica, "_run_cli", side_effect=multica.MulticaCLIError("boom")):
            self.assertEqual(multica.fetch_new("DEMO-2", None), ([], None))
            self.assertEqual(multica.fetch_new("DEMO-2", "老游标"), ([], "老游标"))
        for key in ("", "--output", "a b", "-rf"):
            self.assertEqual(multica.fetch_new(key, None), ([], None), key)

    def test_cli_not_found_is_safe(self) -> None:
        with mock.patch.object(multica, "cli_path", return_value=None):
            self.assertEqual(multica.fetch_new("DEMO-2", None), ([], None))

    def test_accepts_dict_wrapper_output(self) -> None:
        wrapped = {"comments": [self.comment("c9", "2026-11-22T10:00:00Z", "agent", "包在对象里")]}
        with mock.patch.object(multica, "_run_cli", return_value=json.dumps(wrapped, ensure_ascii=False)):
            turns, cursor = multica.fetch_new("DEMO-2", None)
        self.assertEqual(turns, [])
        self.assertEqual(json.loads(cursor), {"ts": "2026-11-22T10:00:00Z", "ids": ["c9"]})

    def test_command_uses_full_mode(self) -> None:
        self.assertEqual(multica.comment_command("DEMO-2"),
                         ["issue", "comment", "list", "DEMO-2", "--output", "json", "--full"])


# --------------------------------------------------------------------------- #
# Codex：模拟 app-server 的 thread/turns/list 返回
# --------------------------------------------------------------------------- #
def codex_user(item_id: str, text: str, ms: int) -> dict:
    return {"type": "userMessage", "id": item_id,
            "content": [{"type": "text", "text": text}], "startedAtMs": ms}


def codex_ai(item_id: str, text: str, ms: int, phase: str = "final_answer") -> dict:
    return {"type": "agentMessage", "id": item_id, "text": text, "phase": phase, "startedAtMs": ms}


def codex_tool(item_id: str) -> dict:
    return {"type": "commandExecution", "id": item_id, "command": "ls"}


def codex_turn(turn_id: str, started_at: int, *items: dict) -> dict:
    return {"id": turn_id, "rootTurnId": turn_id, "startedAt": started_at,
            "status": "completed", "items": list(items)}


class FakeAppServer:
    """伪造 app-server：`responses` 为 cursor→返回体 的映射（None 为第一页）。"""

    def __init__(self, responses: dict):
        self.responses = responses
        self.calls: list[tuple[str, dict]] = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def call(self, method: str, params: dict | None = None) -> dict:
        self.calls.append((method, dict(params or {})))
        return self.responses[params.get("cursor") if params else None]


class PagedAppServer:
    """按游标偏移分页的假 app-server，可模拟上万轮积压而不预先生成所有页。"""

    def __init__(self, turns_newest_first: list[dict]):
        self.turns = turns_newest_first
        self.calls: list[tuple[str, dict]] = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def call(self, method: str, params: dict | None = None) -> dict:
        params = dict(params or {})
        self.calls.append((method, params))
        start = int(params.get("cursor") or 0)
        window = self.turns[start:start + codex.PAGE_LIMIT]
        following = start + len(window)
        next_cursor = str(following) if following < len(self.turns) else None
        return {"data": window, "nextCursor": next_cursor}


class StuckAppServer(PagedAppServer):
    """服务端始终返回同一页、游标不前进，用来验证翻页不会死循环。"""

    def call(self, method: str, params: dict | None = None) -> dict:
        params = dict(params or {})
        self.calls.append((method, params))
        return {"data": self.turns[:codex.PAGE_LIMIT], "nextCursor": "stuck"}


class FakeProcess:
    """伪造 Popen，用于验证初始化失败时的子进程回收。"""

    def __init__(self) -> None:
        self.stdin = mock.Mock()
        self.stdout = iter(())
        self.terminated = False
        self.killed = False
        self.waited = False

    def terminate(self) -> None:
        self.terminated = True

    def kill(self) -> None:
        self.killed = True

    def wait(self, timeout=None) -> int:
        self.waited = True
        return 0


class CodexCollectorTest(unittest.TestCase):
    def fake(self, pages: list[dict]):
        """pages 顺序对应第 1 页、第 2 页……（用 nextCursor 串联）。"""
        responses = {}
        for index, page in enumerate(pages):
            key = None if index == 0 else pages[index - 1].get("nextCursor")
            responses[key] = page
        server = FakeAppServer(responses)
        return mock.patch.object(codex, "_open_app_server", return_value=server), server

    def test_first_association_returns_empty_and_cursor(self) -> None:
        page = {"data": [codex_turn("t3", 1795351300,
                                    codex_user("u3", "最新提问", 1795351300100),
                                    codex_ai("a3", "最新回答", 1795351300200))],
                "nextCursor": None}
        patcher, server = self.fake([page])
        with patcher:
            turns, cursor = codex.fetch_new("thread-1", None)
        self.assertEqual(turns, [])
        self.assertEqual(json.loads(cursor), {"turn": "t3", "n": 2})
        self.assertEqual(server.calls[0][1]["threadId"], "thread-1")
        self.assertEqual(server.calls[0][1]["itemsView"], "full")

    def test_empty_thread_cursor_delivers_first_message_exactly_once(self) -> None:
        patcher, _ = self.fake([{"data": [], "nextCursor": None}])
        with patcher:
            turns, cursor = codex.fetch_new("thread-1", None)
        self.assertEqual(turns, [])
        self.assertIsNotNone(cursor)
        self.assertEqual(json.loads(cursor), {"turn": "", "n": 0})

        first_turn = codex_turn("t1", 1795350000, codex_user("u1", "关联后的第一句", 1795350000100))
        patcher, _ = self.fake([{"data": [first_turn], "nextCursor": None}])
        with patcher:
            turns, new_cursor = codex.fetch_new("thread-1", cursor)
        self.assertEqual([t.text for t in turns], ["关联后的第一句"])
        self.assertEqual(json.loads(new_cursor), {"turn": "t1", "n": 1})

        patcher, _ = self.fake([{"data": [first_turn], "nextCursor": None}])
        with patcher:
            turns, same_cursor = codex.fetch_new("thread-1", new_cursor)
        self.assertEqual(turns, [])
        self.assertEqual(same_cursor, new_cursor)

    def test_incremental_returns_only_new_messages(self) -> None:
        old = codex_turn("t1", 1795350000,
                         codex_user("u1", "旧提问", 1795350000100),
                         codex_ai("a1", "旧回答", 1795350000200))
        page = {"data": [old], "nextCursor": None}
        patcher, _ = self.fake([page])
        with patcher:
            _, cursor = codex.fetch_new("thread-1", None)

        new_turn = codex_turn("t2", 1795351300,
                              codex_user("u2", "改成先做探针", 1795351300100),
                              codex_ai("a2", "明白", 1795351300200))
        patcher, _ = self.fake([{"data": [new_turn, old], "nextCursor": None}])
        with patcher:
            turns, new_cursor = codex.fetch_new("thread-1", cursor)
        self.assertEqual([t.text for t in turns], ["改成先做探针", "明白"])
        self.assertEqual([t.role for t in turns], ["user", "ai"])
        self.assertEqual([t.turn_id for t in turns], ["u2", "a2"])
        self.assertEqual(turns[0].ts, datetime.fromtimestamp(
            1795351300.1, tz=timezone.utc).isoformat().replace("+00:00", "Z"))
        self.assertEqual(turns[0].link, "codex://threads/thread-1")
        self.assertEqual(json.loads(new_cursor), {"turn": "t2", "n": 2})

    def test_new_items_inside_the_same_cursor_turn_are_returned(self) -> None:
        newest = codex_turn("t1", 1795350000, codex_user("u1", "提问", 1795350000100))
        patcher, _ = self.fake([{"data": [newest], "nextCursor": None}])
        with patcher:
            _, cursor = codex.fetch_new("thread-1", None)
        self.assertEqual(json.loads(cursor), {"turn": "t1", "n": 1})

        newest = codex_turn("t1", 1795350000,
                            codex_user("u1", "提问", 1795350000100),
                            codex_ai("a1", "回答", 1795350000200))
        patcher, _ = self.fake([{"data": [newest], "nextCursor": None}])
        with patcher:
            turns, new_cursor = codex.fetch_new("thread-1", cursor)
        self.assertEqual([t.turn_id for t in turns], ["a1"])
        self.assertEqual(json.loads(new_cursor), {"turn": "t1", "n": 2})

    def test_second_call_without_changes_is_empty(self) -> None:
        page = {"data": [codex_turn("t1", 1795350000, codex_user("u1", "提问", 1795350000100))],
                "nextCursor": None}
        patcher, _ = self.fake([page])
        with patcher:
            _, cursor = codex.fetch_new("thread-1", None)
        patcher, _ = self.fake([page])
        with patcher:
            turns, same = codex.fetch_new("thread-1", cursor)
        self.assertEqual(turns, [])
        self.assertEqual(same, cursor)

    def test_turn_without_conversation_does_not_advance_cursor(self) -> None:
        old = codex_turn("t1", 1795350000, codex_user("u1", "提问", 1795350000100))
        patcher, _ = self.fake([{"data": [old], "nextCursor": None}])
        with patcher:
            _, cursor = codex.fetch_new("thread-1", None)

        tool_only = codex_turn("t2", 1795350100, codex_tool("e1"))
        patcher, _ = self.fake([{"data": [tool_only, old], "nextCursor": None}])
        with patcher:
            turns, same = codex.fetch_new("thread-1", cursor)
        self.assertEqual(turns, [])
        self.assertEqual(same, cursor)

    def test_ignores_tool_items_and_commentary(self) -> None:
        turn = codex_turn("t1", 1795350000,
                          codex_user("u1", "提问", 1795350000100),
                          codex_ai("c1", "过程说明", 1795350000150, phase="commentary"),
                          {"type": "reasoning", "id": "r1", "startedAtMs": 1795350000160},
                          {"type": "commandExecution", "id": "e1", "command": "ls"})
        patcher, _ = self.fake([{"data": [turn], "nextCursor": None}])
        with patcher:
            turns, _ = codex.fetch_new("thread-1", '{"turn":"t1","n":0}')
        self.assertEqual([t.turn_id for t in turns], ["u1"])

    def test_pagination_walks_back_until_cursor_turn_and_dedupes(self) -> None:
        t5 = codex_turn("t5", 1795350005, codex_user("u5", "五", 1795350005100))
        t4 = codex_turn("t4", 1795350004, codex_user("u4", "四", 1795350004100))
        t3 = codex_turn("t3", 1795350003, codex_user("u3", "三", 1795350003100))
        page1 = {"data": [t5, t4], "nextCursor": "c1"}
        page2 = {"data": [t4, t3], "nextCursor": None}
        patcher, server = self.fake([page1, page2])
        with patcher:
            turns, _ = codex.fetch_new("thread-1", json.dumps({"turn": "t3", "n": 1}))
        self.assertEqual([t.turn_id for t in turns], ["u4", "u5"])
        self.assertEqual(len(server.calls), 2)
        self.assertEqual(server.calls[1][1]["cursor"], "c1")

    def test_backlog_larger_than_one_page_is_fully_delivered(self) -> None:
        t5 = codex_turn("t5", 1795350005, codex_user("u5", "五", 1795350005100))
        t4 = codex_turn("t4", 1795350004, codex_user("u4", "四", 1795350004100))
        t3 = codex_turn("t3", 1795350003, codex_user("u3", "三", 1795350003100))
        t2 = codex_turn("t2", 1795350002, codex_user("u2", "二", 1795350002100))
        page1 = {"data": [t5, t4], "nextCursor": "c1"}
        page2 = {"data": [t4, t3], "nextCursor": "c2"}
        page3 = {"data": [t3, t2], "nextCursor": None}
        patcher, _ = self.fake([page1, page2, page3])
        with patcher:
            turns, cursor = codex.fetch_new("thread-1", json.dumps({"turn": "t2", "n": 0}))
        self.assertEqual([t.turn_id for t in turns], ["u2", "u3", "u4", "u5"])
        self.assertEqual(json.loads(cursor), {"turn": "t5", "n": 1})

    def test_empty_cursor_backlog_beyond_ten_thousand_turns_delivers_all(self) -> None:
        # 空线程关联后爆发 10,001 轮：不得因为页数上限漏掉最旧的一轮
        total = 10_001
        backlog = [
            codex_turn(f"t{i}", 1795350000 + i, codex_user(f"u{i}", f"第{i}条", 1795350000000 + i * 1000))
            for i in range(total, 0, -1)  # 新 → 旧
        ]
        server = PagedAppServer(backlog)
        with mock.patch.object(codex, "_open_app_server", return_value=server):
            turns, cursor = codex.fetch_new("thread-1", codex._encode_cursor("", 0))
        self.assertEqual(len(turns), total)
        self.assertEqual(turns[0].text, "第1条")          # 最旧的一轮没有被越过
        self.assertEqual(turns[-1].text, f"第{total}条")
        self.assertEqual([t.turn_id for t in turns[:3]], ["u1", "u2", "u3"])
        self.assertEqual(json.loads(cursor), {"turn": f"t{total}", "n": 1})
        self.assertEqual(len(server.calls), (total + codex.PAGE_LIMIT - 1) // codex.PAGE_LIMIT)

        # 第二次轮询：游标最新，只读一页且无新消息
        server = PagedAppServer(backlog)
        with mock.patch.object(codex, "_open_app_server", return_value=server):
            again, same = codex.fetch_new("thread-1", cursor)
        self.assertEqual(again, [])
        self.assertEqual(same, cursor)
        self.assertEqual(len(server.calls), 1)

    def test_real_cursor_backlog_beyond_ten_thousand_turns_delivers_all(self) -> None:
        # 已有轮次游标、积压 10,001 轮：必须完整翻页全部交付，不能每次扫描 200 页空转
        total = 10_001
        backlog = [
            codex_turn(f"t{i}", 1795350000 + i, codex_user(f"u{i}", f"第{i}条", 1795350000000 + i * 1000))
            for i in range(total, 0, -1)
        ]
        oldest = codex._encode_cursor(f"t1", 0)
        server = PagedAppServer(backlog)
        with mock.patch.object(codex, "_open_app_server", return_value=server):
            turns, cursor = codex.fetch_new("thread-1", oldest)
        self.assertEqual(len(turns), total)
        self.assertEqual(turns[0].text, "第1条")
        self.assertEqual(json.loads(cursor), {"turn": f"t{total}", "n": 1})

        server = PagedAppServer(backlog)
        with mock.patch.object(codex, "_open_app_server", return_value=server):
            again, same = codex.fetch_new("thread-1", cursor)
        self.assertEqual(again, [])
        self.assertEqual(same, cursor)
        self.assertEqual(len(server.calls), 1)

    def test_repeated_page_does_not_loop_forever(self) -> None:
        backlog = [codex_turn("t9", 1795350009, codex_user("u9", "九", 1795350009100))]
        server = StuckAppServer(backlog)
        original = codex._encode_cursor("t1", 0)
        with mock.patch.object(codex, "_open_app_server", return_value=server), \
                self.assertLogs("plannote.collect.codex", level="ERROR"):
            turns, cursor = codex.fetch_new("thread-1", original)
        self.assertEqual(turns, [])
        self.assertEqual(cursor, original)
        self.assertEqual(len(server.calls), 2)  # 第二页没有任何新轮次即停止

    def test_missing_cursor_turn_keeps_original_cursor(self) -> None:
        page = {"data": [codex_turn("t9", 1795350009, codex_user("u9", "九", 1795350009100))],
                "nextCursor": None}
        original = json.dumps({"turn": "t1", "n": 0})
        patcher, server = self.fake([page])
        with patcher, self.assertLogs("plannote.collect.codex", level="ERROR"):
            turns, cursor = codex.fetch_new("thread-1", original)
        self.assertEqual(turns, [])
        self.assertEqual(cursor, original)  # 不推进游标、可诊断
        self.assertEqual(len(server.calls), 1)

    def test_codex_unavailable_is_safe(self) -> None:
        with mock.patch.object(codex, "_open_app_server", side_effect=codex.CodexUnavailable("没装")):
            self.assertEqual(codex.fetch_new("thread-1", None), ([], None))
            self.assertEqual(codex.fetch_new("thread-1", "老游标"), ([], "老游标"))

    def test_rpc_error_and_empty_thread_are_safe(self) -> None:
        with mock.patch.object(codex, "_open_app_server", side_effect=codex.CodexRPCError("超时")):
            self.assertEqual(codex.fetch_new("thread-1", None), ([], None))
        patcher, _ = self.fake([{"data": [], "nextCursor": None}])
        with patcher:
            self.assertEqual(codex.fetch_new("thread-1", None), ([], codex._encode_cursor("", 0)))
        self.assertEqual(codex.fetch_new("", None), ([], None))

    def test_broken_cursor_is_treated_as_first_association(self) -> None:
        page = {"data": [codex_turn("t1", 1795350000, codex_user("u1", "提问", 1795350000100))],
                "nextCursor": None}
        patcher, _ = self.fake([page])
        with patcher:
            turns, cursor = codex.fetch_new("thread-1", "&&&")
        self.assertEqual(turns, [])
        self.assertEqual(json.loads(cursor), {"turn": "t1", "n": 1})

    def test_executable_falls_back_to_appx_when_path_missing(self) -> None:
        with mock.patch.dict(os.environ, {codex.EXE_ENV: ""}), \
                mock.patch("shutil.which", return_value=None), \
                mock.patch.object(codex, "_appx_glob_candidates", return_value=[]), \
                mock.patch.object(codex, "_appx_codex_from_powershell",
                                  return_value=r"C:\Program Files\WindowsApps\x\codex.exe") as fallback:
            self.assertEqual(codex.codex_executable(), r"C:\Program Files\WindowsApps\x\codex.exe")
        fallback.assert_called_once()

    def test_executable_raises_when_nothing_found(self) -> None:
        with mock.patch.dict(os.environ, {codex.EXE_ENV: ""}), \
                mock.patch("shutil.which", return_value=None), \
                mock.patch.object(codex, "_appx_glob_candidates", return_value=[]), \
                mock.patch.object(codex, "_appx_codex_from_powershell", return_value=None):
            with self.assertRaises(codex.CodexUnavailable):
                codex.codex_executable()

    def test_initialize_failure_cleans_up_child_process(self) -> None:
        process = FakeProcess()
        with mock.patch.object(codex.subprocess, "Popen", return_value=process), \
                mock.patch.object(codex, "codex_executable", return_value=r"C:\fake\codex.exe"), \
                mock.patch.object(codex._AppServer, "call", side_effect=codex.CodexRPCError("初始化失败")):
            with self.assertRaises(codex.CodexRPCError):
                with codex._AppServer():
                    pass
        self.assertTrue(process.terminated)
        self.assertTrue(process.waited)


# --------------------------------------------------------------------------- #
# 统一分发
# --------------------------------------------------------------------------- #
class DispatcherTest(unittest.TestCase):
    def test_unknown_platform_raises(self) -> None:
        with self.assertRaises(ValueError):
            collect.fetch_new("unknown", "k", None)

    def test_dispatch_calls_platform_module(self) -> None:
        sentinel = (["ok"], "cursor")
        with mock.patch.object(collect.codex, "fetch_new", return_value=sentinel) as patched:
            result = collect.fetch_new("codex", "thread-1", "c")
        self.assertEqual(result, sentinel)
        patched.assert_called_once_with("thread-1", "c")

    def test_missing_module_reports_clearly(self) -> None:
        with mock.patch.dict(collect.MODULES, {"ghost": "ghost_reader"}):
            with self.assertRaises(RuntimeError) as ctx:
                collect.fetch_new("ghost", "k", None)
        self.assertIn("尚未提供", str(ctx.exception))

    def test_return_annotation_matches_contract(self) -> None:
        from plannote.models import Turn

        hints = typing.get_type_hints(collect.fetch_new)
        self.assertEqual(hints["return"], tuple[list[Turn], str | None])

    def test_lazy_import_does_not_require_all_modules(self) -> None:
        import importlib

        importlib.reload(collect)
        self.assertEqual(collect.supported_platforms(),
                         ("codex", "antigravity", "deepseek", "multica"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
