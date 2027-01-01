"""记忆服务：凭证、读写规则，以及用真实进程测 kill -9。"""

import asyncio
import json
import os
import secrets
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import threading
import time

import aiohttp
import pytest
from aiohttp.test_utils import TestClient, TestServer

from agent_ensemble.memory import server, store

ADMIN = "admin-" + secrets.token_urlsafe(32)
KEY = {"project_key": "proj", "session_id": "s1"}


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def serve(test, tmp_path):
    async def main():
        async with TestClient(TestServer(server.make_app(ADMIN, tmp_path / "memory.db"))) as client:
            await test(client)

    asyncio.run(main())


async def grant(client, run="r1", token=None, ttl=30):
    token = token or secrets.token_urlsafe(32)
    r = await client.put(f"/v1/runs/{run}/grant", headers=auth(ADMIN),
                         json={"token": token, "expires_at": time.time() + ttl})
    assert r.status == 200, await r.text()
    return token


async def append(client, token, entries, key=KEY):
    return await client.post("/v1/session/append", headers=auth(token), json={"key": key, "entries": entries})


async def load(client, token, key=KEY):
    r = await client.post("/v1/session/load", headers=auth(token), json={"key": key})
    assert r.status == 200, await r.text()
    return (await r.json())["entries"]


async def page(client, run="r1", **query):
    r = await client.get(f"/v1/runs/{run}/entries", headers=auth(ADMIN), params=query)
    assert r.status == 200, await r.text()
    return await r.json()


def run_requests(client, token):
    h = auth(token)
    return (client.post("/v1/session/append", headers=h, json={"key": KEY, "entries": [{"type": "x"}]}),
            client.post("/v1/session/load", headers=h, json={"key": KEY}),
            client.post("/v1/session/subkeys", headers=h, json=KEY))


def admin_requests(client, token):
    h = auth(token)
    return (client.put("/v1/runs/r1/grant", headers=h, json={"token": "t" * 40, "expires_at": time.time() + 9}),
            client.delete("/v1/runs/r1/grant", headers=h), client.get("/v1/runs/r1/entries", headers=h))


async def answers(requests) -> set:
    seen = set()
    for request in requests:
        r = await request
        seen.add((r.status, await r.text()))
    return seen


def test_credentials(tmp_path):
    async def test(client):
        unknown = await answers(run_requests(client, "x" * 40))
        assert len(unknown) == 1 and next(iter(unknown))[0] == 401
        token = await grant(client)
        for bad in (ADMIN, token + "x", "", "é" * 40):
            assert await answers(run_requests(client, bad)) == unknown
        assert await answers(admin_requests(client, token)) == unknown
        service = client.server.app[server.SERVICE]
        assert token not in repr(vars(service))
        # 新的替换旧的
        new = await grant(client)
        assert await answers(run_requests(client, token)) == unknown
        assert (await append(client, new, [{"type": "a"}])).status == 200
        for _ in range(2):
            assert (await client.delete("/v1/runs/r1/grant", headers=auth(ADMIN))).status == 200
        assert await answers(run_requests(client, new)) == unknown
        short = await grant(client, ttl=0.2)
        await asyncio.sleep(0.3)
        assert await answers(run_requests(client, short)) == unknown
        assert len((await page(client))["entries"]) == 1
        await grant(client, "r2", token=short)  # 过期的 token 可以重新登记
        for body in ({"token": "x" * 31, "expires_at": time.time() + 9},
                     {"token": "x" * 513, "expires_at": time.time() + 9},
                     {"token": "x " * 20, "expires_at": time.time() + 9},
                     {"token": "x" * 40, "expires_at": time.time() - 1},
                     {"token": "x" * 40, "expires_at": time.time() + 31536000 + 60},
                     {"token": "x" * 40, "expires_at": float("nan")},
                     {"token": "x" * 40, "expires_at": True},
                     {"token": ADMIN, "expires_at": time.time() + 9},
                     {"token": short, "expires_at": time.time() + 9},  # 已属于 r2
                     {"token": "x" * 40}):
            r = await client.put("/v1/runs/r1/grant", headers=auth(ADMIN), data=json.dumps(body))
            assert r.status == 400, body

    serve(test, tmp_path)


