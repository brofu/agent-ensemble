"""验收组凭证：只能做组里的事，数量有上限，回收、到期和服务重启后沙箱都没了。用假的沙箱实现。"""

import asyncio
import json
import secrets
import subprocess
import sys
import time

from aiohttp.test_utils import TestClient, TestServer

from agent_ensemble.sandbox import server
from agent_ensemble.sandbox.provider import PlatformError, SandboxInfo
from test_sandbox_server import ADMIN, Fake, FakeHarness, auth, grant

RESOURCES = {"cpus": 1, "memory_mb": 512, "disk_mb": 128, "pids": 64}
A, B = "check-abc-1-aaaa", "check-abc-2-bbbb"


class Provider(Fake):
    """记下建沙箱的规格，run_id 和真实现一样来自规格。"""

    def __init__(self):
        super().__init__()
        self.specs = []
        self.building = None  # 设置后创建卡在这里
        self.stuck: set[str] = set()  # 销毁不掉的

    async def create(self, spec):
        if self.fail:
            raise self.fail
        if self.building:
            await self.building.wait()
        self.specs.append(spec)
        id = f"sb-{len(self.specs)}"
        self.boxes[id] = SandboxInfo(id, spec.run_id, "running", time.time() + spec.max_lifetime.total_seconds())
        return id

    async def destroy(self, id):
        if id in self.stuck:
            raise PlatformError("销毁沙箱失败")
        self.boxes.pop(id, None)


def registration(**changes):
    return {"token": secrets.token_urlsafe(32), "expires_at": time.time() + 60, "image": "sha256:frozen",
            "resources": RESOURCES, "egress": [], "max_live": 2, "max_total": 5, **changes}


async def register(client, name, **changes):
    body = registration(**changes)
    r = await client.put(f"/v1/groups/{name}/grant", headers=auth(ADMIN), json=body)
    assert r.status == 200, await r.text()
    return body["token"]


async def call(client, method, path, token, **kw):
    r = await client.request(method, path, headers=auth(token), **kw)
    return r.status, await r.json() if r.content_type == "application/json" else await r.text()


def member(group, id=""):
    return f"/v1/groups/{group}/sandboxes" + (f"/{id}" if id else "")


async def create(client, group, token):
    status, body = await call(client, "POST", member(group), token, json={})
    assert status == 200, body
    return body["id"]


def serve(test, tmp_path, provider=None, harness=None):
    async def main():
        fake = provider or Provider()
        app = server.make_app(fake, ADMIN, tmp_path / "commands.jsonl", harness)
        async with TestClient(TestServer(app)) as client:
            await test(client, fake, client.server.app[server.SERVICE])

    asyncio.run(main())


def test_the_group_credential_works_only_inside_its_group(tmp_path):
    async def test(client, fake, service):
        token = await register(client, A)
        other = await register(client, B)
        id = await create(client, A, token)
        theirs = await create(client, B, other)
        spec = fake.specs[0]
        assert spec.run_id.startswith(A + ".") and len(spec.run_id) <= 63
        assert (spec.image, spec.egress, spec.resources.memory_mb) == ("sha256:frozen", (), 512)
        assert spec.max_lifetime.total_seconds() <= 60  # 不超过组的到期时间

        # 组里能做的
        assert (await call(client, "POST", member(A, id) + "/exec", token, json={"cmd": ["true"]}))[0] == 200
        assert (await call(client, "PUT", member(A, id) + "/files?path=/workspace", token, data=b"x"))[0] == 200
        assert await call(client, "GET", member(A, id), token) == (200, {"alive": True})

        # 建沙箱时不能自己挑镜像、规格、网络或名字
        for extra in ({"image": "evil"}, {"resources": RESOURCES}, {"egress": ["example.com"]},
                      {"run_id": "run-x-1"}, {"max_lifetime_s": 9}):
            status, body = await call(client, "POST", member(A), token, json=extra)
            assert status == 400, (extra, body)
        assert len(fake.specs) == 2
        assert (await call(client, "PUT", member(A, id) + "/files?path=/etc", token, data=b"x"))[0] == 400

        # 别人的沙箱：别的组的、给 Run 的、不存在的
        fake.add("run-box")
        run_token = await grant(client, "run-box")
        calls = len(fake.calls)
        for group, box in ((A, theirs), (A, "run-box"), (A, "nope"), (B, theirs), (B, id)):
            for method, suffix, kw in (("POST", "/exec", {"json": {"cmd": ["true"]}}),
                                       ("PUT", "/files?path=/workspace", {"data": b"x"}),
                                       ("GET", "", {}), ("DELETE", "", {})):
                status, _ = await call(client, method, member(group, box) + suffix, token, **kw)
                assert status == 401, (group, box, method, suffix)
        assert (await call(client, "POST", member(B), token, json={}))[0] == 401
        assert len(fake.calls) == calls and {theirs, "run-box", id} <= set(fake.boxes)

        # 取文件没有给组开放
        status, _ = await call(client, "GET", member(A, id) + "/files?path=/workspace", token)
        assert status in (404, 405)

        # 管理接口、Run 接口一概不认组凭证
        h = "/v1/sandboxes"
        body = {"token": "t" * 40, "expires_at": time.time() + 9}
        for method, path, kw in (
                ("POST", "/v1/images/pin", {"json": {"image": "x"}}), ("POST", h, {"json": {}}), ("GET", h, {}),
                ("DELETE", f"{h}/{id}", {}), ("DELETE", f"{h}/{theirs}", {}), ("POST", f"{h}/{id}/suspend", {}),
                ("POST", f"{h}/{id}/resume", {}), ("PUT", f"{h}/{id}/grant", {"json": body}),
                ("DELETE", f"{h}/run-box/grant", {}), ("POST", f"{h}/{id}/exec", {"json": {"cmd": ["true"]}}),
                ("POST", f"{h}/run-box/exec", {"json": {"cmd": ["true"]}}),
                ("PUT", f"{h}/{id}/files?path=/workspace", {"data": b"x"}),
                ("GET", f"{h}/{id}/files?path=/workspace", {}), ("GET", "/v1/groups", {}),
                ("PUT", f"/v1/groups/{A}/grant", {"json": registration(max_total=1000)}),
                ("PUT", "/v1/groups/check-new/grant", {"json": registration()}),
                ("DELETE", f"/v1/groups/{B}/grant", {}), ("GET", "/v1/harnesses", {}),
                ("POST", "/v1/harnesses", {"json": {"run_id": "r", "packet": {}, "max_lifetime_s": 60}}),
                ("DELETE", "/v1/harnesses/x", {})):
            status, _ = await call(client, method, path, token, **kw)
            assert status == 401, (method, path)
        assert {theirs, "run-box", id} <= set(fake.boxes)

        # 反过来，管理凭证、Run 凭证和错的凭证也进不了组接口
        for wrong in (ADMIN, run_token, other, "", token + "x"):
            assert (await call(client, "POST", member(A), wrong, json={}))[0] == 401
            assert (await call(client, "POST", member(A, id) + "/exec", wrong, json={"cmd": ["true"]}))[0] == 401
        assert len(fake.specs) == 2

    serve(test, tmp_path, harness=FakeHarness())


