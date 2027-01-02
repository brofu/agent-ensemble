"""harness 容器：真镜像、真记忆服务和沙箱服务（监听内部网桥的网关地址）+ 假模型、假内核。"""

import asyncio
import base64
import contextlib
import json
import os
import secrets
import subprocess
import time
from datetime import timedelta
from pathlib import Path

import aiohttp
import pytest
from aiohttp.test_utils import TestServer

from agent_ensemble.kernel.profiles import PROFILES
from agent_ensemble.memory import server as memory
from agent_ensemble.sandbox import server as sandbox
from agent_ensemble.sandbox.docker import DockerProvider
from agent_ensemble.sandbox.harness import DockerHarness
from agent_ensemble.sandbox.provider import PlatformError, Resources, SandboxSpec
from fake_model import Model, Wait
from test_harness import LEAD, SUBMIT, WORKER, Kernel

pytestmark = pytest.mark.docker
ROOT = Path(__file__).parent.parent


def docker(*args: str, check: bool = True) -> str:
    done = subprocess.run(["docker", *args], capture_output=True, timeout=60, check=check)
    return (done.stdout + done.stderr).decode()


@pytest.fixture(scope="module")
def images():
    """真的构建镜像。经代理的环境用标准变量给出代理和 CA。"""
    try:
        docker("version")
    except (OSError, subprocess.SubprocessError):
        pytest.skip("Docker 不可用")
    args = []
    if os.environ.get("HTTPS_PROXY"):
        args += ["--proxy", os.environ["HTTPS_PROXY"]]
    if os.environ.get("SSL_CERT_FILE"):
        args += ["--ca", os.environ["SSL_CERT_FILE"]]
    subprocess.run([str(ROOT / "images/build.sh"), *args], check=True, timeout=900, capture_output=True)


@pytest.fixture
def names(images):
    """本次测试独有的标签值和网络，不碰别人的容器。"""
    tag = secrets.token_hex(4)
    scope, network = f"test-{tag}", f"ens-control-test-{tag}"
    yield scope, network
    for id in docker("ps", "-a", "-q", "--filter", f"label=ens.harness={scope}").split():
        docker("rm", "-f", id)
    docker("network", "rm", network, check=False)


def labelled(scope: str) -> list[str]:
    return docker("ps", "-a", "--filter", f"label=ens.harness={scope}", "--format", "{{.Names}}").split()


class Stack:
    """一套监听网关地址的服务。"""

    def __init__(self, tmp: Path, scope: str, network: str, **script):
        self.tmp, self.scope, self.network = tmp, scope, network
        self.harness = DockerHarness(network=network, scope=scope)
        self.model, self.kernel = Model(**script), Kernel()
        self.admin = "admin-" + secrets.token_urlsafe(32)
        self.tokens = {n: f"{n}-" + secrets.token_urlsafe(32) for n in ("key", "sandbox", "memory")}
        self.run_id = "r-" + secrets.token_hex(6)

    async def __aenter__(self):
        await self.harness.ensure_network()
        self.gateway = json.loads(docker("network", "inspect", self.network))[0]["IPAM"]["Config"][0]["Gateway"]
        apps = {"model": self.model.app(), "kernel": self.kernel.app(),
                "memory": memory.make_app(self.admin, self.tmp / "memory.db"),
                "sandbox": sandbox.make_app(DockerProvider(), self.admin, self.tmp / "commands.jsonl",
                                            self.harness)}
        self.servers = {n: TestServer(a, host=self.gateway) for n, a in apps.items()}
        for s in self.servers.values():
            await s.start_server()
        self.urls = {n: str(s.make_url("")).rstrip("/") for n, s in self.servers.items()}
        self.http = aiohttp.ClientSession(headers={"Authorization": f"Bearer {self.admin}"})
        return self

    async def __aexit__(self, *exc):
        await self.http.close()
        for s in self.servers.values():
            await s.close()

    async def call(self, method, path, service="sandbox", **kw):
        async with self.http.request(method, self.urls[service] + path, **kw) as r:
            return r.status, await r.json()

    async def must(self, method, path, service="sandbox", **kw):
        status, body = await self.call(method, path, service, **kw)
        assert status == 200, body
        return body

    def packet(self, sandbox_id="none"):
        return {"run_id": self.run_id, "contract": {"goal": "写一个文件"}, "profile": "coding",
                "lead_model": LEAD, "worker_model": WORKER, "max_output_tokens": 4096,
                "model": {"url": self.urls["model"], "key": self.tokens["key"]},
                "kernel": {"url": self.urls["kernel"], "token": self.kernel.token},
                "sandbox": {"url": self.urls["sandbox"], "id": sandbox_id, "token": self.tokens["sandbox"]},
                "memory": {"url": self.urls["memory"], "token": self.tokens["memory"]},
                "history": ["上次验收失败：缺少测试"], "input": False, "checks": []}

    async def start(self, packet, lifetime=300):
        body = {"run_id": self.run_id, "packet": packet, "max_lifetime_s": lifetime}
        return (await self.must("POST", "/v1/harnesses", json=body))["id"]

    async def state(self, id):
        return next(h for h in await self.must("GET", "/v1/harnesses") if h["id"] == id)

    async def wait_for(self, ready, timeout=40):
        async with asyncio.timeout(timeout):
            while not ready():
                await asyncio.sleep(0.05)

    async def exited(self, id, timeout=40):
        async with asyncio.timeout(timeout):
            while (info := await self.state(id))["status"] != "exited":
                await asyncio.sleep(0.2)
        return info

    def assert_no_secrets(self, *texts):
        for secret in (self.kernel.token, *self.tokens.values()):
            assert not any(secret in t for t in texts), "凭证泄露"


