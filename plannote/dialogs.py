"""现代高清纸白/深松绿弹窗组件：按「平台 + 工作空间」分类的关联选择器、便签切换器与单字段快编框。"""
from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk
from typing import Any, Callable, Optional

from . import models, ui_style, workspace as ws_mod
from .ui_style import (
    AMBER_BG,
    AMBER_FG,
    CARD_BG,
    DIVIDER,
    GREEN,
    GREEN_DARK,
    HOVER_BG,
    INK,
    INPUT_BORDER,
    LINE,
    MUTED,
    PANEL_BG,
    PAPER,
    SELECTED_BG,
    SUBTLE,
    TINT,
    TINT_HOVER,
    dp,
)

PLATFORM_ACCENT = {
    "antigravity": "#244738",
    "codex": "#2b4d7c",
    "deepseek": "#5a3c85",
    "multica": "#7a5328",
    "manual": "#6c675c",
}


def _center_over(dlg: tk.Toplevel, parent: tk.Misc, logical_w: int, logical_h: int) -> None:
    sc = ui_style.dpi_scale(dlg)
    width = dp(logical_w, sc)
    height = dp(logical_h, sc)
    dlg.update_idletasks()
    try:
        px = parent.winfo_rootx()
        py = parent.winfo_rooty()
        pw = parent.winfo_width()
        ph = parent.winfo_height()
        x = max(dp(20, sc), px + (pw - width) // 2)
        y = max(dp(20, sc), py + (ph - height) // 2)
        sw = dlg.winfo_screenwidth()
        sh = dlg.winfo_screenheight()
        x = min(x, max(dp(20, sc), sw - width - dp(20, sc)))
        y = min(y, max(dp(20, sc), sh - height - dp(40, sc)))
        dlg.geometry(f"{width}x{height}+{x}+{y}")
    except Exception:
        dlg.geometry(f"{width}x{height}")


def _task_preview(task: dict[str, Any], max_units: int = 44) -> str:
    for field in ("plan", "purpose", "next"):
        val = (task.get(field) or "").strip()
        if val:
            flat = " ".join(val.splitlines()).strip()
            return ws_mod._truncate_visual(flat, max_units)
    return ""


class ClassifiedNoteDialog(tk.Toplevel):
    """按「平台 → 工作空间」分类展示便签的对话框（高清 DPI + 温暖纸质排布）。"""

    def __init__(
        self,
        parent: tk.Misc,
        store: Any,
        *,
        mode: str = "associate",
        source_task_id: Optional[int] = None,
        current_task_id: Optional[int] = None,
        on_select: Optional[Callable[[int], None]] = None,
        on_associated: Optional[Callable[[int], None]] = None,
        on_create_task: Optional[Callable[[], None]] = None,
    ) -> None:
        super().__init__(parent)
        self.store = store
        self.mode = mode
        self.source_task_id = source_task_id
        self.current_task_id = current_task_id
        self.on_select = on_select
        self.on_associated = on_associated
        self.on_create_task = on_create_task

        self._scale = ui_style.dpi_scale(self)
        self._font = ui_style.pick_font_family(self)
        self._med_font = ui_style.pick_medium_font_family(self)

        self.selected_ids: set[int] = set()
        self.active_platform: str = "all"
        self.search_var = tk.StringVar()
        self._row_widgets: dict[int, list[dict[str, Any]]] = {}
        self._pill_widgets: dict[str, tuple[tk.Frame, tk.Button]] = {}

        if mode == "associate":
            self.title("选择关联范围 · 按平台与工作空间分类")
        else:
            self.title("切换便签 · 按平台与工作空间分类")
        self.configure(bg=PAPER)
        self.minsize(dp(560, self._scale), dp(440, self._scale))
        _center_over(self, parent, 680, 580)
        ui_style.configure_ttk_styles(self)

        self._load_items()
        self._build_ui()
        self._render_list()

        self.transient(parent)
        self.grab_set()
        self.bind("<Escape>", lambda _: self.destroy())
        self.search_entry.focus_set()

    def _s(self, px: float) -> int:
        return dp(px, self._scale)

    def _load_items(self) -> None:
        all_tasks = self.store.list_tasks_enriched()
        if self.mode == "associate":
            self.all_items = [
                t for t in all_tasks
                if int(t["id"]) != self.source_task_id and not t.get("active_group")
            ]
        else:
            self.all_items = all_tasks

    def _build_ui(self) -> None:
        # 1) 深松绿顶栏
        header = tk.Frame(self, bg=GREEN, padx=self._s(18), pady=self._s(12))
        header.pack(fill="x")
        title_text = "选择要一起推进的便签" if self.mode == "associate" else "切换或查找方案便签"
        sub_text = (
            "勾选后将共用同一份最新方案，各自原有记录都会完整保留"
            if self.mode == "associate"
            else "按平台与工作空间分类 · 最近有更新的便签排在前面"
        )
        tk.Label(header, text=title_text, bg=GREEN, fg="white", font=(self._font, 11, "bold")).pack(anchor="w")
        tk.Label(header, text=sub_text, bg=GREEN, fg="#c7ddd0", font=(self._font, 8)).pack(anchor="w", pady=(self._s(3), 0))

        # 2) 筛选控制栏（柔和底色 + 聚焦高亮输入框）
        controls = tk.Frame(self, bg=PANEL_BG, padx=self._s(16), pady=self._s(10))
        controls.pack(fill="x")
        tk.Frame(self, bg=LINE, height=1).pack(fill="x")

        pill_row = tk.Frame(controls, bg=PANEL_BG)
        pill_row.pack(fill="x", pady=(0, self._s(9)))
        counts: dict[str, int] = {"all": len(self.all_items)}
        for t in self.all_items:
            p = str(t.get("platform") or "manual")
            counts[p] = counts.get(p, 0) + 1

        platforms_to_show = ["all"] + [p for p in ws_mod.PLATFORM_ORDER if counts.get(p, 0) > 0]
        for p in platforms_to_show:
            label = "全部" if p == "all" else ws_mod.PLATFORM_SHORT_NAMES.get(p, p)
            wrap = tk.Frame(pill_row, bg=LINE, padx=1, pady=1)
            wrap.pack(side="left", padx=(0, self._s(7)))
            btn = tk.Button(
                wrap,
                text=f"{label}  {counts.get(p, 0)}",
                font=(self._med_font, 9),
                relief="flat",
                borderwidth=0,
                padx=self._s(10),
                pady=self._s(3),
                cursor="hand2",
                takefocus=False,
                command=lambda plat=p: self._set_platform(plat),
            )
            btn.pack(fill="both", expand=True)
            self._pill_widgets[p] = (wrap, btn)
        self._style_pills()

        search_row = tk.Frame(controls, bg=PANEL_BG)
        search_row.pack(fill="x")
        tk.Label(search_row, text="筛选", bg=PANEL_BG, fg=MUTED, font=(self._med_font, 9)).pack(side="left", padx=(0, self._s(8)))
        entry_wrap, self.search_entry = ui_style.hairline_entry(search_row, textvariable=self.search_var, scale=self._scale, size=9)
        entry_wrap.pack(side="left", fill="x", expand=True)
        self.search_var.trace_add("write", lambda *_: self._render_list())

        clear_btn = tk.Button(
            search_row,
            text="清空",
            command=lambda: self.search_var.set(""),
            bg=TINT,
            fg=GREEN,
            activebackground=TINT_HOVER,
            activeforeground=GREEN_DARK,
            relief="flat",
            borderwidth=0,
            padx=self._s(10),
            pady=self._s(4),
            font=(self._font, 8),
            cursor="hand2",
            takefocus=False,
        )
        clear_btn.pack(side="left", padx=(self._s(8), 0))

        # 3) 底部动作栏（先于滚动区打包，确保任何窗口高度下都不被裁切）
        footer_wrap = tk.Frame(self, bg=PANEL_BG)
        footer_wrap.pack(side="bottom", fill="x")
        tk.Frame(footer_wrap, bg=LINE, height=1).pack(fill="x")
        footer = tk.Frame(footer_wrap, bg=PANEL_BG, padx=self._s(16), pady=self._s(10))
        footer.pack(fill="x")

        if self.mode == "associate":
            self.count_label = tk.Label(
                footer,
                text="请勾选 1 个或多个要一起推进的便签",
                bg=PANEL_BG,
                fg=MUTED,
                font=(self._font, 9),
            )
            self.count_label.pack(side="left")
            self.commit_btn = tk.Button(
                footer,
                text="确认关联范围",
                command=self._commit_associate,
                bg="#b9c6be",
                fg="white",
                activebackground=GREEN_DARK,
                activeforeground="white",
                disabledforeground="#edf2ee",
                relief="flat",
                borderwidth=0,
                padx=self._s(15),
                pady=self._s(5),
                font=(self._font, 9, "bold"),
                cursor="hand2",
                takefocus=False,
                state="disabled",
            )
            self.commit_btn.pack(side="right")
            cancel_wrap, _ = ui_style.hairline_button(
                footer, "取消", self.destroy, scale=self._scale, padx=12, pady=4
            )
            cancel_wrap.pack(side="right", padx=(0, self._s(8)))
        else:
            tk.Label(
                footer,
                text=f"共 {len(self.all_items)} 份便签 · 点任意一项立刻打开",
                bg=PANEL_BG,
                fg=MUTED,
                font=(self._font, 9),
            ).pack(side="left")
            close_wrap, _ = ui_style.hairline_button(
                footer, "关闭", self.destroy, scale=self._scale, padx=12, pady=4
            )
            close_wrap.pack(side="right")
            if self.on_create_task is not None:
                tk.Button(
                    footer,
                    text="＋ 新建独立便签",
                    command=self._trigger_create,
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
                ).pack(side="right", padx=(0, self._s(8)))

        # 4) 中间可滚动分组区
        body_wrap = tk.Frame(self, bg=PAPER)
        body_wrap.pack(fill="both", expand=True)
        self.canvas = tk.Canvas(body_wrap, bg=PAPER, borderwidth=0, highlightthickness=0)
        self.canvas.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(body_wrap, orient="vertical", command=self.canvas.yview, style="Warm.Vertical.TScrollbar")
        scroll.pack(side="right", fill="y")
        self.canvas.configure(yscrollcommand=scroll.set)

        self.list_frame = tk.Frame(self.canvas, bg=PAPER, padx=self._s(16), pady=self._s(10))
        self._win_id = self.canvas.create_window((0, 0), window=self.list_frame, anchor="nw")
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(self._win_id, width=e.width))
        self.list_frame.bind("<Configure>", lambda _: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.bind("<MouseWheel>", self._on_mousewheel)

    def _on_mousewheel(self, event: tk.Event) -> str:
        content = self.canvas.bbox("all")
        if not content or content[3] - content[1] <= self.canvas.winfo_height():
            self.canvas.yview_moveto(0)
            return "break"
        self.canvas.yview_scroll(-int(event.delta / 120), "units")
        if self.canvas.yview()[0] < 0:
            self.canvas.yview_moveto(0)
        return "break"

    def _style_pills(self) -> None:
        for p, (wrap, btn) in self._pill_widgets.items():
            if p == self.active_platform:
                wrap.configure(bg=GREEN)
                btn.configure(bg=GREEN, fg="white", activebackground=GREEN_DARK, activeforeground="white")
            else:
                wrap.configure(bg=LINE)
                btn.configure(bg=CARD_BG, fg=INK, activebackground=TINT, activeforeground=GREEN)

    def _set_platform(self, plat: str) -> None:
        self.active_platform = plat
        self._style_pills()
        self._render_list()

    def _filtered_items(self) -> list[dict[str, Any]]:
        q = self.search_var.get().strip().casefold()
        result: list[dict[str, Any]] = []
        for t in self.all_items:
            if self.active_platform != "all" and t.get("platform") != self.active_platform:
                continue
            if q:
                hay = " ".join(
                    [
                        str(t.get("title") or ""),
                        str(t.get("workspace_label") or ""),
                        str(t.get("platform_label") or ""),
                        str(t.get("purpose") or ""),
                        str(t.get("plan") or ""),
                        f"#{t.get('id')}",
                    ]
                ).casefold()
                if q not in hay:
                    continue
            result.append(t)
        return result

    @staticmethod
    def _has_content(task: dict[str, Any]) -> bool:
        return bool(
            (task.get("purpose") or "").strip()
            or (task.get("plan") or "").strip()
            or (task.get("next") or "").strip()
            or int(task.get("change_count") or 0) > 0
        )

    def _render_list(self) -> None:
        for child in self.list_frame.winfo_children():
            child.destroy()
        self._row_widgets.clear()

        items = self._filtered_items()
        if not items:
            empty_msg = (
                "没有找到匹配的便签，请换个关键词或切换平台筛选。"
                if self.all_items
                else "当前没有可关联的其他独立便签。"
            )
            tk.Label(self.list_frame, text=empty_msg, bg=PAPER, fg=MUTED, font=(self._font, 10), pady=self._s(32)).pack()
            self.canvas.yview_moveto(0)
            return

        searching = bool(self.search_var.get().strip())
        if searching:
            main_items = items
            blank_items: list[dict[str, Any]] = []
        else:
            main_items = [
                t for t in items
                if self._has_content(t) or int(t["id"]) in self.selected_ids or int(t["id"]) == self.current_task_id
            ]
            blank_items = [t for t in items if t not in main_items]
            if not main_items:
                main_items, blank_items = blank_items, []

        shown_in_recent: set[int] = set()
        if self.mode == "switch" and self.active_platform == "all" and not searching:
            recent_pool = [t for t in main_items if self._has_content(t)]
            recent = sorted(
                recent_pool,
                key=lambda x: (
                    1 if x.get("last_by_ai") or x.get("pending_count") else 0,
                    str(x.get("sort_updated_at") or ""),
                    int(x.get("id") or 0),
                ),
                reverse=True,
            )[:3]
            if recent:
                self._render_group_header_in(
                    self.list_frame, "最近更新 · AI 同步优先", "", len(recent),
                    badge_platform=None, highlight=True, first=True,
                )
                for t in recent:
                    shown_in_recent.add(int(t["id"]))
                    self._render_item_card(t, show_origin_tags=True)

        remaining_main = [t for t in main_items if int(t["id"]) not in shown_in_recent]
        groups = ws_mod.group_tasks_by_platform_and_workspace(remaining_main)
        for idx, grp in enumerate(groups):
            self._render_group_header_in(
                self.list_frame,
                f"{grp['platform_label']}  ·  {grp['workspace_label']}",
                grp.get("workspace_path") or "",
                len(grp["tasks"]),
                badge_platform=grp["platform"],
                first=(idx == 0 and not shown_in_recent),
            )
            for t in grp["tasks"]:
                self._render_item_card(t, show_origin_tags=False)

        if blank_items:
            self._render_blank_fold(blank_items)

        self.canvas.yview_moveto(0)

    def _render_blank_fold(self, blank_items: list[dict[str, Any]]) -> None:
        fold_box = tk.Frame(self.list_frame, bg=PAPER)
        fold_box.pack(fill="x", pady=(self._s(12), self._s(4)))
        head = tk.Frame(fold_box, bg=PANEL_BG, padx=self._s(11), pady=self._s(7), cursor="hand2")
        head.pack(fill="x")
        lbl = tk.Label(
            head,
            text=f"▸  空白便签（暂无记录 · {len(blank_items)}）",
            bg=PANEL_BG,
            fg=MUTED,
            font=(self._med_font, 9),
            anchor="w",
            cursor="hand2",
        )
        lbl.pack(side="left")
        inner = tk.Frame(fold_box, bg=PAPER, pady=self._s(4))
        built = [False]

        def toggle(_event=None):
            if inner.winfo_manager():
                inner.pack_forget()
                lbl.configure(text=f"▸  空白便签（暂无记录 · {len(blank_items)}）")
            else:
                if not built[0]:
                    for idx, grp in enumerate(ws_mod.group_tasks_by_platform_and_workspace(blank_items)):
                        self._render_group_header_in(
                            inner,
                            f"{grp['platform_label']}  ·  {grp['workspace_label']}",
                            grp.get("workspace_path") or "",
                            len(grp["tasks"]),
                            badge_platform=grp["platform"],
                            first=(idx == 0),
                        )
                        for t in grp["tasks"]:
                            self._render_item_card(t, show_origin_tags=False, parent=inner)
                    built[0] = True
                inner.pack(fill="x")
                lbl.configure(text=f"▾  空白便签（暂无记录 · {len(blank_items)}）")

        head.bind("<Button-1>", toggle)
        lbl.bind("<Button-1>", toggle)

    def _render_group_header_in(
        self,
        container: tk.Frame,
        title: str,
        path_hint: str,
        count: int,
        *,
        badge_platform: Optional[str],
        highlight: bool = False,
        first: bool = False,
    ) -> None:
        """无框通透分组标题：3px 左侧平台色条 + 清晰加粗名称 + 右侧浅灰路径，直接落于纸面上。"""
        accent = "#c8861e" if highlight else PLATFORM_ACCENT.get(badge_platform or "", GREEN)
        row = tk.Frame(container, bg=PAPER)
        row.pack(fill="x", pady=(self._s(2 if first else 12), self._s(6)))
        tk.Frame(row, bg=accent, width=max(3, self._s(3))).pack(side="left", fill="y", pady=self._s(2))
        tk.Label(
            row,
            text=f"{title}",
            bg=PAPER,
            fg=INK,
            font=(self._font, 9, "bold"),
            padx=self._s(8),
        ).pack(side="left")
        tk.Label(
            row,
            text=str(count),
            bg="#e7e2d4",
            fg=MUTED,
            font=(self._font, 8, "bold"),
            padx=self._s(6),
            pady=0,
        ).pack(side="left")
        if path_hint:
            short_path = path_hint if len(path_hint) <= 40 else "…" + path_hint[-38:]
            tk.Label(row, text=short_path, bg=PAPER, fg=SUBTLE, font=(self._font, 8)).pack(side="right")

    def _render_item_card(self, task: dict[str, Any], *, show_origin_tags: bool, parent: Optional[tk.Frame] = None) -> None:
        target_parent = parent if parent is not None else self.list_frame
        tid = int(task["id"])
        is_selected = tid in self.selected_ids
        is_current = self.mode == "switch" and tid == self.current_task_id
        card_bg = SELECTED_BG if (is_selected or is_current) else CARD_BG
        border = GREEN if (is_selected or is_current) else LINE

        card = tk.Frame(
            target_parent,
            bg=card_bg,
            padx=self._s(12),
            pady=self._s(9),
            highlightbackground=border,
            highlightthickness=1,
            cursor="hand2",
        )
        card.pack(fill="x", pady=(0, self._s(6)))

        top_row = tk.Frame(card, bg=card_bg)
        top_row.pack(fill="x")

        if self.mode == "associate":
            check_lbl = tk.Label(
                top_row,
                text="☑" if is_selected else "☐",
                bg=card_bg,
                fg=GREEN if is_selected else SUBTLE,
                font=(self._font, 11, "bold"),
                width=2,
            )
            check_lbl.pack(side="left")
        else:
            check_lbl = tk.Label(
                top_row,
                text="●" if is_current else "·",
                bg=card_bg,
                fg=GREEN if is_current else SUBTLE,
                font=(self._font, 8 if is_current else 10, "bold"),
                width=2,
            )
            check_lbl.pack(side="left")

        title_lbl = tk.Label(
            top_row,
            text=ws_mod.clean_display_title(task.get("title"), fallback=f"便签 #{tid}", max_len=44),
            bg=card_bg,
            fg=INK,
            font=(self._med_font if not (is_current or is_selected) else self._font, 10, "bold" if (is_current or is_selected) else "normal"),
            anchor="w",
        )
        title_lbl.pack(side="left", fill="x", expand=True)

        badges_frame = tk.Frame(top_row, bg=card_bg)
        badges_frame.pack(side="right")

        if is_current:
            tk.Label(
                badges_frame, text="当前", bg=GREEN, fg="white", padx=self._s(6), pady=self._s(1), font=(self._font, 8, "bold")
            ).pack(side="right", padx=(self._s(5), 0))
        if task.get("active_group"):
            tk.Label(
                badges_frame, text="共同总账", bg=TINT, fg=GREEN, padx=self._s(6), pady=self._s(1), font=(self._font, 8, "bold")
            ).pack(side="right", padx=(self._s(5), 0))
        if task.get("pending_count"):
            tk.Label(
                badges_frame, text="AI 待核对", bg=AMBER_BG, fg=AMBER_FG, padx=self._s(6), pady=self._s(1), font=(self._font, 8, "bold")
            ).pack(side="right", padx=(self._s(5), 0))
        elif task.get("last_by_ai"):
            tk.Label(
                badges_frame, text="AI 已同步", bg=TINT, fg=GREEN, padx=self._s(6), pady=self._s(1), font=(self._font, 8)
            ).pack(side="right", padx=(self._s(5), 0))

        meta_parts = [f"#{tid}"]
        if show_origin_tags:
            meta_parts.append(f"{task.get('platform_label', '')} · {task.get('workspace_label', '')}")
        rel = ws_mod.format_relative_time(task.get("sort_updated_at") or task.get("updated_at"))
        if rel:
            meta_parts.append(rel)
        preview = _task_preview(task, max_units=50 if show_origin_tags else 62)
        if preview:
            meta_parts.append(preview)
        elif not task.get("change_count"):
            meta_parts.append("暂无方案记录")

        meta_lbl = tk.Label(
            card,
            text=ws_mod._truncate_visual("  ·  ".join(p for p in meta_parts if p), 86),
            bg=card_bg,
            fg=MUTED,
            font=(self._font, 8),
            anchor="w",
            justify="left",
        )
        meta_lbl.pack(fill="x", padx=(self._s(24), 0), pady=(self._s(3), 0))

        entry = {
            "card": card,
            "containers": (card, top_row, badges_frame),
            "labels": (check_lbl, title_lbl, meta_lbl),
            "check_lbl": check_lbl,
            "title_lbl": title_lbl,
        }
        self._row_widgets.setdefault(tid, []).append(entry)

        def on_click(_event=None, task_id=tid):
            if self.mode == "associate":
                self._toggle_select(task_id)
            else:
                if self.on_select is not None:
                    self.on_select(task_id)
                self.destroy()

        def on_enter(_event=None, task_id=tid, e=entry):
            if self.mode == "associate" and task_id in self.selected_ids:
                return
            if self.mode == "switch" and task_id == self.current_task_id:
                return
            for w in (*e["containers"], *e["labels"]):
                try:
                    w.configure(bg=HOVER_BG)
                except tk.TclError:
                    pass

        def on_leave(_event=None, task_id=tid, e=entry):
            active = (self.mode == "associate" and task_id in self.selected_ids) or (
                self.mode == "switch" and task_id == self.current_task_id
            )
            bg_restore = SELECTED_BG if active else CARD_BG
            for w in (*e["containers"], *e["labels"]):
                try:
                    w.configure(bg=bg_restore)
                except tk.TclError:
                    pass

        for w in (card, top_row, badges_frame, check_lbl, title_lbl, meta_lbl):
            w.bind("<Button-1>", on_click)
            w.bind("<Enter>", on_enter)
            w.bind("<Leave>", on_leave)

    def _toggle_select(self, task_id: int) -> None:
        if task_id in self.selected_ids:
            self.selected_ids.remove(task_id)
        else:
            self.selected_ids.add(task_id)
        selected = task_id in self.selected_ids
        bg = SELECTED_BG if selected else CARD_BG
        border = GREEN if selected else LINE
        for e in self._row_widgets.get(task_id, []):
            e["card"].configure(highlightbackground=border)
            for w in (*e["containers"], *e["labels"]):
                w.configure(bg=bg)
            e["check_lbl"].configure(text="☑" if selected else "☐", fg=GREEN if selected else SUBTLE)
        n = len(self.selected_ids)
        if n == 0:
            self.count_label.configure(text="请勾选 1 个或多个要一起推进的便签", fg=MUTED)
            self.commit_btn.configure(text="确认关联范围", state="disabled", bg="#b9c6be")
        else:
            by_id = {int(t["id"]): t for t in self.all_items}
            chosen_names = [
                ws_mod.clean_display_title(by_id[i].get("title"), fallback=f"#{i}", max_len=16)
                for i in sorted(self.selected_ids)
                if i in by_id
            ]
            summary_names = "、".join(chosen_names[:2]) + (f" 等{n}项" if n > 2 else "")
            self.count_label.configure(text=f"已选 {n} 项：{summary_names}", fg=GREEN)
            self.commit_btn.configure(text=f"确认关联范围 ({n})", state="normal", bg=GREEN)

    def _commit_associate(self) -> None:
        if not self.selected_ids or self.source_task_id is None:
            return
        by_id = {int(t["id"]): t for t in self.all_items}
        chosen = [by_id[tid] for tid in sorted(self.selected_ids) if tid in by_id]
        if not chosen:
            return
        src = self.store.get_task(self.source_task_id)
        src_title = ws_mod.clean_display_title(src["title"] if src else f"#{self.source_task_id}", max_len=40)
        names = [src_title] + [ws_mod.clean_display_title(t["title"], max_len=40) for t in chosen]
        if not messagebox.askyesno(
            "确认关联范围",
            "\n＋ ".join(names) + "\n\n之后新方案共同演进；各自原有记录都会完整保留。",
            parent=self,
        ):
            return
        try:
            gid = self.store.associate([self.source_task_id] + [int(t["id"]) for t in chosen])
        except ValueError as exc:
            messagebox.showwarning("未完成关联", str(exc), parent=self)
            return
        if self.on_associated is not None:
            self.on_associated(gid)
        self.destroy()

    def _trigger_create(self) -> None:
        self.destroy()
        if self.on_create_task is not None:
            self.on_create_task()


class FieldEditDialog(tk.Toplevel):
    """单字段快速编辑弹窗（高清字体 + 发丝输入框）。"""

    def __init__(self, parent: tk.Misc, field_key: str, current_value: str) -> None:
        super().__init__(parent)
        self.field_key = field_key
        self.field_name = models.FIELD_NAMES.get(field_key, field_key)
        self.saved_value: Optional[str] = None
        self.saved_reason: Optional[str] = None

        sc = ui_style.dpi_scale(self)
        fam = ui_style.pick_font_family(self)
        med = ui_style.pick_medium_font_family(self)

        self.title(f"编辑{self.field_name}")
        self.configure(bg=PAPER)
        self.resizable(True, True)
        self.minsize(dp(440, sc), dp(310, sc))
        _center_over(self, parent, 500, 350)

        bar = tk.Frame(self, bg=GREEN, padx=dp(16, sc), pady=dp(10, sc))
        bar.pack(fill="x")
        tk.Label(bar, text=f"编辑{self.field_name}（保存即记为已拍板）", bg=GREEN, fg="white", font=(fam, 10, "bold")).pack(anchor="w")

        footer_wrap = tk.Frame(self, bg=PANEL_BG)
        footer_wrap.pack(side="bottom", fill="x")
        tk.Frame(footer_wrap, bg=LINE, height=1).pack(fill="x")
        footer = tk.Frame(footer_wrap, bg=PANEL_BG, padx=dp(16, sc), pady=dp(10, sc))
        footer.pack(fill="x")
        tk.Button(
            footer,
            text="保存并拍板",
            command=self._save,
            bg=GREEN,
            fg="white",
            activebackground=GREEN_DARK,
            activeforeground="white",
            relief="flat",
            borderwidth=0,
            padx=dp(15, sc),
            pady=dp(5, sc),
            font=(fam, 9, "bold"),
            cursor="hand2",
            takefocus=False,
        ).pack(side="right")
        cancel_wrap, _ = ui_style.hairline_button(footer, "取消", self.destroy, scale=sc, padx=12, pady=4)
        cancel_wrap.pack(side="right", padx=(0, dp(8, sc)))

        body = tk.Frame(self, bg=PAPER, padx=dp(16, sc), pady=dp(12, sc))
        body.pack(fill="both", expand=True)

        tk.Label(body, text=f"{self.field_name}内容", bg=PAPER, fg=INK, font=(med, 9)).pack(anchor="w")
        text_wrap = tk.Frame(body, bg=INPUT_BORDER, padx=1, pady=1)
        text_wrap.pack(fill="both", expand=True, pady=(dp(5, sc), dp(10, sc)))
        self.text = tk.Text(
            text_wrap,
            wrap="char",
            height=6,
            font=(fam, 10),
            bg=CARD_BG,
            fg=INK,
            insertbackground=GREEN,
            relief="flat",
            borderwidth=0,
            padx=dp(9, sc),
            pady=dp(7, sc),
            spacing2=dp(4, sc),
            undo=True,
        )
        self.text.pack(fill="both", expand=True)
        self.text.bind("<FocusIn>", lambda _e: text_wrap.configure(bg=GREEN))
        self.text.bind("<FocusOut>", lambda _e: text_wrap.configure(bg=INPUT_BORDER))
        if current_value:
            self.text.insert("1.0", current_value)

        tk.Label(body, text="修改原因（可选）", bg=PAPER, fg=MUTED, font=(fam, 9)).pack(anchor="w")
        reason_wrap, self.reason_entry = ui_style.hairline_entry(body, scale=sc, size=9)
        reason_wrap.pack(fill="x", pady=(dp(4, sc), dp(4, sc)))

        self.err_var = tk.StringVar()
        tk.Label(body, textvariable=self.err_var, bg=PAPER, fg="#b91c1c", font=(fam, 8)).pack(anchor="w")

        self.transient(parent)
        self.grab_set()
        self.bind("<Escape>", lambda _: self.destroy())
        self.bind("<Control-Return>", lambda _: self._save())
        self.text.focus_set()

    def _save(self) -> None:
        val = self.text.get("1.0", "end-1c").strip()
        if not val:
            self.err_var.set(f"{self.field_name}不能为空")
            return
        self.saved_value = val
        reason = self.reason_entry.get().strip()
        self.saved_reason = reason or None
        self.destroy()
