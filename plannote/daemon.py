"""后台自动记录守护进程（daemon）。

职责：
1. 定时轮询 SQLite 中**已关联**的会话（绝不读取或写入未关联会话）。
2. 若会话尚未建立基线（`cursor is None`），先调用 `fetch_new(platform, key, None)` 建立基线并持久化非空游标；
   基线建立失败时记录可见错误，绝不把关联前的旧讨论伪装成新增。
3. 有新增对话时才调用 `extract.extract_changes`，在单一写事务内写入「未经检查」的演变记录、
   重算任务当前字段并同步推进游标；整理或存储失败时不推进游标，也不因缺配置退出循环。
4. 通过 `plannote.paths.DAEMON_MUTEX` 保证单实例运行，并将运行/错误状态写入 `DATA/daemon_status.json`。
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from itertools import groupby
from operator import itemgetter
from datetime import datetime, timezone
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import sys
import threading
import tomllib
from typing import Any, Callable, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from plannote import collect, extract, models, paths, store as store_mod  # noqa: E402

LOGGER = logging.getLogger("plannote.daemon")

DEFAULT_POLL_SECONDS = 20
_SECRET_RE = re.compile(r"(sk-[A-Za-z0-9_-]{6,}|Bearer\s+[A-Za-z0-9._-]+)", re.IGNORECASE)

FetchFn = Callable[[str, str, Optional[str]], tuple[list[models.Turn], Optional[str]]]
ExtractFn = Callable[..., list[models.Change]]


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def sanitize_error(exc_or_msg: object) -> str:
    """脱敏错误信息，避免意外回显 API Key 或 Bearer 凭据。"""
    text = str(exc_or_msg) if exc_or_msg is not None else ""
    text = _SECRET_RE.sub("***", text).strip()
    return text or type(exc_or_msg).__name__


def load_poll_seconds(config_path: str | Path | None = None) -> int:
    """读取 `config.toml` 中 `[daemon].poll_seconds`，缺失或非法时回退默认值 20 秒。"""
    path = Path(config_path) if config_path is not None else paths.CONFIG
    if not path.is_file():
        return DEFAULT_POLL_SECONDS
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return DEFAULT_POLL_SECONDS
    section = data.get("daemon")
    if not isinstance(section, dict):
        return DEFAULT_POLL_SECONDS
    raw = section.get("poll_seconds")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return DEFAULT_POLL_SECONDS
    val = int(raw)
    return val if val >= 1 else DEFAULT_POLL_SECONDS


def status_file_path() -> Path:
    return paths.ensure_data() / "daemon_status.json"


def log_file_path() -> Path:
    return paths.ensure_data() / "daemon.log"


def configure_logging(*, to_stderr: bool = False) -> None:
    """配置守护进程日志（写入 DATA/daemon.log，UTF-8 编码）。"""
    log_path = log_file_path()
    root_logger = logging.getLogger("plannote")
    root_logger.setLevel(logging.INFO)
    if not any(
        isinstance(h, RotatingFileHandler) and Path(h.baseFilename) == log_path
        for h in root_logger.handlers
    ):
        fh = RotatingFileHandler(
            log_path, maxBytes=1024 * 1024, backupCount=3, encoding="utf-8"
        )
        fh.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )
        root_logger.addHandler(fh)
    if to_stderr and not any(
        isinstance(h, logging.StreamHandler) and not isinstance(h, RotatingFileHandler)
        for h in root_logger.handlers
    ):
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(logging.Formatter("[%(levelname)s] %(message)s"))
        root_logger.addHandler(sh)


def write_status(payload: dict[str, Any], path: Optional[Path] = None) -> Path:
    """原子写入后台运行与错误状态，供 UI / CLI 查询。"""
    target = path or status_file_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(target)
    return target


def read_status(path: Optional[Path] = None) -> dict[str, Any]:
    """读取后台状态文件；不存在或损坏时返回默认字典。"""
    target = path or (paths.DATA / "daemon_status.json")
    if not target.is_file():
        return {"running": False, "last_error": None}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {"running": False, "last_error": None}
    except (OSError, json.JSONDecodeError):
        return {"running": False, "last_error": None}


def _acquire_mutex(name: str = paths.DAEMON_MUTEX):
    """获取 Windows 命名互斥体；已被占用时返回 None。非 Windows 环境返回占位对象。"""
    if sys.platform != "win32":
        return object()
    import win32api
    import win32event
    import winerror

    handle = win32event.CreateMutex(None, False, name)
    if win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS:
        handle.Close()
        return None
    return handle


def _is_mutex_held(name: str = paths.DAEMON_MUTEX) -> bool:
    """检查后台守护进程互斥体是否已被持有。"""
    if sys.platform != "win32":
        return False
    import win32api
    import win32event
    import winerror

    handle = win32event.CreateMutex(None, False, name)
    exists = win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS
    handle.Close()
    return exists


@dataclass
class _SessionBatch:
    session: dict
    turns: list[models.Turn]
    new_cursor: Optional[str]


def _apply_task_batch(
    store: store_mod.Store,
    task: dict,
    batches: list[_SessionBatch],
    extract_fn: ExtractFn,
    config_path: str | Path | None,
    transport: extract.Transport | None,
) -> int:
    state = {field: task[field] for field in ("title", *models.FIELDS)}
    timeline = []
    cursors = []
    for index, batch in enumerate(batches):
        session = batch.session
        if not batch.new_cursor or batch.new_cursor == session["cursor"]:
            raise ValueError("读取器返回了新增消息，但未提供新的有效游标")
        cursors.append({
            "platform": session["platform"], "session_key": session["session_key"],
            "expected_cursor": session["cursor"], "new_cursor": batch.new_cursor,
        })
        # 缺失时间的消息跟在同一会话上一条之后。相同时刻保留读取顺序。
        timestamp = datetime.min.replace(tzinfo=timezone.utc)
        for turn in batch.turns:
            if turn.ts:
                try:
                    parsed = datetime.fromisoformat(turn.ts)
                except ValueError:
                    pass
                else:
                    timestamp = parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
            timeline.append((timestamp, index, turn))

    timeline.sort(key=itemgetter(0))
    items = []
    # 相邻同源消息一起整理，保留原文核验及轮内顺序。每段使用上一段的生效值。
    for index, group in groupby(timeline, key=itemgetter(1)):
        session = batches[index].session
        platform, key = session["platform"], session["session_key"]
        fresh = store.get_session(platform, key)
        if not fresh or fresh["task_id"] != task["id"] or fresh["cursor"] != session["cursor"]:
            return 0  # 前面已整理的段也不提交，下一轮按实际关联和游标重读。
        turns = [turn for _, _, turn in group]
        source_by_id = {turn.turn_id: turn for turn in turns}
        options = {"config_path": config_path, "transport": transport}
        session_turns = batches[index].turns
        if len(turns) < len(session_turns):
            options["reason_context"] = [t for t in session_turns if t.turn_id not in source_by_id]
        changes = extract_fn(state.copy(), turns, **options)
        for change in changes:
            source = source_by_id[change.turn_id]
            items.append({
                "change": change, "platform": platform, "session_key": key,
                "source_label": session["label"], "source_link": source.link or session["link"],
                "source_link_note": session["link_note"],
            })
            state[change.field] = change.after

    ids = store.apply_task_auto_changes_and_cursors(task["id"], items, cursor_updates=cursors)
    return len(ids)


_POLL_LOCK = threading.Lock()


def poll_once(
    store: store_mod.Store,
    *,
    fetch_fn: FetchFn = collect.fetch_new,
    extract_fn: ExtractFn = extract.extract_changes,
    config_path: str | Path | None = None,
    transport: extract.Transport | None = None,
    status_path: Optional[Path] = None,
    running: bool = False,
    started_at: Optional[str] = None,
    poll_seconds: Optional[int] = None,
) -> dict[str, Any]:
    """执行一轮已关联会话的轮询、整理与入库。

    严格遵守：
    - 仅轮询 `store.list_sessions()` 中的已关联会话。
    - `cursor is None` 时先用 `fetch_fn(platform, key, None)` 建立基线并持久化非空游标（带 CAS 校验）；
      建立失败记录可见错误，绝不把旧讨论伪装成新增。
    - 无新增讨论时不调用整理接口。
    - 调用整理接口前再次核对会话仍关联且游标未变；同任务多平台变化按消息时间 `Turn.ts` 升序合流写入。
    - 整理或存储失败时不推进游标，不因缺配置退出整个循环。
    """
    with _POLL_LOCK:
        sessions = store.list_sessions()
        sessions_checked = 0
        baseline_established = 0
        changes_recorded = 0
        errors: list[str] = []

        # 按 task_id 收集本轮有新增消息的会话，确保跨平台按 Turn.ts 升序合流写入
        pending_by_task: dict[int, list[_SessionBatch]] = {}

        for sess in sessions:
            platform = str(sess["platform"])
            session_key = str(sess["session_key"])
            task_id = int(sess["task_id"])
            cursor = sess.get("cursor")
            sessions_checked += 1

            if not cursor:
                try:
                    _, baseline_cursor = fetch_fn(platform, session_key, None)
                except Exception as exc:
                    msg = f"基线建立失败（{platform}:{session_key}）：{sanitize_error(exc)}"
                    LOGGER.warning(msg)
                    errors.append(msg)
                    continue
                if isinstance(baseline_cursor, str) and baseline_cursor != "":
                    try:
                        store.update_cursor(
                            platform,
                            session_key,
                            baseline_cursor,
                            expected_cursor=None,
                            expected_task_id=task_id,
                        )
                        baseline_established += 1
                    except Exception as exc:
                        msg = f"基线游标保存失败（{platform}:{session_key}）：{sanitize_error(exc)}"
                        LOGGER.warning(msg)
                        errors.append(msg)
                else:
                    msg = f"基线建立失败（{platform}:{session_key}）：读取器未返回有效游标"
                    LOGGER.warning(msg)
                    errors.append(msg)
                continue

            try:
                turns, new_cursor = fetch_fn(platform, session_key, cursor)
            except Exception as exc:
                msg = f"读取失败（{platform}:{session_key}）：{sanitize_error(exc)}"
                LOGGER.warning(msg)
                errors.append(msg)
                continue

            # 读取返回后、调用整理接口前再次核对会话未解绑、未改绑且游标未被其他进程推进
            fresh = store.get_session(platform, session_key)
            if (
                fresh is None
                or int(fresh["task_id"]) != task_id
                or fresh.get("cursor") != cursor
            ):
                LOGGER.info(
                    "会话（%s:%s）在读取期间已解绑或游标已更新，跳过本次整理",
                    platform,
                    session_key,
                )
                continue

            if not turns:
                if isinstance(new_cursor, str) and new_cursor != "" and new_cursor != cursor:
                    try:
                        store.update_cursor(
                            platform,
                            session_key,
                            new_cursor,
                            expected_cursor=cursor,
                            expected_task_id=task_id,
                        )
                    except Exception as exc:
                        msg = f"更新空轮询游标失败（{platform}:{session_key}）：{sanitize_error(exc)}"
                        LOGGER.warning(msg)
                        errors.append(msg)
                continue

            pending_by_task.setdefault(task_id, []).append(_SessionBatch(sess, turns, new_cursor))

        for task_id, batches in pending_by_task.items():
            try:
                task = store.get_task(task_id)
                if task is None:
                    raise ValueError(f"任务 {task_id} 不存在")
                changes_recorded += _apply_task_batch(
                    store, task, batches, extract_fn, config_path, transport
                )
            except extract.ExtractorConfigError as exc:
                errors.append(f"整理配置未就绪（任务 {task_id}）：{sanitize_error(exc)}")
            except Exception as exc:
                errors.append(f"整理或入库失败（任务 {task_id}）：{sanitize_error(exc)}")
            else:
                continue
            LOGGER.warning(errors[-1])

        now = _now_iso()
        prev = read_status(status_path)
        last_error = errors[-1] if errors else None
        status_payload = {
            "running": running,
            "pid": os.getpid(),
            "started_at": started_at or prev.get("started_at") or now,
            "last_poll_at": now,
            "last_success_at": now if not errors else prev.get("last_success_at"),
            "poll_seconds": poll_seconds or load_poll_seconds(config_path),
            "sessions_checked": sessions_checked,
            "baseline_established": baseline_established,
            "changes_recorded": changes_recorded,
            "last_error": last_error,
            "errors": errors,
        }
        write_status(status_payload, status_path)
        return status_payload


def run_loop(
    *,
    interval: Optional[int] = None,
    config_path: str | Path | None = None,
    stop_event: Optional[threading.Event] = None,
) -> int:
    """持续运行后台轮询循环，直到收到中断或 stop_event。"""
    mutex = _acquire_mutex(paths.DAEMON_MUTEX)
    if mutex is None:
        LOGGER.info("后台守护进程已在运行中（互斥体 %s 已存在），本次直接退出。", paths.DAEMON_MUTEX)
        return 0

    configure_logging(to_stderr=True)
    store = store_mod.Store()
    started_at = _now_iso()
    stop = stop_event or threading.Event()
    poll_secs = interval if interval and interval >= 1 else load_poll_seconds(config_path)
    LOGGER.info("跨平台方案便签后台守护进程已启动（PID=%s，间隔=%ss）", os.getpid(), poll_secs)

    try:
        while not stop.is_set():
            poll_secs = interval if interval and interval >= 1 else load_poll_seconds(config_path)
            try:
                poll_once(
                    store,
                    config_path=config_path,
                    running=True,
                    started_at=started_at,
                    poll_seconds=poll_secs,
                )
            except Exception as exc:
                LOGGER.exception("后台轮询周期异常：%s", sanitize_error(exc))
            stop.wait(poll_secs)
    except KeyboardInterrupt:
        LOGGER.info("收到中断信号，正在停止后台守护进程。")
    finally:
        cur = read_status()
        cur["running"] = False
        cur["stopped_at"] = _now_iso()
        write_status(cur)
        if sys.platform == "win32" and hasattr(mutex, "Close"):
            mutex.Close()
    return 0


def format_status_text(status: dict[str, Any], *, mutex_held: Optional[bool] = None) -> str:
    """格式化可读的后台状态摘要。"""
    held = _is_mutex_held() if mutex_held is None else mutex_held
    active = bool(status.get("running")) and held if sys.platform == "win32" else bool(status.get("running"))
    lines = [
        f"运行状态：{'运行中' if active else '未运行'}",
        f"进程 PID：{status.get('pid') or '-'}",
        f"轮询间隔：{status.get('poll_seconds') or load_poll_seconds()} 秒",
        f"最近轮询：{status.get('last_poll_at') or '尚未轮询'}",
        f"最近成功：{status.get('last_success_at') or '暂无'}",
        f"最近检查会话数：{status.get('sessions_checked', 0)}",
        f"最近新增记录数：{status.get('changes_recorded', 0)}",
        f"最近错误：{status.get('last_error') or '无'}",
        f"日志文件：{paths.DATA / 'daemon.log'}",
    ]
    return "\n".join(lines)


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="跨平台方案便签后台自动记录守护进程")
    parser.add_argument("--once", action="store_true", help="仅执行一轮轮询后退出")
    parser.add_argument("--status", action="store_true", help="查看当前后台运行与错误状态")
    parser.add_argument("--interval", type=int, help="覆盖 config.toml 中的轮询间隔（秒）")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    if args.status:
        print(format_status_text(read_status()))
        return 0
    if args.once:
        mutex = _acquire_mutex(paths.DAEMON_MUTEX)
        if mutex is None:
            print("后台守护进程或另一轮次正在运行中，已跳过本次 --once 以避免并发重记。")
            return 1
        try:
            configure_logging(to_stderr=True)
            store = store_mod.Store()
            summary = poll_once(store, running=False, poll_seconds=args.interval)
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return 0
        finally:
            if sys.platform == "win32" and hasattr(mutex, "Close"):
                mutex.Close()
    return run_loop(interval=args.interval)


if __name__ == "__main__":
    raise SystemExit(main())
