"""统一的高清 DPI、字体阶梯、中英混排折行与温暖纸质排布组件库。"""
from __future__ import annotations

import ctypes
import re
import tkinter as tk
from tkinter import font as tkfont
from tkinter import ttk
from typing import Any, Callable, Optional

# 温暖纸质 + 深松绿设计令牌（避免生硬纯黑边框，强化层级与呼吸感）
PAPER = "#f5f2e8"
CARD_BG = "#fffdf8"
EMPTY_CARD_BG = "#faf7ee"
PANEL_BG = "#efeae0"
FOLD_BG = "#faf7ef"
FOLD_HOVER = "#f2ede0"
HOVER_BG = "#f4f0e4"
SELECTED_BG = "#e6f2eb"
DRAFT_BG = "#fefaf0"
DRAFT_ACCENT = "#d69832"
DRAFT_BORDER = "#e6cfa1"
CONFLICT_BG = "#fff7e6"
CONFLICT_BORDER = "#e2b15c"
INK = "#232722"
MUTED = "#6d7166"
SUBTLE = "#8a8e82"
LINE = "#dfd9ca"
DIVIDER = "#eae4d6"
INPUT_BORDER = "#cbc3b2"
GREEN = "#244738"
GREEN_DARK = "#1b362a"
GREEN_MID = "#2f5d49"
TINT = "#e5ede7"
TINT_HOVER = "#d8e4db"
SAGE_BG = "#e4f0e8"
SAGE_FG = "#1e4b39"
AMBER_BG = "#fbeed4"
AMBER_FG = "#935008"

_PREFERRED_FONTS = (
    "Noto Sans SC",
    "HarmonyOS Sans SC",
    "MiSans",
    "PingFang SC",
    "Microsoft YaHei UI",
    "Segoe UI",
)
_NO_LINE_START = set("，。！？、：；）》」』】…—.,!?:;)]}%·”’")
_NO_LINE_END = set("（【《「『(“‘[(")
_NUMBERED_SPLIT_RE = re.compile(r"(?<!\n)(?<!\d)(\s*)([1-9]\)|[①②③④⑤⑥⑦⑧⑨])(?=\s|\S)")

_font_cache: dict[int, str] = {}
_medium_font_cache: dict[int, str] = {}


def enable_dpi_awareness() -> None:
    """在创建 Tk 窗口前开启 Windows Per-Monitor DPI v2，告别 150% 缩放模糊发虚。"""
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass


def dpi_scale(widget: tk.Misc) -> float:
    """获取当前 Tk 窗口的逻辑像素缩放倍率（96 DPI = 1.0，144 DPI = 1.5）。"""
    try:
        return max(1.0, min(2.5, float(widget.winfo_fpixels("1i")) / 96.0))
    except Exception:
        return 1.0


def dp(px: float, scale: float) -> int:
    """将逻辑像素按 DPI 倍率换算为物理像素整数。"""
    if px == 0:
        return 0
    return max(1, int(round(px * scale)))


def pick_font_family(widget: tk.Misc) -> str:
    """选择本机最清晰现代的中英混排无衬线字体（优先 Noto Sans SC，自动回退微软雅黑 UI）。"""
    key = id(widget.winfo_toplevel().tk)
    cached = _font_cache.get(key)
    if cached:
        return cached
    try:
        available = set(tkfont.families(widget))
    except Exception:
        available = set()
    chosen = "Microsoft YaHei UI"
    for fam in _PREFERRED_FONTS:
        if fam in available:
            chosen = fam
            break
    _font_cache[key] = chosen
    return chosen


def pick_medium_font_family(widget: tk.Misc) -> str:
    """优先使用 Medium 字重做轻量强调，避免小号加粗发糊。"""
    key = id(widget.winfo_toplevel().tk)
    cached = _medium_font_cache.get(key)
    if cached:
        return cached
    base = pick_font_family(widget)
    try:
        available = set(tkfont.families(widget))
    except Exception:
        available = set()
    cand = f"{base} Medium"
    chosen = cand if cand in available else base
    _medium_font_cache[key] = chosen
    return chosen


