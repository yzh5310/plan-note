"""Read the clicked Codex window without menu, focus, input or clipboard actions."""
import json
import os
from pathlib import Path
import re
import sqlite3
from contextlib import closing

from . import codex, NoSession
from ..models import SessionRef


def _reject():
    raise NoSession('codex', '无法唯一确认当前对话。请打开目标聊天后重试，或右键「方案便签」选择「通过复制链接打开」。')


def _index(home, title):
    # A rename appends a new row for the same id.
    latest = {}
    with (home / 'session_index.jsonl').open(encoding='utf-8-sig') as stream:
        for line in stream:
            if line.strip():
                item = json.loads(line)
                latest[item['id']] = item.get('thread_name')
    matches = [key for key, name in latest.items() if name == title]
    if len(matches) != 1 or not re.fullmatch(r'[a-fA-F0-9-]{36}', matches[0]):
        _reject()
    return matches[0]


def _matches(home, key, labels):
    uri = (home / 'state_5.sqlite').as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=0.4)) as db:
        row = db.execute('SELECT rollout_path FROM threads WHERE id=? AND archived=0', (key,)).fetchone()
    if not row:
        return False
    path = Path(row[0].removeprefix('\\\\?\\')).resolve()
    if not path.is_relative_to(home / 'sessions') or not path.name.endswith('.jsonl'):
        return False
    # Limit reading to the candidate's recent conversation. Never match tools or instructions.
    with path.open('rb') as stream:
        meta = json.loads(stream.readline())
        if meta.get('type') != 'session_meta' or meta['payload']['id'] != key:
            return False
        offset = max(0, path.stat().st_size - 8 * 1024 * 1024)
        if offset:
            stream.seek(offset)
            stream.readline()
        for line in reversed(stream.readlines()):
            if b'"message"' not in line:
                continue
            try:
                msg = json.loads(line).get('payload', {})
            except ValueError:
                continue
            if msg.get('type') != 'message' or msg.get('role') not in ('user', 'assistant'):
                continue
            for part in msg.get('content', []):
                text = part.get('text', '').strip()
                if text.startswith(('# AGENTS.md', '<environment_context>', '<permissions instructions>')):
                    continue
                if text in labels or (msg['role'] == 'assistant' and any(x in text for x in labels if len(x) >= 24)):
                    return True
    return False


def _page(hwnd, title):
    from pywinauto.uia_defines import IUIA
    api = IUIA().iuia
    window = api.ElementFromHandle(hwnd)
    # Fetch properties together instead of crossing the process boundary per control.
    def controls(parent, kind, properties):
        cache = api.CreateCacheRequest()
        for prop in properties:
            cache.AddProperty(prop)
        items = parent.FindAllBuildCache(4, api.CreatePropertyCondition(30003, kind), cache)
        for i in range(items.Length):
            yield items.GetElement(i)

    selected, panels = set(), []
    # Group controls carry both the active sidebar marker and transcript class.
    for group in controls(window, 50026, (30005, 30012, 30102, 30022)):
        if 'current=page' in (group.CachedAriaProperties or '').split(';'):
            selected.add(group.CachedName.strip())
        if not group.CachedIsOffscreen and 'thread-scroll-container' in group.CachedClassName.split():
            panels.append(group)
    if len(panels) != 1 or (selected and selected != {title}):
        _reject()
    return {s for node in controls(panels[0], 50020, (30005,))
            if 12 <= len(s := node.CachedName.strip()) <= 4000}


def detect(hwnd):
    if not codex.is_codex_window(hwnd):
        return None
    # initialRoute can refer to a previous chat even after navigation.
    title, _ = codex._read_uia_document_info(hwnd)
    home = Path(os.environ.get('CODEX_HOME', Path.home()/'.codex')).resolve()
    try:
        key = _index(home, title)
        labels = _page(hwnd, title)
        if not labels or not _matches(home, key, labels):
            _reject()
        if _index(home, title) != key or codex._read_uia_document_info(hwnd)[0] != title:
            _reject()
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, AttributeError):
        _reject()
    return SessionRef(platform='codex', key=key, label=title, link=codex._thread_link(key))
