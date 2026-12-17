"""An in-memory editable drop target for desktop acceptance, with no send action."""
import ctypes
import tkinter as tk

import pythoncom
from win32com.server.util import wrap

from plannote.handoff import DROPEFFECT_COPY, FORMAT


class SampleReceiver:
    _public_methods_ = ["DragEnter", "DragOver", "DragLeave", "Drop"]
    _com_interfaces_ = [pythoncom.IID_IDropTarget]

    def __init__(self, editor):
        self.editor = editor
        self.accept = False

    def DragEnter(self, data, keys, point, effect):
        try:
            data.QueryGetData(FORMAT)
            self.accept = True
        except pythoncom.com_error:
            self.accept = False
        return self.DragOver(keys, point, effect)

    def DragOver(self, keys, point, effect):
        return effect & DROPEFFECT_COPY if self.accept else 0

    def DragLeave(self):
        self.accept = False

    def Drop(self, data, keys, point, effect):
        if not self.DragEnter(data, keys, point, effect):
            return 0
        raw = data.GetData(FORMAT).data
        value = raw[:len(raw) // 2 * 2].decode("utf-16-le").split("\0", 1)[0]
        x = point[0] - self.editor.winfo_rootx()
        y = point[1] - self.editor.winfo_rooty()
        self.editor.insert(f"@{x},{y}", value.replace("\r\n", "\n"))
        self.DragLeave()
        return DROPEFFECT_COPY


def run():
    root = tk.Tk()
    root.title("交接练习 · 本机空白草稿")
    root.geometry("420x300+24+60")
    editor = tk.Text(root, wrap="word", undo=True)
    editor.pack(fill="both", expand=True)
    root.update_idletasks()
    hwnd = editor.winfo_id()
    pythoncom.OleInitialize()
    try:
        pythoncom.RegisterDragDrop(hwnd, wrap(SampleReceiver(editor), pythoncom.IID_IDropTarget))
        try:
            root.protocol("WM_DELETE_WINDOW", root.quit)
            root.mainloop()
        finally:
            pythoncom.RevokeDragDrop(hwnd)
    finally:
        ctypes.windll.ole32.OleUninitialize()
        root.destroy()
    return 0
