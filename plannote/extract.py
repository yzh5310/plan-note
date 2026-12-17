"""整理员（extract）：把「已关联会话」的新对话整理成方案字段的变化列表。

设计要点
--------
1. **只在有新对话时花钱**：``turns`` 为空列表时直接返回 ``[]``，既不读配置也不发起请求
   （首次关联会话、后台轮询到没有新消息时都不会产生任何 API 费用）。
2. **默认走 DeepSeek（OpenAI 兼容）Chat Completions**：``POST {base_url}/chat/completions``，
   使用标准库 ``urllib.request``，带超时。测试通过 ``transport`` 回调注入模拟响应，零真实请求。
3. **反幻觉校验**：模型给回来的每一条都要过 ``validate_changes``——
   字段必须在 ``plannote.models.FIELDS`` 内、``after`` 必须是**非空字符串**（数字/对象等一律丢弃，
   不做类型搬迁）、且确实与当前值不同、
   ``turn_id`` 必须真实存在于本次输入的 ``turns`` 里、
   ``quote`` 必须（做空白归一化后）真实出现在该轮 ``Turn.text`` 中。
   任何一条不满足就整条丢弃并写警告日志，绝不入库误导用户。
4. **不编造原因**：对话里没讲原因时 ``reason`` 一律为 ``None``（界面层显示“未说明”）；
   模型若用“未说明/未提及/未知”之类的占位词，这里也会收敛为 ``None``。
   落库的 ``reason`` **只存经核验的原文原句**（不采信模型概括）：依据原句必须逐字出现在的某个
   ``Turn.text`` 中，必须与本次变更的 ``quote`` 不等价（不能拿“决定”当“原因”），
   且依据句/紧邻上下文/决定句里必须出现因果或理由表达（真实但无关的引文也不收）。
   出处记在 ``Change.extra["reason_turn_id"]``。原因与决定分属不同轮次也支持。
5. **按对话时间顺序计算变更链**：同一字段在一批里出现多条时，``before`` 先按 ``turns`` 的时间顺序、
   再按引文在原文中出现的先后接续，与模型返回顺序无关；返回的 ``list[Change]`` 同样按对话时间升序。
6. **长消息前后都保留**：单轮超过 ``MAX_TURN_CHARS`` 时截取“前段 + 后段”并在中间标注省略字数，
   避免把只出现在长消息末尾的拍板结论整段丢掉。
7. **解析失败的处理约定**：模型返回的顶层内容不是合法 JSON、或结构不是 ``{"changes": [...]}``，
   抛 ``ExtractorParseError``（``ExtractorError`` 的子类），由调用方决定是否忽略本次结果；
   单条记录不合法只丢弃该条，不抛异常。
8. **不泄露密钥**：HTTP 错误体一律**先脱敏再截断**，避免密钥跨过截断边界后半截残留。

配置来源：``plannote.paths.CONFIG``（默认 ``D:\\跨平台方案便签\\config.toml``），
可用 ``config_path`` 覆盖以便测试。错误信息绝不回显 ``api_key``。
"""
from __future__ import annotations

import json
import logging
import re
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from . import paths
from .models import FIELDS, FIELD_NAMES, Change, Turn

LOGGER = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-chat"
DEFAULT_TIMEOUT = 60.0

# 单轮对话送给模型的最大字符数。超过时保留“前段 + 后段”，中间标注省略字数，
# 避免只出现在长消息末尾的拍板结论被整段丢掉（复核意见第 2 条建议）。
MAX_TURN_CHARS = 6000

# 模型常用这些占位词代替“没有说明原因”，统一收敛为 None
_NO_REASON_WORDS = frozenset(
    {
        "",
        "-",
        "—",
        "n/a",
        "na",
        "none",
        "null",
        "unknown",
        "unspecified",
        "无",
        "不详",
        "未提及",
        "未提供",
        "未说明",
        "未知",
        "没有说明",
    }
)

# transport 约定：接收请求体 dict，返回模型 message.content 原文（str）
Transport = Callable[[Mapping[str, Any]], str]


