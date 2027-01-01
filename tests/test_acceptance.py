"""验收全程配真沙箱服务、真验收容器和真沙箱容器，内核只开验收接口，产物由测试直接写入。"""

import asyncio
import hashlib
import io
import json
import secrets
import tarfile
from contextlib import asynccontextmanager
from dataclasses import replace

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from agent_ensemble.kernel import verifier, verify_api
from agent_ensemble.kernel.dispatcher import Config, Dispatcher
from agent_ensemble.kernel.kernel import Kernel
from agent_ensemble.kernel.profiles import PROFILES
from agent_ensemble.kernel.states import State
from agent_ensemble.sandbox.docker import DockerProvider
from agent_ensemble.sandbox.harness import DockerHarness
from agent_ensemble.sandbox.server import SERVICE, make_app
from sandbox_conformance import build_marked, remove_images
from test_harness_container import docker, images, labelled, names  # noqa: F401  fixture

pytestmark = pytest.mark.docker


@pytest.fixture(autouse=True)
def stack(names):
    """本次测试独有的 harness 标签和内部网络；验收容器经网桥网关访问内核和沙箱服务。"""
    global SCOPE, NETWORK
    SCOPE, NETWORK = names


class Mine(DockerProvider):
    """只看得见本测试的沙箱，服务的到期清理碰不到别人的。"""

    def __init__(self, prefix):
        super().__init__()
        self.prefix = prefix

    async def list(self):
        return [i for i in await super().list() if i.run_id.startswith(self.prefix)]


class World:
    def __init__(self, home, kernel, checker, provider):
        self.home, self.kernel, self.verifier, self.provider = home, kernel, checker, provider

    def submit(self, items, files, artifacts, *, env=None, network=False, rebuild=None):
        """批准契约，开一次 Run，把 artifacts（名字 -> 内容或链接目标）当作 /workspace 交付。"""
        task = self.kernel.create_project("g", 1_000_000, max_attempts=1)
        acceptance = [{"id": i, "kind": "program", "description": i, "command": c} for i, c in items.items()]
        version = self.kernel.set_contract(
            task, {"goal": "g", "acceptance": acceptance, "check_files": files, "check_network": network})
        self.kernel.approve(task, version, check_env=env)
        if rebuild:  # 批准之后、验收之前
            rebuild()
        run = self.kernel.start_run(task)
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w") as tar:
            for name, value in artifacts.items():
                info = tarfile.TarInfo(name)
                if isinstance(value, bytes):
                    info.size, info.mode = len(value), 0o644
                    tar.addfile(info, io.BytesIO(value))
                else:  # ("sym", 目标) 或 ("dir", 权限)
                    kind, arg = value
                    if kind == "sym":
                        info.type, info.linkname = tarfile.SYMTYPE, arg
                    else:
                        info.type, info.mode = tarfile.DIRTYPE, arg
                    tar.addfile(info)
        directory = self.home / "artifacts" / f"run-{run}"
        directory.mkdir(parents=True)
        (directory / "001.tar").write_bytes(out.getvalue())
        item = {"path": "/workspace", "dir": True, "file": "001.tar",
                "sha256": hashlib.sha256(out.getvalue()).hexdigest()}
        self.kernel.submit(run, {"artifacts": [item]})
        return task

    async def verdict(self, task):
        async with asyncio.timeout(90):
            while self.kernel.task(task)["state"] == State.ACCEPTING:
                await asyncio.sleep(0.1)
        data = self.kernel.task(task)["events"][-1]["data"]
        return self.kernel.task(task)["state"], data["results"], data["evidence"]


@asynccontextmanager
async def world(home):
    kernel = Kernel(home / "kernel.db")
    provider = Mine(f"check-{kernel.instance}-")
    admin = secrets.token_urlsafe(32)
    (home / "sandbox-admin-token").write_text(admin)
    harness = DockerHarness(network=NETWORK, scope=SCOPE)
    await harness.ensure_network()
    gateway = json.loads(docker("network", "inspect", NETWORK))[0]["IPAM"]["Config"][0]["Gateway"]
    server = TestServer(make_app(provider, admin, home / "commands.jsonl", harness), host=gateway)
    await server.start_server()
    url = str(server.make_url("")).rstrip("/")
    dispatcher = Dispatcher(kernel, Config(home, sandbox_url=url, harness_sandbox_url=url, interval=0.1))
    dispatcher.session = aiohttp.ClientSession()  # 只用它调用服务，不启动调度
    checker = verifier.Verifier(dispatcher)
    app = web.Application()
    app[verify_api.VERIFIER] = checker
    app.add_routes(verify_api.routes)
    api = TestServer(app, host=gateway)
    await api.start_server()
    dispatcher.config.harness_kernel_url = str(api.make_url("")).rstrip("/")
    await checker.start()
    try:
        yield World(home, kernel, checker, provider)
        async with asyncio.timeout(60):
            while checker.jobs or checker.destroying or await provider.list() or labelled(SCOPE):
                await asyncio.sleep(0.1)
        assert not checker.tokens and not server.app[SERVICE].groups and not server.app[SERVICE].ledger
    finally:
        await checker.stop()
        for box in await provider.list():
            await provider.destroy(box.id)
        await dispatcher.session.close()
        await api.close()
        await server.close()
        kernel.store.close()


