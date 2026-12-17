"""DeepSeek 桌面端（DeepSeek Harness）会话读取器（只读）。

数据源：`%USERPROFILE%\\.dsh\\sessions\\<workspace>\\<session_key>\\session.v4.jsonl.zstd`
（也兼容 `<session_key>` 省略或自带 `session-` 前缀的目录名；
 可用环境变量 `PLANNOTE_DEEPSEEK_SESSIONS` 覆盖 sessions 根目录，便于单元测试）。

依赖：`zstandard`（用于只读流式解压 `.jsonl.zstd`）。

游标：不透明 JSON 字符串 `{"seq": <已读到的最新 seq>, "n": <该 seq 内已读消息条数>}`。
空会话返回 `{"seq": 0, "n": 0}`，避免关联后出现首条消息被吞掉。
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
from typing import Iterable, Optional

from ..models import Turn

PLATFORM = "deepseek"
SESSIONS_ENV = "PLANNOTE_DEEPSEEK_SESSIONS"
SESSION_FILENAME = "session.v4.jsonl.zstd"

log = logging.getLogger(__name__)


def sessions_root() -> Path:
    """DeepSeek Harness sessions 根目录：优先环境变量覆盖，否则用默认位置。"""
    override = os.environ.get(SESSIONS_ENV)
    if override:
        return Path(override).expanduser()
    home = os.environ.get("USERPROFILE") or str(Path.home())
    return Path(home) / ".dsh" / "sessions"


def _valid_session_key(session_key: str) -> Optional[str]:
    key = (session_key or "").strip()
    if not key or key in {".", ".."} or any(ch in key for ch in '\\/:*?"<>|'):
        return None
    return key


def find_session_file(session_key: str, root: str | Path | None = None) -> Optional[Path]:
    """根据 `session_key` 查找对应的 `session.v4.jsonl.zstd` 文件。"""
    key = _valid_session_key(session_key)
    if key is None:
        return None
    base = Path(root) if root is not None else sessions_root()
    if not base.is_dir():
        return None

    candidates = [key]
    if key.startswith("session-"):
        candidates.append(key[len("session-"):])
    else:
        candidates.append(f"session-{key}")

    try:
        for ws_dir in base.iterdir():
            if not ws_dir.is_dir():
                continue
            for cand in candidates:
                target = ws_dir / cand / SESSION_FILENAME
                if target.is_file():
                    return target
    except OSError:
        return None
    return None


def _encode_cursor(seq: int, n: int) -> str:
    return json.dumps({"seq": seq, "n": n}, ensure_ascii=False, separators=(",", ":"))


def _decode_cursor(cursor: Optional[str]) -> Optional[tuple[int, int]]:
    """解析游标；None、空串或损坏的游标返回 None（按首次关联处理）。"""
    if not cursor:
        return None
    try:
        data = json.loads(cursor)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    seq = data.get("seq")
    n = data.get("n", 0)
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
        return None
    if not isinstance(n, int) or isinstance(n, bool) or n < 0:
        n = 0
    return seq, n


def _decompress_lines(path: Path) -> list[str]:
    """只读解压 `session.v4.jsonl.zstd` 并按 `\\n` 切分（避免 `splitlines()` 误切 JSON 内 Unicode 行分隔符）。"""
    import zstandard as zstd

    with path.open("rb") as fh:
        dctx = zstd.ZstdDecompressor()
        with dctx.stream_reader(fh) as reader:
            chunks: list[bytes] = []
            while True:
                chunk = reader.read(65536)
                if not chunk:
                    break
                chunks.append(chunk)
    raw = b"".join(chunks).decode("utf-8", errors="replace")
    return [line for line in raw.split("\n") if line.strip()]


def _iter_records(path: Path) -> Iterable[dict]:
    for line in _decompress_lines(path):
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            yield record


def read_session_title(path: Path) -> Optional[str]:
    """从 `session.v4.jsonl.zstd` 只读提取最新的 `session/title` 标题。"""
    title: Optional[str] = None
    try:
        for record in _iter_records(path):
            if record.get("type") == "session/title":
                t = (record.get("data") or {}).get("title")
                if isinstance(t, str) and t.strip():
                    title = t.strip()
    except Exception:
        return None
    return title


def _ms_to_iso(value: object) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        try:
            dt = datetime.fromtimestamp(value / 1000.0, tz=timezone.utc)
            return dt.isoformat().replace("+00:00", "Z")
        except (OSError, OverflowError, ValueError):
            return ""
    if isinstance(value, str):
        return value
    return ""


def _extract_text_parts(parts: object) -> str:
    if not isinstance(parts, list):
        return ""
    texts: list[str] = []
    for part in parts:
        if isinstance(part, dict) and part.get("type") == "text":
            t = part.get("text")
            if isinstance(t, str) and t:
                texts.append(t)
    return "\n".join(texts).strip()


def _messages(records: Iterable[dict]) -> list[dict]:
    """提取真正的对话消息（user/message 与 assistant/message），按 seq 升序排列。"""
    messages: list[dict] = []
    for record in records:
        rtype = record.get("type")
        seq = record.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool) or seq < 0:
            continue
        data = record.get("data")
        if not isinstance(data, dict):
            continue

        if rtype == "user/message":
            text = _extract_text_parts(data.get("content"))
            role = "user"
        elif rtype == "assistant/message":
            msg = data.get("message")
            if not isinstance(msg, dict):
                continue
            text = _extract_text_parts(msg.get("content"))
            role = "ai"
        else:
            continue

        if not text:
            continue

        messages.append({
            "seq": seq,
            "role": role,
            "text": text,
            "ts": _ms_to_iso(record.get("time")),
        })

    messages.sort(key=lambda m: m["seq"])
    counters: dict[int, int] = {}
    for m in messages:
        idx = counters.get(m["seq"], 0)
        m["idx"] = idx
        counters[m["seq"]] = idx + 1
    return messages


def _end_cursor(messages: list[dict]) -> str:
    if not messages:
        return _encode_cursor(0, 0)
    last = messages[-1]
    return _encode_cursor(last["seq"], last["idx"] + 1)


def fetch_new(session_key: str, cursor: Optional[str]) -> tuple[list[Turn], Optional[str]]:
    """读取 DeepSeek 会话在 `cursor` 之后的新对话。

    - `cursor is None`：只返回 `([], 当前末尾游标)`，不回溯历史。
    - 否则返回游标之后的新消息（按 seq 升序）和新游标；无新消息返回 `([], cursor)`。
    - 会话不存在、文件缺失或读取异常：安全返回 `([], cursor)`，不抛错。
    """
    if _valid_session_key(session_key) is None:
        log.warning("DeepSeek 会话键非法：%r", session_key)
        return [], cursor

    path = find_session_file(session_key)
    if path is None:
        log.warning("DeepSeek 会话记录不存在：%s", session_key)
        return [], cursor

    try:
        messages = _messages(_iter_records(path))
    except ImportError as exc:
        log.warning("缺少 zstandard 依赖，无法读取 DeepSeek 会话：%s", exc)
        return [], cursor
    except (FileNotFoundError, OSError, Exception) as exc:
        log.warning("DeepSeek 会话记录读取失败：%s（%s）", path, exc)
        return [], cursor

    end = _end_cursor(messages)
    if cursor is None:
        return [], end

    start = _decode_cursor(cursor)
    if start is None:
        return [], end

    last_seq, seen = start
    new_messages = [
        m for m in messages
        if m["seq"] > last_seq or (m["seq"] == last_seq and m["idx"] >= seen)
    ]
    if not new_messages:
        return [], cursor

    turns = [
        Turn(
            platform=PLATFORM,
            session_key=str(session_key),
            turn_id=f"{m['seq']}:{m['idx']}",
            ts=m["ts"],
            role=m["role"],
            text=m["text"],
            link=None,
        )
        for m in new_messages
    ]
    return turns, end
