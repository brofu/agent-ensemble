"""全程联调：三个服务各自是独立进程，harness 和沙箱是真容器，只有模型是假的。"""

import asyncio
import contextlib
import io
import json
import os
import re
import secrets
import signal
import socket
import sys
import tarfile
import time

import pytest
from aiohttp.test_utils import TestServer

from fake_model import Model, Wait
from test_harness_container import cmdlines, docker, images, names  # noqa: F401  fixture

pytestmark = pytest.mark.docker
KEY = "sk-e2e-" + secrets.token_hex(16)
WRITE = ("bash", {"command": "mkdir -p out && echo hi > out/a.txt && id -u"})
SUBMIT = ("submit", {"summary": "做好了", "artifacts": ["/workspace/out"]})
CONTRACT = {"goal": "写一个文件", "acceptance": [
    {"id": "t", "kind": "program", "description": "文件存在", "command": "test -f out/a.txt"}]}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class World:
    def __init__(self, home, scope, network):
        self.home, self.network, self.scope = home, network, scope
        self.model = Model()
        self.procs = {}

    async def __aenter__(self):
        docker("network", "create", "--internal", self.network)
        gateway = json.loads(docker("network", "inspect", self.network))[0]["IPAM"]["Config"][0]["Gateway"]
        self.server = TestServer(self.model.app(), host=gateway)
        await self.server.start_server()
        ports = {n: free_port() for n in ("kernel", "sandbox", "memory")}
        self.env = {**os.environ, "ENS_HOME": str(self.home), "ENS_LISTEN": f"127.0.0.1,{gateway}",
                    "ENS_HARNESS_NETWORK": self.network, "ENS_HARNESS_SCOPE": self.scope,
                    "ENS_MODEL_KEY": KEY,
                    "ENS_HARNESS_MODEL_URL": str(self.server.make_url("")).rstrip("/"),
                    "ENS_SANDBOX_URL": f"http://127.0.0.1:{ports['sandbox']}",
                    "ENS_MEMORY_URL": f"http://127.0.0.1:{ports['memory']}"}
        for name, port in ports.items():
            self.env[f"ENS_{name.upper()}_PORT"] = str(port)
            self.env[f"ENS_HARNESS_{name.upper()}_URL"] = f"http://{gateway}:{port}"
        for name in ("sandbox", "memory", "kernel"):
            await self.up(name)
        return self

    async def __aexit__(self, *exc):
        for name in ("kernel", "sandbox", "memory"):
            if self.procs[name].returncode is None:
                self.procs[name].terminate()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.procs[name].wait(), 45)
        await self.server.close()
        if exc[0]:
            print((self.home / "log").read_text()[-6000:])

    async def up(self, name):
        code = ["-c", "from agent_ensemble.cli import main; main()", "serve"] if name == "kernel" else ["-m", f"agent_ensemble.{name}"]
        with open(self.home / "log", "ab") as log:
            self.procs[name] = await asyncio.create_subprocess_exec(
                sys.executable, *code, env=self.env, stdout=log, stderr=log)
        port = int(self.env[f"ENS_{name.upper()}_PORT"])

        async def ready():
            with contextlib.suppress(OSError):
                socket.create_connection(("127.0.0.1", port), 1).close()
                return True
        await self.until(ready)

    async def kill(self, name):
        self.procs[name].send_signal(signal.SIGKILL)
        await self.procs[name].wait()

    async def ens(self, *args, stdin=None):
        p = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "from agent_ensemble.cli import main; main()", *args, env=self.env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        out = (await p.communicate(stdin and stdin.encode()))[0].decode()
        assert p.returncode == 0, out
        return out

    async def until(self, check, timeout=60):
        end = time.monotonic() + timeout
        while not (value := await check()):
            assert time.monotonic() < end, "等待超时"
            await asyncio.sleep(0.2)
        return value

    async def task(self, *lead):
        """新建并批准一个任务。"""
        self.model.steps["lead"], self.model.requests = list(lead), []
        id = re.search(r"T\d+", await self.ens("new", "写一个文件", "--budget", "1"))[0]
        await self.ens("contract", id, "--set", "-", stdin=json.dumps(CONTRACT))
        await self.ens("approve", id, "--yes")
        return id

    async def shows(self, id, text, timeout=60):
        async def check():
            out = await self.ens("status", id)
            return out if text in out.split("历史")[0] else None
        return await self.until(check, timeout)

    async def asked(self, number):
        """主 agent 已经向模型发了第 number 个请求。"""
        async def check():
            return len([r for r in self.model.requests if r["who"] == "lead"]) >= number
        await self.until(check)

    def harnesses(self):
        return docker("ps", "-aq", "--filter", f"label=ens.harness={self.scope}").split()

    def sandboxes(self):
        ours = f"run-{self.kernel_instance()}-"
        rows = docker("ps", "-a", "--filter", "label=ens.managed", "--format", "{{.Names}} {{.Labels}}")
        return [r.split()[0] for r in rows.splitlines() if ours in r]

    def kernel_instance(self):
        import sqlite3
        with contextlib.closing(sqlite3.connect(self.home / "kernel.db")) as db:
            return db.execute("SELECT id FROM instance").fetchone()[0]

    async def clean(self):
        async def check():
            return not self.harnesses() and not self.sandboxes()
        await self.until(check, 60)

    def lead_system(self, index):
        lead = [r for r in self.model.requests if r["who"] == "lead"]
        return json.dumps(lead[index]["body"]["system"], ensure_ascii=False)


