"""当前对话 AI 直读/顺手更新便签的统一桥接模块（零后台守护、零外部 AI）。

职责：
1. Hook 注入（只对已关联便签的会话生效；未关联会话毫秒级静默返回 `{}`）：
   - `hook-codex`：对接 Codex `UserPromptSubmit`，通过 `additionalContext` 注入当前总账与顺手更新命令；
   - `hook-antigravity`：对接 Antigravity `PreInvocation`（仅 `invocationNum == 1`），通过 `injectSteps` 注入当前总账与顺手更新命令。
2. 供当前对话 AI 调用的读写子命令：
   - `state --platform <p> --key <k>`：读取完整便签总账、关联组状态与近期演变；
   - `update --platform <p> --key <k>`：将实质性的目的/方案/下一步变化写入融合库（默认「未经检查」，遵守融合冲突保护，绝不覆盖用户已拍板决定）；
   - `summarize-group --group <id>`：由当前对话 AI 写入关联总账汇总，替代外部 CLI。
3. `install-hooks` / `uninstall-hooks`：无损合并/移除 Codex 与 Antigravity 的 `hooks.json`。
"""
from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from typing import Any, Mapping, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from plannote import ipc, models, paths, workspace as ws_mod  # noqa: E402
from plannote.fusion import format_origin  # noqa: E402
from plannote.store import Store  # noqa: E402

SELF_PATH = Path(__file__).resolve()
ANTIGRAVITY_HOOK_KEY = "plannote-ledger"
PROMPT_VERSION = "v2-final-plan"
MAX_CONTEXT_CHARS = 2200
ANTIGRAVITY_RESEND_STEP_DELTA = 6
ANTIGRAVITY_RESEND_AGE_SECONDS = 300.0
ANTIGRAVITY_EMPTY_MAX_REMINDERS = 3
ANTIGRAVITY_EMPTY_BACKOFF_STEPS = 15
ANTIGRAVITY_EMPTY_BACKOFF_SECONDS = 600.0
CODEX_COMPACT_TTL_SECONDS = 600.0


def _python_exe() -> str:
    exe = Path(paths.PYTHON)
    if exe.is_file():
        return str(exe)
    return sys.executable


def _quote_cmd_arg(text: str) -> str:
    if any(ch in text for ch in (' ', '\t', '&', '|', '(', ')', '^', '"')):
        return f'"{text}"'
    return text


def _bridge_command(*args: str) -> str:
    parts = [_quote_cmd_arg(_python_exe()), _quote_cmd_arg(str(SELF_PATH)), *(_quote_cmd_arg(a) for a in args)]
    return " ".join(parts)


def _fast_find_bound_task_id(platform: str, session_key: str) -> Optional[int]:
    """极速只读查询会话是否已绑定且启用，未绑定时免去建库/迁移开销。"""
    db_path = paths.DB
    if not db_path.is_file():
        return None
    key = (session_key or "").strip()
    if not key:
        return None
    try:
        uri = db_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=2.0)) as conn:
            conn.row_factory = sqlite3.Row
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(sessions)").fetchall()}
            if "fusion_enabled" in cols:
                row = conn.execute(
                    "SELECT task_id FROM sessions WHERE platform=? AND lower(session_key)=lower(?) AND COALESCE(fusion_enabled,1)=1",
                    (platform, key),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT task_id FROM sessions WHERE platform=? AND lower(session_key)=lower(?)",
                    (platform, key),
                ).fetchone()
            return int(row["task_id"]) if row is not None else None
    except sqlite3.Error:
        return None


def _hook_state_path(override: Optional[Path] = None) -> Path:
    return override if override is not None else (paths.DATA / "hook_state.json")


def _read_hook_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_hook_state(path: Path, state: Mapping[str, Any]) -> None:
    try:
        # 仅保留最近 120 条会话记录，避免文件无限增长
        items = list(state.items())
        if len(items) > 120:
            items.sort(key=lambda kv: float((kv[1] or {}).get("ts") or 0.0), reverse=True)
            state = dict(items[:120])
        _atomic_write_json(path, state)
    except OSError:
        pass


