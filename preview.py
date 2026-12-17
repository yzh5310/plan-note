"""Run the handoff preview with its own data, button and window manager."""
import argparse
import os
from pathlib import Path
import runpy
import sys


def seed():
    import win32event
    from plannote import models, paths
    from plannote.store import Store

    guard = win32event.CreateMutex(None, False, paths.BUTTON_MUTEX + "Sample")
    try:
        if win32event.WaitForSingleObject(guard, 4000) not in (0, 128):
            raise SystemExit("匿名样本正在初始化，请稍后重试。")
        try:
            store = Store()
            for name, platform, key in (("甲", "codex", "sample-a"), ("乙", "deepseek", "sample-b")):
                pid = store.get_or_create_project("匿名项目" + name)
                existing = next((t for t in store.list_tasks(pid) if t["title"] == "交接练习"), None)
                tid = existing["id"] if existing else store.create_task(
                    pid, "交接练习", purpose="交接" + name + "🧪\n核对换行",
                    next="下一步" + name,
                )
                store.bind_session(tid, models.SessionRef(platform, key, "练习" + name), cursor="sample")
                if not store.list_changes(tid):
                    store.record_change(tid, models.Change("plan", "", "匿名方案" + name,
                                        None, "", "sample"), platform=platform, session_key=key)
                if name == "甲":
                    store.bind_session(tid, models.SessionRef("multica", "sample-a2", "另一来源"), cursor="sample")
        finally:
            win32event.ReleaseMutex(guard)
    finally:
        guard.Close()


def main():
    parser = argparse.ArgumentParser(description="交接预览（独立匿名数据）")
    parser.add_argument("mode", nargs="?", default="sample",
                        choices=["sample", "window", "button", "receiver", "stop"])
    args, rest = parser.parse_known_args()
    os.environ["CROSS_PLAN_NOTE_DATA"] = str(Path(os.environ["LOCALAPPDATA"]) / "CrossPlanNote-HandoffPreview")
    os.environ["CROSS_PLAN_NOTE_PREVIEW"] = "1"
    from plannote import ipc, paths

    if args.mode == "receiver":
        from plannote.sample_receiver import run
        return run()
    if args.mode == "stop":
        import win32event
        import pywintypes
        try:
            event = win32event.OpenEvent(win32event.EVENT_MODIFY_STATE, False, paths.BUTTON_MUTEX + "Stop")
        except pywintypes.error as exc:
            if exc.winerror != 2:
                raise
        else:
            win32event.SetEvent(event)
            event.Close()
        from plannote.daemon import _is_mutex_held
        if _is_mutex_held(ipc.mutex_name()) and not ipc.request({"action": "stop_preview"}).get("ok"):
            raise SystemExit("预览窗口暂未响应，请先结束当前拖动，再关闭预览。")
        return 0
    if args.mode == "sample":
        seed()
        rest = ["--platform", "codex", "--key", "sample-a", "--label", "练习甲"]
    if args.mode == "button":
        return runpy.run_path(str(paths.ROOT / "plannote/button.pyw"))["main"]()
    return runpy.run_path(str(paths.ROOT / "plannote/window.pyw"))["main"](rest)


if __name__ == "__main__":
    sys.exit(main())