def scenario(coroutine_function):
    def test(tmp_path, names):  # noqa: F811
        async def main():
            async with World(tmp_path, *names) as w:
                await coroutine_function(w)
                await w.clean()
        asyncio.run(main())
    test.__name__ = coroutine_function.__name__
    return test


@scenario
async def test_ask_answer_and_deliver(w):
    id = await w.task(WRITE, ("ask", {"question": "用什么名字？"}), SUBMIT)
    await w.shows(id, "等你答复提问")
    texts = [cmdlines(), *(docker("inspect", c) + docker("logs", c, check=False) for c in w.harnesses() + w.sandboxes())]
    assert len(w.harnesses()) == 1 and w.sandboxes()
    await w.ens("answer", id, "就叫 a")
    out = await w.shows(id, "待验收")
    assert "做好了" in out and "尝试 1/3" in out, out
    assert "就叫 a" in json.dumps(w.model.requests[-1]["body"]["messages"], ensure_ascii=False)
    with tarfile.open(w.home / "artifacts/run-1/001.tar") as tar:
        name = next(n for n in tar.getnames() if n.endswith("a.txt"))
        assert io.TextIOWrapper(tar.extractfile(name)).read() == "hi\n"
    await w.clean()
    # 模型 key 不出现在命令行、容器配置、日志，也不落到内核的库和产物里
    stored = [p.read_bytes().decode("utf-8", "replace") for p in w.home.rglob("*") if p.is_file()]
    assert not any(KEY in t for t in texts + stored)
    assert KEY in json.dumps(w.model.requests[0]["headers"])


@scenario
async def test_killed_harness_is_retried(w):
    id = await w.task(WRITE, Wait(60, "没用"))
    await w.asked(2)
    w.model.steps["lead"] = [WRITE, SUBMIT]
    docker("kill", *w.harnesses())
    out = await w.shows(id, "待验收")
    assert "尝试 2/3" in out and "Run 1" in out and "crashed" in out, out
    assert "上一次失败的原因" in w.lead_system(-1)


@scenario
async def test_destroyed_sandbox_is_retried(w):
    id = await w.task(WRITE, Wait(4, WRITE), WRITE, WRITE)
    await w.asked(2)
    old = w.sandboxes()
    docker("rm", "-f", *old)
    out = await w.shows(id, "尝试 2/3")
    w.model.steps["lead"] = [WRITE, SUBMIT]
    out = await w.shows(id, "待验收")
    assert "crashed" in out, out


@scenario
async def test_killed_kernel_recovers(w):
    id = await w.task(WRITE, Wait(60, "没用"))
    await w.asked(2)
    old = w.harnesses()
    await w.kill("kernel")
    w.model.steps["lead"] = [WRITE, SUBMIT]
    await w.up("kernel")
    out = await w.shows(id, "待验收")
    assert "尝试 2/3" in out, out
    assert not set(old) & set(w.harnesses())


@scenario
async def test_killed_sandbox_service_recovers(w):
    id = await w.task(WRITE, Wait(60, "没用"))
    await w.asked(2)
    await w.kill("sandbox")
    w.model.steps["lead"] = [WRITE, SUBMIT]
    await asyncio.sleep(1)
    await w.up("sandbox")
    out = await w.shows(id, "待验收", 90)
    assert "尝试 2/3" in out, out


@scenario
async def test_cancel_during_submit(w):
    big = ("bash", {"command": "for i in 1 2 3 4 5; do head -c 150000000 /dev/zero > $i; done"})
    id = await w.task(big, ("submit", {"summary": "大", "artifacts": [f"/workspace/{i}" for i in range(1, 6)]}))

    async def collecting():
        return list((w.home / "artifacts").glob(".tmp-*/*.tar")) if (w.home / "artifacts").exists() else None
    await w.until(collecting)
    await w.ens("cancel", id)
    out = await w.shows(id, "已取消")
    await w.clean()
    assert "待验收" not in out
    assert not list((w.home / "artifacts").iterdir())
