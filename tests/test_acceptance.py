"""验收程序配真沙箱服务和真沙箱容器，产物由测试直接写入。"""

import asyncio
import hashlib
import io
import secrets
import subprocess
import tarfile
from contextlib import asynccontextmanager

import aiohttp
import pytest
from aiohttp.test_utils import TestServer

from agent_ensemble.kernel import verifier
from agent_ensemble.kernel.dispatcher import Config, Dispatcher
from agent_ensemble.kernel.kernel import Kernel
from agent_ensemble.kernel.states import State
from agent_ensemble.sandbox.docker import DockerProvider
from agent_ensemble.sandbox.server import make_app

pytestmark = pytest.mark.docker


@pytest.fixture(scope="module", autouse=True)
def image():
    try:
        subprocess.run(["docker", "image", "inspect", "ens-coding:dev"], capture_output=True, check=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        pytest.skip("没有 ens-coding:dev")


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

    def submit(self, items, files, artifacts, *, approve=True):
        """批准契约，开一次 Run，把 artifacts（名字 -> 内容或链接目标）当作 /workspace 交付。"""
        task = self.kernel.create_project("g", 1_000_000, max_attempts=1)
        acceptance = [{"id": i, "kind": "program", "description": i, "command": c} for i, c in items.items()]
        version = self.kernel.set_contract(
            task, {"goal": "g", "acceptance": acceptance, "check_files": files})
        self.kernel.approve(task, version)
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
    server = TestServer(make_app(provider, admin, home / "commands.jsonl"))
    await server.start_server()
    dispatcher = Dispatcher(kernel, Config(home, sandbox_url=str(server.make_url("")).rstrip("/"), interval=0.1))
    dispatcher.session = aiohttp.ClientSession()  # 只用它调用服务，不启动调度
    checker = verifier.Verifier(dispatcher)
    await checker.start()
    try:
        yield World(home, kernel, checker, provider)
        async with asyncio.timeout(60):
            while checker.jobs or checker.destroying or await provider.list():
                await asyncio.sleep(0.1)
    finally:
        await checker.stop()
        for box in await provider.list():
            await provider.destroy(box.id)
        await dispatcher.session.close()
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
            assert await w.verifier.probe(contract, "coding") == ["always", "file"]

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


def test_get_tells_directories_from_files(tmp_path):
    async def main():
        from sandbox_conformance import box, sh

        provider = DockerProvider()
        async with box(provider, image="ens-coding:dev") as id:
            await sh(provider, id, "mkdir d && echo 1 > d/d")
            assert (await provider.get(id, "/workspace/d", 1 << 20)).is_dir
            assert not (await provider.get(id, "/workspace/d/d", 1 << 20)).is_dir

    asyncio.run(main())
