"""``plannote.extract`` 的离线测试。

所有用例一律通过 ``transport`` 注入模拟响应（或 mock 掉 ``urlopen``），
**不发起任何真实 API 请求、不产生费用、不需要真实 DeepSeek Key**。

运行方式（任选其一）：
    python tests\\test_extract.py -v
    python -m unittest discover -s tests -p "test_extract.py" -v
"""
from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from plannote import extract  # noqa: E402  （必须在 sys.path 调整之后导入）
from plannote.models import Change, Turn  # noqa: E402


# --------------------------------------------------------------------------- #
# 测试辅助
# --------------------------------------------------------------------------- #
FAKE_KEY = "sk-test-fake-key-not-real"


def make_turn(
    turn_id: str,
    role: str,
    text: str,
    *,
    platform: str = "codex",
    session_key: str = "thread-1",
) -> Turn:
    return Turn(
        platform=platform,
        session_key=session_key,
        turn_id=turn_id,
        ts="2026-11-22T10:00:00Z",
        role=role,  # type: ignore[arg-type]
        text=text,
    )


def changes_json(*items: dict) -> str:
    return json.dumps({"changes": list(items)}, ensure_ascii=False)


class RecordingTransport:
    """把收到的请求体记下来，并回放预设的模型返回内容。"""

    def __init__(self, content):
        self.content = content
        self.payloads: list[dict] = []

    @property
    def calls(self) -> int:
        return len(self.payloads)

    def __call__(self, payload):
        self.payloads.append(dict(payload))
        return self.content


class ExtractorTestCase(unittest.TestCase):
    """提供临时目录 + 假 Key 的 config.toml。

    另外默认把 ``urlopen`` 打桩成抛 AssertionError：任何用例若不小心走了真实网络分支，
    会立刻失败而不是真的去请求 DeepSeek（避免意外产生费用）。
    需要验证 HTTP 分支的用例在自己的 ``mock.patch.object`` 里覆盖这个桩即可。
    """

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmpdir = Path(tmp.name)
        self.config_path = self.write_config()

        network_guard = mock.patch.object(
            extract.urllib.request,
            "urlopen",
            side_effect=AssertionError("测试中禁止发起真实网络请求，请使用 transport 注入"),
        )
        network_guard.start()
        self.addCleanup(network_guard.stop)

    def write_config(
        self,
        *,
        api_key: str = FAKE_KEY,
        base_url: str | None = "https://api.deepseek.com",
        model: str | None = "deepseek-chat",
        tail: str = "",
    ) -> Path:
        lines = ["[deepseek]", f'api_key = "{api_key}"']
        if base_url is not None:
            lines.append(f'base_url = "{base_url}"')
        if model is not None:
            lines.append(f'model = "{model}"')
        path = self.tmpdir / "config.toml"
        path.write_text("\n".join(lines) + "\n" + tail, encoding="utf-8")
        return path

    def state(self, **override) -> dict:
        base = {
            "title": "跨平台方案便签",
            "purpose": "统一记录各平台方案演变",
            "plan": "使用 SQLite 存储方案",
            "next": "先做四平台会话识别探针",
        }
        base.update(override)
        return base

    def extract_with(self, content, turns, state=None, config_path=None):
        transport = RecordingTransport(content)
        result = extract.extract_changes(
            self.state() if state is None else state,
            turns,
            transport=transport,
            config_path=self.config_path if config_path is None else config_path,
        )
        return result, transport


