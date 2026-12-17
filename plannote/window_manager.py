"""One Tk owner per data instance. Only the currently routed page is visible."""
import tkinter as tk

import win32con
import win32gui

from plannote import models, paths


class WindowManager:
    def __init__(self, root, store, make_view, listener=None):
        self.root = root
        self.store = store
        self.make_view = make_view
        self.listener = listener
        self.pages = {}
        self.active = None
        self.dragging = False
        self.close_pending = False
        self.pending = None
        self.ending = False
        self.timer = None
        if listener:
            self.timer = root.after(30, self.poll)

    def poll(self):
        self.listener.drain(self.dispatch)
        if not self.ending:
            self.timer = self.root.after(30, self.poll)

    def _page(self, task):
        group = task.get('ledger_group') if task else None
        key = ('group', group['id']) if group else (task["project_id"], task["id"]) if task else None
        if key not in self.pages:
            top = tk.Toplevel(self.root)
            top.withdraw()
            view = self.make_view(top, self.store, listen_port=None, manager=self)
            top.protocol("WM_DELETE_WINDOW", lambda v=view: self.request_window_close(v))
            self.pages[key] = view
        return self.pages[key]

    def _show(self, view, focus):
        previous = self.active
        if previous is view:
            if focus:
                view.root.deiconify()
                view.root.lift()
            return
        minimized = False
        if previous:
            minimized = previous.root.state() == "iconic"
            if previous.root.state() == "normal":
                view.root.geometry(previous.root.geometry())
            previous.drag_panel.disarm()
            previous.foreground_session = previous.unbound_session = None
            previous.root.withdraw()
        self.active = view
        top = view.root
        if focus:
            top.deiconify()
            top.lift()
        else:
            top.update_idletasks()
            hwnd = win32gui.GetAncestor(top.winfo_id(), win32con.GA_ROOT)
            style = win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE)
            win32gui.SetWindowLong(hwnd, win32con.GWL_EXSTYLE, style | win32con.WS_EX_NOACTIVATE)
            try:
                if minimized:
                    top.iconify()
                else:
                    top.deiconify()
                    win32gui.ShowWindow(hwnd, win32con.SW_SHOWNOACTIVATE)
            finally:
                win32gui.SetWindowLong(hwnd, win32con.GWL_EXSTYLE, style)

    def route_session(self, session, focus=False):
        self.store.ensure_independent(session)
        bound = self.store.get_session(session.platform, session.key)
        task = self.store.get_task(bound["task_id"]) if bound else None
        view = self._page(task)
        view.apply_session(session, bound)
        self._show(view, focus)

    def browse_task(self, task_id, focus=True):
        task = self.store.get_task(task_id)
        if task is None:
            raise ValueError("任务已不存在")
        view = self._page(task)
        view.foreground_session = view.unbound_session = None
        view.session_bar_label.configure(text="浏览任务 · " + task["project_name"] + " / " + task["title"])
        view.load_task(task_id)
        self._show(view, focus)

    def choose_project(self, project_id, session):
        view = self._page(None)
        view.current_project_id = project_id
        view.foreground_session = view.unbound_session = session
        if session:
            view.apply_session(session, None)
        else:
            view.clear_foreground_session(reason="请选择任务")
        self._show(view, True)

    def dispatch(self, payload):
        action = payload.get("action")
        if action == "ping":
            return self.status()
        if action == "stop_preview" and paths.PREVIEW:
            if self.dragging:
                self.close_pending = True
                self.pending = payload
            else:
                self.ending = True
                for view in self.pages.values():
                    view.close()
                self.root.quit()
            return {}
        if self.dragging:
            if not self.pending or self.pending.get("action") != "stop_preview":
                self.pending = payload
            return {"deferred": True}
        focus = payload.get("focus", True)
        if "session" in payload:
            data = payload["session"]
            session = models.SessionRef(data["platform"], data["key"], data.get("label") or data["key"],
                                        data.get("link"), data.get("link_note"))
            self.route_session(session, focus)
        elif action == "clear_session":
            view = self._page(None)
            view.clear_foreground_session(platform=payload.get("platform"), reason=payload.get("reason"))
            self._show(view, focus)
        elif "task_id" in payload:
            self.browse_task(int(payload["task_id"]), focus)
        elif action == "refresh" and self.active:
            self.active._refresh_all()
        else:
            self._show(self.active or self._page(None), focus)
        return self.status()

    def status(self):
        return {"windows": len(self.pages), "task_id": self.active.current_task_id if self.active else None}

    def drag_cancelled(self):
        # OLE owns the modal event loop. Collect IPC without rendering or changing source.
        if self.listener:
            self.listener.drain(self.dispatch)
        return self.close_pending

    def finish_drag(self):
        self.dragging = False
        pending, self.pending = self.pending, None
        if self.close_pending:
            self.close_pending = False
            self.close_view(self.active)
        if pending and not self.ending:
            self.dispatch(pending)

    def _shutdown(self):
        self.ending = True
        if self.timer:
            try:
                self.root.after_cancel(self.timer)
            except Exception:
                pass
            self.timer = None
        if self.listener:
            try:
                self.listener.close()
            except Exception:
                pass
            self.listener = None
        self.root.quit()

    def request_window_close(self, view):
        """用户点击窗口右上角关闭按钮时：直接关闭整个便签窗并立即释放 IPC 监听，不弹回旧缓存页。"""
        if self.dragging:
            self.close_pending = True
            return
        for page in list(self.pages.values()):
            try:
                page.close()
                page.root.destroy()
            except Exception:
                pass
        self.pages.clear()
        self.active = None
        self._shutdown()

    def close_view(self, view):
        if self.dragging:
            self.close_pending = True
            return
        key = next(key for key, page in self.pages.items() if page is view)
        del self.pages[key]
        view.close()
        view.root.destroy()
        self.active = None
        if self.pages:
            key = next(reversed(self.pages))
            if key is None:
                self.choose_project(self.pages[key].current_project_id, None)
            elif key[0] == 'group':
                self._show(self.pages[key], True)
            else:
                self.browse_task(key[1])
        else:
            self._shutdown()
