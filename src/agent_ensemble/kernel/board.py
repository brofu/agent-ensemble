"""消息板：消息的保存和读取。只管送到、保存、记清谁说的，不改任务状态。

写函数接收现成的连接，和状态变化放在内核的同一个事务里。消息只增不改。
"""

import json
import sqlite3
from datetime import UTC, datetime
from typing import Any

RECENT = 20  # 给前台重提的人的消息：最多这么多条
RECENT_TEXT = 300  # 每条截到这么长
RECENT_TOTAL = 4000  # 总字数上限


def _message(row: sqlite3.Row) -> dict[str, Any]:
    return {**dict(row), "data": json.loads(row["data"])}


def post(db: sqlite3.Connection, conversation: int, task_id: int, sender: str, kind: str, text: str, *,
         data: dict[str, Any] | None = None, run_id: int | None = None, reply_to: int | None = None,
         upto: int | None = None) -> int:
    return db.execute(
        "INSERT INTO messages(conversation, task_id, run_id, sender, kind, reply_to, text, data, upto, at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (conversation, task_id, run_id, sender, kind, reply_to, text, json.dumps(data or {}, ensure_ascii=False),
         upto, datetime.now(UTC).isoformat(timespec="milliseconds"))).lastrowid


def get(db: sqlite3.Connection, message_id: int) -> dict[str, Any] | None:
    row = db.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
    return _message(row) if row else None


def messages(db: sqlite3.Connection, conversation: int, after: int = 0) -> list[dict[str, Any]]:
    rows = db.execute("SELECT * FROM messages WHERE conversation = ? AND id > ? ORDER BY id", (conversation, after))
    return [_message(r) for r in rows.fetchall()]


def handled(db: sqlite3.Connection, conversation: int) -> int:
    """前台回复处理到了哪一条。"""
    return db.execute("SELECT coalesce(max(upto), 0) FROM messages WHERE conversation = ? AND sender = 'front'",
                      (conversation,)).fetchone()[0]


def pending(db: sqlite3.Connection, conversation: int) -> list[dict[str, Any]]:
    """前台还没处理的消息。答复只是记录；升级时搬进来的旧提问当时已经用通知告诉过前台。"""
    return [m for m in messages(db, conversation, handled(db, conversation))
            if m["sender"] != "front" and m["kind"] != "answer" and not m["data"].get("migrated")]


def questions(db: sqlite3.Connection, task_id: int) -> list[dict[str, Any]]:
    """一个任务的提问，带上答复、答复者和依据的那条人的消息。"""
    rows = db.execute(
        "SELECT q.id, q.conversation, q.run_id, q.text AS question, q.data, q.at, a.text AS answer,"
        " a.sender AS answered_by, a.data AS answer_data FROM messages q"
        " LEFT JOIN messages a ON a.reply_to = q.id AND a.kind = 'answer'"
        " WHERE q.task_id = ? AND q.kind = 'question' ORDER BY q.id", (task_id,)).fetchall()
    found = []
    for row in rows:
        q = dict(row)
        basis = json.loads(q.pop("answer_data") or "{}").get("basis")
        said = get(db, basis) if basis else None
        q["basis"] = {"id": said["id"], "text": said["text"]} if said else None
        q["migrated"] = bool(json.loads(q.pop("data")).get("migrated"))
        found.append(q)
    return found


def recent(db: sqlite3.Connection, conversation: int) -> list[dict[str, Any]]:
    """前台已经处理过的、人在对话里最近发的消息：编号和原文，总量有上限。"""
    rows = db.execute(
        "SELECT id, text FROM messages WHERE conversation = ? AND task_id = ? AND sender = 'human'"
        " AND id <= ? ORDER BY id DESC LIMIT ?",
        (conversation, conversation, handled(db, conversation), RECENT)).fetchall()
    found, total = [], 0
    for row in rows:
        text = row["text"] if len(row["text"]) <= RECENT_TEXT else row["text"][:RECENT_TEXT] + "……（已截断）"
        if (total := total + len(text)) > RECENT_TOTAL:
            break
        found.append({"id": row["id"], "text": text})
    return found[::-1]
