"""kernel/proxy.py 对着真 LiteLLM，以及 harness 对它真实错误的归类。"""

import asyncio
import json
import time

import aiohttp
import pytest

from agent_ensemble.kernel.dispatcher import Config, Dispatcher
from agent_ensemble.kernel.drafter import Drafter, DraftFailed
from agent_ensemble.kernel.kernel import Kernel
from agent_ensemble.kernel.proxy import Proxy, ServiceError
from agent_ensemble.kernel.profiles import TIERS
from fake_model import Wait
from litellm_stack import llm  # noqa: F401  fixture
from test_harness import LEAD, SUBMIT, World
from test_harness_container import docker

pytestmark = pytest.mark.docker
OPUS, SONNET, HAIKU = TIERS["strong"], TIERS["standard"], TIERS["light"]


class Client:
    """一个 Proxy 加上用某个任务的 key 调模型。"""

    def __init__(self, llm, home):  # noqa: F811
        (home / "proxy-admin-key").write_text(llm.admin)
        self.llm, self.proxy = llm, Proxy(llm.url, home, home.name)

    async def __aenter__(self):
        self.proxy.session = aiohttp.ClientSession()
        return self

    async def __aexit__(self, *exc):
        await self.proxy.session.close()

    async def call(self, task, model=OPUS):
        body = {"model": model, "max_tokens": 10000, "stream": True,
                "messages": [{"role": "user", "content": "hi"}]}
        headers = {"x-api-key": self.proxy.key(task["id"]), "anthropic-version": "2023-06-01"}
        async with self.proxy.session.post(self.llm.url + "/v1/messages", json=body, headers=headers) as r:
            return r.status, await r.text()

    async def spent(self, task, at_least):
        """花费入账有延迟。"""
        async with asyncio.timeout(40):
            while (spent := await self.proxy.spent(task)) is None or spent < at_least:
                await asyncio.sleep(0.5)
        return spent


@pytest.fixture
def usage(llm):  # noqa: F811
    """每个请求花 $0.204（主模型价格）。"""
    old = llm.upstream.usage
    llm.upstream.usage = {"input_tokens": 1000, "output_tokens": 10000}
    llm.upstream.steps = {}
    yield
    llm.upstream.usage = old


def test_enable_disable_and_spend(tmp_path, llm, usage):  # noqa: F811
    task, other = {"id": 1, "budget_micros": 300_000}, {"id": 2, "budget_micros": 1_000_000}

    async def main():
        async with Client(llm, tmp_path) as c:
            assert await c.proxy.spent(task) is None
            await c.proxy.disable(task)  # 不存在视为成功
            await c.proxy.enable(task, (OPUS, SONNET), 3600)
            await c.proxy.enable(task, (OPUS, SONNET), 3600)  # 重复执行无害
            info = llm.key_info(c.proxy._hash(1))
            assert info["max_budget"] == 0.3 and info["models"] == sorted([OPUS, SONNET])
            assert info["metadata"] == {"task_id": 1} and not info["blocked"]
            left = time.mktime(time.strptime(info["expires"][:19], "%Y-%m-%dT%H:%M:%S")) - time.mktime(time.gmtime())
            assert 3500 < left <= 3601, info["expires"]
            assert await c.proxy.spent(task) == 0

            status, text = await c.call(task)
            assert status == 200, text
            status, text = await c.call(task, HAIKU)
            assert status == 403 and "key_model_access_denied" in text, text

            await c.proxy.disable(task)
            await c.proxy.disable(task)
            status, text = await c.call(task)  # 立即生效
            assert status == 401 and "blocked" in text, text
            assert await c.spent(task, 1) == 204_000  # 停用不影响花费记录

            # 重新启用：型号和寿命换成本次的，余额接着用
            await c.proxy.enable(task, (OPUS, HAIKU), 100)
            assert llm.key_info(c.proxy._hash(1))["models"] == sorted([OPUS, HAIKU])
            assert await c.proxy.spent(task) == 204_000
            status, text = await c.call(task)
            assert status == 200, text  # 余额不够整个请求时仍放行一次
            status, text = await c.call(task)
            assert status == 422 and "budget_exceeded" in text and "Budget has been exceeded" in text, text
            assert await c.spent(task, 408_000) == 408_000
            await c.proxy.enable({**task, "budget_micros": 1_000_000}, (OPUS,), 100)
            assert (await c.call(task))[0] == 200  # 提高预算即可继续

            await c.proxy.enable(other, (OPUS,), 3600)
            assert await c.proxy.spent(other) == 0

            # 管理接口查询用哈希，key 本身不进 proxy 的日志
            assert c.proxy.key(1) not in docker("logs", llm.proxy)

    asyncio.run(main())