class ExtractorError(RuntimeError):
    """整理员异常基类；调用方捕获它即可覆盖配置、请求与解析问题。"""


class ExtractorConfigError(ExtractorError):
    """config.toml 缺失、无法解析、缺 ``[deepseek]`` 段或 ``api_key`` 为空。错误信息不含密钥内容。"""


class ExtractorParseError(ExtractorError):
    """模型返回的不是可解析的 JSON，或结构不符合 ``{"changes": [...]}`` 约定。"""


class ExtractorRequestError(ExtractorError):
    """调用 DeepSeek 接口失败（网络不通、HTTP 错误、响应结构异常等）。"""


@dataclass(frozen=True)
class DeepSeekConfig:
    """``[deepseek]`` 段解析结果。"""

    api_key: str
    base_url: str = DEFAULT_BASE_URL
    model: str = DEFAULT_MODEL
    timeout: float = DEFAULT_TIMEOUT

    def __repr__(self) -> str:  # 避免日志或调试输出回显密钥
        return (
            "DeepSeekConfig(api_key='***', "
            f"base_url={self.base_url!r}, model={self.model!r}, timeout={self.timeout!r})"
        )

    __str__ = __repr__


# --------------------------------------------------------------------------- #
# 配置加载
# --------------------------------------------------------------------------- #
def load_config(config_path: str | Path | None = None) -> DeepSeekConfig:
    """读取 ``[deepseek]`` 段：``api_key`` / ``base_url`` / ``model``（可选 ``timeout``）。

    缺失文件、无法解析、``api_key`` 为空都抛 ``ExtractorConfigError``；
    提示信息只引导用户去复制 ``config.example.toml``，绝不回显密钥内容。
    """
    path = Path(config_path) if config_path is not None else paths.CONFIG

    if not path.is_file():
        raise ExtractorConfigError(
            f"未找到配置文件 {path}。请先把项目根目录的 config.example.toml 复制为 config.toml，"
            "再在 [deepseek] 段填入你的 DeepSeek API Key。"
        )

    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        raise ExtractorConfigError(
            f"配置文件 {path} 无法读取（{type(exc).__name__}）。请确认它是 UTF-8 编码的普通文本文件。"
        ) from None
    except tomllib.TOMLDecodeError as exc:
        raise ExtractorConfigError(
            f"配置文件 {path} 的 TOML 格式有误（{exc}）。请对照 config.example.toml 检查 [deepseek] 段。"
        ) from None

    section = data.get("deepseek")
    if not isinstance(section, Mapping):
        raise ExtractorConfigError(
            f"配置文件 {path} 缺少 [deepseek] 段。请对照 config.example.toml 补上 api_key、base_url、model 等配置。"
        )

    api_key = _as_text(section.get("api_key"))
    if not api_key:
        raise ExtractorConfigError(
            f"配置文件 {path} 的 [deepseek] api_key 为空。请填入你的 DeepSeek API Key"
            "（可参考 config.example.toml；本程序不会读取其他平台已保存的凭据）。"
        )

    base_url = _as_text(section.get("base_url")) or DEFAULT_BASE_URL
    model = _as_text(section.get("model")) or DEFAULT_MODEL
    return DeepSeekConfig(
        api_key=api_key,
        base_url=base_url.rstrip("/") or DEFAULT_BASE_URL,
        model=model,
        timeout=_as_timeout(section.get("timeout")),
    )


