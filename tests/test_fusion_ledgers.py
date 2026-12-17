import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault('CROSS_PLAN_NOTE_DATA', tempfile.mkdtemp(prefix='fusion-tests-'))
from plannote import paths
from plannote.store import Store
from plannote.models import SessionRef, Change, Turn
from plannote.local_ai import summarize_group


class Ledgers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        for attr, value in (('DATA',root), ('DB',root/'notes.sqlite')):
            p = patch.object(paths, attr, value)
            p.start()
            self.addCleanup(p.stop)
        self.s = Store()
        self.a = self.s.ensure_independent(SessionRef('codex','chat-a','甲任务'))
        self.b = self.s.ensure_independent(SessionRef('deepseek','chat-b','乙任务'))
        self.s.record_manual_change(self.a,'plan','原方案甲','甲原因')
        self.s.record_manual_change(self.b,'plan','原方案乙','乙原因')

    def test_independent_identity_not_title_or_purpose(self):
        other = self.s.ensure_independent(SessionRef('codex','chat-c','甲任务'))
        self.assertNotEqual(self.a,other)
        self.assertEqual(self.a,self.s.ensure_independent(SessionRef('codex','chat-a','改名')))
        self.assertIsNone(self.s.group_for(self.a))

    def test_explicit_group_frozen_origins_shared_future(self):
        old = self.s.list_changes(self.a)
        gid = self.s.associate([self.a,self.b])
        self.assertIn('原方案甲',self.s.get_task(self.b)['plan'])
        self.assertIn('原方案乙',self.s.get_task(self.a)['plan'])
        self.assertEqual([],self.s.list_changes(self.a))
        self.s.record_manual_change(self.b,'plan','新的共同决定','已确认调整')
        self.assertEqual('新的共同决定',self.s.get_task(self.a)['plan'])
        self.assertEqual('新的共同决定',self.s.get_task(self.b)['plan'])
        event = self.s.list_changes(self.a)[0]
        self.assertEqual(self.b,event['task_id'])
        self.assertEqual(gid,event['ledger_id'])
        snapshots = self.s.historical_accounts(self.a)
        self.assertEqual(old,snapshots[0]['history'])
        self.assertEqual('原方案甲',snapshots[0]['plan'])
        with self.s._connect() as c:
            self.assertEqual('原方案甲',c.execute('SELECT plan FROM tasks WHERE id=?',(self.a,)).fetchone()[0])

    def test_auto_conflict_never_silently_overwrites(self):
        self.s.associate([self.a,self.b])
        self.s.record_manual_change(self.a,'plan','共同已定方案')
        cid = self.s.record_change(self.b,Change('plan','过期旧值','另一个候选',None,'原话','turn-2'),platform='deepseek',session_key='chat-b')
        self.assertEqual('共同已定方案',self.s.get_task(self.b)['plan'])
        self.assertEqual(cid,self.s.group_for(self.a)['conflicts'][0]['id'])
        self.s.confirm_change(cid)
        self.assertEqual('另一个候选',self.s.get_task(self.a)['plan'])
        self.s.withdraw_change(cid)
        self.assertEqual('共同已定方案',self.s.get_task(self.a)['plan'])

    def test_detach_keeps_shared_history_snapshot_and_independence(self):
        self.s.associate([self.a,self.b])
        self.s.record_manual_change(self.b,'plan','关联期间决定')
        self.s.detach(self.a)
        self.assertIsNone(self.s.group_for(self.a))
        self.assertIsNone(self.s.group_for(self.b))
        self.assertEqual('关联期间决定',self.s.get_task(self.a)['plan'])
        self.s.record_manual_change(self.a,'plan','甲之后独立')
        self.assertEqual('关联期间决定',self.s.get_task(self.b)['plan'])
        history = self.s.historical_accounts(self.a)[0]
        self.assertEqual('原方案甲',history['plan'])
        self.assertEqual('关联期间决定',history['shared_history'][0]['effective_after'])
        self.s.associate([self.a,self.b])
        self.assertIn('甲之后独立',self.s.get_task(self.b)['plan'])

    def test_no_implicit_transitive_link_and_duplicate_input(self):
        self.s.associate([self.a,self.b,self.a])
        c = self.s.ensure_independent(SessionRef('multica','c','丙'))
        with self.assertRaises(ValueError):
            self.s.associate([c,self.a])
        self.assertIsNone(self.s.group_for(c))

    def test_reassociation_flattens_only_known_aggregates_without_losing_variants(self):
        self.s.record_manual_change(self.a, 'purpose', '原目的甲')
        self.s.record_manual_change(self.b, 'purpose', '原目的乙')
        self.s.associate([self.a, self.b])
        original_history = self.s.historical_accounts(self.a)
        self.s.detach(self.a)
        self.s.record_manual_change(self.a, 'purpose', '甲的新目的')
        expected = '【甲任务】\n甲的新目的\n\n【甲任务】\n原目的甲\n\n【乙任务】\n原目的乙'
        for _ in range(4):
            self.s.associate([self.a, self.b])
            self.assertEqual(expected, self.s.get_task(self.a)['purpose'])
            variants = self.s.group_for(self.a)['initial_conflicts'][0]['variants']
            self.assertEqual(3, len(variants))
            self.s.detach(self.a)
        self.assertEqual(original_history[0]['history'], self.s.historical_accounts(self.a)[0]['history'])
        self.assertEqual(expected, self.s.get_task(self.b)['purpose'])

    def test_source_like_user_text_is_not_parsed_as_generated_provenance(self):
        literal = '【乙任务】\n用户主动写的正文\n\n【其他】\n仍须完整保留'
        self.s.record_manual_change(self.a, 'purpose', literal)
        self.s.record_manual_change(self.b, 'purpose', '乙目的')
        self.s.associate([self.a, self.b])
        self.s.detach(self.a)
        self.s.record_manual_change(self.b, 'purpose', '乙之后修改')
        self.s.associate([self.a, self.b])
        self.assertIn(literal, self.s.get_task(self.a)['purpose'])
        self.assertIn(('甲任务', literal), self.s.group_for(self.a)['initial_conflicts'][0]['variants'])

    def test_acceptance_reopening_preserves_detached_snapshot_and_history(self):
        def seed():
            a = self.s.ensure_independent(SessionRef('codex', 'fusion-accept-a', '验收甲 · 界面目标'))
            b = self.s.ensure_independent(SessionRef('deepseek', 'fusion-accept-b', '验收乙 · 历史数据'))
            if not self.s.list_changes(a) and not self.s.group_for(a) and not self.s.historical_accounts(a):
                self.s.record_manual_change(a, 'purpose', '当前对话打开即看总账')
                self.s.record_manual_change(a, 'plan', '甲原方案：先保留清晰入口', '避免用户点错')
            if not self.s.list_changes(b) and not self.s.group_for(b) and not self.s.historical_accounts(b):
                self.s.record_manual_change(b, 'purpose', '保留原历史与回退')
                self.s.record_manual_change(b, 'plan', '乙原方案：先完整保存数据', '避免丢失旧史')
            return self.s, a, b

        store, a, b = seed()
        store.associate([a, b])
        store.record_manual_change(a, 'plan', '解除前的共同快照')
        store.detach(a)
        before = store.historical_accounts(a)
        with store._connect() as c:
            count = c.execute('SELECT COUNT(*) FROM changes').fetchone()[0]
        seed()
        self.assertEqual('解除前的共同快照', store.get_task(a)['plan'])
        self.assertEqual('解除前的共同快照', store.get_task(b)['plan'])
        self.assertEqual(before, store.historical_accounts(a))
        with store._connect() as c:
            self.assertEqual(count, c.execute('SELECT COUNT(*) FROM changes').fetchone()[0])

    def test_three_members_leave_does_not_rewrite_remaining(self):
        c = self.s.ensure_independent(SessionRef('multica','c','丙'))
        self.s.associate([self.a,self.b,c])
        before = self.s.get_task(c)['plan']
        self.s.detach(self.a)
        self.assertEqual(before,self.s.get_task(c)['plan'])
        self.s.record_manual_change(self.b,'next','共同下一步')
        self.assertEqual('共同下一步',self.s.get_task(c)['next'])
        self.assertEqual('',self.s.get_task(self.a)['next'])

    def test_detached_shared_history_is_frozen_against_later_reviews(self):
        third = self.s.ensure_independent(SessionRef('multica','third','丙'))
        self.s.associate([self.a,self.b,third])
        cid = self.s.record_manual_change(self.b,'plan','关联期间已采用')
        self.s.detach(self.a)
        before = self.s.historical_accounts(self.a)[0]['shared_history']
        self.s.withdraw_change(cid)
        self.s.record_manual_change(self.b,'next','解除之后其他成员的更新')
        self.assertEqual(before,self.s.historical_accounts(self.a)[0]['shared_history'])
        self.assertEqual('关联期间已采用',self.s.get_task(self.a)['plan'])

    def test_ai_summary_compare_and_swap_discards_stale_answer(self):
        gid = self.s.associate([self.a,self.b])
        def updating(_):
            self.s.record_manual_change(self.b,'plan','比摘要更新的决定')
            return json.dumps({'summary':'旧摘要'})
        with patch('plannote.local_ai.complete',side_effect=updating):
            self.assertFalse(summarize_group(self.s,gid))
        group = self.s.group_for(self.a)
        self.assertIsNone(group['summary_json'])
        self.assertEqual('比摘要更新的决定',group['state']['plan'])
        with patch('plannote.local_ai.complete',return_value=json.dumps({'summary':'含甲乙来源的概括'})):
            self.assertTrue(summarize_group(self.s,gid))
        self.assertEqual(self.s.group_for(self.a)['revision'],self.s.group_for(self.b)['summary_revision'])

    def test_cursor_batch_same_group_and_failures_are_atomic(self):
        self.s.bind_session(self.b,SessionRef('deepseek','chat-b','乙任务'),cursor='start')
        self.s.associate([self.a,self.b])
        change = {'change':Change('next','','下一步乙',None,'原话','t1'),'platform':'deepseek','session_key':'chat-b'}
        with self.assertRaises(ValueError):
            self.s.apply_task_auto_changes_and_cursors(self.b,[change],cursor_updates=[{'platform':'deepseek','session_key':'chat-b','expected_cursor':'wrong','new_cursor':'end'}])
        self.assertFalse(self.s.list_changes(self.a))
        self.s.apply_task_auto_changes_and_cursors(self.b,[change],cursor_updates=[{'platform':'deepseek','session_key':'chat-b','expected_cursor':'start','new_cursor':'end'}])
        self.assertEqual('下一步乙',self.s.get_task(self.a)['next'])
        self.assertEqual('end',self.s.get_session('deepseek','chat-b')['cursor'])

    def test_legacy_roundtrip_preserves_versions_withdrawals_and_ideas(self):
        path = Path(self.tmp.name)/'legacy.sqlite'
        state = {'goals':[{'purpose':'原目的','plans':[{'id':'p','text':'当前','status':'已撤回','previous_versions':[{'text':'旧版本','status':'已采用'}]}]}]}
        with sqlite3.connect(path) as c:
            c.execute('CREATE TABLE notes(id,label,state,enabled,draft)')
            c.execute('INSERT INTO notes VALUES(?,?,?,?,?)',('old-chat','旧会话',json.dumps(state,ensure_ascii=False),0,'尚未整理草稿'))
            c.execute('CREATE TABLE ideas(id,chat,title,body)')
            c.execute('INSERT INTO ideas VALUES(?,?,?,?)',(1,'old-chat','旧想法','完整正文'))
        c.close()
        before = path.read_bytes()
        self.assertEqual(1,self.s.import_legacy(path))
        self.assertEqual(0,self.s.import_legacy(path))
        self.assertEqual(before,path.read_bytes())
        tid = self.s.get_session('codex','old-chat')['task_id']
        payload = self.s.legacy_records(tid)[0]
        self.assertEqual(state,json.loads(payload['note']['state']))
        self.assertEqual('完整正文',payload['ideas'][0]['body'])
        self.assertEqual('尚未整理草稿',payload['note']['draft'])
        self.assertNotIn('old-chat',[r['session_key'] for r in self.s.list_sessions()])

    def test_failure_keeps_baseline_and_history(self):
        gid = self.s.associate([self.a,self.b])
        with patch('plannote.local_ai.complete',side_effect=RuntimeError('失败')):
            self.assertFalse(summarize_group(self.s,gid))
        group = self.s.group_for(self.a)
        self.assertTrue(group['summary_error'])
        self.assertIn('原方案乙',group['state']['plan'])
        self.assertEqual(2,len(self.s.historical_accounts(self.a)))


if __name__ == '__main__':
    unittest.main()