def configure_ttk_styles(root: tk.Misc) -> None:
    """统一配置柔和纸质滚动条与下拉框样式。"""
    try:
        style = ttk.Style(root)
        if "clam" in style.theme_names():
            style.theme_use("clam")
        scale = dpi_scale(root)
        style.configure(
            "Warm.Vertical.TScrollbar",
            background="#ccc5b6",
            troughcolor=PAPER,
            bordercolor=PAPER,
            arrowcolor=MUTED,
            lightcolor="#ccc5b6",
            darkcolor="#ccc5b6",
            gripcount=0,
            relief="flat",
            arrowsize=dp(11, scale),
            width=dp(10, scale),
        )
        style.map(
            "Warm.Vertical.TScrollbar",
            background=[("active", "#b4ac9c"), ("pressed", "#9e9685")],
        )
    except Exception:
        pass


def format_structured_points(text: str) -> str:
    """将多条编号要点（1) ... 2) ... / 1）... 2）... / 1. ... 2. ... / ① ... ② ...）整理为独立分段，增强 3 秒扫读结构感（不改动数据库原文）。"""
    s = (text or "").strip()
    if not s or "\n" in s:
        return s
    # 仅在确实包含 2 个及以上同类编号条目时换行，避免普通一句话或版本号（如 1.2 / 2.0）被误切
    if ("1)" in s and "2)" in s) or ("1）" in s and "2）" in s) or ("①" in s and "②" in s):
        out = re.sub(r"(?:\s+|(?<=[；;。]))([2-9][)）]|[②③④⑤⑥⑦⑧⑨])", r"\n\1", s)
        out = re.sub(r"([：:])\s*(1[)）]|①)", r"\1\n\2", out, count=1)
        return out.strip()
    if re.search(r"(?:^|[\s：:；;。])1\.\s*(?!\d)", s) and re.search(r"(?:[\s；;。])2\.\s*(?!\d)", s):
        out = re.sub(r"(?:\s+|(?<=[；;。]))([2-9]\.(?!\d))", r"\n\1", s)
        out = re.sub(r"([：:])\s*(1\.(?!\d))", r"\1\n\2", out, count=1)
        return out.strip()
    return s


def _wrap_paragraphs(text: str, font_obj: tkfont.Font, max_px: int) -> list[tuple[str, bool]]:
    """像素级中英混排智能折行（返回 [(line_text, is_new_para), ...]），严格满足每行宽度 <= max_px。

    遵循中文排版避头尾规则（行首不留句读/右括号，行尾不留左括号），英文单词尽量保持完整，超长词自动切分。
    """
    if max_px < 60:
        raw_lines = text.splitlines() or [""]
        return [(ln, idx > 0) for idx, ln in enumerate(raw_lines)]

    out: list[tuple[str, bool]] = []
    for p_idx, para in enumerate(text.splitlines()):
        if not para.strip():
            out.append(("", p_idx > 0))
            continue

        # 分词：连续 ASCII 词块保整，中文字符/空格/避头尾标点逐字切分
        raw_tokens: list[str] = []
        buf: list[str] = []
        for ch in para:
            if ord(ch) < 128 and not ch.isspace() and ch not in _NO_LINE_START and ch not in _NO_LINE_END:
                buf.append(ch)
            else:
                if buf:
                    raw_tokens.append("".join(buf))
                    buf.clear()
                raw_tokens.append(ch)
        if buf:
            raw_tokens.append("".join(buf))

        # 拆解单个即超宽的超长英文词/路径，确保绝不撑破容器
        tokens: list[str] = []
        for tok in raw_tokens:
            if len(tok) > 1 and font_obj.measure(tok) > max_px:
                piece = ""
                for ch in tok:
                    if piece and font_obj.measure(piece + ch) > max_px:
                        tokens.append(piece)
                        piece = ch
                    else:
                        piece += ch
                if piece:
                    tokens.append(piece)
            else:
                tokens.append(tok)

        para_lines: list[str] = []
        cur: list[str] = []

        def _flush(toks: list[str]) -> None:
            s = "".join(toks).rstrip()
            if s:
                para_lines.append(s)

        for tok in tokens:
            if not cur and tok.isspace():
                continue
            cand = "".join(cur) + tok
            if not cur or font_obj.measure(cand) <= max_px:
                cur.append(tok)
                continue

            # 超出 max_px：根据避头/避尾规则优雅换行，且严格保证行宽 <= max_px
            if tok in _NO_LINE_START:
                while cur and cur[-1].isspace():
                    cur.pop()
                if len(cur) > 1:
                    carried = [cur.pop()]
                    while len(cur) > 1 and cur[-1] in _NO_LINE_END:
                        carried.insert(0, cur.pop())
                    carried.append(tok)
                    _flush(cur)
                    if font_obj.measure("".join(carried)) <= max_px:
                        cur = carried
                    else:
                        _flush(carried[:-1])
                        cur = [tok]
                else:
                    _flush(cur)
                    cur = [tok]
            else:
                while cur and cur[-1].isspace():
                    cur.pop()
                if len(cur) > 1 and cur[-1] in _NO_LINE_END:
                    open_br = cur.pop()
                    _flush(cur)
                    cur = [open_br] + ([] if tok.isspace() else [tok])
                else:
                    _flush(cur)
                    cur = [] if tok.isspace() else [tok]
        if cur:
            _flush(cur)

        for l_idx, ln in enumerate(para_lines or [""]):
            out.append((ln, p_idx > 0 and l_idx == 0))

    return out or [("", False)]


