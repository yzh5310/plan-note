"""Format the exact preview and offer only CF_UNICODETEXT to a Windows drop target."""
import ctypes
import re

import pythoncom
import win32api
import pywintypes
import win32con
import winerror
from win32com.shell.shellcon import DROPEFFECT_COPY
from win32com.server.exception import COMException
from win32com.server.util import NewEnum, wrap


# Omit the entire affected line, including paths containing spaces and quoted values.
_PRIVATE = re.compile(
    r"(?i)(?:[a-z]:[\\/]|\\\\[^\\]|(?:^|[\s=:(])(?:/[\w.]|~/)|https?://|"
    r"-----BEGIN .*PRIVATE KEY|(?:api[_ -]?key|token|password|secret|密码|密钥)"
    r"[\s\"']*[:=]|bearer\s+\S|(?:sk-|gh[pousr]_|github_pat_|AKIA)[\w-]{6,})"
)


def safe_excerpt(value, limit):
    value = re.sub(r"-----BEGIN [^\n]*PRIVATE KEY-----.*?(?:-----END [^\n]*PRIVATE KEY-----|\Z)",
                   "〔已隐藏疑似私密内容〕", value, flags=re.DOTALL)
    lines = value.replace('\x00', '〔空字符〕').splitlines()
    clean = '\n'.join('〔已隐藏疑似私密内容〕' if _PRIVATE.search(line) else line
                      for line in lines).strip() or '待补充'
    if len(clean) > limit:
        return clean[:limit] + '…〔已节选〕'
    return clean


def snapshot(store, task_id):
    project, title, fields = store.handoff_fields(task_id)
    lines = [f"{safe_excerpt(project, 60)} / {safe_excerpt(title, 60)}"]
    for label, value, state, source in fields:
        lines.append(f"{label}〔{state} · {source}〕\n{safe_excerpt(value, 540)}")
    return '\n\n'.join(lines)


FORMAT = (win32con.CF_UNICODETEXT, None, pythoncom.DVASPECT_CONTENT, -1, pythoncom.TYMED_HGLOBAL)


class UnicodeData:
    _com_interfaces_ = [pythoncom.IID_IDataObject]
    _public_methods_ = ("GetData GetDataHere QueryGetData GetCanonicalFormatEtc SetData "
                        "EnumFormatEtc DAdvise DUnadvise EnumDAdvise").split()

    def __init__(self, text):
        self.data = (text.replace('\r\n', '\n').replace('\r', '\n').replace('\n', '\r\n')
                     .replace('\0', '〔空字符〕'))

    def QueryGetData(self, fmt):
        if fmt[:4] != FORMAT[:4] or not fmt[4] & FORMAT[4]:
            raise COMException(hresult=winerror.DV_E_FORMATETC)

    def GetData(self, fmt):
        self.QueryGetData(fmt)
        medium = pythoncom.STGMEDIUM()
        medium.set(pythoncom.TYMED_HGLOBAL, self.data)
        return medium

    def EnumFormatEtc(self, direction):
        if direction != pythoncom.DATADIR_GET:
            raise COMException(hresult=winerror.E_NOTIMPL)
        return NewEnum([FORMAT], iid=pythoncom.IID_IEnumFORMATETC)

    def unsupported(self, *args):
        raise COMException(hresult=winerror.E_NOTIMPL)

    GetDataHere = GetCanonicalFormatEtc = SetData = unsupported
    DAdvise = DUnadvise = EnumDAdvise = unsupported


class DragSource:
    _com_interfaces_ = [pythoncom.IID_IDropSource]
    _public_methods_ = ['QueryContinueDrag', 'GiveFeedback']

    def __init__(self, closing):
        self.closing = closing
        self.cancelled = False

    def QueryContinueDrag(self, escape, keys):
        if escape or self.closing():
            self.cancelled = True
            return winerror.DRAGDROP_S_CANCEL
        if not keys & win32con.MK_LBUTTON:
            return winerror.DRAGDROP_S_DROP
        return winerror.S_OK

    def GiveFeedback(self, effect):
        return winerror.DRAGDROP_S_USEDEFAULTCURSORS


def drag_text(text, closing):
    try:
        win32api.GetCursorPos()
    except pywintypes.error:
        return '当前桌面无法读取鼠标位置，请在交互桌面拖动。'
    source = DragSource(closing)
    try:
        pythoncom.OleInitialize()
        try:
            result = pythoncom.DoDragDrop(
                wrap(UnicodeData(text), pythoncom.IID_IDataObject),
                wrap(source, pythoncom.IID_IDropSource), DROPEFFECT_COPY,
            )
        finally:
            ctypes.windll.ole32.OleUninitialize()
    except (OSError, pythoncom.com_error):
        return '系统拖放失败，请重试。'
    if source.cancelled:
        return '已取消拖动。'
    if result == DROPEFFECT_COPY:
        return '请核对目标输入框中的文字与原草稿。'
    return '目标未接收文字。'
