"""Exercise the installed Codex hook entry point with a disposable ledger."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

root = Path(__file__).resolve().parents[1]


class ReadOnlyHookTest(unittest.TestCase):
    def test_real_entry(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, CROSS_PLAN_NOTE_DATA=tmp, PYTHONUTF8="1",
                       PYTHONDONTWRITEBYTECODE="1")
            seed = """from plannote import models
from plannote.store import Store
s=Store()
tid=s.ensure_independent(models.SessionRef('codex','sample','demo'))
s.record_manual_change(tid,'purpose','demo-purpose','test')
"""
            subprocess.run([sys.executable, "-c", seed], cwd=root, env=env, check=True)

            def submit(prompt):
                event = dict(hook_event_name="UserPromptSubmit", session_id="sample",
                             prompt=prompt, cwd=str(root))
                result = subprocess.run(
                    [sys.executable, str(root/"plannote/ai_bridge.py"), "hook-codex"],
                    input=json.dumps(event), encoding="utf-8", capture_output=True,
                    cwd=root, check=True, env=env)
                return json.loads(result.stdout)

            def snapshot():
                return {f.name: (f.stat().st_mtime_ns, f.read_bytes())
                        for f in Path(tmp).iterdir() if f.is_file()}

            before = snapshot()
            for request in ("本轮只读检查", "请只读查看", "只读检查", "仅讨论", "不要直接修改", "read-only"):
                ctx = submit(request)["hookSpecificOutput"]["additionalContext"]
                self.assertIn("demo-purpose", ctx)
                self.assertNotIn("update --platform", ctx)
                self.assertEqual(before, snapshot())
            for request in ("本轮不要写入便签，先看一下配置是否合理", "请勿记录到便签", "只读并禁止记录", "不要记录", "do not log"):
                self.assertEqual({}, submit(request))
                self.assertEqual(before, snapshot())
            group = """from plannote import models
from plannote.store import Store
s=Store()
first=s.get_session('codex','sample')['task_id']
second=s.ensure_independent(models.SessionRef('deepseek','other','other-demo'))
s.associate([first,second])
"""
            subprocess.run([sys.executable, "-c", group], cwd=root, env=env, check=True)
            before = snapshot()
            ctx = submit("只读查看共同总账")["hookSpecificOutput"]["additionalContext"]
            self.assertIn("共同总账", ctx)
            self.assertNotIn("summarize-group", ctx)
            self.assertNotIn("update --platform", ctx)
            self.assertEqual(before, snapshot())
            ctx = submit("请修复只读模式的报错，按方案实施")["hookSpecificOutput"]["additionalContext"]
            self.assertIn("update --platform", ctx)
            self.assertNotEqual(before, snapshot())
            ctx = submit("实施已确认的改动")["hookSpecificOutput"]["additionalContext"]
            self.assertIn("update --platform", ctx)


if __name__ == "__main__":
    unittest.main()
