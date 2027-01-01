"""记录：SQLite。事件只追加，已结束的 Run 不可修改，由数据库触发器保证。"""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

VERSION = 6  # 表结构版本，记在 PRAGMA user_version
UPGRADABLE = (4, 5)  # 少的新表建表时补上，少的新列用 ALTER TABLE 补上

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
    spent_micros INTEGER NOT NULL DEFAULT 0                    -- 已花的钱，只增不减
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
CREATE TABLE IF NOT EXISTS questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    run_id INTEGER NOT NULL REFERENCES runs(id),
    question TEXT NOT NULL,
    answer TEXT
);
CREATE TABLE IF NOT EXISTS messages (  -- 前台根任务上的对话
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    run_id INTEGER REFERENCES runs(id),
    role TEXT NOT NULL CHECK (role IN ('human', 'front', 'system')),
    text TEXT NOT NULL,
    data TEXT NOT NULL,
    upto INTEGER,          -- 前台回复处理到哪一条
    at TEXT NOT NULL
);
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
        # 升级、建表和写版本号放在同一事务里，中途失败旧库原样不动
        try:
            self.db.executescript(f"BEGIN IMMEDIATE;{upgrade}{SCHEMA}PRAGMA user_version = {VERSION};COMMIT;")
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
