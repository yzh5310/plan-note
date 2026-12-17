"""Antigravity 桌面端会话识别器。

设计原则（严格遵守红线）：
- 仅做只读探针，绝不修改 `~/.gemini/` 下任何文件。
- 优先通过 UIA 浅层遍历（不进入 Document 内部网页 DOM，毫秒级完成）读取顶层 `Document` 的
  `ValuePattern.CurrentValue`，仅接受 Antigravity 自身回环会话路由
  `https?://(127.0.0.1|localhost)(:<port>)?/c/<conversation_id>`，忽略内嵌浏览器网页 URL 与 `?project=` 参数。
- 严格区分「窗口级文本」（OS 窗口标题、普通 Document 标题，可能是工作区名称如 `Workspace`）
  与「会话级文本」（Antigravity 回环会话 URL 或明确属于当前激活聊天头的 UIA 控件）：
  - 窗口级文本仅允许通过**显式 UUID (`conversationId`)** 匹配，绝不按纯文本标题匹配（防止工作区名误认成同名历史会话）。
  - 会话级文本允许匹配回环会话 URL、UUID 或全库唯一精确标题；多会话冲突或证据不足一律抛 `NoSession`。
- **严禁按 `last_modified_time` 猜测最近会话**。
"""
from __future__ import annotations

from collections import deque
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Optional

from ..models import SessionRef
from . import NoSession, get_window_class, get_window_process_path, get_window_title

PLATFORM = "antigravity"
ANTIGRAVITY_ENV = "PLANNOTE_ANTIGRAVITY_HOME"
UUID_RE = re.compile(r"\b([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\b")
CONVERSATION_URL_RE = re.compile(
    r"^https?://(?:127\.0\.0\.1|localhost)(?::\d+)?/c/"
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
    r"(?:[/?#]|$)",
    re.IGNORECASE,
)
ANNOTATION_TITLE_RE = re.compile(r'title\s*:\s*"((?:\\.|[^"\\])*)"')

# 仅当 UIA 控件的 automation_id/class_name 明确标识为当前激活会话标题/头部时，才采信其纯文本标题
SESSION_UI_MARKERS = ("conversation-title", "chat-title", "cascade-title", "session-title")

_UIA_DOCUMENT_CONTROL_TYPE = 50030
_UIA_VALUE_PATTERN_ID = 10002
_UIA_ROOT_OBJECT_ID = -25
_COLD_UIA_RETRY_DELAYS = (0.15, 0.25, 0.35, 0.5, 0.7)
_LAST_UIA_PROBE_DIAG: str = ""


def antigravity_home() -> Path:
    """Antigravity 数据根目录，支持环境变量覆盖以便单元测试。"""
    override = os.environ.get(ANTIGRAVITY_ENV)
    if override:
        return Path(override).expanduser()
    home = os.environ.get("USERPROFILE") or str(Path.home())
    return Path(home) / ".gemini" / "antigravity"


def is_antigravity_exe(exe_path: Optional[Path]) -> bool:
    """判断进程可执行文件是否为 Antigravity 桌面端。"""
    if exe_path is None:
        return False
    return exe_path.name.casefold() == "antigravity.exe"


def is_antigravity_window(hwnd: int) -> bool:
    """判断窗口句柄是否为 Antigravity 桌面端窗口。"""
    if not hwnd or get_window_class(hwnd) != "Chrome_WidgetWin_1":
        return False
    return is_antigravity_exe(get_window_process_path(hwnd))


def _load_summaries(home: Path) -> list[tuple[str, str]]:
    """只读读取 `conversation_summaries.db` 中的 `(conversation_id, title)` 列表。"""
    db = home / "conversation_summaries.db"
    if not db.exists():
        return []
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=0.5)
        try:
            rows = con.execute(
                "SELECT conversation_id, COALESCE(title, '') FROM conversation_summaries"
            ).fetchall()
            return [(str(r[0]), str(r[1])) for r in rows if r and r[0]]
        finally:
            con.close()
    except (sqlite3.Error, OSError):
        return []


