"""记录：SQLite。事件只追加，已结束的 Run 不可修改，由数据库触发器保证。"""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

VERSION = 9  # 表结构版本，记在 PRAGMA user_version
UPGRADABLE = (4, 5, 6, 7, 8)  # 少的新表建表时补上，少的新列用 ALTER TABLE 补上，消息和提问搬进新表

SCHEMA = """
-- 本内核库的随机标识，区分不同库里重复的 Run 编号
CREATE TABLE IF NOT EXISTS instance (id TEXT NOT NULL);
INSERT INTO instance SELECT lower(hex(randomblob(6))) WHERE NOT EXISTS (SELECT 1 FROM instance);
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    tenant_id TEXT NOT NULL DEFAULT 'local'
);
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id),
    parent_id INTEGER REFERENCES tasks(id),
    state TEXT NOT NULL,
    reason TEXT,
    contract TEXT NOT NULL,
    contract_version INTEGER NOT NULL DEFAULT 1,
    profile TEXT NOT NULL,
    budget_micros INTEGER NOT NULL CHECK (budget_micros > 0),  -- 百万分之一美元
    max_attempts INTEGER NOT NULL CHECK (max_attempts > 0),
    attempts_used INTEGER NOT NULL DEFAULT 0,                  -- 重开后归零
    timeout_s INTEGER NOT NULL CHECK (timeout_s > 0),
    created_at TEXT NOT NULL,
    lead_tier TEXT NOT NULL,
    worker_tier TEXT NOT NULL,
    spent_micros INTEGER NOT NULL DEFAULT 0,                   -- 已花的钱，只增不减
    check_env TEXT         -- 和契约一起冻结的检查环境（JSON）；空表示升级前批准的，按模板执行
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    outcome TEXT,          -- 空表示未结束；submitted / failed / cancelled / released
    reason TEXT,
    delivery TEXT,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    lead_model TEXT NOT NULL,    -- 开始时由档位解析出的型号
    worker_model TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS inputs (  -- 任务带入的已有项目，归档在 inputs/ 下
    task_id INTEGER PRIMARY KEY REFERENCES tasks(id),
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL,
    files INTEGER NOT NULL,
    context TEXT NOT NULL      -- 起草时要给模型看的文件，JSON 列表
);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_run ON runs(task_id) WHERE ended_at IS NULL;
CREATE TABLE IF NOT EXISTS deps (  -- 任务依赖：needs 验收通过前 task_id 不能开始；alias 是成果放在 inputs/ 下的目录名
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    needs INTEGER NOT NULL REFERENCES tasks(id),
    alias TEXT NOT NULL,
    PRIMARY KEY (task_id, needs),
    UNIQUE (task_id, alias)
);
CREATE TRIGGER IF NOT EXISTS deps_no_update BEFORE UPDATE ON deps
BEGIN SELECT RAISE(ABORT, 'deps are fixed'); END;
CREATE TRIGGER IF NOT EXISTS deps_no_delete BEFORE DELETE ON deps
BEGIN SELECT RAISE(ABORT, 'deps are fixed'); END;
CREATE TRIGGER IF NOT EXISTS runs_need_deps BEFORE INSERT ON runs
WHEN EXISTS (SELECT 1 FROM deps d JOIN tasks t ON t.id = d.needs WHERE d.task_id = NEW.task_id AND t.state != 'done')
BEGIN SELECT RAISE(ABORT, 'needed tasks are not done'); END;
CREATE TABLE IF NOT EXISTS messages (  -- 消息板（board.py）：对话、通知、提问和答复
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation INTEGER NOT NULL REFERENCES tasks(id),  -- 前台根任务；没有前台的任务用它自己
    task_id INTEGER NOT NULL REFERENCES tasks(id),       -- 关于哪个任务
    run_id INTEGER REFERENCES runs(id),
    sender TEXT NOT NULL CHECK (sender IN ('human', 'front', 'task', 'system')),
    kind TEXT NOT NULL CHECK (kind IN ('chat', 'notice', 'question', 'answer')),
    reply_to INTEGER REFERENCES messages(id),
    text TEXT NOT NULL,
    data TEXT NOT NULL,
    upto INTEGER,          -- 前台回复处理到哪一条
    at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_conversation ON messages(conversation, id);
CREATE INDEX IF NOT EXISTS messages_task ON messages(task_id, kind);
CREATE UNIQUE INDEX IF NOT EXISTS one_answer ON messages(reply_to) WHERE kind = 'answer';
CREATE TRIGGER IF NOT EXISTS messages_no_update BEFORE UPDATE ON messages
BEGIN SELECT RAISE(ABORT, 'messages are append-only'); END;
CREATE TRIGGER IF NOT EXISTS messages_no_delete BEFORE DELETE ON messages
BEGIN SELECT RAISE(ABORT, 'messages are append-only'); END;
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    run_id INTEGER REFERENCES runs(id),
    at TEXT NOT NULL,
    actor TEXT NOT NULL,
    kind TEXT NOT NULL,
    from_state TEXT,
    to_state TEXT,
    data TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS runs_final BEFORE UPDATE ON runs WHEN OLD.ended_at IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'ended runs are immutable'); END;
CREATE TRIGGER IF NOT EXISTS runs_no_delete BEFORE DELETE ON runs
BEGIN SELECT RAISE(ABORT, 'runs are kept forever'); END;
"""


