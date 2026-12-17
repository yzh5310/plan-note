"""External AI CLI fallback disabled.

方案便签现已改为「当前对话 AI 直读/顺手更新」（见 `plannote.ai_bridge`），
不再后台拉起外部 `agy` CLI，避免重复登录弹窗与额外账号依赖。
保留 `summarize_group` 的 CAS 写入与错误记录契约，便于单测与按需注入。
"""
from __future__ import annotations

import json


def complete(messages):
    raise RuntimeError(
        '已停用外部 AI（agy CLI）自动整理；请直接由当前对话 AI 通过 plannote.ai_bridge 读写便签。'
    )


def summarize_group(store, group_id):
    with store._connect() as c:
        group = store._group(c, group_id)
    if not group or group['closed_at']:
        return False
    revision = group['revision']
    content = {
        '总账': group['state'],
        '来源': [
            {
                '便签': m['title'],
                '关联前总账': {f: json.loads(m['snapshot_json'])[f] for f in ('purpose', 'plan', 'next')},
            }
            for m in group['members']
            if not m['left_at']
        ],
        '待决定': [{'字段': x['field'], '候选': x['effective_after']} for x in group['conflicts']],
        '原账说法不同': group['initial_conflicts'],
    }
    try:
        raw = complete([
            {
                'role': 'system',
                'content': '汇总用户主动关联的总账。输出 {"summary":"简洁中文汇总"}。'
                '不得抹去不同任务的独立目标或选择冲突的一方；每项结论注明来源便签，待决明确标待决。'
                '这是AI整理，不代表方案获批准；不得增加没有原文依据的事实。',
            },
            {'role': 'user', 'content': json.dumps(content, ensure_ascii=False)},
        ])
        value = json.loads(raw)
        if not isinstance(value, dict) or not isinstance(value.get('summary'), str) or not value['summary'].strip():
            raise ValueError('AI 返回格式无效，保留来源总账')
        with store._connect(write=True) as c:
            updated = c.execute(
                '''UPDATE ledger_groups SET summary_json=?,summary_revision=?,summary_error=NULL
                WHERE id=? AND revision=? AND closed_at IS NULL''',
                (json.dumps(value, ensure_ascii=False), revision, group_id, revision),
            )
        return bool(updated.rowcount)
    except Exception as exc:
        with store._connect(write=True) as c:
            c.execute(
                'UPDATE ledger_groups SET summary_error=? WHERE id=? AND revision=?',
                ('外部 AI 汇总已停用；各来源原账已保留，可由当前对话 AI 汇总。' + type(exc).__name__, group_id, revision),
            )
        return False
