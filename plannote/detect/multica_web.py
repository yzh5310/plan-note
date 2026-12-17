"""Multica 浏览器端识别器（Edge / Chrome）。

从前台 Edge / Chrome 窗口的**已确认浏览器工具栏地址栏**读取 URL：
- 仅信任浏览器工具栏中的地址栏控件（`OmniboxViewViews` 或已知地址栏名称的 `Edit`），
  并显式排除任何位于网页 `Document` 子树内的同名控件。
- 严格校验紧邻 `issues` 之后的完整路径段：仅接受 Multica 任务编号（如 `DEMO-3`）或标准 UUID，
  拒绝 `/issues/---`、`/issues//DEMO-3`、`/issues/DEMO-3bad%21` 等无效路径。
- 属于 `multica.ai` 但不在合法 `/issues/<id>` 页面：抛出 `NoSession("multica", ...)`。
- 其他网站或非 Edge/Chrome 窗口：返回 `None`。
"""
from __future__ import annotations

from pathlib import Path
import re
from typing import Optional
from urllib.parse import urlsplit

from ..models import SessionRef
from . import NoSession, get_window_class, get_window_process_path, get_window_title

PLATFORM = "multica"
BROWSER_EXES = {"msedge.exe", "chrome.exe"}

ISSUE_KEY_RE = re.compile(
    r"^(?:[A-Za-z][A-Za-z0-9]*-\d+|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$"
)
ADDRESS_BAR_NAMES = (
    "地址和搜索栏",
    "Address and search bar",
)
ADDRESS_BAR_IDS = ("OmniboxViewViews",)


def is_browser_exe(exe_path: Optional[Path]) -> bool:
    """判断是否为受支持的浏览器（Edge / Chrome）。"""
    if exe_path is None:
        return False
    return exe_path.name.casefold() in BROWSER_EXES


def is_browser_window(hwnd: int) -> bool:
    """判断窗口句柄是否为 Edge / Chrome 浏览器主窗口。"""
    if not hwnd or get_window_class(hwnd) != "Chrome_WidgetWin_1":
        return False
    return is_browser_exe(get_window_process_path(hwnd))


def parse_multica_url(raw_url: str) -> tuple[bool, Optional[tuple[str, str]]]:
    """解析地址栏 URL。

    返回 `(is_multica_domain, (issue_key, canonical_url) | None)`。
    """
    text = (raw_url or "").strip()
    if not text or any(ch.isspace() for ch in text):
        return False, None

    normalized = text if text.lower().startswith(("http://", "https://")) else f"https://{text}"
    try:
        parsed = urlsplit(normalized)
    except ValueError:
        return False, None

    host = (parsed.hostname or "").lower()
    if host != "multica.ai" and not host.endswith(".multica.ai"):
        return False, None

    # 保留空段以检测 `/issues//DEMO-3` 等非法空路径段
    raw_segments = parsed.path.lstrip("/").split("/")
    if raw_segments and raw_segments[-1] == "":
        raw_segments = raw_segments[:-1]
    if "" in raw_segments or "issues" not in raw_segments:
        return True, None

    idx = raw_segments.index("issues")
    if idx + 1 >= len(raw_segments):
        return True, None

    issue_seg = raw_segments[idx + 1]
    if not ISSUE_KEY_RE.fullmatch(issue_seg):
        return True, None

    canonical = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
    return True, (issue_seg, canonical)


def clean_browser_title(title: str, fallback: str = "") -> str:
    """去掉浏览器标题末尾的 ` - Microsoft Edge` / ` - Google Chrome` 后缀。"""
    t = (title or "").strip()
    for suffix in (
        " - Microsoft\u200b Edge",
        " - Microsoft Edge",
        " - Google Chrome",
    ):
        idx = t.rfind(suffix)
        if idx != -1:
            t = t[:idx].strip()
            break
    return t or fallback


def _is_confirmed_address_bar(ctrl, doc_controls: set[int]) -> bool:
    """严格判断 UIA Edit 控件是否为浏览器工具栏地址栏，排除任何网页 Document 子树内的控件。"""
    if id(ctrl) in doc_controls:
        return False
    try:
        # 若控件提供 parent() 链，检查是否落在 Document 内，并核验工具栏祖先
        parent_fn = getattr(ctrl, "parent", None)
        if callable(parent_fn):
            saw_toolbar = False
            saw_any_parent = False
            cur = parent_fn()
            steps = 0
            while cur is not None and steps < 24:
                saw_any_parent = True
                pinfo = getattr(cur, "element_info", None)
                pctype = getattr(pinfo, "control_type", "")
                if pctype == "Document":
                    return False
                if pctype == "ToolBar":
                    saw_toolbar = True
                next_fn = getattr(cur, "parent", None)
                nxt = next_fn() if callable(next_fn) else None
                if nxt is cur:
                    break
                cur = nxt
                steps += 1
            if saw_any_parent and not saw_toolbar:
                return False

        name = (ctrl.window_text() or "").strip()
        if name in ADDRESS_BAR_NAMES:
            return True
        info = getattr(ctrl, "element_info", None)
        auto_id = (getattr(info, "automation_id", "") or "").strip()
        cls_name = (getattr(info, "class_name", "") or "").strip()
        return auto_id in ADDRESS_BAR_IDS or cls_name in ADDRESS_BAR_IDS
    except Exception:
        return False


def _read_address_bar_url(hwnd: int) -> Optional[str]:
    """通过 UIA 仅从已确认的 Edge / Chrome 工具栏地址栏读取当前 URL。"""
    import win32con as wc
    import win32gui
    from pywinauto import Desktop

    win32gui.SendMessageTimeout(hwnd, wc.WM_GETOBJECT, 0, -4, wc.SMTO_ABORTIFHUNG, 500)
    window = Desktop(backend="uia").window(handle=hwnd)

    doc_descendant_ids: set[int] = set()
    try:
        for doc in window.descendants(control_type="Document"):
            for child in doc.descendants():
                doc_descendant_ids.add(id(child))
    except Exception:
        pass

    for edit in window.descendants(control_type="Edit"):
        if not _is_confirmed_address_bar(edit, doc_descendant_ids):
            continue
        try:
            iface = getattr(edit, "iface_value", None)
            val = iface.CurrentValue if iface is not None else ""
            if isinstance(val, str) and val.strip():
                return val.strip()
        except Exception:
            continue
    return None


def detect(hwnd: int) -> Optional[SessionRef]:
    """识别 Edge / Chrome 前台窗口中的 Multica 任务页面。"""
    if not is_browser_window(hwnd):
        return None

    url = _read_address_bar_url(hwnd)
    if not url:
        return None

    is_multica, parsed = parse_multica_url(url)
    if not is_multica:
        return None
    if parsed is None:
        raise NoSession(PLATFORM, "当前 Multica 页面未打开合法任务（不在 /issues/<id> 页面）")

    issue_key, canonical_url = parsed
    label = clean_browser_title(get_window_title(hwnd), fallback=issue_key)
    return SessionRef(
        platform=PLATFORM,
        key=issue_key,
        label=label,
        link=canonical_url,
    )