def _known_brain_ids(home: Path) -> set[str]:
    brain = home / "brain"
    if not brain.is_dir():
        return set()
    try:
        return {p.name for p in brain.iterdir() if p.is_dir()}
    except OSError:
        return set()


def _transcript_exists(home: Path, cid: str) -> bool:
    return (home / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl").is_file()


def extract_conversation_id_from_url(url: str) -> Optional[str]:
    """仅从 Antigravity 自身回环会话 URL 提取 conversation_id，忽略外部网页和 query 参数。"""
    if not url:
        return None
    match = CONVERSATION_URL_RE.match(url.strip())
    return match.group(1) if match else None


def _read_annotation_title(home: Path, cid: str) -> str:
    """只读读取 `~/.gemini/antigravity/annotations/<cid>.pbtxt` 中的会话标题（可选兜底）。"""
    path = home / "annotations" / f"{cid}.pbtxt"
    if not path.is_file():
        return ""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    match = ANNOTATION_TITLE_RE.search(text)
    if not match:
        return ""
    raw = match.group(1)
    if "\\" in raw:
        raw = raw.replace(r"\"", '"').replace(r"\\", "\\")
    return raw.strip()


def _fallback_label_from_window_texts(window_texts: Optional[list[str]]) -> str:
    """仅在已知会话 ID 但本地库尚无标题时，从 Antigravity 文档标题提取可读显示名。"""
    for raw in window_texts or []:
        s = (raw or "").strip()
        if not s or not s.endswith(" - Antigravity"):
            continue
        stripped = s.rsplit(" - Antigravity", 1)[0].strip()
        if stripped and stripped.casefold() != "antigravity":
            return stripped
    return ""


def _is_session_ui_attrs(auto_id: str, cls_name: str) -> bool:
    aid = (auto_id or "").casefold()
    cls = (cls_name or "").casefold()
    return any(m in aid or m in cls for m in SESSION_UI_MARKERS)


def _is_session_ui_control(ctrl) -> bool:
    try:
        info = getattr(ctrl, "element_info", None)
        return _is_session_ui_attrs(
            getattr(info, "automation_id", "") or "",
            getattr(info, "class_name", "") or "",
        )
    except Exception:
        return False


def _read_element_value(el, value_pattern_cls) -> str:
    try:
        pat = el.GetCurrentPattern(_UIA_VALUE_PATTERN_ID)
        if not pat:
            return ""
        vp = pat.QueryInterface(value_pattern_cls)
        return str(vp.CurrentValue or "").strip()
    except Exception:
        return ""


def _read_element_visibility(el) -> tuple[bool, int]:
    """读取 UIA 元素是否可见及其近似像素面积（用于多标签页/分屏消歧）。"""
    visible = True
    area = 0
    try:
        if bool(getattr(el, "CurrentIsOffscreen", 0)):
            visible = False
    except Exception:
        pass
    try:
        rect = el.CurrentBoundingRectangle
        w = max(0, int(rect.right - rect.left))
        h = max(0, int(rect.bottom - rect.top))
        area = w * h
        if area <= 0:
            visible = False
    except Exception:
        pass
    return visible, area


def _is_window_alive(hwnd: int) -> bool:
    try:
        import win32gui

        return bool(hwnd and win32gui.IsWindow(hwnd))
    except Exception:
        return True


def _has_ready_uia_evidence(
    session_texts: list[str], doc_candidates: list[dict[str, object]]
) -> bool:
    """判断 UIA 证据是否已就绪（冷启动时 Document 可能尚未挂载或面积暂为 0）。"""
    if not session_texts:
        return False
    if not doc_candidates:
        return True
    return any(
        bool(item.get("visible")) and int(item.get("area") or 0) > 0
        for item in doc_candidates
    )


def _read_active_uia_evidence_once(hwnd: int) -> tuple[list[str], list[str], list[dict[str, object]]]:
    """单次读取 UIA 证据，拆分为 `(window_texts, session_texts, doc_candidates)`。"""
    global _LAST_UIA_PROBE_DIAG
    try:
        import win32con as wc
        import win32gui
        from pywinauto.uia_defines import IUIA

        # 同时触发 MSAA(OBJID_CLIENT=-4) 与原生 UIA(UiaRootObjectId=-25)，唤醒 Electron/Chromium 无障碍树
        win32gui.SendMessageTimeout(hwnd, wc.WM_GETOBJECT, 0, -4, wc.SMTO_ABORTIFHUNG, 500)
        win32gui.SendMessageTimeout(hwnd, wc.WM_GETOBJECT, 0, _UIA_ROOT_OBJECT_ID, wc.SMTO_ABORTIFHUNG, 500)
        uia = IUIA()
        root = uia.iuia.ElementFromHandle(hwnd)
        if not root:
            _LAST_UIA_PROBE_DIAG = "root=none"
            return [], [], []
        walker = uia.iuia.ControlViewWalker
        value_pattern_cls = uia.ui_automation_client.IUIAutomationValuePattern

        window_texts: list[str] = []
        session_texts: list[str] = []
        doc_candidates: list[dict[str, object]] = []

        queue = deque([(root, 0)])
        visited = 0
        max_nodes = 1500
        max_depth = 18

        while queue and visited < max_nodes:
            el, depth = queue.popleft()
            visited += 1
            try:
                ctype = int(el.CurrentControlType)
            except Exception:
                continue

            if ctype == _UIA_DOCUMENT_CONTROL_TYPE:
                try:
                    name = (el.CurrentName or "").strip()
                except Exception:
                    name = ""
                url_val = _read_element_value(el, value_pattern_cls)
                url_cid = extract_conversation_id_from_url(url_val)
                if url_cid:
                    if url_val not in session_texts:
                        session_texts.append(url_val)
                    if name and name not in window_texts:
                        window_texts.append(name)
                    visible, area = _read_element_visibility(el)
                    doc_candidates.append(
                        {
                            "cid": url_cid.lower(),
                            "url": url_val,
                            "name": name,
                            "visible": visible,
                            "area": area,
                        }
                    )
                elif name and name not in window_texts:
                    window_texts.append(name)
                # 不进入 Document 内部网页 DOM，既快又避免误读内嵌网页内容
                continue

            try:
                auto_id = el.CurrentAutomationId or ""
                cls_name = el.CurrentClassName or ""
                if _is_session_ui_attrs(auto_id, cls_name):
                    text = (el.CurrentName or "").strip()
                    if text and text not in session_texts:
                        session_texts.append(text)
            except Exception:
                pass

            if depth < max_depth:
                try:
                    child = walker.GetFirstChildElement(el)
                    while child:
                        queue.append((child, depth + 1))
                        child = walker.GetNextSiblingElement(child)
                except Exception:
                    pass

        _LAST_UIA_PROBE_DIAG = f"visited={visited} win_texts={len(window_texts)} sess_texts={len(session_texts)} docs={len(doc_candidates)}"
        return window_texts, session_texts, doc_candidates
    except Exception as exc:
        _LAST_UIA_PROBE_DIAG = f"err={type(exc).__name__}"
        return [], [], []


def _read_active_uia_evidence(
    hwnd: int,
    *,
    retry_delays: tuple[float, ...] = _COLD_UIA_RETRY_DELAYS,
) -> tuple[list[str], list[str], list[dict[str, object]]]:
    """读取 UIA 证据，拆分为 `(window_texts, session_texts, doc_candidates)`。

    - 浅层 BFS 遍历 `Window` / `Pane` 容器，遇到 `Document` 读取标题和 `ValuePattern.CurrentValue`
      后**不再深入网页 DOM**，既覆盖多面板/侧栏（上限 1500 节点），又保持毫秒级响应。
    - Electron/Chromium 首次收到 `WM_GETOBJECT` 时会异步构建无障碍树；若首次读取尚未出现会话证据，
      按 `retry_delays` 短暂重试等待其挂载完成（已预热时 0ms 额外开销）。
    - `window_texts`：顶层 `Document` 标题（仅用于提取显式 UUID、已知 ID 兜底或从多个回环 URL 中消歧，绝不单独按标题猜会话）
    - `session_texts`：Antigravity 自身回环会话 URL（`https?://127.0.0.1:<port>/c/<uuid>`）
      或明确带会话级标识的 UIA 控件文本。
    - `doc_candidates`：每个回环会话 Document 的可见性与标题元数据，供多标签页消歧。
    """
    global _LAST_UIA_PROBE_DIAG
    best: tuple[list[str], list[str], list[dict[str, object]]] = ([], [], [])
    attempts = 0

    for attempt in range(len(retry_delays) + 1):
        if attempt > 0:
            if not _is_window_alive(hwnd):
                break
            time.sleep(retry_delays[attempt - 1])
        attempts += 1
        win_texts, sess_texts, doc_cands = _read_active_uia_evidence_once(hwnd)
        if sess_texts or (not best[1] and (win_texts or doc_cands)):
            best = (win_texts, sess_texts, doc_cands)
        if _has_ready_uia_evidence(sess_texts, doc_cands):
            break

    if _LAST_UIA_PROBE_DIAG:
        _LAST_UIA_PROBE_DIAG = f"attempts={attempts} {_LAST_UIA_PROBE_DIAG}"
    return best


def _build_ref(home: Path, cid: str, title: str) -> SessionRef:
    has_log = _transcript_exists(home, cid)
    note = (
        f"Antigravity 暂不支持直链；会话 ID: {cid}"
        if has_log
        else f"Antigravity 暂不支持直链；会话 ID: {cid}（未找到本地 transcript.jsonl）"
    )
    return SessionRef(
        platform=PLATFORM,
        key=cid,
        label=title or cid,
        link=None,
        link_note=note,
    )


def _disambiguate_candidates(
    matched_by_cf: dict[str, tuple[str, str]],
    *,
    win_title: str = "",
    doc_candidates: Optional[list[dict[str, object]]] = None,
) -> Optional[tuple[str, str]]:
    """当同一 Antigravity 窗口存在多个已确认的 `/c/<uuid>` Document 时，用窗口标题或可见性消歧。"""
    if len(matched_by_cf) == 1:
        return next(iter(matched_by_cf.values()))
    if len(matched_by_cf) <= 1:
        return None

    # 1) 优先匹配 OS 主窗口标题（格式通常为 "<会话标题> - <工作区> - Antigravity"）
    wt = (win_title or "").strip()
    if wt:
        prefix_hits: list[tuple[str, str]] = []
        for cid, title in matched_by_cf.values():
            clean_t = (title or "").strip()
            if clean_t and clean_t.casefold() != cid.casefold():
                if wt == clean_t or wt.startswith(clean_t + " - "):
                    prefix_hits.append((cid, title))
        if len(prefix_hits) == 1:
            return prefix_hits[0]

    # 2) 若有 Document 可见性元数据，优先唯一可见且非零面积的 Document
    if doc_candidates:
        visible_cids: dict[str, int] = {}
        for item in doc_candidates:
            cid_cf = str(item.get("cid") or "").casefold()
            if cid_cf not in matched_by_cf:
                continue
            if bool(item.get("visible")) and int(item.get("area") or 0) > 0:
                area = int(item.get("area") or 0)
                if area > visible_cids.get(cid_cf, 0):
                    visible_cids[cid_cf] = area
        if len(visible_cids) == 1:
            only_cf = next(iter(visible_cids))
            return matched_by_cf[only_cf]

    return None


def resolve_session_from_texts(
    session_texts: list[str],
    *,
    window_texts: Optional[list[str]] = None,
    home: Optional[Path] = None,
    doc_candidates: Optional[list[dict[str, object]]] = None,
) -> Optional[SessionRef]:
    """确定性匹配 Antigravity 会话。

    - 优先解析 `session_texts` 中 Antigravity 自身回环会话 URL（`/c/<uuid>`），
      忽略 query 中的 `?project=<uuid>` 及内嵌浏览器的第三方 URL。
    - `window_texts`（如 OS 窗口标题 `Workspace`）：**仅提取显式 UUID**（以及在多个已确认 `/c/<uuid>`
      之间做消歧），绝不单独按标题猜会话。
    - 其余 `session_texts`（明确属于当前会话的控件文本）：允许 UUID 或全库唯一精确标题匹配。
    - 仅当最终恰好唯一命中 1 个会话（或消歧后唯一）时返回 `SessionRef`；冲突或未命中返回 `None`。
    """
    base = home if home is not None else antigravity_home()
    summaries = _load_summaries(base)
    summary_by_id = {cid.casefold(): (cid, title) for cid, title in summaries}
    brain_ids = {bid.casefold(): bid for bid in _known_brain_ids(base)}

    by_title: dict[str, list[tuple[str, str]]] = {}
    for cid, title in summaries:
        t = title.strip()
        if t:
            by_title.setdefault(t, []).append((cid, t))

    matched_by_cf: dict[str, tuple[str, str]] = {}

    def _record_url_cid(raw_cid: str) -> None:
        cid_cf = raw_cid.casefold()
        if cid_cf in summary_by_id:
            cid, title = summary_by_id[cid_cf]
        elif cid_cf in brain_ids:
            cid = brain_ids[cid_cf]
            title = ""
        else:
            cid = raw_cid.lower()
            title = ""
        if not title:
            title = _read_annotation_title(base, cid) or _fallback_label_from_window_texts(window_texts)
        matched_by_cf[cid_cf] = (cid.lower(), title or cid.lower())

    def _match_uuid(text: str) -> None:
        for match in UUID_RE.finditer(text):
            cid_cf = match.group(1).casefold()
            if cid_cf in summary_by_id:
                cid, title = summary_by_id[cid_cf]
                matched_by_cf[cid_cf] = (cid.lower(), title or cid.lower())
            elif cid_cf in brain_ids:
                cid = brain_ids[cid_cf]
                matched_by_cf[cid_cf] = (cid.lower(), cid.lower())

    for raw in window_texts or []:
        s = (raw or "").strip()
        if s:
            _match_uuid(s)

    for raw in session_texts:
        s = (raw or "").strip()
        if not s:
            continue
        url_cid = extract_conversation_id_from_url(s)
        if url_cid:
            _record_url_cid(url_cid)
            continue
        _match_uuid(s)
        candidates = [s]
        if " - Antigravity" in s:
            candidates.append(s.rsplit(" - Antigravity", 1)[0].strip())
        for cand in candidates:
            hits = by_title.get(cand)
            if hits and len(hits) == 1:
                cid, title = hits[0]
                matched_by_cf[cid.casefold()] = (cid.lower(), title)

    primary_win_title = (window_texts[0] if window_texts else "") or ""
    chosen = _disambiguate_candidates(
        matched_by_cf,
        win_title=primary_win_title,
        doc_candidates=doc_candidates,
    )
    if chosen is None:
        return None

    cid, title = chosen
    return _build_ref(base, cid, title)


def detect(hwnd: int) -> Optional[SessionRef]:
    """识别 Antigravity 桌面端前台窗口及当前会话。"""
    if not is_antigravity_window(hwnd):
        return None

    window_texts: list[str] = []
    win_title = get_window_title(hwnd).strip()
    if win_title:
        window_texts.append(win_title)

    evidence = _read_active_uia_evidence(hwnd)
    if len(evidence) == 3:
        uia_win_texts, session_texts, doc_candidates = evidence
    else:
        uia_win_texts, session_texts = evidence
        doc_candidates = []
    for t in uia_win_texts:
        if t not in window_texts:
            window_texts.append(t)

    ref = resolve_session_from_texts(
        session_texts,
        window_texts=window_texts,
        doc_candidates=doc_candidates,
    )
    if ref is not None:
        return ref

    raise NoSession(
        PLATFORM,
        "Antigravity 桌面端未暴露会话级唯一证据（仅窗口/工作区标题不足以确定当前会话）",
    )
