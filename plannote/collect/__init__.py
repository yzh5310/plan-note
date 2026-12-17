"""读取器：增量读取已关联会话的新消息（只读，不改任何工具配置）。

约定（codex/antigravity/multica 由子任务 3 实现，deepseek 由子任务 1 实现）：
- 每个平台一个模块：codex.py / antigravity.py / deepseek.py / multica.py
- 每个模块提供 `fetch_new(session_key: str, cursor: str | None) -> tuple[list[Turn], str | None]`
  - cursor 为 None 表示首次关联：只返回空列表和“当前末尾”游标（关联后才开始记录，不回溯历史）。
  - 之后返回游标之后的新消息（按时间升序）与新游标；无新消息返回 ([], 原游标)。
  - 游标是读取器自定义的不透明字符串，由调用方原样保存。
- 本文件提供 `fetch_new(platform, session_key, cursor)` 分发。
"""
from __future__ import annotations

import importlib

from ..models import PLATFORMS, Turn

#: 平台 → 读取器模块名（与 collect 包内文件名一致）
MODULES: dict[str, str] = {platform: platform for platform in PLATFORMS}


def supported_platforms() -> tuple[str, ...]:
    """支持读取的平台列表。"""
    return PLATFORMS


def _load(platform: str):
    """按需延迟导入平台模块：某个平台模块尚未合入时，不影响其他平台使用。"""
    module_name = MODULES[platform]
    try:
        return importlib.import_module(f".{module_name}", __package__)
    except ImportError as exc:
        raise RuntimeError(f"平台 {platform} 的读取器尚未提供（缺少 {module_name}.py）：{exc}") from exc


def fetch_new(platform: str, session_key: str, cursor: str | None) -> tuple[list[Turn], str | None]:
    """统一分发：读取指定平台某段会话在 `cursor` 之后的新对话。

    返回 `(新消息列表, 新游标)`；首次关联（cursor is None）返回 `([], 当前末尾游标)`。
    平台未知时抛 `ValueError`；该平台读取器尚未合入时抛 `RuntimeError`。
    """
    name = (platform or "").strip()
    if name not in MODULES:
        raise ValueError(f"未知平台：{platform!r}（支持：{'、'.join(MODULES)}）")
    module = _load(name)
    fetch = getattr(module, "fetch_new", None)
    if not callable(fetch):
        raise RuntimeError(f"平台 {name} 的读取器缺少 fetch_new 函数")
    return fetch(session_key, cursor)
