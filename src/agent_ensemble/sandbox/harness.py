"""用 docker 启停 harness 容器。运行包带着凭证，只经标准输入传入。"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
import re
import secrets
import time
from dataclasses import dataclass

from .docker import DockerProvider, _run
from .provider import PlatformError, SandboxError, Unsupported

log = logging.getLogger(__name__)

IMAGE, NETWORK = "ens-harness:dev", "ens-control"
HARNESS_ID = re.compile(r"ens-h-[0-9a-f]{16}")
STOP_TIMEOUT = 10
START_TIMEOUT = 30
MAX_ERROR = 2000
MEMORY, CPUS, PIDS = "1g", 2, 512


class Conflict(SandboxError):
    pass


@dataclass(frozen=True)
class HarnessInfo:
    id: str
    run_id: str
    status: str  # running / exited
    exit_code: int | None
    expires_at: float


class DockerHarness:
    def __init__(self, image: str = IMAGE, network: str = NETWORK, docker: str = "docker",
                 scope: str = "1") -> None:
        """scope 是 ens.harness 标签的值，同一台机器上的几套服务靠它互不清理。"""
        self.image, self.network, self.scope = image, network, scope
        self.docker = DockerProvider(docker)  # 只借用它的命令封装
        self._locks: dict[str, asyncio.Lock] = {}
        self._creating: set[str] = set()
        self._tasks: set[asyncio.Task] = set()

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def ensure_network(self) -> None:
        """不存在就建；不是 internal 的网络会让 harness 上外网，拒绝使用。"""
        found = await self.docker._inspect("network", "inspect", self.network)
        if not found:
            await self.docker._cli("network", "create", "--internal", "--label", "ens.control=1", self.network)
            found = await self.docker._inspect("network", "inspect", self.network)
        if not found or not found[0]["Internal"]:
            log.error("网络 %s 建不出来或不是 internal", self.network)
            raise PlatformError("harness 网络不可用")

    async def create(self, run_id: str, packet: bytes, lifetime: float) -> str:
        # 调用方取消也让创建走完
        return await asyncio.shield(self._spawn(self._create(run_id, packet, lifetime)))

    async def _create(self, run_id: str, packet: bytes, lifetime: float) -> str:
        async with self._locks.setdefault(run_id, asyncio.Lock()):
            for info in await self.list(run_id):
                if info.status == "running":
                    if info.expires_at > time.time():
                        raise Conflict("该 run_id 已有存活的 harness")
                    await self.destroy(info.id)
            await self.ensure_network()
            if not await self.docker._inspect("image", "inspect", self.image):
                raise Unsupported("本地没有 harness 镜像")
            id = f"ens-h-{secrets.token_hex(8)}"
            self._creating.add(id)
            try:
                await self._start(id, run_id, packet, lifetime)
            except BaseException:
                try:
                    await self.destroy(id)
                except SandboxError:
                    log.exception("清理未启动的 harness %s 失败", id)
                raise
            finally:
                self._creating.discard(id)
            return id

    async def _start(self, id: str, run_id: str, packet: bytes, lifetime: float) -> None:
        tmpfs = "rw,nosuid,nodev,uid=1000,gid=1000"
        labels = {"ens.harness": self.scope, "ens.run_id": run_id,
                  "ens.expires": str(math.ceil(time.time() + lifetime))}
        await self.docker._must(
            "create", "--name", id, *[a for k, v in labels.items() for a in ("--label", f"{k}={v}")],
            # -a stdin 使标准输入在发送完后关闭
            "-i", "-a", "stdin", "-a", "stdout", "-a", "stderr",
            "--pull", "never", "--read-only", "--user", "1000:1000", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges", "--no-healthcheck", "--init",
            "--network", self.network, "--dns", "127.0.0.1",  # 只解析同一网络里的容器名
            "--log-driver", "json-file", "--log-opt", "max-size=256k", "--log-opt", "max-file=1",
            "--cpus", str(min(CPUS, os.cpu_count() or 1)), "--memory", MEMORY, "--memory-swap", MEMORY,
            "--pids-limit", str(PIDS), "--shm-size", "16m",
            "--tmpfs", f"/run/ens:{tmpfs},mode=700,size=256m",
            "--tmpfs", f"/tmp:{tmpfs},mode=1777,size=64m",
            self.image)
        # 这个客户端进程负责喂标准输入，一直陪到容器退出；输出丢弃
        attach = self._spawn(_run([self.docker.docker, "start", "-a", "-i", id], input=packet,
                                  timeout=lifetime + 60, out_limit=0, err_limit=0))
        deadline = time.monotonic() + START_TIMEOUT
        while True:
            exited = attach.done()
            info = await self._container(id)
            if info is not None and info["State"]["Status"] != "created":
                return
            if info is None or exited or time.monotonic() > deadline:
                log.error("harness 容器 %s 没能启动：%s", id, info and info["State"]["Error"])
                raise PlatformError("harness 容器没能启动")
            await asyncio.sleep(0.05)

    async def _container(self, id: str) -> dict | None:
        found = await self.docker._inspect("container", "inspect", id)
        if found and found[0]["Config"]["Labels"].get("ens.harness") == self.scope:
            return found[0]
        return None

    async def list(self, run_id: str | None = None) -> list[HarnessInfo]:
        filters = ["--filter", f"label=ens.harness={self.scope}"]
        if run_id is not None:
            filters += ["--filter", f"label=ens.run_id={run_id}"]
        names = (await self.docker._must("ps", "-a", *filters, "--format", "{{.Names}}")).decode().split()
        result = []
        for c in await self.docker._inspect("container", "inspect", *names) if names else []:
            id, labels, state = c["Name"].lstrip("/"), c["Config"]["Labels"], c["State"]
            if not HARNESS_ID.fullmatch(id):
                continue
            running = id in self._creating or state["Running"]
            with contextlib.suppress(KeyError, ValueError):
                result.append(HarnessInfo(id, labels["ens.run_id"], "running" if running else "exited",
                                          None if running else state["ExitCode"], float(labels["ens.expires"])))
        return result

    async def error(self, id: str) -> str:
        """标准错误的末尾。"""
        done = await self.docker._cli("logs", "--tail", "100", id, out_limit=0, err_limit=1 << 20)
        return done.err.decode("utf-8", "replace")[-MAX_ERROR:]

    async def destroy(self, id: str, stop: bool = True) -> None:
        if not HARNESS_ID.fullmatch(id) or (info := await self._container(id)) is None:
            return  # 不是本服务建的，或已经没了
        if stop and info["State"]["Running"]:
            await self.docker._cli("stop", "-t", str(STOP_TIMEOUT), id, timeout=STOP_TIMEOUT + 30)
        for attempt in range(3):
            done = await self.docker._cli("rm", "-f", "-v", id)
            message = done.err.decode("utf-8", "replace").lower()
            if done.code == 0 or "no such" in message:
                return
            await asyncio.sleep(0.3 * (attempt + 1))
        log.error("删除 harness %s 失败：%s", id, message)
        raise PlatformError("删除 harness 失败")

    async def purge(self) -> None:
        """服务启动时清掉遗留的容器，它们的沙箱凭证已经失效。"""
        await asyncio.gather(*[self.destroy(i.id, stop=False) for i in await self.list()])
