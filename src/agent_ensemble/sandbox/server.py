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

from ..http_util import bearer as _bearer
from ..http_util import error as _error
from ..http_util import json_body as _json
from ..http_util import parse_grant
from ..http_util import read as _read
from ..http_util import unauthorized as _unauthorized
from .harness import Conflict, DockerHarness
from .provider import (RUN_ID, ImageNotFound, Isolation, PlatformError, ResourceExceeded, Resources, SandboxError,
                       SandboxNotFound, SandboxProvider, SandboxSpec, Unsupported, workspace_path)

log = logging.getLogger(__name__)

MAX_FILES = 200 * 1024 * 1024
MAX_EXEC_TIMEOUT = 600
MAX_INFLIGHT = 16  # 每个沙箱同时处理的 Run 请求数
MAX_SKIPPED_HEADER = 4000
MAX_HARNESS_BODY = 8 * 1024 * 1024  # 运行包里有 check_files，转义后会变大
CLEAN_INTERVAL = 30
ERRORS = ((Conflict, 409, "conflict"), (SandboxNotFound, 404, "sandbox_not_found"),
          (ImageNotFound, 422, "image_not_found"), (Unsupported, 422, "unsupported"),
          (ResourceExceeded, 413, "resource_exceeded"), (PlatformError, 502, "platform_error"),
          (SandboxError, 409, "sandbox_error"))


@dataclass(eq=False)
class Grant:
    digest: bytes
    expires_at: float
    run_id: str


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
    def __init__(self, provider: SandboxProvider, admin_token: str, log_path: Path,
                 harness: DockerHarness | None = None, oauth_file: Path | None = None) -> None:
        self.provider = provider
        self.oauth_file = oauth_file
        self.harness = harness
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

    async def pin(self, request: web.Request) -> web.Response:
        body = await _json(request, {"image"})
        return web.json_response({"image": await self.provider.pin(body["image"])})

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
        digest, expires = parse_grant(body, self.admin)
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

    async def create_harness(self, request: web.Request) -> web.Response:
        try:
            body = json.loads(await _read(request, MAX_HARNESS_BODY))
        except (ValueError, RecursionError):
            raise ValueError("请求内容不是合法的 JSON") from None  # 不带内容，里面有凭证
        if not isinstance(body, dict) or set(body) != {"run_id", "packet", "max_lifetime_s"}:
            raise ValueError("需要字段 ['max_lifetime_s', 'packet', 'run_id']")
        run_id, packet, lifetime = body["run_id"], body["packet"], body["max_lifetime_s"]
        if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
            raise ValueError("run_id 不合法")
        if not isinstance(packet, dict):
            raise ValueError("packet 必须是对象")
        if isinstance(lifetime, bool) or not isinstance(lifetime, (int, float)) or not 0 < lifetime <= 31536000:
            raise ValueError("max_lifetime_s 必须大于 0 且不超过一年")
        if self.oauth_file:  # 订阅模式：凭证只经这里进 harness 的标准输入，内核拿不到
            try:
                token = self.oauth_file.read_text().strip()
            except OSError:
                token = ""
            if not token or not isinstance(packet.get("model"), dict):
                raise PlatformError("读不到订阅凭证，或运行包缺少 model")
            packet = {**packet, "model": {**packet["model"], "oauth": token}}
        data = json.dumps(packet, ensure_ascii=False).encode()
        return web.json_response({"id": await self.harness.create(run_id, data, lifetime)})

    async def list_harnesses(self, request: web.Request) -> web.Response:
        return web.json_response([
            {"id": i.id, "run_id": i.run_id, "status": i.status, "exit_code": i.exit_code,
             "error": await self.harness.error(i.id) if i.status == "exited" else ""}
            for i in await self.harness.list()])

    async def delete_harness(self, request: web.Request) -> web.Response:
        await self.harness.destroy(request.match_info["id"])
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
                "Content-Type": "application/x-tar", "X-Skipped": _skipped_header(archive.skipped),
                "X-Dir": "1" if archive.is_dir else "0"})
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

    async def clean_harnesses(self) -> None:
        try:
            for info in await self.harness.list():
                if info.expires_at <= time.time():
                    await self.harness.destroy(info.id)
        except Exception:
            log.exception("清理到期 harness 失败")

    async def clean(self) -> None:
        if self.harness:
            await self.clean_harnesses()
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
        if self.harness:
            # 出错只记日志：沙箱接口照常可用，创建 harness 时会再检查网络
            for step in (self.harness.purge, self.harness.ensure_network):
                try:
                    await step()
                except Exception:
                    log.exception("准备 harness 环境失败")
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


def make_app(provider: SandboxProvider, admin_token: str, log_path: Path,
             harness: DockerHarness | None = None, oauth_file: Path | None = None) -> web.Application:
    """harness 为 None 时不提供 harness 接口。"""
    s = Service(provider, admin_token, log_path, harness, oauth_file)
    app = web.Application(middlewares=[errors])
    app[SERVICE] = s
    one = "/v1/sandboxes/{id}"
    app.add_routes([
        web.post("/v1/images/pin", s.admin_only(s.pin)),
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
    if harness:
        app.add_routes([
            web.post("/v1/harnesses", s.admin_only(s.create_harness)),
            web.get("/v1/harnesses", s.admin_only(s.list_harnesses)),
            web.delete("/v1/harnesses/{id}", s.admin_only(s.delete_harness)),
        ])
    app.cleanup_ctx.append(s.background)
    return app