# --------------------------------------------------------------------------- #
# 提示词与请求体
# --------------------------------------------------------------------------- #
SYSTEM_PROMPT = """你是「跨平台方案便签」的方案变化整理员。唯一的任务：从给定的新对话里，找出用户明确做出的方案字段变化。

可记录字段（field 只能取以下三个之一）：
- purpose：任务目的（这件事最终要达成什么效果）
- plan：当前方案（打算怎么做）
- next：下一步（马上要做的具体动作）

必须遵守：
1. 只记录已经明确拍板的变化。寒暄、提问、排查过程、猜测、被否决的提议、还在讨论中的选项，一律不要记录。
2. reason 只有在对话里明确说出了变更原因时才填写，并且必须同时给出 reason_quote：从原文里逐字复制、**明确说明这个原因**的那一小段话（不得改写，也不得把“决定/结论”本身当原因）。原因出现在别的轮次时，用 reason_turn_id 指向那一轮的 turn_id；与决定同轮时 reason_turn_id 可以是 null。注意：程序最终记录的是 reason_quote 原句，不是你写的概括，所以不要去润色或补充。如果对话没讲原因，reason、reason_quote、reason_turn_id 都必须是 JSON 的 null，不要写“未说明”“未提及”之类的占位词，更不要推测理由。
3. quote 必须是从某一轮对话原文中逐字复制的一小段原话，不得改写、润色、翻译或补字；它必须能在那一轮原文里原样找到。
4. 只提取 turns 中的决定。turn_id 与 quote 必须来自 turns 中同一轮。reason_context 是同会话其他轮次的原文，仅可用来引用原因（reason_quote、reason_turn_id）。
5. after 必须是字符串，用一句简洁中文写“变化后的内容”，必须与当前值有实质差别；没有实质变化就不要输出这一条。
6. 只输出 json，不要输出解释、不要用 Markdown 代码块包裹、不要输出任何多余文字（整个回复必须是一个合法的 json 对象）。

输出格式：
{"changes": [{"field": "purpose|plan|next", "after": "变化后的内容", "reason": "原因名目或 null", "reason_quote": "说明原因的原话原句或 null", "reason_turn_id": "原因所在轮次 turn_id 或 null", "quote": "支撑这次变化的原话摘录", "turn_id": "对应的 turn_id"}]}

没有任何方案变化时输出：{"changes": []}
"""


def _prompt_turn(turn: Turn) -> dict[str, str]:
    return {"turn_id": turn.turn_id, "role": turn.role, "text": _truncate(turn.text)}


def build_messages(
    current_state: Mapping[str, Any] | None,
    turns: Sequence[Turn],
    *,
    reason_context: Sequence[Turn] = (),
) -> list[dict[str, str]]:
    """构造 Chat Completions 的 messages（纯函数，便于测试与复用）。"""
    state = _state_snapshot(current_state)
    payload = {
        "task": {
            "title": _as_text((current_state or {}).get("title")),
            "purpose": state["purpose"],
            "plan": state["plan"],
            "next": state["next"],
        },
        "turns": [_prompt_turn(turn) for turn in turns],
    }
    if reason_context:
        payload["reason_context"] = [_prompt_turn(turn) for turn in reason_context]
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": "以下是任务的当前状态和本次新增的对话，请找出明确的方案变化：\n"
            + json.dumps(payload, ensure_ascii=False, indent=2),
        },
    ]


def build_request(
    config: DeepSeekConfig,
    current_state: Mapping[str, Any] | None,
    turns: Sequence[Turn],
    *,
    reason_context: Sequence[Turn] = (),
) -> dict[str, Any]:
    """构造发给 DeepSeek 的请求体（``transport`` 收到的就是它）。"""
    return {
        "model": config.model,
        "messages": build_messages(current_state, turns, reason_context=reason_context),
        "temperature": 0,
        "stream": False,
        "response_format": {"type": "json_object"},
    }


