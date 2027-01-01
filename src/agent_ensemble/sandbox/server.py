"""沙箱服务的 HTTP 接口。管理凭证给内核，Run 凭证给 harness，验收组凭证给 verifier，三者不能互换。

验收组：内核登记组名、固定的镜像、规格、网络和数量上限。持组凭证只能在组里建沙箱、放文件、执行、
销毁和查询存活。回收或到期时组里的沙箱全部销毁。
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shlex
import time
from dataclasses import asdict, dataclass, field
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
GROUP_ID = re.compile(r"check-[A-Za-z0-9_-]{1,40}")  # 组里沙箱的 run_id 是 组名.后缀，组名里不能有点
GROUP_SANDBOX_LIFETIME = 3600
MAX_GROUP_LIVE, MAX_GROUP_TOTAL = 64, 100_000
ERRORS = ((Conflict, 409, "conflict"), (SandboxNotFound, 404, "sandbox_not_found"),
          (ImageNotFound, 422, "image_not_found"), (Unsupported, 422, "unsupported"),
          (ResourceExceeded, 413, "resource_exceeded"), (PlatformError, 502, "platform_error"),
          (SandboxError, 409, "sandbox_error"))


@dataclass(eq=False)
class Grant:
    digest: bytes
    expires_at: float
    run_id: str


@dataclass(eq=False)
class Group:
    name: str
    digest: bytes
    expires_at: float
    image: str
    resources: Resources
    egress: list[str]
    max_live: int
    max_total: int
    total: int = 0  # 累计要过几个沙箱
    pending: int = 0  # 正在创建
    boxes: dict[str, str] = field(default_factory=dict)  # 组建出的沙箱 -> 它的 run_id，销毁后也留着
    dead: set[str] = field(default_factory=set)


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
        self.groups: dict[str, Group] = {}  # 凭证还有效的组
        # 登记过、沙箱还没确认清干净的组和到期时间。落盘：重启后凭证没了，靠它找出要销毁的沙箱
        self.ledger_path = log_path.with_name("groups.json")
        self.ledger: dict[str, float] = self._load_ledger()
        self.previous = set(self.ledger)  # 上个进程登记的组。它发出的创建可能迟到，记到过期为止
        self.creating: dict[str, set[asyncio.Task]] = {}  # 组名 -> 正在创建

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
        for group in self.groups.values():
            if id in group.boxes:
                group.dead.add(id)

    # ---- 验收组 ----

    def _load_ledger(self) -> dict[str, float]:
        try:
            found = json.loads(self.ledger_path.read_text())
            return {str(k): float(v) for k, v in found.items() if GROUP_ID.fullmatch(k)}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, TypeError, AttributeError):
            log.exception("读不了验收组记录，遗留的沙箱只能等到期清理")
            return {}

    def _save_ledger(self, ledger: dict[str, float]) -> None:
        temporary = self.ledger_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(ledger))
        temporary.replace(self.ledger_path)
        self.ledger = ledger

    def group_current(self, group: Group) -> bool:
        return self.groups.get(group.name) is group and time.time() < group.expires_at

    def revoke_group(self, name: str) -> None:
        """凭证立即失效，中止正在执行的请求。沙箱由 purge_group 销毁。"""
        if group := self.groups.pop(name, None):
            for id in (f"group:{name}", *group.boxes):
                for task in self.inflight.get(id, ()):
                    task.cancel()

    async def purge_group(self, name: str) -> None:
        """销毁已回收的组里的全部沙箱，确认干净后不再记。"""
        if creating := self.creating.get(name):
            await asyncio.wait(set(creating))  # 建到一半的等它建完才找得到
        failed = None
        for info in await self.provider.list():
            if info.run_id.startswith(name + "."):
                try:
                    await self.destroy(info.id)
                except SandboxError as e:
                    failed = e
        if failed:
            raise failed
        late = name in self.previous and time.time() < self.ledger.get(name, 0)
        if name in self.ledger and not self.creating.get(name) and not late:
            self._save_ledger({k: v for k, v in self.ledger.items() if k != name})

    def admin_only(self, handler):
        async def wrapped(request: web.Request) -> web.StreamResponse:
            if not hmac.compare_digest(hashlib.sha256(_bearer(request)).digest(), self.admin):
                return _unauthorized()
            return await handler(request)
        return wrapped

    def run_only(self, handler):
        async def wrapped(request: web.Request) -> web.StreamResponse:
            id = request.match_info["id"]
            grant = self.grants.get(id)
            # 沙箱不存在也做一次比较，各种失败返回一样的结果
            same = hmac.compare_digest(hashlib.sha256(_bearer(request)).digest(),
                                       grant.digest if grant else bytes(32))
            if grant is None or not same or not self.current(id, grant):
                return _unauthorized()
            return await self._bounded(request, id, grant.expires_at, lambda: self.current(id, grant),
                                       lambda: handler(request, id, grant))
        return wrapped

    def _group(self, request: web.Request) -> Group | None:
        group = self.groups.get(request.match_info["group"])
        same = hmac.compare_digest(hashlib.sha256(_bearer(request)).digest(),
                                   group.digest if group else bytes(32))
        return group if group is not None and same and self.group_current(group) else None

    def group_only(self, handler):
        """验收组凭证。路径里的沙箱必须是这个组建的，别的一律当作凭证无效。"""
        async def wrapped(request: web.Request) -> web.StreamResponse:
            if (group := self._group(request)) is None:
                return _unauthorized()
            id = request.match_info.get("id")
            if id is not None and id not in group.boxes:
                return _unauthorized()
            return await handler(request, group)
        return wrapped

    def group_work(self, handler):
        """组里沙箱上的执行和放文件，和 Run 的请求一样受并发、回收和到期控制。"""
        async def wrapped(request: web.Request, group: Group) -> web.StreamResponse:
            id = request.match_info["id"]
            grant = Grant(group.digest, group.expires_at, group.boxes[id])
            return await self._bounded(request, id, group.expires_at, lambda: self.group_current(group),
                                       lambda: handler(request, id, grant))
        return self.group_only(wrapped)

    async def _bounded(self, request: web.Request, key: str, expires_at: float, current, work):
        """在单独的任务里处理请求，回收凭证或到期时可以中止。"""
        tasks = self.inflight.setdefault(key, set())
        if len(tasks) >= MAX_INFLIGHT:
            return _error(409, "busy", "该沙箱的并发请求过多")
        task = asyncio.create_task(work())
        tasks.add(task)
        try:
            await asyncio.wait({task}, timeout=max(0, expires_at - time.time()))
        finally:
            if not task.done():
                task.cancel()
                await asyncio.wait({task})
            tasks.discard(task)
            if not tasks and self.inflight.get(key) is tasks:
                del self.inflight[key]
        sent = getattr(task, "response", None)
        if sent is not None:  # 响应已开始发送，不能再换成别的
            if not task.cancelled():
                task.exception()
            return sent
        if task.cancelled() or not current():
            if not task.cancelled():
                task.exception()
            return _unauthorized()
        try:
            return task.result()
        except SandboxNotFound as e:  # 404 只用于管理接口
            return _error(409, "sandbox_not_found", str(e))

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

    async def put_group(self, request: web.Request) -> web.Response:
        name = request.match_info["group"]
        body = await _json(request, {"token", "expires_at", "image", "resources", "egress",
                                     "max_live", "max_total"})
        digest, expires = parse_grant(body, self.admin)
        if not GROUP_ID.fullmatch(name):
            raise ValueError("组名须为 check- 开头的字母、数字、下划线和连字符")
        if not time.time() < expires <= time.time() + 31536000:
            raise ValueError("过期时间须在当前时间之后，且不超过一年")
        names = {"cpus", "memory_mb", "disk_mb", "pids"}
        resources, live, total = body["resources"], body["max_live"], body["max_total"]
        if not isinstance(resources, dict) or set(resources) != names:
            raise ValueError(f"resources 需要字段 {sorted(names)}")
        if type(live) is not int or type(total) is not int \
                or not 0 < live <= MAX_GROUP_LIVE or not 0 < total <= MAX_GROUP_TOTAL:
            raise ValueError("max_live、max_total 须为范围内的正整数")
        spec = SandboxSpec(name, body["image"], Resources(**resources), body["egress"])  # 借它校验
        if name in self.ledger:
            raise Conflict("这个组名已经用过")
        self._save_ledger({**self.ledger, name: float(expires)})  # 先记下，记不下就不发凭证
        self.groups[name] = Group(name, digest, float(expires), spec.image, spec.resources,
                                  list(spec.egress), live, total)
        return web.json_response({})

    async def delete_group(self, request: web.Request) -> web.Response:
        name = request.match_info["group"]
        self.revoke_group(name)
        if name in self.ledger:
            await self.purge_group(name)
        return web.json_response({})

    async def list_groups(self, request: web.Request) -> web.Response:
        return web.json_response([{"name": g.name, "expires_at": g.expires_at} for g in self.groups.values()])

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
        # 验收容器（运行包有 verify）不调用模型，什么模型凭证都不给
        if self.oauth_file and "verify" not in packet:  # 订阅模式：凭证只经这里进 harness 的标准输入，内核拿不到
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

    # ---- 验收组接口 ----

    async def group_create(self, request: web.Request, group: Group) -> web.StreamResponse:
        await _json(request, set())  # 镜像、规格和网络一律用登记的

        async def build() -> web.Response:
            # 读请求体之后到计数之间没有 await，并发请求不会一起越过上限
            if not self.group_current(group):
                return _unauthorized()
            if len(group.boxes) - len(group.dead) + group.pending >= group.max_live:
                return _error(409, "limit_exceeded", f"验收组同时最多 {group.max_live} 个沙箱")
            if group.total >= group.max_total:
                return _error(409, "limit_exceeded", f"验收组累计最多 {group.max_total} 个沙箱")
            group.total += 1
            group.pending += 1
            # 单独的任务：请求被中止或组被回收时照样建完，建完发现组没了就销毁
            task = asyncio.create_task(self._group_build(group))
            creating = self.creating.setdefault(group.name, set())
            creating.add(task)

            def finished(done: asyncio.Task) -> None:
                creating.discard(done)
                if not creating and self.creating.get(group.name) is creating:
                    del self.creating[group.name]
                done.cancelled() or done.exception()

            task.add_done_callback(finished)
            return web.json_response(await asyncio.shield(task))

        return await self._bounded(request, f"group:{group.name}", group.expires_at,
                                   lambda: self.group_current(group), build)

    async def _group_build(self, group: Group) -> dict:
        run_id = f"{group.name}.{secrets.token_hex(4)}"
        lifetime = max(1, min(GROUP_SANDBOX_LIFETIME, group.expires_at - time.time()))
        try:
            id = await self.provider.create(SandboxSpec(
                run_id, group.image, group.resources, group.egress, max_lifetime=timedelta(seconds=lifetime)))
        finally:
            group.pending -= 1
        group.boxes[id] = run_id  # 和上一行之间没有 await，数量不会重复算
        if not self.group_current(group):
            await self.destroy(id)
            raise SandboxNotFound("验收组已经回收")
        return {"id": id, "expires_at": (await self._find(id)).expires_at}

    async def group_alive(self, request: web.Request, group: Group) -> web.Response:
        id = request.match_info["id"]
        alive = id not in group.dead and any(
            i.id == id and i.status == "running" for i in await self.provider.list())
        return web.json_response({"alive": alive})

    async def group_delete(self, request: web.Request, group: Group) -> web.Response:
        id = request.match_info["id"]
        if id not in group.dead:
            await self.destroy(id)
        return web.json_response({})

    # ---- 清理 ----

    async def clean_harnesses(self) -> None:
        try:
            for info in await self.harness.list():
                if info.expires_at <= time.time():
                    await self.harness.destroy(info.id)
        except Exception:
            log.exception("清理到期 harness 失败")

    async def clean_groups(self) -> None:
        for name, group in list(self.groups.items()):
            if group.expires_at <= time.time():
                self.revoke_group(name)
        for name in [n for n in self.ledger if n not in self.groups]:
            try:
                await self.purge_group(name)
            except Exception:
                log.exception("清理验收组 %s 失败", name)

    async def clean(self) -> None:
        if self.harness:
            await self.clean_harnesses()
        await self.clean_groups()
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
    member = "/v1/groups/{group}/sandboxes"
    app.add_routes([
        web.post("/v1/images/pin", s.admin_only(s.pin)),
        web.post("/v1/sandboxes", s.admin_only(s.create)),
        web.get("/v1/sandboxes", s.admin_only(s.list)),
        web.delete(one, s.admin_only(s.delete)),
        web.post(one + "/suspend", s.admin_only(s.suspend)),
        web.post(one + "/resume", s.admin_only(s.resume)),
        web.put(one + "/grant", s.admin_only(s.put_grant)),
        web.delete(one + "/grant", s.admin_only(s.delete_grant)),
        web.get("/v1/groups", s.admin_only(s.list_groups)),
        web.put("/v1/groups/{group}/grant", s.admin_only(s.put_group)),
        web.delete("/v1/groups/{group}/grant", s.admin_only(s.delete_group)),
        web.post(member, s.group_only(s.group_create)),
        web.get(member + "/{id}", s.group_only(s.group_alive)),
        web.delete(member + "/{id}", s.group_only(s.group_delete)),
        web.post(member + "/{id}/exec", s.group_work(s.exec)),
        web.put(member + "/{id}/files", s.group_work(s.put_files)),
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