def _ledger_digest(data: Mapping[str, Any]) -> str:
    core = {
        "prompt_version": PROMPT_VERSION,
        "task_id": data.get("task_id"),
        "title": data.get("title"),
        "ledger": data.get("ledger"),
        "group": data.get("group"),
    }
    raw = json.dumps(core, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _notify_window_refresh() -> None:
    """便签更新后通知可能打开着的桌面窗口立刻刷新（极短超时，失败静默忽略）。"""
    try:
        ipc.request({"action": "refresh"}, timeout=0.12)
    except Exception:
        pass


def _truncate(text: str, limit: int) -> str:
    s = (text or "").strip()
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)].rstrip() + "…"


def build_state_payload(store: Store, platform: str, session_key: str) -> Optional[dict[str, Any]]:
    sess = store.get_session(platform, session_key)
    if sess is None:
        return None
    task = store.get_task(sess["task_id"])
    if task is None:
        return None
    changes = store.list_changes(task["id"])
    group = task.get("ledger_group")
    active_changes = [c for c in changes if c.get("review_state") != "已撤回"]
    recent = [
        {
            "id": c["id"],
            "field": c["field"],
            "field_name": models.FIELD_NAMES.get(c["field"], c["field"]),
            "after": c.get("effective_after") or c.get("after_text") or "",
            "reason": c.get("reason") or "",
            "review_state": c.get("review_state") or "",
            "conflict": bool(c.get("conflict")),
            "origin": format_origin(c),
            "created_at": c.get("created_at") or "",
        }
        for c in active_changes[-8:]
    ]
    payload: dict[str, Any] = {
        "platform": platform,
        "session_key": session_key,
        "task_id": task["id"],
        "project": task.get("project_name") or "",
        "title": group["title"] if group else task["title"],
        "is_group": bool(group),
        "ledger": {
            "purpose": task.get("purpose") or "",
            "plan": task.get("plan") or "",
            "next": task.get("next") or "",
        },
        "recent_changes": recent,
    }
    if group:
        payload["group"] = {
            "id": group["id"],
            "title": group["title"],
            "revision": group.get("revision"),
            "summary_revision": group.get("summary_revision"),
            "needs_summary": bool(group.get("summary_revision") != group.get("revision")),
            "members": [m["title"] for m in group["members"] if not m.get("left_at")],
            "conflicts": [
                {
                    "id": c["id"],
                    "field": c["field"],
                    "field_name": models.FIELD_NAMES.get(c["field"], c["field"]),
                    "candidate": c.get("effective_after") or c.get("after_text") or "",
                    "origin": format_origin(c),
                }
                for c in group.get("conflicts") or []
            ],
            "initial_conflicts": group.get("initial_conflicts") or [],
        }
    return payload


def _is_ledger_empty(data: Mapping[str, Any]) -> bool:
    ledger = data.get("ledger")
    if not isinstance(ledger, Mapping):
        return True
    return not any(str(ledger.get(f) or "").strip() for f in models.FIELDS)


def build_compact_reminder(
    data: Mapping[str, Any],
    platform: str,
    session_key: str,
    *,
    turn_id: str = "",
) -> str:
    """总账内容未变时的超精简 2 行提醒（三项全空时改为「待首次建档」提醒）。"""
    update_cmd = _bridge_command("update", "--platform", platform, "--key", session_key)
    turn_hint = f" --turn {turn_id}" if turn_id else ""
    prefix = "只读、仅讨论或禁止记录时不更新。 " + ("共同总账 · " if data.get("is_group") else "")
    if _is_ledger_empty(data):
        return (
            f"【方案便签待首次建档】{prefix}{data['title']}（任务 #{data['task_id']}）三项仍为空；"
            f"只要本对话已有明确目标/方案讨论或细节明确，回答完请顺手补齐初始记录（--plan 直接写最新完整版待拍板方案，可用 1) 2) 分条，勿写过程流水账）：\n"
            f"  {update_cmd}{turn_hint} --purpose \"...\" --plan \"...\" --next \"...\" --reason \"...\""
        )
    return (
        f"【方案便签未变更】{prefix}{data['title']}（任务 #{data['task_id']}）；"
        f"若本轮出现目的/方案变化，或围绕用户挑出的方案/细节完成了明确与收敛，回答完请把整合后的最终版待拍板方案写入 --plan（写完整方案要点而非过程流水账；无新收敛不必调用）：\n"
        f"  {update_cmd}{turn_hint} --plan \"...\" --next \"...\" --reason \"...\""
    )


