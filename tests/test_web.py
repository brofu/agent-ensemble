"""网页的认证、响应头、产物接口、预览和仪表盘：真实的内核应用，不开调度器。"""

import asyncio
import hashlib
import io
import json
import os
import secrets
import tarfile
from contextlib import asynccontextmanager

import aiohttp
import pytest
from aiohttp.test_utils import TestServer

from agent_ensemble.kernel import server, web
from agent_ensemble.kernel.kernel import Kernel
from agent_ensemble.kernel.states import Reason
from agent_ensemble.kernel.usage import ModelUsage
from test_dispatcher import HUMAN, auth, no_internal_errors  # noqa: F401

JSON = "application/json"
HUMAN_ONLY = {"goal": "g", "acceptance": [{"id": "a", "kind": "human", "description": "d"}]}


def tar_of(files, links=()):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        for name, target in links:
            info = tarfile.TarInfo(name)
            info.type, info.linkname = tarfile.SYMTYPE, target
            tar.addfile(info)
    return out.getvalue()


def deliver(kernel, task, files, links=(), path="/workspace/site", directory=True):
    """让任务交付一份产物，返回 Run 编号。"""
    kernel.approve(task, kernel.set_contract(task, HUMAN_ONLY))
    run = kernel.start_run(task)
    data = tar_of(files, links)
    folder = kernel.inputs.parent / "artifacts" / f"run-{run}"
    folder.mkdir(parents=True)
    (folder / "001.tar").write_bytes(data)
    kernel.submit(run, {"summary": "s", "known_issues": [], "artifacts": [{
        "path": path, "file": "001.tar", "size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
        "skipped": {"names": [], "total": 0, "truncated": False}, "dir": directory}]})
    return run


class Site:
    def __init__(self, kernel, http, base):
        self.kernel, self.http, self.base = kernel, http, base
        self.host = base.removeprefix("http://")
        self.port = self.host.rsplit(":", 1)[1]

    async def request(self, method, path, **kw):
        async with self.http.request(method, self.base + path, allow_redirects=False, **kw) as r:
            return r.status, r.headers, await r.read()

    async def status(self, method, path, **kw):
        return (await self.request(method, path, **kw))[0]

    async def code(self):
        async with self.http.post(self.base + "/v1/login", headers=auth(HUMAN), json={}) as r:
            return (await r.json())["code"]

    def origin(self, **extra):
        return {"Origin": self.base, "Content-Type": JSON, **extra}

    async def login(self):
        status, headers, _ = await self.request("POST", "/login", headers=self.origin(),
                                                json={"code": await self.code()})
        assert status == 200
        return headers["Set-Cookie"].split(";")[0]


def site(test):
    """起一个内核应用跑 test(site)。"""
    def wrapped(tmp_path, monkeypatch):
        @asynccontextmanager
        async def opened():
            kernel = Kernel(tmp_path / "kernel.db")
            service = TestServer(server.make_app(kernel, HUMAN))
            await service.start_server()
            try:
                async with aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as http:
                    yield Site(kernel, http, str(service.make_url("")).rstrip("/"))
            finally:
                await service.close()
                kernel.store.close()

        async def main():
            async with opened() as s:
                await test(s, monkeypatch)

        asyncio.run(main())

    wrapped.__name__ = test.__name__
    return wrapped


@site
async def test_login_code_is_single_use_and_expires(s, monkeypatch):
    assert await s.status("POST", "/v1/login", json={}) == 401
    code = await s.code()
    assert code not in s.kernel.__dict__ and code not in str(s.http)
    status, headers, _ = await s.request("POST", "/login", headers=s.origin(), json={"code": code})
    assert status == 200
    cookie = headers["Set-Cookie"]
    assert cookie.startswith(f"ens_session_{s.port}=")
    for flag in ("HttpOnly", "SameSite=Strict", "Path=/", f"Max-Age={7 * 86400}"):
        assert flag in cookie
    assert await s.status("POST", "/login", headers=s.origin(), json={"code": code}) == 403  # 只能用一次
    for bad in ({"code": 1}, {}, []):
        assert await s.status("POST", "/login", headers=s.origin(), json=bad) == 400
    # 过期
    monkeypatch.setattr(web, "CODE_S", -1)
    old = await s.code()
    assert await s.status("POST", "/login", headers=s.origin(), json={"code": old}) == 403
    monkeypatch.setattr(web, "CODE_S", 60)
    monkeypatch.setattr(web, "SESSION_S", -1)
    expired = await s.login()
    assert await s.status("GET", "/v1/tasks", headers={"Cookie": expired}) == 401


