"""前台全程联调：三个服务是独立进程，harness、LiteLLM 和 Postgres 是真容器，只有上游模型是假的。"""

import json

import aiohttp
import pytest

from litellm_stack import llm  # noqa: F401  fixture
from test_e2e import World, scenario
from test_harness_container import docker, images, names  # noqa: F401  fixture

pytestmark = pytest.mark.docker
# 前台空闲 3 秒就释放（默认 300 秒，没有环境变量可调）
KERNEL = """
from dataclasses import replace
from agent_ensemble.kernel.dispatcher import Config
original = Config.from_env.__func__
Config.from_env = classmethod(lambda cls, *a: replace(original(cls, *a), front_idle=3))
from agent_ensemble.cli import main
main()
"""


@pytest.fixture(autouse=True)
def short_idle(monkeypatch):
    original = World.up

    async def up(self, name):
        if name != "kernel":
            return await original(self, name)
        await original(self, name, ["-c", KERNEL, "serve"])

    monkeypatch.setattr(World, "up", up)


@scenario
async def test_front_talks_again_after_release(w):
    w.model.steps["front"] = ["记住了，暗号是蓝色", "暗号是蓝色"]
    url = f"http://127.0.0.1:{w.env['ENS_KERNEL_PORT']}"
    headers = {"Authorization": f"Bearer {(w.home / 'token').read_text().strip()}"}
    async with aiohttp.ClientSession(headers=headers) as client:
        async def human(method, path, **kw):
            async with client.request(method, url + path, **kw) as r:
                assert r.status == 200, await r.text()
                return await r.json()

        async def replies(count):
            found = (await human("GET", f"/v1/projects/{root}/messages"))["messages"]
            texts = [m["text"] for m in found if m["sender"] == "front"]
            return texts if len(texts) >= count else None

        async def released():
            return not w.harnesses()

        root = (await human("POST", "/v1/projects", json={"name": "聊天", "budget_micros": 5_000_000}))["root"]["id"]
        await human("POST", f"/v1/projects/{root}/messages", json={"text": "记一下暗号：蓝色"})
        assert await w.until(lambda: replies(1), 90) == ["记住了，暗号是蓝色"]
        (first,) = w.harnesses()
        assert not w.sandboxes()
        await w.until(released)
        await human("POST", f"/v1/projects/{root}/messages", json={"text": "暗号是什么？"})
        assert (await w.until(lambda: replies(2), 90))[-1] == "暗号是蓝色"
        assert first not in w.harnesses()
        front = [r for r in w.model.requests if r["who"] == "front"]
        history = json.dumps(front[-1]["body"]["messages"], ensure_ascii=False)
        assert all(t in history for t in ("记一下暗号", "记住了，暗号是蓝色", "暗号是什么"))
        assert w.key(root) not in (w.home / "log").read_text() + docker("logs", w.llm.proxy)
        await human("POST", f"/v1/tasks/{root}/cancel", json={})
