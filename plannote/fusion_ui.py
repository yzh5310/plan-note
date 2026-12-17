"""高清纸白/深松绿极简方案便签界面（Noto Sans SC 排版、1.55x 行距、中英智能折行与通透层级）。"""
from __future__ import annotations

import json
import tkinter as tk
from tkinter import messagebox
from typing import Any, Optional

from . import dialogs, models, ui_style, workspace as ws_mod
from .fusion import format_origin
from .ui_style import (
    AMBER_BG,
    AMBER_FG,
    CARD_BG,
    CONFLICT_BG,
    CONFLICT_BORDER,
    DIVIDER,
    DRAFT_ACCENT,
    DRAFT_BG,
    DRAFT_BORDER,
    EMPTY_CARD_BG,
    FOLD_BG,
    FOLD_HOVER,
    GREEN,
    GREEN_DARK,
    INK,
    LINE,
    MUTED,
    PANEL_BG,
    PAPER,
    SAGE_BG,
    SAGE_FG,
    SUBTLE,
    TINT,
    TINT_HOVER,
    dp,
)


class FusionWindowMixin:
    def _s(self, px: float) -> int:
        return dp(px, getattr(self, "_scale", 1.0))

    def _setup_ui(self):
        self._scale = ui_style.dpi_scale(self.root)
        self._font = ui_style.pick_font_family(self.root)
        self._med_font = ui_style.pick_medium_font_family(self.root)
        super()._setup_ui()
        ui_style.configure_ttk_styles(self.root)

        # 隐藏旧版占满首屏的顶栏、两行项目/任务下拉与长绿条（保留对象引用兼容旧测试与逻辑）
        for child in list(self.root.winfo_children()):
            if child is self.canvas.master:
                continue
            if getattr(self, "drag_panel", None) is not None and child is self.drag_panel:
                child.pack_forget()
                continue
            child.pack_forget()

        self._toast_timer = None
        self._quick_open = False
        self._auto_open_ideas = False
        self._summary_jobs = set()

        # ① 极简深松绿顶栏（高清呼吸感）
        self.top_bar = tk.Frame(self.root, bg=GREEN, padx=self._s(14), pady=self._s(8))
        self.top_bar.pack(fill="x", before=self.canvas.master)

        self.sync_dot_btn = tk.Button(
            self.top_bar,
            text="●",
            command=self._show_sync_info,
            bg=GREEN,
            fg="#6ee7b7",
            activebackground=GREEN_DARK,
            activeforeground="#a7f3d0",
            relief="flat",
            borderwidth=0,
            font=(self._font, 10),
            padx=self._s(3),
            pady=0,
            cursor="hand2",
            takefocus=False,
        )
        self.sync_dot_btn.pack(side="left")

        self.title_switch_btn = tk.Button(
            self.top_bar,
            text="方案便签 ▾",
            command=self._open_switcher,
            bg=GREEN,
            fg="white",
            activebackground=GREEN_DARK,
            activeforeground="white",
            relief="flat",
            borderwidth=0,
            anchor="w",
            font=(self._font, 11, "bold"),
            padx=self._s(6),
            pady=self._s(1),
            cursor="hand2",
            takefocus=False,
        )
        self.title_switch_btn.pack(side="left", fill="x", expand=True)

        self.more_btn = tk.Button(
            self.top_bar,
            text="•••",
            command=self._show_more_menu,
            bg=GREEN,
            fg="white",
            activebackground=GREEN_DARK,
            activeforeground="white",
            relief="flat",
            borderwidth=0,
            font=(self._font, 10, "bold"),
            padx=self._s(7),
            pady=self._s(1),
            cursor="hand2",
            takefocus=False,
        )
        self.more_btn.pack(side="right")

        self.top_pin_btn = tk.Button(
            self.top_bar,
            text="已置顶" if self.pinned else "置顶",
            command=self._toggle_pin,
            bg=GREEN,
            fg="#cfe3d7",
            activebackground=GREEN_DARK,
            activeforeground="white",
            relief="flat",
            borderwidth=0,
            font=(self._font, 9),
            padx=self._s(6),
            pady=self._s(1),
            cursor="hand2",
            takefocus=False,
        )
        self.top_pin_btn.pack(side="right", padx=(0, self._s(2)))

        # 轻反馈条（空闲时占 0px）
        self.toast_bar = tk.Frame(self.root, bg=SAGE_BG, padx=self._s(16), pady=self._s(6))
        self.toast_label = tk.Label(
            self.toast_bar,
            text="",
            bg=SAGE_BG,
            fg=SAGE_FG,
            anchor="w",
            justify="left",
            font=(self._med_font, 8),
        )
        self.toast_label.pack(fill="x")

        # ⑤ 吸底工具栏 + 可展开「＋ 随手记」抽屉（打包在 canvas.master 之前，缩窗永不裁切）
        self.bottom_wrap = tk.Frame(self.root, bg=PANEL_BG)
        self.bottom_wrap.pack(side="bottom", fill="x", before=self.canvas.master)
        tk.Frame(self.bottom_wrap, bg=LINE, height=1).pack(fill="x")

        # 随手记抽屉（默认收起）
        self.quick_drawer = tk.Frame(self.bottom_wrap, bg="#f4f0e4", padx=self._s(14), pady=self._s(10))
        q_head = tk.Frame(self.quick_drawer, bg="#f4f0e4")
        q_head.pack(fill="x", pady=(0, self._s(6)))
        tk.Label(q_head, text="随手记一句", bg="#f4f0e4", fg=GREEN, font=(self._font, 9, "bold")).pack(side="left")
        tk.Button(
            q_head,
            text="收起 ✕",
            command=self._toggle_quick_note,
            bg="#f4f0e4",
            fg=MUTED,
            activebackground="#f4f0e4",
            activeforeground=INK,
            relief="flat",
            borderwidth=0,
            font=(self._font, 8),
            cursor="hand2",
            takefocus=False,
        ).pack(side="right")

        q_input_row = tk.Frame(self.quick_drawer, bg="#f4f0e4")
        q_input_row.pack(fill="x")
        quick_wrap, self.quick_entry = ui_style.hairline_entry(q_input_row, scale=self._scale, size=9)
        quick_wrap.pack(side="left", fill="x", expand=True)
        self.quick_entry.bind("<Return>", lambda _: self._save_quick_note())
        self.quick_entry.bind("<Escape>", lambda _: self._toggle_quick_note())
        tk.Button(
            q_input_row,
            text="存到想法",
            command=self._save_quick_note,
            bg=GREEN,
            fg="white",
            activebackground=GREEN_DARK,
            activeforeground="white",
            relief="flat",
            borderwidth=0,
            padx=self._s(13),
            pady=self._s(5),
            font=(self._font, 9, "bold"),
            cursor="hand2",
            takefocus=False,
        ).pack(side="left", padx=(self._s(8), 0))
        tk.Label(
            self.quick_drawer,
            text="回车直接记入下方「我的想法」，后续可一键转为正式方案或下一步",
            bg="#f4f0e4",
            fg=SUBTLE,
            font=(self._font, 8),
            anchor="w",
        ).pack(fill="x", pady=(self._s(5), 0))

        # 底部常驻动作条（温暖发丝边框，告别纯黑外框）
        self.bottom_bar = tk.Frame(self.bottom_wrap, bg=PANEL_BG, padx=self._s(14), pady=self._s(9))
        self.bottom_bar.pack(fill="x")

        self.quick_btn = tk.Button(
            self.bottom_bar,
            text="＋ 随手记",
            command=self._toggle_quick_note,
            bg=GREEN,
            fg="white",
            activebackground=GREEN_DARK,
            activeforeground="white",
            relief="flat",
            borderwidth=0,
            padx=self._s(12),
            pady=self._s(5),
            font=(self._font, 9, "bold"),
            cursor="hand2",
            takefocus=False,
        )
        self.quick_btn.pack(side="left")

        self.assoc_btn = tk.Button(
            self.bottom_bar,
            text="关联其他任务",
            command=self._associate_or_manage,
            bg=TINT,
            fg=GREEN,
            activebackground=TINT_HOVER,
            activeforeground=GREEN_DARK,
            relief="flat",
            borderwidth=0,
            padx=self._s(11),
            pady=self._s(5),
            font=(self._med_font, 9),
            cursor="hand2",
            takefocus=False,
        )
        self.assoc_btn.pack(side="left", padx=(self._s(8), 0))

        self.handoff_btn = None
        self.handoff_wrap = None
        if self.manager:
            self.handoff_wrap, self.handoff_btn = ui_style.hairline_button(
                self.bottom_bar,
                "准备交接",
                self._toggle_handoff,
                scale=self._scale,
                padx=11,
                pady=4,
            )
            self.handoff_wrap.pack(side="right")

        self.body.configure(bg=PAPER, padx=self._s(16), pady=self._s(12))

    def _btn(self, parent: tk.Misc, text: str, cmd: Any, *, filled: bool = False) -> tk.Button:
        return tk.Button(
            parent,
            text=text,
            command=cmd,
            bg=GREEN if filled else TINT,
            fg="white" if filled else GREEN,
            activebackground=GREEN_DARK if filled else TINT_HOVER,
            activeforeground="white" if filled else GREEN_DARK,
            padx=self._s(10),
            pady=self._s(4),
            relief="flat",
            borderwidth=0,
            font=(self._font if filled else self._med_font, 8, "bold" if filled else "normal"),
            cursor="hand2",
            takefocus=False,
        )

    def _toggle_pin(self) -> None:
        super()._toggle_pin()
        if hasattr(self, "top_pin_btn") and self.top_pin_btn.winfo_exists():
            self.top_pin_btn.configure(text="已置顶" if self.pinned else "置顶")

    def _show_toast(self, message: str, *, duration_ms: int = 2600) -> None:
        if not hasattr(self, "toast_bar") or not self.toast_bar.winfo_exists():
            return
        if self._toast_timer is not None:
            try:
                self.root.after_cancel(self._toast_timer)
            except Exception:
                pass
            self._toast_timer = None
        self.toast_label.configure(text=message)
        if not self.toast_bar.winfo_manager():
            self.toast_bar.pack(fill="x", before=self.canvas.master)
        self._toast_timer = self.root.after(duration_ms, self._hide_toast)

    def _hide_toast(self) -> None:
        self._toast_timer = None
        if hasattr(self, "toast_bar") and self.toast_bar.winfo_exists() and self.toast_bar.winfo_manager():
            self.toast_bar.pack_forget()

    def _show_sync_info(self) -> None:
        bound_hint = (
            "当前对话已绑定便签：AI 通过 Hook 自动读取总账，并在有实质变化时顺手写入（带待核对标识）。"
            if self.foreground_session is not None
            else "当前处于浏览模式：点击顶栏标题可按平台和工作空间切换任意便签，或点击平台右上角「方案便签」锁定当前对话。"
        )
        messagebox.showinfo(
            "方案便签同步状态",
            f"{bound_hint}\n\n"
            "· 零后台守护进程，不再调用外部 AI 弹窗\n"
            "· 点击平台右上角按钮才识别会话，绝不自动按目的合并\n"
            "· 任何 AI 写入均带醒目标识，绝不覆盖你已拍板的决定",
            parent=self.root,
        )

    def _show_more_menu(self) -> None:
        menu = tk.Menu(self.root, tearoff=False, bg=CARD_BG, fg=INK, activebackground=TINT, activeforeground=GREEN, font=(self._font, 9))
        menu.add_command(label="切换 / 查找全部便签…", command=self._open_switcher)
        menu.add_command(label="立即刷新", command=self._refresh_all)
        if self.current_task_id is not None:
            task = self.store.get_task(self.current_task_id)
            group = task.get("ledger_group") if task else None
            changes = self.store.list_changes(self.current_task_id)
            pending = [c for c in changes if c["review_state"] == "未经检查" and not c.get("conflict")]
            if pending:
                menu.add_command(label="将全部 AI 新写入标为已核对", command=self._confirm_all_pending)
            menu.add_separator()
            if group:
                menu.add_command(label="管理关联 / 解除", command=self._manage_group)
            else:
                menu.add_command(label="关联其他任务…", command=self._associate)
            menu.add_command(label="手动记录变化（完整框）…", command=self._manual_change)
            if task and task.get("sessions"):
                link = next((s.get("link") for s in task["sessions"] if s.get("link")), None)
                if link:
                    from plannote.window_links import open_link
                    menu.add_command(label="打开原对话链接", command=lambda u=link: open_link(u))
        menu.add_separator()
        menu.add_command(label="＋ 新建独立便签…", command=self._create_task)
        try:
            x = self.more_btn.winfo_rootx() - self._s(120)
            y = self.more_btn.winfo_rooty() + self.more_btn.winfo_height() + self._s(2)
            menu.tk_popup(max(10, x), y)
        finally:
            menu.grab_release()

    def close(self):
        if getattr(self, "_toast_timer", None) is not None:
            try:
                self.root.after_cancel(self._toast_timer)
            except Exception:
                pass
            self._toast_timer = None
        super().close()

    def _on_canvas_resize(self, event):
        super()._on_canvas_resize(event)
        self.session_bar_label.configure(wraplength=max(self._s(260), event.width - self._s(36)))

    def _on_mousewheel(self, event):
        # 允许 TypoBlock 只读卡片透传滚轮；仅保留真正的多行编辑框与下拉框自滚
        if not getattr(event.widget, "_pass_mousewheel", False):
            if event.widget.winfo_class() in ("Text", "Listbox", "TCombobox", "Entry"):
                return
        if event.widget.winfo_toplevel() == self.root:
            content = self.canvas.bbox("all")
            if not content or content[3] - content[1] <= self.canvas.winfo_height():
                self.canvas.yview_moveto(0)
                return "break"
            self.canvas.yview_scroll(-int(event.delta / 120), "units")
            if self.canvas.yview()[0] < 0:
                self.canvas.yview_moveto(0)
            return "break"

    def _poll_store_updates(self) -> None:
        try:
            if self._quick_open and self.root.focus_get() is self.quick_entry:
                self._store_timer = self.root.after(800, self._poll_store_updates)
                return
        except Exception:
            pass
        super()._poll_store_updates()

    def apply_session(self, session, bound):
        if bound is None:
            self.store.ensure_independent(session)
            bound = self.store.get_session(session.platform, session.key)
        return super().apply_session(session, bound)

    def _current_store_signature(self):
        if self.current_task_id is None:
            if hasattr(self.store, "overview_signature"):
                return self.store.overview_signature()
            return ("none", len(self.projects), len(self.tasks))
        return super()._current_store_signature()

    def _task_signature(self, task, changes):
        group = task.get("ledger_group")
        ideas = self.store.list_ideas(task["id"])
        return (
            task["id"],
            task["updated_at"],
            *(task[f] for f in models.FIELDS),
            tuple((c["id"], c["review_state"], c.get("corrected_after"), c.get("conflict")) for c in changes),
            group.get("summary_json") if group else "",
            group.get("summary_error") if group else "",
            len(ideas),
            ideas[0]["id"] if ideas else 0,
        )

    def _update_top_bar(self, task: Optional[dict[str, Any]], group: Optional[dict[str, Any]]) -> None:
        if not hasattr(self, "title_switch_btn") or not self.title_switch_btn.winfo_exists():
            return
        if task is None:
            self.title_switch_btn.configure(text="方案便签 · 切换或查找 ▾")
            self.sync_dot_btn.configure(fg="#a8b8b0")
            if self.bottom_wrap.winfo_manager():
                self.bottom_wrap.pack_forget()
            return
        if not self.bottom_wrap.winfo_manager():
            self.bottom_wrap.pack(side="bottom", fill="x", before=self.canvas.master)
        raw_title = group["title"] if group else task["title"]
        prefix = "共同 · " if group else ""
        short = ws_mod.clean_display_title(raw_title, fallback=f"便签 #{task['id']}", max_len=28)
        self.title_switch_btn.configure(text=f"{prefix}{short} ▾")
        is_live = self.foreground_session is not None
        self.sync_dot_btn.configure(fg="#6ee7b7" if is_live else "#b7c9c0")
        self.quick_btn.configure(state="normal", bg=GREEN, fg="white")
        self.assoc_btn.configure(
            text="管理关联 / 解除" if group else "关联其他任务",
            state="normal",
        )
        if self.handoff_btn is not None:
            self.handoff_btn.configure(state="normal", bg=CARD_BG, fg=INK)

    def _text(self, parent, value, muted=False, *, size=9, bold=False, inset=64):
        lbl = self._label(
            parent,
            str(value),
            size=size,
            color=MUTED if muted else INK,
            bold=bold,
            inset=inset,
        )
        lbl.pack(anchor="w", fill="x", pady=self._s(2))
        return lbl

    def _content_width_px(self, inset_logical: int = 72) -> int:
        cw = self.canvas.winfo_width()
        if cw <= 10:
            cw = self._s(500)
        return max(self._s(220), cw - self._s(inset_logical))

    def _add_fold_row(self, container: tk.Frame, title: str, subtitle: str, build, *, expanded: bool = False, show_divider: bool = True) -> None:
        if show_divider:
            tk.Frame(container, bg=DIVIDER, height=1).pack(fill="x", padx=self._s(12))
        row_box = tk.Frame(container, bg=FOLD_BG)
        row_box.pack(fill="x")

        head = tk.Frame(row_box, bg=FOLD_BG, padx=self._s(13), pady=self._s(9), cursor="hand2")
        head.pack(fill="x")
        title_lbl = tk.Label(head, text="▸  " + title, bg=FOLD_BG, fg=GREEN, font=(self._med_font, 9), anchor="w", cursor="hand2")
        title_lbl.pack(side="left")
        if subtitle:
            sub_lbl = tk.Label(head, text=subtitle, bg=FOLD_BG, fg=SUBTLE, font=(self._font, 8), anchor="e", cursor="hand2")
            sub_lbl.pack(side="right")
        else:
            sub_lbl = None

        content_wrap = tk.Frame(row_box, bg=CARD_BG, padx=self._s(13), pady=self._s(9))
        top_div = tk.Frame(row_box, bg=DIVIDER, height=1)
        ready = [False]

        def toggle(_event=None):
            if content_wrap.winfo_manager():
                content_wrap.pack_forget()
                top_div.pack_forget()
                title_lbl.configure(text="▸  " + title)
            else:
                if not ready[0]:
                    build(content_wrap)
                    ready[0] = True
                top_div.pack(fill="x")
                content_wrap.pack(fill="x")
                title_lbl.configure(text="▾  " + title)

        def on_enter(_e):
            head.configure(bg=FOLD_HOVER)
            title_lbl.configure(bg=FOLD_HOVER)
            if sub_lbl:
                sub_lbl.configure(bg=FOLD_HOVER)

        def on_leave(_e):
            head.configure(bg=FOLD_BG)
            title_lbl.configure(bg=FOLD_BG)
            if sub_lbl:
                sub_lbl.configure(bg=FOLD_BG)

        for w in (head, title_lbl, *([sub_lbl] if sub_lbl else [])):
            w.bind("<Button-1>", toggle)
            w.bind("<Enter>", on_enter)
            w.bind("<Leave>", on_leave)

        if expanded:
            toggle()

    def _fold(self, parent, title, subtitle, build, *, expanded: bool = False):
        card = tk.Frame(parent, bg=FOLD_BG, highlightbackground=LINE, highlightthickness=1)
        card.pack(fill="x", pady=(0, self._s(8)))
        self._add_fold_row(card, title, subtitle, build, expanded=expanded, show_divider=False)

    def render_body(self):
        for child in self.body.winfo_children():
            child.destroy()
        self._labels.clear()
        if self.manager:
            self.drag_panel.reset()
            self.drag_panel.pack_forget()

        if self.current_task_id is None:
            self.manual_btn.configure(state="disabled")
            self._update_top_bar(None, None)
            self.project_combo.set("")
            self.task_combo.set("")
            self._render_empty_with_recent()
            self._last_store_sig = self._current_store_signature()
            return

        task = self.store.get_task(self.current_task_id)
        if not task:
            self._last_store_sig = ("missing", self.current_task_id)
            self._update_top_bar(None, None)
            return

        self.manual_btn.configure(state="normal")
        group = task.get("ledger_group")
        changes = self.store.list_changes(task["id"])
        ideas = self.store.list_ideas(task["id"])
        self._last_store_sig = self._task_signature(task, changes)
        self._update_top_bar(task, group)

        # ── 1) 通透无框身份行（直接落于纸面，告别框套框） ──
        _, plat_label, _, ws_label = ws_mod.classify_task_bucket(task)
        visible_draft_fields = 0
        for fk in models.FIELDS:
            latest_f = next(
                (c for c in reversed(changes) if c["field"] == fk and c["review_state"] != "已撤回" and not c.get("conflict")),
                None,
            )
            if latest_f and latest_f["review_state"] == "未经检查":
                visible_draft_fields += 1

        strip = tk.Frame(self.body, bg=PAPER)
        strip.pack(fill="x", pady=(0, self._s(10)))
        if group:
            member_titles = " ＋ ".join(
                ws_mod.clean_display_title(m["title"], max_len=16)
                for m in group["members"]
                if not m["left_at"]
            )
            ident_text = f"共同总账  ·  {member_titles}"
        else:
            ident_text = f"{plat_label}  ·  {ws_label}  ·  #{task['id']}"
        tk.Label(strip, text=ident_text, bg=PAPER, fg=MUTED, font=(self._font, 8), anchor="w").pack(side="left", fill="x", expand=True)

        if visible_draft_fields > 0:
            tk.Button(
                strip,
                text=f"全部已核对 ({visible_draft_fields})",
                command=self._confirm_all_pending,
                bg=AMBER_BG,
                fg=AMBER_FG,
                activebackground="#f8e0b2",
                activeforeground=AMBER_FG,
                relief="flat",
                borderwidth=0,
                padx=self._s(9),
                pady=self._s(2),
                font=(self._med_font, 8),
                cursor="hand2",
                takefocus=False,
            ).pack(side="right")

        # ── 2) 共同总账汇总（仅有有效汇总时展示） ──
        if group and group.get("summary_json") and group.get("summary_revision") == group.get("revision"):
            sum_card = tk.Frame(self.body, bg=SAGE_BG, highlightbackground="#bdd5c6", highlightthickness=1)
            sum_card.pack(fill="x", pady=(0, self._s(10)))
            tk.Frame(sum_card, bg=GREEN, width=max(3, self._s(3))).pack(side="left", fill="y")
            sum_in = tk.Frame(sum_card, bg=SAGE_BG, padx=self._s(12), pady=self._s(9))
            sum_in.pack(side="left", fill="both", expand=True)
            tk.Label(sum_in, text="共同总账汇总 · AI 整理，不代表方案已批准", bg=SAGE_BG, fg=SAGE_FG, font=(self._med_font, 8)).pack(anchor="w", pady=(0, self._s(4)))
            ui_style.TypoBlock(
                sum_in,
                json.loads(group["summary_json"])["summary"],
                size=9,
                color=INK,
                bg=SAGE_BG,
                initial_width=self._content_width_px(76),
                scale=self._scale,
            ).pack(fill="x")

        # ── 3) 动态待拍板区（有冲突/分歧时高亮置顶，无分歧占 0px） ──
        if group and (group["conflicts"] or group["initial_conflicts"]):
            conflict_count = len(group["conflicts"]) + len(group["initial_conflicts"])
            warn_card = tk.Frame(self.body, bg=CONFLICT_BG, highlightbackground=CONFLICT_BORDER, highlightthickness=1)
            warn_card.pack(fill="x", pady=(0, self._s(10)))
            tk.Frame(warn_card, bg=DRAFT_ACCENT, width=max(3, self._s(3))).pack(side="left", fill="y")
            w_in = tk.Frame(warn_card, bg=CONFLICT_BG, padx=self._s(12), pady=self._s(10))
            w_in.pack(side="left", fill="both", expand=True)
            tk.Label(
                w_in,
                text=f"● 待你拍板（{conflict_count} 条分歧 · 未覆盖现有总账）",
                bg=CONFLICT_BG,
                fg=AMBER_FG,
                font=(self._font, 9, "bold"),
            ).pack(anchor="w", pady=(0, self._s(5)))
            for conflict in group["initial_conflicts"]:
                fname = models.FIELD_NAMES[conflict["field"]]
                lines = "\n".join(f"【{ws_mod.clean_display_title(n, max_len=20)}】{v}" for n, v in conflict["variants"])
                ui_style.TypoBlock(
                    w_in, f"{fname} · 原账说法不同：\n{lines}", size=9, bg=CONFLICT_BG,
                    initial_width=self._content_width_px(78), scale=self._scale,
                ).pack(fill="x", pady=(0, self._s(4)))
                self._btn(w_in, f"拍板「{fname}」", lambda fk=conflict["field"]: self._edit_field(fk)).pack(anchor="w", pady=(0, self._s(6)))
            for c in group["conflicts"]:
                fname = models.FIELD_NAMES[c["field"]]
                ui_style.TypoBlock(
                    w_in, f"{fname} 候选：{c['effective_after']}\n来源：{format_origin(c)}", size=9, bg=CONFLICT_BG,
                    initial_width=self._content_width_px(78), scale=self._scale,
                ).pack(fill="x", pady=(0, self._s(4)))
                row_btn = tk.Frame(w_in, bg=CONFLICT_BG)
                row_btn.pack(fill="x", pady=(0, self._s(4)))
                self._btn(row_btn, "采用这条候选", lambda cid=c["id"]: self._confirm_change(cid), filled=True).pack(side="left", padx=(0, self._s(6)))
                self._btn(row_btn, "撤回候选", lambda cid=c["id"]: self._withdraw_change(cid)).pack(side="left")

        # ── 4) 核心三件套（任务目的 / 当前方案 / 下一步）直达首屏 ──
        for field_key in models.FIELDS:
            self._render_field_card(task, group, changes, field_key)

        # ── 5) 统一柔和折叠卡片组（演变记录 / 来源旧史 / 我的想法，合并为 1 块清爽分组列表） ──
        fold_group = tk.Frame(self.body, bg=FOLD_BG, highlightbackground=LINE, highlightthickness=1)
        fold_group.pack(fill="x", pady=(self._s(4), self._s(2)))

        ev_title = f"{'共同演变记录' if group else '演变记录'} ({len(changes)})"
        self._add_fold_row(
            fold_group,
            ev_title,
            "点击单条查看前后对比",
            lambda parent, chs=list(reversed(changes)): self._build_history_list(parent, chs),
            show_divider=False,
        )

        histories = self.store.historical_accounts(task["id"])
        archives = self.store.legacy_records(task["id"])
        src_sub = f"{len(task['sessions'])} 个会话" + (f" · {len(histories)} 份旧史" if histories else "") + (" · 含旧版归档" if archives else "")
        self._add_fold_row(
            fold_group,
            "来源与关联旧史",
            src_sub,
            lambda parent, t=task, g=group, h=histories, a=archives: self._build_sources_and_history(parent, t, g, h, a),
            show_divider=True,
        )

        open_ideas = bool(getattr(self, "_auto_open_ideas", False))
        self._auto_open_ideas = False
        self._add_fold_row(
            fold_group,
            f"我的想法 ({len(ideas)})",
            "随手记灵感 · 可转方案",
            lambda parent, id_list=ideas: self._build_ideas_list(parent, id_list),
            expanded=open_ideas,
            show_divider=True,
        )

    def _render_empty_with_recent(self) -> None:
        """无会话/未自动锁定时：干净直达最近有内容的便签。"""
        all_items = self.store.list_tasks_enriched()
        if not all_items:
            self._text(self.body, "还没有任何方案便签。回到 Codex 或 Antigravity 点右上角「方案便签」即可开始。", muted=True)
            return

        has_content = [
            t for t in all_items
            if (t.get("purpose") or "").strip() or (t.get("plan") or "").strip() or (t.get("next") or "").strip() or int(t.get("change_count") or 0) > 0
        ]
        blanks = [t for t in all_items if t not in has_content]

        has_content.sort(
            key=lambda x: (
                1 if x.get("last_by_ai") or x.get("pending_count") else 0,
                str(x.get("sort_updated_at") or ""),
                int(x.get("id") or 0),
            ),
            reverse=True,
        )
        blanks.sort(key=lambda x: (str(x.get("sort_updated_at") or ""), int(x.get("id") or 0)), reverse=True)

        tk.Label(
            self.body,
            text="最近有内容的便签（点一下直接打开）",
            bg=PAPER,
            fg=GREEN,
            font=(self._font, 10, "bold"),
            anchor="w",
        ).pack(fill="x", pady=(0, self._s(8)))

        if not has_content:
            self._text(self.body, "暂无已记录内容的便签，可展开下方空白便签或点顶栏切换。", muted=True, size=9)
        else:
            for t in has_content[:8]:
                self._render_recent_card(self.body, t)

        if blanks:
            self._fold(
                self.body,
                f"空白便签（暂无记录 · {len(blanks)}）",
                "点击展开",
                lambda parent, bs=blanks[:12]: [self._render_recent_card(parent, item) for item in bs],
            )

    def _render_recent_card(self, parent: tk.Frame, t: dict[str, Any]) -> None:
        tid = int(t["id"])
        has_pending = bool(t.get("pending_count"))
        accent = DRAFT_ACCENT if has_pending else GREEN
        card = tk.Frame(
            parent,
            bg=CARD_BG,
            highlightbackground=DRAFT_BORDER if has_pending else LINE,
            highlightthickness=1,
            cursor="hand2",
        )
        card.pack(fill="x", pady=(0, self._s(7)))
        tk.Frame(card, bg=accent, width=max(3, self._s(3))).pack(side="left", fill="y")
        inner = tk.Frame(card, bg=CARD_BG, padx=self._s(12), pady=self._s(9), cursor="hand2")
        inner.pack(side="left", fill="both", expand=True)

        top = tk.Frame(inner, bg=CARD_BG, cursor="hand2")
        top.pack(fill="x")
        title_lbl = tk.Label(
            top,
            text=ws_mod.clean_display_title(t.get("title"), fallback=f"便签 #{tid}", max_len=36),
            bg=CARD_BG,
            fg=INK,
            font=(self._font, 10, "bold"),
            anchor="w",
            cursor="hand2",
        )
        title_lbl.pack(side="left", fill="x", expand=True)
        if has_pending:
            badge = tk.Label(
                top,
                text="AI 待核对",
                bg=AMBER_BG,
                fg=AMBER_FG,
                padx=self._s(6),
                pady=self._s(1),
                font=(self._med_font, 8),
                cursor="hand2",
            )
            badge.pack(side="right")
        else:
            badge = None

        rel = ws_mod.format_relative_time(t.get("sort_updated_at") or t.get("updated_at"))
        meta_parts = [f"{t.get('platform_label', '')} · {t.get('workspace_label', '')}", f"#{tid}"]
        if rel:
            meta_parts.append(rel)
        meta_lbl = tk.Label(inner, text="  ·  ".join(meta_parts), bg=CARD_BG, fg=SUBTLE, font=(self._font, 8), anchor="w", cursor="hand2")
        meta_lbl.pack(fill="x", pady=(self._s(3), 0))

        preview = ""
        for fk in ("plan", "purpose", "next"):
            v = (t.get(fk) or "").strip()
            if v:
                preview = ws_mod._truncate_visual(" ".join(v.splitlines()), 60)
                break
        prev_lbl = None
        if preview:
            prev_lbl = tk.Label(inner, text=preview, bg=CARD_BG, fg=MUTED, font=(self._font, 9), anchor="w", cursor="hand2")
            prev_lbl.pack(fill="x", pady=(self._s(3), 0))

        for w in (card, inner, top, title_lbl, meta_lbl, *([badge] if badge else []), *([prev_lbl] if prev_lbl else [])):
            w.bind("<Button-1>", lambda _e, task_id=tid: self.select_task_by_id(task_id))

    def _render_field_card(self, task: dict[str, Any], group: Optional[dict[str, Any]], changes: list[dict[str, Any]], field_key: str) -> None:
        field_name = models.FIELD_NAMES[field_key]
        raw_val = (task.get(field_key) or "").strip()
        latest = next(
            (c for c in reversed(changes) if c["field"] == field_key and c["review_state"] != "已撤回" and not c.get("conflict")),
            None,
        )
        is_draft = bool(latest and latest["review_state"] == "未经检查")

        if is_draft:
            bg, border, accent = DRAFT_BG, DRAFT_BORDER, DRAFT_ACCENT
            badge_text, badge_bg, badge_fg = "AI 新写入", AMBER_BG, AMBER_FG
        elif raw_val:
            bg, border, accent = CARD_BG, LINE, GREEN
            if latest and latest["review_state"] in ("已确认", "已修正"):
                badge_text, badge_bg, badge_fg = "已拍板", SAGE_BG, SAGE_FG
            elif group:
                badge_text, badge_bg, badge_fg = "原账汇集", TINT, GREEN
            else:
                badge_text, badge_bg, badge_fg = "已记录", TINT, GREEN
        else:
            bg, border, accent = EMPTY_CARD_BG, "#e5dfd2", "#dad3c4"
            badge_text, badge_bg, badge_fg = "", bg, MUTED

        card = tk.Frame(self.body, bg=bg, highlightbackground=border, highlightthickness=1)
        card.pack(fill="x", pady=(0, self._s(8)))
        tk.Frame(card, bg=accent, width=max(3, self._s(3))).pack(side="left", fill="y")

        inner = tk.Frame(card, bg=bg, padx=self._s(14), pady=self._s(9))
        inner.pack(side="left", fill="both", expand=True)

        head = tk.Frame(inner, bg=bg)
        head.pack(fill="x", pady=(0, self._s(5)))
        tk.Label(head, text=field_name, bg=bg, fg=GREEN, font=(self._font, 10, "bold")).pack(side="left")
        if badge_text:
            tk.Label(
                head,
                text=badge_text,
                bg=badge_bg,
                fg=badge_fg,
                padx=self._s(7),
                pady=self._s(1),
                font=(self._med_font, 8),
            ).pack(side="left", padx=(self._s(8), 0))

        # 右侧就地快捷操作
        tk.Button(
            head,
            text="编辑" if raw_val else "填写",
            command=lambda fk=field_key: self._edit_field(fk),
            bg=bg,
            fg=MUTED,
            activebackground=TINT,
            activeforeground=GREEN,
            relief="flat",
            borderwidth=0,
            padx=self._s(6),
            pady=self._s(1),
            font=(self._font, 8),
            cursor="hand2",
            takefocus=False,
        ).pack(side="right")

        if is_draft and latest is not None:
            tk.Button(
                head,
                text="✓ 确认",
                command=lambda cid=int(latest["id"]): self._confirm_single(cid, field_name),
                bg=GREEN,
                fg="white",
                activebackground=GREEN_DARK,
                activeforeground="white",
                relief="flat",
                borderwidth=0,
                padx=self._s(8),
                pady=self._s(2),
                font=(self._font, 8, "bold"),
                cursor="hand2",
                takefocus=False,
            ).pack(side="right", padx=(0, self._s(4)))

        # 极简单行底脚 + 动态展开/收起按钮（随窗口缩放自动显隐）
        foot_parts: list[str] = []
        if latest:
            rel = ws_mod.format_relative_time(latest.get("created_at"))
            if rel:
                foot_parts.append(rel)
            if group and latest.get("source_label") and latest["source_label"] != task["title"]:
                foot_parts.append("来自 " + ws_mod.clean_display_title(latest["source_label"], max_len=16))
        elif group and raw_val:
            foot_parts.append("原账汇集 · 待核对")

        foot = tk.Frame(inner, bg=bg)
        toggle_btn: Optional[tk.Button] = None

        def _sync_foot(is_trunc: bool) -> None:
            if toggle_btn is not None:
                if is_trunc:
                    if not toggle_btn.winfo_manager():
                        toggle_btn.pack(side="right")
                else:
                    if toggle_btn.winfo_manager():
                        toggle_btn.pack_forget()
            if foot_parts or is_trunc:
                if not foot.winfo_manager():
                    foot.pack(fill="x", pady=(self._s(5), 0))
            else:
                if foot.winfo_manager():
                    foot.pack_forget()

        # 高清排版正文（1.55x 行距 + 中英智能折行 + 按真实行数精准收起，确保三件套一屏全见）
        typo: Optional[ui_style.TypoBlock] = None
        if raw_val:
            formatted = ui_style.format_structured_points(raw_val)
            max_lines = 6 if field_key == "plan" else 3
            typo = ui_style.TypoBlock(
                inner,
                formatted,
                size=10,
                color=INK,
                bg=bg,
                max_lines=max_lines,
                initial_width=self._content_width_px(76),
                scale=self._scale,
                on_truncation_change=_sync_foot,
            )
            typo.pack(fill="x")
        else:
            tk.Label(
                inner,
                text="暂无 · 点右上角「填写」，或等当前 AI 顺手同步",
                bg=bg,
                fg=SUBTLE,
                font=(self._font, 9),
                anchor="w",
            ).pack(fill="x", pady=(self._s(2), self._s(2)))

        if foot_parts:
            tk.Label(foot, text=" · ".join(foot_parts), bg=bg, fg=SUBTLE, font=(self._font, 8), anchor="w").pack(side="left")
        if typo is not None:
            toggle_btn = tk.Button(
                foot,
                text="展开全文 ▾",
                bg=bg,
                fg=GREEN,
                activebackground=TINT,
                activeforeground=GREEN_DARK,
                relief="flat",
                borderwidth=0,
                font=(self._med_font, 8),
                cursor="hand2",
                takefocus=False,
            )

            def _toggle_expand(tb=typo, btn=toggle_btn):
                nxt = not tb.is_expanded
                tb.set_expanded(nxt)
                btn.configure(text="收起 ▴" if nxt else "展开全文 ▾")

            toggle_btn.configure(command=_toggle_expand)
        _sync_foot(bool(typo and typo.is_truncated))

    def _build_history_list(self, parent: tk.Frame, changes: list[dict[str, Any]]) -> None:
        if not changes:
            self._text(parent, "暂无新增演变记录。", muted=True, size=9, inset=76)
            return
        for c in changes:
            self._render_compact_change_row(parent, c)

    def _render_compact_change_row(self, parent: tk.Frame, ch: dict[str, Any]) -> None:
        cid = int(ch["id"])
        box = tk.Frame(parent, bg=CARD_BG, highlightbackground=DIVIDER, highlightthickness=1)
        box.pack(fill="x", pady=(0, self._s(6)))

        summary_row = tk.Frame(box, bg=CARD_BG, padx=self._s(9), pady=self._s(6), cursor="hand2")
        summary_row.pack(fill="x")
        fname = models.FIELD_NAMES.get(ch["field"], ch["field"])
        rel = ws_mod.format_relative_time(ch.get("created_at"))
        after_one_line = ws_mod.clean_display_title(ch.get("effective_after") or ch.get("after_text"), max_len=28)

        arrow_lbl = tk.Label(summary_row, text="▸", bg=CARD_BG, fg=SUBTLE, font=(self._font, 8), cursor="hand2")
        arrow_lbl.pack(side="left", padx=(0, self._s(5)))
        text_lbl = tk.Label(
            summary_row,
            text=f"[{fname}] {after_one_line}",
            bg=CARD_BG,
            fg=MUTED if ch["review_state"] == "已撤回" else INK,
            font=(self._med_font if ch["review_state"] != "已撤回" else self._font, 9),
            anchor="w",
            cursor="hand2",
        )
        text_lbl.pack(side="left", fill="x", expand=True)
        meta_lbl = tk.Label(
            summary_row,
            text=f"{ch['review_state']} · {rel}",
            bg=CARD_BG,
            fg=AMBER_FG if ch["review_state"] == "未经检查" else SUBTLE,
            font=(self._font, 8),
            cursor="hand2",
        )
        meta_lbl.pack(side="right")

        detail = tk.Frame(box, bg="#fbf9f2", padx=self._s(11), pady=self._s(8))
        built = [False]

        def toggle(_event=None):
            if detail.winfo_manager():
                detail.pack_forget()
                arrow_lbl.configure(text="▸")
            else:
                if not built[0]:
                    before_str = ch.get("before_text") or "（空）"
                    ui_style.TypoBlock(
                        detail, f"原值：{before_str}", size=8, color=MUTED, bg="#fbf9f2",
                        initial_width=self._content_width_px(108), scale=self._scale,
                    ).pack(fill="x", pady=(0, self._s(3)))
                    ui_style.TypoBlock(
                        detail, f"新值：{ch.get('effective_after') or ch.get('after_text')}", size=9, color=INK, bg="#fbf9f2",
                        initial_width=self._content_width_px(108), scale=self._scale,
                    ).pack(fill="x", pady=(0, self._s(3)))
                    self._text(detail, f"原因：{ch.get('reason') or '未说明'}", muted=True, size=8, inset=108)
                    self._text(detail, f"来源：{format_origin(ch)} · {ch.get('created_at', '')}", muted=True, size=8, inset=108)
                    if ch.get("quote"):
                        self._text(detail, f"原话：「{ch['quote']}」", muted=True, size=8, inset=108)
                    acts = tk.Frame(detail, bg="#fbf9f2")
                    acts.pack(fill="x", pady=(self._s(6), 0))
                    if ch["review_state"] == "未经检查":
                        self._btn(acts, "确认", lambda i=cid: self._confirm_change(i), filled=True).pack(side="left", padx=(0, self._s(6)))
                    if ch["review_state"] != "已撤回":
                        self._btn(acts, "修正", lambda c_obj=ch: self._correct_change(c_obj)).pack(side="left", padx=(0, self._s(6)))
                        self._btn(acts, "撤回", lambda i=cid: self._withdraw_change(i)).pack(side="left")
                    built[0] = True
                detail.pack(fill="x")
                arrow_lbl.configure(text="▾")

        for w in (summary_row, arrow_lbl, text_lbl, meta_lbl):
            w.bind("<Button-1>", toggle)

    def _build_sources_and_history(self, parent: tk.Frame, task: dict[str, Any], group: Optional[dict[str, Any]], histories: list[dict[str, Any]], archives: list[dict[str, Any]]) -> None:
        if group:
            self._text(parent, "关联分界：" + group["created_at"], muted=True, size=8, inset=84)
        if not task.get("sessions"):
            self._text(parent, "手动便签（未绑定对话会话）", muted=True, size=8, inset=84)
        else:
            for s in task["sessions"]:
                plat_name = models.PLATFORM_NAMES.get(s["platform"], s["platform"])
                ws_path = ws_mod.resolve_session_workspace(s["platform"], s["session_key"], s.get("workspace"))
                ws_part = f" · 工作空间：{ws_path}" if ws_path else ""
                self._text(parent, f"{plat_name} · {ws_mod.clean_display_title(s.get('label') or s['session_key'], max_len=40)}{ws_part}", size=8, inset=84)
                row = tk.Frame(parent, bg=CARD_BG)
                row.pack(fill="x", pady=(self._s(2), self._s(6)))
                if s.get("link"):
                    from plannote.window_links import open_link
                    self._btn(row, "打开原对话", lambda url=s["link"]: open_link(url)).pack(side="left", padx=(0, self._s(6)))
                self._btn(row, "复制会话 ID", lambda k=s["session_key"]: self._copy_small(k, "已复制会话 ID")).pack(side="left")

        for original in histories:
            label = f"{ws_mod.clean_display_title(original['title'], max_len=28)} · 关联前旧史"

            def build_hist(p_frame, orig=original):
                self._text(p_frame, "关联分界：" + orig["boundary"], muted=True, size=8, inset=98)
                for f in models.FIELDS:
                    self._text(p_frame, models.FIELD_NAMES[f] + "：" + (orig.get(f) or "暂无"), size=8, inset=98)
                for c in reversed(orig["history"]):
                    self._readonly_change(p_frame, c)
                for legacy in self.store.legacy_records(orig["id"]):
                    self._render_legacy(p_frame, legacy)
                for c in reversed(orig.get("shared_history", [])):
                    self._readonly_change(p_frame, c)

            self._fold(parent, label, "只读快照", build_hist)

        if archives:
            self._fold(
                parent,
                "原 Codex 便签完整历史与想法（只读）",
                f"{len(archives)} 份归档",
                lambda p_frame, archs=archives: [self._render_legacy(p_frame, a) for a in archs],
            )

    def _build_ideas_list(self, parent: tk.Frame, ideas: list[dict[str, Any]]) -> None:
        if not ideas:
            self._text(parent, "暂无随手记想法。点底部「＋ 随手记」可快速记下一句灵感。", muted=True, size=8, inset=84)
            return
        for item in ideas:
            iid = int(item["id"])
            box = tk.Frame(parent, bg="#fbf9f2", padx=self._s(10), pady=self._s(8), highlightbackground=DIVIDER, highlightthickness=1)
            box.pack(fill="x", pady=(0, self._s(6)))
            ui_style.TypoBlock(
                box, item["content"], size=9, color=INK, bg="#fbf9f2",
                initial_width=self._content_width_px(108), scale=self._scale,
            ).pack(fill="x")
            row = tk.Frame(box, bg="#fbf9f2")
            row.pack(fill="x", pady=(self._s(4), 0))
            tk.Label(row, text=ws_mod.format_relative_time(item.get("created_at")), bg="#fbf9f2", fg=SUBTLE, font=(self._font, 8)).pack(side="left")
            tk.Button(
                row,
                text="删除",
                command=lambda x=iid: self._delete_idea(x),
                bg="#fbf9f2",
                fg=MUTED,
                activebackground="#fbf9f2",
                activeforeground="#b91c1c",
                relief="flat",
                borderwidth=0,
                font=(self._font, 8),
                cursor="hand2",
                takefocus=False,
            ).pack(side="right")
            tk.Button(
                row,
                text="转为下一步",
                command=lambda x=iid: self._promote_idea(x, "next"),
                bg=TINT,
                fg=GREEN,
                activebackground=TINT_HOVER,
                relief="flat",
                borderwidth=0,
                padx=self._s(7),
                pady=self._s(1),
                font=(self._font, 8),
                cursor="hand2",
                takefocus=False,
            ).pack(side="right", padx=(0, self._s(5)))
            tk.Button(
                row,
                text="转为方案",
                command=lambda x=iid: self._promote_idea(x, "plan"),
                bg=TINT,
                fg=GREEN,
                activebackground=TINT_HOVER,
                relief="flat",
                borderwidth=0,
                padx=self._s(7),
                pady=self._s(1),
                font=(self._font, 8),
                cursor="hand2",
                takefocus=False,
            ).pack(side="right", padx=(0, self._s(5)))

    def _copy_small(self, text: str, feedback: str) -> None:
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self._show_toast("✓ " + feedback)
        except Exception:
            self._show_toast("剪贴板暂不可用")

    def _readonly_change(self, parent, c):
        self._text(
            parent,
            f"{c['created_at']} · {models.FIELD_NAMES[c['field']]} · {c['review_state']}\n"
            f"{c['effective_after']}\n为什么改：{c.get('reason') or '未说明'}\n来源：{format_origin(c)}",
            size=8,
            inset=98,
        )

    def _render_legacy(self, parent, payload):
        note = payload["note"]
        try:
            state = json.loads(note["state"] or "{}")
        except (ValueError, TypeError):
            self._text(parent, "旧版原文：" + str(note["state"]), size=8, inset=98)
            return
        self._text(parent, note["label"] + (" · 已停止跟踪" if not note.get("enabled", 1) else ""), bold=True, size=8, inset=98)
        for goal in state.get("goals", []):
            self._text(parent, "原目的：" + goal.get("purpose", "待明确"), size=8, inset=98)
            if goal.get("decision"):
                self._text(parent, "待决定：" + json.dumps(goal["decision"], ensure_ascii=False), size=8, inset=98)
            for plan in goal.get("plans", []):
                for p in [*plan.get("previous_versions", []), plan]:
                    self._text(
                        parent,
                        f"{p.get('status', '')} · {p.get('kind', '方案')}\n{p.get('text', '')}\n"
                        f"为什么改：{p.get('reason') or '未说明'}\n原话：{p.get('source', {}).get('quote', '')}\n轮次：{p.get('source', {}).get('turn', '')}",
                        muted=True,
                        size=8,
                        inset=98,
                    )
        for idea in payload.get("ideas", []):
            self._text(parent, "原想法：" + idea.get("title", "") + "\n" + idea.get("body", ""), size=8, inset=98)
        if note.get("draft"):
            self._text(parent, "原版尚未整理的草稿（保留）：" + note["draft"], muted=True, size=8, inset=98)

    # ------------------------------------------------------------------
    # 交互动作
    # ------------------------------------------------------------------
    def _open_switcher(self) -> None:
        dialogs.ClassifiedNoteDialog(
            self.root,
            self.store,
            mode="switch",
            current_task_id=self.current_task_id,
            on_select=lambda tid: self.select_task_by_id(tid),
            on_create_task=self._create_task,
        )

    def _associate_or_manage(self) -> None:
        if self.current_task_id is None:
            self._open_switcher()
            return
        group = self.store.group_for(self.current_task_id)
        if group:
            self._manage_group()
        else:
            self._associate()

    def _associate(self):
        if self.current_task_id is None:
            return
        dialogs.ClassifiedNoteDialog(
            self.root,
            self.store,
            mode="associate",
            source_task_id=self.current_task_id,
            on_associated=lambda _gid: (self._refresh_all(), self._show_toast("✓ 已建立共同总账")),
        )

    def _summarize(self, gid):
        return

    def _manage_group(self):
        group = self.store.group_for(self.current_task_id)
        if not group:
            return
        dlg = tk.Toplevel(self.root)
        dlg.title("管理关联 · 解除保留共同历史及当前快照")
        dlg.configure(bg=PAPER)
        dlg.minsize(self._s(420), self._s(220))
        dialogs._center_over(dlg, self.root, 480, 290)

        head = tk.Frame(dlg, bg=GREEN, padx=self._s(16), pady=self._s(10))
        head.pack(fill="x")
        tk.Label(head, text="管理共同总账成员", bg=GREEN, fg="white", font=(self._font, 10, "bold")).pack(anchor="w")
        tk.Label(head, text="解除后保留原旧史、共同历史与当前快照，互不继续影响", bg=GREEN, fg="#cfe3d7", font=(self._font, 8)).pack(anchor="w", pady=(self._s(2), 0))

        body = tk.Frame(dlg, bg=PAPER, padx=self._s(16), pady=self._s(12))
        body.pack(fill="both", expand=True)
        for member in group["members"]:
            if member["left_at"]:
                continue
            row = tk.Frame(body, bg=CARD_BG, padx=self._s(12), pady=self._s(9), highlightbackground=LINE, highlightthickness=1)
            row.pack(fill="x", pady=(0, self._s(7)))
            tk.Label(
                row,
                text=ws_mod.clean_display_title(member["title"], max_len=34),
                bg=CARD_BG,
                fg=INK,
                font=(self._med_font, 9),
                anchor="w",
            ).pack(side="left", fill="x", expand=True)

            def detach(tid=member["task_id"]):
                if messagebox.askyesno("解除关联", "之后独立更新。原旧史、共同历史和当前总账快照全部保留。是否解除？", parent=dlg):
                    self.store.detach(tid)
                    dlg.destroy()
                    self._refresh_all()
                    self._show_toast("✓ 已解除关联并保留当前快照")

            tk.Button(
                row,
                text="解除关联",
                command=detach,
                bg=AMBER_BG,
                fg=AMBER_FG,
                activebackground="#f8e0b2",
                relief="flat",
                borderwidth=0,
                padx=self._s(10),
                pady=self._s(4),
                font=(self._med_font, 8),
                cursor="hand2",
                takefocus=False,
            ).pack(side="right")

        dlg.transient(self.root)
        dlg.grab_set()
        dlg.bind("<Escape>", lambda _: dlg.destroy())

    def _edit_field(self, field_key: str) -> None:
        if self.current_task_id is None:
            return
        task = self.store.get_task(self.current_task_id)
        if not task:
            return
        dlg = dialogs.FieldEditDialog(self.root, field_key, task.get(field_key) or "")
        self.root.wait_window(dlg)
        if dlg.saved_value is None:
            return
        self.store.record_manual_change(
            int(task["id"]),
            field_key,
            dlg.saved_value,
            dlg.saved_reason,
        )
        self.render_body()
        self._show_toast(f"✓ 已更新并拍板「{models.FIELD_NAMES[field_key]}」")

    def _confirm_single(self, change_id: int, field_name: str) -> None:
        self.store.confirm_change(change_id)
        self.render_body()
        self._show_toast(f"✓ 已确认「{field_name}」为正式方案")

    def _confirm_all_pending(self) -> None:
        if self.current_task_id is None:
            return
        count = self.store.confirm_all_changes(self.current_task_id)
        self.render_body()
        if count:
            self._show_toast("✓ 已将当前 AI 拟定内容全部标为已核对")

    def _toggle_quick_note(self) -> None:
        if self.current_task_id is None:
            return
        if self._quick_open:
            self.quick_drawer.pack_forget()
            self._quick_open = False
        else:
            self.quick_drawer.pack(fill="x", before=self.bottom_bar)
            self._quick_open = True
            self.quick_entry.focus_set()

    def _save_quick_note(self) -> None:
        if self.current_task_id is None:
            return
        text = self.quick_entry.get().strip()
        if not text:
            return
        self.store.add_idea(self.current_task_id, text)
        self.quick_entry.delete(0, "end")
        self.quick_drawer.pack_forget()
        self._quick_open = False
        self._auto_open_ideas = True
        self.render_body()
        self._show_toast("✓ 已记入下方「我的想法」（已自动展开）")

    def _delete_idea(self, idea_id: int) -> None:
        self.store.delete_idea(idea_id)
        self.render_body()
        self._show_toast("已删除该条想法")

    def _promote_idea(self, idea_id: int, field_key: str) -> None:
        try:
            self.store.promote_idea(idea_id, field_key)
        except ValueError as exc:
            messagebox.showwarning("无法转正", str(exc), parent=self.root)
            return
        self.render_body()
        self._show_toast(f"✓ 已转正写入「{models.FIELD_NAMES[field_key]}」")

    def _toggle_handoff(self):
        if self.drag_panel.winfo_manager():
            self.drag_panel.pack_forget()
            if self.handoff_btn is not None:
                self.handoff_btn.configure(text="准备交接", bg=CARD_BG, fg=INK)
        else:
            self.drag_panel.pack(side="bottom", fill="x", padx=self._s(14), pady=(0, self._s(6)), before=self.canvas.master)
            self.drag_panel.preview()
            if self.handoff_btn is not None:
                self.handoff_btn.configure(text="收起交接", bg=TINT, fg=GREEN)