def test_sessions(tmp_path):
    async def test(client):
        one, two = await grant(client, "r1"), await grant(client, "r2")
        assert await load(client, one) is None
        assert (await append(client, one, [])).status == 200
        assert await load(client, one) is None
        entries = [{"type": "user", "uuid": "u1", "n": 2**100, "f": [0.1, -0.0, 1e300, 5e-324],
                    "s": "中文 \U0001f600 \x00", "bad": "\udcff", "k\ud800": None},
                   {"type": "title"}, {"type": "a", "uuid": "u2", "deep": [[[{"a": {}}]]]},
                   {"type": "odd", "uuid": 7}]
        for _ in range(2):  # 重发：有 uuid 的不重复，其余照常追加
            assert (await append(client, one, entries)).status == 200
        got = await load(client, one)
        assert got == entries + [entries[1], entries[3]]
        assert str(got[0]["f"][1]) == "-0.0" and type(got[0]["n"]) is int
        assert (await append(client, one, [{"type": "changed", "uuid": "u1"}] * 2)).status == 200
        assert await load(client, one) == got

        # 子会话与别的 Run 互不可见
        for sub in ("subagents/agent-b", "subagents/agent-a"):
            await append(client, one, [{"type": "s", "uuid": "u1"}], KEY | {"subpath": sub})
        assert await load(client, one, KEY | {"subpath": "subagents/agent-a"}) == [{"type": "s", "uuid": "u1"}]
        r = await client.post("/v1/session/subkeys", headers=auth(one), json=KEY)
        assert await r.json() == {"subkeys": ["subagents/agent-a", "subagents/agent-b"]}
        assert await load(client, two) is None
        r = await client.post("/v1/session/subkeys", headers=auth(two), json=KEY)
        assert await r.json() == {"subkeys": []}
        await append(client, two, [{"type": "mine", "uuid": "u1"}])
        assert await load(client, two) == [{"type": "mine", "uuid": "u1"}]
        assert await load(client, one) == got

        # 内核分页
        everything = await page(client)
        assert everything["next"] is None and len(everything["entries"]) == 8
        first = everything["entries"][0]
        assert set(first) == {"id", "session_id", "subpath", "at", "entry"} and first["entry"] == entries[0]
        seen, after = [], 0
        while after is not None:
            body = await page(client, after=after, limit=4)
            seen += body["entries"]
            after = body["next"]
        assert seen == everything["entries"]
        assert await page(client, "none") == {"entries": [], "next": None}
        for query in ({"limit": 0}, {"limit": 1001}, {"after": -1}, {"after": "x"}, {"after": 2**64}):
            r = await client.get("/v1/runs/r1/entries", headers=auth(ADMIN), params=query)
            assert r.status == 400, query

    serve(test, tmp_path)


def test_rejected_input(tmp_path, monkeypatch):
    async def test(client):
        token = await grant(client)

        async def post(data):
            r = await client.post("/v1/session/append", headers=auth(token), data=data)
            return r.status, await r.json()

        head = b'{"key":{"project_key":"p","session_id":"s"},"entries":['
        for entry in (b'{"a":NaN}', b'{"a":Infinity}', b'{"a":1e400}', b'{"a":1e-400}',
                      b'{"a":0.1000000000000000000001}', b'{"a":1,"a":2}', b'{"a":' + b"9" * 5000 + b"}",
                      b'{"a":' + b"[" * 100000 + b"]" * 100000 + b"}", b'{"a":"\xed\xa0\x80"}',
                      b"[1]", b"1", b"{"):
            status, body = await post(head + b'{"type":"ok"},' + entry + b"]}")
            assert status == 400 and set(body) == {"error", "kind"}, entry[:40]
        for key in (None, {}, {"project_key": "p"}, KEY | {"x": "y"}, KEY | {"subpath": ""},
                    KEY | {"session_id": 1}, KEY | {"session_id": "s" * 257}, KEY | {"project_key": "\ud800"},
                    KEY | {"subpath": None}):
            assert (await append(client, token, [{}], key)).status == 400, key
        for entries in (None, {}, "x", [1]):
            assert (await append(client, token, entries)).status == 400, entries
        assert (await page(client))["entries"] == []

        monkeypatch.setattr(server, "MAX_BODY", 1000)
        status, body = await post(b" " * 1001)
        assert status == 413 and body["kind"] == "resource_exceeded"

    serve(test, tmp_path)


