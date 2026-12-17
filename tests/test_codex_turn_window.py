import unittest
import subprocess
import sys
from pathlib import Path


class BoundWindow(unittest.TestCase):
    def test_refresh_text_without_ipc(self):
        # Run separately so Tk, preview paths and COM do not leak into other tests.
        script = r"""
import tempfile,os,sys,runpy,time,tkinter as tk,pythoncom
tmp=tempfile.TemporaryDirectory()
os.environ.update(CROSS_PLAN_NOTE_DATA=tmp.name,CODEX_THREAD_ID='ui-test',CROSS_PLAN_NOTE_PREVIEW='1')
from plannote import codex_turn as t
from plannote.window_manager import WindowManager
pythoncom.OleInitialize()
w=runpy.run_path('plannote/window.pyw')
s=t.bridge.Store()
root=tk.Tk();root.withdraw()
m=WindowManager(root,s,w['PlanNoteWindow'],None)
m.dispatch(dict(session=dict(platform='codex',key='ui-test',label='便签自动刷新验证'),focus=False))
v=m.active
def texts(widget):
 for c in widget.winfo_children():
  if 'text' in c.keys():yield str(c.cget('text'))
  if isinstance(c,tk.Text):yield c.get('1.0','end')
  yield from texts(c)
for turn,value in [('a','周五下午'),('b','周六上午')]:
 e=dict(hook_event_name='UserPromptSubmit',session_id='ui-test',turn_id=turn,prompt='按计划实施')
 assert t.hook(e)
 assert value not in ''.join(texts(v.body))
 t.finish('ui-test',turn,dict(plan=value))
 start=time.monotonic()
 while time.monotonic()-start<5:
  root.update();time.sleep(.03)
  if value in ''.join(texts(v.body)):break
 assert value in ''.join(texts(v.body))
 assert v._current_store_signature()==v._last_store_sig
root.destroy()
tmp.cleanup()
"""
        subprocess.run([sys.executable, '-B', '-X', 'utf8', '-c', script],
                       cwd=Path(__file__).resolve().parents[1], check=True, timeout=25)
