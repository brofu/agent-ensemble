"""沙箱服务的凭证规则（假实现），外加一个真 Docker 的端到端。"""

import asyncio
import base64
import contextlib
import io
import json
import secrets
import stat
import subprocess
import tarfile
import time

import aiohttp
import pytest
from aiohttp.test_utils import TestClient, TestServer

from agent_ensemble.sandbox import server
from agent_ensemble.sandbox.docker import DockerProvider
from agent_ensemble.sandbox.harness import Conflict, HarnessInfo
from agent_ensemble.sandbox.provider import (Archive, ExecResult, ImageNotFound, PlatformError, ResourceExceeded,
                                             SandboxError, SandboxInfo, SandboxNotFound, Unsupported)

ADMIN = "admin-" + secrets.token_urlsafe(32)


class Fake:
    def __init__(self):
        self.boxes: dict[str, SandboxInfo] = {}
        self.gate = None  # 设置后 exec、put、get 都卡在这里
        self.cancelled = 0
        self.calls = []
        self.fail = None
        self.archive = Archive(b"tar-bytes", [])

    def add(self, id, ttl=60):
        self.boxes[id] = SandboxInfo(id, f"run-{id}", "running", time.time() + ttl)

    async def pin(self, image):
        if self.fail:
            raise self.fail
        return f"sha256:{image}"

    async def create(self, spec):
        if self.fail:
            raise self.fail
        self.add(spec.run_id)
        return spec.run_id

    async def list(self):
        return list(self.boxes.values())

    async def destroy(self, id):
        self.boxes.pop(id, None)

    async def suspend(self, id):
        if id not in self.boxes:
            raise SandboxNotFound("沙箱不存在")

    resume = suspend

    async def _work(self, *call):
        self.calls.append(call)
        if self.fail:
            raise self.fail
        if self.gate:
            try:
                await self.gate.wait()
            except asyncio.CancelledError:
                self.cancelled += 1
                raise

    async def exec(self, id, cmd, env, timeout):
        await self._work("exec", id, cmd, env, timeout)
        return ExecResult(0, b"out\xff", b"err", False, False, 0.1)

    async def put(self, id, path, archive):
        await self._work("put", id, path, archive)

    async def get(self, id, path, max_bytes):
        await self._work("get", id, path, max_bytes)
        return self.archive


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def serve(test, tmp_path, provider=None):
    async def main():
        fake = provider or Fake()
        client = TestClient(TestServer(server.make_app(fake, ADMIN, tmp_path / "commands.jsonl")))
        async with client:
            await test(client, fake)

    asyncio.run(main())


async def grant(client, id, ttl=30):
    token = secrets.token_urlsafe(32)
    r = await client.put(f"/v1/sandboxes/{id}/grant", headers=auth(ADMIN),
                         json={"token": token, "expires_at": time.time() + ttl})
    assert r.status == 200, await r.text()
    return token


def run_requests(client, id, token):
    base = f"/v1/sandboxes/{id}"
    return (client.post(base + "/exec", headers=auth(token), json={"cmd": ["true"]}),
            client.put(base + "/files?path=/workspace", headers=auth(token), data=b"x"),
            client.get(base + "/files?path=/workspace", headers=auth(token)))


def admin_requests(client, id, token):
    base, h = "/v1/sandboxes", auth(token)
    return (client.post(base, headers=h, json={}), client.get(base, headers=h),
            client.delete(f"{base}/{id}", headers=h), client.post(f"{base}/{id}/suspend", headers=h),
            client.post(f"{base}/{id}/resume", headers=h), client.delete(f"{base}/{id}/grant", headers=h),
            client.put(f"{base}/{id}/grant", headers=h, json={"token": "t" * 40, "expires_at": time.time() + 9}))


async def rejected(requests) -> set:
    seen = set()
    for request in requests:
        r = await request
        seen.add((r.status, await r.text()))
    return seen


