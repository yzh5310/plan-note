"""Multica 浏览器端（任务评论）会话读取器（只读）。

数据源：本机 `multica` CLI 的只读查询
`multica issue comment list <session_key> --output json --full`（session_key 为任务 UUID 或编号如 DEMO-2）。
`--full` 是必须的：默认列表会把“已解决的讨论线程”折叠成根评论 + 结论，只有完整读取才能
保证游标基于全部评论、不漏读也不重读。
CLI 查找顺序：环境变量 `PLANNOTE_MULTICA_CLI` → `shutil.which("multica")` → 本机绝对路径。
只执行只读查询，不写任何文件、不改任务状态。

游标：不透明 JSON 字符串 `{"ts": <最新一条已读评论的 created_at>, "ids": [该时间戳下的已读评论 ID]}`，
按**全部**评论（含已删除、系统事件）建立，删除/折叠不会让游标回退；同一秒内多条评论也不会漏读或重读。
成功读取的零评论任务返回 `{"ts": "", "ids": []}`，表示“已关联、一条都还没读”，
关联后出现的第一条评论不会被当成历史吞掉。
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from ..models import Turn

PLATFORM = "multica"

log = logging.getLogger(__name__)

CLI_ENV = "PLANNOTE_MULTICA_CLI"
FALLBACK_CLI = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local")) / "Multica" / "bin" / "multica.exe"
CLI_TIMEOUT = 30

#: 只接受任务 UUID / 编号，避免把任意字符串当成命令行参数（含以 - 开头的注入风险）
SESSION_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")

#: author_type → Turn.role；其他类型（如 system 报错提示）不属于对话内容，跳过
AUTHOR_ROLES = {"member": "user", "agent": "ai"}

#: 零评论任务的可持久化游标（已关联、尚未读到任何评论）
EMPTY_CURSOR = json.dumps({"ts": "", "ids": []}, ensure_ascii=False, separators=(",", ":"))


class MulticaCLIError(RuntimeError):
    """找不到或调用失败 `multica` CLI。"""


def cli_path() -> str | None:
    """定位 multica CLI 可执行文件，找不到返回 None。"""
    override = os.environ.get(CLI_ENV)
    if override:
        candidate = Path(override)
        if candidate.is_file():
            return str(candidate)
        log.warning("PLANNOTE_MULTICA_CLI 指向的文件不存在：%s", override)
    found = shutil.which("multica")
    if found:
        return found
    if FALLBACK_CLI.is_file():
        return str(FALLBACK_CLI)
    return None


def comment_command(session_key: str) -> list[str]:
    """只读查询完整评论列表的命令行（`--full` 关闭已解决线程折叠）。"""
    return ["issue", "comment", "list", session_key, "--output", "json", "--full"]


def _run_cli(arguments: list[str]) -> str:
    """执行只读 CLI 命令并返回 stdout；失败抛 MulticaCLIError。"""
    executable = cli_path()
    if executable is None:
        raise MulticaCLIError("找不到 multica 命令行工具，无法读取 Multica 评论")
    command = [executable, *arguments]
    kwargs = {
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": CLI_TIMEOUT,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        completed = subprocess.run(command, **kwargs)
    except (OSError, subprocess.SubprocessError) as exc:
        raise MulticaCLIError(f"调用 multica 命令行失败：{exc}") from exc
    if completed.returncode != 0:
        detail = (completed.stderr or "").strip().splitlines()
        tail = detail[-1] if detail else f"退出码 {completed.returncode}"
        raise MulticaCLIError(f"multica 查询评论失败：{tail}")
    return completed.stdout or ""


def list_comments(session_key: str) -> list[dict]:
    """只读拉取某个 Multica 任务的全部评论原始记录（含已解决线程的完整讨论）。"""
    key = (session_key or "").strip()
    if not SESSION_KEY_RE.match(key):
        raise ValueError(f"Multica 会话键不合法：{session_key!r}")
    output = _run_cli(comment_command(key))
    try:
        data = json.loads(output)
    except ValueError as exc:
        raise MulticaCLIError("multica 返回的评论不是合法 JSON") from exc
    if isinstance(data, dict):
        data = data.get("comments") or data.get("data") or []
    if not isinstance(data, list):
        raise MulticaCLIError("multica 返回的评论结构无法识别")
    return [item for item in data if isinstance(item, dict)]


def _parse_ts(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _sort_key(comment: dict) -> tuple[int, datetime, str]:
    parsed = _parse_ts(comment.get("created_at"))
    # 时间戳无法解析的评论排在前面（更旧），避免它们把最新游标顶走
    return (1 if parsed else 0, parsed or datetime.min.replace(tzinfo=timezone.utc),
            str(comment.get("id") or ""))


def _encode_cursor(ts: str, ids: list[str]) -> str:
    return json.dumps({"ts": ts, "ids": ids}, ensure_ascii=False, separators=(",", ":"))


def _decode_cursor(cursor: str | None) -> tuple[str, set[str]] | None:
    if not cursor:
        return None
    try:
        data = json.loads(cursor)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    ts = data.get("ts")
    ids = data.get("ids")
    if not isinstance(ts, str):
        return None
    if not isinstance(ids, list):
        ids = []
    return ts, {str(item) for item in ids}


def _conversational(comment: dict) -> bool:
    """只保留可见的人/AI 对话评论：未删除、非系统事件、类型已知、正文非空。"""
    if comment.get("deleted_at"):
        return False
    if str(comment.get("type") or "") == "system":
        return False  # 平台系统事件（如额度报错），author_type 可能仍是 agent
    if AUTHOR_ROLES.get(str(comment.get("author_type") or "")) is None:
        return False
    content = comment.get("content")
    return isinstance(content, str) and bool(content.strip())


def _end_cursor(comments: list[dict]) -> str:
    """末尾游标：**全部**评论里最新一条的时间戳与该时间戳下的全部评论 ID。

    用全部评论（而非仅可见评论）建立游标，删除/隐藏/折叠都不会让游标回退，
    恢复可见时旧评论也不会被当成新评论重复返回。
    """
    if not comments:
        return EMPTY_CURSOR
    ordered = sorted(comments, key=_sort_key)
    last = ordered[-1]
    last_dt = _parse_ts(last.get("created_at"))
    if last_dt is None:
        # 时间戳全都无法解析：按原始字符串比较，退化但不会丢游标
        raw_ts = str(last.get("created_at") or "")
        ids = sorted(str(c.get("id") or "") for c in comments
                     if str(c.get("created_at") or "") == raw_ts)
        return _encode_cursor(raw_ts, ids)
    ts = str(last.get("created_at") or "")
    ids = sorted({
        str(c.get("id") or "")
        for c in ordered
        if _parse_ts(c.get("created_at")) == last_dt
    })
    return _encode_cursor(ts, ids)


def _advance_cursor(old_cursor: str, new_cursor: str) -> str:
    """推进游标：只允许前进，且同一时间戳下**合并**历史已读 ID。

    若新游标与旧游标时间戳相同，必须把旧游标里已读的 ID 合并进来：
    否则某条评论在本次查询里暂时缺失（折叠/隐藏）后，游标会丢掉它的 ID，
    该评论恢复可见时就会被当成新评论重新交付。
    """
    old = _decode_cursor(old_cursor)
    new = _decode_cursor(new_cursor)
    if old is None:
        return new_cursor
    if new is None:
        return old_cursor
    old_ts, old_ids = old
    new_ts, new_ids = new
    old_dt, new_dt = _parse_ts(old_ts), _parse_ts(new_ts)
    same_moment = old_ts == new_ts or (
        old_dt is not None and new_dt is not None and old_dt == new_dt
    )
    if same_moment:
        return _encode_cursor(old_ts or new_ts, sorted(old_ids | new_ids))
    if old_dt is not None and new_dt is not None:
        return new_cursor if new_dt >= old_dt else old_cursor
    if old_dt is None:
        return new_cursor
    # 新游标时间无法解析时保守保留旧游标，避免游标后退
    return old_cursor


def fetch_new(session_key: str, cursor: str | None) -> tuple[list[Turn], str | None]:
    """读取 Multica 任务在 `cursor` 之后的新评论。

    - `cursor is None`：只返回 `([], 当前末尾游标)`，不回溯历史。
    - 否则返回游标之后的新评论（按时间升序）和新游标；无新评论返回 `([], cursor)`。
    - CLI 缺失、查询失败或返回异常：安全返回 `([], cursor)`（保留传入游标），不抛错。
    """
    try:
        comments = list_comments(session_key)
    except (MulticaCLIError, ValueError) as exc:
        log.warning("Multica 评论读取失败（%s）：%s", session_key, exc)
        return [], cursor

    end = _end_cursor(comments)
    if cursor is None:
        return [], end

    start = _decode_cursor(cursor)
    if start is None:
        # 损坏的游标按首次关联处理，但绝不回溯历史
        return [], end

    last_ts, seen_ids = start
    last_dt = _parse_ts(last_ts)
    visible = sorted((c for c in comments if _conversational(c)), key=_sort_key)
    new_comments = []
    for comment in visible:
        comment_id = str(comment.get("id") or "")
        comment_dt = _parse_ts(comment.get("created_at"))
        if last_dt is not None and comment_dt is not None:
            if comment_dt < last_dt:
                continue
            if comment_dt == last_dt and comment_id in seen_ids:
                continue
        else:
            raw_ts = str(comment.get("created_at") or "")
            if raw_ts < last_ts:
                continue
            if raw_ts == last_ts and comment_id in seen_ids:
                continue
        new_comments.append(comment)

    if not new_comments:
        return [], cursor

    turns = [
        Turn(
            platform=PLATFORM,
            session_key=str(session_key),
            turn_id=str(comment.get("id") or ""),
            ts=str(comment.get("created_at") or ""),
            role=AUTHOR_ROLES[str(comment.get("author_type"))],
            text=str(comment.get("content") or "").strip(),
            link=None,
        )
        for comment in new_comments
    ]
    return turns, _advance_cursor(cursor, end)
