"""订阅网关：真实的网关应用配假上游。不需要 Docker。"""

import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from agent_ensemble import gateway
from agent_ensemble.kernel.profiles import TIERS
from agent_ensemble.kernel.proxy import Proxy, ServiceError

OPUS, SONNET, HAIKU = TIERS["strong"], TIERS["standard"], TIERS["light"]
TOKEN = "sk-ant-oat01-test-credential"
USAGE = {"input_tokens": 1000, "output_tokens": 1, "cache_read_input_tokens": 2000,
         "cache_creation_input_tokens": 700,
         "cache_creation": {"ephemeral_5m_input_tokens": 100, "ephemeral_1h_input_tokens": 600}}
# opus：1000*4 + 500*20 + 100*5 + 600*8 + 2000*0.2（百万分之一美元）
FULL = 1000 * 4 + 500 * 20 + 100 * 5 + 600 * 8 + 400


class Upstream:
    def __init__(self):
        self.requests = []  # (路径, 头, 内容)
        self.headers = {}  # 附在响应上
        self.status = 200
        self.gate = None  # 放行前，非流式不回复，流式停在 message_start 之后
        self.cut = False  # 流式发完 message_start 就断开

    def app(self):
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", self.handle)
        return app

    async def handle(self, request):
        body = await request.json()
        self.requests.append((request.path_qs, request.headers.copy(), body))
        if self.status != 200:
            return web.json_response({"type": "error"}, status=self.status, headers=self.headers)
        if request.path.endswith("count_tokens"):
            return web.json_response({"input_tokens": 7})
        message = {"model": body["model"], "usage": USAGE}
        if not body.get("stream"):
            if self.gate:
                await self.gate.wait()
            return web.json_response({**message, "usage": {**USAGE, "output_tokens": 500}}, headers=self.headers)
        response = web.StreamResponse(headers={"content-type": "text/event-stream", **self.headers})
        await response.prepare(request)

        async def event(**data):
            line = f"event: {data['type']}\ndata: {json.dumps(data)}\n\n".encode()
            await response.write(line[:11])  # 拆开发，解析要能接上
            await response.write(line[11:])

        await event(type="message_start", message=message)
        if self.gate:
            await self.gate.wait()
        if self.cut:
            request.transport.close()
            return response
        await event(type="message_delta", delta={}, usage={"output_tokens": 500, "input_tokens": None})
        await event(type="message_stop")
        return response


@asynccontextmanager
async def world(tmp_path, budget=1.0, models=(OPUS, SONNET, HAIKU)):
    w = SimpleNamespace(upstream=Upstream(), home=tmp_path)
    (tmp_path / "proxy-admin-key").write_text("sk-admin")
    async with TestServer(w.upstream.app()) as up:
        app = gateway.make_app("sk-admin", tmp_path / "gateway.db", str(up.make_url("")))
        async with TestServer(app) as server, aiohttp.ClientSession() as session:
            w.url, w.session = str(server.make_url("")).rstrip("/"), session
            w.proxy = Proxy(w.url, tmp_path, "i")
            w.proxy.session = session
            w.task = {"id": 1, "budget_micros": int(budget * 1_000_000)}
            await w.proxy.enable(w.task, models, 300)
            w.key = w.proxy.key(1)

            def headers(**extra):
                return {"Authorization": f"Bearer {TOKEN}", gateway.TASK_HEADER: w.key,
                        "anthropic-beta": "oauth-2025-04-20", "anthropic-version": "2023-06-01", **extra}

            async def call(stream=False, model=OPUS, path="/v1/messages?beta=true", head=None, **body):
                data = {"model": model, "max_tokens": 1000, "messages": [], "stream": stream, **body}
                async with session.post(w.url + path, json=data, headers=head or headers()) as r:
                    return r.status, await r.text(), r.headers

            async def admin(method, path, **kw):
                async with session.request(method, w.url + path, headers={"Authorization": "Bearer sk-admin"},
                                           **kw) as r:
                    return r.status, await r.json()

            w.headers, w.call, w.admin = headers, call, admin
            yield w


def run(coroutine):
    asyncio.run(asyncio.wait_for(coroutine, 60))


def test_prices_cover_the_tiers():
    assert set(gateway.PRICES) == set(TIERS.values())
    assert gateway.cost(OPUS, {**USAGE, "output_tokens": 500}) == FULL * 1000
    # 没分时长的缓存写按 5 分钟价；haiku 超过 10 万 token 换高价
    assert gateway.cost(SONNET, {"cache_creation_input_tokens": 1000}) == 2_500_000
    assert gateway.cost(HAIKU, {"input_tokens": 100_000}) == 10_000_000
    assert gateway.cost(HAIKU, {"input_tokens": 100_001}) == 50_000_500


