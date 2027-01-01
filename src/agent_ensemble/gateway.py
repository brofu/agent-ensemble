"""订阅模式（实验，仅限本人）的网关：代替 LiteLLM，只计量和放行。python -m agent_ensemble.gateway

管理接口与 LiteLLM 里 kernel/proxy.py 用到的部分一致。模型请求原样转发给上游，登录凭证
（Authorization）只经过，不保存、不记录、不改动；任务 key 在单独的请求头里，转发前去掉。
花费是按 API 单价折算的模拟值。
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import logging
import math
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

import aiohttp
from aiohttp import web
from multidict import CIMultiDict

from .http_util import bearer, unauthorized

log = logging.getLogger("ens.gateway")

PORT = 4000
UPSTREAM = "https://api.anthropic.com"
TASK_HEADER = "x-ens-task-key"
MAX_USAGE = 2.0  # 订阅用量比例自启动起最多涨几个百分点

# 美元 / 百万 token：输入、输出、缓存写 5 分钟、缓存写 1 小时、缓存读。型号与 kernel/profiles.py 的 TIERS 对应
# 来源：Anthropic API 价目（claude-api 参考，2026-12-10），缓存价与固定版本 LiteLLM 的价目表一致。查对于 2026-12-31
PRICES = {
    "claude-opus-5-6": (4, 20, 5, 8, 0.2),
    "claude-sonnet-5-6": (2, 10, 2.5, 4, 0.1),
    "claude-haiku-5-5": (0.1, 0.5, 0.125, 0.2, 0.01),
}
LONG = {"claude-haiku-5-5": (100_000, (0.5, 2.5, 0.625, 1.0, 0.05))}  # 提示超过这么多 token 时整个请求的单价
SEARCH_NANO = 10_000_000  # 每次服务端搜索 $0.01

HOP = {"host", "content-length", "content-encoding", "connection", "keep-alive", "transfer-encoding", "te",
       "trailer", "upgrade", "proxy-authorization", "proxy-authenticate", "proxy-connection"}
RATE = "anthropic-ratelimit-unified-"
UTILIZATION = re.compile(RATE + r"(?:(.+)-)?utilization")


def _count(usage: dict, name: str) -> int:
    value = usage.get(name)
    return value if type(value) is int and value > 0 else 0


def cost(model: str, usage: dict) -> int:
    """按 usage 折算，单位十亿分之一美元。"""
    detail = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else {}
    short, long = _count(detail, "ephemeral_5m_input_tokens"), _count(detail, "ephemeral_1h_input_tokens")
    short += max(0, _count(usage, "cache_creation_input_tokens") - short - long)  # 没分时长的按 5 分钟
    fresh, read = _count(usage, "input_tokens"), _count(usage, "cache_read_input_tokens")
    price = PRICES[model]
    if model in LONG and fresh + read + short + long > LONG[model][0]:
        price = LONG[model][1]
    tokens = (fresh, _count(usage, "output_tokens"), short, long, read)
    tools = usage.get("server_tool_use") if isinstance(usage.get("server_tool_use"), dict) else {}
    return round(sum(n * p * 1000 for n, p in zip(tokens, price))) + _count(tools, "web_search_requests") * SEARCH_NANO


class Meter:
    """从响应（整个的或 SSE 流）里收 usage。"""

    def __init__(self, model: str) -> None:
        self.model, self.usage, self.tail = model, {}, b""
        self.final = False  # 拿到了最终的输出用量

    def merge(self, usage: Any) -> None:
        if isinstance(usage, dict):
            self.usage.update({k: v for k, v in usage.items() if v is not None})

    def served(self, message: dict) -> None:
        if message.get("model") in PRICES:  # 上游可能换型号回答
            self.model = message["model"]
        self.merge(message.get("usage"))

    def feed(self, chunk: bytes) -> None:
        *lines, self.tail = (self.tail + chunk).split(b"\n")
        for line in lines:
            if not line.startswith(b"data:"):
                continue
            with contextlib.suppress(ValueError, AttributeError, TypeError):
                event = json.loads(line[5:])
                if event.get("type") == "message_start":
                    self.served(event["message"])
                elif event.get("type") == "message_delta" and event.get("usage"):
                    self.merge(event["usage"])
                    self.final = True

    def cost(self, max_tokens: int, reserved: int) -> int:
        if self.final:
            return cost(self.model, self.usage)
        if self.usage:  # 中断了：输入已知，输出不知道，按上限算
            return cost(self.model, {**self.usage, "output_tokens": max_tokens})
        return reserved


class Store:
    """任务 key 的账和刹车状态。金额单位十亿分之一美元。只存 key 的哈希。"""

    def __init__(self, path: Path) -> None:
        os.close(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600))
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS keys(hash TEXT PRIMARY KEY, budget INTEGER, models TEXT, expires REAL,
                                            blocked INTEGER, spent INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS holds(id INTEGER PRIMARY KEY, hash TEXT, amount INTEGER);
            CREATE TABLE IF NOT EXISTS brake(id INTEGER PRIMARY KEY CHECK (id = 1), max REAL, paused TEXT);
            CREATE TABLE IF NOT EXISTS windows(name TEXT PRIMARY KEY, base REAL, current REAL, reset REAL);
        """)
        self.db.execute("INSERT OR IGNORE INTO brake VALUES (1, ?, '')", (MAX_USAGE,))
        # 上次没结算的请求不知道用了多少，按预留额计
        for hold in self.db.execute("SELECT id FROM holds").fetchall():
            self.settle(hold["id"])

    def key(self, hashed: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM keys WHERE hash = ?", (hashed,)).fetchone()

    def held(self, hashed: str) -> int:
        return self.db.execute("SELECT coalesce(sum(amount), 0) FROM holds WHERE hash = ?", (hashed,)).fetchone()[0]

    def hold(self, hashed: str, amount: int) -> int:
        return self.db.execute("INSERT INTO holds(hash, amount) VALUES (?, ?)", (hashed, amount)).lastrowid

    def settle(self, hold: int, amount: int | None = None) -> None:
        """amount 为 None 时按预留额计。"""
        self.db.execute("BEGIN")
        row = self.db.execute("SELECT hash, amount FROM holds WHERE id = ?", (hold,)).fetchone()
        self.db.execute("UPDATE keys SET spent = spent + ? WHERE hash = ?",
                        (row["amount"] if amount is None else amount, row["hash"]))
        self.db.execute("DELETE FROM holds WHERE id = ?", (hold,))
        self.db.execute("COMMIT")

    # ---- 账号用量刹车 ----

    def brake(self) -> sqlite3.Row:
        return self.db.execute("SELECT max, paused FROM brake").fetchone()

    def reset_brake(self, limit: float) -> None:
        self.db.execute("DELETE FROM windows")
        self.db.execute("UPDATE brake SET max = ?, paused = ''", (limit,))

    def windows(self) -> dict[str, float]:
        """各窗口自启动（或重置）以来涨了几个百分点。"""
        return {r["name"]: round(max(0, r["current"] - r["base"]), 4)
                for r in self.db.execute("SELECT * FROM windows ORDER BY name")}

    def observe(self, name: str, percent: float, reset: float | None) -> None:
        old = self.db.execute("SELECT * FROM windows WHERE name = ?", (name,)).fetchone()
        base, current = percent, percent
        if old:
            known = reset is not None and old["reset"] is not None
            if known and reset < old["reset"] - 60:
                return  # 迟到的上一个窗口的数
            if not (reset > old["reset"] + 60 if known else percent < old["base"]):  # 没有重置
                base, current = old["base"], max(old["current"], percent)
                reset = old["reset"] if reset is None else reset
        self.db.execute("INSERT OR REPLACE INTO windows VALUES (?, ?, ?, ?)", (name, base, current, reset))
        limit, paused = self.brake()
        if not paused and current - base >= limit - 1e-6:
            text = (f"账号用量刹车：订阅的 {name} 窗口用量自启动以来涨了 {current - base:.2f} 个百分点，"
                    f"达到上限 {limit:g}。已暂停新请求，重新运行 ens up --subscription 才会继续")
            self.db.execute("UPDATE brake SET paused = ?", (text,))
            log.warning("%s", text)


def error(status: int, kind: str, message: str, **headers: str) -> web.Response:
    """Anthropic 的错误格式。默认让 CLI 不要重试。"""
    return web.json_response({"type": "error", "error": {"type": kind, "message": message}}, status=status,
                             headers={"x-should-retry": "false", **headers})


def _number(value: str | None) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number >= 0 else None


class Gateway:
    def __init__(self, admin_key: str, path: Path, upstream: str = UPSTREAM) -> None:
        self.admin = hashlib.sha256(admin_key.encode()).digest()
        self.store = Store(path)
        self.upstream = upstream.rstrip("/")
        self.seen: dict[str, str] = {}  # 记过日志的用量响应头
        self.session: aiohttp.ClientSession | None = None

    # ---- 管理接口 ----

    def admin_only(self, handler):
        async def wrapped(request: web.Request) -> web.StreamResponse:
            if not hmac.compare_digest(hashlib.sha256(bearer(request)).digest(), self.admin):
                return unauthorized()
            return await handler(request)
        return wrapped

    async def generate(self, request: web.Request) -> web.Response:
        body = await request.json()
        hashed = hashlib.sha256(body["key"].encode()).hexdigest()
        if self.store.key(hashed):
            return web.json_response({"error": "key 已存在"}, status=400)
        self.store.db.execute("INSERT INTO keys(hash, budget, models, expires, blocked) VALUES (?, 0, '[]', 0, 0)",
                              (hashed,))
        return await self.update(request)

    async def update(self, request: web.Request) -> web.Response:
        body = await request.json()
        hashed = hashlib.sha256(body["key"].encode()).hexdigest()
        if not (row := self.store.key(hashed)):
            return web.json_response({"error": "没有这个 key"}, status=404)
        # 和 LiteLLM 一样，只改请求里给了的项（内核可能只改上限）
        self.store.db.execute(
            "UPDATE keys SET budget = ?, models = ?, expires = ?, blocked = ? WHERE hash = ?",
            (round(body["max_budget"] * 1e9) if "max_budget" in body else row["budget"],
             json.dumps(body["models"]) if "models" in body else row["models"],
             time.time() + int(body["duration"].removesuffix("s")) if "duration" in body else row["expires"],
             bool(body["blocked"]) if "blocked" in body else row["blocked"], hashed))
        return web.json_response({})

    async def block(self, request: web.Request) -> web.Response:
        hashed = hashlib.sha256((await request.json())["key"].encode()).hexdigest()
        if not self.store.db.execute("UPDATE keys SET blocked = 1 WHERE hash = ?", (hashed,)).rowcount:
            return web.json_response({"error": "没有这个 key"}, status=404)
        return web.json_response({})

    async def info(self, request: web.Request) -> web.Response:
        key = request.query.get("key", "")
        row = self.store.key(hashlib.sha256(key.encode()).hexdigest() if key.startswith("sk-") else key)
        if not row:
            return web.json_response({"error": "没有这个 key"}, status=404)
        return web.json_response({"info": {
            "spend": row["spent"] / 1e9, "max_budget": row["budget"] / 1e9,
            "models": json.loads(row["models"]), "blocked": bool(row["blocked"])}})

    async def models(self, request: web.Request) -> web.Response:
        if paused := self.store.brake()["paused"]:  # 内核据此不开新的 Run
            return web.json_response({"paused": paused}, status=503)
        return web.json_response({"data": [
            {"model_name": name, "model_info": {"input_cost_per_token": p[0] / 1e6, "output_cost_per_token": p[1] / 1e6}}
            for name, p in PRICES.items()]})

    async def usage(self, request: web.Request) -> web.Response:
        limit, paused = self.store.brake()
        return web.json_response({"max": limit, "paused": paused, "windows": self.store.windows()})

    async def reset(self, request: web.Request) -> web.Response:
        limit = (await request.json())["max_usage"]
        if type(limit) not in (int, float) or not 0 < limit < math.inf:
            return web.json_response({"error": "max_usage 须大于 0"}, status=400)
        self.store.reset_brake(limit)
        return await self.usage(request)

    # ---- 转发 ----

    def observe(self, headers) -> None:
        """响应头里有订阅用量比例就记下来。格式没有官方文档，不认识的一律忽略。"""
        for name, value in headers.items():
            name = name.lower()
            if not name.startswith(RATE):
                continue
            if self.seen.get(name) != value:
                self.seen[name] = value
                log.info("用量响应头 %s: %s", name, value[:100])
            found = UTILIZATION.fullmatch(name)
            if found and (ratio := _number(value)) is not None:
                reset = _number(headers.get(name.removesuffix("utilization") + "reset"))
                # 按 0 到 1 的比例理解；万一本来就是百分数，只会更早刹车
                self.store.observe(found[1] or "unified", round(ratio * 100, 6), reset)

    async def forward(self, request: web.Request) -> web.StreamResponse:
        raw = await request.read()
        # 从这里到预留完成不让出事件循环，并发请求看到的账是一致的
        if paused := self.store.brake()["paused"]:
            return error(503, "api_error", paused)
        key = request.headers.get(TASK_HEADER, "")
        hashed = hashlib.sha256(key.encode("utf-8", "surrogateescape")).hexdigest()
        row = self.store.key(hashed) if key else None
        if not row or row["blocked"] or time.time() >= row["expires"]:
            return error(403, "permission_error", "ens：任务 key 无效、已停用或已过期")
        try:
            body = json.loads(raw)
            model = body["model"]
            allowed = model in PRICES and model in json.loads(row["models"])
        except (ValueError, KeyError, TypeError, RecursionError):
            return error(400, "invalid_request_error", "ens：请求内容读不懂")
        if not allowed:
            return error(400, "invalid_request_error", "ens：这个任务不允许该型号，或没有它的单价")
        if body.get("speed") not in (None, "standard") or body.get("inference_geo"):
            return error(400, "invalid_request_error", "ens：不支持改变单价的参数（speed、inference_geo）")
        if request.path.endswith("count_tokens"):
            return await self.relay(request, raw)
        limit = body.get("max_tokens")
        if type(limit) is not int or limit <= 0:
            return error(400, "invalid_request_error", "ens：缺少 max_tokens")
        estimate = cost(model, {"input_tokens": len(raw) // 3, "output_tokens": limit})
        spent, held = row["spent"], self.store.held(hashed)
        if spent >= row["budget"]:
            return error(400, "invalid_request_error", "budget_exceeded: Budget has been exceeded（任务额度已用完）")
        if held and spent + held + estimate > row["budget"]:
            # 别的请求结束后按实际结算，可能就够了
            return error(429, "rate_limit_error", "ens：其他请求占着预留额度，稍后重试",
                         **{"x-should-retry": "true", "retry-after": "5"})
        return await self.relay(request, raw, (self.store.hold(hashed, estimate), estimate, model, limit))

    async def relay(self, request: web.Request, raw: bytes, bill: tuple | None = None) -> web.StreamResponse:
        headers = CIMultiDict((k, v) for k, v in request.headers.items()
                              if k.lower() not in HOP | {TASK_HEADER, "accept-encoding"})
        headers["accept-encoding"] = "identity"  # 要读得懂 usage
        hold, reserved, model, limit = bill or (0, 0, "", 0)
        meter, charge, response = Meter(model), None, None
        try:
            async with self.session.post(
                    self.upstream + request.path_qs, data=raw, headers=headers, allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=600)) as up:
                self.observe(up.headers)
                back = CIMultiDict((k, v) for k, v in up.headers.items() if k.lower() not in HOP)
                if up.status != 200 or "text/event-stream" not in up.headers.get("content-type", ""):
                    if up.status != 200:
                        charge = 0  # 出错的请求不计费
                    data = await up.read()
                    if up.status == 200 and bill:
                        with contextlib.suppress(ValueError, AttributeError, TypeError):
                            meter.served(json.loads(data))
                            meter.final = bool(meter.usage)
                    return web.Response(status=up.status, body=data, headers=back)
                response = web.StreamResponse(status=200, headers=back)
                await response.prepare(request)
                async for chunk in up.content.iter_any():
                    meter.feed(chunk)
                    await response.write(chunk)
                await response.write_eof()
                return response
        except aiohttp.ClientConnectorError:
            charge = 0  # 没发出去
            return error(502, "api_error", "ens：连不上上游", **{"x-should-retry": "true"})
        except (aiohttp.ClientError, ConnectionError, TimeoutError) as e:
            log.warning("转发中断：%s", type(e).__name__)
            if response is None:
                return error(502, "api_error", "ens：上游连接中断", **{"x-should-retry": "true"})
            if request.transport is not None:
                request.transport.close()  # 让 CLI 知道没收完
            return response
        finally:
            if bill:
                self.store.settle(hold, meter.cost(limit, reserved) if charge is None else charge)

    async def client(self, app: web.Application):
        # 认系统代理设置（和 LiteLLM 一样）
        self.session = aiohttp.ClientSession(trust_env=True, auto_decompress=False)
        yield
        await self.session.close()


def make_app(admin_key: str, path: Path, upstream: str = UPSTREAM) -> web.Application:
    g = Gateway(admin_key, path, upstream)
    app = web.Application(client_max_size=1 << 26)
    app.add_routes([
        web.post("/key/generate", g.admin_only(g.generate)),
        web.post("/key/update", g.admin_only(g.update)),
        web.post("/key/block", g.admin_only(g.block)),
        web.get("/key/info", g.admin_only(g.info)),
        web.get("/model/info", g.admin_only(g.models)),
        web.get("/usage", g.admin_only(g.usage)),
        web.post("/usage/reset", g.admin_only(g.reset)),
        web.post("/v1/messages", g.forward),
        web.post("/v1/messages/count_tokens", g.forward),
    ])
    app.cleanup_ctx.append(g.client)
    return app


def main() -> None:
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
    log.setLevel(logging.INFO)
    home = Path(os.environ.get("ENS_HOME", Path.home() / ".agent-ensemble"))
    app = make_app((home / "proxy-admin-key").read_text().strip(), home / "gateway.db",
                   os.environ.get("ENS_SUBSCRIPTION_UPSTREAM") or UPSTREAM)
    web.run_app(app, host=os.environ.get("ENS_LISTEN", "127.0.0.1"), port=PORT, access_log=None,
                print=lambda _: print("订阅网关已启动", flush=True))


if __name__ == "__main__":
    main()
