"""模型评判走通一次真 Docker：真沙箱服务、真验收容器、真评判容器，模型和 proxy 是假的。"""

import asyncio
import hashlib
import io
import json
import secrets
import tarfile

import aiohttp
import pytest
from aiohttp.test_utils import TestServer

from agent_ensemble.kernel.dispatcher import Config, Dispatcher
from agent_ensemble.kernel.kernel import Kernel
from agent_ensemble.kernel.server import JUDGE, make_app
from agent_ensemble.kernel.states import State
from agent_ensemble.memory import server as memory
from agent_ensemble.sandbox.harness import DockerHarness
from agent_ensemble.sandbox.server import make_app as sandbox_app
from fake_model import Model
from test_acceptance import Mine
from test_dispatcher import HUMAN, Proxy
from test_harness_container import docker, images, labelled, names  # noqa: F401  fixture
from test_judge import BACKED, INJECT, PATH, opinion, reading, structure, submits

pytestmark = pytest.mark.docker


class Billed(Model):
    """请求记到 key 的花费上；记下评判容器当时的样子。"""

    def __init__(self, proxy, scope, **script):
        super().__init__(**script)
        self.proxy, self.scope, self.seen = proxy, scope, []

    async def messages(self, request):
        key = self.proxy.keys[request.headers["x-api-key"]]
        assert not key["blocked"]
        key["spend"] += 0.01
        if not self.seen:
            self.seen = [json.loads(docker("inspect", n))[0] for n in labelled(self.scope)]
        return await super().messages(request)


def test_judging_in_real_containers(tmp_path, names):
    scope, network = names
    value = {"items": [opinion("backed", quote="接口支持分页")], "notes": ""}
    acceptance = [{"id": "p", "kind": "program", "description": "有文件", "command": "test -f a.txt"}, BACKED]

    async def main():
        kernel = Kernel(tmp_path / "kernel.db")
        proxy, provider = Proxy(), Mine(f"check-{kernel.instance}-")
        model = Billed(proxy, scope, judge=reading(submits(value)))
        admin = {n: secrets.token_urlsafe(32) for n in ("sandbox", "memory")}
        for name, token in admin.items():
            (tmp_path / f"{name}-admin-token").write_text(token)
        (tmp_path / "proxy-admin-key").write_text(proxy.admin)
        harness = DockerHarness(network=network, scope=scope)
        await harness.ensure_network()
        gateway = json.loads(docker("network", "inspect", network))[0]["IPAM"]["Config"][0]["Gateway"]
        apps = (sandbox_app(provider, admin["sandbox"], tmp_path / "commands.jsonl", harness),
                memory.make_app(admin["memory"], tmp_path / "memory.db"), proxy.app(), model.app())
        servers = [TestServer(a, host=gateway) for a in apps]
        for server in servers:
            await server.start_server()
        urls = [str(s.make_url("")).rstrip("/") for s in servers]
        config = Config(
            tmp_path, sandbox_url=urls[0], memory_url=urls[1], proxy_url=urls[2], harness_sandbox_url=urls[0],
            harness_memory_url=urls[1], harness_model_url=urls[3], interval=0.1, spend_interval=0.5)
        dispatcher = Dispatcher(kernel, config)
        service = TestServer(make_app(kernel, HUMAN, dispatcher), host=gateway)
        await service.start_server()
        config.harness_kernel_url = str(service.make_url("")).rstrip("/")
        try:
            task = kernel.create_project("写结论", 5_000_000)
            kernel.approve(task, kernel.set_contract(task, {"goal": "写结论", "acceptance": acceptance}))
            run = kernel.start_run(task)
            out = io.BytesIO()
            with tarfile.open(fileobj=out, mode="w") as tar:
                info = tarfile.TarInfo(PATH)
                info.size, info.mode = len(INJECT.encode()), 0o644
                tar.addfile(info, io.BytesIO(INJECT.encode()))
            folder = tmp_path / "artifacts" / f"run-{run}"
            folder.mkdir(parents=True)
            (folder / "001.tar").write_bytes(out.getvalue())
            kernel.submit(run, {"summary": "做完了", "artifacts": [{
                "path": "/workspace", "dir": True, "file": "001.tar",
                "sha256": hashlib.sha256(out.getvalue()).hexdigest()}]})
            dispatcher.wake.set()

            def found():
                return [e for e in kernel.task(task)["events"] if e["kind"] in ("judged", "judge_failed")]

            judge = service.app[JUDGE]
            async with asyncio.timeout(120):
                while not found() or judge.jobs or judge.closing or labelled(scope) or await provider.list():
                    await asyncio.sleep(0.2)
            (event,) = found()
            assert event["kind"] == "judged", event
            assert event["data"]["opinions"]["backed"]["verdict"] == "pass", event
            assert event["data"]["cost_micros"] == 30_000
            assert kernel.task(task)["state"] == State.ACCEPTING
            structure(model)
            assert not judge.tokens and all(k["blocked"] for k in proxy.keys.values())
            # 一次性容器：harness 镜像，只在内部网络上，没有挂载
            (box,) = model.seen
            assert box["Config"]["Image"].startswith("ens-harness"), box["Config"]["Image"]
            assert list(box["NetworkSettings"]["Networks"]) == [network] and not box["Mounts"]
        finally:
            await service.close()
            kernel.store.close()
            for box in await provider.list():
                await provider.destroy(box.id)
            for server in servers:
                await server.close()

    asyncio.run(asyncio.wait_for(main(), 150))
