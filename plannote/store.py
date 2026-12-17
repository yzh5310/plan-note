"""SQLite 数据核心与状态推导引擎。

管理「项目 -> 任务 -> 已关联会话 / 方案演变记录」，严格隔离旧版 Codex 方案便签目录。
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from typing import Iterator, Optional

from plannote import models, paths


_UNSET = object()


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _clean_required(value: str, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label}不能为空")
    return value.strip()


def _clean_optional(value: Optional[str]) -> Optional[str]:
    if value is None or not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped if stripped else None


def _is_forbidden_path(target: Path) -> bool:
    resolved = target.resolve()
    for bad in paths.FORBIDDEN:
        bad_resolved = bad.resolve()
        if resolved == bad_resolved or bad_resolved in resolved.parents:
            return True
    return False


def _validate_db_path(db_path: Optional[Path | str]) -> Path:
    if _is_forbidden_path(paths.DATA):
        raise RuntimeError("数据目录不能指向旧版方案便签目录")
    if _is_forbidden_path(paths.DB):
        raise RuntimeError("数据目录不能指向旧版方案便签目录")
    if db_path is not None:
        resolved = Path(db_path).resolve()
        if _is_forbidden_path(resolved) or resolved != paths.DB.resolve():
            raise RuntimeError("所有 SQLite 数据必须写入 plannote.paths.DB，禁止绕过路径隔离")
    data_dir = paths.ensure_data()
    db_file = data_dir / "notes.sqlite"
    if _is_forbidden_path(db_file):
        raise RuntimeError("数据目录不能指向旧版方案便签目录")
    return db_file


class BaseStore:
    """跨平台方案便签的 SQLite 存储与状态重算引擎。"""

    def __init__(self, db_path: Optional[Path | str] = None) -> None:
        self.db_path = _validate_db_path(db_path)
        self._init_schema()

    @contextmanager
    def _connect(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(
            self.db_path, timeout=5.0, isolation_level=None
        )
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            if write and conn.in_transaction:
                conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def close(self) -> None:
        """兼容显式关闭调用（短连接模式下无需额外释放）。"""

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _init_schema(self) -> None:
        with self._connect(write=True) as conn:
            # 禁止使用 executescript()：它在 Python sqlite3 中会隐式提交当前 BEGIN IMMEDIATE 事务，
            # 导致后续 PRAGMA table_info + ALTER TABLE 脱离写锁并引发旧库并发升级竞态。
            ddl_statements = (
                """
                CREATE TABLE IF NOT EXISTS projects (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    created_at TEXT NOT NULL
                )
                """,
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                    title TEXT NOT NULL,
                    init_purpose TEXT NOT NULL DEFAULT '',
                    init_plan TEXT NOT NULL DEFAULT '',
                    init_next TEXT NOT NULL DEFAULT '',
                    purpose TEXT NOT NULL DEFAULT '',
                    plan TEXT NOT NULL DEFAULT '',
                    next TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """,
                "CREATE INDEX IF NOT EXISTS idx_tasks_project ON tasks(project_id, id)",
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    platform TEXT NOT NULL,
                    session_key TEXT NOT NULL,
                    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                    label TEXT NOT NULL DEFAULT '',
                    link TEXT,
                    link_note TEXT,
                    cursor TEXT,
                    bound_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (platform, session_key)
                )
                """,
                "CREATE INDEX IF NOT EXISTS idx_sessions_task ON sessions(task_id)",
                """
                CREATE TABLE IF NOT EXISTS changes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id INTEGER NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
                    field TEXT NOT NULL,
                    before_text TEXT,
                    after_text TEXT NOT NULL,
                    reason TEXT,
                    quote TEXT NOT NULL DEFAULT '',
                    platform TEXT,
                    session_key TEXT,
                    turn_id TEXT,
                    source_label TEXT,
                    source_link TEXT,
                    source_link_note TEXT,
                    is_auto INTEGER NOT NULL DEFAULT 1,
                    review_state TEXT NOT NULL DEFAULT '未经检查',
                    corrected_after TEXT,
                    review_note TEXT,
                    correction_note TEXT,
                    withdraw_note TEXT,
                    reviewed_at TEXT,
                    created_at TEXT NOT NULL
                )
                """,
                "CREATE INDEX IF NOT EXISTS idx_changes_task_field ON changes(task_id, field, id)",
            )
            for stmt in ddl_statements:
                conn.execute(stmt)
            cols = {
                r["name"]
                for r in conn.execute("PRAGMA table_info(changes)").fetchall()
            }
            added_correction_note = False
            if "correction_note" not in cols:
                conn.execute("ALTER TABLE changes ADD COLUMN correction_note TEXT")
                added_correction_note = True
            if "withdraw_note" not in cols:
                conn.execute("ALTER TABLE changes ADD COLUMN withdraw_note TEXT")
            if added_correction_note:
                conn.execute(
                    """
                    UPDATE changes
                    SET correction_note = review_note
                    WHERE review_state = '已修正'
                      AND correction_note IS NULL
                      AND review_note IS NOT NULL
                    """
                )

    # ------------------------------------------------------------------
    # 项目管理
    # ------------------------------------------------------------------
    def create_project(self, name: str) -> int:
        clean_name = _clean_required(name, "项目名称")
        now = _now_iso()
        with self._connect(write=True) as conn:
            try:
                cur = conn.execute(
                    "INSERT INTO projects(name, created_at) VALUES(?, ?)",
                    (clean_name, now),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError(f"项目「{clean_name}」已存在") from exc
            return int(cur.lastrowid)

    def get_or_create_project(self, name: str) -> int:
        clean_name = _clean_required(name, "项目名称")
        with self._connect(write=True) as conn:
            row = conn.execute(
                "SELECT id FROM projects WHERE name = ?", (clean_name,)
            ).fetchone()
            if row is not None:
                return int(row["id"])
            cur = conn.execute(
                "INSERT INTO projects(name, created_at) VALUES(?, ?)",
                (clean_name, _now_iso()),
            )
            return int(cur.lastrowid)

    def list_projects(self) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, name, created_at FROM projects ORDER BY id ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_project(self, project_id: int) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, name, created_at FROM projects WHERE id = ?",
                (project_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    # ------------------------------------------------------------------
    # 任务管理
    # ------------------------------------------------------------------
    def create_task(
        self,
        project_id: int,
        title: str,
        *,
        purpose: str = "",
        plan: str = "",
        next: str = "",
    ) -> int:
        clean_title = _clean_required(title, "任务标题")
        init_purpose = purpose.strip() if isinstance(purpose, str) else ""
        init_plan = plan.strip() if isinstance(plan, str) else ""
        init_next = next.strip() if isinstance(next, str) else ""
        now = _now_iso()
        with self._connect(write=True) as conn:
            proj = conn.execute(
                "SELECT id FROM projects WHERE id = ?", (project_id,)
            ).fetchone()
            if proj is None:
                raise ValueError(f"项目不存在：{project_id}")
            cur = conn.execute(
                """
                INSERT INTO tasks(
                    project_id, title,
                    init_purpose, init_plan, init_next,
                    purpose, plan, next,
                    created_at, updated_at
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project_id,
                    clean_title,
                    init_purpose,
                    init_plan,
                    init_next,
                    init_purpose,
                    init_plan,
                    init_next,
                    now,
                    now,
                ),
            )
            return int(cur.lastrowid)

    def list_tasks(self, project_id: Optional[int] = None) -> list[dict]:
        query = """
            SELECT t.id, t.project_id, p.name AS project_name, t.title,
                   t.purpose, t.plan, t.next, t.created_at, t.updated_at
            FROM tasks t
            JOIN projects p ON p.id = t.project_id
        """
        params: tuple[object, ...] = ()
        if project_id is not None:
            query += " WHERE t.project_id = ?"
            params = (project_id,)
        query += " ORDER BY t.id ASC"
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
            return [dict(r) for r in rows]

    def get_task(self, task_id: int) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT t.id, t.project_id, p.name AS project_name, t.title,
                       t.init_purpose, t.init_plan, t.init_next,
                       t.purpose, t.plan, t.next, t.created_at, t.updated_at
                FROM tasks t
                JOIN projects p ON p.id = t.project_id
                WHERE t.id = ?
                """,
                (task_id,),
            ).fetchone()
            if row is None:
                return None
            task = dict(row)
            sessions = conn.execute(
                """
                SELECT platform, session_key, task_id, label, link, link_note,
                       cursor, bound_at, updated_at
                FROM sessions
                WHERE task_id = ?
                ORDER BY bound_at ASC, platform ASC, session_key ASC
                """,
                (task_id,),
            ).fetchall()
            task["sessions"] = [dict(s) for s in sessions]
            return task

    # ------------------------------------------------------------------
    # 会话关联与游标管理
    # ------------------------------------------------------------------
    def bind_session(
        self,
        task_id: int,
        session: models.SessionRef,
        *,
        rebind: bool = False,
        cursor: Optional[str] = None,
    ) -> None:
        if session.platform not in models.PLATFORMS:
            raise ValueError(f"不支持的平台：{session.platform}")
        session_key = _clean_required(session.key, "会话键")
        label = session.label.strip() if isinstance(session.label, str) else ""
        link = _clean_optional(session.link)
        link_note = _clean_optional(session.link_note)
        init_cursor = _clean_optional(cursor)
        now = _now_iso()

        with self._connect(write=True) as conn:
            task = conn.execute(
                "SELECT id FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if task is None:
                raise ValueError(f"任务不存在：{task_id}")

            existing = conn.execute(
                "SELECT task_id, cursor FROM sessions WHERE platform = ? AND session_key = ?",
                (session.platform, session_key),
            ).fetchone()

            if existing is None:
                conn.execute(
                    """
                    INSERT INTO sessions(
                        platform, session_key, task_id, label, link, link_note,
                        cursor, bound_at, updated_at
                    )
                    VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session.platform,
                        session_key,
                        task_id,
                        label,
                        link,
                        link_note,
                        init_cursor,
                        now,
                        now,
                    ),
                )
            elif int(existing["task_id"]) == task_id:
                conn.execute(
                    """
                    UPDATE sessions
                    SET label = ?, link = ?, link_note = ?,
                        cursor = COALESCE(NULLIF(cursor, ''), ?), updated_at = ?
                    WHERE platform = ? AND session_key = ?
                    """,
                    (label, link, link_note, init_cursor, now, session.platform, session_key),
                )
            else:
                if not rebind:
                    raise ValueError(
                        f"会话 ({session.platform}, {session_key}) 已关联到其他任务（task_id={existing['task_id']}），禁止串记"
                    )
                conn.execute(
                    """
                    UPDATE sessions
                    SET task_id = ?, label = ?, link = ?, link_note = ?,
                        cursor = ?, bound_at = ?, updated_at = ?
                    WHERE platform = ? AND session_key = ?
                    """,
                    (
                        task_id,
                        label,
                        link,
                        link_note,
                        init_cursor,
                        now,
                        now,
                        session.platform,
                        session_key,
                    ),
                )

    def unbind_session(self, platform: str, session_key: str) -> bool:
        with self._connect(write=True) as conn:
            cur = conn.execute(
                "DELETE FROM sessions WHERE platform = ? AND session_key = ?",
                (platform, session_key),
            )
            return cur.rowcount > 0

    def get_session(self, platform: str, session_key: str) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT s.platform, s.session_key, s.task_id, s.label, s.link, s.link_note,
                       s.cursor, s.bound_at, s.updated_at,
                       t.project_id, t.title AS task_title, p.name AS project_name
                FROM sessions s
                JOIN tasks t ON t.id = s.task_id
                JOIN projects p ON p.id = t.project_id
                WHERE s.platform = ? AND s.session_key = ?
                """,
                (platform, session_key),
            ).fetchone()
            return dict(row) if row is not None else None

    def list_sessions(self, task_id: Optional[int] = None) -> list[dict]:
        query = """
            SELECT s.platform, s.session_key, s.task_id, s.label, s.link, s.link_note,
                   s.cursor, s.bound_at, s.updated_at,
                   t.project_id, t.title AS task_title, p.name AS project_name
            FROM sessions s
            JOIN tasks t ON t.id = s.task_id
            JOIN projects p ON p.id = t.project_id
        """
        params: tuple[object, ...] = ()
        if task_id is not None:
            query += " WHERE s.task_id = ?"
            params = (task_id,)
        query += " ORDER BY s.bound_at ASC, s.platform ASC, s.session_key ASC"
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
            return [dict(r) for r in rows]

    def update_cursor(
        self,
        platform: str,
        session_key: str,
        cursor: Optional[str],
        *,
        expected_cursor: object = _UNSET,
        expected_task_id: Optional[int] = None,
    ) -> None:
        with self._connect(write=True) as conn:
            sql = "UPDATE sessions SET cursor = ?, updated_at = ? WHERE platform = ? AND session_key = ?"
            params: list[object] = [cursor, _now_iso(), platform, session_key]
            if expected_task_id is not None:
                sql += " AND task_id = ?"
                params.append(expected_task_id)
            if expected_cursor is not _UNSET:
                sql += " AND cursor IS ?"
                params.append(expected_cursor)
            cur = conn.execute(sql, params)
            if cur.rowcount == 0:
                raise ValueError(
                    f"会话不存在或游标/关联状态已变化：({platform}, {session_key})"
                )

    # ------------------------------------------------------------------
    # 方案演变记录与“先记录、后检查”状态推导
    # ------------------------------------------------------------------
    def record_change(
        self,
        task_id: int,
        change: models.Change,
        *,
        platform: Optional[str] = None,
        session_key: Optional[str] = None,
        source_label: Optional[str] = None,
        source_link: Optional[str] = None,
        source_link_note: Optional[str] = None,
        is_auto: bool = True,
    ) -> int:
        if change.field not in models.FIELDS:
            raise ValueError(f"不支持的字段：{change.field}")
        after_text = _clean_required(change.after, "变更后内容")
        before_text = _clean_optional(change.before)
        reason = _clean_optional(change.reason)
        quote = change.quote.strip() if isinstance(change.quote, str) else ""
        turn_id = _clean_optional(change.turn_id)
        plat = _clean_optional(platform)
        skey = _clean_optional(session_key)
        s_label = _clean_optional(source_label)
        s_link = _clean_optional(source_link)
        s_note = _clean_optional(source_link_note)

        if plat is not None and plat not in models.PLATFORMS:
            raise ValueError(f"不支持的平台：{plat}")

        review_state = "未经检查" if is_auto else "已确认"
        now = _now_iso()

        with self._connect(write=True) as conn:
            task = conn.execute(
                "SELECT id FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if task is None:
                raise ValueError(f"任务不存在：{task_id}")

            if is_auto:
                if plat is None or skey is None:
                    raise ValueError("自动记录必须提供已关联的来源平台与会话键")
                sess = conn.execute(
                    "SELECT task_id, label, link, link_note FROM sessions WHERE platform = ? AND session_key = ?",
                    (plat, skey),
                ).fetchone()
                if sess is None:
                    raise ValueError(
                        f"会话 ({plat}, {skey}) 尚未关联到任何任务，禁止自动收录"
                    )
                if int(sess["task_id"]) != task_id:
                    raise ValueError(
                        f"会话 ({plat}, {skey}) 归属于其他任务，禁止写入当前任务"
                    )
                if s_label is None:
                    s_label = _clean_optional(sess["label"])
                if s_link is None:
                    s_link = _clean_optional(sess["link"])
                if s_note is None:
                    s_note = _clean_optional(sess["link_note"])
            elif plat is not None and skey is not None:
                sess = conn.execute(
                    "SELECT task_id, label, link, link_note FROM sessions WHERE platform = ? AND session_key = ?",
                    (plat, skey),
                ).fetchone()
                if sess is not None:
                    if int(sess["task_id"]) != task_id:
                        raise ValueError(
                            f"会话 ({plat}, {skey}) 归属于其他任务，禁止写入当前任务"
                        )
                    if s_label is None:
                        s_label = _clean_optional(sess["label"])
                    if s_link is None:
                        s_link = _clean_optional(sess["link"])
                    if s_note is None:
                        s_note = _clean_optional(sess["link_note"])

            cur = conn.execute(
                """
                INSERT INTO changes(
                    task_id, field, before_text, after_text, reason, quote,
                    platform, session_key, turn_id,
                    source_label, source_link, source_link_note,
                    is_auto, review_state, created_at
                )
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    change.field,
                    before_text,
                    after_text,
                    reason,
                    quote,
                    plat,
                    skey,
                    turn_id,
                    s_label,
                    s_link,
                    s_note,
                    1 if is_auto else 0,
                    review_state,
                    now,
                ),
            )
            change_id = int(cur.lastrowid)
            self._recompute_field(conn, task_id, change.field, now)
            return change_id

    def apply_changes(
        self,
        task_id: int,
        changes: list[models.Change],
        *,
        platform: Optional[str] = None,
        session_key: Optional[str] = None,
        source_label: Optional[str] = None,
        source_link: Optional[str] = None,
        source_link_note: Optional[str] = None,
        is_auto: bool = True,
    ) -> list[int]:
        ids: list[int] = []
        for ch in changes:
            ids.append(
                self.record_change(
                    task_id,
                    ch,
                    platform=platform,
                    session_key=session_key,
                    source_label=source_label,
                    source_link=source_link,
                    source_link_note=source_link_note,
                    is_auto=is_auto,
                )
            )
        return ids

    def apply_auto_changes_and_cursor(
        self,
        task_id: int,
        changes: list[models.Change],
        *,
        platform: str,
        session_key: str,
        source_label: Optional[str] = None,
        source_link: Optional[str] = None,
        source_link_note: Optional[str] = None,
        new_cursor: Optional[str] = None,
        expected_cursor: object = _UNSET,
    ) -> list[int]:
        """在同一写事务内原子写入自动整理的变化并推进会话游标。"""
        items = [
            {
                "change": ch,
                "platform": platform,
                "session_key": session_key,
                "source_label": source_label,
                "source_link": source_link,
                "source_link_note": source_link_note,
            }
            for ch in changes
        ]
        cursor_updates = [
            {
                "platform": platform,
                "session_key": session_key,
                "expected_cursor": expected_cursor,
                "new_cursor": new_cursor,
            }
        ]
        return self.apply_task_auto_changes_and_cursors(
            task_id, items, cursor_updates=cursor_updates
        )

    def apply_task_auto_changes_and_cursors(
        self,
        task_id: int,
        items: list[dict],
        *,
        cursor_updates: list[dict],
    ) -> list[int]:
        """在同一写事务内按序写入任务的多条跨平台自动记录，并校验游标 CAS 后推进游标。"""
        now = _now_iso()
        with self._connect(write=True) as conn:
            task = conn.execute(
                "SELECT id, purpose, plan, next FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if task is None:
                raise ValueError(f"任务不存在：{task_id}")

            session_cache: dict[tuple[str, str], sqlite3.Row] = {}
            for upd in cursor_updates:
                plat = _clean_required(upd["platform"], "来源平台")
                skey = _clean_required(upd["session_key"], "会话键")
                if plat not in models.PLATFORMS:
                    raise ValueError(f"不支持的平台：{plat}")
                sess = conn.execute(
                    "SELECT task_id, label, link, link_note, cursor FROM sessions WHERE platform = ? AND session_key = ?",
                    (plat, skey),
                ).fetchone()
                if sess is None:
                    raise ValueError(
                        f"会话 ({plat}, {skey}) 尚未关联到任何任务，禁止自动收录"
                    )
                if int(sess["task_id"]) != task_id:
                    raise ValueError(
                        f"会话 ({plat}, {skey}) 归属于其他任务，禁止写入当前任务"
                    )
                exp = upd.get("expected_cursor", _UNSET)
                if exp is not _UNSET and sess["cursor"] != exp:
                    raise ValueError(
                        f"会话 ({plat}, {skey}) 游标已变化，取消重复写入"
                    )
                session_cache[(plat, skey)] = sess

            current_fields = {
                "purpose": task["purpose"] or "",
                "plan": task["plan"] or "",
                "next": task["next"] or "",
            }
            ids: list[int] = []
            touched_fields: set[str] = set()

            for item in items:
                ch: models.Change = item["change"]
                plat = _clean_required(item["platform"], "来源平台")
                skey = _clean_required(item["session_key"], "会话键")
                if ch.field not in models.FIELDS:
                    raise ValueError(f"不支持的字段：{ch.field}")
                sess = session_cache.get((plat, skey))
                if sess is None:
                    sess = conn.execute(
                        "SELECT task_id, label, link, link_note, cursor FROM sessions WHERE platform = ? AND session_key = ?",
                        (plat, skey),
                    ).fetchone()
                    if sess is None or int(sess["task_id"]) != task_id:
                        raise ValueError(f"会话 ({plat}, {skey}) 未关联到任务 {task_id}")
                    session_cache[(plat, skey)] = sess

                s_label = _clean_optional(item.get("source_label")) or _clean_optional(sess["label"])
                s_link = _clean_optional(item.get("source_link")) or _clean_optional(sess["link"])
                s_note = _clean_optional(item.get("source_link_note")) or _clean_optional(sess["link_note"])

                after_text = _clean_required(ch.after, "变更后内容")
                before_text = current_fields.get(ch.field) or _clean_optional(ch.before)
                reason = _clean_optional(ch.reason)
                quote = ch.quote.strip() if isinstance(ch.quote, str) else ""
                turn_id = _clean_optional(ch.turn_id)

                cur = conn.execute(
                    """
                    INSERT INTO changes(
                        task_id, field, before_text, after_text, reason, quote,
                        platform, session_key, turn_id,
                        source_label, source_link, source_link_note,
                        is_auto, review_state, created_at
                    )
                    VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, '未经检查', ?)
                    """,
                    (
                        task_id,
                        ch.field,
                        before_text,
                        after_text,
                        reason,
                        quote,
                        plat,
                        skey,
                        turn_id,
                        s_label,
                        s_link,
                        s_note,
                        now,
                    ),
                )
                ids.append(int(cur.lastrowid))
                current_fields[ch.field] = after_text
                touched_fields.add(ch.field)

            for field in touched_fields:
                self._recompute_field(conn, task_id, field, now)

            for upd in cursor_updates:
                new_cur = upd.get("new_cursor")
                if isinstance(new_cur, str) and new_cur != "":
                    exp = upd.get("expected_cursor", _UNSET)
                    sql = "UPDATE sessions SET cursor = ?, updated_at = ? WHERE platform = ? AND session_key = ? AND task_id = ?"
                    params: list[object] = [new_cur, now, upd["platform"], upd["session_key"], task_id]
                    if exp is not _UNSET:
                        sql += " AND cursor IS ?"
                        params.append(exp)
                    res = conn.execute(sql, params)
                    if res.rowcount != 1:
                        raise ValueError(
                            f"推进游标并发冲突：({upd['platform']}, {upd['session_key']})"
                        )
            return ids

    def record_manual_change(
        self,
        task_id: int,
        field: str,
        after: str,
        reason: Optional[str] = None,
        *,
        before: Optional[str] = None,
        quote: str = "",
    ) -> int:
        if field not in models.FIELDS:
            raise ValueError(f"不支持的字段：{field}")
        if before is None:
            task = self.get_task(task_id)
            if task is None:
                raise ValueError(f"任务不存在：{task_id}")
            before = task[field] or None
        ch = models.Change(
            field=field,
            before=before,
            after=after,
            reason=reason,
            quote=quote,
            turn_id="",
        )
        return self.record_change(task_id, ch, is_auto=False)

    def confirm_change(
        self, change_id: int, note: Optional[str] = None
    ) -> dict:
        now = _now_iso()
        clean_note = _clean_optional(note)
        with self._connect(write=True) as conn:
            row = conn.execute(
                "SELECT * FROM changes WHERE id = ?", (change_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"记录不存在：{change_id}")
            state = row["review_state"]
            if state == "已撤回":
                raise ValueError("已撤回的记录不能再确认")
            if state == "已修正":
                raise ValueError("已修正的记录无需再确认，且不得覆盖修正结果")
            if state == "已确认":
                if clean_note is not None:
                    conn.execute(
                        "UPDATE changes SET review_note = ?, reviewed_at = ? WHERE id = ? AND review_state = '已确认'",
                        (clean_note, now, change_id),
                    )
                    row = conn.execute(
                        "SELECT * FROM changes WHERE id = ?", (change_id,)
                    ).fetchone()
                return self._row_to_change_dict(row)

            cur = conn.execute(
                """
                UPDATE changes
                SET review_state = '已确认',
                    review_note = COALESCE(?, review_note),
                    reviewed_at = ?
                WHERE id = ? AND review_state = '未经检查'
                """,
                (clean_note, now, change_id),
            )
            if cur.rowcount != 1:
                raise ValueError("记录状态已变化，无法确认")
            self._recompute_field(conn, int(row["task_id"]), row["field"], now)
            updated = conn.execute(
                "SELECT * FROM changes WHERE id = ?", (change_id,)
            ).fetchone()
            return self._row_to_change_dict(updated)

    def correct_change(
        self,
        change_id: int,
        new_value: str,
        note: Optional[str] = None,
    ) -> dict:
        clean_val = _clean_required(new_value, "修正后的内容")
        clean_note = _clean_optional(note)
        now = _now_iso()
        with self._connect(write=True) as conn:
            row = conn.execute(
                "SELECT task_id, field, review_state FROM changes WHERE id = ?", (change_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"记录不存在：{change_id}")
            if row["review_state"] == "已撤回":
                raise ValueError("已撤回的记录不能修正")
            cur = conn.execute(
                """
                UPDATE changes
                SET review_state = '已修正',
                    corrected_after = ?,
                    correction_note = ?,
                    review_note = ?,
                    reviewed_at = ?
                WHERE id = ? AND review_state != '已撤回'
                """,
                (clean_val, clean_note, clean_note, now, change_id),
            )
            if cur.rowcount != 1:
                raise ValueError("记录状态已变化，无法修正")
            self._recompute_field(conn, int(row["task_id"]), row["field"], now)
            updated = conn.execute(
                "SELECT * FROM changes WHERE id = ?", (change_id,)
            ).fetchone()
            return self._row_to_change_dict(updated)

    def withdraw_change(
        self, change_id: int, note: Optional[str] = None
    ) -> dict:
        clean_note = _clean_optional(note)
        now = _now_iso()
        with self._connect(write=True) as conn:
            row = conn.execute(
                "SELECT task_id, field FROM changes WHERE id = ?", (change_id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"记录不存在：{change_id}")
            conn.execute(
                """
                UPDATE changes
                SET review_state = '已撤回',
                    withdraw_note = COALESCE(?, withdraw_note),
                    review_note = COALESCE(?, review_note),
                    reviewed_at = ?
                WHERE id = ?
                """,
                (clean_note, clean_note, now, change_id),
            )
            self._recompute_field(conn, int(row["task_id"]), row["field"], now)
            updated = conn.execute(
                "SELECT * FROM changes WHERE id = ?", (change_id,)
            ).fetchone()
            return self._row_to_change_dict(updated)

    def get_change(self, change_id: int) -> Optional[dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM changes WHERE id = ?", (change_id,)
            ).fetchone()
            return self._row_to_change_dict(row) if row is not None else None

    def list_changes(
        self, task_id: int, *, field: Optional[str] = None
    ) -> list[dict]:
        query = "SELECT * FROM changes WHERE task_id = ?"
        params: list[object] = [task_id]
        if field is not None:
            if field not in models.FIELDS:
                raise ValueError(f"不支持的字段：{field}")
            query += " AND field = ?"
            params.append(field)
        query += " ORDER BY id ASC"
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
            return [self._row_to_change_dict(r) for r in rows]

    def handoff_fields(self, task_id: int) -> tuple[str, str, list[tuple]]:
        """Read only the exportable values and their provenance in one snapshot."""
        with self._connect() as conn:
            conn.execute("BEGIN")
            task = conn.execute(
                """SELECT p.name, t.title, t.purpose, t.plan, t.next
                   FROM tasks t JOIN projects p ON p.id = t.project_id WHERE t.id = ?""",
                (task_id,),
            ).fetchone()
            if task is None:
                raise ValueError("任务已不存在")
            fields = []
            for field in models.FIELDS:
                latest = conn.execute(
                    """SELECT id, platform, is_auto, review_state FROM changes
                       WHERE task_id = ? AND field = ? AND review_state != '已撤回'
                       ORDER BY id DESC LIMIT 1""", (task_id, field),
                ).fetchone()
                state, source = "手动填写", "初始值"
                if latest:
                    state = latest["review_state"]
                    origin = models.PLATFORM_NAMES.get(latest["platform"], "来源未记录")
                    if not latest["is_auto"]:
                        origin = "手动记录"
                    source = f"{origin} #{latest['id']}"
                fields.append((models.FIELD_NAMES[field], task[field], state, source))
            return task["name"], task["title"], fields

    def _recompute_field(
        self,
        conn: sqlite3.Connection,
        task_id: int,
        field: str,
        now: str,
    ) -> str:
        if field not in models.FIELDS:
            raise ValueError(f"不支持的字段：{field}")
        latest = conn.execute(
            """
            SELECT after_text, review_state, corrected_after
            FROM changes
            WHERE task_id = ? AND field = ? AND review_state != '已撤回'
            ORDER BY id DESC
            LIMIT 1
            """,
            (task_id, field),
        ).fetchone()

        if latest is not None:
            if latest["review_state"] == "已修正" and latest["corrected_after"] is not None:
                value = latest["corrected_after"]
            else:
                value = latest["after_text"]
        else:
            init_col = f"init_{field}"
            row = conn.execute(
                f"SELECT {init_col} FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            value = row[init_col] if row is not None else ""

        conn.execute(
            f"UPDATE tasks SET {field} = ?, updated_at = ? WHERE id = ?",
            (value, now, task_id),
        )
        return value

    @staticmethod
    def _row_to_change_dict(row: sqlite3.Row) -> dict:
        data = dict(row)
        data["is_auto"] = bool(data["is_auto"])
        if data["review_state"] == "已修正" and data["corrected_after"] is not None:
            data["effective_after"] = data["corrected_after"]
        else:
            data["effective_after"] = data["after_text"]
        return data


from plannote.fusion import FusionMixin


class Store(FusionMixin, BaseStore):
    def __init__(self, db_path=None):
        from plannote.deployment import bootstrap
        bootstrap()
        super().__init__(db_path)
        if not __import__('os').environ.get('CROSS_PLAN_NOTE_DATA'):
            self.import_legacy()