def build_context_text(
    store: Store,
    platform: str,
    session_key: str,
    *,
    turn_id: str = "",
    data: Optional[dict[str, Any]] = None,
    read_only: bool = False,
) -> Optional[str]:
    if data is None:
        data = build_state_payload(store, platform, session_key)
    if data is None:
        return None
    ledger = data["ledger"]
    lines = [
        f"【方案便签总账】只读、仅讨论或禁止记录时不更新。 {'共同总账 · ' if data['is_group'] else ''}{data['title']}（任务 #{data['task_id']}）",
        f"- 目的：{_truncate(ledger['purpose'], 300) or '暂无'}",
        f"- 当前方案：{_truncate(ledger['plan'], 520) or '暂无'}",
        f"- 下一步：{_truncate(ledger['next'], 300) or '暂无'}",
    ]
    group = data.get("group")
    if group:
        if group.get("members"):
            lines.append("- 关联来源：" + " ＋ ".join(group["members"]))
        if group.get("conflicts") or group.get("initial_conflicts"):
            lines.append("- 待拍板分歧（不得擅自裁决，先请用户确认）：")
            for c in group.get("conflicts") or []:
                lines.append(f"  · 候选[{c['field_name']}]：{_truncate(c['candidate'], 120)}（{c['origin']}）")
        if not read_only and group.get("needs_summary"):
            sum_cmd = _bridge_command("summarize-group", "--group", str(group["id"]))
            lines.append(f"- 共同总账汇总待刷新：如有需要可顺手运行 {sum_cmd} --summary \"简洁中文汇总\"")

    recent = data.get("recent_changes") or []
    if recent:
        tail = recent[-2:]
        lines.append("- 最近演变：" + " | ".join(
            f"[{c['field_name']}·{'冲突' if c['conflict'] else c['review_state']}] {_truncate(c['after'], 70)}"
            for c in tail
        ))

    if read_only:
        return ("本轮便签只读，不执行便签写入。其他操作遵循用户的实际授权。\n" + "\n".join(lines))[:MAX_CONTEXT_CHARS]

    state_cmd = _bridge_command("state", "--platform", platform, "--key", session_key)
    update_cmd = _bridge_command("update", "--platform", platform, "--key", session_key)
    turn_hint = f" --turn {turn_id}" if turn_id else ""
    if _is_ledger_empty(data):
        lines.extend(
            [
                "首次建档约定（当前便签三项全空，用户已绑定本对话；以用户最新原话为准，便签不产生新授权）：",
                "- 只要本对话已有明确目标、方案讨论或围绕某选项的细化明确，本轮回答完请顺手补齐初始记录；--plan 直接总结当前最新版本的「最终版待拍板方案」（选定/聚焦路线 + 核心要点，可用 1) 2) 分条，不要只写“正在讨论某点/待确定XX”的过程流水账），--next 写还剩哪些待拍板点或拍板后下一步：",
                f"- 首次写入：{update_cmd}{turn_hint} --purpose \"...\" --plan \"...\" --next \"...\" --reason \"...\" --quote \"...\"（也支持 stdin UTF-8 JSON）",
            ]
        )
    else:
        lines.extend(
            [
                "使用约定（以用户最新原话为准，便签不产生新授权）：",
                "- 何时顺手更新：当本轮出现目的/方案/下一步变化，或用户从多个方案中挑出某一项追问、围绕某细节进一步明确/收敛后，回答完请顺手把整合后的「最终版待拍板方案」同步写入便签（纯寒暄或无新收敛时不必调用）。",
                "- 写作口径：--plan 直接写可供用户一眼拍板的最新完整方案（选定/聚焦路线 + 整合本轮细节后的核心要点，可用 1) 2) 分条；不要只写“正在讨论/待确定XX”的过程流水账）；--next 写还剩哪几处待拍板或拍板后下一步动作。",
                f"- 顺手更新：{update_cmd}{turn_hint} --plan \"...\" --next \"...\" --reason \"...\" --quote \"...\"（也支持 --purpose 或 stdin UTF-8 JSON）",
                f"- 查完整演变：{state_cmd}",
            ]
        )
    text = "\n".join(lines)
    if len(text) > MAX_CONTEXT_CHARS:
        text = text[: MAX_CONTEXT_CHARS - 20].rstrip() + "\n…（运行 state 查看完整便签）"
    return text


