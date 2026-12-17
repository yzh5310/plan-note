"""Codex 桌面端识别器。

识别规则与策略：
- 进程为 `ChatGPT.exe` 或 `Codex.exe`，且路径包含 `OpenAI.Codex_`
- 窗口类名为 `Chrome_WidgetWin_1`
- 被动轮询（`detect(hwnd)` 默认 `allow_ui_copy=False`）不会劫持剪贴板或点击菜单；
  若无法从窗口/UIA 被动读取到 `codex://threads/<id>`，会抛出 `NoSession("codex", ...)` 并带出当前聊天标题。
- 主动模式（`copy_chat_id(codex_hwnd, own_hwnd)` 或 `detect(hwnd, allow_ui_copy=True, own_hwnd=...)`）
  供悬浮按钮点击时调用，无损备份剪贴板后通过 UIA 触发“复制深度链接”获取 `thread_id`。
"""
from __future__ import annotations

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from pathlib import Path
import re
import time
from typing import Optional

from ..models import SessionRef
from . import NoSession, get_process_path_by_pid, get_window_class, get_window_process_path, get_window_title

PLATFORM = "codex"
LINK_RE = re.compile(r"(?:codex|chatgpt)://threads/((?:thr_)?[a-fA-F0-9-]{32,36})/?")
CODEX_EXE_NAMES = {"chatgpt.exe", "codex.exe"}


def is_codex_exe(exe_path: Optional[Path]) -> bool:
    """判断可执行文件路径是否属于 Codex 桌面端（Windows Store AppX 包）。"""
    if exe_path is None:
        return False
    return (
        exe_path.name.casefold() in CODEX_EXE_NAMES
        and any(part.startswith("OpenAI.Codex_") for part in exe_path.parts)
    )


def is_codex(pid: int) -> bool:
    """根据 PID 判断是否为 Codex 桌面端进程。"""
    return is_codex_exe(get_process_path_by_pid(pid))


def is_codex_window(hwnd: int) -> bool:
    """判断窗口句柄是否为 Codex 桌面端主窗口。"""
    if not hwnd or get_window_class(hwnd) != "Chrome_WidgetWin_1":
        return False
    return is_codex_exe(get_window_process_path(hwnd))


def extract_thread_id(text: str) -> Optional[str]:
    """从文本中提取 Codex thread_id（匹配 `codex://threads/<id>` 或 `chatgpt://threads/<id>`）。"""
    if not text:
        return None
    m = LINK_RE.search(text.strip())
    return m.group(1) if m else None


def _thread_link(thread_id: str) -> str:
    return f"codex://threads/{thread_id}"


def _read_uia_document_info(
    hwnd: int, *, retry_delays: tuple[float, ...] = (0.15, 0.25, 0.4)
) -> tuple[str, Optional[str]]:
    """通过 UIA 被动读取 Codex 窗口内唯一 Document 的标题及可能存在的值/链接（含冷启动短重试）。"""
    import win32con as wc
    import win32gui
    from pywinauto import Desktop

    doc = None
    for attempt in range(len(retry_delays) + 1):
        if attempt > 0:
            if not win32gui.IsWindow(hwnd):
                break
            time.sleep(retry_delays[attempt - 1])
        win32gui.SendMessageTimeout(hwnd, wc.WM_GETOBJECT, 0, -4, wc.SMTO_ABORTIFHUNG, 1000)
        win32gui.SendMessageTimeout(hwnd, wc.WM_GETOBJECT, 0, -25, wc.SMTO_ABORTIFHUNG, 1000)
        window = Desktop(backend="uia").window(handle=hwnd)
        documents = window.descendants(control_type="Document")
        if len(documents) == 1 and documents[0].window_text():
            doc = documents[0]
            break
    if doc is None:
        raise NoSession(PLATFORM, "Codex 桌面端未打开具体本地聊天。")
    title = doc.window_text().strip()
    url_val: Optional[str] = None
    try:
        iface = getattr(doc, "iface_value", None)
        if iface is not None:
            val = iface.CurrentValue
            if isinstance(val, str) and val.strip():
                url_val = val.strip()
    except Exception:
        pass
    return title, url_val