TEST = {"tests/test_a.py": "def test_a():\n    assert open('out/a.txt').read() == 'hi'\n"}
PYTEST = "python3 -m pytest -q -p no:cacheprovider tests/test_a.py"


def test_pass_fail_and_tampered_tests(tmp_path):
    async def main():
        async with world(tmp_path) as w:
            good = w.submit({"t": PYTEST}, TEST, {"out/a.txt": b"hi"})
            bad = w.submit({"t": PYTEST}, TEST, {"out/a.txt": b"no"})
            # 执行者改了测试，还塞了字节码目录
            cheat = w.submit({"t": PYTEST}, TEST, {
                "out/a.txt": b"no", "tests/test_a.py": b"def test_a():\n    pass\n",
                "tests/__pycache__/junk.pyc": b"junk"})
            assert (await w.verdict(good))[:2] == (State.DONE, {"t": True})
            for task in (bad, cheat):
                state, results, evidence = await w.verdict(task)
                assert (state, results) == (State.FAILED, {"t": False}), evidence
                assert evidence["t"]["exit_code"] == 1 and "assert" in evidence["t"]["stdout"]

    asyncio.run(main())


def test_items_do_not_affect_each_other(tmp_path):
    async def main():
        async with world(tmp_path) as w:
            task = w.submit({"wreck": "cat out/a.txt && rm -rf /workspace/out && echo x > /workspace/mine",
                             "after": "test -f out/a.txt && ! test -e mine"}, {}, {"out/a.txt": b"hi"})
            state, results, evidence = await w.verdict(task)
            assert (state, results) == (State.DONE, {"wreck": True, "after": True}), evidence

    asyncio.run(main())


def test_check_files_replace_whatever_is_in_the_way(tmp_path):
    files = {"tests/run.sh": "echo real-run\n", "data/x/y.txt": "real-y\n", "locked/z": "real-z\n",
             "top": "real-top\n"}
    artifacts = {
        "tests/run.sh/inner": b"fake",                # 同名的是目录
        "elsewhere/x/y.txt": b"fake",
        "data": ("sym", "elsewhere"),                  # 路径中间是链接
        "locked/z": b"fake", "locked": ("dir", 0o500),  # 目录不可写
        "top": ("sym", "elsewhere/x/y.txt"),           # 同名的是链接
    }

    async def main():
        async with world(tmp_path) as w:
            task = w.submit({"t": "bash tests/run.sh && cat data/x/y.txt locked/z top elsewhere/x/y.txt"
                                  " && ! test -L data && ! test -L top"}, files, artifacts)
            state, results, evidence = await w.verdict(task)
            assert state == State.DONE, w.kernel.task(task)["events"][-1]["data"]

    asyncio.run(main())


def test_probe_finds_items_that_pass_without_artifacts(tmp_path):
    async def main():
        async with world(tmp_path) as w:
            items = [{"id": i, "kind": "program", "description": i, "command": c} for i, c in (
                ("always", "true"), ("needs", "test -e out/a.txt && bash check.sh"), ("file", "bash check.sh"))]
            contract = {"goal": "g", "acceptance": items, "check_files": {"check.sh": "exit 0\n"}}
            env = await w.verifier.freeze(contract, "coding")
            assert env["image"].startswith("sha256:") and env["egress"] == []
            runs = {}
            assert await w.verifier.probe(contract, env, runs=runs) == ["always", "file"]
            assert {k: [ok for ok, _ in v] for k, v in runs.items()} == {
                "always": [True, True], "needs": [False, False], "file": [True, True]}

    asyncio.run(main())


def test_the_frozen_image_is_used_after_a_rebuild(tmp_path, monkeypatch):
    tag = f"ens-test-accept:{secrets.token_hex(6)}"
    monkeypatch.setitem(PROFILES, "coding", replace(PROFILES["coding"], image=tag))
    built = []

    async def main():
        async with world(tmp_path) as w:
            env = await w.verifier.freeze({}, "coding")
            built.append(env["image"])
            assert env["image_name"] == tag
            check = {"v": "grep -qx v1 /marker && test -f out/a.txt"}
            task = w.submit(check, {}, {"out/a.txt": b"hi"}, env=env, rebuild=lambda: build_marked(tag, "v2"))
            assert (await w.verdict(task))[:2] == (State.DONE, {"v": True})
            assert (await w.verifier.freeze({}, "coding"))["image"] != env["image"]
            built.append((await w.verifier.freeze({}, "coding"))["image"])

    try:
        build_marked(tag, "v1")
        asyncio.run(main())
    finally:
        remove_images(tag, *built)


