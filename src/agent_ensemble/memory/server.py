"""记忆服务的 HTTP 接口。管理凭证给内核，Run 凭证给 harness，两者不能互换。"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from aiohttp import web

from ..http_util import bearer, error, json_body, parse_grant, read, unauthorized
from ..sandbox.provider import ResourceExceeded
from .store import Key, Revoked, Store, parse

log = logging.getLogger(__name__)

MAX_BODY = 32 << 20
MAX_GRANT_TTL = 31536000
MAX_KEY = {"project_key": 1024, "session_id": 256, "subpath": 1024}
MAX_RUN_ID = 256
MAX_PREVIOUS = 10000


@dataclass(eq=False)
class Grant:
    digest: bytes
    expires_at: float
    run_id: str
    previous: list[str] = field(default_factory=list)  # 同一任务以前的 Run，只能读
    revoked: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)  # 让 append 按到达顺序写入

    def readable(self) -> list[str]:
        return [*self.previous, self.run_id]

    def valid(self) -> bool:
        return not self.revoked and time.time() < self.expires_at


def _field(name: str, value: Any) -> str:
    if not isinstance(value, str) or not 0 < len(value) <= MAX_KEY[name]:
        raise ValueError(f"{name} 须为 1 到 {MAX_KEY[name]} 个字符的字符串")
    value.encode()  # 孤立代理项无法作为键保存
    return value


def _previous(value: Any, run_id: str) -> list[str]:
    if not isinstance(value, list) or len(value) > MAX_PREVIOUS \
            or not all(isinstance(v, str) and 0 < len(v) <= MAX_RUN_ID and v != run_id for v in value):
        raise ValueError(f"previous 须为不超过 {MAX_PREVIOUS} 个别的 Run 名")
    for v in value:
        v.encode()
    return value


def _key(value: Any) -> Key:
    required = {"project_key", "session_id"}
    if not isinstance(value, dict) or not required <= set(value) <= set(MAX_KEY):
        raise ValueError("key 需要字段 project_key、session_id，可选 subpath")
    return Key(_field("project_key", value["project_key"]), _field("session_id", value["session_id"]),
               _field("subpath", value["subpath"]) if "subpath" in value else "")


def _raw_json(body: bytes) -> web.Response:
    return web.Response(body=body, content_type="application/json")


class Service:
    def __init__(self, store: Store, admin_token: str) -> None:
        self.store = store
        self.admin = hashlib.sha256(admin_token.encode()).digest()
        self.grants: dict[str, Grant] = {}  # 按 run_id
        self.tokens: dict[bytes, Grant] = {}  # 按凭证哈希
        # 所有数据库操作在同一个线程里按提交顺序执行
        self.thread = ThreadPoolExecutor(max_workers=1)

    async def db(self, fn, *args):
        return await asyncio.get_running_loop().run_in_executor(self.thread, fn, *args)

    # ---- 凭证 ----

    def revoke(self, run_id: str) -> None:
        grant = self.grants.pop(run_id, None)
        if grant:
            grant.revoked = True
            del self.tokens[grant.digest]

    def admin_only(self, handler):
        async def wrapped(request: web.Request) -> web.StreamResponse:
            if not hmac.compare_digest(hashlib.sha256(bearer(request)).digest(), self.admin):
                return unauthorized()
            return await handler(request)
        return wrapped

    def run_only(self, handler):
        async def wrapped(request: web.Request) -> web.StreamResponse:
            grant = self.tokens.get(hashlib.sha256(bearer(request)).digest())
            if grant is None or not grant.valid():
                return unauthorized()
            try:
                return await handler(request, grant)
            except Revoked:
                return unauthorized()
        return wrapped

    # ---- 管理接口 ----

    async def put_grant(self, request: web.Request) -> web.Response:
        run_id = request.match_info["run_id"]
        if len(run_id) > MAX_RUN_ID:
            raise ValueError("run_id 过长")
        run_id.encode()
        body = await json_body(request, {"token", "expires_at"}, {"previous"})
        previous = _previous(body.get("previous", []), run_id)
        digest, expires = parse_grant(body, self.admin)
        now = time.time()
        if not now < expires <= now + MAX_GRANT_TTL:
            raise ValueError("过期时间须在当前时间之后，且不超过一年")
        other = self.tokens.get(digest)
        if other and other.run_id != run_id:
            if other.valid():
                raise ValueError("该 token 已登记给另一个 Run")
            self.revoke(other.run_id)
        self.revoke(run_id)
        grant = self.grants[run_id] = self.tokens[digest] = Grant(digest, float(expires), run_id, previous)
        await self.db(lambda: None)  # 等正在提交的旧写入结束
        log.info("登记凭证 run=%s 到期=%s", run_id, grant.expires_at)
        return web.json_response({})

    async def delete_grant(self, request: web.Request) -> web.Response:
        self.revoke(request.match_info["run_id"])
        await self.db(lambda: None)  # 返回之后不会再有旧凭证的写入
        return web.json_response({})

    async def entries(self, request: web.Request) -> web.Response:
        try:
            after = int(request.query.get("after", "0"))
            limit = int(request.query.get("limit", "200"))
        except ValueError:
            raise ValueError("after 和 limit 须为整数") from None
        if not 0 <= after < 1 << 63 or not 1 <= limit <= 1000:
            raise ValueError("after 须不小于 0，limit 须在 1 到 1000 之间")
        return _raw_json(await self.db(self.store.page, request.match_info["run_id"], after, limit))

    # ---- Run 接口 ----

    async def append(self, request: web.Request, grant: Grant) -> web.Response:
        def write(data: bytes) -> None:
            body = parse(data)
            if not isinstance(body, dict) or set(body) != {"key", "entries"}:
                raise ValueError("需要字段 key、entries")
            entries = body["entries"]
            if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
                raise ValueError("entries 须为对象的列表")
            self.store.append(grant.run_id, _key(body["key"]), entries, grant.valid)

        async with grant.lock:
            if not grant.valid():
                return unauthorized()
            await self.db(write, await read(request, MAX_BODY))
        return web.json_response({})

    async def load(self, request: web.Request, grant: Grant) -> web.Response:
        key = _key((await json_body(request, {"key"}))["key"])
        body = await self.db(self.store.load, grant.readable(), key)
        if not grant.valid():  # 读到的内容在凭证失效后不再发出
            raise Revoked
        return _raw_json(body)

    async def subkeys(self, request: web.Request, grant: Grant) -> web.Response:
        body = await json_body(request, {"project_key", "session_id"})
        project_key = _field("project_key", body["project_key"])
        session_id = _field("session_id", body["session_id"])
        found = await self.db(self.store.subkeys, grant.readable(), project_key, session_id)
        if not grant.valid():
            raise Revoked
        return web.json_response({"subkeys": found})

    async def close(self, app: web.Application):
        yield
        self.thread.shutdown()
        self.store.close()


@web.middleware
async def errors(request: web.Request, handler: Any) -> web.StreamResponse:
    try:
        return await handler(request)
    except ResourceExceeded as e:
        return error(413, "resource_exceeded", str(e))
    except UnicodeError:
        return error(400, "bad_request", "含有无法编码的字符")
    except (ValueError, TypeError, OverflowError) as e:
        log.info("请求参数错误", exc_info=True)
        return error(400, "bad_request", str(e))
    except web.HTTPException:
        raise
    except Exception:
        log.exception("处理请求出错")
        return error(500, "internal", "内部错误")


SERVICE = web.AppKey("service", Service)


def make_app(admin_token: str, db_path: Path) -> web.Application:
    s = Service(Store(db_path), admin_token)
    app = web.Application(middlewares=[errors])
    app[SERVICE] = s
    one = "/v1/runs/{run_id}"
    app.add_routes([
        web.put(one + "/grant", s.admin_only(s.put_grant)),
        web.delete(one + "/grant", s.admin_only(s.delete_grant)),
        web.get(one + "/entries", s.admin_only(s.entries)),
        web.post("/v1/session/append", s.run_only(s.append)),
        web.post("/v1/session/load", s.run_only(s.load)),
        web.post("/v1/session/subkeys", s.run_only(s.subkeys)),
    ])
    app.cleanup_ctx.append(s.close)
    return app