class FakeHarness:
    def __init__(self):
        self.items: dict[str, HarnessInfo] = {}
        self.packets = []

    async def purge(self):
        self.items.clear()

    async def ensure_network(self):
        pass

    async def create(self, run_id, packet, lifetime):
        if any(i.run_id == run_id and i.status == "running" for i in self.items.values()):
            raise Conflict("该 run_id 已有存活的 harness")
        self.packets.append(packet)
        id = f"h{len(self.packets)}"
        self.items[id] = HarnessInfo(id, run_id, "running", None, time.time() + lifetime)
        return id

    async def list(self):
        return list(self.items.values())

    async def error(self, id):
        return "出错了"

    async def destroy(self, id):
        self.items.pop(id, None)


def test_harness_api(tmp_path):
    async def main():
        fake, harness = Fake(), FakeHarness()
        app = server.make_app(fake, ADMIN, tmp_path / "commands.jsonl", harness)
        async with TestClient(TestServer(app)) as client:
            url, good = "/v1/harnesses", {"run_id": "r1", "packet": {"k": "值"}, "max_lifetime_s": 60}
            fake.add("a")
            token = await grant(client, "a")
            for bad in (token, "", ADMIN + "x"):
                got = await rejected((client.post(url, headers=auth(bad), json=good),
                                      client.get(url, headers=auth(bad)),
                                      client.delete(url + "/h1", headers=auth(bad))))
                assert len(got) == 1 and next(iter(got))[0] == 401
            assert not harness.packets

            async def call(method, path="", **kw):
                r = await client.request(method, url + path, headers=auth(ADMIN), **kw)
                return r.status, await r.json()

            for body in ({**good, "image": "x"}, {"run_id": "r1", "packet": {}}, {**good, "run_id": "-x"},
                         {**good, "run_id": 1}, {**good, "packet": "secret"}, {**good, "max_lifetime_s": 0},
                         {**good, "max_lifetime_s": True}, [good]):
                status, reply = await call("POST", json=body)
                assert (status, reply["kind"]) == (400, "bad_request"), (body, reply)
                assert "secret" not in reply["error"]
            status, reply = await call("POST", data=b"{")
            assert status == 400 and not harness.packets
            status, reply = await call("POST", json={**good, "packet": {"x": "a" * (8 << 20)}})
            assert (status, reply["kind"]) == (413, "resource_exceeded")
            big = {**good, "packet": {"x": "a" * (3 << 20)}}  # 超过一般接口的 1 MiB
            assert await call("POST", json=big) == (200, {"id": "h1"})
            status, reply = await call("POST", json=good)
            assert (status, reply["kind"]) == (409, "conflict") and reply["error"]
            assert await call("GET") == (200, [{"id": "h1", "run_id": "r1", "status": "running",
                                                "exit_code": None, "error": ""}])
            harness.items["h1"] = HarnessInfo("h1", "r1", "exited", 3, time.time() + 60)
            assert (await call("GET"))[1][0] == {"id": "h1", "run_id": "r1", "status": "exited",
                                                 "exit_code": 3, "error": "出错了"}
            # 到期的由定时清理删掉
            harness.items["h1"] = HarnessInfo("h1", "r1", "exited", 0, time.time() - 1)
            await client.server.app[server.SERVICE].clean()
            assert not harness.items
            assert await call("DELETE", "/h1") == (200, {}) == await call("DELETE", "/h1")

    asyncio.run(main())