def wrap_cjk_latin(text: str, font_obj: tkfont.Font, max_px: int) -> list[str]:
    """像素级中英混排智能折行：英文单词/标识符保持完整、中文顺滑填满行宽、严格避头尾。"""
    return [ln for ln, _ in _wrap_paragraphs(text, font_obj, max_px)]


class TypoBlock(tk.Text):
    """无边框只读排版文本块：支持高清 1.55x 行距、中英智能折行、精准按行数收起与鼠标划选复制。"""

    def __init__(
        self,
        parent: tk.Misc,
        text: str,
        *,
        size: int = 10,
        color: str = INK,
        bg: str = CARD_BG,
        bold: bool = False,
        max_lines: Optional[int] = None,
        initial_width: int = 400,
        scale: Optional[float] = None,
        on_truncation_change: Optional[Callable[[bool], None]] = None,
    ) -> None:
        self._scale = scale if scale is not None else dpi_scale(parent)
        fam = pick_font_family(parent)
        self._font = tkfont.Font(root=parent, family=fam, size=size, weight="bold" if bold else "normal")
        self._raw_text = text or ""
        self._max_lines = max_lines
        self._expanded = False
        self._last_width = max(120, initial_width)
        self._truncated = False
        self._on_truncation_change: Optional[Callable[[bool], None]] = None
        self._pass_mousewheel = True

        super().__init__(
            parent,
            font=self._font,
            bg=bg,
            fg=color,
            relief="flat",
            borderwidth=0,
            highlightthickness=0,
            wrap="char",
            spacing1=dp(2, self._scale),
            spacing2=dp(5, self._scale),
            spacing3=dp(3, self._scale),
            padx=0,
            pady=0,
            height=1,
            cursor="arrow",
            takefocus=False,
            exportselection=True,
            selectbackground="#cfe2d6",
            selectforeground=INK,
        )
        self.tag_configure("para_gap", spacing1=dp(6, self._scale))
        self._reflow(self._last_width)
        self._on_truncation_change = on_truncation_change
        self.bind("<Configure>", self._on_resize)

    @property
    def is_truncated(self) -> bool:
        return self._truncated

    @property
    def is_expanded(self) -> bool:
        return self._expanded

    def set_expanded(self, expanded: bool) -> None:
        self._expanded = bool(expanded)
        self._reflow(self._last_width)

    def set_text(self, text: str) -> None:
        self._raw_text = text or ""
        self._reflow(self._last_width)

    def _on_resize(self, event: tk.Event) -> None:
        w = max(120, int(event.width) - dp(4, self._scale))
        if abs(w - self._last_width) >= max(8, dp(8, self._scale)):
            self._reflow(w)

    def _reflow(self, max_px: int) -> None:
        self._last_width = max_px
        # 留出 8dp 右侧安全余量，彻底杜绝 Tk 亚像素渲染误差引起的隐形软折行截断
        safe_px = max(80, max_px - dp(8, self._scale))
        wrapped_meta = _wrap_paragraphs(self._raw_text, self._font, safe_px)
        prev_trunc = self._truncated
        self._truncated = bool(self._max_lines and len(wrapped_meta) > self._max_lines)
        if self._truncated and not self._expanded and self._max_lines:
            shown = list(wrapped_meta[: self._max_lines])
            last_text, last_is_para = shown[-1]
            last = last_text.rstrip("，。、；： ")
            if not last.endswith("…"):
                while len(last) > 2 and self._font.measure(last + "…") > safe_px:
                    last = last[:-1].rstrip()
                shown[-1] = (last + "…", last_is_para)
        else:
            shown = wrapped_meta

        self.configure(state="normal")
        self.delete("1.0", "end")
        for idx, (ln, is_new_para) in enumerate(shown):
            if idx > 0:
                self.insert("end", "\n")
            start_idx = self.index("end-1c")
            self.insert("end", ln)
            if is_new_para:
                self.tag_add("para_gap", start_idx, "end-1c")
        self.configure(height=max(1, len(shown)), state="disabled")
        if self._on_truncation_change is not None and self._truncated != prev_trunc:
            try:
                self._on_truncation_change(self._truncated)
            except Exception:
                pass


