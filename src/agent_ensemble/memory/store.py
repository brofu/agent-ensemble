"""会话记录的 SQLite 存储，只追加。方法都是同步的，由调用方串行地在一个线程里调用。"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import time
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import NamedTuple

from ..sandbox.provider import ResourceExceeded

VERSION = 1
MAX_RUN = 1 << 30  # 每个 Run 累计字节数：记录的 JSON 加上 key 和 uuid
MAX_PAGE = 32 << 20

SCHEMA = f"""
BEGIN;
CREATE TABLE entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    project_key TEXT NOT NULL,
    session_id TEXT NOT NULL,
    subpath TEXT NOT NULL,
    uuid TEXT,
    entry TEXT NOT NULL,
    at REAL NOT NULL
);
CREATE UNIQUE INDEX entries_uuid ON entries (run_id, project_key, session_id, subpath, uuid)
    WHERE uuid IS NOT NULL;
CREATE INDEX entries_key ON entries (run_id, project_key, session_id, subpath);
CREATE INDEX entries_run ON entries (run_id);
CREATE TRIGGER entries_no_update BEFORE UPDATE ON entries
    BEGIN SELECT RAISE(ABORT, 'entries 只能追加'); END;
CREATE TRIGGER entries_no_delete BEFORE DELETE ON entries
    BEGIN SELECT RAISE(ABORT, 'entries 只能追加'); END;
PRAGMA user_version = {VERSION};
COMMIT;
"""


class Key(NamedTuple):
    project_key: str
    session_id: str
    subpath: str  # 主对话为空串


class Revoked(Exception):
    """写入提交前发现凭证已失效。"""


def _float(text: str) -> float:
    value = float(text)
    # inf、下溢、超出双精度的小数都会在这里对不上
    if Decimal(text) != Decimal(repr(value)):
        raise ValueError(f"数值无法无损保存：{text[:40]}")
    return value


def _constant(text: str):
    raise ValueError(f"不支持 {text}")


def _object(pairs: list) -> dict:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("对象里有重复的字段名")
    return value


def parse(data: bytes):
    """解析请求内容。凡是读回来会和写入不一致的输入都拒绝。"""
    try:
        # 先严格解码：直接写成字节的代理项合并后会变样
        return json.loads(data.decode(), parse_float=_float, parse_constant=_constant,
                          object_pairs_hook=_object)
    except RecursionError:
        raise ValueError("JSON 嵌套过深") from None


def serialize(entry: dict) -> tuple[str, int]:
    try:
        text = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
        try:
            return text, len(text.encode())
        except UnicodeEncodeError:  # 孤立代理项只能用转义保存
            text = json.dumps(entry, separators=(",", ":"))
            return text, len(text)
    except RecursionError:
        raise ValueError("JSON 嵌套过深") from None


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        new = not path.exists() or path.stat().st_size == 0 or self._check(path)
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600))
        # WAL 和 SHM 新建时沿用主文件的权限，已有的一并收紧
        for name in (path, Path(f"{path}-wal"), Path(f"{path}-shm")):
            with contextlib.suppress(FileNotFoundError):
                name.chmod(0o600)
        self.db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        if new:
            self.db.executescript(SCHEMA)
        self.used: dict[str, int] = {}

    @staticmethod
    def _check(path: Path) -> bool:
        """只读打开检查版本，不符时文件保持原样。返回是否还需要建表。"""
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            empty = not db.execute("SELECT 1 FROM sqlite_master").fetchone()
        finally:
            db.close()
        if version == 0 and empty:  # 上次建表前就中断了
            return True
        if version != VERSION:
            raise RuntimeError(f"{path} 的版本是 {version}，本程序只支持 {VERSION}")
        return False

    def close(self) -> None:
        self.db.close()

    def _used(self, run_id: str) -> int:
        if run_id not in self.used:
            self.used[run_id] = self.db.execute(
                "SELECT COALESCE(SUM(LENGTH(CAST(entry AS BLOB)) + LENGTH(CAST(project_key AS BLOB))"
                " + LENGTH(CAST(session_id AS BLOB)) + LENGTH(CAST(subpath AS BLOB))"
                " + COALESCE(LENGTH(CAST(uuid AS BLOB)), 0)), 0) FROM entries WHERE run_id = ?",
                (run_id,)).fetchone()[0]
        return self.used[run_id]

    def append(self, run_id: str, key: Key, entries: list[dict], valid: Callable[[], bool]) -> None:
        """整批写入或完全不写。valid 在提交前再确认一次凭证仍然有效。"""
        if not valid():
            raise Revoked
        key_size = sum(len(part.encode()) for part in key)
        rows = []
        for entry in entries:
            uuid = entry.get("uuid")
            uuid = uuid if isinstance(uuid, str) and uuid else None
            text, size = serialize(entry)
            rows.append((uuid, text, size + key_size + len(uuid.encode() if uuid else b"")))
        used, at = self._used(run_id), time.time()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            for uuid, text, size in rows:
                cursor = self.db.execute(
                    "INSERT INTO entries (run_id, project_key, session_id, subpath, uuid, entry, at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING",
                    (run_id, *key, uuid, text, at))
                used += size * cursor.rowcount
                if used > MAX_RUN:
                    raise ResourceExceeded("本次 Run 的会话记录超过总量限制")
            if not valid():
                raise Revoked
            self.db.execute("COMMIT")
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            raise
        self.used[run_id] = used

    def load(self, run_ids: list[str], key: Key) -> bytes:
        """几个 Run 的记录按写入顺序合并，uuid 重复的只取第一条。名单经 json_each 传入，不受变量个数限制。"""
        rows = self.db.execute(
            "SELECT uuid, entry FROM entries WHERE run_id IN (SELECT value FROM json_each(?))"
            " AND project_key = ? AND session_id = ? AND subpath = ? ORDER BY id", (json.dumps(run_ids), *key))
        seen: set[str] = set()
        found = []
        for uuid, text in rows:
            if uuid is not None:
                if uuid in seen:
                    continue
                seen.add(uuid)
            found.append(text)
        joined = ",".join(found)
        return (f'{{"entries":[{joined}]}}' if joined else '{"entries":null}').encode()

    def subkeys(self, run_ids: list[str], project_key: str, session_id: str) -> list[str]:
        rows = self.db.execute(
            "SELECT DISTINCT subpath FROM entries WHERE run_id IN (SELECT value FROM json_each(?))"
            " AND project_key = ? AND session_id = ? AND subpath != '' ORDER BY subpath",
            (json.dumps(run_ids), project_key, session_id))
        return [subpath for subpath, in rows]

    def page(self, run_id: str, after: int, limit: int) -> bytes:
        rows = self.db.execute(
            "SELECT id, session_id, subpath, at, entry FROM entries WHERE run_id = ? AND id > ?"
            " ORDER BY id LIMIT ?", (run_id, after, limit + 1))
        items: list[str] = []
        size, last, more = 0, None, False
        for id, session_id, subpath, at, text in rows:
            head = json.dumps({"id": id, "session_id": session_id, "subpath": subpath, "at": at})
            item = f'{head[:-1]},"entry":{text}}}'
            item_size = len(item.encode())
            if len(items) == limit or (items and size + item_size > MAX_PAGE):
                more = True
                break
            items.append(item)
            size, last = size + item_size, id
        rows.close()
        return f'{{"entries":[{",".join(items)}],"next":{json.dumps(last if more else None)}}}'.encode()