def _maybe_backfill_workspace(store: Store, platform: str, session_key: str, raw_ws: Any) -> None:
    if isinstance(raw_ws, list):
        raw_ws = next((x for x in raw_ws if isinstance(x, str) and x.strip()), "")
    if isinstance(raw_ws, str) and raw_ws.strip():
        try:
            sess = store.get_session(platform, session_key)
            if sess is not None:
                norm = ws_mod.normalize_workspace_path(raw_ws)
                if norm and norm != ws_mod.normalize_workspace_path(sess.get("workspace")):
                    store.update_session_workspace(platform, session_key, norm)
        except Exception:
            pass


class _ReadOnlyLedger(Store):
    """Read an existing ledger without bootstrap, migration or legacy import."""

    def __init__(self, db_path: Path):
        self.db_path = db_path

    @contextmanager
    def _connect(self, *, write=False):
        if write:
            raise PermissionError("Read-only ledger")
        uri = self.db_path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=2.0)) as conn:
            conn.row_factory = sqlite3.Row
            yield conn


def _codex_note_mode(prompt: str) -> str:
    # Match instructions about this turn, not incidental mentions of a feature.
    no_note = (
        r"(?:禁止|不要|不用|无需|不许|勿|别|不)(?:再|自动|主动|直接)?"
        r"(?:(?:向|往|在)?(?:方案)?便签(?:中|里)?(?:写入|记录|更新|同步)|"
        r"(?:写入|写|更新|改动|修改|改|同步|保存|记录)(?:到|进|入)?(?:方案)?便签|"
        r"记录|记入|留痕)|do not (?:record|log|save)"
    )
    if re.search(no_note, prompt, re.I):
        return "skip"
    constraint = (
        r"(?:^|[\s，。！？；、,;:：!？?])(?:请|麻烦)?(?:本轮|这次|本次|现在|当前|先|暂时)?"
        r"(?:请|先|保持|仅限|以|只做)?(?:只读|read[ -]?only\b|discussion only\b)"
    )
    if re.search(constraint, prompt, re.I) or re.search(
        r"(?:只|仅)(?:做)?(?:讨论|检查|分析|查看|看不改|给(?:我)?建议)|先(?:讨论|聊聊|别改)|只读(?:检查|查看|审计|核对|分析|排查)|"
        r"不要(?:直接)?(?:修改|改动|动手)|先不(?:修改|动手|执行)", prompt
    ):
        return "read"
    return "normal"


def handle_codex_hook(
    event: Mapping[str, Any],
    *,
    store: Optional[Store] = None,
    state_path: Optional[Path] = None,
) -> dict[str, Any]:
    kind = str(event.get("hook_event_name") or "")
    if kind != "UserPromptSubmit":
        return {}
    session_id = str(event.get("session_id") or "").strip()
    if not session_id:
        return {}
    mode = _codex_note_mode(str(event.get("prompt") or ""))
    if mode == "skip":
        return {}
    if store is None and _fast_find_bound_task_id("codex", session_id) is None:
        return {}
    if mode == "read":
        reader = _ReadOnlyLedger(store.db_path if store is not None else paths.DB)
        ctx = build_context_text(reader, "codex", session_id, read_only=True)
        if not ctx:
            return {}
        return {"hookSpecificOutput": {"hookEventName": kind, "additionalContext": ctx}}
    active_store = store or Store()
    _maybe_backfill_workspace(active_store, "codex", session_id, event.get("cwd"))
    data = build_state_payload(active_store, "codex", session_id)
    if data is None:
        return {}

    turn_id = str(event.get("turn_id") or "").strip()
    digest = _ledger_digest(data)
    st_file = _hook_state_path(state_path)
    state = _read_hook_state(st_file)
    skey = f"codex:{session_id.casefold()}"
    prev = state.get(skey) if isinstance(state.get(skey), dict) else None
    now_ts = time.time()

    if prev and prev.get("digest") == digest and (now_ts - float(prev.get("ts") or 0.0)) < CODEX_COMPACT_TTL_SECONDS:
        ctx = build_compact_reminder(data, "codex", session_id, turn_id=turn_id)
    else:
        ctx = build_context_text(active_store, "codex", session_id, turn_id=turn_id, data=data)
        if not ctx:
            return {}
        state[skey] = {"digest": digest, "ts": now_ts}
        _write_hook_state(st_file, state)

    return {
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": ctx,
        }
    }


