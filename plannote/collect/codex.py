"""Codex 桌面端会话读取器（只读）。

数据源：本机 Codex CLI 的 `app-server` 只读接口，读取 `thread/turns/list` 的轮次与消息，
不改任何 Codex 配置、不写任何文件。

游标：不透明 JSON 字符串 `{"turn": <最新已读到轮次 ID>, "n": <该轮次内已读消息条数>}`。
成功读取的空会话返回 `{"turn": "", "n": 0}`（表示“已关联、一条都还没读”），
关联后出现的第一条消息不会被当成历史吞掉。

安全边界：
- 找不到 Codex、接口超时或返回异常时，安全返回 `([], cursor)` 并记警告日志，不抛异常打断后台守护进程。
- 游标对应的轮次若翻遍整个会话仍找不到，**保留原游标**并记 ERROR 级可诊断日志，绝不写入新游标。
- 没有新消息（包括只新增了无对话内容的工具轮次）时原样返回传入游标。
"""
from __future__ import annotations

import json
import logging
import os
import queue
import shutil
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path

from ..models import Turn

PLATFORM = "codex"

log = logging.getLogger(__name__)

EXE_ENV = "PLANNOTE_CODEX_EXE"
CALL_TIMEOUT = 10          # 单次 RPC 等待上限（秒）
PAGE_LIMIT = 50            # 每页轮次数
ITEM_ROLES = {"userMessage": "user", "agentMessage": "ai"}


class CodexUnavailable(RuntimeError):
    """本机找不到可用的 Codex 可执行文件。"""


class CodexRPCError(RuntimeError):
    """Codex app-server 调用失败。"""


def _appx_glob_candidates() -> list[Path]:
    """在 WindowsApps 里按目录枚举 Codex 内置 CLI（可能因权限直接抛错）。"""
    program_files = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
    try:
        return sorted(
            program_files.glob("WindowsApps/OpenAI.Codex_*/app/resources/codex.exe"),
            reverse=True,
        )
    except OSError:
        return []