def _open_link_menu(menu_items, header, invoke, *, click_first=False):
    """等待子菜单稳定，悬停未奏效时再点击。复制命令只执行一次。"""
    stage = "标题"
    deadline = time.monotonic() + 5
    retry_at = 0.0
    copy_attempts = 0
    while time.monotonic() < deadline:
        items = menu_items()
        now = time.monotonic()
        if {"重命名", "复制"} <= items.keys():
            if stage != "复制":
                stage = "复制"
                deadline = now + 5
                retry_at = 0.0
            if "复制深度链接" in items:
                # 动画期间 UIA 已能看到菜单项，但其点击区域可能仍在移动。
                time.sleep(0.16)
                settled = menu_items()
                if {"重命名", "复制", "复制深度链接"} <= settled.keys():
                    invoke(settled["复制深度链接"], command=True)
                    return
                continue
            if not copy_attempts or now >= retry_at:
                hover = (copy_attempts % 2 == 0) != click_first
                invoke(items["复制"], hover=hover)
                copy_attempts += 1
                retry_at = now + (0.55 if hover else 1.2)
        elif not items and now >= retry_at:
            invoke(header)
            retry_at = now + 1.2
            if copy_attempts:
                # 新打开的菜单无需等标题的重试间隔。
                copy_attempts = 0
        time.sleep(0.09)
    raise ValueError(f"Codex {stage}菜单未响应，请收起菜单后再试。")