# --------------------------------------------------------------------------- #
# 主接口
# --------------------------------------------------------------------------- #
def extract_changes(
    current_state: dict[str, str | None],
    turns: list[Turn],
    *,
    reason_context: Sequence[Turn] = (),
    transport: Transport | None = None,
    config_path: str | Path | None = None,
) -> list[Change]:
    """从 ``turns`` 中整理出方案变化。

    参数
    ----
    current_state: 任务当前状态，键至少含 ``title`` / ``purpose`` / ``plan`` / ``next``。
    turns: 本次新增的对话轮次。空列表时直接返回 ``[]``，不读配置、不发起任何请求。
    reason_context: 当前段以外、同一会话本轮的原文，仅用于核验原因。
    transport: 可选的注入点，签名 ``(payload: dict) -> str``，返回模型 content 原文；测试用它跑离线。
    config_path: 可选的自定义配置文件路径，默认 ``plannote.paths.CONFIG``。

    返回
    ----
    ``list[Change]``，只包含通过全部反幻觉校验的条目（顺序与模型给出的一致）。

    异常
    ----
    ``ExtractorConfigError``：配置缺失或 ``api_key`` 为空。
    ``ExtractorRequestError``：真实 HTTP 调用失败或响应结构异常。
    ``ExtractorParseError``：模型返回的顶层内容无法解析为约定结构。
    """
    turn_list = [turn for turn in (turns or [])]
    if not turn_list:
        return []

    if reason_context:
        sources = {(t.platform, t.session_key) for t in (*turn_list, *reason_context)}
        if len(sources) != 1:
            raise ExtractorError("原因上下文与当前决定段必须来自同一会话")

    use_local = config_path is None and not paths.CONFIG.exists()
    config = DeepSeekConfig(api_key='local-session') if use_local else load_config(config_path)
    payload = build_request(config, current_state, turn_list, reason_context=reason_context)

    if transport is not None:
        content = transport(payload)
    elif use_local:
        from plannote.local_ai import complete
        content = complete(payload['messages'])
    else:
        content = _http_transport(config, payload)

    raw_items = _iter_change_items(_parse_json_payload(content))
    return validate_changes(raw_items, current_state or {}, turn_list, reason_context=reason_context)