@site
async def test_origin_host_and_content_type(s, monkeypatch):
    cookie = await s.login()
    ok = s.origin(Cookie=cookie)
    body = {"name": "n", "budget_micros": 1_000_000}
    assert await s.status("GET", "/v1/tasks", headers={"Cookie": cookie}) == 200
    assert await s.status("POST", "/v1/projects", headers=ok, json=body) == 200
    for headers in ({"Cookie": cookie, "Content-Type": JSON},
                    {**ok, "Origin": "http://evil.example"},
                    {**ok, "Origin": "null"},
                    {**ok, "Origin": f"http://127.0.0.1:{int(s.port) + 1}"},
                    {**ok, "Content-Type": "text/plain"}):
        assert await s.status("POST", "/v1/projects", headers=headers, data=b"{}") == 403, headers
    task = s.kernel.create_project("t", 1)
    assert await s.status("PUT", f"/v1/tasks/{task}/input", headers=ok, data=b"x") == 403  # 上传不给网页用
    assert await s.status("POST", "/login", headers={"Content-Type": JSON}, json={"code": "x"}) == 403
    # DNS 重绑定：别的 Host 一律拒绝；localhost 可以
    evil = {"Host": f"evil.example:{s.port}"}
    for method, path in (("GET", "/"), ("GET", "/login"), ("GET", "/static/app.js")):
        assert await s.status(method, path, headers=evil) == 403, path
    assert await s.status("GET", "/v1/tasks", headers={**evil, "Cookie": cookie}) == 403
    assert await s.status("GET", "/", headers={"Host": f"localhost:{s.port}"}) == 200
    # Bearer 请求不受影响
    assert await s.status("GET", "/v1/tasks", headers={**evil, **auth(HUMAN)}) == 200
    assert await s.status("POST", "/v1/tasks", headers=auth(HUMAN), json={"goal": "g", "budget_micros": 1}) == 200
    assert await s.status("GET", "/v1/tasks", headers={"Authorization": "Bearer x", "Cookie": cookie}) == 401
    # 网页会话不能申请登录码，也进不了给执行者的接口
    assert await s.status("POST", "/v1/login", headers=ok, json={}) == 403
    assert await s.status("POST", "/v1/run/submit", headers=ok, json={}) in (401, 404)
    assert await s.status("POST", "/logout", headers=ok, json={}) == 200
    assert await s.status("GET", "/v1/tasks", headers={"Cookie": cookie}) == 401


@site
async def test_pages_and_headers(s, monkeypatch):
    status, headers, body = await s.request("GET", "/")
    assert status == 200 and "ens web" in body.decode() and "app.js" not in body.decode()
    cookie = await s.login()
    status, headers, body = await s.request("GET", "/", headers={"Cookie": cookie})
    assert status == 200 and "app.js" in body.decode()
    for path in ("/", "/login", "/static/app.js", "/static/style.css", "/v1/tasks", "/nothing"):
        _, headers, _ = await s.request("GET", path, headers={"Cookie": cookie})
        policy = headers["Content-Security-Policy"]
        for part in ("default-src 'none'", "script-src 'self'", "form-action 'none'", "frame-ancestors 'none'",
                     "base-uri 'none'"):
            assert part in policy, path
        assert (headers["X-Content-Type-Options"], headers["Referrer-Policy"], headers["Cache-Control"]) == (
            "nosniff", "no-referrer", "no-store"), path
        assert "Access-Control-Allow-Origin" not in headers
    for name, kind in web.ASSETS.items():
        status, headers, _ = await s.request("GET", f"/static/{name}")
        assert status == 200 and headers["Content-Type"].startswith(kind)
    assert await s.status("GET", "/static/index.html") == 404
    assert await s.status("GET", "/static/..%2Fkernel%2Fweb.py") == 404
    for name in ("app.js", "task.js", "ui.js", "login.js"):
        assert "innerHTML" not in (web.STATIC / name).read_text()


