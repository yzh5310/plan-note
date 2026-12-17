"""The desktop UI owns a fresh STA; the detector suite may already own an MTA."""
import ctypes
from pathlib import Path
import sys
import tkinter as tk
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.coinit_flags = 2
import pythoncom
import win32con
import winerror
from win32com.server.util import wrap

from plannote import handoff
from plannote.sample_receiver import SampleReceiver


class OleChecks(unittest.TestCase):
    def test_ole_control_receives_exact_unicode_at_drop_point(self):
        root = tk.Tk()
        self.addCleanup(root.destroy)
        editor = tk.Text(root)
        editor.pack()
        editor.insert("1.0", "左端｜右端")
        editor.tag_add("sel", "1.0", "1.end")
        root.update()
        x, y, _, _ = editor.bbox("1.3")
        point = x + editor.winfo_rootx(), y + editor.winfo_rooty()
        pythoncom.OleInitialize()
        self.addCleanup(ctypes.windll.ole32.OleUninitialize)
        data = wrap(handoff.UnicodeData("交接甲🧪\n下一步乙"), pythoncom.IID_IDataObject)
        receiver = wrap(SampleReceiver(editor), pythoncom.IID_IDropTarget)
        pythoncom.RegisterDragDrop(editor.winfo_id(), receiver)
        self.addCleanup(pythoncom.RevokeDragDrop, editor.winfo_id())
        self.assertEqual(list(data.EnumFormatEtc(pythoncom.DATADIR_GET)), [handoff.FORMAT])
        self.assertEqual(receiver.DragEnter(data, 1, point, 1), 1)
        receiver.DragLeave()
        self.assertEqual(editor.get("1.0", "end-1c"), "左端｜右端")
        self.assertEqual(receiver.Drop(data, 0, point, 1), 1)
        self.assertEqual(editor.get("1.0", "end-1c"), "左端｜交接甲🧪\n下一步乙右端")
        drag = handoff.DragSource(lambda: False)
        self.assertEqual(drag.QueryContinueDrag(False, win32con.MK_LBUTTON), winerror.S_OK)
        self.assertEqual(drag.QueryContinueDrag(False, 0), winerror.DRAGDROP_S_DROP)
        self.assertEqual(drag.QueryContinueDrag(True, 1), winerror.DRAGDROP_S_CANCEL)

    def test_system_feedback(self):
        self.enterContext(mock.patch.object(handoff.win32api, "GetCursorPos", return_value=(0, 0)))
        for effect, message in [(0, "未接收"), (1, "核对")]:
            with mock.patch.object(pythoncom, "DoDragDrop", return_value=effect) as call:
                self.assertIn(message, handoff.drag_text("匿名", lambda: False))
                self.assertEqual(call.call_args.args[2], 1)
        def cancel(data, source, effect):
            source.QueryContinueDrag(True, 1)
            return 0
        with mock.patch.object(pythoncom, "DoDragDrop", side_effect=cancel):
            self.assertIn("取消", handoff.drag_text("匿名", lambda: False))


if __name__ == "__main__":
    unittest.main()
