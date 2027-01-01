"""ens up / ens down：真的用 Docker Compose 起全套服务，只有上游模型是假的。"""

import asyncio
import contextlib
import json
import os
import secrets
import shutil
import stat
import subprocess
import sys
import tarfile
import threading
import time
import urllib.request
from pathlib import Path

import pytest
from aiohttp.test_utils import TestServer

from fake_model import Model, Wait
from test_e2e import free_port
from test_harness_container import docker

pytestmark = pytest.mark.docker
ROOT = Path(__file__).parent.parent
PORTS = {"kernel": 8700, "sandbox": 8701, "memory": 8702, "litellm": 4000, "postgres": 5432}
SOCKET = "/var/run/docker.sock"

# 在沙箱里试着连每个服务：直接连，以及经出口代理连
PROBE = """
import os, socket
def dial(host, port):
    try:
        socket.create_connection((host, port), 2).close()
        return True
    except OSError:
        return False
def tunnel(host, port):
    s = socket.create_connection(("ens-proxy", 3128), 5)
    s.sendall(f"CONNECT {host}:{port} HTTP/1.1\\r\\n\\r\\n".encode())
    return b" 200 " in s.recv(200).split(b"\\r\\n")[0] + b" "
print("control", dial("ens-proxy", 3128))
targets = TARGETS
print("tried", len(targets))
print("reached", [t for t in targets if dial(*t)])
print("tunnelled", [t for t in targets if tunnel(*t)])
print("socket", os.path.exists("/var/run/docker.sock"))
"""


class Upstream:
    """假模型服务，监听默认网桥的网关地址，容器里能访问。"""

    def __init__(self):
        self.model = Model()
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        gateway = json.loads(docker("network", "inspect", "bridge"))[0]["IPAM"]["Config"][0]["Gateway"]

        async def serve():
            server = TestServer(self.model.app(), host=gateway)
            await server.start_server()
            return server

        self.server = self.on_loop(serve())
        self.url = str(self.server.make_url("")).rstrip("/")

    def on_loop(self, coroutine):
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result(30)

    def close(self):
        self.on_loop(self.server.close())
        self.loop.call_soon_threadsafe(self.loop.stop)


class Deployment:
    def __init__(self, home: Path, upstream: Upstream | None):
        """upstream 为 None 时用于 mock 模式：环境里的 key 和上游地址都不该被用到。"""
        self.upstream = upstream
        tag = secrets.token_hex(4)
        self.home, self.project, self.scope = home, f"ens-compose-test-{tag}", f"compose-{tag}"
        self.network, self.port = f"ens-control-compose-{tag}", free_port()
        self.key = "sk-ant-test-" + secrets.token_hex(16)
        self.env = {**os.environ, "ENS_HOME": str(home), "ENS_COMPOSE_PROJECT": self.project,
                    "ENS_HARNESS_NETWORK": self.network, "ENS_HARNESS_SCOPE": self.scope,
                    "ENS_KERNEL_PORT": str(self.port), "ANTHROPIC_API_KEY": self.key,
                    "ANTHROPIC_API_BASE": upstream.url if upstream else "http://unused.invalid"}
        self.env.pop("ENS_URL", None)
        self.printed = ""

    def ens(self, *args, stdin=None) -> str:
        done = subprocess.run([sys.executable, "-m", "agent_ensemble.cli", *args], env=self.env, input=stdin,
                              text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=900)
        assert done.returncode == 0, done.stdout[-6000:]
        self.printed += done.stdout
        return done.stdout

    def compose(self, *args) -> str:
        files = ["compose.yaml"] if self.upstream else ["compose.yaml", "compose.mock.yaml"]
        done = subprocess.run(["docker", "compose", "--env-file", str(self.home / "compose.env"),
                               *[a for f in files for a in ("-f", str(ROOT / "deploy" / f))], *args],
                              env=self.env, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=600)
        assert done.returncode == 0, done.stdout[-6000:]
        return done.stdout

    def containers(self) -> dict[str, dict]:
        """compose 里各服务的 inspect 结果。"""
        ids = docker("ps", "-aq", "--filter", f"label=com.docker.compose.project={self.project}").split()
        found = json.loads(docker("inspect", *ids)) if ids else []
        return {c["Config"]["Labels"]["com.docker.compose.service"]: c for c in found}

    def harnesses(self) -> list[str]:
        return docker("ps", "-aq", "--filter", f"label=ens.harness={self.scope}").split()

    def sandboxes(self) -> list[str]:
        import sqlite3
        db = sqlite3.connect(self.home / "kernel" / "kernel.db")
        mine = f"-{db.execute('SELECT id FROM instance').fetchone()[0]}-"
        db.close()
        rows = docker("ps", "-a", "--filter", "label=ens.managed", "--format", "{{.ID}} {{.Labels}}")
        return [r.split()[0] for r in rows.splitlines() if mine in r]

    def spend(self) -> str:
        """LiteLLM 库里记的花费。"""
        return self.compose("exec", "-T", "postgres", "psql", "-U", "postgres", "-d", "litellm", "-tAc",
                            'SELECT token, spend FROM "LiteLLM_VerificationToken" ORDER BY token').strip()

    def until(self, check, timeout=120):
        end = time.monotonic() + timeout
        while not (value := check()):
            assert time.monotonic() < end, "等待超时：" + self.ens("status", "T1")
            time.sleep(0.5)
        return value

    def remove(self):
        if (self.home / "compose.env").exists():
            self.ens("down")
            self.compose("down", "-v", "--remove-orphans")
        for id in self.harnesses():
            docker("rm", "-f", "-v", id)
        docker("network", "rm", self.network, check=False)


