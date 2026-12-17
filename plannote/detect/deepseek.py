"""DeepSeek 桌面端（DeepSeek Harness）会话识别器（探针实现）。

设计原则（严格遵守红线）：
- 仅做只读探针，绝不修改 `~/.dsh/` 下任何文件。
- 严格区分「窗口级文本」（OS 窗口标题、普通 Document 标题，可能是工作区名称如 `Workspace`）
  与「会话级文本」（明确属于当前激活会话头的 UIA 控件）：
  - 窗口级文本仅允许通过**显式 UUID (`session-<uuid>` / `<uuid>`)** 匹配，绝不按纯文本标题匹配。
  - 会话级文本允许匹配 UUID 或全库唯一精确标题；多会话冲突或证据不足一律抛 `NoSession`。
- **严禁按文件修改时间猜测最近会话**。
"""
from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Optional

from ..collect.deepseek import read_session_title, sessions_root
from ..models import SessionRef
from . import NoSession, get_window_class, get_window_process_path, get_window_title

PLATFORM = "deepseek"
UUID_RE = re.compile(r"\b(?:session-)?([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\b")

SESSION_UI_MARKERS = ("session-title", "chat-title", "conversation-title", "active-session")


def is_deepseek_exe(exe_path: Optional[Path]) -> bool:
    """判断可执行文件是否属于 DeepSeek 桌面端 / DeepSeek Harness Electron 壳。"""
    if exe_path is None:
        return False
    name = exe_path.name.casefold()
    if name in {"deepseek.exe", "deepseek harness.exe", "dsh.exe"}:
        return True
    if name == "electron.exe":
        parts = [p.casefold() for p in exe_path.parts]
        return ".dsh" in parts
    return False


def is_deepseek_window(hwnd: int) -> bool:
    """判断窗口句柄是否为 DeepSeek 桌面端窗口。"""
    if not hwnd or get_window_class(hwnd) != "Chrome_WidgetWin_1":
        return False
    return is_deepseek_exe(get_window_process_path(hwnd))


def _index_local_sessions(root: Path) -> dict[str, tuple[str, Path]]:
    """只读索引 `~/.dsh/sessions/*/*/session.v4.jsonl.zstd`。"""
    index: dict[str, tuple[str, Path]] = {}
    if not root.is_dir():
        return index
    try:
        for ws_dir in root.iterdir():
            if not ws_dir.is_dir():
                continue
            for sess_dir in ws_dir.iterdir():
                if not sess_dir.is_dir():
                    continue
                zstd_file = sess_dir / "session.v4.jsonl.zstd"
                if not zstd_file.is_file():
                    continue
                key = sess_dir.name
                uuid_part = key[len("session-"):] if key.startswith("session-") else key
                index[uuid_part.casefold()] = (key, zstd_file)
    except OSError:
        return index
    return index


def _is_session_ui_control(ctrl) -> bool:
    try:
        info = getattr(ctrl, "element_info", None)
        auto_id = (getattr(info, "automation_id", "") or "").casefold()
        cls_name = (getattr(info, "class_name", "") or "").casefold()
        return any(m in auto_id or m in cls_name for m in SESSION_UI_MARKERS)
    except Exception:
        return False


_UIA_ROOT_OBJECT_ID = -25
_COLD_UIA_RETRY_DELAYS = (0.15, 0.25, 0.35, 0.5)


def _read_active_uia_evidence_once(hwnd: int) -> tuple[list[str], list[str]]:
    """单次读取 UIA 证据，严格拆分为 `(window_texts, session_texts)`。"""
    try:
        import win32con as wc
        import win32gui
        from pywinauto import Desktop

        win32gui.SendMessageTimeout(hwnd, wc.WM_GETOBJECT, 0, -4, wc.SMTO_ABORTIFHUNG, 500)
        win32gui.SendMessageTimeout(hwnd, wc.WM_GETOBJECT, 0, _UIA_ROOT_OBJECT_ID, wc.SMTO_ABORTIFHUNG, 500)
        window = Desktop(backend="uia").window(handle=hwnd)
        window_texts: list[str] = []
        session_texts: list[str] = []

        for ctrl in window.descendants():
            try:
                ctype = ctrl.element_info.control_type
                t = (ctrl.window_text() or "").strip()
                if not t:
                    continue
                if _is_session_ui_control(ctrl):
                    if t not in session_texts:
                        session_texts.append(t)
                elif ctype == "Document" and t not in window_texts:
                    window_texts.append(t)
            except Exception:
                continue

        return window_texts, session_texts
    except Exception:
        return [], []