# --------------------------------------------------------------------------- #
# 1. 正常识别
# --------------------------------------------------------------------------- #
class TestNormalExtraction(ExtractorTestCase):
    def test_explicit_change_with_reason(self):
        turns = [
            make_turn("t1", "user", "这版先怎么做存储？"),
            make_turn("t2", "user", "我们把存储从 SQLite 换成 Postgres 吧，因为并发写入老出问题。"),
            make_turn("t3", "ai", "好的，那就改成 Postgres。"),
        ]
        result, transport = self.extract_with(
            changes_json(
                {
                    "field": "plan",
                    "after": "改用 Postgres 存储方案",
                    "reason": "并发写入老出问题",
                    "quote": "我们把存储从 SQLite 换成 Postgres 吧",
                    "turn_id": "t2",
                }
            ),
            turns,
        )

        self.assertEqual(transport.calls, 1)
        self.assertEqual(len(result), 1)
        change = result[0]
        self.assertIsInstance(change, Change)
        self.assertEqual(change.field, "plan")
        self.assertEqual(change.before, "使用 SQLite 存储方案")
        self.assertEqual(change.after, "改用 Postgres 存储方案")
        self.assertEqual(change.reason, "并发写入老出问题")
        self.assertEqual(change.quote, "我们把存储从 SQLite 换成 Postgres 吧")
        self.assertEqual(change.turn_id, "t2")

    def test_change_without_reason_is_none(self):
        turns = [make_turn("t1", "user", "下一步先做存储层的单元测试。")]
        result, _ = self.extract_with(
            changes_json(
                {
                    "field": "next",
                    "after": "先做存储层单元测试",
                    "reason": None,
                    "quote": "下一步先做存储层的单元测试",
                    "turn_id": "t1",
                }
            ),
            turns,
        )
        self.assertEqual(len(result), 1)
        self.assertIsNone(result[0].reason)

    def test_placeholder_reason_is_normalized_to_none(self):
        turns = [make_turn("t1", "user", "下一步先做存储层的单元测试。")]
        for placeholder in (None, "", "   ", "未说明", "未提及", "未知", "N/A", "null", "无", "-"):
            with self.subTest(reason=placeholder):
                result, _ = self.extract_with(
                    changes_json(
                        {
                            "field": "next",
                            "after": "先做存储层单元测试",
                            "reason": placeholder,
                            "quote": "下一步先做存储层的单元测试",
                            "turn_id": "t1",
                        }
                    ),
                    turns,
                )
                self.assertEqual(len(result), 1)
                self.assertIsNone(result[0].reason)

    def test_purpose_change_with_before_from_current_state(self):
        turns = [make_turn("t1", "user", "这件事的目的其实是要少花钱、少重复劳动。")]
        result, _ = self.extract_with(
            changes_json(
                {
                    "field": "purpose",
                    "after": "减少跨平台重复劳动和费用",
                    "reason": None,
                    "quote": "这件事的目的其实是要少花钱、少重复劳动",
                    "turn_id": "t1",
                }
            ),
            turns,
        )
        self.assertEqual(result[0].before, "统一记录各平台方案演变")
        self.assertEqual(result[0].field, "purpose")

    def test_quote_matching_ignores_whitespace_differences(self):
        turns = [make_turn("t1", "user", "我们\n把存储\n换成 Postgres 吧")]
        result, _ = self.extract_with(
            changes_json(
                {
                    "field": "plan",
                    "after": "改用 Postgres",
                    "reason": None,
                    "quote": "把存储 换成 Postgres",
                    "turn_id": "t1",
                }
            ),
            turns,
        )
        self.assertEqual(len(result), 1)

    def test_multiple_changes_same_field_chain_before(self):
        turns = [
            make_turn("t1", "user", "先把方案改成 A：只做只读探针。"),
            make_turn("t2", "user", "再改成 B：探针之外加上按钮演示。"),
        ]
        result, _ = self.extract_with(
            changes_json(
                {
                    "field": "plan",
                    "after": "先只做只读探针",
                    "reason": None,
                    "quote": "先把方案改成 A：只做只读探针",
                    "turn_id": "t1",
                },
                {
                    "field": "plan",
                    "after": "探针之外加上按钮演示",
                    "reason": None,
                    "quote": "再改成 B：探针之外加上按钮演示",
                    "turn_id": "t2",
                },
            ),
            turns,
        )
        self.assertEqual([c.after for c in result], ["先只做只读探针", "探针之外加上按钮演示"])
        self.assertEqual(result[0].before, "使用 SQLite 存储方案")
        self.assertEqual(result[1].before, "先只做只读探针")

    def test_markdown_fenced_json_is_accepted(self):
        turns = [make_turn("t1", "user", "下一步先做存储层的单元测试。")]
        content = "```json\n" + changes_json(
            {
                "field": "next",
                "after": "先做存储层单元测试",
                "reason": None,
                "quote": "下一步先做存储层的单元测试",
                "turn_id": "t1",
            }
        ) + "\n```"
        result, _ = self.extract_with(content, turns)
        self.assertEqual(len(result), 1)


# --------------------------------------------------------------------------- #
# 2. 无方案变化
# --------------------------------------------------------------------------- #
class TestNoChange(ExtractorTestCase):
    def test_chitchat_yields_no_changes(self):
        turns = [
            make_turn("t1", "user", "今天先到这吧，辛苦了。"),
            make_turn("t2", "ai", "好的，随时叫我。"),
        ]
        result, transport = self.extract_with(changes_json(), turns)
        self.assertEqual(transport.calls, 1)
        self.assertEqual(result, [])

    def test_empty_changes_key_is_accepted(self):
        turns = [make_turn("t1", "user", "嗯。")]
        result, _ = self.extract_with('{"changes": []}', turns)
        self.assertEqual(result, [])

    def test_empty_object_is_treated_as_no_change(self):
        turns = [make_turn("t1", "user", "嗯。")]
        result, _ = self.extract_with("{}", turns)
        self.assertEqual(result, [])