# 连出口代理发 CONNECT：白名单之外的域名回 403，之内的不是 403（能不能连上取决于宿主机的网络）
ONLINE = """
import socket
def status(host):
    with socket.create_connection(("ens-proxy", 3128), 10) as s:
        s.sendall(f"CONNECT {host}:443 HTTP/1.1\\r\\nHost: {host}:443\\r\\n\\r\\n".encode())
        return s.recv(100).split()[1]
assert status("example.com") == b"403"
assert status("pypi.org") != b"403"
"""
OFFLINE = 'test "$(ls /sys/class/net)" = lo && ! getent hosts ens-proxy && test -z "$HTTPS_PROXY"'


def test_checks_are_offline_unless_the_contract_says_otherwise(tmp_path):
    async def main():
        async with world(tmp_path) as w:
            for network, expected in ((False, {"off": True, "on": False}), (True, {"off": False, "on": True})):
                env = await w.verifier.freeze({"check_network": network}, "coding")
                assert env["egress"] == (list(PROFILES["coding"].egress) if network else [])
                task = w.submit({"off": OFFLINE, "on": "python3 online.py"}, {"online.py": ONLINE},
                                {"a": b""}, env=env, network=network)
                state, results, evidence = await w.verdict(task)
                assert (state, results) == (State.FAILED, expected), evidence

    asyncio.run(main())


def test_hostile_commands_do_not_hang(tmp_path, monkeypatch):
    monkeypatch.setattr(verifier, "COMMAND_TIMEOUT", 5)
    kill = ("for p in /proc/[0-9]*; do grep -q '^/bin/sleep' $p/cmdline 2>/dev/null"
            " && kill ${p#/proc/}; done; sleep 3")

    async def main():
        async with world(tmp_path) as w:
            w.verifier.config.retry_base = 0.1
            bomb = w.submit({"bomb": "f(){ f|f& }; f; sleep 60", "ok": "true"}, {}, {"a": b""})
            broken = w.submit({"kill": kill}, {}, {"a": b""})
            state, results, evidence = await w.verdict(bomb)
            assert (state, results) == (State.FAILED, {"bomb": False, "ok": True}), evidence
            state, results, evidence = await w.verdict(broken)
            assert state == State.FAILED and "3 次" in evidence["kill"]["note"], evidence

    asyncio.run(main())


def test_the_verifier_container_is_locked_down_and_replaced_if_killed(tmp_path):
    """验收途中强杀容器：换一个重新做完。容器里只有受限凭证，环境和启动参数里什么都没有。"""

    async def main():
        async with world(tmp_path) as w:
            w.verifier.config.retry_base = 0.1
            task = w.submit({"slow": "test -f out/a.txt && sleep 8"}, {}, {"out/a.txt": b"hi"})
            async with asyncio.timeout(60):
                while not (await w.provider.list() and labelled(SCOPE)):
                    await asyncio.sleep(0.1)
            (first,) = labelled(SCOPE)
            seen = docker("inspect", first)
            (info,) = json.loads(seen)
            host = info["HostConfig"]
            assert host["ReadonlyRootfs"] and info["Config"]["User"] == "1000:1000" and host["CapDrop"] == ["ALL"]
            assert list(info["NetworkSettings"]["Networks"]) == [NETWORK] and not info["Mounts"]
            assert json.loads(docker("network", "inspect", NETWORK))[0]["Internal"]
            job, = w.verifier.tokens.values()
            admin = (tmp_path / "sandbox-admin-token").read_text()
            assert not any(secret in seen for secret in (job.token, job.sandbox_token, admin))
            await asyncio.sleep(1)  # 让检查跑起来
            docker("kill", first)
            state, results, evidence = await w.verdict(task)
            assert (state, results) == (State.DONE, {"slow": True}), evidence

    asyncio.run(main())


def test_get_tells_directories_from_files(tmp_path):
    async def main():
        from sandbox_conformance import box, sh

        provider = DockerProvider()
        async with box(provider, image="ens-coding:dev") as id:
            await sh(provider, id, "mkdir d && echo 1 > d/d")
            assert (await provider.get(id, "/workspace/d", 1 << 20)).is_dir
            assert not (await provider.get(id, "/workspace/d/d", 1 << 20)).is_dir

    asyncio.run(main())
