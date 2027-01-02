"""验收的发起方：起验收组和 verifier 容器，盯着它，平台故障时重试，用完回收。和调度器一起在内核进程里运行。

检查在容器里执行（agent_ensemble.verifier），结果经 verify_api 核对后才记录。
平台故障不算不通过：任务留在待验收，退避后重试。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import secrets
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ..verifier.checks import MAX_BROKEN, MAX_PROBE, PROBE_RUNS
from .dispatcher import MAX_LIFETIME, Dispatcher, ServiceError
from .kernel import Conflict
from .profiles import PROFILES
from .states import IllegalTransition

log = logging.getLogger(__name__)

MAX_VERIFY = 2  # 同时验收的任务数
COMMAND_TIMEOUT = 600
PROBE_TIMEOUT = 60
SWEEP = 30  # 清理无主验收组、容器和沙箱的间隔（秒）
OVERHEAD = 300  # 容器时长里每次检查在命令超时之外留的余量
MAX_CARRIED = 2 << 20  # 运行包里最多带这么多已做完项的证据，超过的重做（整个运行包有大小上限）
MAX_ACCEPTED = 1000  # 记住多少份已收下的报告，好回答重复提交


@dataclass
class Progress:
    """一次 Run 的验收进度。只在内存里，内核重启后重新验收。"""

    done: dict[str, list] = field(default_factory=dict)  # 验收项 -> [是否通过, 证据]
    broken: dict[str, int] = field(default_factory=dict)
    retry_at: float = 0
    delay: float = 0
    why: str = ""


@dataclass(eq=False)
class Job:
    """一个 verifier 容器。它的凭证只在内存里，容器收尾或内核重启后失效。"""

    mode: str  # check / probe
    name: str  # 容器和验收组的 run_id
    contract: dict[str, Any]
    progress: Progress
    task_id: int = 0
    run_id: int = 0
    base: bytes | None = None  # 试跑带入的原项目
    needs: Path | None = None  # 正式验收放入的前置成果，内核从原件合成
    needs_sha: str = ""
    token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    sandbox_token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    why: str = ""  # 这个容器说的出错原因和类别
    kind: str = ""
    report: asyncio.Future = field(default_factory=lambda: asyncio.get_running_loop().create_future())

    @property
    def digest(self) -> bytes:
        return hashlib.sha256(self.token.encode()).digest()

    def programs(self) -> list[dict]:
        return [i for i in self.contract["acceptance"] if i["kind"] == "program"]


def template_env(profile: str) -> dict[str, Any]:
    """按模板当前的值执行，只用于没有冻结环境的旧任务。"""
    t = PROFILES[profile]
    return {"image": t.image, "image_name": t.image, "egress": list(t.egress),
            "resources": asdict(t.resources), "timeout": COMMAND_TIMEOUT}


class Verifier:
    def __init__(self, dispatcher: Dispatcher) -> None:
        self.d, self.kernel, self.config = dispatcher, dispatcher.kernel, dispatcher.config
        self.jobs: dict[int, asyncio.Task] = {}  # run_id -> 正在验收
        self.progress: dict[int, Progress] = {}
        self.tokens: dict[bytes, Job] = {}  # 正在进行的验收：凭证哈希 -> 验收
        self.accepted: dict[bytes, bytes] = {}  # 凭证哈希 -> 已收下的报告的哈希
        self.active: set[str] = set()  # 正在用的验收组名，清理时跳过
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
                log.warning("停止时还有 %d 个验收容器没清掉，下次启动时继续", len(pending))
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
                    log.warning("清理验收遗留失败，稍后重试：%s", e)
                    sweep_at = time.monotonic() + self.config.retry_base
                except Exception:
                    log.exception("清理验收遗留出错")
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
        """清掉本实例遗留的验收组、容器和沙箱（内核重启、创建请求超时）。"""
        try:
            self.d.admin("sandbox")
        except ServiceError:
            return  # 没有凭证就什么也没建过
        prefix = f"check-{self.kernel.instance}-"

        def orphan(value: Any) -> bool:
            name = str(value).split(".")[0]  # 组里沙箱的 run_id 是 组名.后缀
            return name.startswith(prefix) and name not in self.active

        for group in await self.d.call("sandbox", "GET", "/v1/groups"):
            if orphan(group.get("name", "")):
                await self._delete(f"/v1/groups/{group['name']}/grant")
        for kind in ("harnesses", "sandboxes"):
            for item in await self.d.call("sandbox", "GET", f"/v1/{kind}"):
                if orphan(item.get("run_id", "")):
                    await self._delete(f"/v1/{kind}/{item['id']}")

    # ---- 验收和试跑 ----

    async def _verify(self, task_id: int, run_id: int, progress: Progress) -> None:
        """验收一次。没做成就记下原因和下次重试时间，名额让给别的任务。"""
        try:
            task = self.kernel.task(task_id)
            contract = task["contract"]
            env = task["check_env"] or template_env(task["profile"])
            delivery = next(r["delivery"] for r in task["runs"] if r["id"] == run_id)
            for artifact in delivery.get("artifacts", []):  # 没有程序项也要核对，人看到的产物得是交付的那份
                await asyncio.to_thread(self._artifact, run_id, artifact)
            job = Job("check", self._name(run_id), contract, progress, task_id, run_id)
            if job.programs():
                handoff = self.d.handoff(task_id) if task["needs"] else contextlib.nullcontext((None, ""))
                async with handoff as (job.needs, job.needs_sha):
                    await self._run(job, env)  # 结果在收到报告时记录
            else:
                self.kernel.record_checks(run_id, {}, {})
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
        job = Job("probe", self._name("probe"), contract, Progress(), base=base)
        if not job.programs():
            return []
        task = asyncio.create_task(self._run(job, env))
        self.probes.add(task)
        try:
            found = (await task)["runs"]
        finally:
            task.cancel()
            await asyncio.wait({task})
            self.probes.discard(task)
        if runs is not None:
            runs.update(found)
        return [id for id, done in found.items() if any(ok for ok, _ in done)]

    def _artifact(self, run_id: int, artifact: dict[str, Any]) -> None:
        """核对产物归档和交付记录。"""
        try:
            with open(self.config.home / "artifacts" / f"run-{run_id}" / artifact["file"], "rb") as f:
                sha256 = hashlib.file_digest(f, "sha256").hexdigest()
        except OSError:
            raise ServiceError(f"读不到产物文件 {artifact['file']}") from None
        if sha256 != artifact["sha256"]:
            raise ServiceError(f"产物文件 {artifact['file']} 与交付记录不一致")

    # ---- verifier 容器 ----

    def _name(self, label: Any) -> str:
        return f"check-{self.kernel.instance}-{label}-{secrets.token_hex(6)}"

    def _packet(self, job: Job, env: dict[str, Any]) -> dict:
        task = self.kernel.task(job.task_id) if job.mode == "check" else None
        delivery = next(r["delivery"] for r in task["runs"] if r["id"] == job.run_id) if task else {}
        items = [{"id": i["id"], "command": i["command"], "timeout": env["timeout"]
                  # 试跑里的回归项跑的是原有的检查，给足验收时的时间
                  if job.mode == "check" or i.get("regression") else min(PROBE_TIMEOUT, env["timeout"])}
                 for i in job.programs()]
        done, size = {}, 0
        for id, value in job.progress.done.items():
            if (size := size + len(json.dumps(value))) > MAX_CARRIED:
                break
            done[id] = value
        return {"verify": {
            "mode": job.mode, "id": job.name, "contract_version": task["contract_version"] if task else 0,
            "items": items, "check_files": job.contract.get("check_files", {}),
            "artifacts": [{"path": a["path"], "dir": a.get("dir", False), "file": a["file"], "sha256": a["sha256"]}
                          for a in delivery.get("artifacts", [])],
            "base": "" if job.base is None else hashlib.sha256(job.base).hexdigest(),
            "needs": job.needs_sha, "done": done, "broken": job.progress.broken,
            "retry": [self.config.retry_base, self.config.retry_max],
            "sandbox": {"url": self.config.harness_sandbox_url, "group": job.name, "token": job.sandbox_token},
            "kernel": {"url": self.config.harness_kernel_url, "token": job.token}}}

    async def _run(self, job: Job, env: dict[str, Any]) -> dict:
        """起验收组和容器，等到报告。容器退出却没交报告、超时、服务不可用都抛 ServiceError。"""
        runs, live = (PROBE_RUNS, MAX_PROBE * 2) if job.mode == "probe" else (1, 2)
        checks = len(job.programs()) * runs
        lifetime = min(600 + checks * MAX_BROKEN * (env["timeout"] + OVERHEAD), MAX_LIFETIME)
        expires = time.time() + lifetime
        grant = {"token": job.sandbox_token, "expires_at": expires, "image": env["image"],
                 "resources": env["resources"], "egress": env["egress"],
                 "max_live": live, "max_total": checks * MAX_BROKEN + 2}
        packet = self._packet(job, env)

        async def launch() -> str:
            await self.d.call("sandbox", "PUT", f"/v1/groups/{job.name}/grant", body=grant)
            started = await self.d.call(
                "sandbox", "POST", "/v1/harnesses", timeout=self.config.create_timeout,
                body={"run_id": job.name, "packet": packet, "max_lifetime_s": lifetime})
            return started["id"]

        self.active.add(job.name)
        self.tokens[job.digest] = job
        launching = asyncio.create_task(launch())
        try:
            id = await asyncio.shield(launching)
            failures = 0
            while True:
                await asyncio.wait({job.report}, timeout=self.config.interval)
                if job.report.done():
                    return job.report.result()
                try:
                    found = await self.d.call("sandbox", "GET", "/v1/harnesses")
                except ServiceError:
                    if (failures := failures + 1) >= 3:
                        raise
                    continue
                failures = 0
                harness = next((h for h in found if h["id"] == id), None)
                if job.report.done():  # 交完报告就退出了
                    return job.report.result()
                if harness is None or harness["status"] == "exited" or time.time() > expires:
                    raise ServiceError(job.why or self._why(job, harness), job.kind)
        finally:
            self.tokens.pop(job.digest, None)
            destroy = asyncio.create_task(self._destroy(job.name, launching))
            self.destroying.add(destroy)
            destroy.add_done_callback(self.destroying.discard)
            # 正式验收等它清完再让出名额；试跑时人在等，不陪着清
            if job.mode == "check" and launching.done() and not launching.cancelled() and not launching.exception():
                await asyncio.wait({destroy}, timeout=self.config.delete_timeout)

    @staticmethod
    def _why(job: Job, harness: dict | None) -> str:
        if harness is None:
            return "验收容器不见了"
        if harness["status"] != "exited":
            return "验收超时"
        error = str(harness.get("error") or "")
        for secret in (job.token, job.sandbox_token):
            error = error.replace(secret, "***")
        tail = " ".join(error.split())[-300:]
        return f"验收容器退出却没有交报告（退出码 {harness.get('exit_code')}）" + (f"：{tail}" if tail else "")

    async def _destroy(self, name: str, launching: asyncio.Task) -> None:
        """回收验收组（组里的沙箱一起销毁）和容器，失败就重试。创建请求没回来时等它回来。"""
        await asyncio.wait({launching})
        created = not launching.cancelled() and launching.exception() is None
        delay = min(self.config.interval, 1)
        try:
            while True:
                try:
                    await self._delete(f"/v1/groups/{name}/grant")
                    for harness in await self.d.call("sandbox", "GET", "/v1/harnesses"):
                        if harness.get("run_id") == name:
                            await self._delete(f"/v1/harnesses/{harness['id']}")
                    return
                except ServiceError as e:
                    log.warning("清理验收容器失败：%s", e)
                    if not created:
                        return  # 多半什么也没建出来，万一有由定期清理兜底
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30)
        finally:
            self.active.discard(name)

    async def _delete(self, path: str) -> None:
        await self.d.call("sandbox", "DELETE", path, timeout=self.config.delete_timeout)

    def remember(self, token: bytes, report: bytes) -> None:
        self.accepted[token] = report
        while len(self.accepted) > MAX_ACCEPTED:
            del self.accepted[next(iter(self.accepted))]