# --------------------------------------------------------------------------- #
# 3. 反幻觉校验
# --------------------------------------------------------------------------- #
class TestHallucinationGuard(ExtractorTestCase):
    def test_hallucinations_are_all_dropped(self):
        turns = [make_turn("t1", "user", "我们把方案改成先做探针验证。")]
        bogus = [
            # 编造的 turn_id
            {
                "field": "plan",
                "after": "先用探针验证",
                "reason": None,
                "quote": "我们把方案改成先做探针验证",
                "turn_id": "t-不存在",
            },
            # 原话不在原文里
            {
                "field": "plan",
                "after": "先写单元测试",
                "reason": None,
                "quote": "这句话根本不在对话里",
                "turn_id": "t1",
            },
            # 非法字段
            {
                "field": "deadline",
                "after": "下周五",
                "reason": None,
                "quote": "我们把方案改成先做探针验证",
                "turn_id": "t1",
            },
            # 新值为空
            {
                "field": "next",
                "after": "   ",
                "reason": None,
                "quote": "我们把方案改成先做探针验证",
                "turn_id": "t1",
            },
            # 与当前值相同，不算变化
            {
                "field": "purpose",
                "after": "统一记录各平台方案演变",
                "reason": None,
                "quote": "我们把方案改成先做探针验证",
                "turn_id": "t1",
            },
            # 缺少原话摘录
            {"field": "next", "after": "先做探针", "reason": None, "turn_id": "t1"},
            # 新值类型不合法
            {
                "field": "next",
                "after": {"nested": "不是字符串"},
                "reason": None,
                "quote": "我们把方案改成先做探针验证",
                "turn_id": "t1",
            },
            # 整条不是对象
            "乱入的字符串",
            [1, 2, 3],
        ]
        with self.assertLogs("plannote.extract", level="WARNING") as logs:
            result, _ = self.extract_with(changes_json(*bogus), turns)
        self.assertEqual(result, [])
        self.assertTrue(any("丢弃" in line for line in logs.output))

    def test_only_valid_items_survive_mixed_batch(self):
        turns = [
            make_turn("t1", "user", "我们把方案改成先做探针验证。"),
            make_turn("t2", "user", "下一步就先跑 test_detect。"),
        ]
        items = [
            {  # 合法
                "field": "plan",
                "after": "先做四平台探针验证",
                "reason": None,
                "quote": "我们把方案改成先做探针验证",
                "turn_id": "t1",
            },
            {  # 编造 turn_id，应被丢弃
                "field": "next",
                "after": "先跑 test_store",
                "reason": None,
                "quote": "下一步就先跑 test_detect",
                "turn_id": "t9",
            },
            {  # 合法
                "field": "next",
                "after": "先跑 test_detect",
                "reason": None,
                "quote": "下一步就先跑 test_detect",
                "turn_id": "t2",
            },
        ]
        with self.assertLogs("plannote.extract", level="WARNING"):
            result, _ = self.extract_with(changes_json(*items), turns)
        self.assertEqual([(c.field, c.after) for c in result], [
            ("plan", "先做四平台探针验证"),
            ("next", "先跑 test_detect"),
        ])

    def test_duplicate_items_are_collapsed(self):
        turns = [make_turn("t1", "user", "我们把方案改成先做探针验证。")]
        item = {
            "field": "plan",
            "after": "先做四平台探针验证",
            "reason": None,
            "quote": "我们把方案改成先做探针验证",
            "turn_id": "t1",
        }
        with self.assertLogs("plannote.extract", level="WARNING"):
            result, _ = self.extract_with(changes_json(item, dict(item)), turns)
        self.assertEqual(len(result), 1)

    def test_broken_json_raises_explicit_parse_error(self):
        turns = [make_turn("t1", "user", "随便说一句。")]
        broken_payloads = [
            '{"changes": [',
            "这不是 JSON",
            "",
            "   ",
            '{"changes": "oop"}',
            '{"foo": 1}',
            "42",
            '"就一个字符串"',
            '{"changes": [1, 2,',
        ]
        for payload in broken_payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(extract.ExtractorParseError) as ctx:
                    self.extract_with(payload, turns)
                self.assertIsInstance(ctx.exception, extract.ExtractorError)
                # 异常信息里不应带上模型原文（避免日志里堆脏数据）
                self.assertNotIn("就一个字符串", str(ctx.exception))


# --------------------------------------------------------------------------- #
# 4. 配置加载
# --------------------------------------------------------------------------- #
class TestConfigLoading(ExtractorTestCase):
    def test_missing_config_file(self):
        missing = self.tmpdir / "definitely-missing.toml"
        self.assertFalse(missing.exists())
        with self.assertRaises(extract.ExtractorConfigError) as ctx:
            extract.extract_changes(
                self.state(), [make_turn("t1", "user", "你好")], config_path=missing
            )
        message = str(ctx.exception)
        self.assertIn("config.example.toml", message)
        self.assertIn("config.toml", message)
        self.assertNotIn(FAKE_KEY, message)
        self.assertNotIn("Bearer", message)

    def test_missing_config_file_does_not_touch_network(self):
        """缺配置时必须在发请求之前就失败，绝不能带着空 Key 去联网。"""
        with self.assertRaises(extract.ExtractorConfigError):
            extract.extract_changes(
                self.state(),
                [make_turn("t1", "user", "你好")],
                config_path=self.tmpdir / "definitely-missing.toml",
            )

    def test_empty_api_key(self):
        path = self.write_config(api_key="", tail='\n[other]\ntoken = "sk-secret-abc"\n')
        with self.assertRaises(extract.ExtractorConfigError) as ctx:
            extract.extract_changes(
                self.state(), [make_turn("t1", "user", "你好")], config_path=path
            )
        message = str(ctx.exception)
        self.assertIn("api_key", message)
        self.assertIn("config.example.toml", message)
        self.assertNotIn("sk-secret-abc", message)
        self.assertNotIn(FAKE_KEY, message)

    def test_blank_api_key(self):
        path = self.write_config(api_key="   ")
        with self.assertRaises(extract.ExtractorConfigError):
            extract.load_config(path)

    def test_missing_deepseek_section(self):
        path = self.tmpdir / "no-section.toml"
        path.write_text('[daemon]\npoll_seconds = 20\n', encoding="utf-8")
        with self.assertRaises(extract.ExtractorConfigError) as ctx:
            extract.load_config(path)
        self.assertIn("[deepseek]", str(ctx.exception))

    def test_invalid_toml(self):
        path = self.tmpdir / "broken.toml"
        path.write_text('[deepseek\napi_key = "x"\n', encoding="utf-8")
        with self.assertRaises(extract.ExtractorConfigError) as ctx:
            extract.load_config(path)
        self.assertNotIn('api_key = "x"', str(ctx.exception))

    def test_defaults_and_repr_do_not_leak_key(self):
        path = self.write_config(api_key="sk-SECRET-do-not-print", base_url=None, model=None)
        config = extract.load_config(path)
        self.assertEqual(config.model, extract.DEFAULT_MODEL)
        self.assertEqual(config.base_url, extract.DEFAULT_BASE_URL)
        self.assertEqual(config.timeout, extract.DEFAULT_TIMEOUT)
        self.assertNotIn("sk-SECRET-do-not-print", repr(config))
        self.assertNotIn("sk-SECRET-do-not-print", str(config))

    def test_base_url_trailing_slash_is_stripped(self):
        path = self.write_config(base_url="https://example.invalid/v1/")
        config = extract.load_config(path)
        self.assertEqual(config.base_url, "https://example.invalid/v1")

    def test_custom_timeout_is_read(self):
        path = self.write_config(tail="timeout = 12.5\n")
        config = extract.load_config(path)
        self.assertEqual(config.timeout, 12.5)