def test_limits_and_write_failure(tmp_path, monkeypatch):
    async def test(client):
        token = await grant(client)
        monkeypatch.setattr(store, "MAX_RUN", 300)
        first = {"type": "a", "uuid": "u1", "x": "y" * 100}
        assert (await append(client, token, [first])).status == 200
        r = await append(client, token, [{"type": "b"}, {"x": "y" * 300}])
        assert r.status == 413 and (await r.json())["kind"] == "resource_exceeded"
        assert await load(client, token) == [first]
        assert (await append(client, token, [first] * 5)).status == 200  # 重复的不占额度
        other = await grant(client, "r2")
        assert (await append(client, other, [first])).status == 200
        service = client.server.app[server.SERVICE]
        service.store.used.clear()  # 重启后从库里重新统计
        assert (await append(client, token, [{"x": "y" * 200}])).status == 413

        monkeypatch.setattr(store, "MAX_PAGE", 10)  # 超出上限也至少返回一条
        monkeypatch.setattr(store, "MAX_RUN", 1 << 30)
        await append(client, token, [{"type": "c"}])
        body = await page(client)
        assert len(body["entries"]) == 1 and body["next"] == body["entries"][0]["id"]

        service.store.db.execute("CREATE TRIGGER boom BEFORE INSERT ON entries WHEN NEW.entry LIKE '%boom%'"
                                 " BEGIN SELECT RAISE(ABORT, 'secret sql detail'); END")
        r = await append(client, token, [{"type": "fine"}, {"type": "boom"}])
        assert r.status == 500 and "secret" not in await r.text()
        assert await load(client, token) == [first, {"type": "c"}]

        for sql in ("UPDATE entries SET entry = '{}'", "DELETE FROM entries"):
            with pytest.raises(sqlite3.IntegrityError, match="只能追加"):
                service.store.db.execute(sql)

    serve(test, tmp_path)


@pytest.mark.parametrize("how", ["revoke", "replace"])
def test_queued_appends_are_dropped(tmp_path, how):
    async def test(client):
        token = await grant(client)
        service = client.server.app[server.SERVICE]
        gate, loop = threading.Event(), asyncio.get_running_loop()
        loop.run_in_executor(service.thread, gate.wait, 5)  # 堵住写线程
        running = [asyncio.create_task(append(client, token, [{"n": i}])) for i in range(3)]
        await asyncio.sleep(0.2)
        old = service.grants["r1"]
        change = asyncio.create_task(client.delete("/v1/runs/r1/grant", headers=auth(ADMIN))
                                     if how == "revoke" else grant(client))
        while not old.revoked:
            await asyncio.sleep(0.01)
        assert not change.done()  # 要等写线程走完才返回
        gate.set()
        await change
        assert [r.status for r in await asyncio.gather(*running)] == [401] * 3
        assert (await page(client))["entries"] == []

    serve(test, tmp_path)


def test_concurrent_appends(tmp_path):
    async def test(client):
        tokens = [await grant(client, run) for run in ("r1", "r2")]

        async def writer(token, w):
            key = KEY | {"session_id": f"s{w}"}
            for i in range(15):
                r = await append(client, token, [{"uuid": f"{i}-{j}", "n": [i, j]} for j in range(3)], key)
                assert r.status == 200

        await asyncio.gather(*(writer(t, w) for t in tokens for w in range(4)))
        for token in tokens:
            for w in range(4):
                got = await load(client, token, KEY | {"session_id": f"s{w}"})
                assert [e["n"] for e in got] == [[i, j] for i in range(15) for j in range(3)]

    serve(test, tmp_path)


def test_version_mismatch_and_permissions(tmp_path):
    path = tmp_path / "memory.db"
    db = sqlite3.connect(path)
    db.executescript("CREATE TABLE other(x); PRAGMA user_version = 9;")
    db.close()
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match="版本是 9"):
        store.Store(path)
    assert path.read_bytes() == before
    path.unlink()
    old = os.umask(0)
    try:
        s = store.Store(path)
        s.append("r", store.Key("p", "s", ""), [{}], lambda: True)
        files = sorted(tmp_path.iterdir())
        assert [f.name for f in files] == ["memory.db", "memory.db-shm", "memory.db-wal"]
        assert all(stat.S_IMODE(f.stat().st_mode) == 0o600 for f in files)
        s.close()
        store.Store(path).close()  # 同版本可以重新打开
    finally:
        os.umask(old)


