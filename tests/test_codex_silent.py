import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from plannote.detect import codex_silent as silent, NoSession


class SilentClick(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.key = '11111111-1111-1111-1111-111111111111'
        self.other = '22222222-2222-2222-2222-222222222222'
        self.line = '这是只用于识别测试的一条独立消息'
        self.index(self.key)
        self.path = self.home/'sessions'/f'rollout-{self.key}_{self.other}.jsonl'
        self.path.parent.mkdir()
        self.write(self.key)
        db = sqlite3.connect(self.home/'state_5.sqlite')
        db.execute('create table threads(id,rollout_path,archived)')
        db.execute('insert into threads values(?,?,0)', (self.key,str(self.path)))
        db.commit()
        db.close()
        self.title = ('测试对话', 'app://-/index.html?initialRoute=/local/'+self.other)
        for mock in [patch.dict(os.environ,CODEX_HOME=str(self.home)),
                     patch.object(silent.codex,'is_codex_window',return_value=True),
                     patch.object(silent.codex,'_read_uia_document_info',return_value=self.title),
                     patch.object(silent,'_page',return_value={self.line}),
                     patch.object(silent.codex,'copy_chat_id',side_effect=AssertionError)]:
            mock.start()
            self.addCleanup(mock.stop)

    def index(self,key):
        with (self.home/'session_index.jsonl').open('a',encoding='utf8') as f:
            print(json.dumps(dict(id=key,thread_name='测试对话')),file=f)

    def write(self,key):
        meta = dict(type='session_meta',payload=dict(id=key))
        msg = dict(payload=dict(type='message',role='user',content=[dict(text=self.line)]))
        self.path.write_text(json.dumps(meta)+'\n'+json.dumps(msg),encoding='utf8')

    def test_resumed_and_stale_route(self):
        self.assertEqual(silent.detect(1).key,self.key)

    def test_duplicate(self):
        self.index(self.other)
        with self.assertRaises(NoSession): silent.detect(1)

    def test_inconsistent_metadata(self):
        self.write(self.other)
        with self.assertRaises(NoSession): silent.detect(1)

    def test_missing_text(self):
        silent._page.return_value = {'不同的消息'}
        with self.assertRaises(NoSession): silent.detect(1)

    def test_navigation(self):
        silent.codex._read_uia_document_info.side_effect = [self.title,('其他对话',None)]
        with self.assertRaises(NoSession): silent.detect(1)
