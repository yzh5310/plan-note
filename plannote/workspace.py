"""只读解析并规范化跨平台会话的工作空间与展示信息（绝不修改外部平台库）。"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Iterable, Optional
from urllib.parse import unquote, urlparse

from . import models

_CACHE_TTL_SECONDS = 8.0
_ag_cache: tuple[float, dict[str, str]] = (0.0, {})
_codex_cache: tuple[float, dict[str, str]] = (0.0, {})
_dsh_cache: tuple[float, dict[str, str]] = (0.0, {})

PLATFORM_ORDER = ("antigravity", "codex", "deepseek", "multica", "manual")
PLATFORM_SHORT_NAMES = {
    "antigravity": "Antigravity",
    "codex": "Codex",
    "deepseek": "DeepSeek",
    "multica": "Multica",
    "manual": "手动便签",
}


def normalize_workspace_path(raw: Optional[str]) -> str:
    """将 URI、Windows 扩展路径或普通目录规整为可读本地路径。"""
    if not raw or not isinstance(raw, str):
        return ""
    text = raw.strip()
    if not text:
        return ""
    if text.startswith("["):
        try:
            arr = json.loads(text)
            if isinstance(arr, list):
                for item in arr:
                    if isinstance(item, str) and item.strip():
                        text = item.strip()
                        break
        except (ValueError, TypeError):
            pass
    if text.lower().startswith("file://"):
        parsed = urlparse(text)
        decoded = unquote(parsed.path or "")
        # /d:/foo -> D:\foo
        if len(decoded) >= 3 and decoded[0] == "/" and decoded[2] == ":":
            decoded = decoded[1:]
        text = decoded
    if text.startswith("\\\\?\\"):
        text = text[4:]
    text = text.replace("/", "\\").rstrip("\\")
    if len(text) == 2 and text[1] == ":":
        text = text[0].upper() + ":\\"
    elif len(text) >= 2 and text[1] == ":":
        text = text[0].upper() + text[1:]
    return text


def workspace_display_name(raw_path: Optional[str]) -> str:
    """将工作空间路径转成适合分类标题展示的短名称。"""
    norm = normalize_workspace_path(raw_path)
    if not norm:
        return "未归类工作空间"
    home = normalize_workspace_path(os.environ.get("USERPROFILE") or str(Path.home()))
    if home and norm.casefold() == home.casefold():
        return f"用户主目录 ({Path(norm).name})"
    name = Path(norm).name
    if not name:
        return norm
    return name


def _truncate_visual(text: str, max_units: int) -> str:
    """按全角/半角视觉宽度截断（中文按 2 格、ASCII 按 1 格），防止窄窗右侧裁字。"""
    units = 0
    out: list[str] = []
    for ch in text:
        w = 2 if ord(ch) > 0x7F else 1
        if units + w > max_units:
            return "".join(out).rstrip() + "…"
        out.append(ch)
        units += w
    return text


def clean_display_title(raw_title: Optional[str], fallback: str = "未命名便签", max_len: int = 48) -> str:
    """清洗多行或超长标题用于列表展示（绝不修改数据库原文；max_len 按视觉半角格数计算）。"""
    text = (raw_title or "").strip()
    if not text:
        return fallback
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    joined = " · ".join(lines) if len(lines) <= 2 else " ".join(lines)
    joined = re.sub(r"\s+", " ", joined).strip()
    # 针对 Codex 导入时残留的 Markdown 注入首行做温和提纯
    if joined.startswith("# Files mentioned by the user:"):
        tail = joined[len("# Files mentioned by the user:"):].lstrip(" ·#").strip()
        joined = f"Codex 对话（{tail}）" if tail else "Codex 对话"
    return _truncate_visual(joined, max(12, max_len))


def _load_antigravity_workspaces() -> dict[str, str]:
    global _ag_cache
    now = time.monotonic()
    if now - _ag_cache[0] < _CACHE_TTL_SECONDS and _ag_cache[1]:
        return _ag_cache[1]
    base = Path(os.environ.get("PLANNOTE_ANTIGRAVITY_HOME") or (Path.home() / ".gemini" / "antigravity"))
    db = base / "conversation_summaries.db"
    result: dict[str, str] = {}
    if db.is_file():
        try:
            with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.5)) as conn:
                rows = conn.execute(
                    "SELECT conversation_id, COALESCE(workspace_uris, '') FROM conversation_summaries"
                ).fetchall()
                for cid, uris in rows:
                    if cid and uris:
                        norm = normalize_workspace_path(str(uris))
                        if norm:
                            result[str(cid).casefold()] = norm
        except (sqlite3.Error, OSError):
            pass
    _ag_cache = (now, result)
    return result


def _load_codex_workspaces() -> dict[str, str]:
    global _codex_cache
    now = time.monotonic()
    if now - _codex_cache[0] < _CACHE_TTL_SECONDS and _codex_cache[1]:
        return _codex_cache[1]
    base = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    db = base / "state_5.sqlite"
    result: dict[str, str] = {}
    if db.is_file():
        try:
            with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.5)) as conn:
                rows = conn.execute("SELECT id, COALESCE(cwd, '') FROM threads").fetchall()
                for tid, cwd in rows:
                    if tid and cwd:
                        norm = normalize_workspace_path(str(cwd))
                        if norm:
                            result[str(tid).casefold()] = norm
        except (sqlite3.Error, OSError):
            pass
    _codex_cache = (now, result)
    return result


def _decode_dsh_workspace_dir(dirname: str) -> str:
    # 例如 --C-Users-demo-- 或 --D-project-- -> C:\Users\demo / D:\project
    trimmed = dirname.strip("-")
    if not trimmed:
        return ""
    if len(trimmed) >= 2 and trimmed[0].isalpha() and trimmed[1] == "-":
        drive = trimmed[0].upper() + ":\\"
        rest = trimmed[2:].replace("-", "\\")
        return normalize_workspace_path(drive + rest)
    return trimmed


def _load_deepseek_workspaces() -> dict[str, str]:
    global _dsh_cache
    now = time.monotonic()
    if now - _dsh_cache[0] < _CACHE_TTL_SECONDS and _dsh_cache[1]:
        return _dsh_cache[1]
    base = Path(os.environ.get("DSH_HOME") or (Path.home() / ".dsh")) / "sessions"
    result: dict[str, str] = {}
    if base.is_dir():
        try:
            for ws_dir in base.iterdir():
                if not ws_dir.is_dir():
                    continue
                ws_path = _decode_dsh_workspace_dir(ws_dir.name)
                if not ws_path:
                    continue
                for sess_dir in ws_dir.iterdir():
                    if not sess_dir.is_dir():
                        continue
                    key = sess_dir.name
                    uuid_part = key[len("session-"):] if key.startswith("session-") else key
                    result[key.casefold()] = ws_path
                    result[uuid_part.casefold()] = ws_path
        except OSError:
            pass
    _dsh_cache = (now, result)
    return result


def clear_caches() -> None:
    global _ag_cache, _codex_cache, _dsh_cache
    _ag_cache = (0.0, {})
    _codex_cache = (0.0, {})
    _dsh_cache = (0.0, {})


def resolve_session_workspace(platform: str, session_key: str, stored_workspace: Optional[str] = None) -> str:
    """解析会话所属工作空间路径（优先使用已存工作空间，缺失时只读查询原平台库）。"""
    norm_stored = normalize_workspace_path(stored_workspace)
    if norm_stored:
        return norm_stored
    key_cf = (session_key or "").strip().casefold()
    if not key_cf:
        return ""
    if platform == "antigravity":
        return _load_antigravity_workspaces().get(key_cf, "")
    if platform == "codex":
        return _load_codex_workspaces().get(key_cf, "")
    if platform == "deepseek":
        return _load_deepseek_workspaces().get(key_cf, "")
    return ""


def format_relative_time(iso_text: Optional[str]) -> str:
    """将 ISO 时间格式化为紧凑直观的中文相对时间或月日时分。"""
    if not iso_text:
        return ""
    # 共同总账的 updated_at 可能是 "2026-12-02T... / 3"
    raw = str(iso_text).split(" / ", 1)[0].strip()
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return raw[:16]
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
    now = datetime.now(timezone.utc).astimezone()
    delta = (now - dt.astimezone(now.tzinfo)).total_seconds()
    if delta < 0:
        return dt.strftime("%m-%d %H:%M")
    if delta < 60:
        return "刚刚"
    if delta < 3600:
        return f"{int(delta // 60)} 分钟前"
    if delta < 86400 and dt.date() == now.date():
        return f"今天 {dt.strftime('%H:%M')}"
    if delta < 172800:
        return f"昨天 {dt.strftime('%H:%M')}"
    return dt.strftime("%m-%d %H:%M")


def classify_task_bucket(task: dict[str, Any]) -> tuple[str, str, str, str]:
    """返回 `(platform_key, platform_label, workspace_key, workspace_label)`。"""
    sessions = task.get("sessions") or []
    if not sessions:
        proj = (task.get("project_name") or "").strip()
        ws_label = proj if proj and proj != "对话便签" else "未归类"
        return ("manual", PLATFORM_SHORT_NAMES["manual"], ws_label.casefold(), ws_label)
    primary = sessions[0]
    plat = str(primary.get("platform") or "manual")
    plat_label = PLATFORM_SHORT_NAMES.get(plat, models.PLATFORM_NAMES.get(plat, plat))
    ws_path = resolve_session_workspace(plat, str(primary.get("session_key") or ""), primary.get("workspace"))
    if not ws_path:
        proj = (task.get("project_name") or "").strip()
        if proj and proj != "对话便签":
            return (plat, plat_label, proj.casefold(), proj)
        return (plat, plat_label, "_unknown", "未识别工作空间")
    return (plat, plat_label, ws_path.casefold(), workspace_display_name(ws_path))


def group_tasks_by_platform_and_workspace(tasks: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """按「平台 → 工作空间」分组，组内按最近更新时间倒序排列。"""
    buckets: dict[tuple[str, str], dict[str, Any]] = {}
    for t in tasks:
        plat_key, plat_label, ws_key, ws_label = classify_task_bucket(t)
        bkey = (plat_key, ws_key)
        bucket = buckets.get(bkey)
        if bucket is None:
            bucket = {
                "platform": plat_key,
                "platform_label": plat_label,
                "workspace_key": ws_key,
                "workspace_label": ws_label,
                "workspace_path": (
                    resolve_session_workspace(
                        plat_key,
                        str((t.get("sessions") or [{}])[0].get("session_key") or ""),
                        (t.get("sessions") or [{}])[0].get("workspace"),
                    )
                    if t.get("sessions")
                    else ""
                ),
                "tasks": [],
                "latest_at": "",
            }
            buckets[bkey] = bucket
        bucket["tasks"].append(t)
        ts = str(t.get("sort_updated_at") or t.get("updated_at") or "")
        if ts > bucket["latest_at"]:
            bucket["latest_at"] = ts

    def _plat_rank(p: str) -> int:
        try:
            return PLATFORM_ORDER.index(p)
        except ValueError:
            return len(PLATFORM_ORDER)

    # Python sort is stable: sort descending by latest_at first, then by (platform order, known workspace first)
    ordered = list(buckets.values())
    ordered.sort(key=lambda b: b["latest_at"], reverse=True)
    ordered.sort(key=lambda b: (_plat_rank(b["platform"]), 1 if b["workspace_key"] == "_unknown" else 0))

    for b in ordered:
        b["tasks"].sort(
            key=lambda x: (str(x.get("sort_updated_at") or x.get("updated_at") or ""), int(x.get("id") or 0)),
            reverse=True,
        )
    return ordered