@contextlib.contextmanager
def deployed(home: Path, upstream: Upstream | None):
    try:
        docker("compose", "version")
    except (OSError, subprocess.SubprocessError):
        pytest.skip("没有 Docker 或 Docker Compose")
    d = Deployment(home, upstream)
    try:
        yield d
    finally:
        try:
            d.remove()
        finally:
            shutil.rmtree(d.home, ignore_errors=True)


@pytest.fixture
def deployment(tmp_path):
    upstream = Upstream()
    try:
        with deployed(tmp_path / "home", upstream) as d:
            yield d
    finally:
        upstream.close()


@pytest.fixture
def mock_deployment(tmp_path):
    with deployed(tmp_path / "home", None) as d:
        yield d


def check_isolation(d: Deployment, services: dict[str, dict]) -> None:
    assert set(services) == set(PORTS)
    published = {n: c["HostConfig"]["PortBindings"] for n, c in services.items() if c["HostConfig"]["PortBindings"]}
    assert published == {"kernel": {"8700/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(d.port)}]}}
    assert [n for n, c in services.items() if any(m["Source"] == SOCKET for m in c["Mounts"])] == ["sandbox"]
    networks = {n: set(c["NetworkSettings"]["Networks"]) for n, c in services.items()}
    assert networks["postgres"] == {f"{d.project}_db"}
    assert {n for n, nets in networks.items() if nets & networks["postgres"]} == {"postgres", "litellm"}
    assert json.loads(docker("network", "inspect", d.network))[0]["Internal"]
    for name in ("kernel", "sandbox", "memory"):
        assert services[name]["Config"]["User"] == f"{os.getuid()}:{os.getgid()}", name


def check_files(d: Deployment) -> None:
    for path in [d.home, *d.home.rglob("*")]:
        assert path.lstat().st_uid == os.getuid(), path
    for path in [d.home, d.home / "secrets", d.home / "kernel", d.home / "artifacts"]:
        assert stat.S_IMODE(path.stat().st_mode) == 0o700, path
    for path in [d.home / "token", d.home / "compose.env", *(d.home / "secrets").iterdir()]:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600, path


def check_web(d: Deployment, mode: str) -> None:
    """镜像里带着静态页面；ens web 的链接能登录，仪表盘标明是否模拟。"""
    base = f"http://127.0.0.1:{d.port}"
    code = d.ens("web", "--no-open").split("/login#")[1].split()[0]
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    assert "ens web" in opener.open(base + "/", timeout=10).read().decode()
    assert "dashboardPage" in opener.open(base + "/static/dashboard.js", timeout=10).read().decode()
    login = urllib.request.Request(base + "/login", data=json.dumps({"code": code}).encode(),
                                   headers={"Origin": base, "Content-Type": "application/json"})
    cookie = opener.open(login, timeout=10).headers["Set-Cookie"].split(";")[0]
    page = urllib.request.Request(base + "/v1/dashboard", headers={"Cookie": cookie})
    assert json.load(opener.open(page, timeout=10))["mode"] == mode


def key_holders(d: Deployment) -> set[str]:
    """inspect 结果或进程环境里出现上游 key 的容器。"""
    found = set()
    for name, c in d.containers().items():
        env = docker("exec", c["Id"], "cat", "/proc/1/environ", check=False)
        if d.key in json.dumps(c) + env:
            found.add(name)
    for id in d.harnesses() + d.sandboxes():
        if d.key in docker("inspect", id) + docker("logs", id, check=False):
            found.add(id)
    return found


def test_compose(deployment):
    d = deployment
    d.ens("up")
    services = d.containers()
    check_isolation(d, services)
    check_web(d, "real")
    d.ens("up")  # 重复执行什么也不重建
    assert {n: c["Id"] for n, c in d.containers().items()} == {n: c["Id"] for n, c in services.items()}

    # 一个完整的任务：在沙箱里探测各服务，交付，人工验收，取回
    targets = list(PORTS.items())
    for name, c in services.items():
        targets += [(n["IPAddress"], PORTS[name]) for n in c["NetworkSettings"]["Networks"].values()]
        targets += [(n["Gateway"], d.port) for n in c["NetworkSettings"]["Networks"].values() if n["Gateway"]]
    probe = PROBE.replace("TARGETS", repr(targets))
    d.upstream.model.steps["lead"] = [
        ("write_file", {"path": "/workspace/probe.py", "content": probe}),
        ("bash", {"command": "python probe.py && mkdir -p out && echo hi > out/a.txt"}),
        Wait(8, ("submit", {"summary": "做好了", "artifacts": ["/workspace/out"]}))]
    contract = {"goal": "写一个文件", "acceptance": [
        {"id": "t", "kind": "program", "description": "文件存在", "command": "test -f out/a.txt"},
        {"id": "h", "kind": "human", "description": "内容对"}]}
    d.ens("new", "写一个文件", "--budget", "1")
    d.ens("contract", "T1", "--set", "-", stdin=json.dumps(contract))
    d.ens("approve", "T1", "--yes")
    d.until(lambda: any(name.endswith("bash") for name, *_ in d.upstream.model.results()))
    assert d.harnesses() and d.sandboxes()
    assert key_holders(d) == {"litellm"}
    ((_, failed, output),) = [r for r in d.upstream.model.results() if r[0].endswith("bash")]
    assert not failed and "control True" in output and f"tried {len(targets)}" in output, output
    assert "reached []" in output and "tunnelled []" in output and "socket False" in output, output
    d.until(lambda: "待你判定" in d.ens("status", "T1"))
    d.ens("accept", "T1", "--yes")
    d.ens("fetch", "T1", str(d.home.parent / "got"))
    assert (d.home.parent / "got" / "out" / "a.txt").read_text() == "hi\n"
    with tarfile.open(d.home / "artifacts" / "run-1" / "001.tar") as tar:
        assert any(n.endswith("a.txt") for n in tar.getnames())
    assert any(d.upstream.model.requests[0]["headers"].get(h) == d.key for h in ("x-api-key", "X-Api-Key"))
    d.until(lambda: not d.harnesses() and not d.sandboxes())

    def settled():
        first = d.ens("status", "T1"), d.spend()
        time.sleep(11)  # 花费入账和读取各有几秒延迟
        second = d.ens("status", "T1"), d.spend()
        return second if first == second and "花费 $0.0000 " not in second[0] else None
    before = d.until(settled)
    assert "完成" in before[0].split("\n")[0]
    check_files(d)

    d.compose("restart")
    d.compose("up", "-d", "--wait")
    assert (d.ens("status", "T1"), d.spend()) == before

    d.ens("down")
    assert not d.containers() and not d.harnesses() and not d.sandboxes()
    assert not docker("network", "ls", "-q", "--filter", f"name={d.network}").strip()
    check_files(d)

    # 再次启动，顺便换 key
    old, d.key = d.key, "sk-ant-new-" + secrets.token_hex(16)
    d.env["ANTHROPIC_API_KEY"] = d.key
    d.ens("up", "--key")
    assert (d.ens("status", "T1"), d.spend()) == before
    assert key_holders(d) == {"litellm"}
    stored = {p.name for p in d.home.rglob("*") if p.is_file() and d.key.encode() in p.read_bytes()}
    assert stored == {"anthropic-api-key", "litellm.env"}
    logs = d.compose("logs")
    assert not any(k in text for k in (old, d.key) for text in (d.printed, logs))

    # 任务执行中停止：内核自己清理干净；内核已经没了，则由 down 清
    def running():
        return d.harnesses() and d.sandboxes()
    d.upstream.model.steps["lead"] = [Wait(300, "没用")]
    d.ens("new", "停止时还在跑", "--budget", "1")
    d.ens("contract", "T2", "--set", "-", stdin=json.dumps(contract))
    d.ens("approve", "T2", "--yes")
    d.until(running)
    assert "内核没清理完" not in d.ens("down")
    assert not d.containers() and not d.harnesses() and not d.sandboxes()

    d.upstream.model.steps["lead"] = [Wait(300, "没用")]
    d.ens("up")
    d.until(running)
    docker("kill", d.containers()["kernel"]["Id"])
    assert "内核没清理完" in d.ens("down")
    assert not d.containers() and not d.harnesses() and not d.sandboxes()
    assert not docker("network", "ls", "-q", "--filter", f"name={d.network}").strip()


def test_mock(mock_deployment):
    """README 里的示例：用真实的 ens up --mock 走完，第一次验收不通过，第二次通过。"""
    d, note = mock_deployment, "mock：模型是假的，花费是模拟的"
    assert note in d.ens("up", "--mock")
    services = d.containers()
    assert set(services) == {*PORTS, "mock"}
    published = {n: c["HostConfig"]["PortBindings"] for n, c in services.items() if c["HostConfig"]["PortBindings"]}
    assert published == {"kernel": {"8700/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(d.port)}]}}
    networks = {n: set(c["NetworkSettings"]["Networks"]) for n, c in services.items()}
    assert networks["mock"] == {f"{d.project}_mock"}
    assert {n for n, nets in networks.items() if nets & networks["mock"]} == {"mock", "litellm"}

    check_web(d, "mock")
    assert note in d.ens("new", "写一个 add 函数", "--budget", "5")
    drafted = d.ens("draft", "T1")
    assert note in drafted and "【mock 示例】" in drafted and "test_add.py" in drafted
    d.ens("approve", "T1", "--yes")
    d.until(lambda: "待你判定" in d.ens("status", "T1"), timeout=300)
    status = d.ens("status", "T1")
    first, second = status.split("  Run 1：")[1].split("  Run 2：")
    assert status.startswith(note), status
    assert "验收 [tests] 不通过" in first and "验收 [tests] 通过" in second.split("历史")[0], status
    d.ens("accept", "T1", "--yes")
    d.ens("fetch", "T1", str(d.home.parent / "got"))
    assert "return a + b" in (d.home.parent / "got" / "add.py").read_text()
    d.until(lambda: "花费 $0.0000 " not in d.ens("status", "T1"))  # 花费入账有延迟
    assert "完成" in d.ens("status", "T1").splitlines()[1]

    # 真实的 key 没有被读进任何地方；换模式启动被拒绝，什么也不变
    assert not (d.home / "secrets" / "anthropic-api-key").exists()
    assert not any(d.key.encode() in p.read_bytes() for p in d.home.rglob("*") if p.is_file())
    assert not key_holders(d) and d.key not in d.printed + d.compose("logs")
    refused = subprocess.run([sys.executable, "-m", "agent_ensemble.cli", "up"], env=d.env, text=True,
                             capture_output=True, timeout=60)
    assert refused.returncode and "ENS_HOME" in refused.stderr
    assert {n: c["Id"] for n, c in d.containers().items()} == {n: c["Id"] for n, c in services.items()}

    d.ens("down")
    assert not d.containers() and not d.harnesses() and not d.sandboxes()
    assert not docker("network", "ls", "-q", "--filter", f"name={d.network}").strip()
    assert not docker("network", "ls", "-q", "--filter", f"name={d.project}_").strip()
