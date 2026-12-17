"""User-selected ledger groups; immutable origins, additive history, reversible membership."""
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from contextlib import closing

from . import models, paths, workspace as ws_mod


def now():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec='microseconds')


def dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


class FusionMixin:
    def _init_schema(self):
        super()._init_schema()
        with self._connect(write=True) as c:
            for sql in (
                '''CREATE TABLE IF NOT EXISTS ledger_groups(
                    id INTEGER PRIMARY KEY, title TEXT NOT NULL, base_json TEXT NOT NULL,
                    state_json TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 0,
                    summary_json TEXT, summary_revision INTEGER, summary_error TEXT,
                    created_at TEXT NOT NULL, closed_at TEXT)''',
                '''CREATE TABLE IF NOT EXISTS ledger_memberships(
                    id INTEGER PRIMARY KEY, group_id INTEGER NOT NULL REFERENCES ledger_groups(id),
                    task_id INTEGER NOT NULL REFERENCES tasks(id), cutoff_id INTEGER NOT NULL,
                    snapshot_json TEXT NOT NULL, joined_at TEXT NOT NULL, left_at TEXT)''',
                '''CREATE UNIQUE INDEX IF NOT EXISTS idx_ledger_active_member
                    ON ledger_memberships(task_id) WHERE left_at IS NULL''',
                '''CREATE TABLE IF NOT EXISTS ledger_resets(
                    task_id INTEGER PRIMARY KEY REFERENCES tasks(id), cutoff_id INTEGER NOT NULL,
                    snapshot_json TEXT NOT NULL, created_at TEXT NOT NULL)''',
                '''CREATE TABLE IF NOT EXISTS legacy_archive(
                    source TEXT NOT NULL, source_id TEXT NOT NULL, task_id INTEGER REFERENCES tasks(id),
                    payload TEXT NOT NULL, imported_at TEXT NOT NULL, PRIMARY KEY(source,source_id))''',
            ):
                c.execute(sql)
            cols = {r['name'] for r in c.execute('PRAGMA table_info(changes)')}
            if 'ledger_id' not in cols:
                c.execute('ALTER TABLE changes ADD COLUMN ledger_id INTEGER REFERENCES ledger_groups(id)')
            if 'conflict' not in cols:
                c.execute('ALTER TABLE changes ADD COLUMN conflict INTEGER NOT NULL DEFAULT 0')
            c.execute('''CREATE TRIGGER IF NOT EXISTS assign_change_ledger AFTER INSERT ON changes
                BEGIN UPDATE changes SET ledger_id=(SELECT group_id FROM ledger_memberships
                    WHERE task_id=NEW.task_id AND left_at IS NULL)
                WHERE id=NEW.id; END''')
            c.execute('CREATE INDEX IF NOT EXISTS idx_changes_ledger ON changes(ledger_id,id)')
            member_cols = {r['name'] for r in c.execute('PRAGMA table_info(ledger_memberships)')}
            if 'end_change_id' not in member_cols:
                c.execute('ALTER TABLE ledger_memberships ADD COLUMN end_change_id INTEGER')
            if 'shared_snapshot_json' not in member_cols:
                c.execute('ALTER TABLE ledger_memberships ADD COLUMN shared_snapshot_json TEXT')
            session_cols = {r['name'] for r in c.execute('PRAGMA table_info(sessions)')}
            if 'fusion_enabled' not in session_cols:
                c.execute('ALTER TABLE sessions ADD COLUMN fusion_enabled INTEGER NOT NULL DEFAULT 1')
            if 'workspace' not in session_cols:
                c.execute('ALTER TABLE sessions ADD COLUMN workspace TEXT')
            c.execute('''CREATE TABLE IF NOT EXISTS ideas(
                id INTEGER PRIMARY KEY,
                task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                ledger_id INTEGER REFERENCES ledger_groups(id),
                content TEXT NOT NULL,
                created_at TEXT NOT NULL)''')
            c.execute('CREATE INDEX IF NOT EXISTS idx_ideas_task ON ideas(task_id, id)')
            c.execute('CREATE INDEX IF NOT EXISTS idx_ideas_ledger ON ideas(ledger_id, id)')

    def _membership(self, c, task_id):
        return c.execute('SELECT * FROM ledger_memberships WHERE task_id=? AND left_at IS NULL', (task_id,)).fetchone()

    def group_for(self, task_id):
        with self._connect() as c:
            row = self._membership(c, task_id)
            return self._group(c, row['group_id']) if row else None

    def _group(self, c, group_id):
        row = c.execute('SELECT * FROM ledger_groups WHERE id=?', (group_id,)).fetchone()
        if not row:
            return None
        result = dict(row)
        result['state'] = json.loads(row['state_json'])
        result['members'] = [dict(r) for r in c.execute('''SELECT m.*,t.title,p.name AS project_name
            FROM ledger_memberships m JOIN tasks t ON m.task_id=t.id JOIN projects p ON t.project_id=p.id
            WHERE m.group_id=? ORDER BY m.id''', (group_id,))]
        result['conflicts'] = [self._row_to_change_dict(r) for r in c.execute('''SELECT * FROM changes
            WHERE ledger_id=? AND conflict=1 AND review_state='未经检查' ORDER BY id DESC''', (group_id,))]
        result['initial_conflicts'] = []
        snapshots = [json.loads(m['snapshot_json']) for m in result['members']]
        for field in models.FIELDS:
            variants = self._unique_parts(p for m in snapshots for p in self._baseline_parts(c, m, field))
            decided = c.execute("SELECT 1 FROM changes WHERE ledger_id=? AND field=? AND review_state IN ('已确认','已修正')", (group_id,field)).fetchone()
            if len(set(v for _,v in variants)) > 1 and not decided:
                result['initial_conflicts'].append({'field':field,'variants':variants})
        return result

    @staticmethod
    def _unique_parts(parts):
        return list(dict.fromkeys(parts))

    def _baseline_parts(self, c, snapshot, field, seen=frozenset(), cache=None):
        """Flatten only our stored aggregates; never parse or rewrite user text."""
        cache = {} if cache is None else cache
        value = snapshot[field]
        if not value:
            return []
        previous = snapshot.get('previous_groups')
        if previous is None:
            previous = [r[0] for r in c.execute(
                'SELECT DISTINCT group_id FROM ledger_memberships WHERE task_id=? AND left_at IS NOT NULL ORDER BY group_id',
                (snapshot['id'],))]
        for gid in reversed(previous):
            if gid in seen:
                continue
            old = c.execute('SELECT base_json FROM ledger_groups WHERE id=?', (gid,)).fetchone()
            if old and json.loads(old['base_json'])[field] == value:
                if (gid, field) in cache:
                    return cache[gid, field]
                members = c.execute('SELECT snapshot_json FROM ledger_memberships WHERE group_id=? ORDER BY id', (gid,)).fetchall()
                parts = self._unique_parts(p for row in members for p in self._baseline_parts(
                    c, json.loads(row[0]), field, seen | {gid}, cache))
                cache[gid, field] = parts
                return parts
        return [(snapshot['title'], value)]

    def get_task(self, task_id):
        task = super().get_task(task_id)
        if not task:
            return None
        group = self.group_for(task_id)
        task['ledger_group'] = group
        if group:
            task.update(group['state'])
            task['updated_at'] = f"{group['created_at']} / {group['revision']}"
        return task

    def ensure_independent(self, session):
        """One session -> one note, never inferred from a title or a purpose."""
        raw_key = (session.key or '').strip()
        ws_path = ws_mod.resolve_session_workspace(session.platform, raw_key) or None
        with self._connect(write=True) as c:
            old = c.execute(
                'SELECT task_id, session_key, workspace, fusion_enabled FROM sessions WHERE platform=? AND session_key=?',
                (session.platform, raw_key),
            ).fetchone()
            if old is None and raw_key:
                # 兼容 UUID 大小写差异，绝不因大小写不同误建第二份便签
                old = c.execute(
                    'SELECT task_id, session_key, workspace, fusion_enabled FROM sessions '
                    'WHERE platform=? AND lower(session_key)=lower(?)',
                    (session.platform, raw_key),
                ).fetchone()
            if old:
                # 重新主动打开旧会话时：补齐工作空间并恢复启用标记，但不覆盖已有任务标题与内容
                if (ws_path and not old['workspace']) or not old['fusion_enabled']:
                    c.execute(
                        'UPDATE sessions SET workspace=COALESCE(NULLIF(workspace, \'\'), ?), '
                        'fusion_enabled=1, updated_at=? WHERE platform=? AND session_key=?',
                        (ws_path, now(), session.platform, old['session_key']),
                    )
                return int(old['task_id'])
            # These nested public methods use separate connections, so use one transaction here.
            ts = now()
            c.execute('INSERT OR IGNORE INTO projects(name,created_at) VALUES(?,?)', ('对话便签', ts))
            pid = c.execute('SELECT id FROM projects WHERE name=?', ('对话便签',)).fetchone()[0]
            tid = c.execute('INSERT INTO tasks(project_id,title,created_at,updated_at) VALUES(?,?,?,?)',
                            (pid, session.label or raw_key, ts, ts)).lastrowid
            c.execute('''INSERT INTO sessions(platform,session_key,task_id,label,link,link_note,bound_at,updated_at,workspace)
                VALUES(?,?,?,?,?,?,?,?,?)''', (session.platform, raw_key, tid, session.label,
                                              session.link, session.link_note, ts, ts, ws_path))
            return tid

    def get_session(self, platform, session_key):
        row = super().get_session(platform, session_key)
        if row is not None:
            with self._connect() as c:
                extra = c.execute(
                    'SELECT workspace, fusion_enabled FROM sessions WHERE platform=? AND session_key=?',
                    (platform, session_key),
                ).fetchone()
                if extra:
                    row['workspace'] = extra['workspace']
                    row['fusion_enabled'] = extra['fusion_enabled']
            return row
        raw_key = (session_key or '').strip()
        if not raw_key:
            return None
        with self._connect() as c:
            hit = c.execute(
                '''SELECT s.platform, s.session_key, s.task_id, s.label, s.link, s.link_note,
                          s.cursor, s.bound_at, s.updated_at, s.workspace, s.fusion_enabled,
                          t.project_id, t.title AS task_title, p.name AS project_name
                   FROM sessions s
                   JOIN tasks t ON t.id = s.task_id
                   JOIN projects p ON p.id = t.project_id
                   WHERE s.platform = ? AND lower(s.session_key) = lower(?)''',
                (platform, raw_key),
            ).fetchone()
            return dict(hit) if hit is not None else None

    def update_session_workspace(self, platform, session_key, raw_workspace):
        ws_path = ws_mod.normalize_workspace_path(raw_workspace)
        if not ws_path:
            return False
        with self._connect(write=True) as c:
            cur = c.execute(
                'UPDATE sessions SET workspace=?, updated_at=? WHERE platform=? AND lower(session_key)=lower(?)',
                (ws_path, now(), platform, (session_key or '').strip()),
            )
            return bool(cur.rowcount)

    def confirm_all_changes(self, task_id):
        """一键确认本便签（或共同总账）内所有非冲突的「未经检查」记录。"""
        group = self.group_for(task_id)
        ts = now()
        with self._connect(write=True) as c:
            if group:
                rows = c.execute(
                    "SELECT id, task_id, field FROM changes WHERE ledger_id=? AND review_state='未经检查' AND conflict=0 ORDER BY id",
                    (group['id'],),
                ).fetchall()
            else:
                reset = c.execute('SELECT cutoff_id FROM ledger_resets WHERE task_id=?', (task_id,)).fetchone()
                cutoff = reset['cutoff_id'] if reset else 0
                rows = c.execute(
                    "SELECT id, task_id, field FROM changes WHERE task_id=? AND ledger_id IS NULL AND id>? AND review_state='未经检查' AND conflict=0 ORDER BY id",
                    (task_id, cutoff),
                ).fetchall()
            if not rows:
                return 0
            fields_touched = set()
            for r in rows:
                c.execute(
                    "UPDATE changes SET review_state='已确认', reviewed_at=? WHERE id=?",
                    (ts, r['id']),
                )
                fields_touched.add((int(r['task_id']), r['field']))
            for tid, field in fields_touched:
                self._recompute_field(c, tid, field, ts)
            return len(rows)

    def list_ideas(self, task_id):
        group = self.group_for(task_id)
        with self._connect() as c:
            if group:
                rows = c.execute(
                    'SELECT * FROM ideas WHERE ledger_id=? OR task_id IN (SELECT task_id FROM ledger_memberships WHERE group_id=? AND left_at IS NULL) ORDER BY id DESC',
                    (group['id'], group['id']),
                ).fetchall()
            else:
                rows = c.execute(
                    'SELECT * FROM ideas WHERE task_id=? ORDER BY id DESC',
                    (task_id,),
                ).fetchall()
            return [dict(r) for r in rows]

    def add_idea(self, task_id, content):
        text = (content or '').strip()
        if not text:
            raise ValueError('想法内容不能为空')
        group = self.group_for(task_id)
        ts = now()
        with self._connect(write=True) as c:
            cur = c.execute(
                'INSERT INTO ideas(task_id, ledger_id, content, created_at) VALUES(?,?,?,?)',
                (task_id, group['id'] if group else None, text, ts),
            )
            return int(cur.lastrowid)

    def delete_idea(self, idea_id):
        with self._connect(write=True) as c:
            cur = c.execute('DELETE FROM ideas WHERE id=?', (int(idea_id),))
            return bool(cur.rowcount)

    def promote_idea(self, idea_id, field, reason='从我的想法转正'):
        if field not in models.FIELDS:
            raise ValueError(f'不支持的字段：{field}')
        with self._connect() as c:
            row = c.execute('SELECT * FROM ideas WHERE id=?', (int(idea_id),)).fetchone()
        if row is None:
            raise ValueError('该想法已不存在')
        cid = self.record_manual_change(int(row['task_id']), field, row['content'], reason)
        self.delete_idea(int(idea_id))
        return cid

    def overview_signature(self):
        """轻量全局摘要签名，供无选中任务（最近便签页）判断后台是否有新数据变化。"""
        with self._connect() as c:
            row = c.execute(
                '''SELECT
                       (SELECT COUNT(*) FROM tasks),
                       (SELECT COALESCE(MAX(updated_at), '') FROM tasks),
                       (SELECT COUNT(*) FROM changes),
                       (SELECT COALESCE(MAX(id), 0) FROM changes),
                       (SELECT COUNT(*) FROM changes WHERE review_state='未经检查')'''
            ).fetchone()
            return ('none', int(row[0]), str(row[1]), int(row[2]), int(row[3]), int(row[4]))

    def list_tasks_enriched(self):
        """返回带会话、工作空间、组信息与最近 AI 活动摘要的任务列表，供分类弹窗与切换器使用。"""
        tasks = self.list_tasks()
        with self._connect() as c:
            sess_rows = c.execute(
                'SELECT platform, session_key, task_id, label, link, link_note, workspace, bound_at, updated_at '
                'FROM sessions ORDER BY bound_at ASC'
            ).fetchall()
            sess_by_task = {}
            for r in sess_rows:
                sess_by_task.setdefault(int(r['task_id']), []).append(dict(r))

            active_groups = {}
            for r in c.execute(
                'SELECT m.task_id, g.id AS group_id, g.title AS group_title, g.created_at, g.revision '
                'FROM ledger_memberships m JOIN ledger_groups g ON g.id = m.group_id WHERE m.left_at IS NULL'
            ).fetchall():
                active_groups[int(r['task_id'])] = dict(r)

            change_stats = {}
            for r in c.execute(
                '''SELECT task_id,
                          COUNT(*) AS total_changes,
                          SUM(CASE WHEN review_state='未经检查' THEN 1 ELSE 0 END) AS pending_count,
                          MAX(created_at) AS last_change_at
                   FROM changes GROUP BY task_id'''
            ).fetchall():
                change_stats[int(r['task_id'])] = dict(r)

            latest_is_auto = {}
            for r in c.execute(
                '''SELECT c1.task_id, c1.is_auto, c1.field, c1.created_at
                   FROM changes c1
                   JOIN (SELECT task_id, MAX(id) AS max_id FROM changes GROUP BY task_id) c2
                     ON c1.id = c2.max_id'''
            ).fetchall():
                latest_is_auto[int(r['task_id'])] = dict(r)

        enriched = []
        for t in tasks:
            tid = int(t['id'])
            sessions = sess_by_task.get(tid, [])
            t['sessions'] = sessions
            t['active_group'] = active_groups.get(tid)
            st = change_stats.get(tid) or {}
            t['pending_count'] = int(st.get('pending_count') or 0)
            t['change_count'] = int(st.get('total_changes') or 0)
            last_ch = latest_is_auto.get(tid)
            t['last_by_ai'] = bool(last_ch and last_ch.get('is_auto'))
            t['last_change_at'] = (st.get('last_change_at') or '')
            t['sort_updated_at'] = max(str(t.get('updated_at') or ''), str(t['last_change_at'] or ''))
            plat_key, plat_label, ws_key, ws_label = ws_mod.classify_task_bucket(t)
            t['platform'] = plat_key
            t['platform_label'] = plat_label
            t['workspace_key'] = ws_key
            t['workspace_label'] = ws_label
            enriched.append(t)
        return enriched

    def associate(self, task_ids, title=''):
        ids = sorted(set(int(t) for t in task_ids))
        if len(ids) < 2:
            raise ValueError('至少选择两个独立便签；不会按目的自动关联')
        with self._connect(write=True) as c:
            snapshots = []
            for tid in ids:
                if self._membership(c, tid):
                    raise ValueError('所选便签已有共同总账。请先解除它的原关联，避免隐式扩大范围。')
                row = c.execute('SELECT * FROM tasks WHERE id=?', (tid,)).fetchone()
                if not row:
                    raise ValueError('所选便签已不存在，请刷新后重选')
                snapshot = dict(row)
                snapshot['history_ids'] = [r[0] for r in c.execute(
                    'SELECT id FROM changes WHERE task_id=? AND ledger_id IS NULL ORDER BY id', (tid,))]
                snapshot['history_snapshot'] = [self._row_to_change_dict(r) for r in c.execute(
                    'SELECT * FROM changes WHERE task_id=? AND ledger_id IS NULL ORDER BY id', (tid,))]
                snapshot['previous_groups'] = [r[0] for r in c.execute(
                    'SELECT DISTINCT group_id FROM ledger_memberships WHERE task_id=? AND left_at IS NOT NULL', (tid,))]
                snapshots.append(snapshot)
            # Lossless baseline first. AI may condense it later; it never chooses between contradictions.
            baseline = {}
            for field in models.FIELDS:
                values = self._unique_parts(p for s in snapshots for p in self._baseline_parts(c, s, field))
                distinct = list(dict.fromkeys(v for _, v in values))
                baseline[field] = distinct[0] if len(distinct) == 1 else '\n\n'.join(
                    f'【{name}】\n{value}' for name, value in values)
            ts = now()
            label = title.strip() or ' ＋ '.join(s['title'] for s in snapshots)
            gid = c.execute('''INSERT INTO ledger_groups(title,base_json,state_json,created_at)
                VALUES(?,?,?,?)''', (label, dump(baseline), dump(baseline), ts)).lastrowid
            cutoff = c.execute('SELECT COALESCE(MAX(id),0) FROM changes').fetchone()[0]
            for snap in snapshots:
                c.execute('''INSERT INTO ledger_memberships(group_id,task_id,cutoff_id,snapshot_json,joined_at)
                    VALUES(?,?,?,?,?)''', (gid, snap['id'], cutoff, dump(snap), ts))
            return gid

    def detach(self, task_id):
        """Keep a local shared-state snapshot and every group event. Nothing is deleted."""
        with self._connect(write=True) as c:
            m = self._membership(c, task_id)
            if not m:
                return
            group = self._group(c, m['group_id'])
            ts = now()
            remaining = [r['task_id'] for r in group['members'] if not r['left_at'] and r['task_id'] != task_id]
            leaving = [task_id] + remaining if len(remaining) < 2 else [task_id]
            cutoff = c.execute('SELECT COALESCE(MAX(id),0) FROM changes').fetchone()[0]
            shared_snapshot = dump([self._row_to_change_dict(r) for r in c.execute('SELECT * FROM changes WHERE ledger_id=? ORDER BY id', (m['group_id'],))])
            for tid in leaving:
                c.execute('UPDATE ledger_memberships SET left_at=?,end_change_id=?,shared_snapshot_json=? WHERE task_id=? AND left_at IS NULL', (ts, cutoff, shared_snapshot, tid))
                c.execute('''INSERT INTO ledger_resets VALUES(?,?,?,?) ON CONFLICT(task_id) DO UPDATE SET
                    cutoff_id=excluded.cutoff_id,snapshot_json=excluded.snapshot_json,created_at=excluded.created_at''',
                    (tid, cutoff, dump(group['state']), ts))
                c.execute('UPDATE tasks SET purpose=?,plan=?,next=?,updated_at=? WHERE id=?',
                    (*(group['state'][f] for f in models.FIELDS), ts, tid))
            c.execute('UPDATE ledger_groups SET revision=revision+1,closed_at=? WHERE id=?',
                        (ts if len(remaining) < 2 else None, m['group_id']))

    def list_changes(self, task_id, *, field=None):
        group = self.group_for(task_id)
        with self._connect() as c:
            if group:
                sql, args = 'SELECT * FROM changes WHERE ledger_id=?', [group['id']]
            else:
                reset = c.execute('SELECT cutoff_id FROM ledger_resets WHERE task_id=?', (task_id,)).fetchone()
                sql, args = 'SELECT * FROM changes WHERE task_id=? AND ledger_id IS NULL', [task_id]
                if reset:
                    sql += ' AND id>?'
                    args.append(reset['cutoff_id'])
            if field is not None:
                if field not in models.FIELDS:
                    raise ValueError('未知字段')
                sql += ' AND field=?'
                args.append(field)
            return [self._row_to_change_dict(r) for r in c.execute(sql + ' ORDER BY id', args)]

    def historical_accounts(self, task_id):
        """Snapshots establish the exact association boundary, independent of later edits."""
        with self._connect() as c:
            m = self._membership(c, task_id)
            if m:
                rows = c.execute('SELECT * FROM ledger_memberships WHERE group_id=? ORDER BY id', (m['group_id'],)).fetchall()
            else:
                rows = c.execute('SELECT * FROM ledger_memberships WHERE task_id=? ORDER BY id', (task_id,)).fetchall()
            result = []
            for row in rows:
                snap = json.loads(row['snapshot_json'])
                snap['boundary'] = row['joined_at']
                snap['ended'] = row['left_at']
                snap['group_id'] = row['group_id']
                snap['history'] = snap.get('history_snapshot') or [self._row_to_change_dict(r) for r in c.execute(
                    'SELECT * FROM changes WHERE task_id=? AND ledger_id IS NULL AND id<=? ORDER BY id',
                    (row['task_id'], row['cutoff_id']))]
                if row['left_at']:
                    snap['shared_history'] = json.loads(row['shared_snapshot_json']) if row['shared_snapshot_json'] else [self._row_to_change_dict(r) for r in c.execute(
                        'SELECT * FROM changes WHERE ledger_id=? AND id<=? ORDER BY id', (row['group_id'],row['end_change_id']))]
                result.append(snap)
            return result

    def _recompute_field(self, c, task_id, field, timestamp):
        m = self._membership(c, task_id)
        if not m:
            reset = c.execute('SELECT * FROM ledger_resets WHERE task_id=?', (task_id,)).fetchone()
            row = c.execute('''SELECT * FROM changes WHERE task_id=? AND field=? AND ledger_id IS NULL
                AND id>? AND review_state!='已撤回' ORDER BY id DESC LIMIT 1''',
                (task_id, field, reset['cutoff_id'] if reset else 0)).fetchone()
            value = (row['corrected_after'] if row['review_state']=='已修正' else row['after_text']) if row else (
                json.loads(reset['snapshot_json'])[field] if reset else c.execute(
                    f'SELECT init_{field} FROM tasks WHERE id=?', (task_id,)).fetchone()[0])
            c.execute(f'UPDATE tasks SET {field}=?,updated_at=? WHERE id=?', (value, timestamp, task_id))
        else:
            value = json.loads(c.execute('SELECT state_json FROM ledger_groups WHERE id=?', (m['group_id'],)).fetchone()[0])[field]
        gids = {r[0] for r in c.execute('SELECT DISTINCT ledger_id FROM changes WHERE task_id=? AND ledger_id IS NOT NULL', (task_id,))}
        for gid in gids:
            self._recompute_group(c, gid, field)
        return value

    def _recompute_group(self, c, gid, field):
        group = c.execute('SELECT * FROM ledger_groups WHERE id=?', (gid,)).fetchone()
        state = json.loads(group['state_json'])
        value = json.loads(group['base_json'])[field]
        for row in c.execute('SELECT * FROM changes WHERE ledger_id=? AND field=? ORDER BY id', (gid, field)).fetchall():
            if row['review_state'] == '已撤回':
                continue
            after = row['corrected_after'] if row['review_state']=='已修正' else row['after_text']
            conflict = row['review_state']=='未经检查' and bool(value) and after != value
            c.execute('UPDATE changes SET conflict=? WHERE id=?', (int(conflict), row['id']))
            if not conflict:
                value = after
        state[field] = value
        c.execute('UPDATE ledger_groups SET state_json=?,revision=revision+1 WHERE id=?', (dump(state), gid))

    def handoff_fields(self, task_id):
        task = self.get_task(task_id)
        changes = self.list_changes(task_id)
        group = task.get('ledger_group')
        fields = []
        for f in models.FIELDS:
            ch = next((x for x in reversed(changes) if x['field']==f and x['review_state']!='已撤回' and not x.get('conflict')), None)
            status = ch['review_state'] if ch else '原总账汇集，待核对' if group else '初始记录'
            source = format_origin(ch) if ch else '各原账来源保留' if group else task['title']
            fields.append((models.FIELD_NAMES[f], task[f], status, source))
        if group and group['conflicts']:
            fields.append(('待决定事项', '\n'.join(f"{models.FIELD_NAMES[x['field']]}：{x['effective_after']}（{format_origin(x)}）" for x in group['conflicts']), '存在冲突', '不替用户裁决'))
        if group and group['initial_conflicts']:
            fields.append(('原账待决定事项', '\n'.join(models.FIELD_NAMES[x['field']]+'：'+' / '.join(n+'：'+v for n,v in x['variants']) for x in group['initial_conflicts']), '原账说法不同', '尚未替用户裁决'))
        return ('共同总账' if group else task['project_name'], group['title'] if group else task['title'], fields)

    def legacy_records(self, task_id):
        with self._connect() as c:
            return [json.loads(r[0]) for r in c.execute('SELECT payload FROM legacy_archive WHERE task_id=? ORDER BY source,source_id', (task_id,))]

    def record_manual_change(self, task_id, field, after, reason=None, *, before=None, quote=''):
        task = self.get_task(task_id)
        if not task:
            raise ValueError('便签已不存在')
        if before is None:
            before = task.get(field) or None
        return self.record_change(task_id, models.Change(field,before,after,reason,quote,''),
                                  source_label=task['title'],is_auto=False)

    def list_sessions(self, task_id=None):
        rows = super().list_sessions(task_id)
        with self._connect() as c:
            enabled = {(r['platform'],r['session_key']) for r in c.execute('SELECT platform,session_key FROM sessions WHERE fusion_enabled=1')}
        return [r for r in rows if (r['platform'],r['session_key']) in enabled]

    def import_legacy(self, source=None):
        source = Path(source) if source else Path(os.environ['LOCALAPPDATA']) / 'CodexPlanNote/notes.sqlite'
        if not source.exists():
            return 0
        count = 0
        with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as old:
            old.row_factory = sqlite3.Row
            notes = [dict(r) for r in old.execute('SELECT * FROM notes')]
            tables = {r[0] for r in old.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for note in notes:
                payload = {'note': note}
                for table in ('ideas', 'why_focus'):
                    payload[table] = [dict(r) for r in old.execute(f'SELECT * FROM {table} WHERE chat=?', (note['id'],))] if table in tables else []
                with self._connect() as c:
                    exists = c.execute('SELECT 1 FROM legacy_archive WHERE source=? AND source_id=?', ('codex-v1', note['id'])).fetchone()
                if exists:
                    continue
                tid = self.ensure_independent(models.SessionRef('codex', note['id'], note['label'], 'codex://threads/' + note['id']))
                try:
                    state = json.loads(note['state'] or '{}')
                except (ValueError, TypeError):
                    state = {}
                purposes, plans = [], []
                for goal in state.get('goals', []):
                    purposes.append(goal.get('purpose', ''))
                    for p in goal.get('plans', []):
                        if p.get('status') != '已撤回':
                            plans.append(f"【{goal.get('purpose','')} · {p.get('status','未检查')}】{p.get('text','')}")
                with self._connect(write=True) as c:
                    if c.execute('SELECT 1 FROM legacy_archive WHERE source=? AND source_id=?', ('codex-v1', note['id'])).fetchone():
                        continue
                    c.execute('INSERT INTO legacy_archive VALUES(?,?,?,?,?)', ('codex-v1', note['id'], tid, dump(payload), now()))
                    if not note.get('enabled',1):
                        c.execute('UPDATE sessions SET fusion_enabled=0 WHERE platform=? AND session_key=?', ('codex',note['id']))
                    # Imported originals are archived verbatim. Only fill an otherwise empty independent account.
                    row = c.execute('SELECT purpose,plan FROM tasks WHERE id=?', (tid,)).fetchone()
                    if not row['purpose'] and not row['plan'] and not self._membership(c, tid):
                        purpose, plan = '\n'.join(purposes), '\n\n'.join(plans)
                        c.execute('UPDATE tasks SET init_purpose=?,purpose=?,init_plan=?,plan=? WHERE id=?', (purpose,purpose,plan,plan,tid))
                    count += 1
        return count


def format_origin(change):
    if not change:
        return '初始记录'
    return (change.get('source_label') or models.PLATFORM_NAMES.get(change.get('platform'), '手动记录')) + f" #{change['id']}"