def test_registration_is_checked(tmp_path):
    async def test(client, fake, service):
        async def put(name, body, token=ADMIN):
            return (await call(client, "PUT", f"/v1/groups/{name}/grant", token, json=body))[0]

        for name in ("run-abc-1", "check-a.b", "check-" + "a" * 41):
            assert await put(name, registration()) == 400, name
        for changes in ({"token": ADMIN}, {"token": "short"}, {"expires_at": time.time() - 1},
                        {"expires_at": time.time() + 10**9}, {"max_live": 0}, {"max_live": 1000},
                        {"max_total": True}, {"max_total": 1.5}, {"image": "-x"}, {"egress": ["*"]},
                        {"resources": {}}, {"extra": 1}):
            assert await put(A, registration(**changes)) == 400, changes
        assert not service.groups and not service.ledger
        assert await put(A, registration()) == 200
        assert await put(A, registration()) == 409  # 不能换掉凭证、重置计数
        assert (await call(client, "GET", "/v1/groups", ADMIN))[1][0]["name"] == A

    serve(test, tmp_path)


def test_limits(tmp_path):
    async def test(client, fake, service):
        token = await register(client, A, max_live=2, max_total=4)
        first = await create(client, A, token)
        await create(client, A, token)
        status, body = await call(client, "POST", member(A), token, json={})
        assert status == 409 and body["kind"] == "limit_exceeded" and "同时最多 2" in body["error"], body
        assert (await call(client, "DELETE", member(A, first), token))[0] == 200
        assert (await call(client, "DELETE", member(A, first), token))[0] == 200  # 重复删无害
        assert await call(client, "GET", member(A, first), token) == (200, {"alive": False})
        status, body = await call(client, "POST", member(A, first) + "/exec", token, json={"cmd": ["true"]})
        assert status in (200, 409)  # 假实现不管已删的沙箱；真实现回 409
        third = await create(client, A, token)
        await call(client, "DELETE", member(A, third), token)
        await create(client, A, token)
        await call(client, "DELETE", member(A, "sb-2"), token)
        status, body = await call(client, "POST", member(A), token, json={})
        assert status == 409 and "累计最多 4" in body["error"], body
        assert len(fake.specs) == 4

        # 并发创建也不越过上限
        other = await register(client, B, max_live=3, max_total=100)
        fake.building = asyncio.Event()
        pending = [asyncio.create_task(call(client, "POST", member(B), other, json={})) for _ in range(8)]
        await asyncio.sleep(0.2)
        fake.building.set()
        assert sorted(s for s, _ in await asyncio.gather(*pending)) == [200] * 3 + [409] * 5
        assert sum(i.run_id.startswith(B) for i in fake.boxes.values()) == 3

    serve(test, tmp_path)


