"""Python 单体的业务持久化层（SQLite）。

和 ``state.py`` 共用 ``storage_root/ai-state.sqlite3``：

* ``state.py`` 负责建库任务、切片与向量检索所需的 AI 状态；
* 本模块负责用户、会话、消息、反馈、题库、评测、实验与审计。

两份表结构写在同一个 SQLite 文件里，部署时只需要一个 Python 进程。
"""

from __future__ import annotations

import csv
import io
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable

from ..config import get_settings
from ..security import hash_password
from . import state

_lock = threading.RLock()
_connection: sqlite3.Connection | None = None
_connection_path: Path | None = None

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    username       TEXT NOT NULL UNIQUE,
    password_hash       TEXT NOT NULL,
    display_name   TEXT NOT NULL DEFAULT '',
    role           TEXT NOT NULL DEFAULT 'USER',
    deleted        INTEGER NOT NULL DEFAULT 0,
    created_at     INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS document_ids (
    id INTEGER PRIMARY KEY AUTOINCREMENT
);

CREATE TABLE IF NOT EXISTS document_meta (
    user_id        INTEGER NOT NULL,
    doc_id         TEXT NOT NULL,
    filename       TEXT NOT NULL DEFAULT '',
    sha256         TEXT NOT NULL DEFAULT '',
    title          TEXT NOT NULL DEFAULT '',
    tags           TEXT NOT NULL DEFAULT '',
    version        TEXT NOT NULL DEFAULT 'v1',
    char_count     INTEGER NOT NULL DEFAULT 0,
    verified       INTEGER NOT NULL DEFAULT 1,
    error_msg      TEXT NOT NULL DEFAULT '',
    storage_key    TEXT NOT NULL DEFAULT '',
    deleted        INTEGER NOT NULL DEFAULT 0,
    created_at     INTEGER NOT NULL,
    updated_at     INTEGER NOT NULL,
    PRIMARY KEY (user_id, doc_id)
);
CREATE INDEX IF NOT EXISTS ix_document_meta_user ON document_meta (user_id, deleted, updated_at);

