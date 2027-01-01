"""访问内核、沙箱服务和记忆服务。凭证只放在请求头里，异常信息里不带请求内容。"""

from __future__ import annotations

import asyncio
import json

import aiohttp
from claude_agent_sdk import SessionStore

DELAYS = (0.2, 0.5, 1.0)


class End(Exception):
    """这次 Run 到此为止。kind：done、quiet（已被结束）、sigterm、fail。"""

    def __init__(self, kind: str, reason: str = "", detail: str = "") -> None:
        super().__init__(kind, reason, detail)
        self.kind, self.reason, self.detail = kind, reason, detail


class Unreachable(Exception):
    """没连上，请求肯定没有生效。"""


class Unknown(Exception):
    """请求发出后连接出错，可能已经生效。"""


def reply(data: bytes) -> dict:
    try:
        body = json.loads(data)
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


class Http:
    def __init__(self, session: aiohttp.ClientSession, url: str, token: str) -> None:
        self.session, self.url = session, url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {token}"}

    async def request(self, method: str, path: str, *, timeout: float = 30, safe: bool = False,
                      delays: tuple = DELAYS, **kw) -> tuple[int, bytes]:
        """没连上会重试；safe 表示重复执行无害，其他连接错误也重试。"""
        for delay in (*delays, None):
            try:
                async with self.session.request(
                        method, self.url + path, headers=self.headers, allow_redirects=False,
                        timeout=aiohttp.ClientTimeout(total=timeout), **kw) as r:
                    return r.status, await r.read()
            except aiohttp.ClientConnectorError:
                error: Exception = Unreachable("连不上服务")
            except (aiohttp.ClientError, TimeoutError):
                error = Unknown("连接中断，请求结果未知")
                if not safe:
                    break
            if delay is not None:
                await asyncio.sleep(delay)
        raise error


class Kernel:
    fail_path = "/v1/run/fail"  # 评判容器用自己的接口

    def __init__(self, http: Http) -> None:
        self.http = http

    async def call(self, method: str, path: str, **kw) -> tuple[int, dict]:
        status, data = await self.http.request(method, path, **kw)
        body = reply(data)
        if status == 401 or (status == 409 and body.get("kind") == "run_ended"):
            raise End("quiet")
        return status, body

    async def _poll(self, path: str, params: dict, field: str, ready, what: str):
        """长轮询到 body[field] 可用为止，返回 body，网络和服务端错误退避后重来。"""
        delay = 0.2
        while True:
            try:
                status, body = await self.call("GET", path, timeout=45, params={**params, "wait": "30"})
            except (Unreachable, Unknown):
                status, body = 503, {}
            if status == 200:
                if ready(body.get(field)):
                    return body
                delay = 0.2
                if field in body:  # 内核没有挂住请求时也不空转
                    await asyncio.sleep(delay)
                    continue
            elif status < 500:
                raise End("fail", "crashed", f"{what}被拒绝：{status}")
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)

    async def answer(self, question_id: int) -> tuple[str, bool]:
        """答复，以及是不是前台代答的。"""
        body = await self._poll("/v1/run/answer", {"question_id": str(question_id)}, "answer",
                                lambda v: isinstance(v, str), "查询答复")
        return body["answer"], body.get("answered_by") == "front"

    async def messages(self) -> list[dict]:
        """前台还没处理的消息，没有就一直等。"""
        return (await self._poll("/v1/run/messages", {}, "messages",
                                 lambda v: isinstance(v, list) and bool(v), "查询消息"))["messages"]

    async def reply(self, text: str, upto: int) -> None:
        delay, unsure = 0.2, False  # unsure：之前有一次可能已经生效
        while True:
            try:
                status, _ = await self.call("POST", "/v1/run/reply", json={"text": text, "upto": upto},
                                            delays=())
            except Unreachable:
                pass
            except Unknown:
                unsure = True
            else:
                # 已经生效时再发：没有新消息是 409（任务不在执行中），有则是 400（upto 不是未处理消息）
                if status == 200 or unsure and status in (400, 409):
                    return
                if status < 500:
                    raise End("fail", "crashed", f"回复被拒绝：{status}")
                unsure = True
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)

    async def budget(self) -> tuple[int, int] | None:
        """(预算, 已花)，单位百万分之一美元。查不到就算了。"""
        try:
            status, body = await self.call("GET", "/v1/run/budget", timeout=5, delays=())
            values = body["budget_micros"], body["spent_micros"]
        except (End, Unreachable, Unknown, KeyError):
            return None
        return values if status == 200 and all(type(v) is int for v in values) and values[0] > 0 else None

    async def fail(self, reason: str, detail: str) -> bool:
        for delay in (*DELAYS, None):
            try:
                status, _ = await self.call("POST", self.fail_path, safe=True,
                                            json={"reason": reason, "detail": detail})
                if status == 200:
                    return True
            except End:
                return True
            except (Unreachable, Unknown):
                pass
            if delay is not None:
                await asyncio.sleep(delay)
        return False


class MemoryStore(SessionStore):
    """会话抄送到记忆服务。失败要抛错，SDK 会重试。"""

    def __init__(self, http: Http) -> None:
        self.http = http

    async def _post(self, path: str, body: dict) -> dict:
        status, data = await self.http.request("POST", f"/v1/session/{path}", timeout=20, delays=(), json=body)  # 重试交给 SDK
        if status != 200:
            raise RuntimeError(f"记忆服务返回 {status}")
        return reply(data)

    async def append(self, key, entries) -> None:
        await self._post("append", {"key": key, "entries": entries})

    async def load(self, key):
        return (await self._post("load", {"key": key}))["entries"]

    async def list_subkeys(self, key):
        return (await self._post("subkeys", key))["subkeys"]
