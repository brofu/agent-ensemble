"""给 verifier 容器的接口：取产物和原项目、报告进度、交报告。

只认本次验收的凭证。容器里的程序是可信的，但它的请求仍按不可信处理：报告逐项核对后才改状态。
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Awaitable, Callable
from typing import Any

from aiohttp import web

from ..http_util import bearer, error, read, unauthorized
from ..sandbox.provider import ResourceExceeded
from ..verifier.checks import MAX_BROKEN, PROBE_RUNS
from .kernel import Conflict
from .states import IllegalTransition
from .verifier import Job, Verifier

VERIFIER = web.AppKey("verifier", Verifier)
PREFIX = "/v1/verify/"
MAX_REPORT = 64 << 20
MAX_TEXT = 10000  # 证据里单个字段的字符数上限
MAX_WHY = 500

routes = web.RouteTableDef()


def verify_only(handler: Callable[[web.Request, Verifier, Job], Awaitable[web.StreamResponse]]):
    async def wrapped(request: web.Request) -> web.StreamResponse:
        verifier = request.app[VERIFIER]
        job = verifier.tokens.get(hashlib.sha256(bearer(request)).digest())
        if job is None:
            return unauthorized()
        try:
            return await handler(request, verifier, job)
        except ResourceExceeded as e:
            return error(413, "resource_exceeded", str(e))
        except (ValueError, TypeError, OverflowError) as e:
            return error(400, "bad_request", str(e))
    return wrapped


def _object(data: bytes) -> dict:
    try:
        body = json.loads(data)
        json.dumps(body, ensure_ascii=False, allow_nan=False).encode()  # 存不进库的（孤立代理项、NaN）不收
    except (ValueError, RecursionError):
        raise ValueError("请求内容不是合法的 JSON") from None
    if not isinstance(body, dict):
        raise ValueError("请求内容必须是对象")
    return body


def _evidence(value: Any, command: str, ran: bool) -> dict:
    """证据的字段和类型。ran 表示命令一定执行过；否则可以只有一句说明。命令以契约为准。"""
    texts = {"command", "stdout", "stderr", "note"}
    if not isinstance(value, dict) or not set(value) <= texts | {"exit_code", "timed_out", "duration_s"}:
        raise ValueError("证据格式不对")
    if not all(isinstance(value[k], str) for k in texts & set(value)):
        raise ValueError("证据格式不对")
    if ran or "exit_code" in value:
        code, duration = value.get("exit_code", ""), value.get("duration_s")
        if not (code is None or type(code) is int and abs(code) < 2**31) or type(value.get("timed_out")) is not bool \
                or type(duration) not in (int, float) or not math.isfinite(duration) \
                or not {"stdout", "stderr"} <= set(value):
            raise ValueError("证据格式不对")
    elif "note" not in value:
        raise ValueError("证据格式不对")
    return {**{k: v[-MAX_TEXT:] if isinstance(v, str) else v for k, v in value.items()}, "command": command}


def _result(value: Any, command: str, ran: bool) -> list:
    if not isinstance(value, list) or len(value) != 2 or type(value[0]) is not bool:
        raise ValueError("结果格式不对")
    evidence = _evidence(value[1], command, ran)
    _consistent(value[0], evidence)
    return [value[0], evidence]


def _consistent(ok: Any, evidence: dict) -> None:
    """通过的充要条件是命令执行过、没超时、退出码为 0，不能只听它说通过。"""
    if ok is not (evidence.get("exit_code") == 0 and evidence.get("timed_out") is False):
        raise ValueError("结果与证据不一致")


@routes.get(PREFIX + "artifact")
@verify_only
async def artifact(request: web.Request, verifier: Verifier, job: Job) -> web.StreamResponse:
    if job.mode != "check":
        return error(404, "not_found", "试跑没有产物")
    task = verifier.kernel.task(job.task_id)
    items = next(r["delivery"] for r in task["runs"] if r["id"] == job.run_id).get("artifacts", [])
    index = request.query.get("index", "")
    if not index.isascii() or not index.isdigit() or int(index) >= len(items):
        return error(404, "not_found", "没有这个产物")
    path = verifier.config.home / "artifacts" / f"run-{job.run_id}" / items[int(index)]["file"]
    if not path.is_file():
        return error(404, "not_found", "读不到产物文件")
    return web.FileResponse(path)


@routes.get(PREFIX + "input")
@verify_only
async def project(request: web.Request, verifier: Verifier, job: Job) -> web.Response:
    if job.base is None:
        return error(404, "not_found", "这次验收没有原项目")
    return web.Response(body=job.base, content_type="application/x-tar")


@routes.get(PREFIX + "needs")
@verify_only
async def needs(request: web.Request, verifier: Verifier, job: Job) -> web.StreamResponse:
    if job.needs is None:
        return error(404, "not_found", "这次验收没有前置成果")
    return web.FileResponse(job.needs)


@routes.post(PREFIX + "progress")
@verify_only
async def progress(request: web.Request, verifier: Verifier, job: Job) -> web.Response:
    """出错原因给人看；做过的项和弄坏沙箱的次数留给重试的容器。"""
    body = _object(await read(request, MAX_REPORT))
    if not set(body) <= {"why", "kind", "broken", "done"}:
        raise ValueError("字段不对")
    commands = {i["id"]: i["command"] for i in job.programs()}
    why, broken, done = body.get("why"), body.get("broken", {}), body.get("done", {})
    if why is not None and not isinstance(why, str) or not isinstance(broken, dict) or not isinstance(done, dict) \
            or not set(broken) | set(done) <= set(commands) \
            or not all(type(n) is int and 0 < n < MAX_BROKEN for n in broken.values()):
        raise ValueError("进度格式不对")
    done = {id: _result(value, commands[id], False) for id, value in done.items()}
    if verifier.tokens.get(job.digest) is not job:  # 读请求体期间这次验收结束了
        return unauthorized()
    if why is not None:
        job.why = job.progress.why = "".join(c for c in why if c.isprintable())[:MAX_WHY]
        job.kind = "image_not_found" if body.get("kind") == "image_not_found" else ""
    for id, count in broken.items():
        job.progress.broken[id] = max(count, job.progress.broken.get(id, 0))
    if done:
        job.progress.done.update(done)
        job.progress.delay = 0
    return web.json_response({})


@routes.post(PREFIX + "report")
async def report(request: web.Request) -> web.Response:
    """收下的报告原样重交时照样答应，不会记两次。"""
    verifier = request.app[VERIFIER]
    token = hashlib.sha256(bearer(request)).digest()
    if token not in verifier.tokens and token not in verifier.accepted:
        return unauthorized()
    try:
        data = await read(request, MAX_REPORT)
    except ResourceExceeded as e:
        return error(413, "resource_exceeded", str(e))
    digest = hashlib.sha256(data).digest()
    if (accepted := verifier.accepted.get(token)) is not None:
        return web.json_response({}) if accepted == digest else error(409, "conflict", "这次验收已经交过报告")
    if (job := verifier.tokens.get(token)) is None:
        return unauthorized()
    # 从这里到记录完成没有 await，同一凭证的两个请求不会交错
    try:
        found = _accept(verifier, job, _object(data))
    except (ValueError, TypeError, OverflowError, Conflict, IllegalTransition) as e:
        job.why = job.progress.why = f"验收报告被拒绝：{e}"[:MAX_WHY]
        return error(409, "rejected", str(e))
    verifier.remember(token, digest)
    job.report.set_result(found)
    return web.json_response({})


def _accept(verifier: Verifier, job: Job, body: dict) -> dict:
    """核对报告：凭证对应当前这次验收（见调用处和 record_checks）、产物、契约版本、程序项不多不少。"""
    probe = job.mode == "probe"
    fields = {"contract_version", "artifacts"} | ({"runs"} if probe else {"results", "evidence"})
    if set(body) != fields:
        raise ValueError(f"报告需要字段 {sorted(fields)}")
    if probe:
        version, delivered, programs = 0, [], job.programs()
    else:
        task = verifier.kernel.task(job.task_id)
        delivery = next(r["delivery"] for r in task["runs"] if r["id"] == job.run_id)
        version, delivered = task["contract_version"], [a["sha256"] for a in delivery.get("artifacts", [])]
        programs = [i for i in task["contract"]["acceptance"] if i["kind"] == "program"]
    if type(body["contract_version"]) is not int or body["contract_version"] != version:
        raise ValueError("报告针对的契约版本与冻结的不一致")
    if body["artifacts"] != delivered:
        raise ValueError("报告针对的产物与交付记录不一致")
    commands = {i["id"]: i["command"] for i in programs}
    parts = [body["runs"]] if probe else [body["results"], body["evidence"]]
    if not all(isinstance(p, dict) and set(p) == set(commands) for p in parts):
        raise ValueError("结果必须与契约的程序项一一对应，不多不少")
    if probe:
        runs = {}
        for id, command in commands.items():
            done = body["runs"][id]
            if not isinstance(done, list) or len(done) > PROBE_RUNS:
                raise ValueError("试跑结果格式不对")
            runs[id] = [tuple(_result(r, command, True)) for r in done]
        return {"runs": runs}
    evidence = {id: _evidence(body["evidence"][id], command, False) for id, command in commands.items()}
    for id in commands:
        _consistent(body["results"][id], evidence[id])
    verifier.kernel.record_checks(job.run_id, {id: body["results"][id] for id in commands}, evidence)
    verifier.d.wake.set()
    return {}