def test_credentials_are_not_interchangeable(tmp_path):
    async def test(client, fake):
        fake.add("a")
        fake.add("b")
        token, other = await grant(client, "a"), await grant(client, "b")
        unknown = await rejected(run_requests(client, "nope", token))
        assert len(unknown) == 1 and next(iter(unknown))[0] == 401
        for bad in (ADMIN, other, token + "x", "", "é" * 40):
            assert await rejected(run_requests(client, "a", bad)) == unknown
        assert await rejected(run_requests(client, "b", token)) == unknown  # 别人的沙箱
        r = await client.post("/v1/sandboxes/a/exec", json={"cmd": ["x"]})
        assert (r.status, await r.text()) in unknown
        assert await rejected(admin_requests(client, "a", token)) == unknown
        assert set(fake.boxes) == {"a", "b"} and not fake.calls
        # 内存里只有哈希
        service = client.server.app[server.SERVICE]
        assert token.encode() not in [g.digest for g in service.grants.values()]
        assert token not in repr(vars(service))

    serve(test, tmp_path)


def test_expiry_revoke_replace(tmp_path):
    async def test(client, fake):
        fake.add("a")
        unknown = await rejected(run_requests(client, "a", "x" * 40))
        old = await grant(client, "a")
        new = await grant(client, "a")
        assert await rejected(run_requests(client, "a", old)) == unknown
        for request in run_requests(client, "a", new):
            assert (await request).status == 200
        for _ in range(2):
            assert (await client.delete("/v1/sandboxes/a/grant", headers=auth(ADMIN))).status == 200
        assert await rejected(run_requests(client, "a", new)) == unknown
        short = await grant(client, "a", ttl=0.3)
        await asyncio.sleep(0.4)
        assert await rejected(run_requests(client, "a", short)) == unknown
        gone = await grant(client, "a")
        assert (await client.delete("/v1/sandboxes/a", headers=auth(ADMIN))).status == 200
        assert await rejected(run_requests(client, "a", gone)) == unknown
        assert (await client.delete("/v1/sandboxes/a", headers=auth(ADMIN))).status == 200

    serve(test, tmp_path)


def test_grant_validation(tmp_path):
    async def test(client, fake):
        fake.add("a", ttl=60)
        for body in ({"token": "short", "expires_at": time.time() + 9},
                     {"token": "x" * 31, "expires_at": time.time() + 9},
                     {"token": "x" * 40, "expires_at": time.time() + 3600},
                     {"token": "x" * 40, "expires_at": time.time() - 1},
                     {"token": "x" * 40, "expires_at": float("nan")},
                     {"token": "x" * 40, "expires_at": "soon"},
                     {"token": ADMIN, "expires_at": time.time() + 9},
                     {"token": "x" * 40}):
            r = await client.put("/v1/sandboxes/a/grant", headers=auth(ADMIN), data=json.dumps(body))
            assert r.status == 400, body
        r = await client.put("/v1/sandboxes/no/grant", headers=auth(ADMIN),
                             json={"token": "x" * 40, "expires_at": time.time() + 9})
        assert r.status == 404

    serve(test, tmp_path)


@pytest.mark.parametrize("how", ["revoke", "replace", "destroy", "expire", "clean"])
def test_running_requests_are_aborted(tmp_path, how):
    async def test(client, fake):
        fake.add("a", ttl=1.5 if how == "clean" else 60)
        token = await grant(client, "a", ttl=1 if how in ("expire", "clean") else 30)
        fake.gate = asyncio.Event()
        running = [asyncio.create_task(r) for r in run_requests(client, "a", token)]
        while len(fake.calls) < 2:  # put 和 get 同一沙箱内排队
            await asyncio.sleep(0.01)
        start = time.monotonic()
        if how == "revoke":
            await client.delete("/v1/sandboxes/a/grant", headers=auth(ADMIN))
        elif how == "replace":
            await grant(client, "a")
        elif how == "destroy":
            await client.delete("/v1/sandboxes/a", headers=auth(ADMIN))
        elif how == "clean":
            await asyncio.sleep(1.6)
            await client.server.app[server.SERVICE].clean()
            assert not fake.boxes
        responses = await asyncio.wait_for(asyncio.gather(*running), 5)
        assert [r.status for r in responses] == [401, 401, 401] and time.monotonic() - start < 3
        assert fake.cancelled == 2

    serve(test, tmp_path)


