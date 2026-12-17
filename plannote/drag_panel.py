import ctypes
import tkinter as tk
from tkinter import ttk

import win32api
import win32con

from plannote import handoff, ui_style


class DragPanel(tk.Frame):
    def __init__(self, parent, view):
        sc = ui_style.dpi_scale(parent)
        fam = ui_style.pick_font_family(parent)
        super().__init__(parent, bg=ui_style.PANEL_BG, padx=ui_style.dp(10, sc), pady=ui_style.dp(8, sc), highlightbackground=ui_style.LINE, highlightthickness=1)
        self.view = view
        self._scale = sc
        self.press = None
        self.original = None
        self.status = tk.StringVar()
        tools = tk.Frame(self, bg=ui_style.PANEL_BG)
        tools.pack(fill="x", pady=(0, ui_style.dp(4, sc)))
        self.preview_button = tk.Button(
            tools, text="刷新预览", command=self.preview,
            bg=ui_style.TINT, fg=ui_style.GREEN, activebackground=ui_style.TINT_HOVER,
            relief="flat", borderwidth=0, padx=ui_style.dp(8, sc), pady=ui_style.dp(3, sc),
            font=(fam, 8), cursor="hand2", takefocus=False,
        )
        self.preview_button.pack(side="left")
        self.handle = tk.Label(
            tools, text="⋮⋮ 按住拖入草稿", cursor="hand2",
            bg=ui_style.GREEN, fg="white", padx=ui_style.dp(9, sc), pady=ui_style.dp(3, sc),
            font=(fam, 8, "bold"),
        )
        self.handle.pack(side="left", padx=ui_style.dp(6, sc))
        tk.Button(
            tools, text="隐去选中文字", command=self.redact,
            bg=ui_style.CARD_BG, fg=ui_style.INK, activebackground=ui_style.HOVER_BG,
            relief="flat", borderwidth=0, padx=ui_style.dp(8, sc), pady=ui_style.dp(3, sc),
            font=(fam, 8), cursor="hand2", takefocus=False,
        ).pack(side="left")
        tk.Button(
            tools, text="复制已核对文本", command=self.copy_text,
            bg=ui_style.TINT, fg=ui_style.GREEN, activebackground=ui_style.TINT_HOVER,
            relief="flat", borderwidth=0, padx=ui_style.dp(8, sc), pady=ui_style.dp(3, sc),
            font=(fam, 8, "bold"), cursor="hand2", takefocus=False,
        ).pack(side="left", padx=ui_style.dp(6, sc))
        tk.Label(
            self, textvariable=self.status, bg=ui_style.PANEL_BG, fg=ui_style.MUTED,
            wraplength=ui_style.dp(460, sc), justify="left", anchor="w", font=(fam, 8),
        ).pack(anchor="w", fill="x", pady=(0, ui_style.dp(4, sc)))
        editor_wrap = tk.Frame(self, bg=ui_style.INPUT_BORDER, padx=1, pady=1)
        self._editor_wrap = editor_wrap
        self.editor = tk.Text(
            editor_wrap, height=7, wrap="char", exportselection=False, state="disabled",
            borderwidth=0, relief="flat", bg=ui_style.CARD_BG, fg=ui_style.INK,
            font=(fam, 9), padx=ui_style.dp(8, sc), pady=ui_style.dp(6, sc),
            spacing2=ui_style.dp(3, sc),
        )
        self.scroll = ttk.Scrollbar(editor_wrap, orient="vertical", command=self.editor.yview, style="Warm.Vertical.TScrollbar")
        self.editor.configure(yscrollcommand=self.scroll.set)
        self.handle.bind("<ButtonPress-1>", self._press)
        self.handle.bind("<B1-Motion>", self._motion)
        self.handle.bind("<ButtonRelease-1>", lambda _: self.disarm())

    def disarm(self):
        self.press = None

    def reset(self):
        self.disarm()
        self.original = None
        self.editor.configure(state="normal")
        self.editor.delete("1.0", "end")
        self.editor.configure(state="disabled")
        self.editor.pack_forget()
        self.scroll.pack_forget()
        self._editor_wrap.pack_forget()
        self.status.set("")

    def _display(self, text):
        self.original = text
        self.editor.configure(state="normal")
        self.editor.delete("1.0", "end")
        self.editor.insert("1.0", text)
        self.editor.configure(state="disabled")
        self._editor_wrap.pack(fill="x")
        self.scroll.pack(side="right", fill="y")
        self.editor.pack(fill="x")
        self.status.set("请核对来源和检查状态。可选中文字并点击「隐去选中文字」，再拖动把手。")

    def redact(self):
        selected = self.editor.tag_ranges("sel")
        if not selected:
            self.status.set("请先选中要隐去的文字。")
            return
        start, end = selected
        lines = self.editor.get(f"{start} linestart", f"{end} lineend").splitlines()
        if any(line.startswith(("任务目的〔", "当前方案〔", "下一步〔")) for line in lines):
            self.status.set("请只选择字段正文，保留来源和检查状态。")
            return
        self.editor.configure(state="normal")
        self.editor.delete(start, end)
        self.editor.insert(start, "〔已隐去〕")
        self.editor.configure(state="disabled")

    def preview(self):
        task_id = self.view.current_task_id
        if task_id is not None:
            self._display(handoff.snapshot(self.view.store, task_id))

    def copy_text(self):
        task_id = self.view.current_task_id
        if task_id is None:
            return
        if self.original != handoff.snapshot(self.view.store, task_id):
            self.preview()
            self.status.set('总账已变化，请核对新内容后再复制。')
            return
        text = self.editor.get('1.0', 'end-1c')
        if not text.strip():
            self.status.set('请先展开并核对交接内容。')
            return
        self._copy_attempt(task_id, self.original, text)

    def _copy_attempt(self, task_id, original, text, attempt=0):
        if (task_id != self.view.current_task_id or original != handoff.snapshot(self.view.store, task_id)
                or text != self.editor.get('1.0', 'end-1c')):
            self.status.set('总账已变化，请重新核对后复制。')
            return
        # Explicit copy is user initiated. Nothing is pasted or sent to another application.
        import win32clipboard
        try:
            win32clipboard.OpenClipboard()
            try:
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardText(text, win32con.CF_UNICODETEXT)
            finally:
                win32clipboard.CloseClipboard()
        except Exception:
            if attempt < 2:
                self.status.set('剪贴板暂不可用，正在重试…')
                self.after(80, lambda: self._copy_attempt(task_id, original, text, attempt + 1))
            else:
                self.status.set('复制失败：剪贴板被占用或当前桌面不可访问，请稍后重试。预览内容已保留。')
            return
        self.status.set('已复制核对后的文本。请在目标草稿检查后自行发送。')

    def _press(self, event):
        if self.view.current_task_id is not None and not self.view.manager.dragging:
            self.press = self.view.current_task_id, event.x_root, event.y_root

    def _motion(self, event):
        if self.press is None:
            return
        task_id, x, y = self.press
        if (abs(event.x_root - x) < max(1, win32api.GetSystemMetrics(win32con.SM_CXDRAG))
                and abs(event.y_root - y) < max(1, win32api.GetSystemMetrics(win32con.SM_CYDRAG))):
            return
        self.disarm()
        if task_id != self.view.current_task_id or self.view is not self.view.manager.active:
            return
        latest = handoff.snapshot(self.view.store, task_id)
        if self.original != latest:
            self._display(latest)
            self.status.set("请先核对此次交接内容，再拖动把手。")
            return
        text = self.editor.get("1.0", "end-1c")
        if not text.strip() or len(text) > 2000:
            self.status.set("请将预览调整为 1 至 2000 个字符，再拖动。")
            return
        self.view.manager.dragging = True
        try:
            ctypes.windll.user32.ReleaseCapture()
            message = handoff.drag_text(text, self.view.manager.drag_cancelled)
            self.status.set(message)
        finally:
            self.view.manager.finish_drag()