# --------------------------------------------------------------------------- #
# 5. 空输入与真实 HTTP 分支
# --------------------------------------------------------------------------- #
class TestEmptyInputAndHttp(ExtractorTestCase):
    def test_empty_turns_returns_empty_without_reading_config_or_calling_transport(self):
        transport = RecordingTransport("如果被调用就会解析失败")
        result = extract.extract_changes(
            {"title": "x"},
            [],
            transport=transport,
            config_path=self.tmpdir / "根本不存在.toml",
        )
        self.assertEqual(result, [])
        self.assertEqual(transport.calls, 0)
        self.assertEqual(transport.payloads, [])

    def test_request_payload_shape(self):
        turns = [make_turn("t1", "user", "把下一步改成先跑测试。")]
        result, transport = self.extract_with(changes_json(), turns)
        self.assertEqual(result, [])
        self.assertEqual(transport.calls, 1)
        payload = transport.payloads[0]
        self.assertEqual(payload["model"], "deepseek-chat")
        self.assertEqual(payload["temperature"], 0)
        self.assertFalse(payload["stream"])
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        self.assertEqual([m["role"] for m in payload["messages"]], ["system", "user"])
        system_prompt = payload["messages"][0]["content"]
        self.assertIn("purpose", system_prompt)
        self.assertIn("plan", system_prompt)
        self.assertIn("next", system_prompt)
        user_content = payload["messages"][1]["content"]
        self.assertIn("t1", user_content)
        self.assertIn("先跑测试", user_content)
        self.assertIn("使用 SQLite 存储方案", user_content)
        # 密钥绝不能出现在请求体里
        self.assertNotIn(FAKE_KEY, json.dumps(payload, ensure_ascii=False))

    def test_default_http_transport_posts_to_chat_completions(self):
        turns = [make_turn("t1", "user", "我们把整理员固定用 DeepSeek API。")]
        model_output = changes_json(
            {
                "field": "plan",
                "after": "整理员固定使用 DeepSeek API",
                "reason": None,
                "quote": "我们把整理员固定用 DeepSeek API",
                "turn_id": "t1",
            }
        )
        body = {"choices": [{"message": {"role": "assistant", "content": model_output}}]}
        fake_response = mock.MagicMock()
        fake_response.read.return_value = json.dumps(body, ensure_ascii=False).encode("utf-8")
        fake_response.__enter__.return_value = fake_response
        fake_response.__exit__.return_value = False

        with mock.patch.object(extract.urllib.request, "urlopen", return_value=fake_response) as fake_open:
            result = extract.extract_changes(
                self.state(), turns, config_path=self.config_path
            )

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].after, "整理员固定使用 DeepSeek API")
        self.assertEqual(fake_open.call_count, 1)
        request = fake_open.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.deepseek.com/chat/completions")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Authorization"), f"Bearer {FAKE_KEY}")
        self.assertEqual(fake_open.call_args.kwargs.get("timeout"), extract.DEFAULT_TIMEOUT)
        sent = json.loads(request.data.decode("utf-8"))
        self.assertEqual(sent["model"], "deepseek-chat")

    def test_http_error_is_wrapped_without_leaking_key(self):
        turns = [make_turn("t1", "user", "改一下方案。")]
        error = extract.urllib.error.HTTPError(
            url="https://api.deepseek.com/chat/completions",
            code=401,
            msg="Unauthorized",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(b'{"error":"invalid api key"}'),
        )
        with mock.patch.object(extract.urllib.request, "urlopen", side_effect=error):
            with self.assertRaises(extract.ExtractorRequestError) as ctx:
                extract.extract_changes(self.state(), turns, config_path=self.config_path)
        message = str(ctx.exception)
        self.assertIn("401", message)
        self.assertNotIn(FAKE_KEY, message)

    def test_http_error_detail_redacts_echoed_key(self):
        """服务端 401 响应体里如果回显了 Key，异常信息里必须脱敏。"""
        turns = [make_turn("t1", "user", "改一下方案。")]
        echoed = json.dumps(
            {"error": {"message": f"Authentication Fails, Your api key: {FAKE_KEY} is invalid"}},
            ensure_ascii=False,
        ).encode("utf-8")
        error = extract.urllib.error.HTTPError(
            url="https://api.deepseek.com/chat/completions",
            code=401,
            msg="Authorization Required",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(echoed),
        )
        with mock.patch.object(extract.urllib.request, "urlopen", side_effect=error):
            with self.assertRaises(extract.ExtractorRequestError) as ctx:
                extract.extract_changes(self.state(), turns, config_path=self.config_path)
        message = str(ctx.exception)
        self.assertIn("401", message)
        self.assertNotIn(FAKE_KEY, message)
        self.assertIn("***", message)

    def test_network_error_is_wrapped(self):
        turns = [make_turn("t1", "user", "改一下方案。")]
        error = extract.urllib.error.URLError("dns 解析失败")
        with mock.patch.object(extract.urllib.request, "urlopen", side_effect=error):
            with self.assertRaises(extract.ExtractorRequestError) as ctx:
                extract.extract_changes(self.state(), turns, config_path=self.config_path)
        self.assertIn("DeepSeek", str(ctx.exception))

    def test_response_without_choices_is_wrapped(self):
        turns = [make_turn("t1", "user", "改一下方案。")]
        fake_response = mock.MagicMock()
        fake_response.read.return_value = b'{"error": "no choices"}'
        fake_response.__enter__.return_value = fake_response
        fake_response.__exit__.return_value = False
        with mock.patch.object(extract.urllib.request, "urlopen", return_value=fake_response):
            with self.assertRaises(extract.ExtractorRequestError):
                extract.extract_changes(self.state(), turns, config_path=self.config_path)


