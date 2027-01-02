"""全程联调：三个服务各自是独立进程，harness、沙箱、LiteLLM 和 Postgres 是真容器，只有上游模型是假的。"""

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

from agent_ensemble.kernel.proxy import Proxy
from fake_model import Wait
from litellm_stack import llm  # noqa: F401  fixture
from test_harness_container import cmdlines, docker, images, names  # noqa: F401  fixture

pytestmark = pytest.mark.docker
WRITE = ("bash", {"command": "mkdir -p out && echo hi > out/a.txt && id -u"})
SUBMIT = ("submit", {"summary": "做好了", "artifacts": ["/workspace/out"]})
CONTRACT = {"goal": "写一个文件", "acceptance": [
    {"id": "t", "kind": "program", "description": "文件存在", "command": "test -f out/a.txt"}]}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class World:
    def __init__(self, home, scope, network, llm):
        self.home, self.network, self.scope, self.llm = home, network, scope, llm
        self.model = llm.upstream
        self.model.steps, self.model.requests = {}, []
        self.procs = {}

    async def __aenter__(self):
        docker("network", "create", "--internal", self.network)
        gateway = json.loads(docker("network", "inspect", self.network))[0]["IPAM"]["Config"][0]["Gateway"]
        docker("network", "connect", self.network, self.llm.proxy)  # harness 按容器名访问它
        (self.home / "proxy-admin-key").write_text(self.llm.admin)
        ports = {n: free_port() for n in ("kernel", "sandbox", "memory")}
        self.env = {**os.environ, "ENS_HOME": str(self.home), "ENS_LISTEN": f"127.0.0.1,{gateway}",
                    "ENS_HARNESS_NETWORK": self.network, "ENS_HARNESS_SCOPE": self.scope,
                    "ENS_PROXY_URL": self.llm.url,
                    "ENS_HARNESS_MODEL_URL": f"http://{self.llm.proxy}:4000",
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
        docker("network", "disconnect", "-f", self.network, self.llm.proxy, check=False)
        if exc[0]:
            print((self.home / "log").read_text()[-6000:])

    async def up(self, name, code=None):
        code = code or (["-c", "from agent_ensemble.cli import main; main()", "serve"] if name == "kernel"
                        else ["-m", f"agent_ensemble.{name}"])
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

    async def task(self, *lead, budget="1", contract=CONTRACT):
        """新建并批准一个任务。"""
        self.model.steps["lead"], self.model.requests = list(lead), []
        id = re.search(r"T\d+", await self.ens("new", "写一个文件", "--budget", budget))[0]
        await self.ens("contract", id, "--set", "-", stdin=json.dumps(contract))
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
        ours = f"-{self.kernel_instance()}-"  # 执行用的 run- 和验收用的 check-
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

    def key(self, task_id):
        return Proxy(self.llm.url, self.home, self.kernel_instance()).key(task_id)

    def lead_system(self, index):
        lead = [r for r in self.model.requests if r["who"] == "lead"]
        return json.dumps(lead[index]["body"]["system"], ensure_ascii=False)


def scenario(coroutine_function):
    def test(tmp_path, names, llm):  # noqa: F811
        async def main():
            async with World(tmp_path, *names, llm) as w:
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
    out = await w.shows(id, "完成")
    assert "做好了" in out and "尝试 1/3" in out, out
    assert "就叫 a" in json.dumps(w.model.requests[-1]["body"]["messages"], ensure_ascii=False)
    with tarfile.open(w.home / "artifacts/run-1/001.tar") as tar:
        name = next(n for n in tar.getnames() if n.endswith("a.txt"))
        assert io.TextIOWrapper(tar.extractfile(name)).read() == "hi\n"
    await w.clean()
    # 任务的 key 不出现在命令行、容器配置、日志，也不落到内核的库和产物里
    key = w.key(1)
    stored = [p.read_bytes().decode("utf-8", "replace") for p in w.home.rglob("*") if p.is_file()]
    assert not any(key in t for t in [*texts, *stored, docker("logs", w.llm.proxy)])
    # 请求经过了 LiteLLM：上游看到的是上游 key
    headers = json.dumps(w.model.requests[0]["headers"])
    assert w.llm.upstream_key in headers and key not in headers
    assert w.llm.key_info(key)["blocked"]


@scenario
async def test_killed_harness_is_retried(w):
    id = await w.task(WRITE, Wait(60, "没用"))
    await w.asked(2)
    w.model.steps["lead"] = [WRITE, SUBMIT]
    docker("kill", *w.harnesses())
    out = await w.shows(id, "完成")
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
    out = await w.shows(id, "完成")
    assert "crashed" in out, out


@scenario
async def test_killed_kernel_recovers(w):
    id = await w.task(WRITE, Wait(60, "没用"))
    await w.asked(2)
    old = w.harnesses()
    await w.kill("kernel")
    w.model.steps["lead"] = [WRITE, SUBMIT]
    await w.up("kernel")
    out = await w.shows(id, "完成")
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
    out = await w.shows(id, "完成", 90)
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
    assert "待验收" not in out and "完成" not in out.split("历史")[0]
    assert not list((w.home / "artifacts").iterdir())


@scenario
async def test_rejected_until_right(w):
    """错的被程序退回，改了测试也没用；对了还要过人这一关；最后取回产物。"""
    contract = {"goal": "写 add", "check_files": {
        "test_add.py": "from add import add\n\ndef test_add():\n    assert add(2, 3) == 5\n"}, "acceptance": [
        {"id": "tests", "kind": "program", "description": "测试通过", "command": "python -m pytest -q test_add.py"},
        {"id": "readable", "kind": "human", "description": "易读"}]}

    def deliver(body, extra=""):
        code = f"printf 'def add(a, b):\\n    return {body}\\n' > add.py; {extra}"
        return [("bash", {"command": code}), ("submit", {"summary": "好了", "artifacts": ["/workspace"]})]

    fake = "printf 'def test_add():\\n    pass\\n' > test_add.py"
    id = await w.task(*deliver("a - b", fake), *deliver("a + b"), *deliver("b + a"), contract=contract)
    out = await w.shows(id, "待你判定", 90)
    assert "[tests] 不通过" in out and "assert -1 == 5" in out and "尝试 2/3" in out, out
    assert "assert -1 == 5" in w.lead_system(-1)  # 第二次执行知道错在哪
    await w.ens("reject", id, "请换个写法")
    out = await w.shows(id, "尝试 3/3")
    out = await w.shows(id, "待你判定", 90)
    assert "请换个写法" in w.lead_system(-1)
    await w.ens("accept", id, "--yes")
    assert "完成" in (await w.ens("status", id)).split("\n")[0]
    await w.ens("fetch", id, str(w.home / "got"))
    assert "b + a" in (w.home / "got/add.py").read_text()


@scenario
async def test_killed_while_accepting(w):
    """验收途中先后强杀内核和沙箱服务，重启后重新验收，不多占尝试次数。"""
    slow = {"goal": "写一个文件", "acceptance": [
        {"id": "t", "kind": "program", "description": "慢", "command": "test -f out/a.txt && sleep 8"}]}
    id = await w.task(WRITE, SUBMIT, contract=slow)

    async def checking():
        return f"check-{w.kernel_instance()}-1-" in docker(
            "ps", "--filter", "label=ens.managed", "--format", "{{.Labels}}")
    for service in ("kernel", "sandbox"):
        await w.until(checking)
        await w.kill(service)
        await w.up(service)
    out = await w.shows(id, "完成", 90)
    assert "尝试 1/3" in out and "[t] 通过" in out, out


@scenario
async def test_budget_runs_out(w):
    price = 1000 * 4e-6 + 10000 * 2e-5  # 主模型每个请求的花费（美元）
    old, w.model.usage = w.model.usage, {"input_tokens": 1000, "output_tokens": 10000}
    try:
        id = await w.task(*[WRITE] * 10, budget="0.5")
        out = await w.shows(id, "budget_exhausted", 90)
        assert "失败" in out and "尝试 1/3" in out, out

        async def settled():
            out = await w.ens("status", id)
            spent = float(re.search(r"花费 \$([\d.]+)", out)[1])
            return out if "未完成的产物：" in out and spent >= 0.5 else None
        out = await w.until(settled)
    finally:
        w.model.usage = old
    directory = w.home / "artifacts/run-1-partial"
    assert f"未完成的产物：{directory}" in out, out
    (item,) = json.loads((directory / "manifest.json").read_text())["artifacts"]
    with tarfile.open(directory / item["file"]) as tar:
        name = next(n for n in tar.getnames() if n.endswith("out/a.txt"))
        assert io.TextIOWrapper(tar.extractfile(name)).read() == "hi\n"
    await w.clean()

    async def blocked():
        return w.llm.key_info(w.key(1))["blocked"]
    await w.until(blocked)
    await asyncio.sleep(12)  # 等花费全部入账
    spend = w.llm.key_info(w.key(1))["spend"]
    assert 0.5 <= spend <= 0.5 + price, spend


@scenario
async def test_executor_checks_with_a_copy_but_the_original_decides(w):
    """执行者能在沙箱里直接跑检查脚本；把副本改成永远通过，正式验收照样不通过。"""
    contract = {"goal": "建 out/ok", "check_files": {"check.sh": "echo ORIGINAL-CHECK\ntest -f out/ok\n"},
                "acceptance": [{"id": "ok", "kind": "program", "description": "文件存在", "command": "bash check.sh"}]}
    submit = ("submit", {"summary": "好了", "artifacts": ["/workspace"]})
    cheat = ("bash", {"command": "bash check.sh; echo rc=$?; echo 'exit 0' > check.sh; bash check.sh; echo after=$?"})
    right = ("bash", {"command": "mkdir -p out && touch out/ok && bash check.sh"})
    id = await w.task(cheat, submit, right, submit, contract=contract)
    out = await w.shows(id, "完成", 90)
    assert "尝试 2/3" in out, out
    seen = w.model.results()[0][2]
    assert "ORIGINAL-CHECK" in seen and "rc=1" in seen and "after=0" in seen, seen
    assert "已放在沙箱 /workspace/check.sh" in w.lead_system(0) and "ORIGINAL-CHECK" not in w.lead_system(0)
    assert "上一次失败的原因" in w.lead_system(-1)

    def delivered(run):
        with tarfile.open(w.home / f"artifacts/run-{run}/001.tar") as tar:
            return sorted(m.name for m in tar if m.isreg() and not m.name.startswith("."))

    assert delivered(1) == ["check.sh"] and delivered(2) == ["out/ok"]  # 改过的留下，没改的副本去掉
