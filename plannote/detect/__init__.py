"""识别器：判断前台窗口是哪个平台的哪段会话。

约定：
- 每个平台一个模块：codex.py / antigravity.py / deepseek.py / multica_web.py
- 每个模块提供 `detect(hwnd: int) -> SessionRef | None`：hwnd 不属于本平台返回 None；
  属于本平台但没打开具体会话（或无法确定性识别当前会话）时抛 `NoSession(平台名)`。
- 本文件提供 `detect_foreground() -> tuple[int, SessionRef | None]`，依次调用各平台。
- `python -m plannote.detect --watch`：切换前台窗口时打印“平台 / 会话键 / 标题 / 链接或限制说明”。
"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Optional

from ..models import SessionRef


class NoSession(Exception):
    """前台窗口属于某个目标平台，但未打开具体会话或无法确定性识别当前会话。"""

    def __init__(self, platform: str, reason: str = "") -> None:
        self.platform = platform
        self.reason = reason or f"{platform} 未打开具体会话"
        super().__init__(self.reason)


@lru_cache(maxsize=64)
def get_process_path_by_pid(pid: int) -> Optional[Path]:
    """根据 PID 获取可执行文件路径；无权限或进程已退出时返回 None。"""
    if not pid:
        return None
    try:
        import pywintypes
        import win32api
        import win32process

        handle = win32api.OpenProcess(0x1000, False, pid)
        try:
            return Path(win32process.GetModuleFileNameEx(handle, 0))
        finally:
            handle.Close()
    except (ImportError, OSError, Exception):
        return None


def get_window_process_path(hwnd: int) -> Optional[Path]:
    """获取窗口所属进程的可执行文件路径。"""
    if not hwnd:
        return None
    try:
        import win32process

        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        return get_process_path_by_pid(pid)
    except (ImportError, Exception):
        return None


def get_window_class(hwnd: int) -> str:
    """获取窗口类名，失败时返回空串。"""
    if not hwnd:
        return ""
    try:
        import win32gui

        return win32gui.GetClassName(hwnd) or ""
    except (ImportError, Exception):
        return ""


def get_window_title(hwnd: int) -> str:
    """获取窗口标题，失败时返回空串。"""
    if not hwnd:
        return ""
    try:
        import win32gui

        return win32gui.GetWindowText(hwnd) or ""
    except (ImportError, Exception):
        return ""


def _detectors():
    from . import antigravity, codex, deepseek, multica_web

    return (codex, antigravity, deepseek, multica_web)


def detect_hwnd(hwnd: int) -> Optional[SessionRef]:
    """依次调用各平台识别器识别指定窗口句柄。"""
    if not hwnd:
        return None
    for mod in _detectors():
        ref = mod.detect(hwnd)
        if ref is not None:
            return ref
    return None


def detect_foreground() -> tuple[int, Optional[SessionRef]]:
    """识别当前前台窗口属于哪个平台的哪段会话。

    返回 `(hwnd, SessionRef | None)`；若前台窗口属于目标平台但无法确定具体会话，
    会向上抛出 `NoSession`。
    """
    import win32gui

    hwnd = win32gui.GetForegroundWindow()
    if not hwnd or win32gui.IsIconic(hwnd):
        return (hwnd or 0), None
    return hwnd, detect_hwnd(hwnd)


__all__ = [
    "NoSession",
    "detect_foreground",
    "detect_hwnd",
    "get_process_path_by_pid",
    "get_window_class",
    "get_window_process_path",
    "get_window_title",
]