def test_revoke_cuts_download(tmp_path):
    async def test(client, fake):
        fake.add("a")
        fake.archive = Archive(bytes(100 << 20), [])
        token = await grant(client, "a")
        r = await client.get("/v1/sandboxes/a/files?path=/workspace", headers=auth(token))
        got = len(await r.content.read(1024))
        await client.delete("/v1/sandboxes/a/grant", headers=auth(ADMIN))
        with contextlib.suppress(aiohttp.ClientError):
            while chunk := await r.content.read(1 << 20):
                got += len(chunk)
        assert got < 100 << 20

    serve(test, tmp_path)


def test_exec_and_files(tmp_path, monkeypatch):
    async def test(client, fake):
        fake.add("a")
        token = await grant(client, "a")
        url = "/v1/sandboxes/a/exec"
        r = await client.post(url, headers=auth(token), json={
            "cmd": ["echo", "x" * 5000], "env": {"K": "env-secret"}, "timeout": 600})
        body = await r.json()
        assert base64.b64decode(body["stdout"]) == b"out\xff" and body["exit_code"] == 0
        assert fake.calls[-1][3:] == ({"K": "env-secret"}, 600)
        log = tmp_path / "commands.jsonl"
        line = json.loads(log.read_text().splitlines()[-1])
        assert line["run_id"] == "run-a" and len(line["command"]) == 4000
        assert "env-secret" not in log.read_text() and "out" not in line
        assert stat.S_IMODE(log.stat().st_mode) == 0o600
        for bad in ({"cmd": "ls"}, {"cmd": []}, {"cmd": ["a"], "timeout": 601}, {"cmd": ["a"], "timeout": 0},
                    {"cmd": ["a"], "env": [1]}, {"cmd": ["a"], "x": 1}, [1]):
            assert (await client.post(url, headers=auth(token), json=bad)).status == 400, bad
        assert (await client.post(url, headers=auth(token), data=b"{" * 100)).status == 400
        assert (await client.post(url, headers=auth(token), data=b" " * (2 << 20))).status == 413
        for path in ("/etc", "/workspace/../etc", ""):
            r = await client.get("/v1/sandboxes/a/files", params={"path": path}, headers=auth(token))
            assert r.status == 400, path
        monkeypatch.setattr(server, "MAX_FILES", 1000)
        files = "/v1/sandboxes/a/files?path=/workspace"
        assert (await client.put(files, headers=auth(token), data=bytes(1001))).status == 413
        assert (await client.put(files, headers=auth(token), data=bytes(1000))).status == 200
        fake.archive = Archive(b"t", ["a\r\nSet-Cookie: x", "中\udcff"] + ["n" * 100] * 200)
        r = await client.get(files, headers=auth(token))
        header = json.loads(base64.b64decode(r.headers["X-Skipped"]))
        assert "Set-Cookie" not in r.headers and header["truncated"] and header["total"] == 202
        assert header["names"][:2] == fake.archive.skipped[:2] and len(r.headers["X-Skipped"]) < 8000

    serve(test, tmp_path)


def test_only_the_admin_token_can_pin(tmp_path):
    async def test(client, fake):
        fake.add("a")
        run = await grant(client, "a")  # 执行者和验收沙箱拿到的就是这种凭证
        url = "/v1/images/pin"
        for token in (run, "", ADMIN + "x", secrets.token_urlsafe(32)):
            r = await client.post(url, headers=auth(token), json={"image": "x:1"})
            assert r.status == 401
        r = await client.post(url, headers=auth(ADMIN), json={"image": "x:1"})
        assert (r.status, await r.json()) == (200, {"image": "sha256:x:1"})
        assert (await client.post(url, headers=auth(ADMIN), json={})).status == 400
        fake.fail = ImageNotFound("本地没有这个镜像")
        r = await client.post(url, headers=auth(ADMIN), json={"image": "x:1"})
        assert (r.status, (await r.json())["kind"]) == (422, "image_not_found")

    serve(test, tmp_path)