def handle_antigravity_hook(
    event: Mapping[str, Any],
    *,
    store: Optional[Store] = None,
    state_path: Optional[Path] = None,
) -> dict[str, Any]:
    inv = event.get("invocationNum")
    if isinstance(inv, int) and inv > 1:
        return {}
    conv_id = str(event.get("conversationId") or "").strip()
    if not conv_id:
        return {}
    if store is None and _fast_find_bound_task_id("antigravity", conv_id) is None:
        return {}
    active_store = store or Store()
    _maybe_backfill_workspace(active_store, "antigravity", conv_id, event.get("workspacePaths"))
    data = build_state_payload(active_store, "antigravity", conv_id)
    if data is None:
        return {}

    digest = _ledger_digest(data)
    steps_raw = event.get("initialNumSteps")
    cur_steps = int(steps_raw) if isinstance(steps_raw, int) else -1
    st_file = _hook_state_path(state_path)
    state = _read_hook_state(st_file)
    skey = f"antigravity:{conv_id.casefold()}"
    prev = state.get(skey) if isinstance(state.get(skey), dict) else None
    now_ts = time.time()

    is_empty = _is_ledger_empty(data)
    empty_reminders = 0
    # Antigravity 的 systemMessage 会持久化在对话轨迹中：
    # - 已有内容且总账完全未变时，步数跨度不大静默跳过，彻底杜绝重复刷屏；
    # - 三项全空（尚未首次建档）时，前几轮持续提醒「待首次建档」，避免首轮漏写后长期空白。
    if prev and prev.get("digest") == digest:
        prev_steps = int(prev.get("steps")) if isinstance(prev.get("steps"), int) else -1
        step_delta = (cur_steps - prev_steps) if (cur_steps >= 0 and prev_steps >= 0) else 0
        age = now_ts - float(prev.get("ts") or 0.0)
        if is_empty:
            prev_empty_cnt = int(prev.get("empty_reminders") or 0)
            if (
                prev_empty_cnt >= ANTIGRAVITY_EMPTY_MAX_REMINDERS
                and step_delta < ANTIGRAVITY_EMPTY_BACKOFF_STEPS
                and age < ANTIGRAVITY_EMPTY_BACKOFF_SECONDS
            ):
                return {}
            empty_reminders = prev_empty_cnt + 1
        elif step_delta < ANTIGRAVITY_RESEND_STEP_DELTA and age < ANTIGRAVITY_RESEND_AGE_SECONDS:
            return {}
        # 长对话跨过阈值或空总账待建档时做一次超轻 2 行提醒，防止遗忘
        ctx = build_compact_reminder(data, "antigravity", conv_id)
    else:
        ctx = build_context_text(active_store, "antigravity", conv_id, data=data)
        if not ctx:
            return {}

    state_entry: dict[str, Any] = {"digest": digest, "ts": now_ts, "steps": cur_steps}
    if is_empty:
        state_entry["empty_reminders"] = empty_reminders
    state[skey] = state_entry
    _write_hook_state(st_file, state)
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": ctx,
                }
            }
        ]
    }


def apply_ai_update(
    store: Store,
    platform: str,
    session_key: str,
    updates: Mapping[str, Any],
    *,
    turn_id: str = "",
) -> dict[str, Any]:
    sess = store.get_session(platform, session_key)
    if sess is None:
        raise ValueError(f"会话 ({platform}, {session_key}) 尚未绑定方案便签；请先点击「方案便签」按钮绑定。")
    if not sess.get("fusion_enabled", True):
        raise ValueError("便签绑定已停用")
    task_id = int(sess["task_id"])
    task = store.get_task(task_id)
    if task is None:
        raise ValueError(f"便签任务不存在：#{task_id}")

    entries: list[tuple[str, str, Optional[str], str, str]] = []
    default_reason = str(updates.get("reason") or "").strip() or None
    default_quote = str(updates.get("quote") or "").strip()
    default_turn = str(updates.get("turn_id") or turn_id or "").strip()

    if isinstance(updates.get("changes"), list):
        for item in updates["changes"]:
            if not isinstance(item, Mapping):
                continue
            field = str(item.get("field") or "").strip()
            after = str(item.get("after") or "").strip()
            if field not in models.FIELDS or not after:
                continue
            reason = str(item.get("reason") or "").strip() or default_reason
            quote = str(item.get("quote") or "").strip() or default_quote
            tid = str(item.get("turn_id") or default_turn or "").strip()
            entries.append((field, after, reason, quote, tid))

    for field in models.FIELDS:
        raw_val = updates.get(field)
        if isinstance(raw_val, str) and raw_val.strip():
            entries.append((field, raw_val.strip(), default_reason, default_quote, default_turn))

    if not entries:
        return {"ok": True, "task_id": task_id, "recorded_ids": [], "skipped": ["未提供有效变更字段"]}

    recorded: list[int] = []
    skipped: list[str] = []
    real_key = str(sess.get("session_key") or session_key)
    current_values = {f: (task.get(f) or "").strip() for f in models.FIELDS}
    for field, after, reason, quote, tid in entries:
        before = current_values.get(field) or None
        if (before or "") == after:
            skipped.append(f"{field}:与当前值一致")
            continue
        cid = store.record_change(
            task_id,
            models.Change(
                field=field,
                before=before,
                after=after,
                reason=reason,
                quote=quote,
                turn_id=tid,
            ),
            platform=platform,
            session_key=real_key,
            source_label=sess.get("label") or task["title"],
            source_link=sess.get("link"),
            source_link_note=sess.get("link_note"),
            is_auto=True,
        )
        recorded.append(cid)
        current_values[field] = after

    return {
        "ok": True,
        "task_id": task_id,
        "title": task["title"],
        "recorded_ids": recorded,
        "skipped": skipped,
        "message": f"已更新便签 #{task_id}「{task['title']}」（写入 {len(recorded)} 项）" if recorded else f"便签 #{task_id} 无新变化",
    }