# 版本 6 及以前：messages 只有前台对话，提问单独在 questions 表。旧表先改名让出名字
SET_ASIDE = """
DROP TRIGGER messages_no_update;
DROP TRIGGER messages_no_delete;
ALTER TABLE messages RENAME TO old_messages;
"""
# 旧消息的编号不变（upto 和事件引用它）
MOVE_MESSAGES = """
INSERT INTO messages(id, conversation, task_id, run_id, sender, kind, text, data, upto, at)
SELECT id, task_id, CASE WHEN role = 'system' THEN coalesce(json_extract(data, '$.task_id'), task_id) ELSE task_id END,
       run_id, role, CASE WHEN role = 'system' THEN 'notice' ELSE 'chat' END, text, data, upto, at
FROM old_messages ORDER BY id;
DROP TABLE old_messages;
"""
# 旧提问排在旧消息之后（新编号 = 旧消息最大编号 + 旧提问编号），标上 migrated，前台不当新消息处理。
# 时间取事件里的：一个 Run 的第几个提问对应它第几次进入等待，答复是那之后第一次离开等待
MOVE_QUESTIONS = """
CREATE TEMP TABLE moved AS
SELECT q.id AS old_id, (SELECT coalesce(max(id), 0) FROM messages) + q.id AS id,
       CASE WHEN p.profile = 'front' THEN p.id ELSE t.id END AS conversation,
       q.task_id, q.run_id, q.question, q.answer, r.started_at,
       (SELECT e.id FROM (SELECT id, run_id, row_number() OVER (PARTITION BY run_id ORDER BY id) AS n
                          FROM events WHERE kind = 'state' AND to_state = 'waiting') e
        WHERE e.run_id = q.run_id
              AND e.n = (SELECT count(*) FROM questions o WHERE o.run_id = q.run_id AND o.id <= q.id)) AS asked
FROM questions q JOIN tasks t ON t.id = q.task_id JOIN runs r ON r.id = q.run_id
LEFT JOIN tasks p ON p.id = t.parent_id;
INSERT INTO messages(id, conversation, task_id, run_id, sender, kind, text, data, at)
SELECT id, conversation, task_id, run_id, 'task', 'question', question, '{"migrated": true}',
       coalesce((SELECT at FROM events WHERE id = asked), started_at)
FROM moved ORDER BY id;
INSERT INTO messages(conversation, task_id, sender, kind, reply_to, text, data, at)
SELECT conversation, task_id, 'human', 'answer', id, answer, '{}',
       coalesce((SELECT e.at FROM events e WHERE e.task_id = moved.task_id AND e.id > moved.asked
                 AND e.from_state = 'waiting' AND e.to_state = 'ready' ORDER BY e.id LIMIT 1), started_at)
FROM moved WHERE answer IS NOT NULL ORDER BY id;
DROP TABLE moved;
DROP TABLE questions;
"""


class SchemaMismatch(Exception):
    """已有的库与当前版本不符，也升不上来。"""


def _check_version(path: Path) -> None:
    """只读打开检查，保证被拒绝的库原样不动。"""
    if not path.exists():
        return
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        # 新建的空库版本也是 0，靠有没有 tasks 表区分
        used = db.execute("SELECT 1 FROM sqlite_master WHERE name = 'tasks'").fetchone()
    finally:
        db.close()
    if used and version not in (VERSION, *UPGRADABLE):
        raise SchemaMismatch(f"库 {path} 的版本是 {version}，当前程序需要版本 {VERSION}")


class Store:
    def __init__(self, path: Path | str):
        _check_version(Path(path))
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.execute("PRAGMA journal_mode = WAL")
        columns = [r["name"] for r in self.db.execute("PRAGMA table_info(projects)")]
        upgrade = "ALTER TABLE projects ADD COLUMN tenant_id TEXT NOT NULL DEFAULT 'local';" \
            if columns and "tenant_id" not in columns else ""
        tasks = [r["name"] for r in self.db.execute("PRAGMA table_info(tasks)")]
        if tasks and "check_env" not in tasks:
            upgrade += "ALTER TABLE tasks ADD COLUMN check_env TEXT;"
        move = ""
        if "role" in [r["name"] for r in self.db.execute("PRAGMA table_info(messages)")]:
            upgrade += SET_ASIDE
            move = MOVE_MESSAGES
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE name = 'questions'").fetchone():
            move += MOVE_QUESTIONS
        # 升级、建表、搬数据和写版本号放在同一事务里，中途失败旧库原样不动
        try:
            self.db.executescript(
                f"BEGIN IMMEDIATE;{upgrade}{SCHEMA}{move}PRAGMA user_version = {VERSION};COMMIT;")
        except BaseException:
            self.db.close()  # 未提交的事务随连接关闭回滚
            raise

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        """一次写操作：全部成功，或全部不生效。"""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield self.db
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    def close(self) -> None:
        self.db.close()