def cmdlines() -> str:
    found = []
    for path in Path("/proc").glob("[0-9]*/cmdline"):
        with contextlib.suppress(OSError):
            found.append(path.read_bytes().decode("utf-8", "replace"))
    return "\n".join(found)


def on_disk(id: str) -> str:
    """docker 在宿主机上为这个容器存的文件。没权限读时为空。"""
    found = []
    full = docker("inspect", "-f", "{{.Id}}", id).strip()
    with contextlib.suppress(OSError):
        for path in Path("/var/lib/docker/containers", full).rglob("*"):
            if path.is_file():
                found.append(path.read_bytes().decode("utf-8", "replace"))
    return "\n".join(found)


DIAL = """
import socket, sys
def dial(host, port):
    try:
        socket.create_connection((host, int(port)), 3).close()
        return "open"
    except OSError:
        return "closed"
print(*[dial(*t.rsplit(":", 1)) for t in sys.argv[1:]])
"""


def test_run_in_container(tmp_path, names):
    scope, network = names
    check = ("git init -q . && git -c user.name=t -c user.email=t@t commit -q --allow-empty -m x && "
             "printf 'def test_a():\\n    assert 1\\n' > test_a.py && pytest -q -p no:cacheprovider && "
             "node -e 'console.log(6*7)' && npm --version && id -u && ! touch /usr/x")

    async def main():
        stack = Stack(tmp_path, scope, network, lead=[("bash", {"command": check}), Wait(4, SUBMIT)])
        async with stack:
            box = (await stack.must("POST", "/v1/sandboxes", json={
                "run_id": stack.run_id, "image": "ens-coding:dev", "max_lifetime_s": 300,
                "egress": ["example.com"],
                "resources": {"cpus": 1, "memory_mb": 512, "disk_mb": 128, "pids": 256}}))["id"]
            try:
                await run(stack, box)
            finally:
                await stack.must("DELETE", f"/v1/sandboxes/{box}")

    async def run(stack, box):
        grant = {"token": stack.tokens["sandbox"], "expires_at": time.time() + 200}
        await stack.must("PUT", f"/v1/sandboxes/{box}/grant", json=grant)
        await stack.must("PUT", f"/v1/runs/{stack.run_id}/grant", "memory",
                         json={**grant, "token": stack.tokens["memory"]})
        id = await stack.start(stack.packet(box))
        await stack.wait_for(lambda: len(stack.model.requests) >= 2)  # 工具跑完，容器还在

        info = json.loads(docker("inspect", id))[0]
        host = info["HostConfig"]
        assert host["ReadonlyRootfs"] and host["CapDrop"] == ["ALL"] and not host["Privileged"] and host["Init"]
        assert info["Config"]["User"] == "1000:1000" and "no-new-privileges" in host["SecurityOpt"]
        assert info["Mounts"] == [] and not host["Binds"]
        assert host["Memory"] == host["MemorySwap"] > 0 and host["PidsLimit"] > 0 and host["NanoCpus"] > 0
        assert host["LogConfig"]["Config"] == {"max-size": "256k", "max-file": "1"}
        assert list(info["NetworkSettings"]["Networks"]) == [network]
        assert json.loads(docker("network", "inspect", network))[0]["Internal"]
        stack.assert_no_secrets(json.dumps(info), docker("logs", id), cmdlines(), docker("top", id), on_disk(id))

        port = stack.urls["sandbox"].rsplit(":", 1)[1]
        dial = docker("exec", id, "python", "-c", DIAL, f"{stack.gateway}:{port}", "1.1.1.1:443",
                      "example.com:443").split()
        assert dial == ["open", "closed", "closed"], dial
        docker("exec", id, "python", "-c", "import os; assert not os.path.exists('/var/run/docker.sock')")
        # 沙箱不在内部网络里，也连不上它
        assert network not in json.loads(docker("inspect", box))[0]["NetworkSettings"]["Networks"]
        assert docker("exec", box, "python", "-c", DIAL, f"{stack.gateway}:{port}").strip() == "closed"

        done = await stack.exited(id)
        assert done["exit_code"] == 0, done
        assert len(stack.kernel.of("submit")) == 1 and not stack.kernel.of("fail"), done
        result = stack.model.results()[0]
        assert not result[1] and all(t in result[2] for t in ("1 passed", "42", "1000")), result
        assert "上次验收失败：缺少测试" in json.dumps(stack.model.requests[0]["body"]["system"], ensure_ascii=False)
        entries = (await stack.must("GET", f"/v1/runs/{stack.run_id}/entries?limit=1000", "memory"))["entries"]
        assert entries
        stack.assert_no_secrets(json.dumps(done), docker("logs", id), docker("inspect", id), on_disk(id))
        await stack.must("DELETE", f"/v1/harnesses/{id}")
        await stack.must("DELETE", f"/v1/harnesses/{id}")
        assert not labelled(scope) and await stack.must("GET", "/v1/harnesses") == []

    asyncio.run(main())


