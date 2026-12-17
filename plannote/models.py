"""跨模块共享的数据契约。"""
from dataclasses import dataclass, field
from typing import Literal, Optional

Platform = Literal["codex", "antigravity", "deepseek", "multica"]
PLATFORMS: tuple[str, ...] = ("codex", "antigravity", "deepseek", "multica")
PLATFORM_NAMES = {
    "codex": "Codex 桌面端",
    "antigravity": "Antigravity 桌面端",
    "deepseek": "DeepSeek 桌面端",
    "multica": "Multica 浏览器端",
}

Field = Literal["purpose", "plan", "next"]
FIELDS: tuple[str, ...] = ("purpose", "plan", "next")
FIELD_NAMES = {"purpose": "任务目的", "plan": "当前方案", "next": "下一步"}

ReviewState = Literal["未经检查", "已确认", "已修正", "已撤回"]


@dataclass(frozen=True)
class SessionRef:
    """识别器（detect）输出：前台正在看的某平台某段会话。"""
    platform: str            # PLATFORMS 之一
    key: str                 # 平台内唯一会话键：Codex thread id / Antigravity conversationId / DSH session id / Multica 任务编号或 UUID
    label: str               # 给人看的标题
    link: Optional[str] = None       # 可点击直达链接；不支持直链时为 None
    link_note: Optional[str] = None  # 无直链时的限制说明与可定位信息（如“Antigravity 暂不支持直链；会话 ID xxx”）


@dataclass(frozen=True)
class Turn:
    """读取器（collect）输出：一条对话消息。"""
    platform: str
    session_key: str
    turn_id: str             # 平台内可定位的轮次/消息/评论 ID
    ts: str                  # ISO8601 时间，未知可为空串
    role: Literal["user", "ai"]
    text: str
    link: Optional[str] = None       # 能定位到该条消息的链接（如 Multica 评论锚点），没有则 None


@dataclass
class Change:
    """整理员（extract）输出：一次方案变化。reason 为 None 表示对话里没讲原因（界面显示“未说明”）。"""
    field: str               # FIELDS 之一
    before: Optional[str]
    after: str
    reason: Optional[str]
    quote: str               # 支撑这次变化的原话摘录（必须真实出现在输入 Turn 文本中）
    turn_id: str             # 原话所在 Turn.turn_id
    extra: dict = field(default_factory=dict)