def _invoke_copy_link(codex_hwnd: int, *, expected_title=None, retry=False) -> None:
    """在 Codex 窗口内通过 UIA 触发“聊天操作 -> 复制 -> 复制深度链接”。"""
    import win32api
    import win32con as wc
    import win32gui
    from pywinauto import Desktop
    from pywinauto.uia_defines import NoPatternInterfaceError

    win32gui.SendMessageTimeout(codex_hwnd, wc.WM_GETOBJECT, 0, -4, wc.SMTO_ABORTIFHUNG, 1000)
    window = Desktop(backend="uia").window(handle=codex_hwnd)

    def _still_fg() -> bool:
        return win32gui.GetForegroundWindow() == codex_hwnd

    def invoke(control, *, command: bool = False, hover: bool = False) -> None:
        if not _still_fg():
            raise ValueError("窗口刚有变化，请回到目标聊天后再试。")
        if command:
            try:
                control.invoke()
                return
            except NoPatternInterfaceError:
                pass
        rect = control.rectangle()
        point = ((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)
        x, y = win32gui.ScreenToClient(codex_hwnd, point)
        position = win32api.MAKELONG(x, y)
        if hover:
            win32gui.SendMessageTimeout(codex_hwnd, wc.WM_MOUSEMOVE, 0, position, wc.SMTO_ABORTIFHUNG, 1000)
            return
        for message, buttons in ((wc.WM_LBUTTONDOWN, wc.MK_LBUTTON), (wc.WM_LBUTTONUP, 0)):
            win32gui.SendMessageTimeout(codex_hwnd, message, buttons, position, wc.SMTO_ABORTIFHUNG, 1000)

    documents = window.descendants(control_type="Document")
    if len(documents) != 1 or not documents[0].window_text():
        raise NoSession(PLATFORM, "请先打开一段本地 Codex 聊天。")
    document = documents[0]
    headers = [c for c in document.descendants(control_type="Button", title="聊天操作") if c.is_visible()]
    if not headers:
        title = document.window_text()
        top = document.rectangle().top
        headers = [
            c
            for c in document.descendants(control_type="Button", title=title)
            if c.element_info.automation_id.startswith("radix-") and 0 <= c.rectangle().top - top < 160
        ]
    if len(headers) != 1:
        raise ValueError("未找到当前聊天的标题菜单，请先打开目标聊天后重试。")
    # Menu creation is asynchronous. Only repeat a missing step, never the copy command.
    original_title = document.window_text()
    if expected_title and original_title != expected_title:
        raise ValueError("当前聊天已切换，请在目标聊天重试。")
    def menu_items():
        docs = window.descendants(control_type="Document")
        if not _still_fg() or len(docs) != 1 or docs[0].window_text() != original_title:
            raise ValueError("当前聊天已切换，请在目标聊天重试。")
        items = {}
        for item in window.descendants(control_type="MenuItem"):
            label = item.window_text()
            if label in ("重命名", "复制", "复制深度链接") and item.is_visible() and item.is_enabled():
                if label in items:
                    raise ValueError("检测到多个菜单，请收起后重试。")
                items[label] = item
        return items

    try:
        _open_link_menu(menu_items, headers[0], invoke, click_first=retry)
    except Exception:
        if _still_fg() and document.window_text() == original_title and window.descendants(control_type="MenuItem", title="重命名"):
            invoke(headers[0])
        raise


def copy_chat_id(codex_hwnd: int, own_hwnd: int, *, expected_title=None) -> str:
    """无损备份剪贴板后，从 Codex 桌面端读取当前聊天的 thread_id。"""
    import pywintypes
    import win32api
    import win32clipboard as clip
    import win32con as wc
    import win32gui
    import win32process

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    gdi32 = ctypes.windll.gdi32
    user32.GetClipboardOwner.restype = wintypes.HWND
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    user32.CopyImage.argtypes = [wintypes.HANDLE, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT]
    user32.CopyImage.restype = wintypes.HANDLE
    gdi32.DeleteObject.argtypes = [wintypes.HANDLE]
    gdi32.DeleteObject.restype = wintypes.BOOL
    kernel32.GlobalSize.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalSize.restype = ctypes.c_size_t
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]

    @contextmanager
    def clip_snapshot():
        bitmaps: dict[int, int] = {}
        clip.OpenClipboard(own_hwnd)
        try:
            data = []
            fmt = 0
            total = 0
            while (fmt := clip.EnumClipboardFormats(fmt)):
                if fmt >= 0xC000 and clip.GetClipboardFormatName(fmt) in {"DataObject", "Ole Private Data"}:
                    continue
                handle = user32.GetClipboardData(fmt)
                if fmt in (wc.CF_BITMAP, wc.CF_DSPBITMAP):
                    dup = user32.CopyImage(handle, wc.IMAGE_BITMAP, 0, 0, 0) if handle else None
                    if not dup:
                        raise ValueError("暂时无法安全保留剪贴板里的位图。")
                    bitmaps[fmt] = dup
                    continue
                if (
                    fmt in (wc.CF_PALETTE, wc.CF_METAFILEPICT, wc.CF_ENHMETAFILE, wc.CF_OWNERDISPLAY, wc.CF_DSPMETAFILEPICT, wc.CF_DSPENHMETAFILE)
                    or wc.CF_PRIVATEFIRST <= fmt <= wc.CF_GDIOBJLAST
                ):
                    raise ValueError("剪贴板里有暂时无法无损保留的格式。")
                size = kernel32.GlobalSize(handle)
                if not size or total + size > 64 * 1024 * 1024:
                    raise ValueError("剪贴板内容过大，无法无损保留。")
                ptr = kernel32.GlobalLock(handle)
                if not ptr:
                    raise ValueError("暂时无法安全读取剪贴板格式。")
                try:
                    data.append((fmt, ctypes.string_at(ptr, size)))
                    total += size
                finally:
                    kernel32.GlobalUnlock(handle)
            seq = clip.GetClipboardSequenceNumber()
        finally:
            clip.CloseClipboard()
        try:
            yield seq, data, bitmaps
        finally:
            for h in bitmaps.values():
                gdi32.DeleteObject(h)

    with clip_snapshot() as (seq, data, bitmaps):
        if win32gui.GetForegroundWindow() != codex_hwnd or seq != clip.GetClipboardSequenceNumber():
            raise ValueError("窗口或剪贴板刚有变化，请再试一次。")
        if any(win32api.GetAsyncKeyState(k) & 0x8000 for k in (wc.VK_CONTROL, wc.VK_MENU, wc.VK_SHIFT)):
            raise ValueError("请松开修饰键后再试。")
        _, codex_pid = win32process.GetWindowThreadProcessId(codex_hwnd)
        _invoke_copy_link(codex_hwnd, expected_title=expected_title)
        retry_at = time.monotonic() + 1.0 if expected_title else None
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            win32gui.PumpWaitingMessages()
            time.sleep(0.035)
            if retry_at is not None and time.monotonic() >= retry_at:
                retry_at = None
                if (seq == clip.GetClipboardSequenceNumber()
                        and win32gui.GetForegroundWindow() == codex_hwnd
                        and not any(win32api.GetAsyncKeyState(k) & 0x8000
                                    for k in (wc.VK_CONTROL, wc.VK_MENU, wc.VK_SHIFT, wc.VK_LBUTTON))):
                    _invoke_copy_link(codex_hwnd, expected_title=expected_title, retry=True)
                    deadline = time.monotonic() + 3.0
            try:
                clip.OpenClipboard(own_hwnd)
            except pywintypes.error:
                continue
            try:
                owner = user32.GetClipboardOwner()
                if not owner or win32process.GetWindowThreadProcessId(owner)[1] != codex_pid:
                    continue
                value = clip.GetClipboardData(wc.CF_UNICODETEXT) if clip.IsClipboardFormatAvailable(wc.CF_UNICODETEXT) else ""
                match = LINK_RE.fullmatch(value.strip())
                if match and clip.GetClipboardSequenceNumber() != seq:
                    clip.EmptyClipboard()
                    for fmt, raw in data:
                        clip.SetClipboardData(fmt, raw)
                    for fmt in list(bitmaps):
                        if not user32.SetClipboardData(fmt, bitmaps[fmt]):
                            raise ValueError("无法恢复剪贴板里的原始位图。")
                        del bitmaps[fmt]
                    if win32gui.GetForegroundWindow() != codex_hwnd:
                        break
                    return match.group(1)
            finally:
                clip.CloseClipboard()
    raise ValueError("未能读取当前 Codex 聊天深度链接。")