@site
async def test_files(s, monkeypatch):
    cookie = {"Cookie": await s.login()}
    task = s.kernel.create_project("t", 1_000_000)
    run = deliver(s.kernel, task, {"a.txt": b"hello", "sub/b.txt": b"b", "../escape": b"x", "/abs": b"y"},
                  links=[("link", "/etc/passwd"), ("also", "a.txt")])
    base = f"/v1/tasks/{task}/runs/{run}/files"
    status, _, body = await s.request("GET", base, headers=cookie)
    assert status == 200 and [f["path"] for f in json.loads(body)["files"]] == [
        "site/a.txt", "site/sub/b.txt"]
    status, headers, body = await s.request("GET", base + "/site/a.txt", headers=cookie)
    assert (status, body) == (200, b"hello")
    assert headers["Content-Disposition"].startswith("attachment")
    assert headers["Content-Type"] == "application/octet-stream" and headers["X-Content-Type-Options"] == "nosniff"
    for bad in ("site/link", "site/also", "escape", "abs", "site/nothing", "..%2F..%2Fkernel.db",
                "site%2F..%2F..%2Fescape", "%2Fetc%2Fpasswd"):
        assert await s.status("GET", f"{base}/{bad}", headers=cookie) == 404, bad
    assert await s.status("GET", base + "/site/a.txt") == 401
    # 别的任务名下查不到这个 Run
    other = s.kernel.create_project("o", 1_000_000)
    assert await s.status("GET", f"/v1/tasks/{other}/runs/{run}/files", headers=cookie) == 404
    # 归档被改过
    path = s.kernel.inputs.parent / "artifacts" / f"run-{run}" / "001.tar"
    original = path.read_bytes()
    path.write_bytes(tar_of({"a.txt": b"HELLO"}))
    assert await s.status("GET", base + "/site/a.txt", headers=cookie) == 404
    # 归档换成链接，即使内容相同也不跟随
    real = path.with_name("real.tar")
    real.write_bytes(original)
    path.unlink()
    os.symlink(real, path)
    assert await s.status("GET", base + "/site/a.txt", headers=cookie) == 404


@site
async def test_other_tenants_see_nothing(s, monkeypatch):
    cookie = {"Cookie": await s.login()}
    theirs = s.kernel.create_project("t", 1_000_000, tenant="other")
    run = deliver(s.kernel, theirs, {"index.html": b"x"})
    for method, path in (("GET", f"/v1/tasks/{theirs}"), ("GET", f"/v1/tasks/{theirs}/runs/{run}/files"),
                         ("GET", f"/v1/tasks/{theirs}/runs/{run}/files/site/index.html")):
        assert await s.status(method, path, headers=cookie) == 404, path
    path = f"/v1/tasks/{theirs}/runs/{run}/preview"
    assert await s.status("POST", path, headers=s.origin(**cookie), json={}) == 404
    status, _, body = await s.request("GET", "/v1/tasks", headers=cookie)
    assert body == b"[]"