def test_revoking_destroys_everything_including_what_is_being_built(tmp_path):
    async def test(client, fake, service):
        token = await register(client, A, max_live=3)
        other = await register(client, B)
        id = await create(client, A, token)
        theirs = await create(client, B, other)
        fake.gate = asyncio.Event()
        running = asyncio.create_task(call(client, "POST", member(A, id) + "/exec", token, json={"cmd": ["true"]}))
        fake.building = asyncio.Event()
        building = asyncio.create_task(call(client, "POST", member(A), token, json={}))
        await asyncio.sleep(0.2)
        revoking = asyncio.create_task(call(client, "DELETE", f"/v1/groups/{A}/grant", ADMIN))
        assert (await running)[0] == 401 and fake.cancelled == 1  # 执行中的请求立即中止
        assert (await building)[0] == 401
        assert (await call(client, "POST", member(A), token, json={}))[0] == 401
        assert not revoking.done()  # 等建到一半的那个建完
        fake.building.set()
        assert (await revoking)[0] == 200
        assert set(fake.boxes) == {theirs}
        assert set(service.ledger) == {B}
        assert (await call(client, "DELETE", f"/v1/groups/{A}/grant", ADMIN))[0] == 200  # 重复回收无害

    serve(test, tmp_path)


def test_failed_destroy_is_retried_and_expiry_cleans(tmp_path):
    async def test(client, fake, service):
        token = await register(client, A)
        id = await create(client, A, token)
        fake.stuck.add(id)
        assert (await call(client, "DELETE", f"/v1/groups/{A}/grant", ADMIN))[0] == 502
        assert (await call(client, "POST", member(A), token, json={}))[0] == 401
        assert A in service.ledger
        fake.stuck.clear()
        await service.clean()
        assert not fake.boxes and not service.ledger

        other = await register(client, B, expires_at=time.time() + 0.5)
        await create(client, B, other)
        await asyncio.sleep(0.6)
        assert (await call(client, "POST", member(B), other, json={}))[0] == 401
        fake.boxes["sb-2"] = SandboxInfo("sb-2", B + ".ffff", "running", time.time() + 999)  # 到期时间没到也要清
        await service.clean()
        assert not fake.boxes and not service.ledger and not service.groups

    serve(test, tmp_path)


def test_a_restarted_service_destroys_its_groups_sandboxes(tmp_path):
    fake = Provider()
    kept = {}

    async def before(client, provider, service):
        token = await register(client, A)
        await create(client, A, token)
        provider.add("run-box")  # 给 Run 的沙箱
        # 同一台机器上另一套服务的验收沙箱：不在本服务的记录里，不能动
        provider.boxes["other"] = SandboxInfo("other", "check-xyz-1-cccc.0000", "running", time.time() + 99)
        kept["token"] = token
        assert json.loads((tmp_path / "groups.json").read_text()).keys() == {A}

    serve(before, tmp_path, fake)

    async def after(client, provider, service):
        assert set(provider.boxes) == {"run-box", "other"}  # 启动时就清掉了
        assert (await call(client, "POST", member(A), kept["token"], json={}))[0] == 401
        # 上个进程发出的创建可能迟到，到组过期之前每轮都再找一遍
        provider.boxes["late"] = SandboxInfo("late", A + ".9999", "running", time.time() + 999)
        await service.clean()
        assert set(provider.boxes) == {"run-box", "other"}

    serve(after, tmp_path, fake)


def test_the_verifier_packet_gets_no_model_credential(tmp_path):
    async def main():
        harness = FakeHarness()
        oauth = tmp_path / "oauth"
        oauth.write_text("subscription-secret")
        app = server.make_app(Provider(), ADMIN, tmp_path / "commands.jsonl", harness, oauth)
        async with TestClient(TestServer(app)) as client:
            body = {"run_id": "check-a-1-b", "packet": {"verify": {}}, "max_lifetime_s": 60}
            assert (await client.post("/v1/harnesses", headers=auth(ADMIN), json=body)).status == 200
        assert json.loads(harness.packets[0]) == {"verify": {}}

    asyncio.run(main())


def test_the_verifier_entry_does_not_load_the_model_sdk():
    packet = {"verify": {"mode": "check", "contract_version": 1, "items": [], "check_files": {}, "artifacts": [],
                         "base": "", "done": {}, "broken": {}, "retry": [0, 0],
                         "sandbox": {"url": "http://127.0.0.1:1", "group": "g", "token": "t"},
                         "kernel": {"url": "http://127.0.0.1:1", "token": "t"}}}
    code = ("import sys, runpy\ntry:\n    runpy.run_module('agent_ensemble.harness', run_name='__main__')\n"
            "finally:\n    bad = [m for m in sys.modules if m.startswith(('claude_agent_sdk', "
            "'agent_ensemble.kernel'))]\n    print('loaded', bad)\n")
    done = subprocess.run([sys.executable, "-c", code], input=json.dumps(packet), capture_output=True, text=True,
                          timeout=60)
    assert "loaded []" in done.stdout, (done.stdout, done.stderr)