def _read_active_uia_evidence(
    hwnd: int, *, retry_delays: tuple[float, ...] = _COLD_UIA_RETRY_DELAYS
) -> tuple[list[str], list[str]]:
    """读取 UIA 证据，严格拆分为 `(window_texts, session_texts)`（含冷启动短重试）。"""
    best: tuple[list[str], list[str]] = ([], [])
    for attempt in range(len(retry_delays) + 1):
        if attempt > 0:
            try:
                import win32gui

                if not win32gui.IsWindow(hwnd):
                    break
            except Exception:
                pass
            time.sleep(retry_delays[attempt - 1])
        win_texts, sess_texts = _read_active_uia_evidence_once(hwnd)
        if sess_texts or (not best[1] and win_texts):
            best = (win_texts, sess_texts)
        if sess_texts:
            break
    return best


def resolve_session_from_texts(
    session_texts: list[str],
    *,
    window_texts: Optional[list[str]] = None,
    root: Optional[Path] = None,
) -> Optional[SessionRef]:
    """确定性匹配 DeepSeek 会话。

    - `window_texts`（如 OS 窗口标题 `Workspace`）：**仅提取显式 UUID**，绝不按标题匹配。
    - `session_texts`（明确属于当前会话的控件文本）：允许 UUID 或全库唯一精确标题匹配。
    - 仅当全证据集合恰好唯一命中 1 个会话时返回 `SessionRef`；冲突或未命中返回 `None`。
    """
    base = root if root is not None else sessions_root()
    index = _index_local_sessions(base)
    if not index:
        return None

    by_title: dict[str, list[tuple[str, str]]] = {}
    for key, zstd_file in index.values():
        title = (read_session_title(zstd_file) or "").strip()
        if title:
            by_title.setdefault(title, []).append((key, title))

    matched: dict[str, str] = {}

    def _match_uuid(text: str) -> None:
        for match in UUID_RE.finditer(text):
            uid_cf = match.group(1).casefold()
            if uid_cf in index:
                key, zstd_file = index[uid_cf]
                matched[key] = read_session_title(zstd_file) or key

    for raw in window_texts or []:
        s = (raw or "").strip()
        if s:
            _match_uuid(s)

    for raw in session_texts:
        s = (raw or "").strip()
        if not s:
            continue
        _match_uuid(s)
        cleaned = [s]
        for suffix in (" - DeepSeek Harness", " - DeepSeek"):
            if suffix in s:
                cleaned.append(s.rsplit(suffix, 1)[0].strip())
        for cand in cleaned:
            hits = by_title.get(cand)
            if hits and len(hits) == 1:
                key, title = hits[0]
                matched[key] = title

    if len(matched) != 1:
        return None

    key, title = next(iter(matched.items()))
    return SessionRef(
        platform=PLATFORM,
        key=key,
        label=title,
        link=None,
        link_note=f"DeepSeek 桌面端暂不支持直链；会话 ID: {key}",
    )


def detect(hwnd: int) -> Optional[SessionRef]:
    """识别 DeepSeek 桌面端 / DeepSeek Harness 前台窗口及当前会话。"""
    if not is_deepseek_window(hwnd):
        return None

    window_texts: list[str] = []
    win_title = get_window_title(hwnd).strip()
    if win_title:
        window_texts.append(win_title)

    uia_win_texts, session_texts = _read_active_uia_evidence(hwnd)
    for t in uia_win_texts:
        if t not in window_texts:
            window_texts.append(t)

    ref = resolve_session_from_texts(session_texts, window_texts=window_texts)
    if ref is not None:
        return ref

    raise NoSession(
        PLATFORM,
        "DeepSeek 桌面端未暴露会话级唯一证据（仅窗口/工作区标题不足以确定当前会话）",
    )
