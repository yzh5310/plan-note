"""命令行实时观察工具：`python -m plannote.detect --watch`。"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime

from ..models import PLATFORM_NAMES, SessionRef
from . import NoSession, detect_foreground, get_window_title


def format_result(hwnd: int, ref: SessionRef | None, error: NoSession | None = None) -> str:
    """格式化单次检测输出，包含平台 / 会话键 / 标题 / 链接或限制说明。"""
    now = datetime.now().strftime("%H:%M:%S")
    if error is not None:
        pname = PLATFORM_NAMES.get(error.platform, error.platform)
        return f"[{now}] 平台: {pname} ({error.platform}) | 会话键: - | 标题: - | 限制说明: {error.reason}"
    if ref is not None:
        pname = PLATFORM_NAMES.get(ref.platform, ref.platform)
        loc = ref.link or ref.link_note or "无"
        return f"[{now}] 平台: {pname} ({ref.platform}) | 会话键: {ref.key} | 标题: {ref.label} | 链接/说明: {loc}"
    if not hwnd:
        return f"[{now}] 未检测到前台窗口（无头会话或锁屏状态）"
    title = get_window_title(hwnd) or "(无标题)"
    return f"[{now}] 非目标平台窗口 | hwnd={hwnd} | 标题: {title}"


def watch(interval: float = 0.4, once: bool = False) -> int:
    """轮询前台窗口，状态变化时打印识别结果。"""
    last_state: tuple | None = None
    try:
        while True:
            hwnd = 0
            ref: SessionRef | None = None
            err: NoSession | None = None
            try:
                hwnd, ref = detect_foreground()
            except NoSession as exc:
                err = exc
            except Exception as exc:
                now = datetime.now().strftime("%H:%M:%S")
                state = ("error", str(exc))
                if state != last_state:
                    print(f"[{now}] 检测异常: {exc}", flush=True)
                    last_state = state
                if once:
                    return 1
                time.sleep(interval)
                continue

            if err is not None:
                state = ("nosession", err.platform, err.reason)
            elif ref is not None:
                state = ("ref", hwnd, ref.platform, ref.key, ref.label, ref.link, ref.link_note)
            else:
                state = ("other", hwnd, get_window_title(hwnd) if hwnd else "")

            if state != last_state:
                print(format_result(hwnd, ref, err), flush=True)
                last_state = state

            if once:
                return 0
            time.sleep(interval)
    except KeyboardInterrupt:
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m plannote.detect",
        description="实时观察前台窗口所属平台与当前会话",
    )
    parser.add_argument("--watch", action="store_true", help="持续监听前台窗口切换（默认行为）")
    parser.add_argument("--once", action="store_true", help="只检测一次后退出")
    parser.add_argument("--interval", type=float, default=0.4, help="轮询间隔秒数（默认 0.4）")
    args = parser.parse_args(argv)
    return watch(interval=max(0.1, args.interval), once=args.once)


if __name__ == "__main__":
    sys.exit(main())