@site
async def test_preview(s, monkeypatch):
    cookie = await s.login()
    task = s.kernel.create_project("t", 1_000_000)
    run = deliver(s.kernel, task, {"index.html": b"<p>hi</p>", "app.js": b"1", "docs/index.html": b"d",
                                   "z.html": b"z"}, links=[("evil.html", "/etc/passwd")])
    path = f"/v1/tasks/{task}/runs/{run}/preview"
    assert await s.status("POST", path, headers={"Cookie": cookie, "Content-Type": JSON}, json={}) == 403
    status, _, body = await s.request("POST", path, headers=s.origin(Cookie=cookie), json={})
    found = json.loads(body)
    assert status == 200 and found["entries"] == ["site/index.html", "site/docs/index.html", "site/z.html"]
    url = found["url"]
    assert len(url.split("/")[2]) >= 43  # 32 字节
    # 不要 Cookie，给了也不理
    for headers in ({}, {"Cookie": "ens_session_1=bogus"}, {"Cookie": cookie},
                    {"Authorization": "Bearer wrong"}, {"Origin": "null"}):
        status, got, body = await s.request("GET", url + "site/index.html", headers=headers)
        assert (status, body) == (200, b"<p>hi</p>"), headers
        assert "Set-Cookie" not in got
    policy = got["Content-Security-Policy"]
    assert policy.startswith("sandbox allow-scripts allow-pointer-lock; ")
    assert f"connect-src {s.base}{url};" in policy and "'self'" not in policy
    assert (got["Access-Control-Allow-Origin"], got["X-Content-Type-Options"], got["Cache-Control"],
            got["Referrer-Policy"]) == ("*", "nosniff", "no-store", "no-referrer")
    assert got["Content-Type"].startswith("text/html")
    _, got, _ = await s.request("GET", url + "site/app.js")
    assert got["Content-Type"].startswith("text/javascript")
    assert (await s.request("GET", url + "site/"))[2] == b"<p>hi</p>"
    status, got, _ = await s.request("GET", url + "site/docs")
    assert status == 302 and got["Location"] == url + "site/docs/"
    for bad in ("site/evil.html", "site/none", "..%2F..%2Fv1%2Ftasks", ""):
        assert await s.status("GET", url + bad) == 404, bad
    assert await s.status("GET", "/preview/" + secrets.token_urlsafe(32) + "/site/index.html") == 404
    assert await s.status("GET", url + "site/index.html", headers={"Host": f"evil.example:{s.port}"}) == 403
    # 过期
    monkeypatch.setattr(web, "PREVIEW_S", -1)
    _, _, body = await s.request("POST", path, headers=s.origin(Cookie=cookie), json={})
    assert await s.status("GET", json.loads(body)["url"] + "site/index.html") == 404


# ---- 仪表盘 ----


CHECKED = {"goal": "第一行目标\n契约全文里的第二行", "acceptance": [
    {"id": "p", "kind": "program", "description": "验收项描述", "command": "secret-command"},
    {"id": "q", "kind": "program", "description": "q", "command": "x"},
    {"id": "h", "kind": "human", "description": "h"}]}
USD = 1_000_000


def mixed(kernel):
    """一个前台 project，子任务处在各种状态。返回 (根任务, {名字: 编号})。"""
    root = kernel.create_chat("做个小游戏", 50 * USD)
    kernel.message(root, "帮我做几个东西")
    front = kernel.start_run(root)
    tasks = {}

    def child(name, goal):
        tasks[name] = kernel.propose(front, goal, "coding", 2 * USD)
        return tasks[name]

    def start(name, goal):
        task = child(name, goal)
        kernel.approve(task, kernel.set_contract(task, CHECKED))
        return task, kernel.start_run(task)

    def deliver_it(name, goal):
        task, run = start(name, goal)
        kernel.submit(run, {"summary": "s", "known_issues": [], "artifacts": []})
        return task, run

    def checked(name, goal):
        task, run = deliver_it(name, goal)
        kernel.record_checks(run, {"p": True, "q": True},
                             {i: {"command": "secret-command", "stdout": "secret-output"} for i in "pq"})
        return task, run

    task, run = checked("done", "写加法练习")
    kernel.review(task, run, {"h": True})
    checked("judging", "做位值游戏")
    deliver_it("verifying", "整理知识点")
    task, run = start("waiting", "做排行榜")
    kernel.ask(run, "要几名？")
    start("running", "加音效")
    task, run = start("failed", "做打印版")
    kernel.fail_run(run, Reason.MODEL_REFUSED)
    kernel.cancel(child("cancelled", "做动画"))
    kernel.set_contract(child("approve", "写说明"), CHECKED)
    child("drafting", "换个配色")
    for number, task in enumerate([root, *tasks.values()], 1):
        kernel.record_spent(task, number * 100_000)
    kernel.reply(front, "都提出来了", kernel.pending(root)[-1]["id"])
    return root, tasks