def save_group_summary(store: Store, group_id: int, summary_text: str) -> bool:
    text = (summary_text or "").strip()
    if not text:
        raise ValueError("汇总内容不能为空")
    with store._connect() as conn:
        group = store._group(conn, group_id)
    if not group or group.get("closed_at"):
        raise ValueError(f"关联总账不存在或已关闭：#{group_id}")
    revision = group["revision"]
    payload = json.dumps({"summary": text}, ensure_ascii=False)
    with store._connect(write=True) as conn:
        cur = conn.execute(
            "UPDATE ledger_groups SET summary_json=?, summary_revision=?, summary_error=NULL "
            "WHERE id=? AND revision=? AND closed_at IS NULL",
            (payload, revision, group_id, revision),
        )
        return bool(cur.rowcount)


def _codex_hooks_path() -> Path:
    return Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "hooks.json"


def _antigravity_hooks_path() -> Path:
    return Path(os.environ.get("ANTIGRAVITY_CONFIG_DIR", Path.home() / ".gemini" / "config")) / "hooks.json"


def _atomic_write_json(path: Path, data: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.plannote.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def install_codex_hook(*, remove: bool = False, hooks_path: Optional[Path] = None) -> Path:
    path = hooks_path or _codex_hooks_path()
    if remove and not path.exists():
        return path
    raw = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
    if not isinstance(raw, dict):
        raw = {}
    groups = raw.setdefault("hooks", {})
    if not isinstance(groups, dict):
        groups = {}
        raw["hooks"] = groups

    cmd = _bridge_command("hook-codex")
    for event, label in (("UserPromptSubmit", "读取方案便签总账"), ("Stop", "检查本轮便签")):
        cleaned = []
        for group in groups.get(event, []):
            inner = [h for h in group["hooks"] if not (
                "ai_bridge.py" in h.get("command", "") and "hook-codex" in h["command"])]
            if inner:
                cleaned.append(dict(group, hooks=inner))
        if not remove:
            cleaned.append({"hooks": [dict(type="command", command=cmd, timeout=8, statusMessage=label)]})
        if cleaned:
            groups[event] = cleaned
        else:
            groups.pop(event, None)
    _atomic_write_json(path, raw)
    return path


def install_antigravity_hook(*, remove: bool = False, hooks_path: Optional[Path] = None) -> Path:
    path = hooks_path or _antigravity_hooks_path()
    if remove and not path.exists():
        return path
    raw = json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else {}
    if not isinstance(raw, dict):
        raw = {}

    if remove:
        raw.pop(ANTIGRAVITY_HOOK_KEY, None)
    else:
        raw[ANTIGRAVITY_HOOK_KEY] = {
            "PreInvocation": [
                {
                    "type": "command",
                    "command": _bridge_command("hook-antigravity"),
                    "timeout": 8,
                }
            ]
        }
    _atomic_write_json(path, raw)
    return path


def _read_stdin_json() -> dict[str, Any]:
    if sys.stdin is None or sys.stdin.isatty():
        return {}
    raw = sys.stdin.read()
    if not raw or not raw.strip():
        return {}
    data = json.loads(raw)
    return data if isinstance(data, dict) else {}


def main(argv: Optional[list[str]] = None) -> int:
    if hasattr(sys.stdin, "reconfigure"):
        try:
            sys.stdin.reconfigure(encoding="utf-8-sig", errors="replace")
        except Exception:
            pass
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    parser = argparse.ArgumentParser(description="跨平台方案便签 · 当前对话 AI 桥接工具")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("hook-codex", help="处理 Codex UserPromptSubmit Hook")
    sub.add_parser("hook-antigravity", help="处理 Antigravity PreInvocation Hook")

    p_state = sub.add_parser("state", help="读取指定会话绑定的方案便签总账")
    p_state.add_argument("--platform", required=True, choices=sorted(models.PLATFORMS))
    p_state.add_argument("--key", required=True)

    p_upd = sub.add_parser("update", help="将方案变化写入当前会话绑定的方案便签")
    p_upd.add_argument("--platform", required=True, choices=sorted(models.PLATFORMS))
    p_upd.add_argument("--key", required=True)
    p_upd.add_argument("--purpose")
    p_upd.add_argument("--plan")
    p_upd.add_argument("--next")
    p_upd.add_argument("--reason")
    p_upd.add_argument("--quote")
    p_upd.add_argument("--turn", default="")
    p_upd.add_argument("--json-file")

    p_sum = sub.add_parser("summarize-group", help="写入关联总账汇总")
    p_sum.add_argument("--group", type=int, required=True)
    p_sum.add_argument("--summary")

    sub.add_parser("install-hooks", help="安装 Codex 与 Antigravity Hook")
    sub.add_parser("uninstall-hooks", help="卸载 Codex 与 Antigravity Hook")

    args = parser.parse_args(argv)

    if args.cmd == "hook-codex":
        try:
            event = _read_stdin_json()
            from plannote.codex_turn import hook
            out = hook(event)
        except Exception as exc:
            out = {"systemMessage": "方案便签检查失败，请核对绑定与本轮记录 " + type(exc).__name__}
        print(json.dumps(out, ensure_ascii=False))
        return 0

    if args.cmd == "hook-antigravity":
        try:
            event = _read_stdin_json()
            out = handle_antigravity_hook(event)
        except Exception:
            out = {}
        print(json.dumps(out, ensure_ascii=False))
        return 0

    if args.cmd == "install-hooks":
        codex_p = install_codex_hook(remove=False)
        agy_p = install_antigravity_hook(remove=False)
        print(json.dumps({"codex": str(codex_p), "antigravity": str(agy_p)}, ensure_ascii=False))
        return 0

    if args.cmd == "uninstall-hooks":
        codex_p = install_codex_hook(remove=True)
        agy_p = install_antigravity_hook(remove=True)
        print(json.dumps({"codex": str(codex_p), "antigravity": str(agy_p)}, ensure_ascii=False))
        return 0

    store = Store()

    if args.cmd == "state":
        data = build_state_payload(store, args.platform, args.key)
        if data is None:
            print(json.dumps({"bound": False, "platform": args.platform, "key": args.key}, ensure_ascii=False))
            return 1
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "update":
        payload: dict[str, Any] = {}
        has_cli_fields = any(getattr(args, f, None) is not None for f in ("purpose", "plan", "next"))
        if args.json_file:
            raw_json = Path(args.json_file).read_text(encoding="utf-8-sig")
            parsed = json.loads(raw_json)
            if isinstance(parsed, dict):
                payload.update(parsed)
        elif not has_cli_fields:
            stdin_data = _read_stdin_json()
            if stdin_data:
                payload.update(stdin_data)
        for field in ("purpose", "plan", "next", "reason", "quote"):
            val = getattr(args, field, None)
            if val is not None:
                payload[field] = val
        result = apply_ai_update(store, args.platform, args.key, payload, turn_id=args.turn)
        if result.get("recorded_ids"):
            _notify_window_refresh()
        print(json.dumps(result, ensure_ascii=False))
        return 0

    if args.cmd == "summarize-group":
        text = args.summary
        if not text:
            stdin_data = _read_stdin_json()
            text = str(stdin_data.get("summary") or "")
        ok = save_group_summary(store, args.group, text)
        if ok:
            _notify_window_refresh()
        print(json.dumps({"ok": ok, "group": args.group}, ensure_ascii=False))
        return 0 if ok else 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