def test_kill_9(tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = os.environ | {"ENS_HOME": str(tmp_path), "ENS_MEMORY_PORT": str(port)}
    url, token = f"http://127.0.0.1:{port}", secrets.token_urlsafe(32)

    def start():
        process = subprocess.Popen([sys.executable, "-m", "agent_ensemble.memory"], env=env,
                                   stdout=subprocess.PIPE)
        assert process.stdout.readline()  # 启动后打印一行
        return process

    async def register(client):
        admin = (tmp_path / "memory-admin-token").read_text()
        r = await client.put(f"{url}/v1/runs/r1/grant", headers=auth(admin),
                             json={"token": token, "expires_at": time.time() + 30})
        assert r.status == 200

    async def write(process):
        confirmed = []
        async with aiohttp.ClientSession() as client:
            await register(client)

            async def writer():
                for i in range(10000):
                    try:
                        r = await append(Base(client, url), token, [{"uuid": f"u{i}", "n": i}])
                    except aiohttp.ClientError:
                        return
                    assert r.status == 200
                    confirmed.append(i)

            task = asyncio.create_task(writer())
            while len(confirmed) < 30:
                await asyncio.sleep(0.005)
            process.send_signal(signal.SIGKILL)
            await task
        return confirmed

    async def check(confirmed):
        async with aiohttp.ClientSession() as client:
            base = Base(client, url)
            r = await base.post("/v1/session/load", headers=auth(token), json={"key": KEY})
            assert r.status == 401  # 凭证只在内存里
            await register(client)
            got = [e["n"] for e in await load(base, token)]
            assert got == list(range(len(got))) and len(got) >= len(confirmed)

    process = start()
    try:
        confirmed = asyncio.run(write(process))
        process.wait(5)
        process = start()
        asyncio.run(check(confirmed))
    finally:
        process.kill()
        process.wait(5)


class Base:
    """让 append、load 也能用在连到真实进程的会话上。"""

    def __init__(self, session, url):
        self.session, self.url = session, url

    def post(self, path, **kw):
        return self.session.post(self.url + path, **kw)


def test_previous_runs(tmp_path):
    async def test(client):
        async def register(run, **extra):
            token = secrets.token_urlsafe(32)
            r = await client.put(f"/v1/runs/{run}/grant", headers=auth(ADMIN),
                                 json={"token": token, "expires_at": time.time() + 30, **extra})
            return token, r.status

        async def subkeys(token):
            r = await client.post("/v1/session/subkeys", headers=auth(token), json=KEY)
            return (await r.json())["subkeys"]

        sub = KEY | {"subpath": "subagents/agent-a"}
        (one, _), (two, _), (other, _) = [await register(run) for run in ("r1", "r2", "other")]
        await append(client, one, [{"uuid": "a", "n": 1}, {"n": "无uuid"}])
        await append(client, two, [{"uuid": "b", "n": 2}])
        await append(client, one, [{"uuid": "c", "n": 3}])
        await append(client, one, [{"uuid": "s"}], sub)
        await append(client, other, [{"uuid": "x", "n": "别人的"}])
        await append(client, other, [{"uuid": "y"}], KEY | {"subpath": "subagents/agent-other"})

        three, status = await register("r3", previous=["r2", "r1", "没有这个"])
        assert status == 200
        old = [{"uuid": "a", "n": 1}, {"n": "无uuid"}, {"uuid": "b", "n": 2}, {"uuid": "c", "n": 3}]
        assert await load(client, three) == old  # 按写入顺序合并，读不到没列出的
        assert await subkeys(three) == ["subagents/agent-a"]
        assert await load(client, three, sub) == [{"uuid": "s"}]

        # 只能写到自己名下：重复的 uuid 读时取第一条，旧记录原样
        await append(client, three, [{"uuid": "a", "n": "改写"}, {"uuid": "d", "n": 4}])
        assert await load(client, three) == [*old, {"uuid": "d", "n": 4}]
        assert [e["entry"]["n"] for e in (await page(client, "r1"))["entries"] if "n" in e["entry"]] == [1, "无uuid", 3]
        assert len((await page(client, "r3"))["entries"]) == 2
        assert await load(client, one) == [old[0], old[1], old[3]]

        # 大量名单不撞变量上限
        many, status = await register("r4", previous=[f"n{i}" for i in range(9998)] + ["r1", "r2"])
        assert status == 200 and await load(client, many) == old
        assert await subkeys(many) == ["subagents/agent-a"]

        # 重新登记时不带就和原来一样
        again, _ = await register("r3")
        assert await load(client, again) == [{"uuid": "a", "n": "改写"}, {"uuid": "d", "n": 4}]
        for bad in ("r1", [1], [""], ["x" * 257], ["r5"], ["\ud800"], ["a"] * 10001, None):
            assert (await register("r5", previous=bad))[1] == 400, str(bad)[:40]

    serve(test, tmp_path)