CREATE TABLE IF NOT EXISTS conversations (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    title       TEXT NOT NULL DEFAULT '新会话',
    deleted     INTEGER NOT NULL DEFAULT 0,
    created_at  INTEGER NOT NULL,
    updated_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_conversations_user ON conversations (user_id, deleted, updated_at);

CREATE TABLE IF NOT EXISTS messages (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id  INTEGER NOT NULL,
    user_id          INTEGER NOT NULL,
    role             TEXT NOT NULL,
    content          TEXT NOT NULL DEFAULT '',
    mode             TEXT,
    top_k            INTEGER,
    citations_json   TEXT,
    trace_json       TEXT,
    usage_json       TEXT,
    elapsed_ms       INTEGER,
    degraded         INTEGER NOT NULL DEFAULT 0,
    suggestions_json TEXT,
    feedback         TEXT,
    error            TEXT,
    deleted          INTEGER NOT NULL DEFAULT 0,
    created_at       INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_messages_conversation ON messages (conversation_id, deleted, created_at);

CREATE TABLE IF NOT EXISTS feedback (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    message_id  INTEGER NOT NULL,
    rating      TEXT NOT NULL,
    tags_json   TEXT,
    comment     TEXT,
    created_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_feedback_user ON feedback (user_id, created_at);

CREATE TABLE IF NOT EXISTS eval_questions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    code        TEXT NOT NULL,
    type        TEXT NOT NULL DEFAULT 'single',
    question    TEXT NOT NULL,
    keywords    TEXT NOT NULL DEFAULT '',
    evidence    TEXT NOT NULL DEFAULT '',
    enabled     INTEGER NOT NULL DEFAULT 1,
    source      TEXT NOT NULL DEFAULT 'manual',
    created_at  INTEGER NOT NULL,
    updated_at  INTEGER NOT NULL,
    UNIQUE (user_id, code)
);

CREATE TABLE IF NOT EXISTS eval_runs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER NOT NULL,
    mode            TEXT NOT NULL,
    top_k           INTEGER NOT NULL,
    question_count  INTEGER NOT NULL DEFAULT 0,
    status          TEXT NOT NULL DEFAULT 'PENDING',
    progress        INTEGER NOT NULL DEFAULT 0,
    cases_json      TEXT,
    stats_json      TEXT,
    error           TEXT,
    created_at      INTEGER NOT NULL,
    finished_at     INTEGER
);
CREATE INDEX IF NOT EXISTS ix_eval_runs_user ON eval_runs (user_id, created_at);

CREATE TABLE IF NOT EXISTS eval_candidates (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    question    TEXT NOT NULL,
    source      TEXT NOT NULL DEFAULT 'feedback',
    status      TEXT NOT NULL DEFAULT 'pending',
    keywords    TEXT,
    created_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_eval_candidates_user ON eval_candidates (user_id, status, created_at);

CREATE TABLE IF NOT EXISTS experiments (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER NOT NULL,
    name            TEXT NOT NULL,
    axes_json       TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'PENDING',
    progress        INTEGER NOT NULL DEFAULT 0,
    total_groups    INTEGER NOT NULL DEFAULT 0,
    finished_groups INTEGER NOT NULL DEFAULT 0,
    error           TEXT,
    created_at      INTEGER NOT NULL,
    finished_at     INTEGER
);
CREATE INDEX IF NOT EXISTS ix_experiments_user ON experiments (user_id, created_at);

CREATE TABLE IF NOT EXISTS experiment_runs (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    experiment_id  INTEGER NOT NULL,
    user_id        INTEGER NOT NULL,
    params_json    TEXT NOT NULL,
    metrics_json   TEXT NOT NULL,
    elapsed_ms     INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS ix_experiment_runs_exp ON experiment_runs (experiment_id);

CREATE TABLE IF NOT EXISTS audit_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER,
    action      TEXT NOT NULL,
    target      TEXT,
    detail_json TEXT,
    created_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_audit_logs_created ON audit_logs (created_at);
"""


def _now() -> int:
    return int(time.time())


def _connect() -> sqlite3.Connection:
    global _connection, _connection_path
    target = state.database_path()
    with _lock:
        if _connection is not None and _connection_path == target:
            return _connection
        if _connection is not None:
            _connection.close()
        connection = sqlite3.connect(str(target), check_same_thread=False)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA journal_mode=WAL")
        except sqlite3.Error:
            pass
        connection.executescript(_SCHEMA)
        connection.commit()
        _connection = connection
        _connection_path = target
        return connection


def connection() -> sqlite3.Connection:
    """供同进程的其他服务复用同一连接。"""
    return _connect()


def close() -> None:
    global _connection, _connection_path
    with _lock:
        if _connection is not None:
            _connection.close()
        _connection = None
        _connection_path = None


def initialize() -> None:
    connection = _connect()
    settings = get_settings()
    with _lock:
        for username, password, display_name, role in (
            (
                settings.bootstrap_admin_username,
                settings.bootstrap_admin_password,
                settings.bootstrap_admin_display_name,
                "ADMIN",
            ),
            (
                settings.bootstrap_user_username,
                settings.bootstrap_user_password,
                settings.bootstrap_user_display_name,
                "USER",
            ),
        ):
            if not username or not password:
                continue
            row = connection.execute(
                "SELECT id FROM users WHERE username = ?", (username,)
            ).fetchone()
            if row is None:
                cursor = connection.execute(
                    "INSERT INTO users (username, password_hash, display_name, role, deleted, created_at) "
                    "VALUES (?, ?, ?, ?, 0, ?)",
                    (username, hash_password(password), display_name, role, _now()),
                )
                seed_questions_for_user(int(cursor.lastrowid))
            else:
                seed_questions_for_user(int(row["id"]))
        connection.execute(
            "UPDATE eval_runs SET status = 'FAILED', finished_at = ? "
            "WHERE status IN ('PENDING', 'RUNNING')",
            (_now(),),
        )
        connection.execute(
            "UPDATE experiments SET status = 'FAILED', finished_at = ? "
            "WHERE status IN ('PENDING', 'RUNNING')",
            (_now(),),
        )
        connection.commit()


# ------------------------------------------------------------------ users


def _user_view(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "username": row["username"],
        "displayName": row["display_name"] or row["username"],
        "role": row["role"],
        "deleted": bool(row["deleted"]),
        "createdAt": int(row["created_at"]),
    }


def get_user_by_username(username: str) -> sqlite3.Row | None:
    connection = _connect()
    with _lock:
        return connection.execute(
            "SELECT * FROM users WHERE username = ?", (username,)
        ).fetchone()


def get_user(user_id: int) -> dict[str, Any] | None:
    connection = _connect()
    with _lock:
        row = connection.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return _user_view(row) if row is not None else None


def create_user(username: str, password: str, display_name: str, role: str = "USER") -> dict[str, Any]:
    connection = _connect()
    with _lock:
        cursor = connection.execute(
            "INSERT INTO users (username, password_hash, display_name, role, deleted, created_at) "
            "VALUES (?, ?, ?, ?, 0, ?)",
            (username, hash_password(password), display_name, role, _now()),
        )
        connection.commit()
        user_id = int(cursor.lastrowid)
        seed_questions_for_user(user_id)
        row = connection.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return _user_view(row)


def update_user(user_id: int, display_name: str | None = None, role: str | None = None) -> dict[str, Any]:
    connection = _connect()
    with _lock:
        if display_name is not None:
            connection.execute(
                "UPDATE users SET display_name = ? WHERE id = ?", (display_name, user_id)
            )
        if role is not None:
            connection.execute("UPDATE users SET role = ? WHERE id = ?", (role, user_id))
        connection.commit()
        row = connection.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return _user_view(row)


def update_user_password(user_id: int, new_password: str) -> None:
    connection = _connect()
    with _lock:
        connection.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?",
            (hash_password(new_password), user_id),
        )
        connection.commit()


def delete_user(user_id: int) -> None:
    connection = _connect()
    with _lock:
        connection.execute("UPDATE users SET deleted = 1 WHERE id = ?", (user_id,))
        connection.commit()


def list_users(page: int, size: int, keyword: str | None, include_deleted: bool) -> dict[str, Any]:
    connection = _connect()
    where = ["1 = 1"]
    params: list[Any] = []
    if not include_deleted:
        where.append("deleted = 0")
    if keyword:
        where.append("(username LIKE ? OR display_name LIKE ?)")
        like = f"%{keyword}%"
        params.extend([like, like])
    clause = " AND ".join(where)
    with _lock:
        total = connection.execute(
            f"SELECT COUNT(*) AS n FROM users WHERE {clause}", params
        ).fetchone()["n"]
        rows = connection.execute(
            f"SELECT * FROM users WHERE {clause} ORDER BY id DESC LIMIT ? OFFSET ?",
            [*params, size, (page - 1) * size],
        ).fetchall()
    return {
        "items": [_user_view(row) for row in rows],
        "total": int(total),
        "page": page,
        "size": size,
    }


# ------------------------------------------------------------ conversations


def _conversation_view(row: sqlite3.Row, message_count: int = 0) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "title": row["title"],
        "createdAt": int(row["created_at"]),
        "updatedAt": int(row["updated_at"]),
        "messageCount": int(message_count),
    }


def create_conversation(user_id: int, title: str) -> dict[str, Any]:
    connection = _connect()
    now = _now()
    with _lock:
        cursor = connection.execute(
            "INSERT INTO conversations (user_id, title, deleted, created_at, updated_at) "
            "VALUES (?, ?, 0, ?, ?)",
            (user_id, title.strip() or "新会话", now, now + 1),
        )
        connection.commit()
        row = connection.execute(
            "SELECT * FROM conversations WHERE id = ?", (cursor.lastrowid,)
        ).fetchone()
    return _conversation_view(row, 0)


def list_conversations(user_id: int) -> list[dict[str, Any]]:
    connection = _connect()
    with _lock:
        rows = connection.execute(
            "SELECT c.*, "
            "(SELECT COUNT(*) FROM messages m WHERE m.conversation_id = c.id AND m.deleted = 0) AS message_count "
            "FROM conversations c WHERE c.user_id = ? AND c.deleted = 0 "
            "ORDER BY c.updated_at DESC, c.id DESC",
            (user_id,),
        ).fetchall()
    return [_conversation_view(row, row["message_count"]) for row in rows]


def get_conversation(user_id: int, conversation_id: int) -> sqlite3.Row | None:
    connection = _connect()
    with _lock:
        return connection.execute(
            "SELECT * FROM conversations WHERE id = ? AND user_id = ? AND deleted = 0",
            (conversation_id, user_id),
        ).fetchone()


def touch_conversation(conversation_id: int, updated_at: int | None = None) -> None:
    connection = _connect()
    with _lock:
        connection.execute(
            "UPDATE conversations SET updated_at = ? WHERE id = ?",
            (updated_at or _now(), conversation_id),
        )
        connection.commit()


def retitle_conversation(conversation_id: int, title: str) -> None:
    connection = _connect()
    with _lock:
        connection.execute(
            "UPDATE conversations SET title = ? WHERE id = ? AND title = '新会话'",
            (title[:255], conversation_id),
        )
        connection.commit()


def delete_conversation(user_id: int, conversation_id: int) -> None:
    connection = _connect()
    with _lock:
        connection.execute(
            "UPDATE messages SET deleted = 1 WHERE conversation_id = ? AND user_id = ?",
            (conversation_id, user_id),
        )
        connection.execute(
            "UPDATE conversations SET deleted = 1 WHERE id = ? AND user_id = ?",
            (conversation_id, user_id),
        )
        connection.commit()


# ---------------------------------------------------------------- messages


def _message_view(row: sqlite3.Row) -> dict[str, Any]:
    def _read_json(value: str | None, default: Any) -> Any:
        if not value:
            return default
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return default

    return {
        "id": str(row["id"]),
        "conversationId": str(row["conversation_id"]),
        "role": row["role"],
        "content": row["content"],
        "createdAt": int(row["created_at"]),
        "citations": _read_json(row["citations_json"], []),
        "trace": _read_json(row["trace_json"], None),
        "usage": _read_json(row["usage_json"], None),
        "elapsedMs": int(row["elapsed_ms"]) if row["elapsed_ms"] is not None else None,
        "degraded": bool(row["degraded"]),
        "suggestions": _read_json(row["suggestions_json"], []),
        "feedback": row["feedback"],
        "error": row["error"],
    }


def add_message(
    user_id: int,
    conversation_id: int,
    role: str,
    content: str,
    *,
    mode: str | None = None,
    top_k: int | None = None,
    created_at: int | None = None,
) -> dict[str, Any]:
    connection = _connect()
    now = created_at or _now()
    with _lock:
        cursor = connection.execute(
            "INSERT INTO messages (conversation_id, user_id, role, content, mode, top_k, deleted, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 0, ?)",
            (conversation_id, user_id, role, content, mode, top_k, now),
        )
        connection.execute(
            "UPDATE conversations SET updated_at = ? WHERE id = ?",
            (now, conversation_id),
        )
        connection.commit()
        row = connection.execute(
            "SELECT * FROM messages WHERE id = ?", (cursor.lastrowid,)
        ).fetchone()
    return _message_view(row)


def update_message(message_id: int, **fields: Any) -> None:
    allowed = {
        "content",
        "citations_json",
        "trace_json",
        "usage_json",
        "elapsed_ms",
        "degraded",
        "suggestions_json",
        "feedback",
        "error",
    }
    updates = {name: value for name, value in fields.items() if name in allowed}
    if not updates:
        return
    assignments = ", ".join(f"{name} = ?" for name in updates)
    connection = _connect()
    with _lock:
        connection.execute(
            f"UPDATE messages SET {assignments} WHERE id = ?",
            [*updates.values(), message_id],
        )
        connection.commit()


def list_messages(
    user_id: int,
    conversation_id: int,
    limit: int = 50,
    before: int | None = None,
) -> list[dict[str, Any]]:
    connection = _connect()
    params: list[Any] = [conversation_id, user_id]
    clause = "conversation_id = ? AND user_id = ? AND deleted = 0"
    if before is not None:
        clause += " AND created_at < ?"
        params.append(before)
    with _lock:
        rows = connection.execute(
            f"SELECT * FROM messages WHERE {clause} ORDER BY created_at ASC, id ASC LIMIT ?",
            [*params, limit],
        ).fetchall()
    return [_message_view(row) for row in rows]


def clear_messages(user_id: int, conversation_id: int) -> None:
    connection = _connect()
    with _lock:
        connection.execute(
            "UPDATE messages SET deleted = 1 WHERE conversation_id = ? AND user_id = ?",
            (conversation_id, user_id),
        )
        connection.execute(
            "UPDATE conversations SET updated_at = ? WHERE id = ?",
            (_now(), conversation_id),
        )
        connection.commit()


def get_message(user_id: int, message_id: int) -> dict[str, Any] | None:
    connection = _connect()
    with _lock:
        row = connection.execute(
            "SELECT * FROM messages WHERE id = ? AND user_id = ? AND deleted = 0",
            (message_id, user_id),
        ).fetchone()
    return _message_view(row) if row is not None else None


def message_context(user_id: int, message_id: int) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """消息 + 它之前最近一条用户问题，用于反馈生成候选。"""
    connection = _connect()
    with _lock:
        row = connection.execute(
            "SELECT * FROM messages WHERE id = ? AND user_id = ? AND deleted = 0",
            (message_id, user_id),
        ).fetchone()
        if row is None:
            return None, None
        question = connection.execute(
            "SELECT * FROM messages WHERE conversation_id = ? AND user_id = ? AND deleted = 0 "
            "AND role = 'user' AND id < ? ORDER BY id DESC LIMIT 1",
            (row["conversation_id"], user_id, message_id),
        ).fetchone()
    return _message_view(row), (_message_view(question) if question is not None else None)


# ---------------------------------------------------------------- feedback


def add_feedback(user_id: int, message_id: int, rating: str, tags: list[str], comment: str) -> None:
    connection = _connect()
    with _lock:
        connection.execute(
            "INSERT INTO feedback (user_id, message_id, rating, tags_json, comment, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (user_id, message_id, rating, json.dumps(tags, ensure_ascii=False), comment, _now()),
        )
        connection.execute(
            "UPDATE messages SET feedback = ? WHERE id = ? AND user_id = ?",
            (rating, message_id, user_id),
        )
        connection.commit()


def feedback_summary(user_id: int) -> dict[str, int]:
    connection = _connect()
    with _lock:
        row = connection.execute(
            "SELECT COUNT(*) AS total, "
            "SUM(CASE WHEN rating = 'up' THEN 1 ELSE 0 END) AS up, "
            "SUM(CASE WHEN rating = 'down' THEN 1 ELSE 0 END) AS down "
            "FROM feedback WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        pending = connection.execute(
            "SELECT COUNT(*) AS n FROM eval_candidates WHERE user_id = ? AND status = 'pending'",
            (user_id,),
        ).fetchone()["n"]
    return {
        "total": int(row["total"] or 0),
        "up": int(row["up"] or 0),
        "down": int(row["down"] or 0),
        "candidates": int(pending),
    }


def add_candidate(user_id: int, question: str, source: str = "feedback") -> int:
    connection = _connect()
    with _lock:
        cursor = connection.execute(
            "INSERT INTO eval_candidates (user_id, question, source, status, keywords, created_at) "
            "VALUES (?, ?, ?, 'pending', NULL, ?)",
            (user_id, question, source, _now()),
        )
        connection.commit()
        return int(cursor.lastrowid)


def _candidate_view(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "question": row["question"],
        "source": row["source"],
        "status": row["status"],
        "createdAt": int(row["created_at"]),
        "keywords": row["keywords"],
    }


def list_candidates(user_id: int) -> list[dict[str, Any]]:
    connection = _connect()
    with _lock:
        rows = connection.execute(
            "SELECT * FROM eval_candidates WHERE user_id = ? ORDER BY id DESC",
            (user_id,),
        ).fetchall()
    return [_candidate_view(row) for row in rows]


def decide_candidate(user_id: int, candidate_id: int, status: str, keywords: str | None) -> None:
    connection = _connect()
    with _lock:
        connection.execute(
            "UPDATE eval_candidates SET status = ?, keywords = ? WHERE id = ? AND user_id = ?",
            (status, keywords, candidate_id, user_id),
        )
        connection.commit()


def candidate_csv(user_id: int) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["question", "keywords"])
    connection = _connect()
    with _lock:
        rows = connection.execute(
            "SELECT question, keywords FROM eval_candidates "
            "WHERE user_id = ? AND status = 'accepted' ORDER BY id",
            (user_id,),
        ).fetchall()
    for row in rows:
        writer.writerow([row["question"], row["keywords"] or ""])
    return "\ufeff" + buffer.getvalue()


# ----------------------------------------------------------------- questions


def _repo_assets_dir() -> Path | None:
    current = Path(__file__).resolve()
    for parent in current.parents:
        candidate = parent / "assets" / "eval" / "questions.csv"
        if candidate.is_file():
            return candidate.parent
    return None


_TYPE_MAP = {
    "单文档": "single",
    "跨文档": "cross",
    "库外": "out",
    "single": "single",
    "cross": "cross",
    "out": "out",
}


def _seed_question_rows() -> list[dict[str, str]]:
    assets = _repo_assets_dir()
    if assets is None:
        return []
    questions_path = assets / "questions.csv"
    keywords_path = assets / "keywords.csv"
    keywords: dict[str, str] = {}
    if keywords_path.is_file():
        with keywords_path.open("r", encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                code = (row.get("题号") or "").strip()
                if code:
                    keywords[code] = (row.get("判分关键词") or "").strip()
    rows: list[dict[str, str]] = []
    if not questions_path.is_file():
        return rows
    with questions_path.open("r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            code = (row.get("编号") or "").strip()
            if not code:
                continue
            rows.append(
                {
                    "code": code,
                    "type": _TYPE_MAP.get((row.get("类型") or "").strip(), "single"),
                    "question": (row.get("问题") or "").strip(),
                    "keywords": keywords.get(code, ""),
                    "evidence": (row.get("证据文件") or "").strip(),
                }
            )
    return rows


def seed_questions_for_user(user_id: int) -> None:
    connection = _connect()
    rows = _seed_question_rows()
    if not rows:
        return
    now = _now()
    with _lock:
        for row in rows:
            connection.execute(
                "INSERT OR IGNORE INTO eval_questions "
                "(user_id, code, type, question, keywords, evidence, enabled, source, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 1, 'seed', ?, ?)",
                (
                    user_id,
                    row["code"],
                    row["type"],
                    row["question"],
                    row["keywords"],
                    row["evidence"],
                    now,
                    now,
                ),
            )
        connection.commit()


def _question_view(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["code"],
        "type": row["type"],
        "question": row["question"],
        "keywords": row["keywords"],
        "evidence": row["evidence"],
        "enabled": bool(row["enabled"]),
        "source": row["source"],
    }


def list_questions(user_id: int, enabled_only: bool = False) -> list[dict[str, Any]]:
    seed_questions_for_user(user_id)
    connection = _connect()
    clause = "user_id = ?"
    if enabled_only:
        clause += " AND enabled = 1"
    with _lock:
        rows = connection.execute(
            f"SELECT * FROM eval_questions WHERE {clause} ORDER BY code", (user_id,)
        ).fetchall()
    return [_question_view(row) for row in rows]


def get_question(user_id: int, code: str) -> sqlite3.Row | None:
    connection = _connect()
    with _lock:
        return connection.execute(
            "SELECT * FROM eval_questions WHERE user_id = ? AND code = ?",
            (user_id, code),
        ).fetchone()


def create_question(
    user_id: int,
    code: str | None,
    type_: str,
    question: str,
    keywords: str,
    evidence: str,
    source: str = "manual",
) -> dict[str, Any]:
    connection = _connect()
    now = _now()
    with _lock:
        if not code:
            prefix = {"single": "S", "cross": "X", "out": "O"}.get(type_, "S")
            existing = connection.execute(
                "SELECT code FROM eval_questions WHERE user_id = ? AND code LIKE ?",
                (user_id, f"{prefix}%"),
            ).fetchall()
            used = {str(row["code"]) for row in existing}
            index = 1
            while f"{prefix}{index:03d}" in used:
                index += 1
            code = f"{prefix}{index:03d}"
        connection.execute(
            "INSERT INTO eval_questions "
            "(user_id, code, type, question, keywords, evidence, enabled, source, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?)",
            (user_id, code, type_, question, keywords, evidence, source, now, now),
        )
        connection.commit()
        row = connection.execute(
            "SELECT * FROM eval_questions WHERE user_id = ? AND code = ?",
            (user_id, code),
        ).fetchone()
    return _question_view(row)


def update_question(
    user_id: int, code: str, type_: str, question: str, keywords: str, evidence: str
) -> dict[str, Any]:
    connection = _connect()
    with _lock:
        connection.execute(
            "UPDATE eval_questions SET type = ?, question = ?, keywords = ?, evidence = ?, updated_at = ? "
            "WHERE user_id = ? AND code = ?",
            (type_, question, keywords, evidence, _now(), user_id, code),
        )
        connection.commit()
        row = connection.execute(
            "SELECT * FROM eval_questions WHERE user_id = ? AND code = ?",
            (user_id, code),
        ).fetchone()
    return _question_view(row)


def set_question_enabled(user_id: int, code: str, enabled: bool) -> dict[str, Any]:
    connection = _connect()
    with _lock:
        connection.execute(
            "UPDATE eval_questions SET enabled = ?, updated_at = ? WHERE user_id = ? AND code = ?",
            (1 if enabled else 0, _now(), user_id, code),
        )
        connection.commit()
        row = connection.execute(
            "SELECT * FROM eval_questions WHERE user_id = ? AND code = ?",
            (user_id, code),
        ).fetchone()
    return _question_view(row)


def delete_question(user_id: int, code: str) -> None:
    connection = _connect()
    with _lock:
        connection.execute(
            "DELETE FROM eval_questions WHERE user_id = ? AND code = ?",
            (user_id, code),
        )
        connection.commit()


def questions_csv(user_id: int) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["编号", "类型", "问题", "判分关键词", "证据文件"])
    reverse = {"single": "单文档", "cross": "跨文档", "out": "库外"}
    for item in list_questions(user_id):
        writer.writerow(
            [
                item["id"],
                reverse.get(item["type"], item["type"]),
                item["question"],
                item["keywords"],
                item["evidence"],
            ]
        )
    return "\ufeff" + buffer.getvalue()


def import_questions(user_id: int, text: str) -> dict[str, Any]:
    created = 0
    skipped = 0
    errors: list[str] = []
    reader = csv.DictReader(io.StringIO(text.lstrip("\ufeff")))
    for index, row in enumerate(reader, start=2):
        code = (row.get("编号") or row.get("code") or "").strip()
        question = (row.get("问题") or row.get("question") or "").strip()
        if not question:
            errors.append(f"第 {index} 行缺少问题")
            continue
        try:
            if code and get_question(user_id, code) is not None:
                skipped += 1
                continue
            create_question(
                user_id,
                code or None,
                _TYPE_MAP.get((row.get("类型") or row.get("type") or "").strip(), "single"),
                question,
                (row.get("判分关键词") or row.get("keywords") or "").strip(),
                (row.get("证据文件") or row.get("evidence") or "").strip(),
                source="import",
            )
            created += 1
        except sqlite3.IntegrityError:
            skipped += 1
        except Exception as error:  # noqa: BLE001 - 导入按行容错
            errors.append(f"第 {index} 行：{error}")
    return {"created": created, "skipped": skipped, "errors": errors}


# --------------------------------------------------------------------- eval


def create_eval_run(user_id: int, mode: str, top_k: int, question_count: int) -> dict[str, Any]:
    connection = _connect()
    now = _now()
    with _lock:
        cursor = connection.execute(
            "INSERT INTO eval_runs (user_id, mode, top_k, question_count, status, progress, created_at) "
            "VALUES (?, ?, ?, ?, 'PENDING', 0, ?)",
            (user_id, mode, top_k, question_count, now),
        )
        connection.commit()
        row = connection.execute(
            "SELECT * FROM eval_runs WHERE id = ?", (cursor.lastrowid,)
        ).fetchone()
    return _eval_run_view(row)


def _eval_run_view(row: sqlite3.Row, include_cases: bool = True) -> dict[str, Any]:
    def _load(value: str | None, default: Any) -> Any:
        if not value:
            return default
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return default

    view: dict[str, Any] = {
        "id": str(row["id"]),
        "createdAt": int(row["created_at"]),
        "finishedAt": int(row["finished_at"]) if row["finished_at"] is not None else None,
        "status": row["status"],
        "progress": int(row["progress"]),
        "stats": _load(row["stats_json"], None),
        "mode": row["mode"],
        "k": int(row["top_k"]),
    }
    if include_cases:
        view["cases"] = _load(row["cases_json"], [])
    return view


def update_eval_run(
    run_id: int,
    *,
    status: str | None = None,
    progress: int | None = None,
    cases: list[dict[str, Any]] | None = None,
    stats: dict[str, Any] | None = None,
    error: str | None = None,
    finished: bool = False,
) -> None:
    connection = _connect()
    fields: dict[str, Any] = {}
    if status is not None:
        fields["status"] = status
    if progress is not None:
        fields["progress"] = progress
    if cases is not None:
        fields["cases_json"] = json.dumps(cases, ensure_ascii=False)
    if stats is not None:
        fields["stats_json"] = json.dumps(stats, ensure_ascii=False)
    if error is not None:
        fields["error"] = error
    if finished:
        fields["finished_at"] = _now()
    if not fields:
        return
    assignments = ", ".join(f"{name} = ?" for name in fields)
    with _lock:
        connection.execute(
            f"UPDATE eval_runs SET {assignments} WHERE id = ?",
            [*fields.values(), run_id],
        )
        connection.commit()


def get_eval_run(user_id: int, run_id: int) -> dict[str, Any] | None:
    connection = _connect()
    with _lock:
        row = connection.execute(
            "SELECT * FROM eval_runs WHERE id = ? AND user_id = ?", (run_id, user_id)
        ).fetchone()
    return _eval_run_view(row) if row is not None else None


def list_eval_runs(user_id: int) -> list[dict[str, Any]]:
    connection = _connect()
    with _lock:
        rows = connection.execute(
            "SELECT * FROM eval_runs WHERE user_id = ? ORDER BY created_at DESC, id DESC",
            (user_id,),
        ).fetchall()
    return [_eval_run_view(row, include_cases=False) for row in rows]


# --------------------------------------------------------------- experiments


def create_experiment(user_id: int, name: str, axes: dict[str, Any], total_groups: int) -> dict[str, Any]:
    connection = _connect()
    with _lock:
        cursor = connection.execute(
            "INSERT INTO experiments "
            "(user_id, name, axes_json, status, progress, total_groups, finished_groups, created_at) "
            "VALUES (?, ?, ?, 'PENDING', 0, ?, 0, ?)",
            (user_id, name, json.dumps(axes, ensure_ascii=False), total_groups, _now()),
        )
        connection.commit()
        row = connection.execute(
            "SELECT * FROM experiments WHERE id = ?", (cursor.lastrowid,)
        ).fetchone()
    return _experiment_view(row)


def _experiment_view(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "name": row["name"],
        "status": row["status"],
        "progress": int(row["progress"]),
        "totalGroups": int(row["total_groups"]),
        "finishedGroups": int(row["finished_groups"]),
        "createdAt": int(row["created_at"]),
        "finishedAt": int(row["finished_at"]) if row["finished_at"] is not None else None,
        "error": row["error"],
    }


def get_experiment(user_id: int, experiment_id: int) -> dict[str, Any] | None:
    connection = _connect()
    with _lock:
        row = connection.execute(
            "SELECT * FROM experiments WHERE id = ? AND user_id = ?",
            (experiment_id, user_id),
        ).fetchone()
    return _experiment_view(row) if row is not None else None


def get_experiment_row(user_id: int, experiment_id: int) -> sqlite3.Row | None:
    connection = _connect()
    with _lock:
        return connection.execute(
            "SELECT * FROM experiments WHERE id = ? AND user_id = ?",
            (experiment_id, user_id),
        ).fetchone()


def update_experiment(
    experiment_id: int,
    *,
    status: str | None = None,
    progress: int | None = None,
    finished_groups: int | None = None,
    error: str | None = None,
    finished: bool = False,
) -> None:
    connection = _connect()
    fields: dict[str, Any] = {}
    if status is not None:
        fields["status"] = status
    if progress is not None:
        fields["progress"] = progress
    if finished_groups is not None:
        fields["finished_groups"] = finished_groups
    if error is not None:
        fields["error"] = error
    if finished:
        fields["finished_at"] = _now()
    if not fields:
        return
    assignments = ", ".join(f"{name} = ?" for name in fields)
    with _lock:
        connection.execute(
            f"UPDATE experiments SET {assignments} WHERE id = ?",
            [*fields.values(), experiment_id],
        )
        connection.commit()


def add_experiment_run(
    experiment_id: int,
    user_id: int,
    params: dict[str, Any],
    metrics: dict[str, Any],
    elapsed_ms: int,
) -> None:
    connection = _connect()
    with _lock:
        connection.execute(
            "INSERT INTO experiment_runs "
            "(experiment_id, user_id, params_json, metrics_json, elapsed_ms) VALUES (?, ?, ?, ?, ?)",
            (
                experiment_id,
                user_id,
                json.dumps(params, ensure_ascii=False),
                json.dumps(metrics, ensure_ascii=False),
                elapsed_ms,
            ),
        )
        connection.commit()


def list_experiment_runs(experiment_id: int) -> list[dict[str, Any]]:
    connection = _connect()
    with _lock:
        rows = connection.execute(
            "SELECT * FROM experiment_runs WHERE experiment_id = ? ORDER BY id",
            (experiment_id,),
        ).fetchall()
    return [
        {
            "id": str(row["id"]),
            "params": json.loads(row["params_json"]),
            "metrics": json.loads(row["metrics_json"]),
            "elapsedMs": int(row["elapsed_ms"]),
        }
        for row in rows
    ]


# -------------------------------------------------------------------- audit


def audit(user_id: int | None, action: str, target: str | None, detail: Any = None) -> None:
    connection = _connect()
    with _lock:
        connection.execute(
            "INSERT INTO audit_logs (user_id, action, target, detail_json, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                user_id,
                action,
                target,
                json.dumps(detail, ensure_ascii=False) if detail is not None else None,
                _now(),
            ),
        )
        connection.commit()


def _audit_view(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "operatorId": int(row["user_id"]) if row["user_id"] is not None else None,
        "operatorName": row["username"],
        "action": row["action"],
        "target": row["target"],
        "detailJson": row["detail_json"],
        "createdAt": int(row["created_at"]),
    }


def list_audit(
    page: int,
    size: int,
    action: str | None,
    operator_id: int | None,
    keyword: str | None,
) -> dict[str, Any]:
    connection = _connect()
    where = ["1 = 1"]
    params: list[Any] = []
    if action:
        where.append("a.action = ?")
        params.append(action)
    if operator_id is not None:
        where.append("a.user_id = ?")
        params.append(operator_id)
    if keyword:
        where.append("a.target LIKE ?")
        params.append(f"%{keyword}%")
    clause = " AND ".join(where)
    with _lock:
        total = connection.execute(
            f"SELECT COUNT(*) AS n FROM audit_logs a WHERE {clause}", params
        ).fetchone()["n"]
        rows = connection.execute(
            f"SELECT a.*, u.username FROM audit_logs a "
            f"LEFT JOIN users u ON u.id = a.user_id WHERE {clause} "
            f"ORDER BY a.id DESC LIMIT ? OFFSET ?",
            [*params, size, (page - 1) * size],
        ).fetchall()
    return {
        "items": [_audit_view(row) for row in rows],
        "total": int(total),
        "page": page,
        "size": size,
    }


def audit_actions() -> list[str]:
    connection = _connect()
    with _lock:
        rows = connection.execute(
            "SELECT DISTINCT action FROM audit_logs ORDER BY action"
        ).fetchall()
    return [str(row["action"]) for row in rows]


# ---------------------------------------------------------------- documents


def allocate_document_id() -> str:
    connection = _connect()
    with _lock:
        cursor = connection.execute("INSERT INTO document_ids DEFAULT VALUES")
        connection.commit()
    return str(cursor.lastrowid)


def insert_document_meta(
    user_id: int,
    doc_id: str,
    filename: str,
    sha256: str,
    title: str,
    tags: list[str],
    version: str,
    char_count: int,
    storage_key: str,
) -> None:
    connection = _connect()
    now = _now()
    with _lock:
        connection.execute(
            "INSERT INTO document_meta "
            "(user_id, doc_id, filename, sha256, title, tags, version, char_count, verified, "
            "error_msg, storage_key, deleted, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, '', ?, 0, ?, ?)",
            (
                user_id,
                doc_id,
                filename,
                sha256,
                title,
                ",".join(tags),
                version,
                char_count,
                storage_key,
                now,
                now,
            ),
        )
        connection.commit()


def find_document_by_sha(user_id: int, sha256: str) -> dict[str, Any] | None:
    connection = _connect()
    with _lock:
        row = connection.execute(
            "SELECT * FROM document_meta WHERE user_id = ? AND sha256 = ? AND deleted = 0",
            (user_id, sha256),
        ).fetchone()
    return dict(row) if row is not None else None


def list_documents(user_id: int) -> list[dict[str, Any]]:
    connection = _connect()
    with _lock:
        rows = connection.execute(
            "SELECT m.*, d.doc_no, d.status, d.chunk_count, d.updated_at AS state_updated_at "
            "FROM document_meta m "
            "JOIN documents d ON d.user_id = m.user_id AND d.doc_id = m.doc_id "
            "WHERE m.user_id = ? AND m.deleted = 0 "
            "ORDER BY m.updated_at DESC, m.doc_id DESC",
            (user_id,),
        ).fetchall()
    return [_document_view(row) for row in rows]


def _document_view(row: sqlite3.Row) -> dict[str, Any]:
    tags = [tag.strip() for tag in str(row["tags"] or "").split(",") if tag.strip()]
    return {
        "id": str(row["doc_id"]),
        "name": row["filename"],
        "title": row["title"],
        "tags": tags,
        "version": row["version"],
        "charCount": int(row["char_count"]),
        "chunkCount": int(row["chunk_count"] or 0),
        "status": row["status"],
        "verified": bool(row["verified"]),
        "updatedAt": int(row["state_updated_at"] or row["updated_at"]),
        "error": row["error_msg"] or None,
    }


def get_document_meta(user_id: int, doc_id: str) -> dict[str, Any] | None:
    connection = _connect()
    with _lock:
        row = connection.execute(
            "SELECT m.*, d.doc_no, d.status, d.chunk_count, d.updated_at AS state_updated_at "
            "FROM document_meta m "
            "JOIN documents d ON d.user_id = m.user_id AND d.doc_id = m.doc_id "
            "WHERE m.user_id = ? AND m.doc_id = ? AND m.deleted = 0",
            (user_id, doc_id),
        ).fetchone()
    return _document_view(row) if row is not None else None


def update_document_meta(
    user_id: int,
    doc_id: str,
    *,
    title: str | None = None,
    tags: list[str] | None = None,
    version: str | None = None,
    status: str | None = None,
    error_msg: str | None = None,
    chunk_count: int | None = None,
) -> None:
    connection = _connect()
    fields: dict[str, Any] = {"updated_at": _now()}
    if title is not None:
        fields["title"] = title
    if tags is not None:
        fields["tags"] = ",".join(tags)
    if version is not None:
        fields["version"] = version
    if error_msg is not None:
        fields["error_msg"] = error_msg
    if status is not None:
        connection.execute(
            "UPDATE documents SET status = ?, updated_at = ? WHERE user_id = ? AND doc_id = ?",
            (status, _now(), user_id, doc_id),
        )
    if chunk_count is not None:
        connection.execute(
            "UPDATE documents SET chunk_count = ?, updated_at = ? WHERE user_id = ? AND doc_id = ?",
            (chunk_count, _now(), user_id, doc_id),
        )
    assignments = ", ".join(f"{name} = ?" for name in fields)
    with _lock:
        connection.execute(
            f"UPDATE document_meta SET {assignments} WHERE user_id = ? AND doc_id = ?",
            [*fields.values(), user_id, doc_id],
        )
        connection.commit()


def delete_document(user_id: int, doc_id: str) -> None:
    connection = _connect()
    with _lock:
        connection.execute(
            "UPDATE document_meta SET deleted = 1, updated_at = ? WHERE user_id = ? AND doc_id = ?",
            (_now(), user_id, doc_id),
        )
        connection.execute(
            "DELETE FROM chunks WHERE user_id = ? AND doc_id = ?", (user_id, doc_id)
        )
        connection.execute(
            "DELETE FROM documents WHERE user_id = ? AND doc_id = ?", (user_id, doc_id)
        )
        connection.commit()


def active_documents(user_id: int) -> list[dict[str, Any]]:
    connection = _connect()
    with _lock:
        rows = connection.execute(
            "SELECT m.*, d.doc_no, d.status FROM document_meta m "
            "JOIN documents d ON d.user_id = m.user_id AND d.doc_id = m.doc_id "
            "WHERE m.user_id = ? AND m.deleted = 0 AND d.status != 'DISABLED' "
            "ORDER BY m.doc_id",
            (user_id,),
        ).fetchall()
    return [dict(row) for row in rows]


def count_active_documents(user_id: int) -> int:
    connection = _connect()
    with _lock:
        row = connection.execute(
            "SELECT COUNT(*) AS n FROM document_meta WHERE user_id = ? AND deleted = 0",
            (user_id,),
        ).fetchone()
    return int(row["n"])


def mark_needs_rebuild(user_id: int) -> None:
    connection = _connect()
    with _lock:
        connection.execute(
            "UPDATE documents SET status = 'NEEDS_REBUILD', updated_at = ? "
            "WHERE user_id = ? AND status = 'INDEXED'",
            (_now(), user_id),
        )
        connection.commit()


def set_document_statuses(user_id: int, doc_ids: Iterable[str], status: str) -> None:
    connection = _connect()
    ids = [str(item) for item in doc_ids]
    if not ids:
        return
    placeholders = ",".join("?" for _ in ids)
    with _lock:
        connection.execute(
            f"UPDATE documents SET status = ?, updated_at = ? "
            f"WHERE user_id = ? AND doc_id IN ({placeholders})",
            [status, _now(), user_id, *ids],
        )
        connection.commit()
