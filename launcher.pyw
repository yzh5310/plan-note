"""Normal launcher: one lightweight click-to-detect button and optional window owner (no background daemon)."""
import argparse
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parent


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--button', action='store_true', help='登录时只启动跟随按钮（点击才识别当前会话，无后台守护）')
    args = parser.parse_args()
    from plannote.store import Store
    from plannote import paths
    Store()  # backup, bootstrap and idempotent read-only import before launching any worker
    subprocess.Popen([paths.PYTHONW, str(ROOT/'plannote/button.pyw')], cwd=ROOT,
                     creationflags=subprocess.CREATE_NO_WINDOW)
    if not args.button:
        subprocess.Popen([paths.PYTHONW, str(ROOT/'plannote/window.pyw')], cwd=ROOT,
                         creationflags=subprocess.CREATE_NO_WINDOW)


if __name__ == '__main__':
    try:
        main()
    except Exception as e:
        import tkinter.messagebox
        tkinter.messagebox.showerror('方案便签未启动', str(e))
