"""验收程序：每个程序项在一个全新的沙箱里执行（design.md 8）。和调度器一起在内核进程里运行。

结果只经内核记录。平台故障不算不通过：任务留在待验收，退避后重试。
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import io
import json
import logging
import posixpath
import secrets
import tarfile
import time
from collections.abc import AsyncIterator, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

import aiohttp

from ..sandbox.provider import WORKSPACE
from .dispatcher import Dispatcher, ServiceError
from .kernel import Conflict
from .profiles import PROFILES
from .states import IllegalTransition

log = logging.getLogger(__name__)

MAX_VERIFY = 2  # 同时验收的任务数
MAX_PROBE = 4
MAX_BROKEN = 3  # 同一项累计弄坏这么多次沙箱才算不通过
COMMAND_TIMEOUT = 600
PROBE_TIMEOUT = 60
PROBE_RUNS = 2  # 批准前每项试跑几次，挑出时好时坏的
LIFETIME = 3600
SWEEP = 30  # 清理无主验收沙箱的间隔（秒）
TAIL = 4000

# 腾出检查文件的位置。路径上的链接和同名的文件、目录都是产物带来的，删掉；
# __pycache__ 一并删掉，免得伪造的字节码顶替检查文件
CLEAR = r"""
cd /workspace || exit 1
clean() { if [ -e "$1" ] || [ -L "$1" ]; then chmod -R u+rwx -- "$1" 2>/dev/null; rm -rf -- "$1" || exit 1; fi; }
for p in "$@"; do
  d=. rest=$p
  clean ./__pycache__
  while [[ $rest == */* ]]; do
    d=$d/${rest%%/*} rest=${rest#*/}
    if [ -L "$d" ] || { [ -e "$d" ] && [ ! -d "$d" ]; }; then rm -f -- "$d" || exit 1; fi
    if [ -d "$d" ]; then chmod u+rwx -- "$d" || exit 1; else mkdir -- "$d" || exit 1; fi
    clean "$d/__pycache__"
  done
  clean "$d/$rest"
done
"""


class Broke(Exception):
    """命令开始执行后沙箱坏掉或消失。"""


class Unplaceable(Exception):
    """产物或检查文件放不进沙箱，重试也一样。"""


@dataclass
class Progress:
    """一次 Run 的验收进度。只在内存里，内核重启后重新验收。"""

    results: dict[str, bool] = field(default_factory=dict)
    evidence: dict[str, dict] = field(default_factory=dict)
    broken: dict[str, int] = field(default_factory=dict)
    retry_at: float = 0
    delay: float = 0
    why: str = ""


def template_env(profile: str) -> dict[str, Any]:
    """按模板当前的值执行，只用于没有冻结环境的旧任务。"""
    t = PROFILES[profile]
    return {"image": t.image, "image_name": t.image, "egress": list(t.egress),
            "resources": asdict(t.resources), "timeout": COMMAND_TIMEOUT}


def _tail(data: str) -> str:
    return base64.b64decode(data)[-4 * TAIL:].decode("utf-8", "replace")[-TAIL:]


def _tar(files: dict[str, str]) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for path, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(path)
            info.size, info.mode, info.mtime = len(data), 0o644, int(time.time())
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


class Verifier:
    def __init__(self, dispatcher: Dispatcher) -> None:
        self.d, self.kernel, self.config = dispatcher, dispatcher.kernel, dispatcher.config
        self.jobs: dict[int, asyncio.Task] = {}  # run_id -> 正在验收
        self.progress: dict[int, Progress] = {}
        self.active: set[str] = set()  # 正在用的沙箱的 run_id，清理时跳过
        self.probes: set[asyncio.Task] = set()
        self.destroying: set[asyncio.Task] = set()
        self.loop_task: asyncio.Task | None = None

    async def start(self) -> None:
        self.loop_task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        tasks = [t for t in (self.loop_task, *self.jobs.values(), *self.probes) if t]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.wait(tasks)
        if self.destroying:
            _, pending = await asyncio.wait(self.destroying, timeout=self.config.stop_timeout)
            for task in pending:
                task.cancel()
            if pending:
                log.warning("停止时还有 %d 个验收沙箱没清掉，下次启动时继续", len(pending))
                await asyncio.wait(pending)

    def waiting_for(self, task_id: int) -> str:
        for t in self.kernel.accepting():
            if t["task_id"] == task_id:
                if t["checked"]:
                    return "等你判定人工项（ens accept / reject）"
                progress = self.progress.get(t["run_id"])
                return "等待验收" + (f"（{progress.why}，稍后重试）" if progress and progress.why else "")
        return ""

    # ---- 主循环 ----

    async def _loop(self) -> None:
        sweep_at = 0.0
        while True:
            if time.monotonic() >= sweep_at:
                try:
                    await self._sweep()
                    sweep_at = time.monotonic() + SWEEP
                except ServiceError as e:
                    log.warning("清理验收沙箱失败，稍后重试：%s", e)
                    sweep_at = time.monotonic() + self.config.retry_base
                except Exception:
                    log.exception("清理验收沙箱出错")
                    sweep_at = time.monotonic() + SWEEP
            try:
                self._tick()
            except Exception:
                log.exception("验收出错")
            await asyncio.sleep(self.config.interval)

    def _tick(self) -> None:
        pending = {t["run_id"]: t["task_id"] for t in self.kernel.accepting() if not t["checked"]}
        for run_id, job in self.jobs.items():
            if run_id not in pending:  # 任务被取消
                job.cancel()
        for run_id in set(self.progress) - set(pending) - set(self.jobs):
            del self.progress[run_id]
        for run_id, task_id in pending.items():
            progress = self.progress.setdefault(run_id, Progress())
            if len(self.jobs) >= MAX_VERIFY:
                break
            if run_id not in self.jobs and progress.retry_at <= time.monotonic():
                job = self.jobs[run_id] = asyncio.create_task(self._verify(task_id, run_id, progress))
                job.add_done_callback(lambda _, run_id=run_id: self.jobs.pop(run_id, None))

    async def _sweep(self) -> None:
        """清掉本实例遗留的验收沙箱（内核重启、创建请求超时）。"""
        try:
            self.d.admin("sandbox")
        except ServiceError:
            return  # 没有凭证就什么也没建过
        prefix = f"check-{self.kernel.instance}-"
        for box in await self.d.call("sandbox", "GET", "/v1/sandboxes"):
            name = str(box.get("run_id", ""))
            if name.startswith(prefix) and name not in self.active:
                await self._delete(box["id"])

    # ---- 验收和试跑 ----

    async def _verify(self, task_id: int, run_id: int, progress: Progress) -> None:
        """验收一次。没做成就记下原因和下次重试时间，名额让给别的任务。"""
        try:
            task = self.kernel.task(task_id)
            contract = task["contract"]
            env = task["check_env"] or template_env(task["profile"])
            delivery = next(r["delivery"] for r in task["runs"] if r["id"] == run_id)
            artifacts = delivery.get("artifacts", [])
            for artifact in artifacts:  # 没有程序项也要核对，人看到的产物得是交付的那份
                await asyncio.to_thread(self._artifact, run_id, artifact)
            for item in contract["acceptance"]:
                id = item["id"]
                if item["kind"] != "program" or id in progress.results:
                    continue
                try:
                    ok, evidence = await self._check(
                        env, str(run_id), contract, item, env["timeout"], run_id, artifacts)
                except Unplaceable as e:
                    ok, evidence = False, {"command": item["command"], "note": str(e)}
                except Broke as e:
                    progress.broken[id] = count = progress.broken.get(id, 0) + 1
                    if count < MAX_BROKEN:
                        raise ServiceError(f"验收项 {id} 执行中沙箱坏了（第 {count} 次）") from None
                    ok, evidence = False, {"command": item["command"],
                                           "note": f"执行中沙箱 {count} 次坏掉或消失：{e}"}
                progress.results[id], progress.evidence[id] = ok, evidence
                progress.delay, progress.why = 0, ""
            self.kernel.record_checks(run_id, progress.results, progress.evidence)
            self.d.wake.set()
        except (Conflict, IllegalTransition):
            pass  # 任务已经不在待验收
        except Exception as e:
            progress.why = str(e) if isinstance(e, ServiceError) else type(e).__name__
            if isinstance(e, ServiceError) and e.kind == "image_not_found":
                progress.why = (f"冻结的检查镜像 {env['image']}（{env['image_name']}）不在了：用 docker load / pull "
                                f"恢复这个镜像后会自动重试；恢复不了就取消任务 {task_id} 后新建")
            progress.delay = min(progress.delay * 2 or self.config.retry_base, self.config.retry_max)
            progress.retry_at = time.monotonic() + progress.delay
            log.warning("Run %s 验收没做成，稍后重试：%s", run_id, progress.why)

    async def freeze(self, contract: dict[str, Any], profile: str) -> dict[str, Any]:
        """要和契约一起冻结的检查环境。试跑和之后的验收都用它。"""
        template = PROFILES[profile]
        try:
            image = (await self.d.call("sandbox", "POST", "/v1/images/pin", timeout=self.config.create_timeout,
                                       body={"image": template.image}))["image"]
        except ServiceError as e:
            if e.kind != "image_not_found":
                raise
            raise Conflict(f"本地没有镜像 {template.image}，这次操作没有执行。请先构建它（images/build.sh）") from None
        return {**template_env(profile), "image": image,
                "egress": list(template.egress) if contract.get("check_network") else []}

    async def probe(self, contract: dict[str, Any], env: dict[str, Any], base: bytes | None = None,
                    runs: dict[str, list[tuple[bool, dict]]] | None = None) -> list[str]:
        """在没有产物的沙箱里把每个程序项执行两次，返回有一次通过了的项。

        沙箱里只有检查文件，带入项目的任务（base）还有原项目。runs 按项记下每次的结果和证据，
        沙箱一直坏的那次没有记录。
        """
        items = [i for i in contract["acceptance"] if i["kind"] == "program"]
        limit = asyncio.Semaphore(MAX_PROBE)

        async def one(item: dict[str, str]) -> tuple[bool, dict] | None:
            async with limit:
                for _ in range(MAX_BROKEN):
                    with contextlib.suppress(Broke):
                        # 回归项跑的是原有的检查，给足验收时的时间
                        timeout = env["timeout"] if item.get("regression") else min(PROBE_TIMEOUT, env["timeout"])
                        try:
                            return await self._check(env, "probe", contract, item, timeout, base=base)
                        except Unplaceable as e:
                            raise ServiceError(str(e)) from None
                return None

        tasks = [asyncio.create_task(one(i)) for i in items for _ in range(PROBE_RUNS)]
        self.probes.update(tasks)
        try:
            results = await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.wait(tasks)
            self.probes.difference_update(tasks)
        passed = []
        for n, item in enumerate(items):
            done = [r for r in results[n * PROBE_RUNS:(n + 1) * PROBE_RUNS] if r is not None]
            if runs is not None:
                runs[item["id"]] = done
            if any(ok for ok, _ in done):
                passed.append(item["id"])
        return passed

    async def _check(self, env: dict[str, Any], label: str, contract: dict[str, Any], item: dict[str, str],
                     timeout: float, run_id: int = 0, artifacts: Sequence[dict] = (),
                     base: bytes | None = None) -> tuple[bool, dict]:
        """在全新的沙箱里放好产物和检查文件，执行一项。返回是否通过和证据。"""
        files = contract.get("check_files", {})
        async with self._sandbox(env, label) as (id, token):
            if base is not None:
                await self._put(id, token, WORKSPACE, base)
            for artifact in artifacts:
                data = await asyncio.to_thread(self._artifact, run_id, artifact)
                path = artifact["path"] if artifact.get("dir") else posixpath.dirname(artifact["path"])
                await self._put(id, token, path, data)
            if files:
                try:
                    cleared = await self._exec(id, token, ["bash", "-c", CLEAR, "sh", *files], 60)
                except Broke as e:  # 还没开始执行检查命令
                    raise ServiceError(f"放检查文件时沙箱坏了：{e}") from None
                if cleared["exit_code"] != 0:
                    raise Unplaceable("产物占住了检查文件的位置，清不掉：" + _tail(cleared["stderr"]))
                await self._put(id, token, WORKSPACE, _tar(files))
            r = await self._exec(id, token, ["bash", "-c", item["command"]], timeout)
        evidence = {"command": item["command"], "exit_code": r["exit_code"], "timed_out": r["timed_out"],
                    "duration_s": round(r["duration_s"], 3),
                    "stdout": _tail(r["stdout"]), "stderr": _tail(r["stderr"])}
        if r["truncated"]:
            evidence["note"] = "输出超过上限，保留的末尾不是真正的末尾"
        return r["exit_code"] == 0 and not r["timed_out"], evidence

    def _artifact(self, run_id: int, artifact: dict[str, Any]) -> bytes:
        """读出产物归档并与交付记录核对。"""
        try:
            data = (self.config.home / "artifacts" / f"run-{run_id}" / artifact["file"]).read_bytes()
        except OSError:
            raise ServiceError(f"读不到产物文件 {artifact['file']}") from None
        if hashlib.sha256(data).hexdigest() != artifact["sha256"]:
            raise ServiceError(f"产物文件 {artifact['file']} 与交付记录不一致")
        return data

    # ---- 沙箱服务 ----

    @contextlib.asynccontextmanager
    async def _sandbox(self, env: dict[str, Any], label: str) -> AsyncIterator[tuple[str, str]]:
        name = f"check-{self.kernel.instance}-{label}-{secrets.token_hex(6)}"
        self.active.add(name)
        create = asyncio.create_task(self.d.call(
            "sandbox", "POST", "/v1/sandboxes", timeout=self.config.create_timeout, body={
                "run_id": name, "image": env["image"], "resources": env["resources"],
                "egress": env["egress"], "max_lifetime_s": LIFETIME}))
        try:
            box = await asyncio.shield(create)
            token = secrets.token_urlsafe(32)
            await self.d.put_grant(f"/v1/sandboxes/{box['id']}/grant", "sandbox", token, box["expires_at"])
            yield box["id"], token
        finally:
            created = create.done() and not create.cancelled() and create.exception() is None
            destroy = asyncio.create_task(self._destroy(name, create))
            self.destroying.add(destroy)
            destroy.add_done_callback(self.destroying.discard)
            if created:  # 通常很快，等它做完；服务出故障就留在后台重试
                await asyncio.wait({destroy}, timeout=self.config.delete_timeout)

    async def _destroy(self, name: str, create: asyncio.Task) -> None:
        """按 run_id 找出来销毁，失败就重试。创建请求没回来时等它回来。"""
        await asyncio.wait({create})
        created = create.exception() is None
        delay = min(self.config.interval, 1)
        try:
            while True:
                try:
                    for box in await self.d.call("sandbox", "GET", "/v1/sandboxes"):
                        if box.get("run_id") == name:
                            await self._delete(box["id"])
                    return
                except ServiceError as e:
                    log.warning("销毁验收沙箱失败：%s", e)
                    if not created:
                        return  # 多半什么也没建出来，万一有由定期清理兜底
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)
        finally:
            self.active.discard(name)

    async def _delete(self, id: str) -> None:
        await self.d.call("sandbox", "DELETE", f"/v1/sandboxes/{id}", timeout=self.config.delete_timeout)

    async def _request(self, method: str, id: str, token: str, what: str, timeout: float,
                       **kw: Any) -> tuple[int, dict]:
        url = f"{self.config.sandbox_url.rstrip('/')}/v1/sandboxes/{id}/{what}"
        try:
            async with self.d.session.request(
                    method, url, headers={"Authorization": f"Bearer {token}"}, allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=timeout), **kw) as r:
                body = json.loads(await r.read())
                return r.status, body
        except TimeoutError:
            raise ServiceError("沙箱服务超时") from None
        except (aiohttp.ClientError, ValueError) as e:
            raise ServiceError(f"连不上沙箱服务（{type(e).__name__}）") from None

    async def _put(self, id: str, token: str, path: str, data: bytes) -> None:
        status, body = await self._request("PUT", id, token, "files", 180, params={"path": path}, data=data)
        if status == 200:
            return
        if status in (400, 413) or body.get("kind") in ("sandbox_error", "resource_exceeded"):
            raise Unplaceable(f"往 {path} 放文件失败：{body.get('error', status)}")
        raise ServiceError(f"放文件时沙箱服务返回 {status}")

    async def _exec(self, id: str, token: str, cmd: list[str], timeout: float) -> dict:
        status, body = await self._request(
            "POST", id, token, "exec", timeout + 60, json={"cmd": cmd, "timeout": timeout})
        if status == 200:
            return body
        if body.get("kind") in ("sandbox_not_found", "resource_exceeded") or not await self._alive(id):
            raise Broke(body.get("error", status))
        raise ServiceError(f"执行命令时沙箱服务返回 {status}")

    async def _alive(self, id: str) -> bool:
        boxes = await self.d.call("sandbox", "GET", "/v1/sandboxes")
        return any(b["id"] == id and b.get("status") == "running" for b in boxes)
