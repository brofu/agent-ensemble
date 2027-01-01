"""用 docker 命令行实现沙箱。参数一律用列表，不经过 shell。"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import logging
import math
import os
import re
import secrets
import tarfile
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from . import egress
from .archive import clean_archive
from .provider import (Archive, Capabilities, ExecResult, ImageNotFound, Isolation, PlatformError, ResourceExceeded,
                       SandboxError, SandboxInfo, SandboxNotFound, SandboxSpec, Unsupported, valid_image,
                       workspace_path)

log = logging.getLogger(__name__)

SANDBOX_ID = re.compile(r"ens-sb-[0-9a-f]{16}")
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,255}")
OUTPUT_LIMIT = 1 << 20
# 按摘要固定，amd64 和 arm64 都有
EGRESS_BASE = "python:3.13-slim@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f"
TRANSFER_TIMEOUT = 120

# $1 是目标路径。解析后仍须在 /workspace 下
PUT_SCRIPT = """
p=$(realpath -m -- "$1") || exit 4
case "$p" in /workspace|/workspace/*) ;; *) exit 3;; esac
mkdir -p -- "$p" && exec timeout -k 2 110 tar -xf - -C "$p"
"""
GET_SCRIPT = """
p=$(realpath -e -- "$1") || exit 4
case "$p" in /workspace|/workspace/*) ;; *) exit 3;; esac
if [ -d "$p" ]; then exec timeout -k 2 110 tar -C "$p" -cf - .
else exec timeout -k 2 110 tar -C "${p%/*}" -cf - -- "${p##*/}"; fi
"""


@dataclass
class _Done:
    code: int | None  # None 表示超过硬期限被杀
    out: bytes
    err: bytes
    truncated: bool
    overflowed: bool


async def _run(args: list[str], *, input: bytes | None = None, timeout: float = 60,
               out_limit: int = OUTPUT_LIMIT, err_limit: int = 65536, stop_on_overflow: bool = False) -> _Done:
    """运行一个命令。超出上限的输出读走丢弃，内存不随输出增长。"""
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.DEVNULL if input is None else asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    except OSError as e:
        log.error("无法启动 %s：%s", args[0], e)
        raise PlatformError("无法执行 docker 命令") from None
    buffers = [bytearray(), bytearray()]
    truncated = False
    overflowed = False

    async def drain(stream, buffer: bytearray, limit: int, is_stdout: bool) -> None:
        nonlocal truncated, overflowed
        while chunk := await stream.read(65536):
            room = limit - len(buffer)
            buffer += chunk[:room]
            if len(chunk) > room:
                truncated = True
                if stop_on_overflow and is_stdout:
                    overflowed = True
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()

    async def feed() -> None:
        if input is None:
            return
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            proc.stdin.write(input)
            await proc.stdin.drain()
        proc.stdin.close()

    tasks = [asyncio.create_task(c) for c in (
        feed(), drain(proc.stdout, buffers[0], out_limit, True),
        drain(proc.stderr, buffers[1], err_limit, False), proc.wait())]
    code: int | None = None
    try:
        done, pending = await asyncio.wait(tasks, timeout=timeout)
        if not pending:
            code = proc.returncode
    finally:
        # 超时或被取消时杀掉 docker 客户端
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        _, pending = await asyncio.wait(tasks, timeout=2)
        for task in pending:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return _Done(code, bytes(buffers[0]), bytes(buffers[1]), truncated, overflowed)


def _env_file(env: dict[str, str]) -> str:
    """环境变量经临时文件传给 docker，值不出现在进程列表里。"""
    lines = []
    for name, value in env.items():
        if not isinstance(name, str) or not ENV_NAME.fullmatch(name):
            raise ValueError("环境变量名不合法")
        if not isinstance(value, str) or any(c in value for c in "\0\r\n") or len(value.encode()) > 32768:
            raise ValueError("环境变量值不能含换行或空字符，且不超过 32 KiB")
        lines.append(f"{name}={value}\n".encode())
    fd, path = tempfile.mkstemp(prefix="ens-env-")
    with os.fdopen(fd, "wb") as f:
        f.writelines(lines)
    return path


def _spec_hash(spec: SandboxSpec) -> str:
    data = {**asdict(spec), "egress": sorted(spec.egress), "max_lifetime": spec.max_lifetime.total_seconds()}
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


class DockerProvider:
    def __init__(self, docker: str = "docker") -> None:
        self.docker = docker
        self._run_locks: dict[str, asyncio.Lock] = {}
        self._image_lock = asyncio.Lock()
        self._creating: set[str] = set()
        self._oom: dict[str, int] = {}
        self._tasks: set[asyncio.Task] = set()

    def capabilities(self) -> Capabilities:
        return Capabilities(isolation=Isolation.CONTAINER, suspend=True, egress=True)

    # ---- docker 调用 ----

    async def _cli(self, *args: str, **kw) -> _Done:
        return await _run([self.docker, *args], **kw)

    async def _must(self, *args: str, **kw) -> bytes:
        done = await self._cli(*args, **kw)
        if done.code != 0:
            log.error("docker %s 失败（%s）：%s", args[0], done.code, done.err.decode("utf-8", "replace"))
            raise PlatformError("沙箱平台出错")
        return done.out

    async def _inspect(self, *args: str) -> list[dict]:
        done = await self._cli(*args, out_limit=64 << 20)
        try:
            found = json.loads(done.out or b"[]")
        except ValueError:
            found = []
        errors = done.err.decode("utf-8", "replace").lower()
        # 只有“不存在”可以忽略，其余是平台故障
        if done.code != 0 and ("no such" not in errors and "not found" not in errors):
            log.error("docker inspect 失败：%s", errors)
            raise PlatformError("沙箱平台出错")
        return found

    async def _container(self, id: str) -> dict | None:
        found = await self._inspect("container", "inspect", id)
        if found and found[0]["Config"]["Labels"].get("ens.managed") == "1":
            return found[0]
        return None

    async def _running(self, id: str) -> None:
        if not isinstance(id, str) or not SANDBOX_ID.fullmatch(id):
            raise SandboxNotFound("沙箱不存在")
        info = await self._container(id)
        if info is None:
            raise SandboxNotFound("沙箱不存在")
        if info["State"]["Paused"]:
            raise SandboxError("沙箱已挂起")
        if not info["State"]["Running"]:
            raise SandboxNotFound("沙箱已停止")

    async def _still_there(self, id: str) -> None:
        """命令失败后区分：是命令自己失败，还是容器没了。"""
        info = await self._container(id)
        if info is not None and info["State"]["Running"]:
            return
        if info is not None and info["State"]["OOMKilled"]:
            raise ResourceExceeded("内存超限，沙箱已停止")
        raise SandboxNotFound("沙箱不存在或已停止")

    # ---- 锁定镜像 ----

    async def pin(self, image: str) -> str:
        """返回镜像 ID。另打一个标签，重新构建后旧镜像不会变成无主镜像被清掉。标签不自动清理。"""
        if not valid_image(image):
            raise ValueError("image 不合法")
        found = await self._inspect("image", "inspect", image)
        if not found:
            raise ImageNotFound("本地没有这个镜像")
        id = found[0]["Id"]
        await self._must("tag", id, f"ens-frozen:{id.removeprefix('sha256:')[:32]}")
        return id

    # ---- 创建与销毁 ----

    async def create(self, spec: SandboxSpec) -> str:
        if spec.min_isolation > Isolation.CONTAINER:
            raise Unsupported("Docker 实现只提供容器级隔离")
        # 调用方取消也让创建走完，避免守护进程在清理之后才建出资源
        task = asyncio.create_task(self._create_locked(spec))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return await asyncio.shield(task)

    async def _create_locked(self, spec: SandboxSpec) -> str:
        async with self._run_locks.setdefault(spec.run_id, asyncio.Lock()):
            digest = _spec_hash(spec)
            for info, labels in await self._scan(spec.run_id):
                alive = info.status in ("running", "suspended") and info.expires_at > time.time()
                if alive and labels.get("ens.spec") != digest:
                    raise SandboxError("该 run_id 已有规格不同的沙箱")
                if alive and (not labels.get("ens.egress") or await self._proxy_alive(info.id)):
                    return info.id
                await self.destroy(info.id)
            found = await self._inspect("image", "inspect", spec.image)
            if not found:
                raise ImageNotFound("本地没有这个镜像")
            if found[0]["Config"].get("Volumes"):
                raise Unsupported("镜像声明了 VOLUME，无法限制磁盘用量")
            id = f"ens-sb-{secrets.token_hex(8)}"
            self._creating.add(id)
            try:
                await self._build(id, spec, digest)
            except BaseException:
                try:
                    await self.destroy(id)
                except SandboxError:
                    log.exception("清理未建成的沙箱 %s 失败", id)
                raise
            finally:
                self._creating.discard(id)
            return id

    async def _build(self, id: str, spec: SandboxSpec, digest: str) -> None:
        r = spec.resources
        labels = {"ens.managed": "1", "ens.id": id, "ens.run_id": spec.run_id, "ens.spec": digest,
                  "ens.expires": str(math.ceil(time.time() + spec.max_lifetime.total_seconds())),
                  "ens.egress": "1" if spec.egress else ""}
        label_args = [a for k, v in labels.items() for a in ("--label", f"{k}={v}")]
        hardening = ["--pull", "never", "--read-only", "--user", "1000:1000", "--cap-drop", "ALL",
                     "--security-opt", "no-new-privileges", "--no-healthcheck"]
        network = ["--network", "none"]
        if spec.egress:
            image = await self._egress_image()
            net = f"{id}-net"
            await self._must("network", "create", "--internal",
                             "-o", "com.docker.network.bridge.gateway_mode_ipv4=isolated", *label_args, net)
            proxy = f"{id}-proxy"
            await self._must(
                "create", "--name", proxy, *label_args, *hardening, "--network", net,
                "--network-alias", "ens-proxy", "--memory", "64m", "--memory-swap", "64m",
                "--pids-limit", "64", "--log-opt", "max-size=1m", "--log-opt", "max-file=2",
                image, *spec.egress)
            await self._must("network", "connect", "bridge", proxy)
            await self._must("start", proxy)
            await self._wait_proxy(proxy)
            # 外部域名的解析指向不存在的服务器，只剩容器名可解析
            network = ["--network", net, "--dns", "127.0.0.1"]
            for name in ("NO_PROXY", "no_proxy"):  # 沙箱里自己起的服务不走代理，WebKit 不会自动跳过
                network += ["-e", f"{name}=localhost,127.0.0.1,::1"]
            for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
                network += ["-e", f"{name}=http://ens-proxy:{egress.PORT}"]
        memory = f"{r.memory_mb + r.disk_mb + 64}m"  # 内存盘占用的也是内存
        tmpfs = "rw,nosuid,nodev,uid=1000,gid=1000"
        await self._must(
            "run", "-d", "--name", id, *label_args, *hardening, *network, "--init",
            # 不落日志：沙箱能往主进程的标准输出写，否则会占满宿主机磁盘
            "--log-driver", "none",
            "--cpus", f"{r.cpus:.3f}", "--memory", memory, "--memory-swap", memory,
            "--pids-limit", str(r.pids), "--shm-size", "16m",
            "--tmpfs", f"/workspace:{tmpfs},exec,mode=755,size={r.disk_mb}m",
            "--tmpfs", f"/tmp:{tmpfs},exec,mode=1777,size=64m",
            "--workdir", "/workspace", "-e", "HOME=/workspace/.home",
            "--entrypoint", "/bin/sleep", spec.image, "infinity")
        await self._must("exec", id, "/bin/mkdir", "-p", "/workspace/.home")

    async def _egress_image(self) -> str:
        source = Path(egress.__file__).read_bytes()
        tag = f"ens-egress:{hashlib.sha256(EGRESS_BASE.encode() + source).hexdigest()[:12]}"
        async with self._image_lock:
            if await self._inspect("image", "inspect", tag):
                return tag
            dockerfile = (f"FROM {EGRESS_BASE}\nCOPY egress.py /egress.py\nUSER 1000:1000\n"
                          'ENTRYPOINT ["python", "-I", "-u", "/egress.py"]\n').encode()
            context = io.BytesIO()
            with tarfile.open(fileobj=context, mode="w") as tar:
                for name, data in (("Dockerfile", dockerfile), ("egress.py", source)):
                    info = tarfile.TarInfo(name)
                    info.size, info.mode = len(data), 0o644
                    tar.addfile(info, io.BytesIO(data))
            await self._must("build", "--network", "none", "-t", tag, "-", input=context.getvalue(), timeout=180)
        return tag

    async def _wait_proxy(self, proxy: str) -> None:
        for _ in range(100):
            if b'"listening"' in await self._must("logs", proxy):
                return
            if not await self._proxy_state(proxy):
                break
            await asyncio.sleep(0.05)
        log.error("出口代理 %s 没有启动", proxy)
        raise PlatformError("出口代理没有启动")

    async def _proxy_state(self, proxy: str) -> bool:
        info = await self._container(proxy)
        return info is not None and info["State"]["Running"]

    async def _proxy_alive(self, id: str) -> bool:
        return await self._proxy_state(f"{id}-proxy")

    async def destroy(self, id: str) -> None:
        if not isinstance(id, str) or not SANDBOX_ID.fullmatch(id):
            return  # 不是本实现建的，绝不拿去调 docker
        failed = False
        for args in (["rm", "-f", "-v", id], ["rm", "-f", "-v", f"{id}-proxy"], ["network", "rm", f"{id}-net"]):
            for attempt in range(3):
                done = await self._cli(*args)
                message = done.err.decode("utf-8", "replace").lower()
                if done.code == 0 or "no such" in message or "not found" in message:
                    break
                await asyncio.sleep(0.3 * (attempt + 1))
            else:
                log.error("docker %s 失败：%s", " ".join(args), message)
                failed = True
        self._oom.pop(id, None)
        if failed:
            raise PlatformError("销毁沙箱失败")

    # ---- 查询、挂起 ----

    async def _scan(self, run_id: str | None = None) -> list[tuple[SandboxInfo, dict]]:
        filters = ["--filter", "label=ens.managed=1"]
        if run_id is not None:
            filters += ["--filter", f"label=ens.run_id={run_id}"]
        names = (await self._must("ps", "-a", *filters, "--format", "{{.Names}}")).decode().split()
        nets = (await self._must("network", "ls", *filters, "--format", "{{.Name}}")).decode().split()
        found: dict[str, tuple[str, dict]] = {}
        # 只剩网络或代理的残留也要列出来，便于清理
        for net in await self._inspect("network", "inspect", *nets) if nets else []:
            found[net["Labels"].get("ens.id", "")] = ("broken", net["Labels"])
        for c in await self._inspect("container", "inspect", *names) if names else []:
            labels, state = c["Config"]["Labels"], c["State"]
            id = labels.get("ens.id", "")
            if c["Name"].lstrip("/") != id:
                found.setdefault(id, ("broken", labels))
            else:
                status = "suspended" if state["Paused"] else "running" if state["Running"] else "exited"
                found[id] = (status, labels)
        result = []
        for id, (status, labels) in found.items():
            if not SANDBOX_ID.fullmatch(id):
                continue
            if id in self._creating:
                status = "creating"
            try:
                expires = float(labels["ens.expires"])
            except (KeyError, ValueError):
                expires = 0.0
            result.append((SandboxInfo(id, labels.get("ens.run_id", ""), status, expires), labels))
        return result

    async def list(self) -> list[SandboxInfo]:
        return [info for info, _ in await self._scan()]

    async def suspend(self, id: str) -> None:
        await self._toggle(id, "pause", True)

    async def resume(self, id: str) -> None:
        await self._toggle(id, "unpause", False)

    async def _toggle(self, id: str, verb: str, paused: bool) -> None:
        if not SANDBOX_ID.fullmatch(id) or (info := await self._container(id)) is None \
                or not info["State"]["Running"]:
            raise SandboxNotFound("沙箱不存在或已停止")
        if info["State"]["Paused"] == paused:
            return
        done = await self._cli(verb, id)
        if done.code != 0:
            now = await self._container(id)
            if now is None or now["State"]["Paused"] != paused:
                log.error("docker %s 失败：%s", verb, done.err.decode("utf-8", "replace"))
                raise PlatformError("挂起或恢复失败")

    # ---- 执行与传文件 ----

    async def exec(self, id: str, cmd: list[str], env: dict[str, str], timeout: float) -> ExecResult:
        if not isinstance(cmd, list) or not cmd or not all(isinstance(a, str) and "\0" not in a for a in cmd):
            raise ValueError("cmd 必须是非空的字符串列表")
        if sum(len(a.encode()) + 1 for a in cmd) > 100_000:
            raise ValueError("命令过长，长内容请先写成文件")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0.001 <= timeout <= 86400:
            raise ValueError("timeout 不合法")
        await self._running(id)
        env_path = _env_file(env) if env else None
        try:
            start = time.monotonic()
            done = await self._cli(
                "exec", *(["--env-file", env_path] if env_path else []), id,
                "/usr/bin/timeout", "-k", "1", f"{timeout:.3f}", *cmd,
                timeout=timeout + 5, err_limit=OUTPUT_LIMIT)
            duration = time.monotonic() - start
        finally:
            if env_path:
                os.unlink(env_path)
        code = done.code
        timed_out = code is None or (code in (124, 137) and duration >= timeout)
        if code not in (0, None):
            await self._still_there(id)
            oom = await self._oom_killed(id)
            if code == 137 and oom and not timed_out:
                raise ResourceExceeded("内存超限，进程被杀")
            if done.out.startswith(b"OCI runtime exec failed") or done.err.startswith(b"OCI runtime exec failed"):
                log.error("docker exec 没能启动进程：%s", (done.out + done.err)[:2000])
                raise PlatformError("无法在沙箱里启动进程，可能是进程数已达上限")
        return ExecResult(code, done.out, done.err, done.truncated, timed_out, duration)

    async def _oom_killed(self, id: str) -> bool:
        """内核记录的 OOM 次数比上次多，说明这期间有进程因内存超限被杀。"""
        done = await self._cli("exec", id, "/bin/cat", "/sys/fs/cgroup/memory/memory.oom_control",
                               "/sys/fs/cgroup/memory.events", timeout=10)
        match = re.search(rb"^oom_kill (\d+)$", done.out, re.MULTILINE)
        if not match:
            return False
        count, before = int(match[1]), self._oom.get(id, 0)
        self._oom[id] = count
        return count > before

    async def put(self, id: str, path: str, archive: bytes) -> None:
        path = workspace_path(path)
        await self._running(id)
        done = await self._cli("exec", "-i", id, "/bin/sh", "-c", PUT_SCRIPT, "sh", path,
                               input=archive, timeout=TRANSFER_TIMEOUT)
        if done.code == 0:
            return
        await self._still_there(id)
        full = (b"No space left on device", b"Disk quota exceeded", b"Wrote only")
        if done.code == 137 or any(text in done.err for text in full):
            raise ResourceExceeded("沙箱空间不足")
        if done.code == 3:
            raise SandboxError("路径指向 /workspace 之外")
        log.warning("解包失败（%s）：%s", done.code, done.err[:2000])
        raise SandboxError("写入文件失败，归档可能有误")

    async def get(self, id: str, path: str, max_bytes: int) -> Archive:
        path = workspace_path(path)
        await self._running(id)
        done = await self._cli("exec", id, "/bin/sh", "-c", GET_SCRIPT, "sh", path, timeout=TRANSFER_TIMEOUT,
                               out_limit=max_bytes, stop_on_overflow=True)
        if done.overflowed:
            raise ResourceExceeded("取出的内容超过大小限制")
        if done.code not in (0, 1):  # tar 返回 1 是打包时文件有变化
            await self._still_there(id)
            if done.code == 3:
                raise SandboxError("路径指向 /workspace 之外")
            if done.code == 4:
                raise SandboxError("路径不存在")
            log.warning("打包失败（%s）：%s", done.code, done.err[:2000])
            raise SandboxError("读取文件失败")
        return await asyncio.to_thread(clean_archive, done.out, max_bytes)