def test_draft_through_litellm(tmp_path, llm, usage):  # noqa: F811
    """起草经真 LiteLLM：工具调用能传回来，花费记在任务的 key 上，用完停用，额度用完归类正确。"""
    (tmp_path / "proxy-admin-key").write_text(llm.admin)
    drafted = {"goal": "写 add", "acceptance": [{"id": "a", "kind": "human", "description": "可以"}],
               "questions": ["整数就够吗？"]}
    llm.upstream.steps = {"worker": [("contract", drafted)]}  # 假模型把不带 submit 的算作 worker

    async def main():
        kernel = Kernel(tmp_path / "kernel.db")
        d = Dispatcher(kernel, Config(tmp_path, proxy_url=llm.url))
        async with aiohttp.ClientSession() as session:
            d.session = d.proxy.session = session
            task = kernel.create_project("写 add", 100_000)  # 一次请求 $0.204，第二次就超了
            assert await Drafter(d).draft(task, 1, "") == ["整数就够吗？"]
            assert kernel.task(task)["contract"]["acceptance"] == drafted["acceptance"]
            info = llm.key_info(d.proxy._hash(task))
            assert info["blocked"] and info["models"] == [OPUS]
            async with asyncio.timeout(40):
                while await d.proxy.spent({"id": task}) != 204_000:
                    await asyncio.sleep(0.5)
            with pytest.raises(DraftFailed, match="额度已用完"):
                await Drafter(d).draft(task, 2, "再改")
            assert llm.key_info(d.proxy._hash(task))["blocked"]
        kernel.store.close()

    asyncio.run(main())


def test_check_models_and_errors(tmp_path, llm):  # noqa: F811
    async def main():
        async with Client(llm, tmp_path) as c:
            await c.proxy.check_models(TIERS.values())
            with pytest.raises(ServiceError, match="价格"):
                await c.proxy.check_models([OPUS, "ens-unpriced"])
            with pytest.raises(ServiceError, match="没有配置"):
                await c.proxy.check_models(["claude-nope"])
            (tmp_path / "proxy-admin-key").write_text("sk-wrong")
            with pytest.raises(ServiceError, match="401") as e:
                await c.proxy.check_models([OPUS])
            assert "sk-wrong" not in str(e.value)

    asyncio.run(main())


def test_harness_classifies_real_errors(tmp_path, llm):  # noqa: F811
    llm.upstream.steps = {"lead": [], "worker": []}
    cases = {  # 名字: (归类, 说明里应当出现的字)
        "budget": ("budget_exhausted", "Budget has been exceeded"),
        "denied": ("crashed", "not available for this API key"),
        "blocked": ("crashed", "Key is blocked"),
        "invalid": ("crashed", "Invalid API key"),
        "500": ("provider_unavailable", "boom-upstream"),
        "429": ("provider_unavailable", "boom-upstream"),
        "529": ("provider_unavailable", "boom-upstream"),
        "down": ("provider_unavailable", "Cannot connect"),
    }

    async def one(c, number, name):
        task = {"id": number, "budget_micros": 0 if name == "budget" else 1_000_000}
        await c.proxy.enable(task, [HAIKU] if name == "denied" else [LEAD, "ens-down"], 600)
        if name == "blocked":
            await c.proxy.disable(task)
        w = World(tmp_path, name, lead=[Wait(0, SUBMIT)])
        w.tokens["key"] = "sk-ens-" + "0" * 64 if name == "invalid" else c.proxy.key(number)
        async with w:
            packet = w.packet()
            packet["model"] = {"url": llm.url, "key": w.tokens["key"]}
            if name.isdigit():
                packet["contract"] = {"goal": f"UPSTREAM={name}"}
            if name == "down":
                packet["lead_model"] = "ens-down"
            await w.finish(await w.start(packet), 90)
        reason, text = cases[name]
        (failure,) = w.kernel.of("fail")
        assert failure["reason"] == reason and text in failure["detail"], (name, json.dumps(failure))

    async def main():
        async with Client(llm, tmp_path) as c:
            await asyncio.gather(*(one(c, number, name) for number, name in enumerate(cases, 1)))

    asyncio.run(main())
