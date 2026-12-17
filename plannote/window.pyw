"""跨平台方案便签桌面窗口（tkinter）。

支持：
1. 独立启动（python plannote\\window.pyw）或通过本地端口 48771 接收前台会话切换指令。
2. 项目 -> 任务分层浏览、手动新建项目/任务、手动记录变化。
3. 切到未关联会话时立即清空上一任务上下文，并提示选择现有任务或新建任务进行关联。
4. 展示任务目的、当前方案、下一步、已关联会话来源（含直达链接或无直链限制说明），
   以及按时间顺序排列的演变时间线与「确认 / 修正 / 撤回」操作。
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys
import time
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk
from typing import Any, Optional
import webbrowser

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from plannote import collect, ipc, models, paths, store as store_mod, ui_style  # noqa: E402

PAPER = ui_style.PAPER
CARD_BG = ui_style.CARD_BG
INK = ui_style.INK
MUTED = ui_style.MUTED
LINE = ui_style.LINE
GREEN = ui_style.GREEN
TINT = ui_style.TINT
WARN_BG = "#fef3c7"
WARN_FG = "#92400e"
FONT = "Microsoft YaHei UI"

BADGE_COLORS = {
    "未经检查": ("#fef3c7", "#b45309"),
    "已确认": ("#dcfce7", "#166534"),
    "已修正": ("#dbeafe", "#1d4ed8"),
    "已撤回": ("#f3f4f6", "#6b7280"),
}


def format_reason(reason: Optional[str]) -> str:
    """原因空值统一展示为「未说明」，绝不编造理由。"""
    if isinstance(reason, str) and reason.strip():
        return reason.strip()
    return "未说明"


def format_source_summary(change: dict[str, Any]) -> str:
    """格式化演变记录的来源信息。"""
    plat = change.get("platform")
    if not plat:
        return "手动记录 · " + (change.get('source_label') or '本便签')
    plat_name = models.PLATFORM_NAMES.get(plat, plat)
    parts = [plat_name]
    if change.get("source_label"):
        parts.append(str(change["source_label"]))
    if change.get("session_key"):
        parts.append(f"会话:{change['session_key']}")
    if change.get("turn_id"):
        parts.append(f"轮次:{change['turn_id']}")
    return " · ".join(parts)


def validate_ipc_payload(payload: Any) -> Optional[str]:
    """校验本地 IPC 消息结构，合法返回 None，否则返回错误原因。"""
    if not isinstance(payload, dict):
        return "消息必须是 JSON 对象"
    if "session" in payload:
        sess = payload["session"]
        if not isinstance(sess, dict):
            return "session 必须是对象"
        plat = sess.get("platform")
        key = sess.get("key")
        if not isinstance(plat, str) or plat not in models.PLATFORMS:
            return "session.platform 缺失或不支持"
        if not isinstance(key, str) or not key.strip():
            return "session.key 缺失或为空"
        return None
    if payload.get("task_id") is not None:
        tid = payload["task_id"]
        if isinstance(tid, bool):
            return "task_id 必须是整数"
        if isinstance(tid, float) and (not tid.is_integer() or abs(tid) > 2**63):
            return "task_id 必须是有效整数"
        try:
            int(tid)
        except (TypeError, ValueError, OverflowError):
            return "task_id 必须是整数"
        return None
    if paths.PREVIEW and payload.get("action") == "stop_preview":
        return None
    if payload.get("action") in ("ping", "open", "clear_session", "refresh"):
        return None
    return "缺少有效的 session、task_id 或 ping/clear_session/refresh 动作"


def session_from_dict(data: dict[str, Any]) -> models.SessionRef:
    """从 IPC / CLI 字典构造 SessionRef。"""
    return models.SessionRef(
        platform=str(data["platform"]),
        key=str(data["key"]),
        label=str(data.get("label") or data["key"]),
        link=data.get("link") or None,
        link_note=data.get("link_note") or None,
    )


def send_focus_command(
    payload: dict[str, Any],
    *,
    port: int = paths.PORT,
    timeout: float = 0.8,
) -> bool:
    """向已运行的 window.pyw 发送聚焦/切换指令，仅当服务端回执 ok=True 时返回 True。"""
    return ipc.request(payload, port=port, timeout=timeout).get("ok") is True


def open_session_link(link: str) -> None:
    """打开会话直达链接。"""
    if link.startswith(("http://", "https://")):
        webbrowser.open(link)
    elif hasattr(os, "startfile"):
        os.startfile(link)  # type: ignore[attr-defined]
    else:
        webbrowser.open(link)


class CorrectChangeDialog(simpledialog.Dialog):
    """修正自动记录内容的对话框。"""

    def __init__(
        self,
        parent: tk.Misc,
        field_name: str,
        original_after: str,
        current_effective: str,
    ) -> None:
        self.field_name = field_name
        self.original_after = original_after
        self.current_effective = current_effective
        self.corrected_value: Optional[str] = None
        self.correction_note: Optional[str] = None
        super().__init__(parent, f"修正{field_name}")

    def body(self, master: tk.Misc) -> tk.Misc:
        ttk.Label(
            master,
            text=f"原自动记录：{self.original_after}",
            wraplength=380,
        ).pack(anchor="w", pady=(0, 6))
        ttk.Label(master, text="修正后内容：").pack(anchor="w")
        self.value_text = tk.Text(
            master, wrap="word", width=46, height=4, font=(FONT, 10), undo=True
        )
        self.value_text.insert("1.0", self.current_effective)
        self.value_text.pack(fill="both", expand=True, pady=(2, 8))

        ttk.Label(master, text="修正说明（可选）：").pack(anchor="w")
        self.note_entry = ttk.Entry(master, width=46)
        self.note_entry.pack(fill="x", pady=(2, 4))
        self.error_var = tk.StringVar(self)
        ttk.Label(master, textvariable=self.error_var, foreground="#b91c1c").pack(
            anchor="w"
        )
        return self.value_text

    def validate(self) -> bool:
        val = self.value_text.get("1.0", "end-1c").strip()
        if not val:
            self.error_var.set("修正后内容不能为空")
            return False
        self.corrected_value = val
        note = self.note_entry.get().strip()
        self.correction_note = note or None
        return True


class ManualChangeDialog(simpledialog.Dialog):
    """手动记录方案变化的对话框。"""

    def __init__(self, parent: tk.Misc, task: dict[str, Any]) -> None:
        self.task = task
        self.selected_field = "plan"
        self.after_value = ""
        self.reason_value: Optional[str] = None
        super().__init__(parent, "手动记录变化")

    def body(self, master: tk.Misc) -> tk.Misc:
        ttk.Label(master, text="变更字段：").pack(anchor="w")
        self.field_var = tk.StringVar(value=models.FIELD_NAMES["plan"])
        self.field_combo = ttk.Combobox(
            master,
            state="readonly",
            textvariable=self.field_var,
            values=[models.FIELD_NAMES[f] for f in models.FIELDS],
        )
        self.field_combo.pack(fill="x", pady=(2, 8))

        ttk.Label(master, text="新内容：").pack(anchor="w")
        self.after_text = tk.Text(
            master, wrap="word", width=46, height=4, font=(FONT, 10), undo=True
        )
        self.after_text.pack(fill="both", expand=True, pady=(2, 8))

        ttk.Label(master, text="变更原因（留空则显示“未说明”）：").pack(anchor="w")
        self.reason_entry = ttk.Entry(master, width=46)
        self.reason_entry.pack(fill="x", pady=(2, 4))

        self.error_var = tk.StringVar(self)
        ttk.Label(master, textvariable=self.error_var, foreground="#b91c1c").pack(
            anchor="w"
        )
        return self.after_text

    def validate(self) -> bool:
        val = self.after_text.get("1.0", "end-1c").strip()
        if not val:
            self.error_var.set("新内容不能为空")
            return False
        name_to_field = {v: k for k, v in models.FIELD_NAMES.items()}
        self.selected_field = name_to_field[self.field_var.get()]
        self.after_value = val
        reason = self.reason_entry.get().strip()
        self.reason_value = reason or None
        return True


class NewTaskDialog(simpledialog.Dialog):
    """新建任务对话框（支持直接绑定当前未关联会话）。"""

    def __init__(
        self,
        parent: tk.Misc,
        projects: list[dict[str, Any]],
        default_project_id: Optional[int] = None,
    ) -> None:
        self.projects = projects
        self.default_project_id = default_project_id
        self.project_name: str = ""
        self.task_title: str = ""
        self.purpose: str = ""
        super().__init__(parent, "新建任务")

    def body(self, master: tk.Misc) -> tk.Misc:
        ttk.Label(master, text="所属项目（可选择或直接输入新项目名）：").pack(anchor="w")
        names = [p["name"] for p in self.projects]
        default_name = ""
        if self.default_project_id is not None:
            for p in self.projects:
                if p["id"] == self.default_project_id:
                    default_name = p["name"]
                    break
        if not default_name and names:
            default_name = names[0]
        self.project_combo = ttk.Combobox(master, values=names, width=42)
        self.project_combo.set(default_name)
        self.project_combo.pack(fill="x", pady=(2, 8))

        ttk.Label(master, text="任务名称：").pack(anchor="w")
        self.title_entry = ttk.Entry(master, width=44)
        self.title_entry.pack(fill="x", pady=(2, 8))

        ttk.Label(master, text="任务目的（可选）：").pack(anchor="w")
        self.purpose_text = tk.Text(master, wrap="word", width=44, height=3, font=(FONT, 10))
        self.purpose_text.pack(fill="both", expand=True, pady=(2, 4))

        self.error_var = tk.StringVar(self)
        ttk.Label(master, textvariable=self.error_var, foreground="#b91c1c").pack(
            anchor="w"
        )
        return self.title_entry

    def validate(self) -> bool:
        proj = self.project_combo.get().strip()
        title = self.title_entry.get().strip()
        if not proj:
            self.error_var.set("请输入或选择项目名称")
            return False
        if not title:
            self.error_var.set("任务名称不能为空")
            return False
        self.project_name = proj
        self.task_title = title
        self.purpose = self.purpose_text.get("1.0", "end-1c").strip()
        return True


from plannote.fusion_ui import FusionWindowMixin


class BasePlanNoteWindow:
    """跨平台方案便签主窗口。"""

    def __init__(
        self,
        root: tk.Tk,
        store: store_mod.Store,
        initial_session: Optional[models.SessionRef] = None,
        *,
        listen_port: Optional[int] = paths.PORT,
        manager=None,
    ) -> None:
        self.root = root
        self.store = store
        self.pinned = True
        self.projects: list[dict[str, Any]] = []
        self.tasks: list[dict[str, Any]] = []
        self.current_project_id: Optional[int] = None
        self.current_task_id: Optional[int] = None
        self.foreground_session: Optional[models.SessionRef] = None
        self.unbound_session: Optional[models.SessionRef] = None
        self.manager = manager
        self.listener = None
        self._ipc_timer = None
        self._labels: list[tuple[tk.Label, int]] = []

        self._last_store_sig: Optional[tuple[object, ...]] = None
        self._setup_ui()
        if listen_port is not None:
            self.listener = ipc.Listener(listen_port, validate_ipc_payload, processed=False)
            self._poll_ipc_queue()
        self._store_timer = self.root.after(800, self._poll_store_updates)

        if initial_session is not None:
            self.handle_foreground_session(initial_session)
        else:
            self.reload_projects_and_tasks(preserve_task=manager is None)

    def _current_store_signature(self) -> tuple[object, ...]:
        """计算当前所选任务或列表的轻量快照签名，用于后台入库后自动刷新。"""
        if self.current_task_id is None:
            return ("none", len(self.projects), len(self.tasks))
        task = self.store.get_task(self.current_task_id)
        if task is None:
            return ("missing", self.current_task_id)
        changes = self.store.list_changes(self.current_task_id)
        return self._task_signature(task, changes)

    @staticmethod
    def _task_signature(task: dict, changes: list[dict]) -> tuple[object, ...]:
        last_id = changes[-1]["id"] if changes else 0
        return ("task", task["id"], task["updated_at"], task["purpose"], task["plan"],
                task["next"], len(changes), last_id)

    def _poll_store_updates(self) -> None:
        try:
            if self.root.winfo_exists():
                if self.root.grab_current() is None and (self.manager is None or (
                    self.manager.active is self and not self.manager.dragging
                )):
                    sig = self._current_store_signature()
                    if sig != self._last_store_sig:
                        self._refresh_all()
        except Exception:
            pass
        finally:
            if self.root.winfo_exists():
                self._store_timer = self.root.after(800, self._poll_store_updates)

    def _setup_ui(self) -> None:
        self._scale = ui_style.dpi_scale(self.root)
        self._font = ui_style.pick_font_family(self.root)
        self._med_font = ui_style.pick_medium_font_family(self.root)
        self.root.title(paths.WINDOW_TITLE)
        self.root.configure(bg=PAPER)
        self.root.attributes("-topmost", True)
        self.root.minsize(ui_style.dp(440, self._scale), ui_style.dp(500, self._scale))
        win_w = ui_style.dp(520, self._scale)
        win_h = ui_style.dp(740, self._scale)
        right = max(0, self.root.winfo_screenwidth() - win_w - ui_style.dp(36, self._scale))
        self.root.geometry(f"{win_w}x{win_h}+{right}+{ui_style.dp(50, self._scale)}")

        ui_style.configure_ttk_styles(self.root)

        # 顶栏
        bar = tk.Frame(self.root, bg=GREEN, padx=14, pady=8)
        bar.pack(fill="x")
        tk.Label(
            bar, text=paths.WINDOW_TITLE, bg=GREEN, fg="white", font=(FONT, 12, "bold")
        ).pack(side="left")
        self.pin_btn = tk.Button(
            bar,
            text="取消置顶",
            command=self._toggle_pin,
            relief="flat",
            font=(FONT, 9),
            bg=GREEN,
            fg="white",
            activebackground=GREEN,
            activeforeground="white",
            cursor="hand2",
        )
        self.pin_btn.pack(side="right")
        tk.Button(
            bar,
            text="刷新",
            command=self._refresh_all,
            relief="flat",
            font=(FONT, 9),
            bg=GREEN,
            fg="white",
            activebackground=GREEN,
            activeforeground="white",
            cursor="hand2",
        ).pack(side="right", padx=(0, 8))

        # 项目 -> 任务切换栏
        nav = tk.Frame(self.root, bg=PAPER, padx=14, pady=8)
        nav.pack(fill="x")

        proj_row = tk.Frame(nav, bg=PAPER)
        proj_row.pack(fill="x", pady=(0, 6))
        tk.Label(proj_row, text="项目", bg=PAPER, fg=MUTED, font=(FONT, 9), width=4, anchor="w").pack(
            side="left"
        )
        self.project_combo = ttk.Combobox(proj_row, state="readonly", font=(FONT, 10))
        self.project_combo.pack(side="left", fill="x", expand=True, padx=(4, 6))
        self.project_combo.bind("<<ComboboxSelected>>", self._on_project_selected)
        self._btn(proj_row, "＋项目", self._create_project).pack(side="left")

        task_row = tk.Frame(nav, bg=PAPER)
        task_row.pack(fill="x")
        tk.Label(task_row, text="任务", bg=PAPER, fg=MUTED, font=(FONT, 9), width=4, anchor="w").pack(
            side="left"
        )
        self.task_combo = ttk.Combobox(task_row, state="readonly", font=(FONT, 10))
        self.task_combo.pack(side="left", fill="x", expand=True, padx=(4, 6))
        self.task_combo.bind("<<ComboboxSelected>>", self._on_task_selected)
        self._btn(task_row, "＋任务", self._create_task).pack(side="left", padx=(0, 4))
        self.manual_btn = self._btn(task_row, "＋记变化", self._manual_change, filled=True)
        self.manual_btn.pack(side="left")

        # 前台会话状态提示条
        self.session_bar = tk.Frame(self.root, bg=TINT, padx=14, pady=6)
        self.session_bar.pack(fill="x")
        self.session_bar_label = tk.Label(
            self.session_bar,
            text="浏览模式 · 可选择项目与任务，或等待跟随按钮传入会话",
            bg=TINT,
            fg=GREEN,
            anchor="w",
            justify="left",
            font=(FONT, 9),
        )
        self.session_bar_label.pack(fill="x")

        if self.manager is not None:
            from plannote.drag_panel import DragPanel
            self.drag_panel = DragPanel(self.root, self)
            self.drag_panel.pack(fill="x", padx=14)

        # 可滚动主体
        area = tk.Frame(self.root, bg=PAPER)
        area.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(area, bg=PAPER, borderwidth=0, highlightthickness=0)
        self.canvas.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(area, orient="vertical", command=self.canvas.yview, style="Warm.Vertical.TScrollbar")
        scroll.pack(side="right", fill="y")
        self.canvas.configure(yscrollcommand=scroll.set)
        self.body = tk.Frame(self.canvas, bg=PAPER, padx=14, pady=10)
        self.panel = self.canvas.create_window((0, 0), window=self.body, anchor="nw")
        self.canvas.bind("<Configure>", self._on_canvas_resize)
        self.body.bind(
            "<Configure>",
            lambda _: self.canvas.configure(scrollregion=self.canvas.bbox("all")),
        )
        self.root.bind("<MouseWheel>", self._on_mousewheel)

    def _btn(
        self, parent: tk.Misc, text: str, cmd: Any, *, filled: bool = False
    ) -> tk.Button:
        return tk.Button(
            parent,
            text=text,
            command=cmd,
            bg=GREEN if filled else TINT,
            fg="white" if filled else GREEN,
            activebackground=GREEN if filled else PAPER,
            activeforeground="white" if filled else GREEN,
            padx=8,
            pady=3,
            relief="flat",
            font=(FONT, 9),
            cursor="hand2",
        )

    def _label(
        self,
        parent: tk.Misc,
        text: str,
        *,
        size: int = 10,
        color: str = INK,
        bold: bool = False,
        inset: int = 44,
    ) -> tk.Label:
        sc = getattr(self, "_scale", 1.0)
        fam = getattr(self, "_font", FONT)
        scaled_inset = ui_style.dp(inset, sc)
        width = max(ui_style.dp(200, sc), self.canvas.winfo_width() - scaled_inset)
        lbl = tk.Label(
            parent,
            text=text,
            bg=parent["bg"],
            fg=color,
            justify="left",
            anchor="w",
            wraplength=width,
            font=(fam, size, "bold" if bold else "normal"),
        )
        self._labels.append((lbl, scaled_inset))
        return lbl

    def _on_canvas_resize(self, event: tk.Event) -> None:
        self.canvas.itemconfigure(self.panel, width=event.width)
        for lbl, inset in self._labels:
            if lbl.winfo_exists():
                lbl.configure(wraplength=max(200, event.width - inset))

    def _on_mousewheel(self, event: tk.Event) -> None:
        if event.widget.winfo_toplevel() == self.root:
            self.canvas.yview_scroll(-int(event.delta / 120), "units")

    def _toggle_pin(self) -> None:
        self.pinned = not self.pinned
        self.root.attributes("-topmost", self.pinned)
        self.pin_btn.configure(text="取消置顶" if self.pinned else "置顶")

    # ------------------------------------------------------------------
    # 本地 IPC 监听（端口 48771）
    # ------------------------------------------------------------------
    def _poll_ipc_queue(self):
        self.listener.drain(self._handle_ipc_payload)
        self._ipc_timer = self.root.after(50, self._poll_ipc_queue)

    def _handle_ipc_payload(self, payload: dict[str, Any]) -> None:
        if payload.get("focus", True):
            self.root.deiconify()
            self.root.lift()
        if isinstance(payload.get("session"), dict):
            self.handle_foreground_session(session_from_dict(payload["session"]))
        elif payload.get("action") == "clear_session":
            self.clear_foreground_session(
                platform=payload.get("platform"),
                reason=payload.get("reason"),
            )
        elif payload.get("action") == "refresh":
            self._refresh_all()
        elif payload.get("task_id") is not None:
            self.select_task_by_id(int(payload["task_id"]))

    def close(self) -> None:
        self.root.after_cancel(self._store_timer)
        if self._ipc_timer is not None:
            self.root.after_cancel(self._ipc_timer)
        if self.listener is not None:
            self.listener.close()

    # ------------------------------------------------------------------
    # 上下文切换与数据加载
    # ------------------------------------------------------------------
    def clear_foreground_session(
        self,
        *,
        platform: Optional[str] = None,
        reason: Optional[str] = None,
    ) -> None:
        """切到无具体会话的平台页面时，立即清空上一任务上下文并提示。"""
        self.foreground_session = None
        self.unbound_session = None
        self.current_task_id = None
        plat_name = models.PLATFORM_NAMES.get(platform or "", platform or "当前窗口")
        detail = reason.strip() if isinstance(reason, str) and reason.strip() else "未打开具体会话"
        self.session_bar_label.configure(
            text=f"未关联会话 · {plat_name} · {detail}（已清空上一任务上下文）"
        )
        self.reload_projects_and_tasks(preserve_task=False)

    def handle_foreground_session(self, session: models.SessionRef) -> None:
        """处理来自 button.pyw 或启动参数的当前前台会话。"""
        if self.manager is not None:
            self.manager.route_session(session)
            return
        self.apply_session(session, self.store.get_session(session.platform, session.key))

    def apply_session(self, session, bound):
        self.foreground_session = session
        plat_name = models.PLATFORM_NAMES.get(session.platform, session.platform)

        if bound is not None:
            self.unbound_session = None
            self.session_bar_label.configure(
                text=f"当前会话 · {plat_name} · {session.label}（已关联：{bound['project_name']} / {bound['task_title']}）"
            )
            self.load_task(int(bound["task_id"]))
        else:
            # 验收第 2 条修订：切到未关联会话时，必须立即清空上一任务上下文，不得残留！
            self.unbound_session = session
            self.current_task_id = None
            self.session_bar_label.configure(
                text=f"未关联会话 · {plat_name} · {session.label}（已清空上一任务上下文）"
            )
            self.reload_projects_and_tasks(preserve_task=False)

    def select_task_by_id(self, task_id: int) -> None:
        if self.manager:
            self.manager.browse_task(task_id)
        else:
            self.load_task(task_id)

    def load_task(self, task_id):
        task = self.store.get_task(task_id)
        if task is None:
            return
        self.current_project_id = int(task["project_id"])
        self.current_task_id = int(task["id"])
        self.reload_projects_and_tasks(preserve_task=True)

    def reload_projects_and_tasks(self, *, preserve_task: bool = True) -> None:
        self.projects = self.store.list_projects()
        self.project_combo["values"] = [p["name"] for p in self.projects]

        if not self.projects:
            self.current_project_id = None
            self.current_task_id = None
            self.project_combo.set("")
            self.tasks = []
            self.task_combo["values"] = []
            self.task_combo.set("")
            self.render_body()
            return

        if self.current_project_id is None or not any(
            p["id"] == self.current_project_id for p in self.projects
        ):
            self.current_project_id = int(self.projects[0]["id"])

        for idx, p in enumerate(self.projects):
            if p["id"] == self.current_project_id:
                self.project_combo.current(idx)
                break

        self.tasks = self.store.list_tasks(self.current_project_id)
        self.task_combo["values"] = [t["title"] for t in self.tasks]

        if not preserve_task or self.unbound_session is not None and self.current_task_id is None:
            self.current_task_id = None
            self.task_combo.set("")
        elif self.tasks:
            if self.current_task_id is None or not any(
                t["id"] == self.current_task_id for t in self.tasks
            ):
                self.current_task_id = int(self.tasks[0]["id"])
            for idx, t in enumerate(self.tasks):
                if t["id"] == self.current_task_id:
                    self.task_combo.current(idx)
                    break
        else:
            self.current_task_id = None
            self.task_combo.set("")

        self.render_body()

    def _refresh_all(self) -> None:
        if self.foreground_session is not None:
            self.handle_foreground_session(self.foreground_session)
        else:
            self.reload_projects_and_tasks(preserve_task=self.current_task_id is not None)

    def _on_project_selected(self, _: tk.Event) -> None:
        idx = self.project_combo.current()
        if 0 <= idx < len(self.projects):
            if self.manager:
                self.manager.choose_project(self.projects[idx]["id"], self.unbound_session)
                return
            self.current_project_id = int(self.projects[idx]["id"])
            self.current_task_id = None
            self.reload_projects_and_tasks(
                preserve_task=(self.unbound_session is None)
            )

    def _on_task_selected(self, _: tk.Event) -> None:
        idx = self.task_combo.current()
        if 0 <= idx < len(self.tasks):
            if self.manager:
                if self.unbound_session:
                    self.bind_button.configure(state="normal")
                else:
                    self.select_task_by_id(self.tasks[idx]["id"])
                return
            self.current_task_id = int(self.tasks[idx]["id"])
            self.render_body()

    # ------------------------------------------------------------------
    # 主体渲染
    # ------------------------------------------------------------------
    def render_body(self) -> None:
        for child in self.body.winfo_children():
            child.destroy()
        self._labels.clear()

        if self.manager:
            if self.current_task_id is None:
                self.drag_panel.reset()
                self.drag_panel.pack_forget()
            elif not self.drag_panel.winfo_manager():
                self.drag_panel.pack(fill="x", padx=14, before=self.canvas.master)
                self.drag_panel.preview()

        if self.unbound_session is not None:
            self._render_unbound_banner()

        if self.current_task_id is None:
            self._last_store_sig = ("none", len(self.projects), len(self.tasks))
            self.manual_btn.configure(state="disabled")
            if self.unbound_session is None:
                self._label(
                    self.body,
                    "当前没有选中的任务。可点击上方「＋项目」「＋任务」开始记录。",
                    color=MUTED,
                ).pack(anchor="w", pady=16)
            return

        task = self.store.get_task(self.current_task_id)
        if task is None:
            self._last_store_sig = ("missing", self.current_task_id)
            self.manual_btn.configure(state="disabled")
            return
        self.manual_btn.configure(state="normal")

        # 如果存在未关联的前台会话，且用户刚刚手动选了一个任务，提供一键关联按钮
        if self.unbound_session is not None:
            bind_bar = tk.Frame(self.body, bg=TINT, padx=10, pady=8)
            bind_bar.pack(fill="x", pady=(0, 10))
            self._btn(
                bind_bar,
                f"将当前未关联会话关联到「{task['title']}」",
                lambda: self._bind_unbound_to_task(int(task["id"])),
                filled=True,
            ).pack(anchor="w")

        # 目的 / 当前方案 / 下一步
        for field_key in models.FIELDS:
            card = tk.Frame(
                self.body,
                bg=CARD_BG,
                padx=12,
                pady=8,
                highlightbackground=LINE,
                highlightthickness=1,
            )
            card.pack(fill="x", pady=(0, 8))
            self._label(
                card,
                models.FIELD_NAMES[field_key],
                size=9,
                color=GREEN,
                bold=True,
                inset=60,
            ).pack(anchor="w")
            val = task[field_key] or "（暂无记录）"
            self._label(card, val, size=10, color=INK if task[field_key] else MUTED, inset=60).pack(
                anchor="w", pady=(3, 0)
            )

        # 已关联会话列表
        sess_box = tk.Frame(
            self.body,
            bg=CARD_BG,
            padx=12,
            pady=8,
            highlightbackground=LINE,
            highlightthickness=1,
        )
        sess_box.pack(fill="x", pady=(0, 10))
        self._label(
            sess_box,
            f"已关联会话（{len(task['sessions'])}）",
            size=9,
            color=GREEN,
            bold=True,
            inset=60,
        ).pack(anchor="w", pady=(0, 4))
        if not task["sessions"]:
            self._label(sess_box, "暂无已关联会话", size=9, color=MUTED, inset=60).pack(
                anchor="w"
            )
        else:
            for s in task["sessions"]:
                row = tk.Frame(sess_box, bg=CARD_BG)
                row.pack(fill="x", pady=(4, 2))
                plat_name = models.PLATFORM_NAMES.get(s["platform"], s["platform"])
                title = s["label"] or s["session_key"]
                self._label(
                    row,
                    f"[{plat_name}] {title}（{s['session_key']}）",
                    size=9,
                    bold=True,
                    inset=70,
                ).pack(anchor="w")
                ctrl = tk.Frame(row, bg=CARD_BG)
                ctrl.pack(fill="x", pady=(2, 0))
                if s.get("link"):
                    self._btn(
                        ctrl,
                        "打开原会话",
                        lambda url=s["link"]: open_session_link(url),
                    ).pack(side="left", padx=(0, 6))
                elif s.get("link_note"):
                    self._label(
                        ctrl,
                        f"限制说明：{s['link_note']}",
                        size=8,
                        color=MUTED,
                        inset=120,
                    ).pack(side="left", fill="x", expand=True)
                self._btn(
                    ctrl,
                    "解绑",
                    lambda p=s["platform"], k=s["session_key"]: self._unbind_session(p, k),
                ).pack(side="right")

        # 演变时间线
        self._label(
            self.body, "方案演变时间线（按时间顺序）", size=10, color=GREEN, bold=True
        ).pack(anchor="w", pady=(4, 6))
        changes = self.store.list_changes(int(task["id"]))
        self._last_store_sig = self._task_signature(task, changes)
        if not changes:
            self._label(self.body, "暂无演变记录", size=9, color=MUTED).pack(anchor="w")
        else:
            for ch in changes:
                self._render_change_card(ch)

    def _render_unbound_banner(self) -> None:
        assert self.unbound_session is not None
        s = self.unbound_session
        plat_name = models.PLATFORM_NAMES.get(s.platform, s.platform)
        banner = tk.Frame(
            self.body,
            bg=WARN_BG,
            padx=12,
            pady=10,
            highlightbackground="#f59e0b",
            highlightthickness=1,
        )
        banner.pack(fill="x", pady=(0, 12))
        self._label(
            banner,
            "当前会话尚未关联到任何任务（已清空上一任务上下文，避免串记）",
            size=10,
            color=WARN_FG,
            bold=True,
            inset=60,
        ).pack(anchor="w")
        info = f"来源：{plat_name} · {s.label}（{s.key}）"
        if s.link:
            info += f"\n链接：{s.link}"
        elif s.link_note:
            info += f"\n定位说明：{s.link_note}"
        self._label(banner, info, size=9, color=INK, inset=60).pack(
            anchor="w", pady=(4, 8)
        )
        actions = tk.Frame(banner, bg=WARN_BG)
        actions.pack(fill="x")
        self._btn(
            actions,
            "新建任务并关联",
            self._create_task_and_bind_unbound,
            filled=True,
        ).pack(side="left", padx=(0, 8))
        if self.manager:
            self.bind_button = self._btn(actions, "关联上方选中的任务", self._bind_selection)
            self.bind_button.configure(state="disabled")
            self.bind_button.pack(side="left")
            return
        self._label(
            actions,
            "或在上方选择已有项目与任务后点击关联",
            size=9,
            color=MUTED,
            inset=180,
        ).pack(side="left")

    def _bind_selection(self):
        idx = self.task_combo.current()
        if 0 <= idx < len(self.tasks):
            self._bind_unbound_to_task(self.tasks[idx]["id"])

    def _render_change_card(self, ch: dict[str, Any]) -> None:
        card = tk.Frame(
            self.body,
            bg=CARD_BG,
            padx=12,
            pady=8,
            highlightbackground=LINE,
            highlightthickness=1,
        )
        card.pack(fill="x", pady=(0, 8))

        header = tk.Frame(card, bg=CARD_BG)
        header.pack(fill="x")
        field_label = models.FIELD_NAMES.get(ch["field"], ch["field"])
        tk.Label(
            header,
            text=f"{field_label}  ·  {ch['created_at']}",
            bg=CARD_BG,
            fg=MUTED,
            font=(FONT, 9),
        ).pack(side="left")

        badge_bg, badge_fg = BADGE_COLORS.get(ch["review_state"], (TINT, GREEN))
        tk.Label(
            header,
            text=ch["review_state"],
            bg=badge_bg,
            fg=badge_fg,
            padx=6,
            pady=1,
            font=(FONT, 8, "bold"),
        ).pack(side="right")

        before_str = ch["before_text"] if ch["before_text"] else "（空）"
        self._label(card, f"原值：{before_str}", size=9, color=MUTED, inset=64).pack(
            anchor="w", pady=(4, 2)
        )
        if ch.get("corrected_after"):
            self._label(
                card,
                f"原自动记录：{ch['after_text']}",
                size=9,
                color=MUTED,
                inset=64,
            ).pack(anchor="w")
            prefix = "曾修正为：" if ch["review_state"] == "已撤回" else "修正后："
            self._label(
                card,
                f"{prefix}{ch['corrected_after']}",
                size=10,
                color=MUTED if ch["review_state"] == "已撤回" else INK,
                bold=(ch["review_state"] != "已撤回"),
                inset=64,
            ).pack(anchor="w", pady=(2, 2))
        else:
            self._label(
                card,
                f"新值：{ch['after_text']}",
                size=10,
                color=MUTED if ch["review_state"] == "已撤回" else INK,
                bold=(ch["review_state"] != "已撤回"),
                inset=64,
            ).pack(anchor="w", pady=(2, 2))

        self._label(
            card,
            f"原因：{format_reason(ch.get('reason'))}",
            size=9,
            color=INK,
            inset=64,
        ).pack(anchor="w", pady=(2, 2))

        self._label(
            card,
            f"来源：{format_source_summary(ch)}",
            size=8,
            color=MUTED,
            inset=64,
        ).pack(anchor="w")
        if ch.get("source_link"):
            self._btn(
                card,
                "打开来源会话",
                lambda url=ch["source_link"]: open_session_link(url),
            ).pack(anchor="w", pady=(3, 0))
        elif ch.get("source_link_note"):
            self._label(
                card,
                f"来源限制：{ch['source_link_note']}",
                size=8,
                color=MUTED,
                inset=64,
            ).pack(anchor="w")

        if ch.get("quote"):
            self._label(
                card,
                f"原话摘录：「{ch['quote']}」",
                size=8,
                color=MUTED,
                inset=64,
            ).pack(anchor="w", pady=(3, 0))

        if ch.get("correction_note"):
            self._label(
                card,
                f"修正说明：{ch['correction_note']}",
                size=8,
                color=GREEN,
                inset=64,
            ).pack(anchor="w", pady=(2, 0))
        if ch.get("withdraw_note"):
            self._label(
                card,
                f"撤回说明：{ch['withdraw_note']}",
                size=8,
                color=MUTED,
                inset=64,
            ).pack(anchor="w", pady=(2, 0))
        if not ch.get("correction_note") and not ch.get("withdraw_note") and ch.get("review_note"):
            self._label(
                card,
                f"检查说明：{ch['review_note']}",
                size=8,
                color=GREEN,
                inset=64,
            ).pack(anchor="w", pady=(2, 0))

        # 确认 / 修正 / 撤回 操作栏
        actions = tk.Frame(card, bg=CARD_BG)
        actions.pack(fill="x", pady=(6, 0))
        cid = int(ch["id"])
        if ch["review_state"] in ("未经检查",):
            self._btn(actions, "确认", lambda i=cid: self._confirm_change(i)).pack(
                side="left", padx=(0, 6)
            )
        if ch["review_state"] != "已撤回":
            self._btn(actions, "修正", lambda c=ch: self._correct_change(c)).pack(
                side="left", padx=(0, 6)
            )
            self._btn(actions, "撤回", lambda i=cid: self._withdraw_change(i)).pack(
                side="left"
            )

    # ------------------------------------------------------------------
    # 用户交互动作
    # ------------------------------------------------------------------
    def _create_project(self) -> None:
        name = simpledialog.askstring("新建项目", "请输入项目名称：", parent=self.root)
        if not name or not name.strip():
            return
        try:
            pid = self.store.create_project(name)
        except ValueError as exc:
            messagebox.showwarning("无法新建项目", str(exc), parent=self.root)
            return
        if self.manager:
            self.manager.choose_project(pid, self.unbound_session)
            return
        self.current_project_id = pid
        self.current_task_id = None
        self.reload_projects_and_tasks(preserve_task=False)

    def _create_task(self) -> None:
        dlg = NewTaskDialog(self.root, self.projects, self.current_project_id)
        if not dlg.task_title:
            return
        pid = self.store.get_or_create_project(dlg.project_name)
        tid = self.store.create_task(pid, dlg.task_title, purpose=dlg.purpose)
        self.select_task_by_id(tid)

    def _create_task_and_bind_unbound(self) -> None:
        if self.unbound_session is None:
            return
        target_session = self.unbound_session
        dlg = NewTaskDialog(self.root, self.projects, self.current_project_id)
        if not dlg.task_title:
            return
        if self.unbound_session != target_session:
            messagebox.showwarning(
                "会话已切换",
                "当前前台会话在操作期间已切换，已取消本次关联，请确认当前会话后重试。",
                parent=self.root,
            )
            return
        pid = self.store.get_or_create_project(dlg.project_name)
        tid = self.store.create_task(pid, dlg.task_title, purpose=dlg.purpose)
        self._bind_unbound_to_task(tid, expected_session=target_session)

    def _bind_unbound_to_task(
        self, task_id: int, *, expected_session: Optional[models.SessionRef] = None
    ) -> None:
        if self.unbound_session is None:
            return
        if expected_session is not None and self.unbound_session != expected_session:
            messagebox.showwarning(
                "会话已切换",
                "当前前台会话已发生变化，已取消本次关联，请确认当前会话后重试。",
                parent=self.root,
            )
            return
        target_session = self.unbound_session
        baseline_cursor, baseline_err = self._establish_session_baseline(target_session)
        if baseline_err or not baseline_cursor:
            messagebox.showwarning(
                "读取基线建立失败",
                f"未能建立会话读取基线（{baseline_err or '未返回有效游标'}），暂未完成关联，以免静默吞掉后续讨论。\n"
                "请确认该会话记录可读后重试。",
                parent=self.root,
            )
            return
        if self.unbound_session != target_session:
            messagebox.showwarning(
                "会话已切换",
                "当前前台会话在建立基线期间已切换，已取消本次关联。",
                parent=self.root,
            )
            return
        try:
            self.store.bind_session(task_id, target_session, cursor=baseline_cursor)
        except ValueError as exc:
            messagebox.showwarning("无法关联会话", str(exc), parent=self.root)
            return
        self.unbound_session = None
        self.handle_foreground_session(target_session)

    def _establish_session_baseline(
        self,
        session: models.SessionRef,
        *,
        fetch_fn: Any = None,
    ) -> tuple[Optional[str], Optional[str]]:
        """首次关联前先用 cursor=None 读取当前末尾游标，确保关联与有效基线在同一事务内生效。"""
        reader = fetch_fn or collect.fetch_new
        try:
            _, baseline_cursor = reader(session.platform, session.key, None)
        except Exception as exc:
            return None, str(exc) or type(exc).__name__
        if isinstance(baseline_cursor, str) and baseline_cursor != "":
            return baseline_cursor, None
        return None, "读取器未返回有效游标"

    def _unbind_session(self, platform: str, session_key: str) -> None:
        if messagebox.askyesno(
            "确认解绑",
            f"确定要解除会话 ({platform}, {session_key}) 与当前任务的关联吗？",
            parent=self.root,
        ):
            self.store.unbind_session(platform, session_key)
            if (
                self.foreground_session is not None
                and self.foreground_session.platform == platform
                and self.foreground_session.key == session_key
            ):
                self.handle_foreground_session(self.foreground_session)
            else:
                self.render_body()

    def _manual_change(self) -> None:
        if self.current_task_id is None:
            return
        task = self.store.get_task(self.current_task_id)
        if task is None:
            return
        dlg = ManualChangeDialog(self.root, task)
        if not dlg.after_value:
            return
        self.store.record_manual_change(
            int(task["id"]),
            dlg.selected_field,
            dlg.after_value,
            dlg.reason_value,
        )
        self.render_body()

    def _confirm_change(self, change_id: int) -> None:
        self.store.confirm_change(change_id)
        self.render_body()

    def _correct_change(self, ch: dict[str, Any]) -> None:
        field_name = models.FIELD_NAMES.get(ch["field"], ch["field"])
        dlg = CorrectChangeDialog(
            self.root,
            field_name,
            ch["after_text"],
            ch["effective_after"],
        )
        if dlg.corrected_value is None:
            return
        self.store.correct_change(
            int(ch["id"]), dlg.corrected_value, dlg.correction_note
        )
        self.render_body()

    def _withdraw_change(self, change_id: int) -> None:
        note = simpledialog.askstring(
            "撤回记录",
            "请输入撤回说明（可选，留空直接撤回并回退当前字段）：",
            parent=self.root,
        )
        if note is None:
            return
        self.store.withdraw_change(change_id, note)
        self.render_body()


class PlanNoteWindow(FusionWindowMixin, BasePlanNoteWindow):
    pass


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="跨平台方案便签窗口")
    parser.add_argument("--platform", help="前台会话所属平台")
    parser.add_argument("--key", help="前台会话唯一键")
    parser.add_argument("--label", help="前台会话标题")
    parser.add_argument("--link", help="前台会话直达链接")
    parser.add_argument("--link-note", help="无直链时的限制说明")
    parser.add_argument("--empty-reason", help="平台没有具体会话时显示的原因")
    parser.add_argument("--task-id", type=int, help="打开指定任务")
    parser.add_argument("--no-ipc", action="store_true", help="不监听本地 IPC 端口")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    from plannote.daemon import _acquire_mutex
    from plannote.window_manager import WindowManager

    payload = {"action": "open"}
    if args.empty_reason:
        payload = {"action": "clear_session", "reason": args.empty_reason, "platform": args.platform}
    elif args.platform or args.key:
        payload = {"action": "focus", "session": {
            "platform": args.platform, "key": args.key, "label": args.label,
            "link": args.link, "link_note": args.link_note,
        }}
    elif args.task_id is not None:
        payload = {"task_id": args.task_id}
    error = validate_ipc_payload(payload)
    if error:
        raise SystemExit(error)
    if args.no_ipc and (not os.environ.get("CROSS_PLAN_NOTE_DATA") or
                         paths.DATA.resolve() == (Path(os.environ["LOCALAPPDATA"]) / "CrossPlanNote").resolve()):
        raise SystemExit("--no-ipc 需要独立测试数据目录")
    # The window is a separate process from the UI Automation detector (which uses MTA).
    ui_style.enable_dpi_awareness()
    sys.coinit_flags = 2
    import pythoncom
    import ctypes
    ole_ready = False
    mutex = listener = root = None
    try:
        if not args.no_ipc:
            # Keep competing launchers out until the owner has released Tk and the socket.
            deadline = time.monotonic() + 4
            while True:
                mutex = _acquire_mutex(ipc.mutex_name())
                if mutex:
                    break
                if send_focus_command(payload, timeout=0.6):
                    return 0
                if time.monotonic() >= deadline:
                    raise OSError("现有便签未响应，请关闭该实例后重试")
                time.sleep(0.08)
            listener = ipc.Listener(paths.PORT, validate_ipc_payload, reply_timeout=2.5)
        pythoncom.OleInitialize()
        ole_ready = True
        store = store_mod.Store()
        root = tk.Tk()
        root.withdraw()
        manager = WindowManager(root, store, PlanNoteWindow, listener)
        manager.dispatch(payload)
        root.mainloop()
        return 0
    except (OSError, ValueError, tk.TclError, pythoncom.com_error) as exc:
        detail = f"无法打开便签：{exc}"
        if sys.stderr is not None:
            print(detail, file=sys.stderr)
        else:
            messagebox.showerror(paths.WINDOW_TITLE, detail)
        return 2
    finally:
        if listener:
            listener.close()
        if root:
            root.destroy()
        if ole_ready:
            ctypes.windll.ole32.OleUninitialize()
        if mutex:
            mutex.Close()


if __name__ == "__main__":
    raise SystemExit(main())
