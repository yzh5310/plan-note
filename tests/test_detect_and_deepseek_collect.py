"""四平台会话识别器与 DeepSeek 会话读取器的单元测试。

覆盖：
1. `plannote.detect`：`NoSession`、`detect_foreground` 分发与无头 `hwnd=0` 处理
2. `codex` / `antigravity` / `deepseek` / `multica_web` 解析逻辑与“绝不猜测最近会话”红线
3. `plannote.collect.deepseek`：本地夹具增量读取 + 真实 DeepSeek 会话文件连续两次 `fetch_new` 验证
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import zstandard as zstd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from plannote import collect, detect  # noqa: E402
from plannote.collect import deepseek as ds_collect  # noqa: E402
from plannote.detect import antigravity as ag_detect  # noqa: E402
from plannote.detect import codex as codex_detect  # noqa: E402
from plannote.detect import deepseek as ds_detect  # noqa: E402
from plannote.detect import multica_web  # noqa: E402
from plannote.models import SessionRef  # noqa: E402


# --------------------------------------------------------------------------- #
# 1. detect 调度与 CLI 格式化
# --------------------------------------------------------------------------- #
class DetectDispatchTest(unittest.TestCase):
    def test_detect_foreground_returns_zero_none_when_no_foreground_window(self) -> None:
        with mock.patch("win32gui.GetForegroundWindow", return_value=0):
            hwnd, ref = detect.detect_foreground()
        self.assertEqual(hwnd, 0)
        self.assertIsNone(ref)

    def test_detect_foreground_ignores_minimized_window(self) -> None:
        with mock.patch("win32gui.GetForegroundWindow", return_value=12345), \
             mock.patch("win32gui.IsIconic", return_value=1):
            hwnd, ref = detect.detect_foreground()
        self.assertEqual(hwnd, 12345)
        self.assertIsNone(ref)

    def test_detect_foreground_propagates_nosession(self) -> None:
        fake_mod = mock.Mock()
        fake_mod.detect.side_effect = detect.NoSession("antigravity", "未暴露会话ID")
        with mock.patch("win32gui.GetForegroundWindow", return_value=999), \
             mock.patch("win32gui.IsIconic", return_value=0), \
             mock.patch("plannote.detect._detectors", return_value=(fake_mod,)):
            with self.assertRaises(detect.NoSession) as ctx:
                detect.detect_foreground()
        self.assertEqual(ctx.exception.platform, "antigravity")

    def test_detect_hwnd_returns_first_matching_session(self) -> None:
        expected = SessionRef(platform="multica", key="DEMO-3", label="任务", link="https://multica.ai/ws/issues/DEMO-3")
        m1 = mock.Mock()
        m1.detect.return_value = None
        m2 = mock.Mock()
        m2.detect.return_value = expected
        with mock.patch("plannote.detect._detectors", return_value=(m1, m2)):
            self.assertEqual(detect.detect_hwnd(100), expected)


# --------------------------------------------------------------------------- #
# 2. Codex 识别器单元测试
# --------------------------------------------------------------------------- #
class CodexDetectTest(unittest.TestCase):
    def test_is_codex_exe(self) -> None:
        self.assertTrue(codex_detect.is_codex_exe(
            Path(r"C:\Program Files\WindowsApps\OpenAI.Codex_26.1117.4957.0_x64__2p2nqsd0c76g0\app\ChatGPT.exe")
        ))
        self.assertTrue(codex_detect.is_codex_exe(
            Path(r"C:\Program Files\WindowsApps\OpenAI.Codex_1.0\app\Codex.exe")
        ))
        self.assertFalse(codex_detect.is_codex_exe(Path(r"C:\Program Files\Other\ChatGPT.exe")))
        self.assertFalse(codex_detect.is_codex_exe(None))

    def test_extract_thread_id(self) -> None:
        tid = "019ab3e4-1234-7890-abcd-ef1234567890"
        self.assertEqual(codex_detect.extract_thread_id(f"codex://threads/{tid}/"), tid)
        self.assertEqual(codex_detect.extract_thread_id(f"chatgpt://threads/thr_{tid}"), f"thr_{tid}")
        self.assertIsNone(codex_detect.extract_thread_id("普通聊天标题"))

    def test_passive_detect_raises_nosession_without_direct_link(self) -> None:
        with mock.patch.object(codex_detect, "is_codex_window", return_value=True), \
             mock.patch.object(codex_detect, "get_window_title", return_value="Codex"), \
             mock.patch.object(codex_detect, "_read_uia_document_info", return_value=("讨论方案", None)):
            with self.assertRaises(detect.NoSession) as ctx:
                codex_detect.detect(123, allow_ui_copy=False)
        self.assertEqual(ctx.exception.platform, "codex")
        self.assertIn("讨论方案", ctx.exception.reason)

    def test_detect_with_direct_link_in_document_value(self) -> None:
        tid = "019ab3e4-1234-7890-abcd-ef1234567890"
        with mock.patch.object(codex_detect, "is_codex_window", return_value=True), \
             mock.patch.object(codex_detect, "get_window_title", return_value="Codex"), \
             mock.patch.object(codex_detect, "_read_uia_document_info", return_value=("讨论方案", f"codex://threads/{tid}")):
            ref = codex_detect.detect(123)
        self.assertIsNotNone(ref)
        self.assertEqual(ref.platform, "codex")
        self.assertEqual(ref.key, tid)
        self.assertEqual(ref.link, f"codex://threads/{tid}")

    def test_copy_chat_id_aborts_if_foreground_switches_after_restore(self) -> None:
        import win32con as wc

        tid = "019ab3e4-1234-7890-abcd-ef1234567890"
        clip_calls = {"opened": 0, "emptied": 0, "set": 0}
        fg_sequence = iter([100, 200])  # 进入时是100，恢复剪贴板后切到200

        fake_user32 = mock.Mock()
        fake_user32.GetClipboardOwner.return_value = 101
        fake_user32.SetClipboardData.return_value = 1

        def open_clip(_hwnd):
            clip_calls["opened"] += 1

        def enum_fmt(fmt):
            return wc.CF_UNICODETEXT if fmt == 0 else 0

        fake_clip = mock.Mock()
        fake_clip.OpenClipboard.side_effect = open_clip
        fake_clip.CloseClipboard.return_value = None
        fake_clip.EnumClipboardFormats.side_effect = enum_fmt
        fake_clip.GetClipboardSequenceNumber.side_effect = [10, 10, 11]
        fake_clip.IsClipboardFormatAvailable.return_value = True
        fake_clip.GetClipboardData.return_value = f"codex://threads/{tid}"
        fake_clip.EmptyClipboard.side_effect = lambda: clip_calls.__setitem__("emptied", clip_calls["emptied"] + 1)
        fake_clip.SetClipboardData.side_effect = lambda *_a: clip_calls.__setitem__("set", clip_calls["set"] + 1)

        fake_kernel32 = mock.Mock()
        fake_kernel32.GlobalSize.return_value = 4
        fake_kernel32.GlobalLock.return_value = 1

        with mock.patch("ctypes.windll", create=True) as mock_windll, \
             mock.patch("ctypes.string_at", return_value=b"old\x00"), \
             mock.patch.dict(sys.modules, {"win32clipboard": fake_clip}), \
             mock.patch("win32gui.GetForegroundWindow", side_effect=lambda: next(fg_sequence)), \
             mock.patch("win32gui.PumpWaitingMessages"), \
             mock.patch("win32api.GetAsyncKeyState", return_value=0), \
             mock.patch("win32process.GetWindowThreadProcessId", return_value=(1, 999)), \
             mock.patch.object(codex_detect, "_invoke_copy_link"):
            mock_windll.user32 = fake_user32
            mock_windll.kernel32 = fake_kernel32
            mock_windll.gdi32 = mock.Mock()
            with self.assertRaises(ValueError):
                codex_detect.copy_chat_id(100, 10)
        self.assertGreaterEqual(clip_calls["emptied"], 1)
        self.assertGreaterEqual(clip_calls["set"], 1)


# --------------------------------------------------------------------------- #
# 3. Antigravity 识别器单元测试（含“绝不猜测最近会话”红线验证）
# --------------------------------------------------------------------------- #
class AntigravityDetectTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        (self.home / "brain" / "11111111-1111-1111-1111-111111111111").mkdir(parents=True)
        (self.home / "brain" / "22222222-2222-2222-2222-222222222222").mkdir(parents=True)
        db = self.home / "conversation_summaries.db"
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE conversation_summaries (conversation_id TEXT, title TEXT, last_modified_time TEXT)")
        con.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?)",
            ("11111111-1111-1111-1111-111111111111", "唯一方案讨论", "2026-11-22T10:00:00Z"),
        )
        con.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?)",
            ("22222222-2222-2222-2222-222222222222", "重复标题", "2026-11-22T11:00:00Z"),
        )
        con.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?)",
            ("33333333-3333-3333-3333-333333333333", "重复标题", "2026-11-22T12:00:00Z"),
        )
        con.commit()
        con.close()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_matches_explicit_uuid_in_text(self) -> None:
        ref = ag_detect.resolve_session_from_texts(
            ["当前会话 11111111-1111-1111-1111-111111111111"],
            home=self.home,
        )
        self.assertIsNotNone(ref)
        self.assertEqual(ref.key, "11111111-1111-1111-1111-111111111111")
        self.assertEqual(ref.label, "唯一方案讨论")
        self.assertIsNone(ref.link)
        self.assertIn("11111111-1111-1111-1111-111111111111", ref.link_note or "")

    def test_matches_unique_title(self) -> None:
        ref = ag_detect.resolve_session_from_texts(["唯一方案讨论 - Antigravity"], home=self.home)
        self.assertIsNotNone(ref)
        self.assertEqual(ref.key, "11111111-1111-1111-1111-111111111111")

    def test_ambiguous_title_never_guesses_recent(self) -> None:
        ref = ag_detect.resolve_session_from_texts(["重复标题 - Antigravity"], home=self.home)
        self.assertIsNone(ref)

    def test_detect_raises_nosession_when_not_determinable(self) -> None:
        with mock.patch.dict(os.environ, {ag_detect.ANTIGRAVITY_ENV: str(self.home)}), \
             mock.patch.object(ag_detect, "is_antigravity_window", return_value=True), \
             mock.patch.object(ag_detect, "get_window_title", return_value="总控 - Antigravity"), \
             mock.patch.object(ag_detect, "_read_active_uia_evidence", return_value=([], [])):
            with self.assertRaises(detect.NoSession) as ctx:
                ag_detect.detect(123)
        self.assertEqual(ctx.exception.platform, "antigravity")

    def test_workspace_window_title_never_matches_same_named_old_session(self) -> None:
        # 旧会话标题恰好叫 "Workspace"，当前窗口只暴露工作区标题 "Workspace" 且无会话级 UIA 证据
        db = self.home / "conversation_summaries.db"
        con = sqlite3.connect(db)
        con.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?)",
            ("44444444-4444-4444-4444-444444444444", "Workspace", "2026-11-22T12:30:00Z"),
        )
        con.commit()
        con.close()
        with mock.patch.dict(os.environ, {ag_detect.ANTIGRAVITY_ENV: str(self.home)}), \
             mock.patch.object(ag_detect, "is_antigravity_window", return_value=True), \
             mock.patch.object(ag_detect, "get_window_title", return_value="Workspace"), \
             mock.patch.object(ag_detect, "_read_active_uia_evidence", return_value=(["Workspace"], [])):
            with self.assertRaises(detect.NoSession):
                ag_detect.detect(123)

    def test_conflicting_active_evidence_returns_none_not_first(self) -> None:
        # 模拟工作区标题 + 旧会话 + 当前会话冲突：必须返回 None（由 detect 抛 NoSession）
        ref = ag_detect.resolve_session_from_texts(
            ["总控", "22222222-2222-2222-2222-222222222222", "唯一方案讨论"],
            home=self.home,
        )
        self.assertIsNone(ref)

    def test_missing_transcript_is_noted_in_link_note(self) -> None:
        # 1111... 目录下没有 transcript.jsonl，应仍可识别 ID 并在 link_note 注明缺失
        ref = ag_detect.resolve_session_from_texts(["唯一方案讨论"], home=self.home)
        self.assertIsNotNone(ref)
        self.assertIn("未找到本地 transcript.jsonl", ref.link_note or "")

    def test_extract_conversation_id_from_loopback_url_only(self) -> None:
        cid = "81cc488a-6e48-49e9-9da7-5bcd24bd1e84"
        proj = "9eee82bc-5a36-4c85-99be-46b2d52471ea"
        self.assertEqual(
            ag_detect.extract_conversation_id_from_url(
                f"https://127.0.0.1:61445/c/{cid}?project={proj}"
            ),
            cid,
        )
        self.assertEqual(
            ag_detect.extract_conversation_id_from_url(f"http://localhost:8080/c/{cid}/"),
            cid,
        )
        # 内嵌浏览器外部 URL、非会话路由均拒绝
        self.assertIsNone(
            ag_detect.extract_conversation_id_from_url(
                f"https://www.example.com/c/{cid}"
            )
        )
        self.assertIsNone(
            ag_detect.extract_conversation_id_from_url(
                f"https://127.0.0.1:61445/projects/{proj}"
            )
        )
        self.assertIsNone(ag_detect.extract_conversation_id_from_url("about:srcdoc"))

    def test_loopback_url_ignores_project_uuid_and_resolves_duplicate_title(self) -> None:
        # 2222... 与 3333... 标题同名（“重复标题”），且 ?project= 恰好命中另一已知会话 ID
        # 回环路由应只取 /c/2222...，绝不因 ?project=3333... 产生冲突，也不怕重名标题
        ref = ag_detect.resolve_session_from_texts(
            [
                "https://127.0.0.1:61445/c/22222222-2222-2222-2222-222222222222"
                "?project=33333333-3333-3333-3333-333333333333"
            ],
            window_texts=["重复标题 - 总控 - Antigravity"],
            home=self.home,
        )
        self.assertIsNotNone(ref)
        self.assertEqual(ref.key, "22222222-2222-2222-2222-222222222222")
        self.assertEqual(ref.label, "重复标题")

    def test_loopback_url_for_new_conversation_uses_annotation_or_doc_title_fallback(self) -> None:
        new_cid = "81cc488a-6e48-49e9-9da7-5bcd24bd1e84"
        # 场景 A：尚未同步到 DB，但有 annotations/<cid>.pbtxt
        ann_dir = self.home / "annotations"
        ann_dir.mkdir(parents=True, exist_ok=True)
        (ann_dir / f"{new_cid}.pbtxt").write_text(
            'title:"方案便签自动绑定会话"  last_user_view_time:{seconds:1796212662}',
            encoding="utf-8",
        )
        ref = ag_detect.resolve_session_from_texts(
            [f"https://127.0.0.1:61445/c/{new_cid}?project=9eee82bc-5a36-4c85-99be-46b2d52471ea"],
            window_texts=["方案便签自动绑定会话 - 总控 - Antigravity"],
            home=self.home,
        )
        self.assertIsNotNone(ref)
        self.assertEqual(ref.key, new_cid)
        self.assertEqual(ref.label, "方案便签自动绑定会话")

        # 场景 B：连 annotations 都没有，兜底取 Document 标题（去掉 " - Antigravity"）
        brand_new = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        ref2 = ag_detect.resolve_session_from_texts(
            [f"https://127.0.0.1:61445/c/{brand_new}"],
            window_texts=["刚开的新对话 - 总控 - Antigravity"],
            home=self.home,
        )
        self.assertIsNotNone(ref2)
        self.assertEqual(ref2.key, brand_new)
        self.assertEqual(ref2.label, "刚开的新对话 - 总控")

    def test_conflicting_loopback_urls_returns_none(self) -> None:
        ref = ag_detect.resolve_session_from_texts(
            [
                "https://127.0.0.1:61445/c/11111111-1111-1111-1111-111111111111",
                "https://127.0.0.1:61445/c/22222222-2222-2222-2222-222222222222",
            ],
            home=self.home,
        )
        self.assertIsNone(ref)


# --------------------------------------------------------------------------- #
# 4. DeepSeek 识别器单元测试
# --------------------------------------------------------------------------- #
def _write_zstd_jsonl(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = ("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n").encode("utf-8")
    cctx = zstd.ZstdCompressor()
    path.write_bytes(cctx.compress(payload))


class DeepSeekDetectTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.sessions = Path(self._tmp.name) / "sessions"
        self.sid = "session-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        _write_zstd_jsonl(
            self.sessions / "--D-demo--" / self.sid / "session.v4.jsonl.zstd",
            [
                {"type": "session", "version": 4, "id": self.sid},
                {"type": "session/title", "seq": 1, "data": {"title": "DeepSeek 唯一会话标题"}},
            ],
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_is_deepseek_exe(self) -> None:
        self.assertTrue(ds_detect.is_deepseek_exe(Path(r"C:\Users\demo\.dsh\electron\electron.exe")))
        self.assertFalse(ds_detect.is_deepseek_exe(Path(r"C:\Program Files\OtherApp\electron.exe")))
        self.assertTrue(ds_detect.is_deepseek_exe(Path(r"C:\Apps\DeepSeek.exe")))

    def test_matches_session_id_and_unique_title(self) -> None:
        ref = ds_detect.resolve_session_from_texts([f"会话 {self.sid}"], root=self.sessions)
        self.assertIsNotNone(ref)
        self.assertEqual(ref.key, self.sid)
        self.assertEqual(ref.label, "DeepSeek 唯一会话标题")
        self.assertIsNone(ref.link)
        self.assertIn(self.sid, ref.link_note or "")

        ref2 = ds_detect.resolve_session_from_texts(["DeepSeek 唯一会话标题 - DeepSeek Harness"], root=self.sessions)
        self.assertIsNotNone(ref2)
        self.assertEqual(ref2.key, self.sid)

    def test_unknown_title_raises_nosession_instead_of_guessing(self) -> None:
        with mock.patch.dict(os.environ, {ds_collect.SESSIONS_ENV: str(self.sessions)}), \
             mock.patch.object(ds_detect, "is_deepseek_window", return_value=True), \
             mock.patch.object(ds_detect, "get_window_title", return_value="DeepSeek Harness"), \
             mock.patch.object(ds_detect, "_read_active_uia_evidence", return_value=([], [])):
            with self.assertRaises(detect.NoSession) as ctx:
                ds_detect.detect(123)
        self.assertEqual(ctx.exception.platform, "deepseek")

    def test_workspace_window_title_never_matches_same_named_old_session(self) -> None:
        sid_ws = "session-cccccccc-dddd-eeee-ffff-111111111111"
        _write_zstd_jsonl(
            self.sessions / "--D-demo--" / sid_ws / "session.v4.jsonl.zstd",
            [
                {"type": "session", "version": 4, "id": sid_ws},
                {"type": "session/title", "seq": 1, "data": {"title": "Workspace"}},
            ],
        )
        with mock.patch.dict(os.environ, {ds_collect.SESSIONS_ENV: str(self.sessions)}), \
             mock.patch.object(ds_detect, "is_deepseek_window", return_value=True), \
             mock.patch.object(ds_detect, "get_window_title", return_value="Workspace"), \
             mock.patch.object(ds_detect, "_read_active_uia_evidence", return_value=(["Workspace"], [])):
            with self.assertRaises(detect.NoSession):
                ds_detect.detect(123)

    def test_conflicting_sessions_in_texts_returns_none(self) -> None:
        sid2 = "session-bbbbbbbb-cccc-dddd-eeee-ffffffffffff"
        _write_zstd_jsonl(
            self.sessions / "--D-demo--" / sid2 / "session.v4.jsonl.zstd",
            [
                {"type": "session", "version": 4, "id": sid2},
                {"type": "session/title", "seq": 1, "data": {"title": "另一段会话"}},
            ],
        )
        ref = ds_detect.resolve_session_from_texts([self.sid, "另一段会话"], root=self.sessions)
        self.assertIsNone(ref)


# --------------------------------------------------------------------------- #
# 5. Multica 浏览器端识别器单元测试
# --------------------------------------------------------------------------- #
class MulticaWebDetectTest(unittest.TestCase):
    def test_parse_multica_url_variants(self) -> None:
        self.assertEqual(
            multica_web.parse_multica_url("https://multica.ai/issues/DEMO-3"),
            (True, ("DEMO-3", "https://multica.ai/issues/DEMO-3")),
        )
        self.assertEqual(
            multica_web.parse_multica_url("https://multica.ai/ws/issues/DEMO-3?tab=comments"),
            (True, ("DEMO-3", "https://multica.ai/ws/issues/DEMO-3")),
        )
        self.assertEqual(
            multica_web.parse_multica_url("multica.ai/ws/issues/DEMO-3/activity"),
            (True, ("DEMO-3", "https://multica.ai/ws/issues/DEMO-3/activity")),
        )
        self.assertEqual(
            multica_web.parse_multica_url("app.multica.ai/team/issues/01a203a6-81a2-7145-a624-0aa2c7899118"),
            (True, ("01a203a6-81a2-7145-a624-0aa2c7899118", "https://app.multica.ai/team/issues/01a203a6-81a2-7145-a624-0aa2c7899118")),
        )
        # 非法任务路径段必须拒绝，不能截取前缀或跳过空段
        self.assertEqual(multica_web.parse_multica_url("https://multica.ai/ws/issues/DEMO-3bad%21"), (True, None))
        self.assertEqual(multica_web.parse_multica_url("https://multica.ai/ws/issues/---"), (True, None))
        self.assertEqual(multica_web.parse_multica_url("https://multica.ai/ws/issues//DEMO-3"), (True, None))
        self.assertEqual(multica_web.parse_multica_url("https://multica.ai/ws/projects"), (True, None))
        self.assertEqual(multica_web.parse_multica_url("https://github.com/openai/codex"), (False, None))

    def test_webpage_spoofed_address_bar_inside_document_is_ignored(self) -> None:
        doc = mock.Mock()
        doc.element_info.control_type = "Document"
        doc.parent.return_value = None

        spoofed_edit = mock.Mock()
        spoofed_edit.window_text.return_value = "Address and search bar"
        spoofed_edit.element_info.automation_id = "OmniboxViewViews"
        spoofed_edit.element_info.class_name = "OmniboxViewViews"
        spoofed_edit.iface_value.CurrentValue = "https://multica.ai/ws/issues/DEMO-3"
        spoofed_edit.parent.return_value = doc
        doc.descendants.return_value = [spoofed_edit]

        toolbar = mock.Mock()
        toolbar.element_info.control_type = "ToolBar"
        toolbar.parent.return_value = None

        real_bar = mock.Mock()
        real_bar.window_text.return_value = "Address and search bar"
        real_bar.element_info.automation_id = "OmniboxViewViews"
        real_bar.element_info.class_name = "OmniboxViewViews"
        real_bar.iface_value.CurrentValue = "https://example.com/"
        real_bar.parent.return_value = toolbar

        fake_win = mock.Mock()
        def win_descendants(control_type=None):
            if control_type == "Document":
                return [doc]
            if control_type == "Edit":
                return [spoofed_edit, real_bar]
            return []
        fake_win.descendants.side_effect = win_descendants

        fake_desktop = mock.Mock()
        fake_desktop.window.return_value = fake_win

        with mock.patch("pywinauto.Desktop", return_value=fake_desktop), \
             mock.patch("win32gui.SendMessageTimeout"), \
             mock.patch.object(multica_web, "is_browser_window", return_value=True):
            # 即使网页内同名伪造控件排在最前面，也必须忽略并返回真实地址栏的结果（非 Multica -> None）
            self.assertIsNone(multica_web.detect(123))

    def test_clean_browser_title(self) -> None:
        self.assertEqual(
            multica_web.clean_browser_title("DEMO-3 · 探针任务 - Microsoft Edge"),
            "DEMO-3 · 探针任务",
        )
        self.assertEqual(
            multica_web.clean_browser_title("DEMO-3 - Google Chrome"),
            "DEMO-3",
        )

    def test_detect_issue_and_non_issue_page(self) -> None:
        with mock.patch.object(multica_web, "is_browser_window", return_value=True), \
             mock.patch.object(multica_web, "_read_address_bar_url", return_value="https://multica.ai/ws/issues/DEMO-3"), \
             mock.patch.object(multica_web, "get_window_title", return_value="DEMO-3 探针 - Microsoft Edge"):
            ref = multica_web.detect(123)
        self.assertIsNotNone(ref)
        self.assertEqual(ref.platform, "multica")
        self.assertEqual(ref.key, "DEMO-3")
        self.assertEqual(ref.label, "DEMO-3 探针")
        self.assertEqual(ref.link, "https://multica.ai/ws/issues/DEMO-3")

        with mock.patch.object(multica_web, "is_browser_window", return_value=True), \
             mock.patch.object(multica_web, "_read_address_bar_url", return_value="https://multica.ai/ws/inbox"):
            with self.assertRaises(detect.NoSession) as ctx:
                multica_web.detect(123)
        self.assertEqual(ctx.exception.platform, "multica")

        with mock.patch.object(multica_web, "is_browser_window", return_value=True), \
             mock.patch.object(multica_web, "_read_address_bar_url", return_value="https://example.com"):
            self.assertIsNone(multica_web.detect(123))


# --------------------------------------------------------------------------- #
# 6. DeepSeek 会话读取器（collect/deepseek.py）单元测试 + 真实会话实测
# --------------------------------------------------------------------------- #
class DeepSeekCollectorTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.sessions = Path(self._tmp.name) / "sessions"
        self.session_id = "session-11112222-3333-4444-5555-666677778888"
        self.zstd_path = self.sessions / "--D-test--" / self.session_id / "session.v4.jsonl.zstd"
        self._env = mock.patch.dict(os.environ, {ds_collect.SESSIONS_ENV: str(self.sessions)})
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def test_first_association_returns_empty_with_cursor(self) -> None:
        _write_zstd_jsonl(self.zstd_path, [
            {"type": "session", "version": 4, "id": self.session_id},
            {"type": "user/message", "seq": 5, "time": 1794848453322, "data": {"content": [{"type": "text", "text": "旧提问"}]}},
            {"type": "assistant/message", "seq": 8, "time": 1794848458700, "data": {
                "message": {"role": "assistant", "content": [{"type": "reasoning", "text": "思考中"}, {"type": "text", "text": "旧回答"}]}
            }},
        ])
        turns, cursor = ds_collect.fetch_new(self.session_id, None)
        self.assertEqual(turns, [])
        self.assertEqual(json.loads(cursor or ""), {"seq": 8, "n": 1})

    def test_incremental_read_filters_non_text_and_handles_u2028(self) -> None:
        records = [
            {"type": "session", "version": 4, "id": self.session_id},
            {"type": "user/message", "seq": 1, "time": 1794848453000, "data": {"content": [{"type": "text", "text": "历史消息"}]}},
        ]
        _write_zstd_jsonl(self.zstd_path, records)
        _, cursor = ds_collect.fetch_new(self.session_id, None)

        records.extend([
            {"type": "system/message", "seq": 2, "time": 1794848454000, "data": {"message": {"content": [{"type": "text", "text": "系统"}]}}},
            {"type": "user/message", "seq": 3, "time": 1794848455000, "data": {
                "content": [{"type": "image", "attachment": {}}, {"type": "text", "text": "第一行\u2028第二行"}]
            }},
            {"type": "assistant/message", "seq": 4, "time": 1794848456000, "data": {
                "message": {"role": "assistant", "content": [
                    {"type": "reasoning", "text": "内部推理不应进入正文"},
                    {"type": "tool-call", "id": "c1"},
                    {"type": "text", "text": "改成先做探针"},
                ]}
            }},
        ])
        _write_zstd_jsonl(self.zstd_path, records)

        turns, new_cursor = collect.fetch_new("deepseek", self.session_id, cursor)
        self.assertEqual([t.role for t in turns], ["user", "ai"])
        self.assertEqual([t.text for t in turns], ["第一行\u2028第二行", "改成先做探针"])
        self.assertEqual([t.turn_id for t in turns], ["3:0", "4:0"])
        self.assertTrue(turns[0].ts.endswith("Z"))
        self.assertNotEqual(new_cursor, cursor)

        # 再次调用无新增：返回空列表与原游标
        turns2, same_cursor = ds_collect.fetch_new(self.session_id, new_cursor)
        self.assertEqual(turns2, [])
        self.assertEqual(same_cursor, new_cursor)

    def test_empty_session_and_corrupted_cursor_and_invalid_key(self) -> None:
        _write_zstd_jsonl(self.zstd_path, [{"type": "session", "version": 4, "id": self.session_id}])
        turns, cursor = ds_collect.fetch_new(self.session_id, None)
        self.assertEqual(turns, [])
        self.assertEqual(json.loads(cursor or ""), {"seq": 0, "n": 0})

        _write_zstd_jsonl(self.zstd_path, [
            {"type": "user/message", "seq": 0, "time": 1794848453000, "data": {"content": [{"type": "text", "text": "首条"}]}},
        ])
        turns, cursor2 = ds_collect.fetch_new(self.session_id, cursor)
        self.assertEqual([t.text for t in turns], ["首条"])

        # 损坏游标不回溯历史
        turns_bad, cursor_bad = ds_collect.fetch_new(self.session_id, "not-json")
        self.assertEqual(turns_bad, [])
        self.assertEqual(cursor_bad, cursor2)

        # 非法 key 安全返回
        self.assertEqual(ds_collect.fetch_new("../bad", "c"), ([], "c"))

    def test_real_local_deepseek_session_two_calls_if_present(self) -> None:
        real_root = Path(os.environ.get("USERPROFILE", "")) / ".dsh" / "sessions"
        sample = real_root / "--C-Users-ye--" / "session-08eb2018-6987-48ff-b0d9-423fa6761f5a" / "session.v4.jsonl.zstd"
        if not sample.is_file():
            self.skipTest("本机无样本 DeepSeek 会话文件")
        with mock.patch.dict(os.environ, {ds_collect.SESSIONS_ENV: str(real_root)}):
            turns1, cursor1 = ds_collect.fetch_new("session-08eb2018-6987-48ff-b0d9-423fa6761f5a", None)
            self.assertEqual(turns1, [])
            self.assertIsNotNone(cursor1)
            turns2, cursor2 = ds_collect.fetch_new("session-08eb2018-6987-48ff-b0d9-423fa6761f5a", cursor1)
            self.assertEqual(turns2, [])
            self.assertEqual(cursor2, cursor1)


if __name__ == "__main__":
    unittest.main()