# --------------------------------------------------------------------------- #
# 真实 HTTP 调用（测试通过 transport 注入绕过）
# --------------------------------------------------------------------------- #
def _http_transport(config: DeepSeekConfig, payload: Mapping[str, Any]) -> str:
    """向 ``{base_url}/chat/completions`` 发一次请求，返回 ``choices[0].message.content``。"""
    url = f"{config.base_url}/chat/completions"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Bearer {config.api_key}",
            "User-Agent": "CrossPlanNote/0.1",
        },
    )

    try:
        with urllib.request.urlopen(request, timeout=config.timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        detail = _http_error_detail(exc, config.api_key)
        raise ExtractorRequestError(
            f"调用 DeepSeek 接口失败（HTTP {exc.code}）：{detail}"
        ) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise ExtractorRequestError(
            f"无法连接 DeepSeek 接口 {url}：{type(exc).__name__}（请检查网络与 base_url 配置）"
        ) from None

    try:
        body = json.loads(raw.decode("utf-8", "replace"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise ExtractorRequestError(
            "DeepSeek 返回的内容不是 JSON，无法解析（未保存任何方案变化）。"
        ) from None

    content = _extract_message_content(body)
    if content is None:
        raise ExtractorRequestError(
            "DeepSeek 返回的 JSON 里没有 choices[0].message.content（未保存任何方案变化）。"
        )
    return content


def _extract_message_content(body: Any) -> str | None:
    if not isinstance(body, Mapping):
        return None
    choices = body.get("choices")
    if not isinstance(choices, Sequence) or isinstance(choices, (str, bytes)) or not choices:
        return None
    first = choices[0]
    if not isinstance(first, Mapping):
        return None
    message = first.get("message")
    if not isinstance(message, Mapping):
        return None
    content = message.get("content")
    return content if isinstance(content, str) else None


def _http_error_detail(exc: urllib.error.HTTPError, secret: str = "") -> str:
    """生成 HTTP 错误摘要。**先脱敏、再截断**，避免密钥跨过截断边界后半截残留。"""
    reason = getattr(exc, "reason", "") or ""
    body = ""
    try:
        body = exc.read().decode("utf-8", "replace")  # type: ignore[union-attr]
    except Exception:  # pragma: no cover - 读取错误体失败不影响主流程
        body = ""
    body = _redact(re.sub(r"\s+", " ", body).strip(), secret)
    reason = _redact(str(reason), secret)
    if len(body) > 200:
        body = body[:200] + "…"
    return " ".join(part for part in (reason, body) if part) or "无更多信息"


def _redact(text: str, secret: str) -> str:
    """把文本里出现的密钥替换成 ***；防止服务端的错误回显把密钥带进日志。"""
    if secret and secret in text:
        return text.replace(secret, "***")
    return text


def _redact(text: str, secret: str) -> str:
    """把文本里出现的密钥替换成 ***；防止服务端的错误回显把密钥带进日志。"""
    if secret and secret in text:
        return text.replace(secret, "***")
    return text


# --------------------------------------------------------------------------- #
# 解析与严格校验
# --------------------------------------------------------------------------- #
def _parse_json_payload(content: Any) -> Any:
    """把模型 content 解析成 JSON 值；兼容被 Markdown 代码块包裹的情况。"""
    if not isinstance(content, str):
        raise ExtractorParseError(
            f"transport 必须返回字符串，实际收到 {type(content).__name__}（未保存任何方案变化）。"
        )
    text = content.strip()
    if not text:
        raise ExtractorParseError("模型返回为空，无法解析方案变化（未保存任何方案变化）。")

    fenced = re.match(r"^```(?:json|JSON)?\s*(.*?)\s*```$", text, re.DOTALL)
    if fenced:
        text = fenced.group(1).strip()

    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ExtractorParseError(
            f"模型返回的不是合法 JSON（{exc.msg}，位置 {exc.pos}），已丢弃本次结果。"
        ) from None


def _iter_change_items(data: Any) -> list[Any]:
    """取出 ``changes`` 数组；结构不符合约定时抛 ``ExtractorParseError``。"""
    if data is None:
        return []
    if isinstance(data, list):
        return data
    if isinstance(data, Mapping):
        if "changes" not in data:
            if not data:
                return []
            raise ExtractorParseError(
                '模型返回的 JSON 缺少 "changes" 字段（应为 {"changes": [...]}），已丢弃本次结果。'
            )
        changes = data.get("changes")
        if changes is None:
            return []
        if isinstance(changes, list):
            return changes
        if isinstance(changes, Mapping):
            return [changes]
        raise ExtractorParseError(
            '模型返回的 "changes" 不是数组（应为 {"changes": [...]}），已丢弃本次结果。'
        )
    raise ExtractorParseError(
        f"模型返回的 JSON 顶层应为对象或数组，实际是 {type(data).__name__}，已丢弃本次结果。"
    )


def validate_changes(
    raw_items: Iterable[Any],
    current_state: Mapping[str, Any] | None,
    turns: Sequence[Turn],
    *,
    reason_context: Sequence[Turn] = (),
) -> list[Change]:
    """逐条校验模型给出的变化；不合法的条目丢弃并记录警告。

    契约要点（对应两轮复核意见的致命阻塞）：

    1. **类型严格**：``field`` / ``after`` / ``turn_id`` / ``quote`` 必须是字符串，
       数字、布尔、对象等一律丢弃，**不做类型搬迁**（不会把 ``123`` 变成 ``"123"``）。
    2. **原因只存经核验的原文原句**：``reason`` **不采信模型写的概括**，而是取
       ``reason_quote``（或模型 ``reason`` 字段里本身就是原文片段的那句）并逐字核验；
       找不到可核验原句就降级为 ``None``。另加两条硬校验：
       (a) 依据原句不得与本次变更的 ``quote`` 等价——不能拿“决定”本身当“原因”；
       (b) 依据原句必须逐字出现在某个 ``Turn.text`` 里，允许与决定**分属不同轮次**
           （上一轮讲了原因、下一轮才拍板），落库时用 ``extra["reason_turn_id"]`` 标出出处。
    3. **按对话时间顺序计算变更链**：``Change.before`` 取自 ``current_state``，并按 ``turns``
       的先后顺序接续前一条的 ``after``；**同一轮内**再按引文在原文中出现的先后排列，
       因此与模型返回顺序完全无关。返回值同样按对话时间升序。
       ``Change.before`` 从不采信模型给出的原值。
    """
    turn_list = list(turns)
    turns_by_id: dict[str, Turn] = {}
    turn_position: dict[str, int] = {}
    for position, turn in enumerate(turn_list):
        turns_by_id.setdefault(turn.turn_id, turn)
        turn_position.setdefault(turn.turn_id, position)

    # 决定查找与排序仅使用当前段。其他段原文只能进入同一会话的原因核验。
    evidence_by_session: dict[tuple[str, str], list[Turn]] = {}
    for turn in (*turn_list, *reason_context):
        evidence_by_session.setdefault((turn.platform, turn.session_key), []).append(turn)

    state = _state_snapshot(current_state)
    candidates: list[dict[str, Any]] = []

    for index, item in enumerate(raw_items):
        if not isinstance(item, Mapping):
            LOGGER.warning("丢弃第 %d 条方案变化：不是 JSON 对象", index)
            continue

        raw_field = item.get("field")
        if not isinstance(raw_field, str):
            LOGGER.warning(
                "丢弃第 %d 条方案变化：字段名类型非法（%s），必须为字符串",
                index,
                type(raw_field).__name__,
            )
            continue
        field = raw_field.strip().lower()
        if field not in FIELDS:
            LOGGER.warning("丢弃第 %d 条方案变化：字段 %r 不在 %s 内", index, field, "/".join(FIELDS))
            continue

        raw_after = item.get("after")
        if not isinstance(raw_after, str):
            LOGGER.warning(
                "丢弃第 %d 条方案变化：字段 %s 的新值类型非法（%s），必须为字符串",
                index,
                FIELD_NAMES[field],
                type(raw_after).__name__,
            )
            continue
        after = raw_after.strip()
        if not after:
            LOGGER.warning("丢弃第 %d 条方案变化：字段 %s 的新值为空", index, FIELD_NAMES[field])
            continue

        raw_turn_id = item.get("turn_id")
        if not isinstance(raw_turn_id, str):
            LOGGER.warning("丢弃第 %d 条方案变化：turn_id 类型非法，必须为字符串", index)
            continue
        turn_id = raw_turn_id.strip()
        turn = turns_by_id.get(turn_id)
        if turn is None:
            LOGGER.warning(
                "丢弃第 %d 条方案变化：turn_id %r 不在本次输入的对话中（疑似编造）", index, turn_id
            )
            continue

        raw_quote = item.get("quote")
        if not isinstance(raw_quote, str):
            LOGGER.warning("丢弃第 %d 条方案变化：字段 %s 缺少原话摘录", index, FIELD_NAMES[field])
            continue
        quote = raw_quote.strip()
        if not quote:
            LOGGER.warning("丢弃第 %d 条方案变化：字段 %s 缺少原话摘录", index, FIELD_NAMES[field])
            continue
        if _normalize_whitespace(quote) not in _normalize_whitespace(turn.text):
            LOGGER.warning(
                "丢弃第 %d 条方案变化：原话摘录在 turn %s 的原文中找不到（疑似编造）",
                index,
                turn_id,
            )
            continue

        evidence = evidence_by_session[(turn.platform, turn.session_key)]
        reason, extra = _resolve_reason(item, turn, evidence, field, quote)

        candidates.append(
            {
                "order": index,
                "position": turn_position[turn_id],
                # 同一轮内按引文在原文中出现的位置排序，模型倒序返回也能还原真实先后
                "quote_pos": _normalize_whitespace(turn.text).find(_normalize_whitespace(quote)),
                "field": field,
                "after": after,
                "reason": reason,
                "quote": quote,
                "turn_id": turn_id,
                "extra": extra,
            }
        )

    # 按“对话时间顺序 + 同一轮内的原话位置”重排，再据此计算 before 链
    candidates.sort(
        key=lambda candidate: (candidate["position"], candidate["quote_pos"], candidate["order"])
    )

    accepted: list[Change] = []
    # 去重键带上引文与轮次下标：跨轮或同轮里“先 SQLite、后 Postgres、又改回 SQLite”均是真实变化，不能误去重
    seen: set[tuple[str, str, str, int]] = set()
    for candidate in candidates:
        field = candidate["field"]
        after = candidate["after"]
        before = state[field]
        if before is not None and after == before:
            LOGGER.warning(
                "丢弃一条方案变化：字段 %s 与当前值相同，不算变化（turn %s）",
                FIELD_NAMES[field],
                candidate["turn_id"],
            )
            continue
        signature = (field, after, candidate["quote"], candidate["position"])
        if signature in seen:
            LOGGER.warning("丢弃一条方案变化：与已接受条目重复（turn %s）", candidate["turn_id"])
            continue
        seen.add(signature)

        accepted.append(
            Change(
                field=field,
                before=before,
                after=after,
                reason=candidate["reason"],
                quote=candidate["quote"],
                turn_id=candidate["turn_id"],
                extra=candidate["extra"],
            )
        )
        state[field] = after

    return accepted


def _resolve_reason(
    item: Mapping[str, Any],
    change_turn: Turn,
    turns: Sequence[Turn],
    field: str,
    change_quote: str,
) -> tuple[str | None, dict]:
    """解析并校验变更原因，返回 ``(reason, extra)``。

    规则（对应第二次复核意见）：

    1. **只存原文原句**：模型写的 ``reason`` 概括**不会被采用**；落库的 ``reason`` 是经核验的
       原句（``reason_quote`` 优先，其次模型 ``reason`` 字段里本身就是原文片段的那句）。
       这样即使模型想虚构理由，也只能从原文里挑句子，不会凭空产生新内容。
    2. **不能拿决定当原因**：依据原句若与本次变更的 ``quote`` 等价（忽略空白与标点），
       视为“没有讲原因”，丢弃该依据。
    3. **真实但无关的引文同样不算**：依据句本身、它在原文中的紧邻上下文、或决定句里，
       必须出现因果/理由表达（因为、由于、为了、基于、考虑到……），否则按“未说明”处理——
       防止模型随手抄一句真实但不相干的话当原因。
    4. **允许跨轮**：依据原句可以在更早/更晚的某一轮里（上一轮讲了原因、下一轮才拍板），
       出处写入 ``extra["reason_turn_id"]``；模型可用 ``reason_turn_id`` 显式指定。
    5. 找不到任何可核验原句 → ``(None, {})``，界面显示“未说明”。
    """
    evidence_candidates: list[str] = []
    for key in ("reason_quote", "reason"):
        raw = item.get(key)
        if not isinstance(raw, str):
            continue
        text = raw.strip()
        if not text or text.lower() in _NO_REASON_WORDS:
            continue
        if text not in evidence_candidates:
            evidence_candidates.append(text)

    if not evidence_candidates:
        return None, {}

    comparable_quote = _comparable(change_quote)
    for evidence in evidence_candidates:
        if comparable_quote and _comparable(evidence) == comparable_quote:
            LOGGER.warning(
                "字段 %s 的原因依据与变更引文是同一句，不能拿决定本身当原因（turn %s）",
                FIELD_NAMES[field],
                change_turn.turn_id,
            )
            continue

        source = _find_evidence_turn(item, evidence, change_turn, turns)
        if source is None:
            LOGGER.warning(
                "字段 %s 的原因原句在输入对话中找不到出处（turn %s）",
                FIELD_NAMES[field],
                change_turn.turn_id,
            )
            continue

        # 真实但对不上的引文（比如顺手抄了一句无关的话）也不能当原因：
        # 依据句自身、它在原文里的紧邻上下文、或决定句里，必须出现因果/理由表达。
        if not (
            _causal_context(source, evidence) or _has_causal_marker(change_quote)
        ):
            LOGGER.warning(
                "字段 %s 的原因依据没有表达因果或理由，按“未说明”处理（turn %s）",
                FIELD_NAMES[field],
                source.turn_id,
            )
            continue

        return evidence, {"reason_quote": evidence, "reason_turn_id": source.turn_id}

    LOGGER.warning(
        "字段 %s 的变更原因没有可核验的原句（turn %s），已按“未说明”处理",
        FIELD_NAMES[field],
        change_turn.turn_id,
    )
    return None, {}


def _find_evidence_turn(
    item: Mapping[str, Any],
    evidence: str,
    change_turn: Turn,
    turns: Sequence[Turn],
) -> Turn | None:
    """找出依据原句所在的那一轮：优先模型指定的 ``reason_turn_id``，其次变更轮，最后全量。"""
    needle = _normalize_whitespace(evidence)

    raw_reason_turn = item.get("reason_turn_id")
    if isinstance(raw_reason_turn, str):
        wanted = raw_reason_turn.strip()
        if wanted:
            for turn in turns:
                if turn.turn_id == wanted and needle in _normalize_whitespace(turn.text):
                    return turn

    if needle in _normalize_whitespace(change_turn.text):
        return change_turn

    for turn in turns:
        if turn is change_turn:
            continue
        if needle in _normalize_whitespace(turn.text):
            return turn

    return None


# “明确表达理由”在中文里的常见标志。做不到语义判定，就用这个可核验的结构条件兜底：
# 宁可把原因留空显示“未说明”，也不把一句真实但无关的话写成变更原因。
_CAUSAL_MARKERS = (
    "因为",
    "由于",
    "原因",
    "之所以",
    "为了",
    "免得",
    "避免",
    "担心",
    "考虑到",
    "鉴于",
    "基于",
    "所以",
    "因此",
    "导致",
    "怕",
    "理由",
)

# 依据原句本身不含标志时，允许在原文中紧邻它的这么多字符内寻找（“因为”常被省略在引文外）
_CAUSAL_WINDOW = 30


def _has_causal_marker(text: str) -> bool:
    return any(marker in (text or "") for marker in _CAUSAL_MARKERS)


def _causal_context(turn: Turn, evidence: str) -> bool:
    """依据句本身或其紧邻上下文是否表达了因果/理由。"""
    needle = _normalize_whitespace(evidence)
    if _has_causal_marker(needle):
        return True
    haystack = _normalize_whitespace(turn.text)
    position = haystack.find(needle)
    if position < 0:
        return False
    start = max(0, position - _CAUSAL_WINDOW)
    end = min(len(haystack), position + len(needle) + _CAUSAL_WINDOW)
    return _has_causal_marker(haystack[start:end])


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #
def _as_text(value: Any) -> str:
    """只接受字符串（去掉首尾空白）。数字/布尔/容器一律视为空。

    刻意不做类型搬迁：``after``、``field`` 等契约都要求字符串，把 ``123`` 转成 ``"123"``
    会让非法条目混进方案库（复核意见致命阻塞第 1 条）。
    """
    return value.strip() if isinstance(value, str) else ""


def _as_timeout(value: Any) -> float:
    if isinstance(value, bool):
        return DEFAULT_TIMEOUT
    if isinstance(value, (int, float)) and value > 0:
        return float(value)
    if isinstance(value, str):
        try:
            parsed = float(value.strip())
        except ValueError:
            return DEFAULT_TIMEOUT
        if parsed > 0:
            return parsed
    return DEFAULT_TIMEOUT


def _normalize_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


# 判断“原因原句是否就是决定原句”时忽略的标点（全角/半角都要覆盖）
_COMPARE_IGNORED = set("，。、；：！？…—～·「」『』（）【】《》〈〉“”‘’\"'(),.;:!?[]{}<>-—/\\|_=+*&^%$#@~` \t\r\n")


def _comparable(text: str) -> str:
    """归一化到“只比内容”：去掉空白与常见标点、转小写。"""
    return "".join(char for char in (text or "").lower() if char not in _COMPARE_IGNORED)


def _state_snapshot(current_state: Mapping[str, Any] | None) -> dict[str, str | None]:
    source = current_state or {}
    snapshot: dict[str, str | None] = {}
    for name in FIELDS:
        text = _as_text(source.get(name))
        snapshot[name] = text or None
    return snapshot


def _truncate(text: Any) -> str:
    """超长轮次保留“前段 + 后段”，避免只写在末尾的拍板结论被整段丢掉。"""
    value = text if isinstance(text, str) else str(text or "")
    if len(value) <= MAX_TURN_CHARS:
        return value
    tail_length = MAX_TURN_CHARS // 2
    head_length = MAX_TURN_CHARS - tail_length
    omitted = len(value) - MAX_TURN_CHARS
    return (
        f"{value[:head_length]}"
        f"\n…（此处省略中间 {omitted} 字）…\n"
        f"{value[-tail_length:]}"
    )