def test_error_mapping(tmp_path):
    async def test(client, fake):
        fake.add("a")
        token = await grant(client, "a")
        cases = [(SandboxNotFound, 404, 409), (Unsupported, 422, 422), (ResourceExceeded, 413, 413),
                 (PlatformError, 502, 502), (SandboxError, 409, 409), (RuntimeError, 500, 500)]
        spec = {"run_id": "r1", "image": "i", "max_lifetime_s": 60,
                "resources": {"cpus": 1, "memory_mb": 64, "disk_mb": 8, "pids": 16}}
        for error, admin_status, run_status in cases:
            fake.fail = error("secret docker trace")
            r = await client.post("/v1/sandboxes", headers=auth(ADMIN), json=spec)
            assert r.status == admin_status
            r = await client.post("/v1/sandboxes/a/exec", headers=auth(token), json={"cmd": ["x"]})
            assert r.status == run_status and set(await r.json()) == {"error", "kind"}
            if error is RuntimeError:
                assert "secret" not in await r.text()
        fake.fail = None
        r = await client.post("/v1/sandboxes", headers=auth(ADMIN), json=spec)
        assert (await r.json())["id"] == "r1"
        for change in ({"run_id": "-x"}, {"image": "--privileged"}, {"egress": ["*"]}, {"egress": "a.com"},
                       {"min_isolation": "none"}, {"max_lifetime_s": -1}, {"resources": {"cpus": 1}},
                       {"resources": {**spec["resources"], "pids": -1}}):
            r = await client.post("/v1/sandboxes", headers=auth(ADMIN), json=spec | change)
            assert r.status == 400, change
        assert (await client.post("/v1/sandboxes/no/suspend", headers=auth(ADMIN))).status == 404

    serve(test, tmp_path)


@pytest.mark.docker
def test_end_to_end(tmp_path):
    try:
        subprocess.run(["docker", "image", "inspect", "python:3.13-slim"], check=True, capture_output=True)
    except (OSError, subprocess.SubprocessError):
        pytest.skip("Docker 或镜像不可用")

    async def test(client, provider):
        r = await client.post("/v1/sandboxes", headers=auth(ADMIN), json={
            "run_id": f"t-e2e-{secrets.token_hex(4)}", "image": "python:3.13-slim", "max_lifetime_s": 120,
            "resources": {"cpus": 1, "memory_mb": 128, "disk_mb": 16, "pids": 64}})
        assert r.status == 200, await r.text()
        id = (await r.json())["id"]
        try:
            token = await grant(client, id)
            base = f"/v1/sandboxes/{id}"
            data = io.BytesIO()
            with tarfile.open(fileobj=data, mode="w") as tar:
                info = tarfile.TarInfo("run.sh")
                info.size = 7
                tar.addfile(info, io.BytesIO(b"echo hi"))
            r = await client.put(base + "/files?path=/workspace", headers=auth(token), data=data.getvalue())
            assert r.status == 200, await r.text()
            r = await client.post(base + "/exec", headers=auth(token), json={"cmd": ["sh", "run.sh"]})
            assert base64.b64decode((await r.json())["stdout"]) == b"hi\n"
            r = await client.get(base + "/files?path=/workspace", headers=auth(token))
            assert r.status == 200 and "run.sh" in tarfile.open(fileobj=io.BytesIO(await r.read())).getnames()
            running = asyncio.create_task(
                client.post(base + "/exec", headers=auth(token), json={"cmd": ["sleep", "30"]}))
            await asyncio.sleep(1)
            start = time.monotonic()
            await client.delete(base + "/grant", headers=auth(ADMIN))
            assert (await running).status == 401 and time.monotonic() - start < 3
        finally:
            assert (await client.delete(f"/v1/sandboxes/{id}", headers=auth(ADMIN))).status == 200
        assert id not in [i.id for i in await provider.list()]

    serve(test, tmp_path, DockerProvider())