class FakeUsage:
    """给编号为偶数的任务编用量，其余没有数据。"""

    async def usage(self, ids):
        return {i: None if i % 2 else {
            "claude-sonnet-5-6": ModelUsage(3, 1000 * i, 2_000_000, 300, 40),
            "claude-haiku-5-5": ModelUsage(1, 5, 0, 0, 5)} for i in ids}


@site
async def test_dashboard(s, monkeypatch):
    cookie = {"Cookie": await s.login()}
    root, tasks = mixed(s.kernel)
    plain = s.kernel.create_project("命令行任务", 3 * USD)
    s.kernel.create_project("别人的", USD, tenant="other")
    status, _, body = await s.request("GET", f"/v1/projects/{root}/dashboard", headers=cookie)
    assert status == 200
    for hidden in ("secret-command", "secret-output", "第二行", "验收项描述", "别人的"):
        assert hidden not in body.decode(), hidden
    found = json.loads(body)
    rows = {r["id"]: r for r in found["tasks"]}
    assert set(rows) == {root, *tasks.values()} and all(r["usage"] is None for r in rows.values())
    assert {name: (rows[i]["state"], rows[i]["stage"]) for name, i in tasks.items()} == {
        "done": ("done", 5), "judging": ("accepting", 4), "verifying": ("accepting", 3), "waiting": ("waiting", 2),
        "running": ("running", 2), "failed": ("failed", 2), "cancelled": ("cancelled", 0),
        "approve": ("proposed", 1), "drafting": ("proposed", 0)}
    assert rows[tasks["judging"]]["checks"] == {"passed": 2, "total": 2}
    assert rows[tasks["running"]]["checks"] == {"passed": None, "total": 2}
    assert rows[tasks["running"]]["attempts_used"] == 1 and rows[tasks["running"]]["started_at"]
    assert rows[tasks["drafting"]]["started_at"] is None and rows[tasks["drafting"]]["elapsed_s"] is None
    assert rows[root]["stage"] is None and rows[root]["goal"] == "做个小游戏"
    spent = sum(n * 100_000 for n in range(1, len(rows) + 1))
    left = 50 * USD - s.kernel.committed(root) - 100_000
    assert found["totals"] == {"budget_micros": 50 * USD, "spent_micros": spent, "remaining_micros": left}
    assert found["mode"] == "real"

    status, _, body = await s.request("GET", "/v1/dashboard", headers=cookie)
    found = json.loads(body)
    assert {r["id"] for r in found["tasks"]} == {root, plain, *tasks.values()}
    assert found["totals"]["budget_micros"] == 53 * USD
    assert await s.status("GET", f"/v1/projects/{plain}/dashboard", headers=cookie) == 404
    theirs = s.kernel.create_chat("别人的 project", USD, tenant="other")
    assert await s.status("GET", f"/v1/projects/{theirs}/dashboard", headers=cookie) == 404
    assert await s.status("GET", "/v1/dashboard") == 401


def test_dashboard_usage_comes_from_the_source(tmp_path):
    async def main():
        kernel = Kernel(tmp_path / "kernel.db")
        first, second = kernel.create_project("a", USD), kernel.create_project("b", USD)
        service = TestServer(server.make_app(kernel, HUMAN, usage_source=FakeUsage()))
        await service.start_server()
        try:
            async with aiohttp.ClientSession(headers=auth(HUMAN)) as http:
                async with http.get(service.make_url("/v1/dashboard")) as r:
                    rows = {t["id"]: t for t in (await r.json())["tasks"]}
        finally:
            await service.close()
            kernel.store.close()
        assert rows[first]["usage"] is None
        assert rows[second]["usage"]["claude-sonnet-5-6"] == {
            "requests": 3, "input": 2000, "cache_read": 2_000_000, "cache_write": 300, "output": 40}

    asyncio.run(main())