def _appx_install_locations() -> list[str]:
    """用旧便签同款 PowerShell `Get-AppxPackage` 查询已安装 Codex 的安装位置。"""
    powershell = Path(os.environ.get("SystemRoot", r"C:\Windows")) / (
        "System32/WindowsPowerShell/v1.0/powershell.exe"
    )
    command = ("[Console]::OutputEncoding = [Text.UTF8Encoding]::new(); "
               "Get-AppxPackage -Name OpenAI.Codex | Select-Object -ExpandProperty InstallLocation")
    kwargs = {
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 5,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        completed = subprocess.run(
            [str(powershell), "-NoProfile", "-NonInteractive", "-Command", command], **kwargs
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("查询已安装 Codex 失败：%s", exc)
        return []
    if completed.returncode != 0:
        log.warning("查询已安装 Codex 失败：退出码 %s", completed.returncode)
        return []
    return [line.strip() for line in (completed.stdout or "").splitlines() if line.strip()]


def _appx_codex_from_powershell() -> str | None:
    """用 `Get-AppxPackage` 的结果定位桌面端内置 codex.exe。"""
    for location in _appx_install_locations():
        candidate = Path(location) / "app" / "resources" / "codex.exe"
        try:
            if candidate.is_file():
                return str(candidate)
        except OSError:
            continue
    return None


def codex_executable() -> str:
    """定位 Codex 可执行文件。

    顺序：环境变量覆盖 → PATH（shutil.which）→ WindowsApps 目录枚举 →
    `Get-AppxPackage` 查询（桌面端启动时 PATH 里没有 codex 也能找到）。
    """
    override = os.environ.get(EXE_ENV)
    if override:
        candidate = Path(override)
        if candidate.is_file():
            return str(candidate)
        log.warning("%s 指向的文件不存在：%s", EXE_ENV, override)

    found = shutil.which("codex")
    if found:
        return found

    for candidate in _appx_glob_candidates():
        try:
            if candidate.is_file():
                return str(candidate)
        except OSError:
            continue

    found = _appx_codex_from_powershell()
    if found:
        return found

    raise CodexUnavailable("找不到 Codex。请确认 Codex 桌面版已安装，再点方案便签。")


class _AppServer:
    """`codex app-server --listen stdio://` 的最小只读客户端。"""

    def __init__(self, executable: str | None = None, timeout: float = CALL_TIMEOUT):
        self.executable = executable or codex_executable()
        self.timeout = timeout
        self._process: subprocess.Popen | None = None
        self._messages: queue.Queue = queue.Queue()
        self._next_id = 0

    def __enter__(self) -> "_AppServer":
        self._process = subprocess.Popen(
            [self.executable, "app-server", "--listen", "stdio://"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )
        threading.Thread(target=self._pump, daemon=True).start()
        try:
            self.call("initialize", {"clientInfo": {"name": "plannote", "version": "1.0.0"}})
            self._send({"method": "initialized"})
        except BaseException:
            # 初始化失败也必须回收已启动的子进程，避免守护进程反复轮询堆积残留进程
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *_exc_info) -> None:
        process = self._process
        self._process = None
        if process is None:
            return
        try:
            process.terminate()
            process.wait(timeout=5)
        except (OSError, subprocess.SubprocessError):
            try:
                process.kill()
            except OSError:
                pass

    def _pump(self) -> None:
        process = self._process
        if process is None or process.stdout is None:
            self._messages.put(None)
            return
        try:
            for line in process.stdout:
                try:
                    self._messages.put(json.loads(line))
                except ValueError:
                    continue
        finally:
            self._messages.put(None)

    def _send(self, payload: dict) -> None:
        process = self._process
        if process is None or process.stdin is None:
            raise CodexRPCError("Codex 接口尚未启动")
        try:
            process.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            process.stdin.flush()
        except (OSError, ValueError) as exc:
            raise CodexRPCError(f"Codex 接口写入失败：{exc}") from exc

    def call(self, method: str, params: dict | None = None) -> dict:
        number = self._next_id
        self._next_id += 1
        self._send({"id": number, "method": method, "params": params or {}})
        while True:
            try:
                message = self._messages.get(timeout=self.timeout)
            except queue.Empty:
                raise CodexRPCError(f"Codex 读取对话超时（{method}）") from None
            if message is None:
                raise CodexRPCError("Codex 接口已关闭")
            if not isinstance(message, dict) or message.get("id") != number:
                continue  # 服务端通知等无关消息
            if "error" in message:
                error = message["error"]
                detail = error.get("message") if isinstance(error, dict) else str(error)
                raise CodexRPCError(detail or f"Codex 接口返回错误（{method}）")
            result = message.get("result")
            return result if isinstance(result, dict) else {}


def _open_app_server() -> _AppServer:
    """打开一个只读 app-server 会话（测试可替换此函数）。"""
    return _AppServer()


def _encode_cursor(turn_id: str, n: int) -> str:
    return json.dumps({"turn": turn_id, "n": n}, ensure_ascii=False, separators=(",", ":"))


def _decode_cursor(cursor: str | None) -> tuple[str, int] | None:
    """解析游标。`{"turn": "", "n": 0}` 表示“已关联、还没读到任何轮次”。"""
    if not cursor:
        return None
    try:
        data = json.loads(cursor)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    turn_id = data.get("turn")
    n = data.get("n", 0)
    if not isinstance(turn_id, str):
        return None
    if not isinstance(n, int) or isinstance(n, bool) or n < 0:
        n = 0
    return turn_id, n


def _iso_from_ms(value: object) -> str:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
        return ""
    return datetime.fromtimestamp(value / 1000, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _iso_from_seconds(value: object) -> str:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
        return ""
    return datetime.fromtimestamp(value, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _item_text(item: dict) -> str:
    """取一条轮次条目的可见正文；工具调用、思考、过程性 commentary 一律跳过。"""
    kind = item.get("type")
    if kind == "userMessage":
        parts = [
            part.get("text", "")
            for part in item.get("content") or []
            if isinstance(part, dict) and part.get("type") == "text"
        ]
        return "\n".join(part for part in parts if part).strip()
    if kind == "agentMessage":
        if item.get("phase") == "commentary":
            return ""
        text = item.get("text")
        return text.strip() if isinstance(text, str) else ""
    return ""


def _visible_messages(turns: list[dict]) -> list[dict]:
    """把轮次（新→旧）摊平成按时间升序的可见消息，并标注轮次与轮内序号。"""
    messages = []
    for turn in reversed(turns):
        turn_id = str(turn.get("id") or "")
        turn_ts = _iso_from_seconds(turn.get("startedAt"))
        index = 0
        for item in turn.get("items") or []:
            if not isinstance(item, dict) or item.get("type") not in ITEM_ROLES:
                continue
            text = _item_text(item)
            if not text:
                continue
            messages.append({
                "turn_id": turn_id,
                "idx": index,
                "role": ITEM_ROLES[item["type"]],
                "text": text,
                "ts": _iso_from_ms(item.get("startedAtMs")) or turn_ts,
                "item_id": str(item.get("id") or ""),
            })
            index += 1
    return messages


def _read_turns(
    server: _AppServer,
    session_key: str,
    stop_turn_id: str | None = None,
    single_page: bool = False,
) -> tuple[list[dict], str]:
    """从最新一轮往前翻页（新→旧，已去重），返回 `(轮次列表, 状态)`。

    没有页数上限：一直翻到找到停靠轮次或翻到最早一轮，保证再大的积压也不会被漏掉。
    `single_page=True` 只读最新一页（首次关联时仅为算出末尾游标，不回溯历史）。

    状态：
    - `found`：找到了 `stop_turn_id` 指定的轮次，后续轮次都已取到；
    - `complete`：没有指定停靠轮次，且已翻到最早一轮；
    - `not_found`：翻到最早一轮仍没找到停靠轮次（游标失效）。
    """
    turns: list[dict] = []
    seen: set[str] = set()
    params: dict = {"threadId": session_key, "itemsView": "full", "limit": PAGE_LIMIT}
    while True:
        result = server.call("thread/turns/list", params)
        data = result.get("data") or []
        matched = False
        added = 0
        for turn in data:
            if not isinstance(turn, dict):
                continue
            turn_id = str(turn.get("id") or "")
            if not turn_id or turn_id in seen:
                continue
            seen.add(turn_id)
            turns.append(turn)
            added += 1
            if stop_turn_id and turn_id == stop_turn_id:
                matched = True
        if stop_turn_id and matched:
            return turns, "found"
        if single_page:
            return turns, "complete"
        next_cursor = result.get("nextCursor")
        # 没有更多页、空页或服务端重复返回同一页时结束，避免死循环
        if not next_cursor or not data or not added:
            return turns, ("not_found" if stop_turn_id else "complete")
        params = {**params, "cursor": next_cursor}


def _end_cursor(turns: list[dict], messages: list[dict]) -> str:
    """末尾游标：最新轮次及其已出现的可见消息条数；没有轮次时空轮次游标。"""
    if not turns:
        return _encode_cursor("", 0)
    newest = str(turns[0].get("id") or "")
    if not newest:
        return _encode_cursor("", 0)
    count = sum(1 for message in messages if message["turn_id"] == newest)
    return _encode_cursor(newest, count)


def _turns_from_messages(messages: list[dict], session_key: str) -> list[Turn]:
    return [
        Turn(
            platform=PLATFORM,
            session_key=session_key,
            turn_id=message["item_id"] or f"{message['turn_id']}:{message['idx']}",
            ts=message["ts"],
            role=message["role"],
            text=message["text"],
            link=f"codex://threads/{session_key}",
        )
        for message in messages
    ]


def fetch_new(session_key: str, cursor: str | None) -> tuple[list[Turn], str | None]:
    """读取 Codex 会话在 `cursor` 之后的新对话。

    - `cursor is None`：只返回 `([], 当前末尾游标)`，不回溯历史。
    - 否则返回游标之后的新消息（按时间升序）和新游标；无新消息返回 `([], cursor)`。
    - Codex 不可用或调用失败：安全返回 `([], cursor)`（保留传入游标），不抛错。
    """
    key = (session_key or "").strip()
    if not key:
        log.warning("Codex 会话键为空，跳过读取")
        return [], cursor

    start = _decode_cursor(cursor)
    first_association = cursor is None or start is None
    stop_turn = None if first_association else (start[0] or None)
    try:
        with _open_app_server() as server:
            turns, status = _read_turns(server, key, stop_turn, single_page=first_association)
    except (CodexUnavailable, CodexRPCError, OSError, subprocess.SubprocessError) as exc:
        log.warning("Codex 会话读取失败（%s）：%s", key, exc)
        return [], cursor

    messages = _visible_messages(turns)
    end = _end_cursor(turns, messages)

    if first_association:
        return [], end

    if stop_turn:
        if status == "not_found":
            log.error(
                "Codex 游标无法恢复（会话 %s，游标轮次 %s）：翻遍整个会话仍找不到该轮次，"
                "本次保留原游标不推进，建议重新关联该会话以重建读取位置",
                key, stop_turn,
            )
            return [], cursor
        positions = {str(turn.get("id") or ""): index for index, turn in enumerate(turns)}
        cursor_position = positions[stop_turn]
        cursor_seen = start[1]
        new_messages = []
        for message in messages:
            position = positions.get(message["turn_id"], len(turns))
            if position > cursor_position:
                continue
            if position == cursor_position and message["idx"] < cursor_seen:
                continue
            new_messages.append(message)
        if not new_messages:
            return [], cursor
        return _turns_from_messages(new_messages, key), end

    # 空会话游标：关联之后出现的所有对话都算新消息（完整翻页，不设页数上限）
    if not messages:
        return [], cursor
    return _turns_from_messages(messages, key), end