def test_forwards_unchanged_and_bills(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)

    async def main():
        async with world(tmp_path) as w:
            for stream in (False, True):
                status, text, _ = await w.call(stream)
                assert status == 200, text
                assert ("message_stop" in text) is stream
            assert await w.proxy.spent(w.task) == 2 * FULL
            for path, headers, body in w.upstream.requests:
                assert path == "/v1/messages?beta=true" and body["model"] == OPUS
                assert headers["Authorization"] == f"Bearer {TOKEN}"
                assert headers["anthropic-beta"] == "oauth-2025-04-20" and headers["anthropic-version"]
                assert gateway.TASK_HEADER not in headers and w.key not in str(dict(headers))
                assert headers["Accept-Encoding"] == "identity"
            status, text, _ = await w.call(path="/v1/messages/count_tokens")
            assert status == 200 and "7" in text and await w.proxy.spent(w.task) == 2 * FULL
            w.upstream.status = 429
            assert (await w.call())[0] == 429 and await w.proxy.spent(w.task) == 2 * FULL  # 出错不计费

    run(main())
    stored = b"".join(p.read_bytes() for p in tmp_path.iterdir())
    for secret in (TOKEN.encode(), Proxy("", tmp_path, "i").key(1).encode()):
        assert secret not in stored and secret.decode() not in caplog.text


def test_who_is_refused(tmp_path):
    async def main():
        async with world(tmp_path, models=(SONNET,)) as w:
            for head in (w.headers(**{gateway.TASK_HEADER: "sk-ens-wrong"}), {"Authorization": f"Bearer {TOKEN}"}):
                assert (await w.call(model=SONNET, head=head))[0] == 403
                assert (await w.call(path="/v1/messages/count_tokens", model=SONNET, head=head))[0] == 403
            for body in ({"model": OPUS}, {"model": "claude-unknown"}, {"model": SONNET, "speed": "fast"},
                         {"model": SONNET, "inference_geo": "us"}, {"model": SONNET, "max_tokens": None}):
                status, text, headers = await w.call(**body)
                assert status == 400 and headers["x-should-retry"] == "false", (body, text)
            assert (await w.call(path="/v1/complete", model=SONNET))[0] == 404
            await w.proxy.disable(w.task)
            assert (await w.call(model=SONNET))[0] == 403
            await w.proxy.enable(w.task, (SONNET,), 0)  # 已过期
            assert (await w.call(model=SONNET))[0] == 403
            assert not w.upstream.requests
            # 管理接口只认管理凭证
            for method, path in (("GET", "/key/info?key=x"), ("GET", "/usage"), ("POST", "/usage/reset"),
                                 ("GET", "/model/info"), ("POST", "/key/generate")):
                async with w.session.request(method, w.url + path, headers=w.headers()) as r:
                    assert r.status == 401, path
            await w.proxy.check_models((OPUS, SONNET, HAIKU))
            assert await w.proxy.spent({"id": 9}) is None

    run(main())


def test_budget_and_concurrency(tmp_path):
    async def main():
        # 预留约 $0.02（1000 输出），额度只够一个在途请求
        async with world(tmp_path, budget=0.03) as w:
            w.upstream.gate = asyncio.Event()
            first = asyncio.create_task(w.call())
            while not w.upstream.requests:
                await asyncio.sleep(0.01)
            status, text, headers = await w.call()
            assert status == 429 and headers["retry-after"] and "Budget" not in text, text
            w.upstream.gate.set()
            assert (await first)[0] == 200
            assert (await w.call())[0] == 200  # 结算后还有余额
            status, text, headers = await w.call()
            assert status == 400 and "budget_exceeded" in text and headers["x-should-retry"] == "false"
            assert await w.proxy.spent(w.task) == 2 * FULL and len(w.upstream.requests) == 2

    run(main())


