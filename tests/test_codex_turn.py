import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from plannote import codex_turn as t, paths, models


class PerTurn(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for patcher in (patch.multiple(paths, DATA=self.root, DB=self.root/'notes.sqlite'),
                        patch.dict(os.environ, CODEX_HOME=tmp.name, CODEX_THREAD_ID='sample',
                                   CROSS_PLAN_NOTE_DATA=tmp.name)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.store = t.bridge.Store()
        self.tid = self.store.ensure_independent(models.SessionRef('codex','sample','demo'))
        self.event = dict(session_id='sample', turn_id='t1', hook_event_name='UserPromptSubmit',
                          prompt='开始实施')
        self.stop = dict(self.event,hook_event_name='Stop',last_assistant_message='完成')
        self.file = t.receipt('sample')

    def test_retry_only_once_and_readback(self):
        self.assertIn('--same',str(t.hook(self.event)))
        self.assertEqual(t.hook(self.stop)['decision'],'block')
        self.assertEqual(t.hook(self.stop),{})
        self.assertEqual(t.hook(dict(self.stop,stop_hook_active=True)),{})
        values = dict(purpose='目标',plan='方案',next='验收')
        self.assertEqual(len(t.finish('sample','t1',values)['recorded_ids']),3)
        self.assertEqual(t.hook(self.stop),{})
        t.hook(dict(self.event,turn_id='t2'))
        self.assertEqual(t.finish('sample','t2',values)['recorded_ids'],[])
        t.hook(dict(self.event,turn_id='t3'))
        self.assertEqual(t.finish('sample','t3',{})['recorded_ids'],[])
        self.assertEqual(len(self.store.list_changes(self.tid)),3)

    def test_readonly_skip_unbound(self):
        self.assertFalse(t.hook(dict(self.event,session_id='unknown')))
        for prompt in ['只读检查','仅讨论','不要记录','禁止写入便签']:
            self.assertNotIn('--turn',str(t.hook(dict(self.event,prompt=prompt))))
            self.assertFalse(t.hook(self.stop))
            self.assertFalse(self.file.exists())

    def test_late_bind(self):
        transcript = self.root/'sessions'/'rollout-sample.jsonl'
        transcript.parent.mkdir()
        for prompt,expected in [('本轮只读',False),('实施方案',True)]:
            records = [dict(type='task_started',turn_id='t1'),
                       dict(type='message',role='user',content=[dict(text=prompt)])]
            transcript.write_text('\n'.join(json.dumps(dict(payload=r)) for r in records))
            self.assertEqual(bool(t.hook(dict(self.stop,transcript_path=str(transcript)))),expected)

    def test_user_changes_and_stale_turn(self):
        t.hook(self.event)
        t.hook(dict(self.event,turn_id='t2'))
        with self.assertRaises(ValueError):
            t.finish('sample','t1',dict(plan='过时'))
        self.store.record_manual_change(self.tid,'plan','用户修改','test')
        with self.assertRaises(ValueError):
            t.finish('sample','t2',dict(plan='覆盖'))
        self.assertEqual(self.store.get_task(self.tid)['plan'],'用户修改')

    def test_disabled_or_rebound(self):
        t.hook(self.event)
        self.store.unbind_session('codex','sample')
        with self.assertRaises(ValueError):
            t.finish('sample','t1',dict(plan='已解绑'))
        self.store.ensure_independent(models.SessionRef('codex','sample','重新绑定'))
        with self.assertRaises(ValueError):
            t.finish('sample','t1',dict(plan='已换绑'))

    def test_group_and_sensitive(self):
        t.hook(self.event)
        with self.assertRaises(ValueError):
            t.finish('sample','t1',dict(plan='https://example.org'))
        other = self.store.ensure_independent(models.SessionRef('codex','other','demo2'))
        self.store.associate([self.tid,other])
        self.assertNotIn('--turn',str(t.hook(self.event)))
        self.assertFalse(t.hook(self.stop))
        with self.assertRaises(ValueError):
            t.finish('sample','t1',dict(plan='覆盖'))

    def test_mid_turn_optout(self):
        t.hook(self.event)
        self.assertFalse(t.hook(dict(self.event,prompt='不要记录')))
        self.assertFalse(t.hook(self.stop))
        with self.assertRaises(ValueError):
            t.finish('sample','t1',dict(plan='取消'))

    def test_identity_and_multiline(self):
        t.hook(self.event)
        with patch.dict(os.environ,CODEX_THREAD_ID=''):
            with self.assertRaises(ValueError):
                t.finish('sample','t1',dict(plan='错误'))
        t.finish('sample','t1',dict(plan='第一行\r\n第二行'))
        self.assertEqual(self.store.get_task(self.tid)['plan'],'第一行\n第二行')