def test_lifecycle(tmp_path, names):
    scope, network = names

    async def main():
        stack = Stack(tmp_path, scope, network, lead=[Wait(120, "慢")] * 4)
        async with stack:
            # 异常退出
            bad = await stack.start({"oops": stack.tokens["key"]})
            done = await stack.exited(bad)
            assert done["exit_code"] == 2 and "运行包有误" in done["error"] and len(done["error"]) <= 2000, done
            stack.assert_no_secrets(done["error"], docker("inspect", bad), on_disk(bad))

            # 同一 run_id 只能有一个存活的；删除时先 SIGTERM
            packet = stack.packet()
            body = {"run_id": stack.run_id, "packet": packet, "max_lifetime_s": 300}
            replies = await asyncio.gather(*[stack.call("POST", "/v1/harnesses", json=body) for _ in range(2)])
            assert sorted(s for s, _ in replies) == [200, 409], replies
            assert next(b for s, b in replies if s == 409)["kind"] == "conflict"
            id = next(b for s, b in replies if s == 200)["id"]
            await stack.wait_for(lambda: stack.model.requests)
            start = time.monotonic()
            await stack.must("DELETE", f"/v1/harnesses/{id}")
            assert time.monotonic() - start < 9  # 没有等到强杀
            assert labelled(scope) == [bad]

            # 到期的由定时清理删掉
            id = await stack.start(packet, lifetime=1)
            await asyncio.sleep(2.1)
            await stack.servers["sandbox"].app[sandbox.SERVICE].clean()
            assert labelled(scope) == [bad]  # 没到期的不动

            # 服务重启后遗留的全部清除，运行中和已退出的都算
            left = await stack.start(packet)
            assert sorted(labelled(scope)) == sorted([bad, left])
            async with TestServer(sandbox.make_app(DockerProvider(), stack.admin, tmp_path / "c.jsonl",
                                                   DockerHarness(network=network, scope=scope))):
                assert labelled(scope) == []

    asyncio.run(main())


def test_refuses_network_with_internet(names):
    scope, network = names

    async def main():
        docker("network", "create", network)
        harness = DockerHarness(network=network, scope=scope)
        with pytest.raises(PlatformError):
            await harness.create("r1", b"{}", 60)
        assert not labelled(scope)

    asyncio.run(main())


def test_web_image_runs_browsers_in_sandbox(images):
    """沙箱的加固设置下，两种浏览器都能打开页面并操作。"""
    script = b"""
const { chromium, webkit } = require('playwright');
(async () => {
  const server = require('http').createServer((q, r) => {
    r.setHeader('content-type', 'text/html');
    r.end('<button onclick="this.textContent = 1 + 1">x</button>');
  }).listen(8000);
  for (const type of [chromium, webkit]) {
    const browser = await type.launch();
    const page = await browser.newPage();
    await page.goto('http://127.0.0.1:8000/');
    await page.click('button');
    console.log(type.name(), await page.textContent('button'));
    await browser.close();
  }
  server.close();
})().catch(e => { console.error(e); process.exit(1); });
"""

    async def main():
        provider, profile = DockerProvider(), PROFILES["web"]
        id = await provider.create(SandboxSpec("web-" + secrets.token_hex(6), profile.image,
                                               profile.resources, profile.egress, max_lifetime=timedelta(minutes=5)))
        try:
            r = await provider.exec(id, ["/bin/sh", "-c", f"printf %s '{base64.b64encode(script).decode()}'"
                                         " | base64 -d > t.cjs && node t.cjs"], {}, 60)
            assert r.exit_code == 0 and r.stdout == b"chromium 2\nwebkit 2\n", r
        finally:
            await provider.destroy(id)

    asyncio.run(main())


def test_coding_image_is_usable_sandbox(images):
    """沙箱的加固设置下（只读根目录、uid 1000）工具可用。"""

    async def main():
        provider = DockerProvider()
        id = await provider.create(SandboxSpec("img-" + secrets.token_hex(6), "ens-coding:dev",
                                               Resources(1, 512, 128, 256), max_lifetime=timedelta(minutes=5)))
        try:
            r = await provider.exec(id, ["/bin/sh", "-c",
                                         "git --version && gcc --version && make --version && pytest --version "
                                         "&& node --version && npm --version && python --version && id -u"], {}, 60)
            assert r.exit_code == 0 and b"Python 3.13" in r.stdout and r.stdout.endswith(b"1000\n"), r
        finally:
            await provider.destroy(id)

    asyncio.run(main())