@pytest.mark.parametrize("how", ["client", "upstream", "no_reply"])
def test_interrupted(tmp_path, how):
    """输入已知按实际、输出按上限；什么都不知道按预留额。"""
    async def main():
        async with world(tmp_path) as w:
            w.upstream.gate = asyncio.Event()
            data = {"model": OPUS, "max_tokens": 1000, "messages": [], "stream": how != "no_reply"}
            raw = json.dumps(data).encode()
            known = FULL + 500 * 20  # 输出按 max_tokens=1000
            if how == "no_reply":  # 上游收了请求却没回复就断开
                async def vanish(request):
                    request.transport.close()
                    return web.Response()

                async with TestServer(app_with(vanish)) as broken:
                    app = gateway.make_app("sk-admin", tmp_path / "gateway.db", str(broken.make_url("")))
                    async with TestServer(app) as server:
                        async with w.session.post(server.make_url("/v1/messages"), data=raw,
                                                  headers=w.headers()) as r:
                            assert r.status == 502
                assert await w.proxy.spent(w.task) == (len(raw) // 3 * 4 + 1000 * 20)
                return
            r = await w.session.post(w.url + "/v1/messages", data=raw, headers=w.headers())
            await r.content.readuntil(b"\n\n")
            if how == "client":
                r.close()
                await asyncio.sleep(0.1)
                w.upstream.gate.set()  # 网关这时才发现客户端没了
            else:
                w.upstream.cut = True
                w.upstream.gate.set()
                with pytest.raises(aiohttp.ClientError):
                    await r.read()
            while await w.proxy.spent(w.task) == 0:
                await asyncio.sleep(0.05)
            # 客户端断开时，上游剩下的内容可能已经收到（按实际），否则按上限
            expected = (known, FULL) if how == "client" else (known,)
            assert await w.proxy.spent(w.task) in expected

    run(main())


def app_with(handler):
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", handler)
    return app


def test_unsettled_requests_count_after_restart(tmp_path):
    store = gateway.Store(tmp_path / "g.db")
    store.db.execute("INSERT INTO keys(hash, budget, models, expires, blocked) VALUES ('h', 100, '[]', 0, 0)")
    store.hold("h", 70)
    store.db.close()
    store = gateway.Store(tmp_path / "g.db")
    assert store.key("h")["spent"] == 70 and store.held("h") == 0
    assert (tmp_path / "g.db").stat().st_mode & 0o077 == 0


def rate(window, value, reset):
    return {f"anthropic-ratelimit-unified-{window}-utilization": str(value),
            f"anthropic-ratelimit-unified-{window}-reset": str(int(reset))}


def test_usage_brake(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="ens.gateway")
    now = time.time()

    async def main():
        async with world(tmp_path) as w:
            assert (await w.proxy.usage())["windows"] == {}
            # 不认识的、读不懂的都忽略
            w.upstream.headers = {"anthropic-ratelimit-unified-status": "allowed",
                                  "anthropic-ratelimit-unified-5h-utilization": "lots"}
            assert (await w.call())[0] == 200 and (await w.proxy.usage())["windows"] == {}

            async def see(*headers):
                w.upstream.headers = {k: v for h in headers for k, v in h.items()}
                assert (await w.call())[0] == 200
                return (await w.proxy.usage())["windows"]

            assert await see(rate("5h", 0.90, now + 100), rate("7d", 0.10, now + 9000)) == {"5h": 0, "7d": 0}
            assert await see(rate("5h", 0.915, now + 100)) == {"5h": 1.5, "7d": 0}
            # 窗口重置后重新起算
            assert await see(rate("5h", 0.01, now + 20000)) == {"5h": 0, "7d": 0}
            assert await see(rate("5h", 0.90, now + 100)) == {"5h": 0, "7d": 0}  # 迟到的旧数
            assert (await see(rate("5h", 0.02999, now + 20000)))["5h"] == 1.999
            assert not (await w.proxy.usage())["paused"]
            spent = await w.proxy.spent(w.task)
            assert (await see(rate("5h", 0.03, now + 20000)))["5h"] == 2
            status, text, headers = await w.call()
            assert status == 503 and "账号用量刹车" in json.loads(text)["error"]["message"] and headers["x-should-retry"] == "false"
            assert (await w.call(path="/v1/messages/count_tokens"))[0] == 503
            assert await w.proxy.spent(w.task) > spent
            with pytest.raises(ServiceError, match="账号用量刹车"):
                await w.proxy.check_models((OPUS,))
            # 只有 ens up 重新起算
            state = await w.proxy.usage(5)
            assert state == {"max": 5, "paused": "", "windows": {}}
            assert (await w.call())[0] == 200
            assert (await w.admin("POST", "/usage/reset", json={"max_usage": 0}))[0] == 400

    run(main())
    assert "anthropic-ratelimit-unified-5h-utilization: 0.915" in caplog.text
    assert TOKEN not in caplog.text
