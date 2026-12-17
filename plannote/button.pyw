"""本地受支持对话平台的标题栏跟随按钮（tkinter，点击才识别当前会话，无后台守护）。

职责：
1. 使用 `plannote.paths.BUTTON_MUTEX` 保证单实例运行，并预留标题栏右侧边距。
2. 为每个可见的受支持平台主窗口（Codex / Antigravity / DeepSeek 桌面端，可多开）各挂一个
   贴边按钮：WinEvent Hook 实时跟随前台切换、移动/缩放、最小化/还原，按钮始终紧贴宿主窗口
   的 Z 序上方（像原生标题栏元素一样被前面的窗口遮挡，而不是悬浮在所有窗口之上）。
   绝不盯浏览器地址栏、绝不主动抓取会话或轮询 AI。
3. 只有用户点击某个窗口上的「方案便签」按钮时，才识别该窗口对应的会话并通过 IPC 打开/聚焦
   `window.pyw`。
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
from pathlib import Path
import queue
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import messagebox
from typing import Any, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from plannote import ipc, models, paths  # noqa: E402
from plannote.detect import NoSession, get_window_class, get_window_title  # noqa: E402
from plannote.detect import antigravity as antigravity_detect  # noqa: E402
from plannote.detect import codex_silent
from plannote.detect import codex as codex_detect  # noqa: E402
from plannote.detect import deepseek as deepseek_detect  # noqa: E402


def detect_window_platform(hwnd: int) -> Optional[str]:
    """仅根据窗口句柄与可执行路径判断所属本地对话平台，不做 UIA 会话抓取，也不盯浏览器。"""
    if not hwnd:
        return None
    if codex_detect.is_codex_window(hwnd):
        return "codex"
    if antigravity_detect.is_antigravity_window(hwnd):
        return "antigravity"
    if deepseek_detect.is_deepseek_window(hwnd):
        return "deepseek"
    return None


def detect_foreground_target() -> tuple[int, Optional[str]]:
    """轻量检查前台窗口是否为受支持的本地对话平台窗口。"""
    import win32gui

    hwnd = win32gui.GetForegroundWindow()
    if not hwnd or win32gui.IsIconic(hwnd):
        return 0, None
    return hwnd, detect_window_platform(hwnd)


def compute_button_rect(
    win_rect: tuple[int, int, int, int],
    dpi: int = 96,
) -> Optional[tuple[int, int, int, int]]:
    """计算标题栏跟随按钮位置（避开原生窗口控制按钮，避免重叠）。

    默认按钮位于 `(right - 344*scale, top + 4*scale, 92*scale, 23*scale)`，留出右侧间距。
    窗口过窄（< 560*scale）时返回 None 表示隐藏。
    """
    left, top, right, _ = win_rect
    scale = (dpi or 96) / 96.0
    if right - left < 560 * scale:
        return None
    width = round(92 * scale)
    height = round(23 * scale)
    x = max(left + round(8 * scale), right - round((448 if paths.PREVIEW else 344) * scale))
    y = top + round(4 * scale)
    return (x, y, width, height)


def session_to_ipc_payload(
    session: models.SessionRef,
    *,
    focus: bool = True,
) -> dict[str, Any]:
    """构造发往 `window.pyw` 的 IPC 消息体。"""
    return {
        "action": "focus" if focus else "sync",
        "focus": focus,
        "session": {
            "platform": session.platform,
            "key": session.key,
            "label": session.label,
            "link": session.link,
            "link_note": session.link_note,
        },
    }


def clear_session_ipc_payload(
    platform: Optional[str],
    reason: str,
    *,
    focus: bool = False,
) -> dict[str, Any]:
    """构造清空上一任务上下文的 IPC 消息体。"""
    return {
        "action": "clear_session",
        "focus": focus,
        "platform": platform,
        "reason": reason,
    }


def build_window_launch_args(session: Optional[models.SessionRef] = None) -> list[str]:
    """构造启动 `plannote/window.pyw` 的命令行参数（采用 --flag=value 避免以短横线开头的标题被误判为参数）。"""
    python_exe = paths.PYTHONW if Path(paths.PYTHONW).is_file() else paths.PYTHON
    args = [python_exe, str(paths.ROOT / "plannote" / "window.pyw")]
    if session is not None:
        args.extend([f"--platform={session.platform}", f"--key={session.key}"])
        if session.label:
            args.append(f"--label={session.label}")
        if session.link:
            args.append(f"--link={session.link}")
        if session.link_note:
            args.append(f"--link-note={session.link_note}")
    return args


def _log_button_event(message: str) -> None:
    """轻量诊断日志（上限约 64KB 自动截断，仅记录平台与会话键，不记录对话正文）。"""
    try:
        from datetime import datetime, timezone
        log_path = paths.ensure_data() / "button.log"
        ts = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{ts}] {message}\n"
        if log_path.is_file() and log_path.stat().st_size > 65536:
            tail = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-120:]
            log_path.write_text("\n".join(tail) + "\n" + line, encoding="utf-8")
        else:
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(line)
    except Exception:
        pass


def _find_visible_platform_window_below(exclude_hwnd: int = 0) -> tuple[int, Optional[str]]:
    """沿 Z 序向下找最近的可见目标平台窗口（兼容旧的回退入口）。"""
    try:
        import win32con as wc
        import win32gui

        hwnd = win32gui.GetTopWindow(0)
        steps = 0
        while hwnd and steps < 64:
            steps += 1
            if hwnd != exclude_hwnd and win32gui.IsWindowVisible(hwnd) and not win32gui.IsIconic(hwnd):
                plat = detect_window_platform(hwnd)
                if plat is not None:
                    return hwnd, plat
            hwnd = win32gui.GetWindow(hwnd, wc.GW_HWNDNEXT)
    except Exception:
        pass
    return 0, None


def _send_ipc(payload: dict[str, Any], *, port: int = paths.PORT, timeout: float = 0.25) -> bool:
    return ipc.request(payload, port=port, timeout=timeout).get("ok") is True


def _window_owner_running() -> bool:
    """检查便签窗口进程的命名互斥体是否存在（存在就快速走 IPC，不存在就别等连接超时）。"""
    if sys.platform != "win32":
        return True
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.OpenMutexW.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenMutexW(0x00100000, False, ipc.mutex_name())
        if handle:
            kernel32.CloseHandle(handle)
            return True
        return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED：互斥体存在但不可访问
    except Exception:
        return True


def _launch_window(session: Optional[models.SessionRef] = None, *, empty=None) -> None:
    args = build_window_launch_args(session)
    if empty:
        args.append(f"--empty-reason={empty['reason']}")
        if empty.get("platform"):
            args.append(f"--platform={empty['platform']}")
    kwargs: dict[str, Any] = {"cwd": str(paths.ROOT)}
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
    subprocess.Popen(args, **kwargs)


class _ButtonEntry:
    """一个宿主窗口 + 它的标题栏按钮。"""

    __slots__ = ("target_hwnd", "platform", "top", "button", "hwnd", "position", "busy")

    def __init__(
        self,
        target_hwnd: int,
        platform: str,
        top: tk.Toplevel,
        button: tk.Button,
        hwnd: int,
    ) -> None:
        self.target_hwnd = target_hwnd
        self.platform = platform
        self.top = top
        self.button = button
        self.hwnd = hwnd
        self.position: Optional[tuple[int, int, int, int]] = None
        self.busy = False


class FloatingButton:
    """每个受支持平台窗口各挂一个跟随按钮（可同时多开）。"""

    def __init__(self, root: tk.Tk, previous_foreground: int = 0) -> None:
        self.root = root
        self.stop_event = None
        if paths.PREVIEW:
            import win32event
            self.stop_event = win32event.CreateEvent(None, True, False, paths.BUTTON_MUTEX + "Stop")
        self.entries: dict[int, _ButtonEntry] = {}
        self._pid_hooks: dict[int, list[Any]] = {}
        self._last_sync_marker: object = ("none",)
        self._pending_marker: object = None
        self._sync_serial = 0
        self._results: queue.Queue[tuple[Any, ...]] = queue.Queue()
        self._ipc_outbox: queue.Queue[tuple[int, dict[str, Any], object] | None] = queue.Queue()
        self._ipc_sender_stop = threading.Event()
        self._ipc_sender_thread = threading.Thread(
            target=self._ipc_sender_loop, daemon=True
        )
        self._ipc_sender_thread.start()
        self._hook_handles: list[Any] = []
        self._hook_cb: Any = None
        self._hook_proc_type: Any = None
        self._foreground_changed = False
        self._poll_ticks = 0
        self._closed = False
        self._poll_timer = None
        self._reconciling = False
        self._previous_foreground = previous_foreground

        self._user32 = ctypes.windll.user32
        self._dwm = ctypes.windll.dwmapi
        try:
            # 固定原型可避免 64 位句柄被默认的 c_int 截断，也省去每次调用的类型推断。
            self._user32.GetDpiForWindow.argtypes = [wintypes.HWND]
            self._user32.GetDpiForWindow.restype = wintypes.UINT
            self._dwm.DwmGetWindowAttribute.argtypes = [
                wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
            ]
            self._dwm.DwmGetWindowAttribute.restype = ctypes.c_long
        except Exception:
            pass

        root.withdraw()
        root.update_idletasks()
        import win32con as wc
        import win32gui
        self.root_hwnd = win32gui.GetAncestor(root.winfo_id(), wc.GA_ROOT)
        self._install_tracking_hooks()
        self._reconcile()
        self.poll()

    # ------------------------------------------------------------------
    # 宿主窗口发现与按钮生命周期
    # ------------------------------------------------------------------
    def _base_label(self) -> str:
        return "交接预览" if paths.PREVIEW else "方案便签"

    def _list_target_windows(self) -> dict[int, str]:
        """枚举所有可见的受支持平台主窗口（含图标化的窗口，由按钮自身决定隐藏）。"""
        import win32con as wc
        import win32gui

        found: dict[int, str] = {}

        def _callback(hwnd: int, _lparam: int) -> bool:
            try:
                if not win32gui.IsWindowVisible(hwnd):
                    return True
                exstyle = win32gui.GetWindowLong(hwnd, wc.GWL_EXSTYLE)
                if exstyle & (wc.WS_EX_TOOLWINDOW | wc.WS_EX_NOACTIVATE):
                    return True
                if win32gui.GetWindow(hwnd, wc.GW_OWNER):
                    return True
                platform = detect_window_platform(hwnd)
                if platform is not None:
                    found[hwnd] = platform
            except Exception:
                pass
            return True

        try:
            win32gui.EnumWindows(_callback, 0)
        except Exception:
            pass
        return found

    def _restore_foreground_if_stolen(self, previous: int, own_hwnd: int) -> None:
        try:
            import win32gui

            if win32gui.GetForegroundWindow() != own_hwnd:
                return
            target = previous if previous and previous != own_hwnd else self._previous_foreground
            if target and target != own_hwnd and win32gui.IsWindow(target):
                win32gui.SetForegroundWindow(target)
        except Exception:
            pass

    def _create_entry(self, target_hwnd: int, platform: str) -> Optional[_ButtonEntry]:
        import win32con as wc
        import win32gui

        top = None
        try:
            top = tk.Toplevel(self.root)
            top.withdraw()
            top.overrideredirect(True)
            top.configure(bg="#e2ece5")
            try:
                top.attributes("-topmost", False)
            except Exception:
                pass
            button = tk.Button(
                top,
                text=self._base_label(),
                font=("Microsoft YaHei UI", 9),
                relief="flat",
                borderwidth=0,
                fg="#1e3a2f",
                bg="#e2ece5",
                activeforeground="#142b22",
                activebackground="#cfe2d5",
                cursor="hand2",
                takefocus=False,
            )
            button.pack(fill="both", expand=True)
            button.configure(command=lambda h=target_hwnd: self._on_entry_click(h))
            button.bind(
                "<Button-3>",
                lambda event, h=target_hwnd: self._show_menu(event, h),
            )
            top.update_idletasks()
            hwnd = win32gui.GetAncestor(top.winfo_id(), wc.GA_ROOT)
            styles = win32gui.GetWindowLong(hwnd, wc.GWL_EXSTYLE)
            win32gui.SetWindowLong(
                hwnd,
                wc.GWL_EXSTYLE,
                styles | wc.WS_EX_TOOLWINDOW | wc.WS_EX_NOACTIVATE,
            )
            # 让 Tk 认为窗口已映射（后续 Win32 调整尺寸时子控件会跟随），但全程留在屏幕外，
            # 真正显示由 _place_above_target 以 SWP_NOACTIVATE 完成，不抢用户焦点。
            previous = win32gui.GetForegroundWindow()
            top.geometry("1x1-10000-10000")
            top.deiconify()
            top.update_idletasks()
            win32gui.SetWindowPos(
                hwnd,
                0,
                0,
                0,
                0,
                0,
                wc.SWP_NOACTIVATE
                | wc.SWP_HIDEWINDOW
                | wc.SWP_NOZORDER
                | wc.SWP_NOMOVE
                | wc.SWP_NOSIZE,
            )
            self._restore_foreground_if_stolen(previous, hwnd)
        except Exception:
            if top is not None:
                try:
                    top.destroy()
                except Exception:
                    pass
            return None
        entry = _ButtonEntry(target_hwnd, platform, top, button, hwnd)
        self.entries[target_hwnd] = entry
        self._ensure_pid_hook(target_hwnd)
        return entry

    def _destroy_entry(self, target_hwnd: int) -> None:
        entry = self.entries.pop(target_hwnd, None)
        if entry is None:
            return
        try:
            entry.top.destroy()
        except Exception:
            pass

    def _reconcile(self) -> None:
        """让按钮集合与当前所有可见/图标化的目标窗口保持一致（支持多开）。"""
        if self._closed or self._reconciling:
            return
        import win32gui

        self._reconciling = True
        try:
            targets = self._list_target_windows()
            for hwnd, platform in targets.items():
                entry = self.entries.get(hwnd)
                if entry is not None:
                    entry.platform = platform
                    continue
                try:
                    rect = self._target_rect(hwnd)
                    dpi = self._user32.GetDpiForWindow(wintypes.HWND(hwnd)) or 96
                    if compute_button_rect(rect, dpi=dpi) is None:
                        continue  # 太窄的小弹窗不挂按钮
                except Exception:
                    continue
                self._create_entry(hwnd, platform)
            for hwnd in list(self.entries):
                if hwnd not in targets or not win32gui.IsWindow(hwnd):
                    self._destroy_entry(hwnd)
            self._prune_pid_hooks()
        finally:
            self._reconciling = False

    # ------------------------------------------------------------------
    # 每个按钮的跟随/隐藏与 Z 序
    # ------------------------------------------------------------------
    def _target_rect(self, hwnd: int) -> tuple[int, int, int, int]:
        import win32gui

        rect = wintypes.RECT()
        if (
            self._dwm.DwmGetWindowAttribute(
                wintypes.HWND(hwnd), 9, ctypes.byref(rect), ctypes.sizeof(rect)
            )
            != 0
        ):
            rect.left, rect.top, rect.right, rect.bottom = win32gui.GetWindowRect(hwnd)
        return rect.left, rect.top, rect.right, rect.bottom

    def _target_displayable(self, hwnd: int) -> bool:
        import win32gui

        try:
            if not hwnd or not win32gui.IsWindow(hwnd) or not win32gui.IsWindowVisible(hwnd):
                return False
            if win32gui.IsIconic(hwnd):
                return False
            cloaked = wintypes.DWORD(0)
            if (
                self._dwm.DwmGetWindowAttribute(
                    wintypes.HWND(hwnd), 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked)
                )
                == 0
                and cloaked.value
            ):
                return False  # 在其它虚拟桌面/被系统隐藏
        except Exception:
            return False
        return True

    def _hide_entry(self, entry: _ButtonEntry) -> None:
        import win32con as wc
        import win32gui

        try:
            if entry.hwnd and win32gui.IsWindow(entry.hwnd):
                if entry.position is not None or win32gui.IsWindowVisible(entry.hwnd):
                    win32gui.SetWindowPos(
                        entry.hwnd,
                        0,
                        0,
                        0,
                        0,
                        0,
                        wc.SWP_NOACTIVATE
                        | wc.SWP_HIDEWINDOW
                        | wc.SWP_NOZORDER
                        | wc.SWP_NOMOVE
                        | wc.SWP_NOSIZE,
                    )
        except Exception:
            pass
        entry.position = None

    def _place_above_target(
        self,
        entry: _ButtonEntry,
        position: tuple[int, int, int, int],
    ) -> None:
        """把按钮插到宿主窗口正上方一层，使其随宿主一起被更前面的窗口遮挡。"""
        import win32con as wc
        import win32gui

        target = entry.target_hwnd
        prev = win32gui.GetWindow(target, wc.GW_HWNDPREV)
        after = 0  # HWND_TOP：非置顶窗口的最上层（所有置顶窗之下）
        try:
            target_topmost = bool(
                win32gui.GetWindowLong(target, wc.GWL_EXSTYLE) & wc.WS_EX_TOPMOST
            )
        except Exception:
            target_topmost = False
        if target_topmost:
            after = prev if prev else wc.HWND_TOPMOST
        elif prev:
            try:
                if not (win32gui.GetWindowLong(prev, wc.GWL_EXSTYLE) & wc.WS_EX_TOPMOST):
                    after = prev
            except Exception:
                after = 0
        win32gui.SetWindowPos(
            entry.hwnd,
            after,
            *position,
            wc.SWP_NOACTIVATE | wc.SWP_SHOWWINDOW,
        )

    def _follow_entry(self, entry: _ButtonEntry) -> None:
        """把按钮贴到宿主标题栏并维持紧邻宿主的 Z 序；不需要移动时不调用 SetWindowPos。"""
        import win32con as wc
        import win32gui

        if not entry.hwnd:
            return
        if not self._target_displayable(entry.target_hwnd):
            self._hide_entry(entry)
            return
        try:
            left, top, right, bottom = self._target_rect(entry.target_hwnd)
            dpi = self._user32.GetDpiForWindow(wintypes.HWND(entry.target_hwnd)) or 96
        except Exception:
            self._hide_entry(entry)
            return
        position = compute_button_rect((left, top, right, bottom), dpi=dpi)
        if position is None:
            self._hide_entry(entry)
            return
        try:
            visible = bool(
                win32gui.IsWindow(entry.hwnd) and win32gui.IsWindowVisible(entry.hwnd)
            )
            prev = win32gui.GetWindow(entry.target_hwnd, wc.GW_HWNDPREV)
            if prev == entry.hwnd:
                # 隐藏的按钮仍可能紧邻宿主。把自己作为插入参照会让 Windows 忽略显示请求。
                if not visible or entry.position != position:
                    win32gui.SetWindowPos(
                        entry.hwnd,
                        0,
                        *position,
                        wc.SWP_NOACTIVATE | wc.SWP_NOZORDER | wc.SWP_SHOWWINDOW,
                    )
                entry.position = position
            else:
                # 首次显示、切换前台或宿主 Z 序变化后，重新插到宿主正上方。
                self._place_above_target(entry, position)
                entry.position = position
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 事件驱动的跟随（WinEvent Hook + 轻量定时兜底）
    # ------------------------------------------------------------------
    def _install_tracking_hooks(self) -> None:
        """全局监听前台切换与最小化/还原；位置变化钩子按目标进程单独安装。"""
        try:
            WinEventProc = ctypes.WINFUNCTYPE(
                None,
                wintypes.HANDLE,
                wintypes.DWORD,
                wintypes.HWND,
                wintypes.LONG,
                wintypes.LONG,
                wintypes.DWORD,
                wintypes.DWORD,
            )
            self._hook_proc_type = WinEventProc
            user32 = self._user32
            user32.SetWinEventHook.argtypes = [
                wintypes.DWORD, wintypes.DWORD, wintypes.HMODULE, WinEventProc,
                wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
            ]
            user32.SetWinEventHook.restype = wintypes.HANDLE
            user32.UnhookWinEvent.argtypes = [wintypes.HANDLE]
            user32.UnhookWinEvent.restype = wintypes.BOOL

            def _callback(_hook, event, hwnd, id_object, id_child, _thread, _when):
                self._on_win_event(event, hwnd, id_object, id_child)

            self._hook_cb = WinEventProc(_callback)
            ranges = (
                (0x0003, 0x0003),  # EVENT_SYSTEM_FOREGROUND
                (0x0016, 0x0017),  # EVENT_SYSTEM_MINIMIZESTART / MINIMIZEEND
            )
            for low, high in ranges:
                handle = user32.SetWinEventHook(low, high, None, self._hook_cb, 0, 0, 0)
                if handle:
                    self._hook_handles.append(handle)
        except Exception:
            self._hook_handles = []

    def _remove_tracking_hooks(self) -> None:
        if self._hook_handles:
            try:
                for handle in self._hook_handles:
                    self._user32.UnhookWinEvent(handle)
            except Exception:
                pass
        self._hook_handles = []

    def _ensure_pid_hook(self, hwnd: int) -> None:
        try:
            import win32process

            _, pid = win32process.GetWindowThreadProcessId(hwnd)
        except Exception:
            pid = 0
        if not pid or pid in self._pid_hooks:
            return
        handles: list[Any] = []
        try:
            if self._hook_cb is not None:
                # 只订阅宿主进程内的顶层窗口位置变化，避免全局鼠标/控件事件开销。
                handle = self._user32.SetWinEventHook(
                    0x800B, 0x800B, None, self._hook_cb, pid, 0, 0
                )
                if handle:
                    handles.append(handle)
        except Exception:
            pass
        self._pid_hooks[pid] = handles

    def _prune_pid_hooks(self) -> None:
        active: set[int] = set()
        try:
            import win32process
            for hwnd in self.entries:
                _, pid = win32process.GetWindowThreadProcessId(hwnd)
                if pid:
                    active.add(pid)
        except Exception:
            pass
        for pid in list(self._pid_hooks):
            if pid in active:
                continue
            for handle in self._pid_hooks.pop(pid):
                try:
                    self._user32.UnhookWinEvent(handle)
                except Exception:
                    pass

    def _remove_pid_hooks(self) -> None:
        for handles in self._pid_hooks.values():
            for handle in handles:
                try:
                    self._user32.UnhookWinEvent(handle)
                except Exception:
                    pass
        self._pid_hooks = {}

    def _on_win_event(self, event: int, hwnd: int, id_object: int, id_child: int) -> None:
        try:
            if self._closed:
                return
            if event == 0x800B:  # 位置/大小变化：只认顶层窗口自身
                if id_object == 0 and id_child == 0:
                    entry = self.entries.get(hwnd)
                    if entry is not None:
                        self._follow_entry(entry)
            elif event == 0x0003:
                # WinEvent 可在 Tcl 处理消息时重入。此处不能创建、销毁或刷新 Tk 窗口。
                # 同一帧内的前台切换合并一次，交给 Tk 自己的定时器处理。
                self._foreground_changed = True
            elif event == 0x0016:  # 最小化开始
                entry = self.entries.get(hwnd)
                if entry is not None:
                    self._hide_entry(entry)
            elif event == 0x0017:  # 最小化还原
                entry = self.entries.get(hwnd)
                if entry is not None:
                    self._follow_entry(entry)
        except Exception:
            pass

    def shutdown(self) -> None:
        """退出跟随按钮：移除窗口事件钩子、销毁所有按钮并关闭 Tk 根窗口。"""
        if getattr(self, "_closed", False):
            return
        self._closed = True
        self._remove_tracking_hooks()
        self._remove_pid_hooks()
        try:
            if self._poll_timer is not None:
                self.root.after_cancel(self._poll_timer)
        except Exception:
            pass
        for hwnd in list(self.entries):
            self._destroy_entry(hwnd)
        try:
            self.root.destroy()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 点击识别与便签窗口 IPC
    # ------------------------------------------------------------------
    def _ipc_sender_loop(self) -> None:
        """串行发送后台同步指令，避免快速切换窗口时乱序到达或阻塞 Tk 主线程。"""
        while not self._ipc_sender_stop.is_set():
            try:
                item = self._ipc_outbox.get(timeout=0.2)
            except queue.Empty:
                continue
            if item is None:
                break
            serial, payload, marker = item
            focus = payload.get("focus") is True
            if not focus and serial != self._sync_serial:
                continue
            if focus:
                # 窗口进程不存在时不必等本地端口连接超时，立刻启动；存在时多给页面构建一点时间。
                delivered = _send_ipc(payload, timeout=2.0) if _window_owner_running() else False
            else:
                delivered = _send_ipc(payload, timeout=0.25)
            if focus and not delivered:
                try:
                    if payload.get("action") == "clear_session":
                        _launch_window(empty=payload)
                    else:
                        _launch_window(models.SessionRef(**payload["session"]))
                except OSError:
                    self._results.put(("error", 0, "便签窗口启动失败，请重新点击按钮。"))
            self._results.put(("delivery", serial, marker, delivered))

    def _sync_window_async(self, payload: dict[str, Any], marker: object) -> None:
        known = self._pending_marker if self._pending_marker is not None else self._last_sync_marker
        if not payload.get("focus") and known == marker:
            return
        self._sync_serial += 1
        self._pending_marker = marker
        self._ipc_outbox.put((self._sync_serial, payload, marker))

    def _handle_result(self, item: tuple[Any, ...]) -> None:
        kind = item[0]
        if kind == "delivery":
            _, serial, marker, delivered = item
            if serial == self._sync_serial:
                self._pending_marker = None
                self._last_sync_marker = marker if delivered else None
            return
        target_hwnd = item[1] if len(item) > 1 else 0
        value = item[2] if len(item) > 2 else None
        entry = self.entries.get(target_hwnd) if target_hwnd else None
        if entry is not None:
            entry.busy = False
            try:
                entry.button.configure(text=self._base_label())
            except Exception:
                pass
        if kind == "error" and value:
            messagebox.showinfo("方案便签", str(value), parent=self.root)
        elif kind == "nosession" and isinstance(value, tuple):
            plat, reason = value
            self._sync_window_async(
                clear_session_ipc_payload(plat, reason, focus=True),
                ("nosession", plat, reason),
            )
        elif kind == "session" and isinstance(value, models.SessionRef):
            self._open_with_session(value)

    def poll(self) -> None:
        if getattr(self, "_closed", False):
            return
        if getattr(self, "stop_event", None):
            import win32event
            if win32event.WaitForSingleObject(self.stop_event, 0) == 0:
                self.shutdown()
                return
        while not self._results.empty():
            try:
                item = self._results.get_nowait()
            except queue.Empty:
                break
            self._handle_result(item)

        self._poll_ticks += 1
        any_visible = False
        try:
            for entry in list(self.entries.values()):
                self._follow_entry(entry)
                if entry.position is not None:
                    any_visible = True
        except Exception:
            pass
        busy = any(entry.busy for entry in self.entries.values())
        try:
            reconcile_every = 20 if (any_visible or busy) else 2
            if self._foreground_changed or self._poll_ticks % reconcile_every == 0:
                self._foreground_changed = False
                self._reconcile()
        except Exception:
            pass
        try:
            delay = 16 if (any_visible or busy) else 100
            self._poll_timer = self.root.after(delay, self.poll)
        except Exception:
            pass

    def _open_with_session(self, session: models.SessionRef) -> None:
        marker = ("session", session.platform, session.key)
        _log_button_event(f"open_session platform={session.platform} key={session.key}")
        self._sync_window_async(session_to_ipc_payload(session, focus=True), marker)

    def _on_entry_click(self, target_hwnd: int, *, manual=False) -> None:
        entry = self.entries.get(target_hwnd)
        if entry is None or entry.busy:
            return
        import win32gui

        if not win32gui.IsWindow(target_hwnd):
            self._reconcile()
            return
        try:
            # Codex 默认直接读取目标窗口，仅手动复制需要前台。
            if (manual or entry.platform != "codex") and win32gui.GetForegroundWindow() != target_hwnd:
                win32gui.SetForegroundWindow(target_hwnd)
        except Exception:
            pass
        entry.busy = True
        try:
            entry.button.configure(text="识别中…")
        except Exception:
            pass
        threading.Thread(
            target=self._resolve_click,
            args=(target_hwnd, entry.platform, True) if manual else (target_hwnd, entry.platform),
            daemon=True,
        ).start()

    def on_click(self, target_hwnd: Optional[int] = None) -> None:
        """兼容无参入口：有按钮时点第一个宿主；否则直接打开空白便签窗口。"""
        if target_hwnd is not None:
            self._on_entry_click(int(target_hwnd))
            return
        if self.entries:
            self._on_entry_click(next(iter(self.entries)))
            return
        _log_button_event("click_fallback_open no active platform hwnd")
        if not _send_ipc({"action": "open"}, timeout=0.4):
            _launch_window(None)

    def _resolve_click(self, target_hwnd: int, platform: str, manual=False) -> None:
        try:
            if platform == "codex":
                ref = codex_silent.detect(target_hwnd) if not manual else codex_detect.detect(
                    target_hwnd, allow_ui_copy=True, own_hwnd=self.root_hwnd
                )
                if ref is None:
                    _log_button_event("codex detect returned None")
                    self._results.put(("error", target_hwnd, "请先打开一段本地 Codex 聊天。"))
                    return
            elif platform == "antigravity":
                ref = antigravity_detect.detect(target_hwnd)
                if ref is None:
                    _log_button_event(f"antigravity detect returned None hwnd={target_hwnd}")
                    self._results.put(("nosession", target_hwnd, ("antigravity", "未能确定当前 Antigravity 会话，请打开具体对话后重试。")))
                    return
            elif platform == "deepseek":
                ref = deepseek_detect.detect(target_hwnd)
                if ref is None:
                    _log_button_event(f"deepseek detect returned None hwnd={target_hwnd}")
                    self._results.put(("nosession", target_hwnd, ("deepseek", "未能确定当前 DeepSeek 会话，请打开具体对话后重试。")))
                    return
            else:
                self._results.put(("error", target_hwnd, f"暂不支持自动识别该平台：{platform}"))
                return
            self._results.put(("session", target_hwnd, ref))
        except NoSession as exc:
            diag = getattr(antigravity_detect, "_LAST_UIA_PROBE_DIAG", "") if platform == "antigravity" else ""
            diag_suffix = f" diag=[{diag}]" if diag else ""
            _log_button_event(f"nosession platform={platform} reason={exc.reason}{diag_suffix}")
            if platform == "codex":
                self._results.put(("error", target_hwnd, str(exc)))
            else:
                self._results.put(("nosession", target_hwnd, (exc.platform, exc.reason)))
        except ValueError as exc:
            _log_button_event(f"value_error platform={platform} err={exc}")
            self._results.put(("error", target_hwnd, str(exc)))
        except Exception as exc:
            _log_button_event(f"unexpected_error platform={platform} err={type(exc).__name__}")
            if platform == "codex":
                self._results.put(("error", target_hwnd, "未能确认当前对话。请重试或右键「方案便签」选择「通过复制链接打开」。"))
            else:
                self._results.put(("nosession", target_hwnd, (platform, f"识别当前 {platform} 会话失败，可直接在便签窗口手动切换或记录。")))

    def _show_menu(self, event: tk.Event, target_hwnd: int) -> None:
        actions = tk.Menu(self.root, tearoff=False)
        actions.add_command(
            label="打开便签窗口",
            command=lambda h=target_hwnd: self._on_entry_click(h),
        )
        if self.entries[target_hwnd].platform == "codex":
            actions.add_command(
                label="通过复制链接打开",
                command=lambda h=target_hwnd: self._on_entry_click(h, manual=True),
            )
        actions.add_command(
            label="查看同步方式",
            command=lambda: messagebox.showinfo(
                "方案便签同步方式",
                "当前模式：点击才识别会话 + 当前对话 AI 直连同步。\n"
                "· 零后台守护进程，不再调用外部 AI（agy / DeepSeek API）\n"
                "· 仅在点击「方案便签」时识别对应本地对话窗口（Codex / Antigravity / DeepSeek）\n"
                "· 多开的平台窗口各自显示自己的按钮\n"
                "· 绑定后由当前对话 AI 通过 Hook 自动读取总账并在有实质变化时顺手更新",
                parent=self.root,
            ),
        )
        actions.add_separator()
        actions.add_command(label="退出跟随按钮", command=self.shutdown)
        actions.tk_popup(event.x_root, event.y_root)


def main() -> int:
    import win32api
    import win32event
    import win32gui
    import winerror

    mutex = win32event.CreateMutex(None, False, paths.BUTTON_MUTEX)
    if win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS:
        mutex.Close()
        return 0
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        previous_foreground = win32gui.GetForegroundWindow()
        root = tk.Tk()
        root.withdraw()
        FloatingButton(root, previous_foreground)
        root.mainloop()
    finally:
        mutex.Close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
