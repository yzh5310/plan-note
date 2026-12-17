"""Antigravity 桌面端会话读取器（只读）。

数据源：`%USERPROFILE%\\.gemini\\antigravity\\brain\\<session_key>\\.system_generated\\logs\\transcript.jsonl`
（可用环境变量 `PLANNOTE_ANTIGRAVITY_BRAIN` 覆盖 brain 根目录，便于单元测试）。

游标：不透明 JSON 字符串 `{"step": <已读到的最新 step_index>, "n": <该 step 内已读消息条数>}`。
成功读取的空会话返回 `{"step": 0, "n": 0}`（表示“已关联、一条都还没读”），
这样关联后出现的首条消息不会被当成历史吞掉。
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Iterable

from ..models import Turn

PLATFORM = "antigravity"

log = logging.getLogger(__name__)

#: transcript 中与本工具相关的对话行类型 → Turn.role
TYPE_ROLES = {"USER_INPUT": "user", "PLANNER_RESPONSE": "ai"}

BRAIN_ENV = "PLANNOTE_ANTIGRAVITY_BRAIN"
LOG_SUBPATH = Path(".system_generated") / "logs" / "transcript.jsonl"


def brain_root() -> Path:
    """brain 根目录：优先环境变量覆盖，否则用 Antigravity 默认位置。"""
    override = os.environ.get(BRAIN_ENV)
    if override:
        return Path(override).expanduser()
    home = os.environ.get("USERPROFILE") or str(Path.home())
    return Path(home) / ".gemini" / "antigravity" / "brain"


def transcript_path(session_key: str, root: str | Path | None = None) -> Path | None:
    """拼出某个会话的 transcript 路径；session_key 非法（含路径分隔符等）时返回 None。"""
    key = (session_key or "").strip()
    if not key or key in {".", ".."} or any(ch in key for ch in '\\/:*?"<>|'):
        return None
    base = Path(root) if root is not None else brain_root()
    return base / key / LOG_SUBPATH


def _encode_cursor(step: int, n: int) -> str:
    return json.dumps({"step": step, "n": n}, ensure_ascii=False, separators=(",", ":"))


def _decode_cursor(cursor: str | None) -> tuple[int, int] | None:
    """解析游标；None、空串或损坏的游标返回 None（按首次关联处理）。"""
    if not cursor:
        return None
    try:
        data = json.loads(cursor)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    step = data.get("step")
    n = data.get("n", 0)
    if not isinstance(step, int) or isinstance(step, bool) or step < 0:
        return None
    if not isinstance(n, int) or isinstance(n, bool) or n < 0:
        n = 0
    return step, n


def _iter_records(path: Path) -> Iterable[dict]:
    """逐行读 JSONL；空行与坏行跳过，不影响后续行。"""
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict):
                yield record


def _messages(records: Iterable[dict]) -> list[dict]:
    """把 transcript 中真正的对话行整理成按 step_index 升序、带 step 内序号的列表。"""
    messages = []
    for record in records:
        role = TYPE_ROLES.get(str(record.get("type") or ""))
        if role is None:
            continue
        text = record.get("content")
        if not isinstance(text, str) or not text.strip():
            continue
        step = record.get("step_index")
        if not isinstance(step, int) or isinstance(step, bool) or step < 0:
            continue
        messages.append({
            "step": step,
            "role": role,
            "text": text,
            "ts": str(record.get("created_at") or ""),
        })
    # step_index 理论上单调递增；稳定排序可容忍个别乱序行
    messages.sort(key=lambda m: m["step"])
    counters: dict[int, int] = {}
    for message in messages:
        index = counters.get(message["step"], 0)
        message["idx"] = index
        counters[message["step"]] = index + 1
    return messages


def _end_cursor(messages: list[dict]) -> str:
    """末尾游标：最后一条对话消息的 step 与该 step 内已出现的消息条数。

    空会话返回 `{"step": 0, "n": 0}`，代表“已关联、尚未读到任何消息”，
    后续出现的消息会全部作为新消息交付。
    """
    if not messages:
        return _encode_cursor(0, 0)
    last = messages[-1]
    return _encode_cursor(last["step"], last["idx"] + 1)


def fetch_new(session_key: str, cursor: str | None) -> tuple[list[Turn], str | None]:
    """读取 Antigravity 会话在 `cursor` 之后的新对话。

    - `cursor is None`：只返回 `([], 当前末尾游标)`，不回溯历史。
    - 否则返回游标之后的新消息（按时间升序）和新游标；无新消息返回 `([], cursor)`。
    - 会话不存在、文件缺失或读取异常：安全返回 `([], cursor)`（保留传入游标），不抛错。
    """
    path = transcript_path(session_key)
    if path is None:
        log.warning("Antigravity 会话键非法：%r", session_key)
        return [], cursor
    try:
        messages = _messages(_iter_records(path))
    except FileNotFoundError:
        log.warning("Antigravity 会话记录不存在：%s", path)
        return [], cursor
    except OSError as exc:
        log.warning("Antigravity 会话记录读取失败：%s（%s）", path, exc)
        return [], cursor

    end = _end_cursor(messages)
    if cursor is None:
        return [], end

    start = _decode_cursor(cursor)
    if start is None:
        # 损坏的游标按首次关联处理，但绝不回溯历史
        return [], end

    last_step, seen = start
    new_messages = [
        m for m in messages
        if m["step"] > last_step or (m["step"] == last_step and m["idx"] >= seen)
    ]
    if not new_messages:
        return [], cursor

    turns = [
        Turn(
            platform=PLATFORM,
            session_key=str(session_key),
            turn_id=f"{m['step']}:{m['idx']}",
            ts=m["ts"],
            role=m["role"],
            text=m["text"],
            link=None,
        )
        for m in new_messages
    ]
    return turns, end
