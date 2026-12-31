"""沙箱服务的 HTTP 接口。管理凭证给内核，Run 凭证给 harness，两者不能互换。"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import logging
import os
import shlex
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from aiohttp import web

from .provider import (Isolation, PlatformError, ResourceExceeded, Resources, SandboxError,
                       SandboxNotFound, SandboxProvider, SandboxSpec, Unsupported, workspace_path)

log = logging.getLogger(__name__)

MAX_FILES = 200 * 1024 * 1024
MAX_JSON = 1024 * 1024
MAX_EXEC_TIMEOUT = 600
MAX_INFLIGHT = 16  # 每个沙箱同时处理的 Run 请求数
MAX_SKIPPED_HEADER = 4000
CLEAN_INTERVAL = 30
ERRORS = ((SandboxNotFound, 404, "sandbox_not_found"), (Unsupported, 422, "unsupported"),
          (ResourceExceeded, 413, "resource_exceeded"), (PlatformError, 502, "platform_error"),
          (SandboxError, 409, "sandbox_error"))


@dataclass(eq=False)
class Grant:
    digest: bytes
    expires_at: float
    run_id: str


def _error(status: int, kind: str, message: str) -> web.Response:
    return web.json_response({"error": message, "kind": kind}, status=status)


def _unauthorized() -> web.Response:
    return _error(401, "unauthorized", "凭证无效")


def _bearer(request: web.Request) -> bytes:
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    return token.encode("utf-8", "surrogateescape") if scheme == "Bearer" else b""


async def _read(request: web.Request, limit: int) -> bytes:
    data = bytearray()
    async for chunk in request.content.iter_chunked(65536):
        data += chunk
        if len(data) > limit:
            raise ResourceExceeded("请求内容超过大小限制")
    return bytes(data)


async def _json(request: web.Request, required: set[str], optional: set[str] = frozenset()) -> dict:
    try:
        body = json.loads(await _read(request, MAX_JSON))
    except (ValueError, RecursionError):
        raise ValueError("请求内容不是合法的 JSON") from None
    if not isinstance(body, dict) or not required <= set(body) <= required | optional:
        raise ValueError(f"需要字段 {sorted(required)}，可选 {sorted(optional)}")
    return body


def _skipped_header(skipped: list[str]) -> str:
    """base64 的 JSON：名字来自沙箱，不能直接进响应头。"""
    names: list[str] = []
    size = 0
    for name in skipped:
        size += len(json.dumps(name)) + 2
        if size > MAX_SKIPPED_HEADER:
            break
        names.append(name)
    body = {"names": names, "total": len(skipped), "truncated": len(names) < len(skipped)}
    return base64.b64encode(json.dumps(body).encode()).decode()


class Service:
    def __init__(self, provider: SandboxProvider, admin_token: str, log_path: Path) -> None:
        self.provider = provider
        self.admin = hashlib.sha256(admin_token.encode()).digest()
        self.log_path = log_path
        self.grants: dict[str, Grant] = {}
        self.inflight: dict[str, set[asyncio.Task]] = {}
        self.file_locks: dict[str, asyncio.Lock] = {}
        self.destroyed: set[str] = set()

    # ---- 凭证 ----

    def revoke(self, id: str) -> None:
        """回收凭证并中止正在执行的请求。"""
        self.grants.pop(id, None)
        for task in self.inflight.get(id, ()):
            task.cancel()

    def current(self, id: str, grant: Grant) -> bool:
        return self.grants.get(id) is grant and time.time() < grant.expires_at

    async def destroy(self, id: str) -> None:
        self.destroyed.add(id)
        self.revoke(id)
        await self.provider.destroy(id)
        self.file_locks.pop(id, None)

    def admin_only(self, handler):
        async def wrapped(request: web.Request) -> web.StreamResponse:
            if not hmac.compare_digest(hashlib.sha256(_bearer(request)).digest(), self.admin):
                return _unauthorized()
            return await handler(request)
        return wrapped

    def run_only(self, handler):
        """在单独的任务里处理请求，回收凭证或到期时可以中止。"""
        async def wrapped(request: web.Request) -> web.StreamResponse:
            id = request.match_info["id"]
            grant = self.grants.get(id)
            # 沙箱不存在也做一次比较，各种失败返回一样的结果
            same = hmac.compare_digest(hashlib.sha256(_bearer(request)).digest(),
                                       grant.digest if grant else bytes(32))
            if grant is None or not same or not self.current(id, grant):
                return _unauthorized()
            tasks = self.inflight.setdefault(id, set())
            if len(tasks) >= MAX_INFLIGHT:
                return _error(409, "busy", "该沙箱的并发请求过多")
            task = asyncio.create_task(handler(request, id, grant))
            tasks.add(task)
            try:
                await asyncio.wait({task}, timeout=max(0, grant.expires_at - time.time()))
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.wait({task})
                tasks.discard(task)
                if not tasks and self.inflight.get(id) is tasks:
                    del self.inflight[id]
            sent = getattr(task, "response", None)
            if sent is not None:  # 响应已开始发送，不能再换成别的
                if not task.cancelled():
                    task.exception()
                return sent
            if task.cancelled() or not self.current(id, grant):
                if not task.cancelled():
                    task.exception()
                return _unauthorized()
            try:
                return task.result()
            except SandboxNotFound as e:  # 404 只用于管理接口
                return _error(409, "sandbox_not_found", str(e))
        return wrapped

    # ---- 管理接口 ----

    async def create(self, request: web.Request) -> web.Response:
        body = await _json(request, {"run_id", "image", "resources", "max_lifetime_s"},
                           {"egress", "min_isolation"})
        resources, lifetime = body["resources"], body["max_lifetime_s"]
        names = {"cpus", "memory_mb", "disk_mb", "pids"}
        if not isinstance(resources, dict) or set(resources) != names:
            raise ValueError(f"resources 需要字段 {sorted(names)}")
        if isinstance(lifetime, bool) or not isinstance(lifetime, (int, float)) or not 0 < lifetime <= 31536000:
            raise ValueError("max_lifetime_s 必须大于 0 且不超过一年")
        isolation = body.get("min_isolation", "container")
        if not isinstance(isolation, str) or isolation.upper() not in Isolation.__members__:
            raise ValueError("min_isolation 只能是 container、gvisor、vm")
        spec = SandboxSpec(body["run_id"], body["image"], Resources(**resources), body.get("egress", []),
                           Isolation[isolation.upper()], timedelta(seconds=lifetime))
        id = await self.provider.create(spec)
        info = await self._find(id)
        return web.json_response({"id": id, "expires_at": info.expires_at})

    async def _find(self, id: str):
        for info in await self.provider.list():
            if info.id == id:
                return info
        raise SandboxNotFound("沙箱不存在")

    async def list(self, request: web.Request) -> web.Response:
        return web.json_response([asdict(i) for i in await self.provider.list()])

    async def delete(self, request: web.Request) -> web.Response:
        await self.destroy(request.match_info["id"])
        return web.json_response({})

    async def suspend(self, request: web.Request) -> web.Response:
        await self.provider.suspend(request.match_info["id"])
        return web.json_response({})

    async def resume(self, request: web.Request) -> web.Response:
        await self.provider.resume(request.match_info["id"])
        return web.json_response({})

    async def put_grant(self, request: web.Request) -> web.Response:
        id = request.match_info["id"]
        body = await _json(request, {"token", "expires_at"})
        token, expires = body["token"], body["expires_at"]
        if not isinstance(token, str) or not 32 <= len(token) <= 512 or not token.isascii() \
                or not token.isprintable() or " " in token:
            raise ValueError("token 须为 32 到 512 个可见 ASCII 字符")
        if isinstance(expires, bool) or not isinstance(expires, (int, float)):
            raise ValueError("expires_at 须为 UTC 时间戳（秒）")
        digest = hashlib.sha256(token.encode()).digest()
        if hmac.compare_digest(digest, self.admin):
            raise ValueError("不能用管理凭证作为 Run 凭证")
        info = await self._find(id)
        if id in self.destroyed:
            raise SandboxNotFound("沙箱不存在")
        if not time.time() < expires <= info.expires_at:
            raise ValueError("过期时间须在当前时间之后，且不晚于沙箱的到期时间")
        self.revoke(id)  # 旧凭证的请求一并中止
        self.grants[id] = Grant(digest, float(expires), info.run_id)
        return web.json_response({})

    async def delete_grant(self, request: web.Request) -> web.Response:
        self.revoke(request.match_info["id"])
        return web.json_response({})

    # ---- Run 接口 ----

    async def exec(self, request: web.Request, id: str, grant: Grant) -> web.Response:
        body = await _json(request, {"cmd"}, {"env", "timeout"})
        cmd, env, timeout = body["cmd"], body.get("env") or {}, body.get("timeout", 60)
        if not isinstance(cmd, list) or not cmd or not all(isinstance(a, str) for a in cmd):
            raise ValueError("cmd 必须是非空的字符串列表")
        if not isinstance(env, dict):
            raise ValueError("env 必须是对象")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) \
                or not 0 < timeout <= MAX_EXEC_TIMEOUT:
            raise ValueError(f"timeout 须大于 0 且不超过 {MAX_EXEC_TIMEOUT} 秒")
        start = time.monotonic()
        entry: dict[str, Any] = {"exit_code": None, "timed_out": False, "truncated": False}
        try:
            result = await self.provider.exec(id, cmd, env, timeout)
            entry = {k: getattr(result, k) for k in entry}
        except BaseException as e:
            entry["error"] = type(e).__name__
            raise
        finally:
            self._record(id, grant.run_id, cmd, entry, time.monotonic() - start)
        return web.json_response({
            **entry, "stdout": base64.b64encode(result.stdout).decode(),
            "stderr": base64.b64encode(result.stderr).decode(), "duration_s": result.duration_s})

    def _record(self, id: str, run_id: str, cmd: list[str], entry: dict, duration: float) -> None:
        # 不记环境变量和输出
        command = shlex.join(cmd)[:4000]
        line = json.dumps({"time": datetime.now(timezone.utc).isoformat(), "run_id": run_id, "sandbox": id,
                           "command": command, "duration_s": round(duration, 3), **entry}) + "\n"
        try:
            fd = os.open(self.log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, "a") as f:
                os.fchmod(f.fileno(), 0o600)
                f.write(line)
        except OSError:
            log.exception("写命令记录失败")

    async def put_files(self, request: web.Request, id: str, grant: Grant) -> web.Response:
        path = workspace_path(request.query.get("path", ""))
        async with self.file_locks.setdefault(id, asyncio.Lock()):
            await self.provider.put(id, path, await _read(request, MAX_FILES))
        return web.json_response({})

    async def get_files(self, request: web.Request, id: str, grant: Grant) -> web.StreamResponse:
        path = workspace_path(request.query.get("path", ""))
        async with self.file_locks.setdefault(id, asyncio.Lock()):
            archive = await self.provider.get(id, path, MAX_FILES)
            response = web.StreamResponse(headers={
                "Content-Type": "application/x-tar", "X-Skipped": _skipped_header(archive.skipped)})
            response.content_length = len(archive.data)
            if not self.current(id, grant):
                return _unauthorized()
            asyncio.current_task().response = response
            await response.prepare(request)
            view = memoryview(archive.data)
            try:
                # 分块发送，中途回收凭证就断开
                for offset in range(0, len(view), 65536):
                    if not self.current(id, grant):
                        raise asyncio.CancelledError
                    await response.write(view[offset:offset + 65536])
                await response.write_eof()
            except BaseException:
                if request.transport is not None:
                    request.transport.abort()
                raise
            return response

    # ---- 清理 ----

    async def clean(self) -> None:
        try:
            expired = [i.id for i in await self.provider.list() if i.expires_at <= time.time()]
        except Exception:
            log.exception("清理到期沙箱失败")
            return
        for id in expired:
            try:
                await self.destroy(id)
            except Exception:
                log.exception("销毁到期沙箱 %s 失败", id)

    async def background(self, app: web.Application):
        await self.clean()

        async def loop() -> None:
            while True:
                await asyncio.sleep(CLEAN_INTERVAL)
                await self.clean()

        task = asyncio.create_task(loop())
        yield
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


@web.middleware
async def errors(request: web.Request, handler: Any) -> web.StreamResponse:
    try:
        return await handler(request)
    except SandboxError as e:
        status, kind = next((s, k) for cls, s, k in ERRORS if isinstance(e, cls))
        return _error(status, kind, str(e))
    except UnicodeError:
        return _error(400, "bad_request", "含有无法编码的字符")
    except (ValueError, TypeError, OverflowError) as e:
        log.info("请求参数错误", exc_info=True)
        return _error(400, "bad_request", str(e))
    except web.HTTPException:
        raise
    except Exception:
        log.exception("处理请求出错")
        return _error(500, "internal", "内部错误")


SERVICE = web.AppKey("service", Service)


def make_app(provider: SandboxProvider, admin_token: str, log_path: Path) -> web.Application:
    s = Service(provider, admin_token, log_path)
    app = web.Application(middlewares=[errors])
    app[SERVICE] = s
    one = "/v1/sandboxes/{id}"
    app.add_routes([
        web.post("/v1/sandboxes", s.admin_only(s.create)),
        web.get("/v1/sandboxes", s.admin_only(s.list)),
        web.delete(one, s.admin_only(s.delete)),
        web.post(one + "/suspend", s.admin_only(s.suspend)),
        web.post(one + "/resume", s.admin_only(s.resume)),
        web.put(one + "/grant", s.admin_only(s.put_grant)),
        web.delete(one + "/grant", s.admin_only(s.delete_grant)),
        web.post(one + "/exec", s.run_only(s.exec)),
        web.put(one + "/files", s.run_only(s.put_files)),
        web.get(one + "/files", s.run_only(s.get_files)),
    ])
    app.cleanup_ctx.append(s.background)
    return app