def hairline_button(
    parent: tk.Misc,
    text: str,
    command: Callable[[], Any],
    *,
    scale: Optional[float] = None,
    bg: str = CARD_BG,
    fg: str = INK,
    border: str = INPUT_BORDER,
    hover_bg: str = HOVER_BG,
    hover_border: str = "#b3ab9a",
    size: int = 9,
    bold: bool = False,
    padx: int = 11,
    pady: int = 4,
) -> tuple[tk.Frame, tk.Button]:
    """带柔和 1px 暖灰发丝边框的扁平按钮（替代生硬纯黑 relief='solid'）。"""
    sc = scale if scale is not None else dpi_scale(parent)
    fam = pick_font_family(parent)
    frame = tk.Frame(parent, bg=border, padx=1, pady=1)
    btn = tk.Button(
        frame,
        text=text,
        command=command,
        bg=bg,
        fg=fg,
        activebackground=hover_bg,
        activeforeground=fg,
        relief="flat",
        borderwidth=0,
        highlightthickness=0,
        padx=dp(padx, sc),
        pady=dp(pady, sc),
        font=(fam, size, "bold" if bold else "normal"),
        cursor="hand2",
        takefocus=False,
    )
    btn.pack(fill="both", expand=True)

    def _enter(_e):
        if str(btn.cget("state")) != "disabled":
            frame.configure(bg=hover_border)
            btn.configure(bg=hover_bg)

    def _leave(_e):
        if str(btn.cget("state")) != "disabled":
            frame.configure(bg=border)
            btn.configure(bg=bg)

    btn.bind("<Enter>", _enter)
    btn.bind("<Leave>", _leave)
    return frame, btn


def hairline_entry(
    parent: tk.Misc,
    *,
    textvariable: Optional[tk.StringVar] = None,
    scale: Optional[float] = None,
    size: int = 9,
    bg: str = CARD_BG,
) -> tuple[tk.Frame, tk.Entry]:
    """带柔和发丝边框、聚焦自动亮起松绿边的现代单行输入框。"""
    sc = scale if scale is not None else dpi_scale(parent)
    fam = pick_font_family(parent)
    outer = tk.Frame(parent, bg=INPUT_BORDER, padx=1, pady=1)
    inner = tk.Frame(outer, bg=bg, padx=dp(8, sc), pady=dp(4, sc))
    inner.pack(fill="both", expand=True)
    entry = tk.Entry(
        inner,
        textvariable=textvariable,
        bg=bg,
        fg=INK,
        insertbackground=GREEN,
        relief="flat",
        borderwidth=0,
        highlightthickness=0,
        font=(fam, size),
    )
    entry.pack(fill="both", expand=True)
    entry.bind("<FocusIn>", lambda _e: outer.configure(bg=GREEN))
    entry.bind("<FocusOut>", lambda _e: outer.configure(bg=INPUT_BORDER))
    return outer, entry
