"""调度器：在内核进程里挑任务、开 Run、盯着执行，Run 一结束就清理干净。

任务状态只以库里的记录为准；这里的内存只记每个 Run 在外部服务上占了什么。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import secrets
import shutil
import tempfile
import time
import uuid
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import aiohttp

from .. import project
from ..verifier.checks import MAX_PUT, _tar
from .artifacts import Artifacts
from .kernel import Conflict, Kernel
from .profiles import FRONT, PROFILES, TIERS
from .proxy import Proxy, ServiceError
from .states import Reason, State

log = logging.getLogger(__name__)

MAX_LIFETIME = 364 * 86400
DETAIL_LIMIT = 2000
HISTORY_LIMIT = 4000
MAX_PREVIOUS = 10000  # 记忆服务一次最多收这么多


@dataclass
class Config:
    home: Path
    sandbox_url: str = "http://127.0.0.1:8701"
    memory_url: str = "http://127.0.0.1:8702"
    proxy_url: str = "http://127.0.0.1:4000"
    # 交给 harness 的地址
    harness_kernel_url: str = "http://127.0.0.1:8700"
    harness_sandbox_url: str = "http://127.0.0.1:8701"
    harness_memory_url: str = "http://127.0.0.1:8702"
    harness_model_url: str = "http://127.0.0.1:4000"
    max_runs: int = 4  # 同时干活的 Run，不含等答复的和前台
    max_open: int = 12  # 连等答复的一起，最多开着这么多 Run（各占一组容器）
    max_fronts: int = 4  # 同时在回话的前台
    front_idle: float = 300  # 前台空闲这么久就释放容器
    front_answer_wait: float = 180  # 子任务的提问归前台处理这么久，之后归人
    mock: bool = False  # 上游是假模型，界面上标明花费是模拟的
    subscription: bool = False  # 订阅模式：代理是我们的网关，起草要经 harness
    interval: float = 2  # 轮询间隔（秒），下同
    retry_base: float = 5
    retry_max: float = 300
    wait_max: float = 86400
    margin: float = 600  # 沙箱和凭证的到期时间在时长上限之外的余量
    linger: float = 30  # 提交后等 harness 自行退出
    timeout: float = 15  # 普通管理请求
    create_timeout: float = 180
    delete_timeout: float = 40  # 停 harness 要先等 10 秒
    stop_timeout: float = 30
    spend_interval: float = 5  # 读花费的间隔
    spend_settle: float = 30  # Run 结束后继续读这么久（花费入账有延迟）

    @classmethod
    def from_env(cls, home: Path, env: Mapping[str, str] = os.environ) -> Config:
        c = cls(home)
        c.sandbox_url = env.get("ENS_SANDBOX_URL", c.sandbox_url)
        c.memory_url = env.get("ENS_MEMORY_URL", c.memory_url)
        c.proxy_url = env.get("ENS_PROXY_URL", c.proxy_url)
        c.harness_sandbox_url, c.harness_memory_url = c.sandbox_url, c.memory_url
        c.harness_model_url = c.proxy_url
        for name in ("kernel", "sandbox", "memory", "model"):
            if url := env.get(f"ENS_HARNESS_{name.upper()}_URL"):
                setattr(c, f"harness_{name}_url", url)
        c.max_runs = int(env.get("ENS_MAX_RUNS", c.max_runs))
        c.max_open = int(env.get("ENS_MAX_OPEN", c.max_open))
        c.max_fronts = int(env.get("ENS_MAX_FRONTS", c.max_fronts))
        c.front_answer_wait = float(env.get("ENS_FRONT_ANSWER_WAIT", c.front_answer_wait))
        c.subscription = env.get("ENS_SUBSCRIPTION") == "1"
        c.mock = env.get("ENS_MOCK") == "1"
        return c


@dataclass(eq=False)
class Live:
    """一个 Run 在外部服务上占的东西。清理完才移除。"""

    run_id: int
    task_id: int
    name: str  # 传给各服务的 run_id
    kernel_token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    sandbox_token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    session_token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    sandbox_id: str = ""
    expires_at: float = 0
    harness_id: str = ""
    model_key: str = ""
    submitting: bool = False
    collected: bool = False  # 未完成的产物已经尝试取过
    checks: dict[str, bytes] = field(default_factory=dict)  # 放进沙箱的检查文件副本
    check_dirs: set[str] = field(default_factory=set)  # 因放它们才有的目录
    doomed: str = ""  # 启动失败的原因，记下来直到 Run 结束
    start: asyncio.Task | None = None
    cleanup: asyncio.Task | None = None
    # 以下只用于前台
    cap: int | None = None  # key 上当前可能是的上限
    keyed: bool = False  # key 已启用，可以只改上限
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)  # 派生和改上限串行

    def scrub(self, text: str) -> str:
        for secret in (self.kernel_token, self.sandbox_token, self.session_token, self.model_key):
            if secret:
                text = text.replace(secret, "***")
        return text


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "……（已截断）"


def _acceptance(data: dict[str, Any]) -> str:
    """给下一次 Run 看：每项结果、人的意见、没通过的程序项的命令和输出末尾。"""
    kinds = data.get("kinds", {})
    text = "\n验收结果：" + "".join(
        f"\n- [{i}] {'通过' if ok else '不通过'}：{'（按规则判）' if kinds.get(i) == 'model' else ''}"
        f"{_clip(data['items'][i], 500)}"
        for i, ok in data["results"].items())
    if data.get("comment"):
        text += "\n人的意见：" + _clip(data["comment"], HISTORY_LIMIT)
    details = ""
    for i, ok in data["results"].items():
        e = (data.get("evidence") or {}).get(i)
        if ok or not e:
            continue
        details += f"\n[{i}] 命令：{_clip(e['command'], 500)}"
        if "exit_code" in e:
            details += f"\n退出码 {e['exit_code']}" + ("，超时" if e["timed_out"] else "")
        for name in ("note", "stdout", "stderr"):
            if e.get(name):
                details += f"\n{name} 末尾：{e[name][-1000:]}"
    if details:
        text += "\n验收证据（来自沙箱，仅供参考）：" + _clip(details, HISTORY_LIMIT * 2)
    return text


def _since(at: str) -> float:
    return time.time() - datetime.fromisoformat(at).timestamp()


class Dispatcher:
    def __init__(self, kernel: Kernel, config: Config) -> None:
        self.kernel, self.config = kernel, config
        kernel.front_answer_wait = config.front_answer_wait
        self.artifacts = Artifacts(config.home / "artifacts")
        self.lives: dict[int, Live] = {}
        self.tokens: dict[bytes, int] = {}  # Run 凭证的哈希。Run 结束后仍认得，好回答 run_ended
        self.blocked = ""  # 有任务要开却开不了的原因
        self.wake = asyncio.Event()
        self.stopping = asyncio.Event()
        self.session: aiohttp.ClientSession | None = None
        self.sweeping: dict[str, asyncio.Task] = {}
        self.loop_task: asyncio.Task | None = None
        self.proxy = Proxy(config.proxy_url, config.home, kernel.instance, config.timeout)
        self.metered: dict[int, float] = {}  # 任务 -> 读花费读到什么时候
        self.meter_task: asyncio.Task | None = None
        self.next_meter = 0.0
        self.stale: set[int] = set()  # 上次内核可能没来得及停用 key 的任务
        self.drafting: set[int] = set()  # 正在起草契约的任务
        self.drafts: dict[bytes, Any] = {}  # 起草用的 harness：凭证哈希 -> 收稿处
        self.judging: dict[int, str] = {}  # 正在评判的任务 -> 评判容器的 run_id（见 judge.py）
        self.proposing: set[int] = set()  # 派生还没做完的子任务
        self.proposals: set[asyncio.Task] = set()

    # ---- 启停 ----

    async def start(self) -> None:
        self.session = self.proxy.session = aiohttp.ClientSession()
        self._find_stale()
        for path in [*(self.config.home / "artifacts").glob(".tmp-*"), *self.kernel.inputs.glob(".tmp-*")]:
            shutil.rmtree(path, ignore_errors=True)
        # 上次没结束的 Run 一律结束。它们的沙箱、harness 和会话凭证随后照常清理
        for run in self.kernel.open_runs():
            live = self.lives[run["id"]] = self._live(run["id"], run["task_id"])
            self._abort(live, Reason.CRASHED, "内核重启")
        self.loop_task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        """停掉在跑的 harness。库里的 Run 留到下次启动时结束。"""
        self.stopping.set()
        if self.loop_task:
            self.loop_task.cancel()
            await asyncio.wait({self.loop_task})
        if self.proposals:  # 做到一半的派生要么完成要么撤销
            _, unfinished = await asyncio.wait(self.proposals, timeout=self.config.stop_timeout)
            for task in unfinished:
                task.cancel()
            if unfinished:
                await asyncio.wait(unfinished)
        for live in list(self.lives.values()):
            live.cleanup = live.cleanup or asyncio.create_task(self._cleanup(live))
        if tasks := [live.cleanup for live in self.lives.values()] + list(self.sweeping.values()):
            _, pending = await asyncio.wait(tasks, timeout=self.config.stop_timeout)
            for task in pending:
                task.cancel()
            if pending:
                log.warning("停止时还有 %d 项没清理完，下次启动时继续", len(pending))
                await asyncio.wait(pending)
        if self.meter_task:
            self.meter_task.cancel()
            await asyncio.wait({self.meter_task})
        for live in self.lives.values():
            if live.start and not live.start.done():
                live.start.cancel()
        await self.session.close()

    async def _loop(self) -> None:
        while True:
            self.wake.clear()
            try:
                await self.tick()
            except Exception:
                log.exception("调度出错")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.wake.wait(), self.config.interval)

    async def tick(self) -> None:
        for live in list(self.lives.values()):
            try:
                self._check(live)
            except Exception:
                log.exception("检查 Run %s 出错", live.run_id)
        self._meter()
        for step in (self._disable_stale, self._observe, self._sync_caps, self._schedule):
            try:
                await step()
            except ServiceError as e:
                log.warning("%s", e)
            except Exception:
                log.exception("调度出错")

    def name(self, run_id: int) -> str:
        return f"run-{self.kernel.instance}-{run_id}"

    def _live(self, run_id: int, task_id: int) -> Live:
        return Live(run_id, task_id, self.name(run_id), model_key=self.proxy.key(task_id))

    # ---- 花费和停用遗留的 key ----

    def _find_stale(self) -> None:
        """最近结束过 Run 的任务：重启前的清理可能没做完，停用 key，花费也再读一阵。"""
        for task in self.kernel.tasks():
            runs = self.kernel.task(task["id"])["runs"]
            horizon = task["timeout_s"] + self.config.wait_max + self.config.margin
            if runs and runs[-1]["ended_at"] and _since(runs[-1]["ended_at"]) < horizon:
                self.stale.add(task["id"])
                self.metered[task["id"]] = time.monotonic() + self.config.spend_settle

    async def _disable_stale(self) -> None:
        for task_id in list(self.stale):
            await self.proxy.disable(self.kernel.task(task_id))
            self.stale.discard(task_id)

    def _meter(self) -> None:
        now = time.monotonic()
        for run in self.kernel.open_runs():
            self.metered[run["task_id"]] = now + self.config.spend_settle
        if now >= self.next_meter and self.metered and (not self.meter_task or self.meter_task.done()):
            self.next_meter = now + self.config.spend_interval
            self.meter_task = asyncio.create_task(self._read_spent())

    async def _read_spent(self) -> None:
        """另起任务读，proxy 慢或坏了不耽误调度。"""
        for task_id, until in list(self.metered.items()):
            last = time.monotonic() >= until
            try:
                spent = await self.proxy.spent({"id": task_id})
                if spent is not None:
                    self.kernel.record_spent(task_id, spent)
            except Exception as e:
                log.warning("任务 %s 读花费失败：%s", task_id,
                            e if isinstance(e, ServiceError) else type(e).__name__)
                continue
            if last and self.metered.get(task_id) == until:
                del self.metered[task_id]

    # ---- 调用外部服务 ----

    def admin(self, service: str) -> tuple[str, dict[str, str]]:
        url, filename, label = {
            "sandbox": (self.config.sandbox_url, "sandbox-admin-token", "沙箱服务"),
            "memory": (self.config.memory_url, "memory-admin-token", "记忆服务"),
        }[service]
        try:
            token = (self.config.home / filename).read_text().strip()
        except OSError:
            raise ServiceError(f"读不到{label}的管理凭证文件 {filename}") from None
        return url.rstrip("/"), {"Authorization": f"Bearer {token}"}

    async def call(self, service: str, method: str, path: str, *, timeout: float | None = None,
                   body: Any = None) -> Any:
        url, headers = self.admin(service)
        label = "沙箱服务" if service == "sandbox" else "记忆服务"
        try:
            async with self.session.request(
                    method, url + path, headers=headers, json=body, allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=timeout or self.config.timeout)) as r:
                if r.status != 200:
                    kind = ""
                    with contextlib.suppress(ValueError, AttributeError):
                        kind = str(json.loads(await r.read()).get("kind", ""))
                    raise ServiceError(f"{label}返回 {r.status}", kind)
                return json.loads(await r.read())
        except TimeoutError:
            raise ServiceError(f"{label}超时") from None
        except (aiohttp.ClientError, ValueError) as e:
            raise ServiceError(f"连不上{label}（{type(e).__name__}）") from None

    async def put_grant(self, path: str, service: str, token: str, expires_at: float, **extra: Any) -> None:
        await self.call(service, "PUT", path, body={"token": token, "expires_at": expires_at, **extra})

    # ---- 盯着已有的 Run ----

    def _abort(self, live: Live, reason: Reason, detail: str) -> None:
        """内核这边结束一个 Run：执行中算失败，在等答复则只释放。"""
        run = self.kernel.run(live.run_id)
        if run["ended_at"]:
            return
        detail = _clip(live.scrub(detail), DETAIL_LIMIT)
        if run["task_state"] == State.RUNNING:
            self.kernel.fail_run(live.run_id, reason, detail)
        else:
            self.kernel.release(live.run_id, detail)
        self.wake.set()

    def _check(self, live: Live) -> None:
        run = self.kernel.run(live.run_id)
        if not run["ended_at"]:
            if live.doomed and not live.submitting:
                self._abort(live, Reason.CRASHED, live.doomed)
            elif run["task_profile"] == FRONT:
                self._check_front(live, run["task_state"])
            elif run["task_state"] == State.RUNNING:
                limit = self.kernel.task(live.task_id)["timeout_s"]
                if self._executed(live) > limit:
                    self._abort(live, Reason.TIMEOUT, f"执行超过 {limit} 秒")
            else:  # 等答复，或已答复在等名额
                since = [e["at"] for e in self.kernel.task(live.task_id)["events"]
                         if e["run_id"] == live.run_id and e["to_state"] == State.WAITING][-1]
                expiring = live.expires_at and live.expires_at - time.time() < self.config.margin / 2
                if expiring or run["task_state"] == State.WAITING and _since(since) > self.config.wait_max:
                    self._abort(live, Reason.TIMEOUT, "等待太久，释放容器")
            run = self.kernel.run(live.run_id)
        if run["ended_at"] and (not live.cleanup or live.cleanup.done()):
            live.cleanup = asyncio.create_task(self._cleanup(live))

    def _check_front(self, live: Live, state: str) -> None:
        """前台只算本轮的时长；空闲久了或凭证快到期就释放。"""
        task = self.kernel.task(live.task_id)

        def entered(target: State) -> float:
            at = [e["at"] for e in task["events"] if e["run_id"] == live.run_id and e["to_state"] == target]
            return _since(at[-1]) if at else 0

        if state == State.RUNNING:
            if entered(State.RUNNING) > task["timeout_s"]:
                self._abort(live, Reason.TIMEOUT, f"执行超过 {task['timeout_s']} 秒")
            return
        expiring = live.expires_at and live.expires_at - time.time() < task["timeout_s"] + self.config.margin / 2
        if expiring or (state == State.WAITING and entered(State.WAITING) > self.config.front_idle):
            self._abort(live, Reason.TIMEOUT, "前台空闲或凭证快到期，释放容器")

    # ---- 前台的额度上限和派生 ----

    async def _set_cap(self, live: Live) -> None:
        """把 key 的上限改成现在该有的值。调用方持有 live.lock。"""
        cap = self.kernel.cap(live.task_id)
        if not live.keyed:
            return
        if cap:
            await self.proxy.set_budget(live.task_id, cap)
        else:  # 不能指望代理把 0 当成“不许花”（LiteLLM 有的检查把 0 当不限），直接停用
            await self.proxy.disable({"id": live.task_id})
        live.cap = cap

    async def _sync_caps(self) -> None:
        for live in list(self.lives.values()):
            if not live.keyed or live.lock.locked() or self.kernel.run(live.run_id)["ended_at"]:
                continue
            async with live.lock:
                cap = self.kernel.cap(live.task_id)
                if not cap:  # 清理时会停用 key
                    self._abort(live, Reason.BUDGET_EXHAUSTED, "project 预算已经全部分给子任务或花完")
                elif cap != live.cap:
                    try:
                        await self._set_cap(live)
                    except ServiceError as e:
                        log.warning("Run %s 更新额度上限失败，稍后重试：%s", live.run_id, e)

    async def propose(self, live: Live, **fields: Any) -> int:
        """派生子任务：先记下，调低前台上限并确认没超，才算数。请求断开也会做完或撤销。"""
        return await self._shielded(live, lambda: [self.kernel.propose(live.run_id, **fields)],
                                    lambda made: made[0])

    async def propose_plan(self, live: Live, tasks: list) -> dict[str, int]:
        """派生一组子任务，规则同 propose：要么全部算数，要么全部撤销。"""
        plan: dict[str, int] = {}

        def create() -> list[int]:
            plan.update(self.kernel.propose_plan(live.run_id, tasks))
            return list(plan.values())

        return await self._shielded(live, create, lambda made: plan)

    async def _shielded(self, live: Live, create: Callable[[], list[int]], result: Callable) -> Any:
        async def work() -> Any:
            return result(await self._propose(live, create))

        task = asyncio.create_task(work())
        self.proposals.add(task)
        task.add_done_callback(self.proposals.discard)
        task.add_done_callback(lambda t: t.cancelled() or t.exception())  # 没人等时免得报警
        return await asyncio.shield(task)

    async def _propose(self, live: Live, create: Callable[[], list[int]]) -> list[int]:
        async with live.lock:
            children = create()
            self.proposing.update(children)  # 确认之前不起草
            try:
                cap = self.kernel.cap(live.task_id)
                if not cap:
                    raise ValueError("project 预算不够：派生后前台没有额度了")
                await self._set_cap(live)
                spent = await self.proxy.spent({"id": live.task_id}) or 0
                self.kernel.record_spent(live.task_id, spent)
                if spent > cap:
                    raise ValueError(f"project 预算不够：前台已花 {spent / 1_000_000:.6f} 美元，"
                                     "请给子任务更少的预算")
                return children
            except BaseException:
                for child in children:
                    try:
                        self.kernel.withdraw(live.run_id, child)
                    except Conflict as e:
                        log.warning("撤销子任务 %s 失败：%s", child, e)
                try:
                    await self._set_cap(live)
                except ServiceError as e:
                    log.warning("Run %s 恢复额度上限失败，稍后重试：%s", live.run_id, e)
                raise
            finally:
                self.proposing.difference_update(children)

    def _held(self, task: dict[str, Any]) -> bool:
        """子任务要等前台的上限降下来才能开始。"""
        parent = task["parent_id"]
        if parent is None:
            return False
        if parent in self.stale or task["id"] in self.proposing:
            return True
        return any(live.task_id == parent and live.cap is not None and live.cap > self.kernel.cap(parent)
                   for live in self.lives.values())

    def _full(self, front: bool) -> bool:
        """开新 Run 的名额满了没有。前台和干活的分开算，都不算等人的；已答复待恢复的先占着名额。"""
        runs = self.kernel.open_runs()
        if front:
            return sum(r["task_profile"] == FRONT and r["task_state"] == State.RUNNING
                       for r in runs) >= self.config.max_fronts
        states = [r["task_state"] for r in runs if r["task_profile"] != FRONT]
        return (len(states) - states.count(State.WAITING) >= self.config.max_runs
                or len(states) >= self.config.max_open)

    def _can_resume(self) -> bool:
        return sum(r["task_profile"] != FRONT and r["task_state"] == State.RUNNING
                   for r in self.kernel.open_runs()) < self.config.max_runs

    def _executed(self, live: Live) -> float:
        """按事件算出的执行时长，等待答复不计。"""
        total, since = 0.0, None
        for e in self.kernel.task(live.task_id)["events"]:
            if e["run_id"] != live.run_id:
                continue
            at = datetime.fromisoformat(e["at"]).timestamp()
            if e["to_state"] == State.RUNNING:
                since = at
            elif e["from_state"] == State.RUNNING and since is not None:
                total, since = total + at - since, None
        return total + (time.time() - since if since is not None else 0)

    async def _observe(self) -> None:
        """查一次沙箱服务：harness 退出了没有，有没有无主的东西。"""
        try:
            self.admin("sandbox")
        except ServiceError:
            return  # 没有凭证就什么也没建过
        started = [(live, live.harness_id) for live in self.lives.values() if live.harness_id]
        harnesses = await self.call("sandbox", "GET", "/v1/harnesses")
        found = {h["id"]: h for h in harnesses}
        for live, id in started:
            harness = found.get(id)
            if live.submitting or live.cleanup or (harness and harness["status"] != "exited"):
                continue
            detail = "harness 不见了" if harness is None else \
                f"harness 退出（退出码 {harness.get('exit_code')}）：{harness.get('error') or ''}"
            try:
                self._abort(live, Reason.CRASHED, detail)
            except Exception:
                log.exception("结束 Run %s 出错", live.run_id)
        self._sweep("harnesses", harnesses)
        self._sweep("sandboxes", await self.call("sandbox", "GET", "/v1/sandboxes"))

    def _sweep(self, kind: str, items: list[dict]) -> None:
        """清掉本实例的、没有对应 Run 的东西。别的实例的不动。"""
        prefix = self.name(0)[:-1]
        ours = {self.name(run_id) for run_id in self.lives}
        ours |= {self.name(run["id"]) for run in self.kernel.open_runs()}
        for item in items:
            name, id = str(item.get("run_id", "")), item["id"]
            draft = f"draft-{self.kernel.instance}-"  # 起草用的 harness，内核重启后也要清
            judge = f"judge-{self.kernel.instance}-"
            orphan = name.startswith(prefix) and name not in ours or \
                name.startswith(judge) and name not in self.judging.values() or \
                name.startswith(draft) and name not in {draft + str(t) for t in self.drafting}
            if orphan and id not in self.sweeping:
                task = self.sweeping[id] = asyncio.create_task(self._remove(kind, id))
                task.add_done_callback(lambda _, id=id: self.sweeping.pop(id, None))

    async def _remove(self, kind: str, id: str) -> None:
        try:
            await self.call("sandbox", "DELETE", f"/v1/{kind}/{id}", timeout=self.config.delete_timeout)
        except ServiceError as e:
            log.warning("清理失败，稍后重试：%s", e)  # 下一轮还会扫到

    # ---- 清理 ----

    async def _cleanup(self, live: Live) -> None:
        """回收凭证、停用模型 key、销毁沙箱、停掉 harness，失败就重试到成功。

        额度用完的 Run 在销毁沙箱前先把 /workspace 存下来。
        """
        if live.start:
            await asyncio.wait({live.start})  # 启动途中的请求做完了才知道建了什么
        grant = f"/v1/sandboxes/{live.sandbox_id}/grant" if live.sandbox_id else ""

        async def remove(kind: str, known: str) -> None:
            # 按 run_id 再找一遍：创建请求超时的话这里并不知道 id
            items = await self.call("sandbox", "GET", f"/v1/{kind}")
            ids = {i["id"] for i in items if i.get("run_id") == live.name} | ({known} - {""})
            for id in ids:
                await self.call("sandbox", "DELETE", f"/v1/{kind}/{id}",
                                timeout=self.config.delete_timeout)

        async def revoke() -> None:
            if grant:
                await self.call("sandbox", "DELETE", grant)

        async def key() -> None:
            live.keyed = False
            await self.proxy.disable({"id": live.task_id})
            live.cap = None

        async def sandbox() -> None:
            await remove("sandboxes", live.sandbox_id)

        async def harness() -> None:
            await remove("harnesses", live.harness_id)

        async def memory() -> None:
            await self.call("memory", "DELETE", f"/v1/runs/{live.name}/grant")

        async def attempt(steps: list) -> list:
            left = []
            for step in steps:
                try:
                    await step()
                except Exception as e:
                    log.warning("Run %s 清理失败，稍后重试：%s", live.run_id,
                                e if isinstance(e, ServiceError) else type(e).__name__)
                    left.append(step)
            return left

        steps = await attempt([revoke, key])
        await self._keep_partial(live)
        steps += await attempt([sandbox])
        if self.kernel.run(live.run_id)["outcome"] == "submitted" and live.harness_id:
            await self._linger(live.harness_id)  # 让 harness 把会话送完
        steps += [harness, memory]
        delay = min(self.config.interval, 1)
        while steps := await attempt(steps):
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)
        del self.lives[live.run_id]
        self.wake.set()

    async def _keep_partial(self, live: Live) -> None:
        """尽力而为：取不出来只记一条事件，不重试。空目录不存。"""
        run = self.kernel.run(live.run_id)
        if live.collected or not live.sandbox_id \
                or (run["outcome"], run["reason"]) != ("failed", Reason.BUDGET_EXHAUSTED):
            return
        live.collected = True
        from .run_api import Correctable, keep_workspace  # run_api 依赖本模块
        try:
            if path := await keep_workspace(self, live):
                self.kernel.note(live.run_id, "partial", {"path": str(path)})
        except Exception as e:
            why = str(e) if isinstance(e, (ServiceError, Correctable)) else type(e).__name__
            self.kernel.note(live.run_id, "partial", {"error": live.scrub(why)[:DETAIL_LIMIT]})

    async def _linger(self, harness_id: str) -> None:
        deadline = time.monotonic() + self.config.linger
        while time.monotonic() < deadline and not self.stopping.is_set():
            with contextlib.suppress(ServiceError):
                found = await self.call("sandbox", "GET", "/v1/harnesses")
                if not any(h["id"] == harness_id and h["status"] != "exited" for h in found):
                    return
            await asyncio.sleep(min(self.config.interval, 0.5))

    # ---- 开 Run ----

    def backoff(self, task: dict[str, Any]) -> float:
        """失败后还要等多少秒才能重试。"""
        failures, ended = 0, ""
        for run in reversed(self.kernel.task(task["id"])["runs"]):
            if run["outcome"] == "released":
                continue
            if run["outcome"] != "failed":
                break
            failures, ended = failures + 1, ended or run["ended_at"]
        failures = min(failures, task["attempts_used"])  # 重开后归零
        if not failures:
            return 0
        delay = min(self.config.retry_base * 2 ** min(failures - 1, 30), self.config.retry_max)
        return max(0, delay - _since(ended))

    def waiting_for(self, task: dict[str, Any]) -> str:
        """给人看：这个任务现在在等什么。"""
        state, front = task["state"], task["profile"] == FRONT
        if state == State.READY and (unmet := [n for n in task.get("needs", ()) if n["state"] != State.DONE]):
            if failed := [str(n["task_id"]) for n in unmet if n["state"] == State.FAILED]:
                return f"前置任务 {'、'.join(failed)} 失败，等你处理"
            return f"等任务 {'、'.join(str(n['task_id']) for n in unmet)} 验收通过"
        if front and (state == State.WAITING
                      or state == State.READY and not self.kernel.pending(task["id"])):
            return "等你发消息"
        if state == State.WAITING:
            return "等前台答复提问" if self.kernel.asking(task["id"]) == "front" else "等你答复提问"
        if state == State.ACCEPTING:
            return "等待验收"
        if state != State.READY:
            return ""
        limit = (f"等空闲名额（同时最多 {self.config.max_fronts} 个前台）" if front
                 else f"等空闲名额（同时最多执行 {self.config.max_runs} 个，连等答复的最多 {self.config.max_open} 个）")
        if any(run["task_id"] == task["id"] for run in self.kernel.open_runs()):
            if front:
                return limit if self._full(front) else "等待恢复"
            return "已答复，等待恢复" if self._can_resume() else f"已答复，{limit}"
        if remaining := self.backoff(task):
            return f"上次失败，约 {remaining:.0f} 秒后重试"
        if any(live.task_id == task["id"] for live in self.lives.values()) or task["id"] in self.stale:
            return "等上一次执行的环境清理完"
        if task["id"] in self.drafting:
            return "等起草结束"
        if task["id"] in self.judging:
            return "等模型评判停下"
        if self._full(front):
            return limit
        if self._held(task):
            return "等前台的额度上限更新"
        return f"调度器无法启动：{self.blocked}" if self.blocked else "等待调度"

    async def _available(self, tasks: list[dict[str, Any]]) -> None:
        await self.proxy.check_models({TIERS[t[k]] for t in tasks for k in ("lead_tier", "worker_tier")})
        await self.call("sandbox", "GET", "/v1/sandboxes")
        await self.call("sandbox", "GET", "/v1/harnesses")
        await self.call("memory", "GET", "/v1/runs/ens-health/entries?limit=1")

    async def _schedule(self) -> None:
        # 旧 Run 清理完（含停用 key）才开新的，迟到的停用误伤不到新 Run
        cleaning = self.stale | self.drafting | set(self.judging) | {live.task_id for live in self.lives.values()}
        ready = [t for t in self.kernel.tasks()
                 if t["state"] == State.READY and all(n["state"] == State.DONE for n in t["needs"])]
        open_runs = {run["task_id"]: run["id"] for run in self.kernel.open_runs()}
        fresh = []
        for task in ready:
            try:
                front = task["profile"] == FRONT
                if front and not self.kernel.pending(task["id"]):
                    continue
                if (run_id := open_runs.get(task["id"])) is None:
                    if task["id"] not in cleaning and not self.backoff(task) and not self._held(task):
                        fresh.append(task)
                elif run_id in self.lives:
                    live = self.lives[run_id]
                    if front and (self._full(front)
                                  or live.cap is not None and live.cap > self.kernel.cap(task["id"])):
                        continue
                    if not front and not self._can_resume():
                        continue
                    self.kernel.start_run(task["id"])  # 已答复、Run 还在，直接恢复
                else:
                    self.kernel.release(run_id, "Run 的环境已经不在")
            except Exception:
                log.exception("任务 %s 调度出错", task["id"])
        if not fresh:
            self.blocked = ""
            return
        # 一类名额满了不影响另一类
        fresh = [t for t in fresh if not self._full(t["profile"] == FRONT)]
        if not fresh:
            return
        try:
            await self._available(fresh)
        except ServiceError as e:
            self.blocked = str(e)
            return
        self.blocked = ""
        for task in fresh:
            if self._full(task["profile"] == FRONT):
                continue
            try:
                task = self.kernel.task(task["id"])  # 检查服务期间可能被取消了
                if task["state"] != State.READY or self._held(task):
                    continue
                history = self._history(task)
                run_id = self.kernel.start_run(task["id"])
                live = self.lives[run_id] = self._live(run_id, task["id"])
                self.metered[task["id"]] = time.monotonic() + self.config.spend_settle
                live.start = asyncio.create_task(self._launch(live, task, history))
            except Exception:
                log.exception("任务 %s 开始失败", task["id"])

    def _alive(self, live: Live) -> bool:
        return not self.stopping.is_set() and not self.kernel.run(live.run_id)["ended_at"]

    async def _launch(self, live: Live, task: dict[str, Any], history: list[str]) -> None:
        step = "准备"
        try:
            profile, config = PROFILES[task["profile"]], self.config
            lifetime = min(task["timeout_s"] + config.wait_max + config.margin, MAX_LIFETIME)
            if not profile.image:  # 没有沙箱
                live.expires_at = time.time() + lifetime
            else:
                step = "创建沙箱"
                # 和检查用同一个镜像；网络仍按模板
                image = task["check_env"]["image"] if task["check_env"] else profile.image
                try:
                    box = await self.call("sandbox", "POST", "/v1/sandboxes", timeout=config.create_timeout, body={
                        "run_id": live.name, "image": image, "resources": asdict(profile.resources),
                        "egress": list(profile.egress), "max_lifetime_s": lifetime})
                except ServiceError as e:
                    if e.kind == "image_not_found" and task["check_env"]:
                        raise ServiceError(f"冻结的镜像 {image}（{task['check_env']['image_name']}）不在了。"
                                           "恢复这个镜像，或在任务失败后带契约重开以锁定现在的镜像", e.kind) from None
                    raise
                live.sandbox_id, live.expires_at = box["id"], float(box["expires_at"])
                if not self._alive(live):
                    return
                step = "登记沙箱凭证"
                await self.put_grant(f"/v1/sandboxes/{live.sandbox_id}/grant", "sandbox",
                                     live.sandbox_token, live.expires_at)
                if not self._alive(live):
                    return
                step = "放入项目"
                original = self.kernel.input_data(task["id"])
                if original is not None:
                    await self._put_workspace(live, original)
                    if not self._alive(live):
                        return
                if task["needs"]:
                    step = "放入前置成果"
                    async with self.handoff(task["id"]) as (merged, _):
                        with open(merged, "rb") as f:
                            await self._put_workspace(live, f)
                    if not self._alive(live):
                        return
                step = "放入检查文件"
                if files := task["contract"].get("check_files"):
                    chosen, live.check_dirs = await asyncio.to_thread(project.placeable, files, original)
                    live.checks = {path: files[path].encode() for path in chosen}
                    if chosen:
                        await self._put_workspace(live, _tar({path: files[path] for path in chosen}))
                        if not self._alive(live):
                            return
            step = "登记会话凭证"
            front = task["profile"] == FRONT
            # 前台接着原来的对话，要能读同一任务以前的 Run；别的任务从头重来
            previous = {"previous": [self.name(r["id"]) for r in self.kernel.task(task["id"])["runs"]
                                     if r["id"] != live.run_id][-MAX_PREVIOUS:]} if front else {}
            await self.put_grant(f"/v1/runs/{live.name}/grant", "memory",
                                 live.session_token, live.expires_at, **previous)
            if not self._alive(live):
                return
            step = "启用模型 key"
            run = self.kernel.run(live.run_id)
            if front:
                if not (cap := self.kernel.cap(task["id"])):
                    self._abort(live, Reason.BUDGET_EXHAUSTED, "project 预算已经全部分给子任务或花完")
                    return
                live.cap = cap  # 先记下，启用期间子任务降低上限能看出来
                task = {**task, "budget_micros": cap}
            await self.proxy.enable(task, (run["lead_model"], run["worker_model"]), lifetime)
            live.keyed = front
            if not self._alive(live):
                return
            step = "启动 harness"
            self.tokens[hashlib.sha256(live.kernel_token.encode()).digest()] = live.run_id
            packet = {
                "run_id": live.name, "contract": task["contract"], "profile": task["profile"],
                "lead_model": run["lead_model"], "worker_model": run["worker_model"],
                "max_output_tokens": profile.max_output_tokens,
                "model": {"url": config.harness_model_url, "key": live.model_key},
                "kernel": {"url": config.harness_kernel_url, "token": live.kernel_token},
                "memory": {"url": config.harness_memory_url, "token": live.session_token}}
            if front:  # 同一任务每次都接着同一个会话
                packet["session"] = str(uuid.uuid5(uuid.NAMESPACE_URL,
                                                   f"ens:{self.kernel.instance}:{task['id']}"))
            else:
                packet |= {"history": history, "input": self.kernel.input(task["id"]) is not None,
                           "checks": list(live.checks),
                           "sandbox": {"url": config.harness_sandbox_url, "id": live.sandbox_id,
                                       "token": live.sandbox_token}}
                if task["needs"]:
                    packet["needs"] = [{"alias": n["alias"], "dir": f"/workspace/inputs/{n['alias']}",
                                        "goal": self.kernel.task(n["task_id"])["contract"]["goal"]
                                        .strip().split("\n")[0]} for n in task["needs"]]
            started = await self.call(
                "sandbox", "POST", "/v1/harnesses", timeout=config.create_timeout,
                body={"run_id": live.name, "packet": packet, "max_lifetime_s": lifetime})
            live.harness_id = started["id"]
        except Exception as e:
            # 只记异常类型：别的异常文字可能带着请求内容
            why = str(e) if isinstance(e, (ServiceError, Conflict)) else type(e).__name__
            live.doomed = f"启动失败（{step}）：{why}"
            log.warning("Run %s %s", live.run_id, live.doomed)
        finally:
            self.wake.set()

    @contextlib.asynccontextmanager
    async def handoff(self, task_id: int) -> AsyncIterator[tuple[Path, str]]:
        """把前置成果合成一个临时的 tar，给出路径和 sha256，用完删掉。"""
        root = self.config.home / "artifacts"
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.TemporaryDirectory(dir=root, prefix=".tmp-needs-") as tmp:
            path = Path(tmp) / "inputs.tar"
            sha256 = await asyncio.to_thread(
                self.artifacts.merge, self.kernel.handoff(task_id), path, MAX_PUT)
            yield path, sha256

    async def _put_workspace(self, live: Live, data: Any) -> None:
        """data 是 tar 的内容或打开的文件。"""
        url = f"{self.config.sandbox_url.rstrip('/')}/v1/sandboxes/{live.sandbox_id}/files"
        try:
            async with self.session.put(
                    url, params={"path": "/workspace"}, data=data, allow_redirects=False,
                    headers={"Authorization": f"Bearer {live.sandbox_token}"},
                    timeout=aiohttp.ClientTimeout(total=180)) as r:
                if r.status != 200:
                    raise ServiceError(f"沙箱服务返回 {r.status}")
        except TimeoutError:
            raise ServiceError("沙箱服务超时") from None
        except aiohttp.ClientError as e:
            raise ServiceError(f"连不上沙箱服务（{type(e).__name__}）") from None

    def _history(self, task: dict[str, Any]) -> list[str]:
        """以前的问答，加上最近一次失败的原因。前台接着原来的对话，不需要。"""
        if task["profile"] == FRONT:
            return []
        full = self.kernel.task(task["id"])
        history = [
            f"以前的提问（模型提出）：{_clip(q['question'], HISTORY_LIMIT)}\n"
            f"{'前台代人的' if q['answered_by'] == 'front' else '人的'}答复：{_clip(q['answer'], HISTORY_LIMIT)}"
            for q in full["questions"] if q["answer"] is not None]
        for e in reversed(full["events"]):
            if e["kind"] == "state" and e["data"].get("reason") and e["from_state"] in (
                    State.RUNNING, State.ACCEPTING):
                data = e["data"]
                text = f"上一次失败的原因：{data['reason']}"
                if data.get("detail"):
                    text += ("\n详情（可能含模型或沙箱的输出，仅供参考）："
                             + _clip(str(data["detail"]), DETAIL_LIMIT))
                if "results" in data:
                    text += _acceptance(data)
                history.append(text)
                break
        return history