class TestReviewRegressions(ExtractorTestCase):
    """核心抽取边界与数据校验回归用例。"""

    # ------------------------------------------------------------------ #
    # 致命阻塞 1：after 必须是字符串，禁止把数字搬成字符串
    # ------------------------------------------------------------------ #
    def test_numeric_after_is_rejected_not_stringified(self):
        turns = [make_turn("t1", "user", "我们把方案改成先做探针验证。")]
        with self.assertLogs("plannote.extract", level="WARNING"):
            result, _ = self.extract_with(
                changes_json(
                    {
                        "field": "plan",
                        "after": 123,
                        "reason": None,
                        "quote": "我们把方案改成先做探针验证",
                        "turn_id": "t1",
                    }
                ),
                turns,
            )
        self.assertEqual(result, [])

    def test_non_string_types_are_rejected(self):
        turns = [make_turn("t1", "user", "我们把方案改成先做探针验证。")]
        quote = "我们把方案改成先做探针验证"
        cases = [
            {"field": 1, "after": "先做探针验证", "reason": None, "quote": quote, "turn_id": "t1"},
            {"field": "plan", "after": "先做探针验证", "reason": None, "quote": quote, "turn_id": 1},
            {"field": "plan", "after": ["先做探针验证"], "reason": None, "quote": quote, "turn_id": "t1"},
            {"field": "plan", "after": True, "reason": None, "quote": quote, "turn_id": "t1"},
            {"field": "plan", "after": 12.5, "reason": None, "quote": quote, "turn_id": "t1"},
        ]
        for item in cases:
            with self.subTest(item=item):
                with self.assertLogs("plannote.extract", level="WARNING"):
                    result, _ = self.extract_with(changes_json(item), turns)
                self.assertEqual(result, [])

    # ------------------------------------------------------------------ #
    # 致命阻塞 2：非空 reason 必须有可校验的原文依据
    # ------------------------------------------------------------------ #
    def test_fabricated_reason_is_downgraded_to_none(self):
        turns = [make_turn("t1", "user", "决定改用 SQLite。")]
        with self.assertLogs("plannote.extract", level="WARNING"):
            result, _ = self.extract_with(
                changes_json(
                    {
                        "field": "plan",
                        "after": "改用 SQLite",
                        "reason": "为降低授权成本",  # 原文里没有任何依据
                        "reason_quote": None,
                        "quote": "决定改用 SQLite",
                        "turn_id": "t1",
                    }
                ),
                turns,
            )
        self.assertEqual(len(result), 1)
        self.assertIsNone(result[0].reason)
        self.assertEqual(result[0].extra, {})

    def test_reason_with_verbatim_evidence_is_kept(self):
        turns = [make_turn("t1", "user", "我们把存储换成 Postgres，因为并发写入老出问题。")]
        result, _ = self.extract_with(
            changes_json(
                {
                    "field": "plan",
                    "after": "改用 Postgres",
                    "reason": "并发写入容易互相阻塞",  # 概括不采信
                    "reason_quote": "因为并发写入老出问题",  # 原句才入库
                    "quote": "我们把存储换成 Postgres",
                    "turn_id": "t1",
                }
            ),
            turns,
        )
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].reason, "因为并发写入老出问题")
        self.assertEqual(result[0].extra.get("reason_quote"), "因为并发写入老出问题")
        self.assertEqual(result[0].extra.get("reason_turn_id"), "t1")

    def test_reason_is_never_the_model_summary(self):
        """模型概括即使写得很像样，也不入库；只存经核验的原句。"""
        turns = [make_turn("t1", "user", "并发写入老出问题，所以我们改用 Postgres。")]
        result, _ = self.extract_with(
            changes_json(
                {
                    "field": "plan",
                    "after": "改用 Postgres",
                    "reason": "为降低授权成本",  # 与原文无关的概括
                    "reason_quote": "并发写入老出问题",
                    "quote": "所以我们改用 Postgres",
                    "turn_id": "t1",
                }
            ),
            turns,
        )
        self.assertEqual(result[0].reason, "并发写入老出问题")
        self.assertNotIn("授权成本", result[0].reason or "")

    def test_reason_itself_verbatim_in_text_is_kept_without_reason_quote(self):
        turns = [make_turn("t1", "user", "我们把存储换成 Postgres，因为并发写入老出问题。")]
        result, _ = self.extract_with(
            changes_json(
                {
                    "field": "plan",
                    "after": "改用 Postgres",
                    "reason": "并发写入老出问题",
                    "quote": "我们把存储换成 Postgres",
                    "turn_id": "t1",
                }
            ),
            turns,
        )
        self.assertEqual(result[0].reason, "并发写入老出问题")
        self.assertEqual(result[0].extra.get("reason_quote"), "并发写入老出问题")

    def test_fabricated_reason_quote_is_rejected(self):
        turns = [make_turn("t1", "user", "决定改用 SQLite。")]
        with self.assertLogs("plannote.extract", level="WARNING"):
            result, _ = self.extract_with(
                changes_json(
                    {
                        "field": "plan",
                        "after": "改用 SQLite",
                        "reason": "为了省钱",
                        "reason_quote": "因为授权太贵了（原文根本没有这句）",
                        "quote": "决定改用 SQLite",
                        "turn_id": "t1",
                    }
                ),
                turns,
            )
        self.assertEqual(len(result), 1)
        self.assertIsNone(result[0].reason)

    def test_unrelated_verbatim_quote_is_not_accepted_as_reason(self):
        """总设计师要求：虚构原因配上“真实但无关”的引文，也必须留空。"""
        turns = [make_turn("t1", "user", "决定改用 SQLite。今天天气不错。")]
        with self.assertLogs("plannote.extract", level="WARNING"):
            result, _ = self.extract_with(
                changes_json(
                    {
                        "field": "plan",
                        "after": "改用 SQLite",
                        "reason": "为降低授权成本",  # 虚构
                        "reason_quote": "今天天气不错",  # 真实存在，但与原因无关
                        "quote": "决定改用 SQLite",
                        "turn_id": "t1",
                    }
                ),
                turns,
            )
        self.assertEqual(len(result), 1)
        self.assertIsNone(result[0].reason)
        self.assertEqual(result[0].extra, {})

    def test_unrelated_quote_from_another_turn_is_not_accepted_as_reason(self):
        turns = [
            make_turn("t1", "user", "方案的事先放一放。"),
            make_turn("t2", "user", "决定改用 SQLite。"),
        ]
        with self.assertLogs("plannote.extract", level="WARNING"):
            result, _ = self.extract_with(
                changes_json(
                    {
                        "field": "plan",
                        "after": "改用 SQLite",
                        "reason": "为降低授权成本",
                        "reason_quote": "方案的事先放一放",
                        "quote": "决定改用 SQLite",
                        "turn_id": "t2",
                    }
                ),
                turns,
            )
        self.assertIsNone(result[0].reason)

    def test_causal_marker_right_outside_the_quote_still_counts(self):
        """引文只截了“并发写入老出问题”，前面紧邻的“因为”也应被认作理由表达。"""
        turns = [make_turn("t1", "user", "改 Postgres 吧，因为并发写入老出问题。")]
        result, _ = self.extract_with(
            changes_json(
                {
                    "field": "plan",
                    "after": "改用 Postgres",
                    "reason_quote": "并发写入老出问题",
                    "quote": "改 Postgres 吧",
                    "turn_id": "t1",
                }
            ),
            turns,
        )
        self.assertEqual(result[0].reason, "并发写入老出问题")

    def test_cross_turn_reason_uses_its_own_turn_and_stores_verbatim(self):
        """总设计师要求：前一轮明确说明、后一轮引用的原因，应当保留并可追溯出处。"""
        turns = [
            make_turn("t1", "user", "并发写入一直失败，这个得先解决。"),
            make_turn("t2", "user", "同意，基于这个原因改用 Postgres。"),
        ]
        result, _ = self.extract_with(
            changes_json(
                {
                    "field": "plan",
                    "after": "改用 Postgres",
                    "reason": "上一轮说并发写入一直失败",
                    "reason_quote": "并发写入一直失败",
                    "reason_turn_id": "t1",
                    "quote": "同意，基于这个原因改用 Postgres",
                    "turn_id": "t2",
                }
            ),
            turns,
        )
        self.assertEqual(result[0].reason, "并发写入一直失败")
        self.assertEqual(result[0].extra.get("reason_turn_id"), "t1")
        self.assertEqual(result[0].extra.get("reason_quote"), "并发写入一直失败")

    def test_reason_quote_reusing_the_decision_sentence_is_rejected(self):
        """复核官原场景：把“决定”那句话说成“原因”依据，必须被拦截。"""
        turns = [make_turn("t1", "user", "决定改用 SQLite。")]
        with self.assertLogs("plannote.extract", level="WARNING"):
            result, _ = self.extract_with(
                changes_json(
                    {
                        "field": "plan",
                        "after": "改用 SQLite",
                        "reason": "为降低授权成本",
                        # 同一句话同时充当变更引文和原因引文
                        "reason_quote": "决定改用 SQLite",
                        "quote": "决定改用 SQLite",
                        "turn_id": "t1",
                    }
                ),
                turns,
            )
        self.assertEqual(len(result), 1)
        self.assertIsNone(result[0].reason)
        self.assertEqual(result[0].extra, {})

    def test_reason_quote_equal_to_change_quote_ignoring_punctuation_is_rejected(self):
        turns = [make_turn("t1", "user", "决定改用 SQLite。")]
        with self.assertLogs("plannote.extract", level="WARNING"):
            result, _ = self.extract_with(
                changes_json(
                    {
                        "field": "plan",
                        "after": "改用 SQLite",
                        "reason": "为降低授权成本",
                        "reason_quote": "决定改用 SQLite",  # 少一个句号，仍算同一句
                        "quote": "决定改用 SQLite。",
                        "turn_id": "t1",
                    }
                ),
                turns,
            )
        self.assertIsNone(result[0].reason)

    def test_reason_evidence_can_come_from_an_earlier_turn(self):
        """复核官第二个场景：上一轮说明了原因，下一轮才“基于这个原因”拍板。"""
        turns = [
            make_turn("t1", "user", "并发写入一直失败，这个得先解决。"),
            make_turn("t2", "user", "同意，基于这个原因改用 Postgres。"),
        ]
        result, _ = self.extract_with(
            changes_json(
                {
                    "field": "plan",
                    "after": "改用 Postgres",
                    "reason": "并发写入一直失败",
                    "reason_quote": "并发写入一直失败",
                    "reason_turn_id": "t1",
                    "quote": "同意，基于这个原因改用 Postgres",
                    "turn_id": "t2",
                }
            ),
            turns,
        )
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].reason, "并发写入一直失败")
        self.assertEqual(result[0].extra.get("reason_turn_id"), "t1")
        self.assertEqual(result[0].turn_id, "t2")

    def test_wrong_reason_turn_id_still_resolves_by_verbatim_search(self):
        turns = [
            make_turn("t1", "user", "并发写入一直失败，这个得先解决。"),
            make_turn("t2", "user", "同意，基于这个原因改用 Postgres。"),
        ]
        result, _ = self.extract_with(
            changes_json(
                {
                    "field": "plan",
                    "after": "改用 Postgres",
                    "reason_quote": "并发写入一直失败",
                    "reason_turn_id": "t2",  # 指错了轮次
                    "quote": "同意，基于这个原因改用 Postgres",
                    "turn_id": "t2",
                }
            ),
            turns,
        )
        self.assertEqual(result[0].reason, "并发写入一直失败")
        self.assertEqual(result[0].extra.get("reason_turn_id"), "t1")

    # ------------------------------------------------------------------ #
    # 致命阻塞 3：按对话时间顺序计算 before 链，与模型返回顺序无关
    # ------------------------------------------------------------------ #
    def test_before_chain_follows_conversation_order_not_model_order(self):
        turns = [
            make_turn("t1", "user", "先定用 CSV 存档吧。"),
            make_turn("t2", "user", "算了，改用 Postgres 吧。"),
        ]
        result, _ = self.extract_with(
            changes_json(
                {  # 模型把时间上更晚的一条排在前面
                    "field": "plan",
                    "after": "改用 Postgres 存档",
                    "reason": None,
                    "quote": "算了，改用 Postgres 吧",
                    "turn_id": "t2",
                },
                {
                    "field": "plan",
                    "after": "改用 CSV 存档",
                    "reason": None,
                    "quote": "先定用 CSV 存档吧",
                    "turn_id": "t1",
                },
            ),
            turns,
            state=self.state(plan="用 JSON 文件存档"),
        )
        self.assertEqual([c.turn_id for c in result], ["t1", "t2"])
        self.assertEqual([c.before for c in result], ["用 JSON 文件存档", "改用 CSV 存档"])
        self.assertEqual([c.after for c in result], ["改用 CSV 存档", "改用 Postgres 存档"])

    def test_reverse_order_all_four_fields_chain_correctly(self):
        """三个字段各自两条、模型全部倒序返回时，链条仍按对话顺序接续。"""
        turns = [
            make_turn("t1", "user", "目的先定成省钱，方案先用 CSV，下一步先做导出。"),
            make_turn("t2", "user", "目的改成稳定第一，方案换成 Postgres，下一步改成先做备份。"),
        ]
        items = [
            {"field": "next", "after": "先做备份", "reason": None, "quote": "下一步改成先做备份", "turn_id": "t2"},
            {"field": "plan", "after": "改用 Postgres", "reason": None, "quote": "方案换成 Postgres", "turn_id": "t2"},
            {"field": "purpose", "after": "稳定第一", "reason": None, "quote": "目的改成稳定第一", "turn_id": "t2"},
            {"field": "next", "after": "先做导出", "reason": None, "quote": "下一步先做导出", "turn_id": "t1"},
            {"field": "plan", "after": "先用 CSV", "reason": None, "quote": "方案先用 CSV", "turn_id": "t1"},
            {"field": "purpose", "after": "先省钱", "reason": None, "quote": "目的先定成省钱", "turn_id": "t1"},
        ]
        result, _ = self.extract_with(changes_json(*items), turns)

        by_field: dict[str, list] = {}
        for change in result:
            by_field.setdefault(change.field, []).append(change)
        self.assertEqual(
            [(c.field, c.before, c.after) for c in by_field["plan"]],
            [("plan", "使用 SQLite 存储方案", "先用 CSV"), ("plan", "先用 CSV", "改用 Postgres")],
        )
        self.assertEqual(
            [(c.before, c.after) for c in by_field["next"]],
            [("先做四平台会话识别探针", "先做导出"), ("先做导出", "先做备份")],
        )
        self.assertEqual(
            [(c.before, c.after) for c in by_field["purpose"]],
            [("统一记录各平台方案演变", "先省钱"), ("先省钱", "稳定第一")],
        )
        # 整体返回值也必须是对话时间升序
        positions = [0 if c.turn_id == "t1" else 1 for c in result]
        self.assertEqual(positions, sorted(positions))

    def test_same_turn_changes_ordered_by_quote_position(self):
        """复核官建议：同一轮内按引文出现位置排序，模型倒序返回也不能把最新方案写反。"""
        turns = [make_turn("t1", "user", "先选 SQLite 吧。……后来还是改成 Postgres 吧。")]
        result, _ = self.extract_with(
            changes_json(
                {  # 模型把时间上更晚的那条排在前面
                    "field": "plan",
                    "after": "改用 Postgres",
                    "reason": None,
                    "quote": "后来还是改成 Postgres 吧",
                    "turn_id": "t1",
                },
                {
                    "field": "plan",
                    "after": "先选 SQLite",
                    "reason": None,
                    "quote": "先选 SQLite 吧",
                    "turn_id": "t1",
                },
            ),
            turns,
            state=self.state(plan="用 JSON 文件存档"),
        )
        self.assertEqual([c.after for c in result], ["先选 SQLite", "改用 Postgres"])
        self.assertEqual([c.before for c in result], ["用 JSON 文件存档", "先选 SQLite"])

    def test_revert_within_same_turn_keeps_all_three_steps(self):
        """同一轮内“SQLite → Postgres → 又改回 SQLite”是三次真实变化，不能被去重吃掉。"""
        turns = [
            make_turn(
                "t1",
                "user",
                "先选 SQLite 吧。后来改成 Postgres 吧。算了还是 SQLite 吧。",
            )
        ]
        result, _ = self.extract_with(
            changes_json(
                {
                    "field": "plan",
                    "after": "SQLite",
                    "reason": None,
                    "quote": "先选 SQLite 吧",
                    "turn_id": "t1",
                },
                {
                    "field": "plan",
                    "after": "Postgres",
                    "reason": None,
                    "quote": "后来改成 Postgres 吧",
                    "turn_id": "t1",
                },
                {
                    "field": "plan",
                    "after": "SQLite",
                    "reason": None,
                    "quote": "算了还是 SQLite 吧",
                    "turn_id": "t1",
                },
            ),
            turns,
            state=self.state(plan="用 JSON 文件存档"),
        )
        self.assertEqual([c.after for c in result], ["SQLite", "Postgres", "SQLite"])
        self.assertEqual([c.before for c in result], ["用 JSON 文件存档", "SQLite", "Postgres"])

    def test_cross_turn_revert_with_same_quote_is_kept(self):
        """跨轮改回原方案且原话相同时，不能被误去重，最终方案应回到 SQLite。"""
        turns = [
            make_turn("t1", "user", "决定改用 SQLite。"),
            make_turn("t2", "user", "决定改用 Postgres。"),
            make_turn("t3", "user", "决定改用 SQLite。"),
        ]
        result, _ = self.extract_with(
            changes_json(
                {
                    "field": "plan",
                    "after": "SQLite",
                    "reason": None,
                    "quote": "决定改用 SQLite",
                    "turn_id": "t1",
                },
                {
                    "field": "plan",
                    "after": "Postgres",
                    "reason": None,
                    "quote": "决定改用 Postgres",
                    "turn_id": "t2",
                },
                {
                    "field": "plan",
                    "after": "SQLite",
                    "reason": None,
                    "quote": "决定改用 SQLite",
                    "turn_id": "t3",
                },
            ),
            turns,
            state=self.state(plan="CSV"),
        )
        self.assertEqual([c.after for c in result], ["SQLite", "Postgres", "SQLite"])
        self.assertEqual([c.before for c in result], ["CSV", "SQLite", "Postgres"])
        self.assertEqual([c.turn_id for c in result], ["t1", "t2", "t3"])

    # ------------------------------------------------------------------ #
    # 建议 1：先脱敏再截断
    # ------------------------------------------------------------------ #
    def test_error_detail_redacts_before_truncating(self):
        turns = [make_turn("t1", "user", "改一下方案。")]
        # 让假 Key 正好跨过 200 字符的截断边界
        body = b"x" * 190 + b" " + FAKE_KEY.encode("utf-8") + b" invalid"
        error = extract.urllib.error.HTTPError(
            url="https://api.deepseek.com/chat/completions",
            code=401,
            msg="Unauthorized",
            hdrs=None,  # type: ignore[arg-type]
            fp=io.BytesIO(body),
        )
        with mock.patch.object(extract.urllib.request, "urlopen", side_effect=error):
            with self.assertRaises(extract.ExtractorRequestError) as ctx:
                extract.extract_changes(self.state(), turns, config_path=self.config_path)
        message = str(ctx.exception)
        self.assertIn("401", message)
        self.assertIn("***", message)
        # 旧实现先截断后脱敏，会漏出 Key 的前 9 个字符
        self.assertNotIn(FAKE_KEY[:9], message)
        self.assertNotIn(FAKE_KEY, message)

    # ------------------------------------------------------------------ #
    # 建议 2：长消息保留末尾结论
    # ------------------------------------------------------------------ #
    def test_long_turn_keeps_tail_conclusion(self):
        conclusion = "最终拍板：改用 Postgres 存储。"
        long_text = "背景说明。" * 2000 + conclusion  # 10000 + 15 字
        turns = [make_turn("t1", "user", long_text)]
        _, transport = self.extract_with(changes_json(), turns)
        user_content = transport.payloads[0]["messages"][1]["content"]
        self.assertIn(conclusion, user_content)
        self.assertIn("省略中间", user_content)
        self.assertLess(len(user_content), len(long_text))

    def test_short_turn_is_not_truncated(self):
        text = "我们把方案改成先做探针验证。"
        turns = [make_turn("t1", "user", text)]
        _, transport = self.extract_with(changes_json(), turns)
        user_content = transport.payloads[0]["messages"][1]["content"]
        self.assertIn(text, user_content)
        self.assertNotIn("省略中间", user_content)


if __name__ == "__main__":
    unittest.main(verbosity=2)