def detect(hwnd: int, *, allow_ui_copy: bool = False, own_hwnd: int = 0) -> Optional[SessionRef]:
    """识别 Codex 桌面端窗口及当前会话。

    - 不属于 Codex 桌面端返回 `None`。
    - 属于 Codex 桌面端但未打开具体聊天，或被动模式下无法直接读取 `thread_id` 时抛 `NoSession("codex", ...)`。
    """
    if not is_codex_window(hwnd):
        return None

    win_title = get_window_title(hwnd).strip()
    tid = extract_thread_id(win_title)
    if tid:
        return SessionRef(platform=PLATFORM, key=tid, label=win_title, link=_thread_link(tid))

    doc_title, doc_val = _read_uia_document_info(hwnd)
    tid = extract_thread_id(doc_val or "") or extract_thread_id(doc_title)
    if tid:
        return SessionRef(platform=PLATFORM, key=tid, label=doc_title or win_title, link=_thread_link(tid))

    if allow_ui_copy and own_hwnd:
        tid = copy_chat_id(hwnd, own_hwnd, expected_title=doc_title)
        return SessionRef(platform=PLATFORM, key=tid, label=doc_title or win_title, link=_thread_link(tid))

    raise NoSession(
        PLATFORM,
        f"已识别 Codex 聊天「{doc_title}」，但被动轮询无法直接读取 thread_id（需点击悬浮按钮触发复制深度链接）",
    )
