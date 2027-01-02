"""内核的 HTTP 接口：人的操作，加上给执行者的 /v1/run/*（见 run_api.py）和给验收容器的
/v1/verify/*（见 verify_api.py）。调度不对外开放。
"""

import asyncio
import hashlib
import json
import tempfile
from dataclasses import asdict
from pathlib import Path
from typing import Any

from aiohttp import web

from .. import project
from . import dashboard, judge_api, run_api, verify_api
from . import web as pages
from .dispatcher import Dispatcher, ServiceError
from .drafter import DraftFailed, Drafter
from .judge import Judge
from .judge_api import JUDGE
from .kernel import Conflict, Kernel, NotFound
from .profiles import FRONT
from .states import IllegalTransition, State
from .usage import NoUsage, UsageSource
from .verifier import Verifier
from .verify_api import VERIFIER

KERNEL = web.AppKey("kernel", Kernel)
DRAFTER = web.AppKey("drafter", Drafter)
USAGE = web.AppKey("usage", object)
MAX_BODY = 8 << 20  # 契约里有 check_files
MAX_PROBING = 2  # 整份批准时同时试跑的任务数


def make_app(kernel: Kernel, token: str, dispatcher: Dispatcher | None = None,
             usage_source: UsageSource | None = None) -> web.Application:
    expected = f"Bearer {token}".encode()

    @web.middleware
    async def guard(request: web.Request, handler: Any) -> web.StreamResponse:
        resource = request.match_info.route.resource
        own = (run_api.PREFIX, verify_api.PREFIX, judge_api.PREFIX)
        if dispatcher and resource and resource.canonical.startswith(own):
            return await handler(request)  # 由 run_api、verify_api、judge_api 自己核对 Run、验收、评判凭证
        if denied := pages.authenticate(request, expected):
            return denied
        try:
            response = await handler(request)
            if dispatcher and request.method not in ("GET", "HEAD"):
                dispatcher.wake.set()
            return response
        except NotFound as e:
            return web.json_response({"error": str(e)}, status=404)
        except (Conflict, IllegalTransition) as e:
            return web.json_response({"error": str(e)}, status=409)
        except (ValueError, TypeError) as e:
            return web.json_response({"error": str(e)}, status=400)
        except DraftFailed as e:
            return web.json_response({"error": str(e)}, status=502)
        except ServiceError as e:
            return web.json_response({"error": f"沙箱服务不可用（{e}），这次操作没有执行，请稍后重试"}, status=503)

    app = web.Application(middlewares=[guard], client_max_size=MAX_BODY)
    app[KERNEL] = kernel
    app[USAGE] = usage_source or NoUsage()
    app.add_routes(routes)
    home = dispatcher.config.home if dispatcher else kernel.inputs.parent
    pages.setup(app, kernel, home / "artifacts")
    if dispatcher:
        app[run_api.DISPATCHER] = dispatcher
        app.add_routes(run_api.routes)
        app[VERIFIER] = Verifier(dispatcher)
        app.add_routes(verify_api.routes)
        app[DRAFTER] = Drafter(dispatcher)
        app[JUDGE] = Judge(dispatcher)
        app.add_routes(judge_api.routes)
        app.cleanup_ctx.append(_dispatching)
    return app


async def _dispatching(app: web.Application):
    await app[run_api.DISPATCHER].start()
    await app[VERIFIER].start()
    await app[DRAFTER].start()
    await app[JUDGE].start()
    yield
    await app[JUDGE].stop()
    await app[DRAFTER].stop()
    await app[VERIFIER].stop()
    await app[run_api.DISPATCHER].stop()


routes = web.RouteTableDef()
TASK = r"/v1/tasks/{id:\d{1,15}}"
PROJECT = r"/v1/projects/{id:\d{1,15}}"


async def _body(request: web.Request, required: set[str], optional: set[str] = frozenset()) -> dict:
    try:
        body = await request.json()
    except json.JSONDecodeError:
        raise ValueError("请求内容不是合法的 JSON") from None
    if not isinstance(body, dict) or not required <= set(body) <= required | optional:
        raise ValueError(f"需要字段 {sorted(required)}，可选 {sorted(optional)}")
    return body


def _tenant(request: web.Request) -> str:
    """由凭证决定（见 web.authenticate），不看请求内容。以后接登录只改那里。"""
    return request[pages.TENANT]


def _target(request: web.Request) -> tuple[Kernel, int]:
    kernel, task_id = request.app[KERNEL], int(request.match_info["id"])
    kernel.owned(_tenant(request), task_id)
    return kernel, task_id


def _view(request: web.Request, task: dict) -> dict:
    """附上调度器知道的“在等什么”。"""
    dispatcher = request.app.get(run_api.DISPATCHER)
    waiting = dispatcher.waiting_for(task) if dispatcher else ""
    if dispatcher and task["state"] == State.ACCEPTING:
        waiting = request.app[VERIFIER].waiting_for(task["id"])
    return {**task, "waiting_for": waiting}


def _task(request: web.Request, task_id: int) -> web.Response:
    return web.json_response(_view(request, request.app[KERNEL].task(task_id)))


@routes.get("/v1/usage")
@routes.post("/v1/usage")
async def usage(request: web.Request) -> web.Response:
    """订阅模式的账号用量刹车。POST 重新起算（ens up 时）。"""
    dispatcher = request.app.get(run_api.DISPATCHER)
    if not dispatcher or not dispatcher.config.subscription:
        raise Conflict("不是订阅模式")
    limit = (await _body(request, {"max_usage"}))["max_usage"] if request.method == "POST" else None
    try:
        return web.json_response(await dispatcher.proxy.usage(limit))
    except ServiceError as e:
        return web.json_response({"error": f"读不到订阅用量（{e}）"}, status=503)


@routes.get("/v1/tasks")
async def list_tasks(request: web.Request) -> web.Response:
    return web.json_response([_view(request, t) for t in request.app[KERNEL].tasks(_tenant(request))])


@routes.post("/v1/tasks")
async def create(request: web.Request) -> web.Response:
    kernel = request.app[KERNEL]
    body = await _body(request, {"goal", "budget_micros"},
                       {"profile", "max_attempts", "timeout_s", "lead_tier", "worker_tier"})
    return _task(request, kernel.create_project(**body, tenant=_tenant(request)))


@routes.get(TASK)
async def show(request: web.Request) -> web.Response:
    return _task(request, _target(request)[1])


@routes.put(TASK + "/contract")
async def set_contract(request: web.Request) -> web.Response:
    kernel, task_id = _target(request)
    kernel.set_contract(task_id, (await _body(request, {"contract"}))["contract"])
    return _task(request, task_id)


@routes.post(TASK + "/kinds")
async def assign_kinds(request: web.Request) -> web.Response:
    kernel, task_id = _target(request)
    body = await _body(request, {"version", "items"})
    kernel.assign(task_id, body["version"], body["items"])
    return _task(request, task_id)


@routes.put(TASK + "/input")
async def set_input(request: web.Request) -> web.Response:
    """流式收下项目的 tar，检查后存起来。context 参数是起草时要给模型看的文件。"""
    kernel, task_id = _target(request)
    task = kernel.task(task_id)
    if task["state"] != State.PROPOSED:
        raise Conflict(f"只有 {State.PROPOSED} 的任务能带入项目")
    if task["needs"]:
        raise Conflict("有前置任务的任务不能带入项目")
    context = request.query.getall("context", [])
    if len(context) > project.MAX_CONTEXT:
        raise ValueError(f"context 最多 {project.MAX_CONTEXT} 个")
    kernel.inputs.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(dir=kernel.inputs, prefix=".tmp-") as tmp:
        received, total = Path(tmp) / "upload.tar", 0
        with open(received, "wb") as f:
            async for chunk in request.content.iter_chunked(1 << 20):
                if (total := total + len(chunk)) > project.MAX_TAR:
                    raise ValueError(f"项目超过大小上限 {project.MAX_BYTES >> 20} MiB")
                f.write(chunk)
        data, files, size, names = await asyncio.to_thread(lambda: project.check(received.read_bytes()))
        if missing := [p for p in context if p not in names]:
            raise ValueError("项目里没有这些文件：" + "、".join(missing))
        sha256 = hashlib.sha256(data).hexdigest()
        (Path(tmp) / "clean.tar").write_bytes(data)
        (Path(tmp) / "clean.tar").replace(kernel.input_path(task_id, sha256))
    kernel.set_input(task_id, sha256, size, files, context)
    for old in kernel.inputs.glob(f"task-{task_id}-*.tar"):
        if old != kernel.input_path(task_id, kernel.input(task_id)["sha256"]):
            old.unlink(missing_ok=True)
    return _task(request, task_id)


@routes.get(TASK + "/input")
async def get_input(request: web.Request) -> web.Response:
    kernel, task_id = _target(request)
    kernel.task(task_id)
    if (data := kernel.input_data(task_id)) is None:
        raise NotFound(f"任务 {task_id} 没有带入项目")
    return web.Response(body=data, content_type="application/x-tar")


@routes.post(TASK + "/draft")
async def draft(request: web.Request) -> web.Response:
    _, task_id = _target(request)
    body = await _body(request, {"version"}, {"feedback"})
    if not (drafter := request.app.get(DRAFTER)):
        raise Conflict("这个内核没有接 LLM Proxy，不能起草")
    questions = await drafter.draft(task_id, body["version"], body.get("feedback", ""))
    return web.json_response({**_view(request, request.app[KERNEL].task(task_id)), "questions": questions})


@routes.post(TASK + "/approve")
async def approve(request: web.Request) -> web.Response:
    kernel, task_id = _target(request)
    version = (await _body(request, {"version"}))["version"]
    contract, profile = kernel.approvable(task_id, version)
    record = kernel.input(task_id)
    env = await _probe(request, contract, profile, kernel.input_data(task_id))
    # 试跑期间契约、项目或状态变了，这里会拒绝
    kernel.approve(task_id, version, record["sha256"] if record else "", env)
    return _task(request, task_id)


@routes.post(TASK + "/answer")
async def answer(request: web.Request) -> web.Response:
    kernel, task_id = _target(request)
    body = await _body(request, {"text"}, {"question_id"})
    kernel.answer(task_id, body["text"], body.get("question_id"))
    return _task(request, task_id)


@routes.post(TASK + "/cancel")
async def cancel(request: web.Request) -> web.Response:
    kernel, task_id = _target(request)
    kernel.cancel(task_id)
    return _task(request, task_id)


@routes.post(TASK + "/reopen")
async def reopen(request: web.Request) -> web.Response:
    kernel, task_id = _target(request)
    optional = {"budget_micros", "contract", "lead_tier", "worker_tier"}
    changes = await _body(request, set(), optional)
    env = None
    if changes.get("contract") is not None:
        profile = kernel.reopenable(task_id, **changes)
        env = await _probe(request, changes["contract"], profile, kernel.input_data(task_id))
    kernel.reopen(task_id, **changes, check_env=env)
    return _task(request, task_id)


@routes.post(TASK + "/review")
async def review(request: web.Request) -> web.Response:
    kernel, task_id = _target(request)
    body = await _body(request, {"run_id", "results"}, {"comment"})
    kernel.review(task_id, **body)
    return _task(request, task_id)


# ---- 和前台对话的 project，编号就是根任务编号 ----


def _chat(request: web.Request) -> tuple[Kernel, int]:
    kernel, task_id = _target(request)
    task = kernel.task(task_id)
    if task["profile"] != FRONT:
        raise NotFound(f"没有 project {task_id}")
    return kernel, task_id


def _project(request: web.Request, task_id: int) -> web.Response:
    kernel = request.app[KERNEL]
    root = kernel.task(task_id)
    children = [t for t in kernel.tasks(_tenant(request)) if t["parent_id"] == task_id]
    return web.json_response({
        "root": _view(request, root), "tasks": [_summary(_view(request, t)) for t in children],
        "committed_micros": kernel.committed(task_id), "cap_micros": kernel.cap(task_id),
        "front_spent_micros": root["spent_micros"],
        "total_spent_micros": root["spent_micros"] + sum(t["spent_micros"] for t in children)})


def _summary(task: dict) -> dict:
    keys = ("id", "profile", "state", "reason", "budget_micros", "spent_micros", "waiting_for",
            "needs", "needed_by", "stale_contract", "contract", "contract_version")
    return {**{k: task[k] for k in keys}, "goal": task["contract"]["goal"]}


@routes.get("/v1/projects")
async def list_projects(request: web.Request) -> web.Response:
    tasks = request.app[KERNEL].tasks(_tenant(request))
    return web.json_response([_view(request, t) for t in tasks
                              if t["profile"] == FRONT and t["parent_id"] is None])


@routes.post("/v1/projects")
async def create_chat(request: web.Request) -> web.Response:
    body = await _body(request, {"name", "budget_micros"}, {"lead_tier", "worker_tier"})
    return _project(request, request.app[KERNEL].create_chat(**body, tenant=_tenant(request)))


@routes.get(PROJECT)
async def show_project(request: web.Request) -> web.Response:
    return _project(request, _chat(request)[1])


@routes.get(PROJECT + "/messages")
async def get_messages(request: web.Request) -> web.Response:
    """长轮询：有编号大于 after 的消息就返回。"""
    kernel, task_id = _chat(request)
    after = int(request.query.get("after", "0"))
    wait = float(request.query.get("wait", "0"))
    if not 0 <= after < 2**53 or not 0 <= wait <= run_api.MAX_WAIT:
        raise ValueError(f"after 须为非负整数，wait 须在 0 到 {run_api.MAX_WAIT} 之间")
    dispatcher = request.app.get(run_api.DISPATCHER)
    deadline = asyncio.get_running_loop().time() + wait
    while not (found := kernel.messages(task_id, after)):
        if asyncio.get_running_loop().time() >= deadline or dispatcher and dispatcher.stopping.is_set():
            break
        await asyncio.sleep(0.1)
    return web.json_response({"messages": found})


@routes.post(PROJECT + "/messages")
async def post_message(request: web.Request) -> web.Response:
    kernel, task_id = _chat(request)
    return web.json_response({"id": kernel.message(task_id, (await _body(request, {"text"}))["text"])})


@routes.post(PROJECT + "/budget")
async def raise_budget(request: web.Request) -> web.Response:
    kernel, task_id = _chat(request)
    kernel.raise_budget(task_id, (await _body(request, {"budget_micros"}))["budget_micros"])
    return _project(request, task_id)


@routes.post(PROJECT + "/approve")
async def approve_plan(request: web.Request) -> web.Response:
    """一次批准一批：逐个检查、试跑（最多 2 个并行），全部通过才批准。"""
    kernel, root = _chat(request)
    body = (await _body(request, {"tasks"}))["tasks"]
    if not isinstance(body, dict) or not all(k.isascii() and k.isdigit() and len(k) <= 15 for k in body):
        raise ValueError('tasks 须是 {"任务编号": 版本}')
    versions = {int(k): v for k, v in body.items()}
    found = kernel.approvable_plan(root, versions)
    limit = asyncio.Semaphore(MAX_PROBING)

    async def one(task_id: int) -> tuple[str, dict | None]:
        async with limit:
            contract, profile = found[task_id]
            record = kernel.input(task_id)
            try:
                env = await _probe(request, contract, profile, kernel.input_data(task_id))
            except (NotFound, Conflict, ValueError) as e:
                raise type(e)(f"任务 {task_id}：{e}") from None
            except ServiceError as e:
                raise Conflict(f"任务 {task_id}：沙箱服务不可用（{e}），请稍后重试") from None
            return record["sha256"] if record else "", env

    jobs = {task_id: asyncio.create_task(one(task_id)) for task_id in found}
    try:
        await asyncio.gather(*jobs.values())
    finally:  # 有一个不行，还在跑的试跑就不用跑了
        for job in jobs.values():
            job.cancel()
        await asyncio.wait(jobs.values())
        for job in jobs.values():
            if not job.cancelled():
                job.exception()  # 报第一个就够了，其余的取过免得 asyncio 报警
    # 试跑期间契约、项目或状态变了，这里会拒绝
    kernel.approve_plan(root, versions, {task_id: job.result() for task_id, job in jobs.items()})
    return _project(request, root)


@routes.post(PROJECT + "/close")
async def close_project(request: web.Request) -> web.Response:
    kernel, task_id = _chat(request)
    kernel.close(task_id)
    return _project(request, task_id)


async def _dashboard(request: web.Request, root: int | None) -> web.Response:
    """仪表盘一页所需的全部数据。没有 token 数据的任务 usage 为 null。"""
    kernel, dispatcher = request.app[KERNEL], request.app.get(run_api.DISPATCHER)
    rows = dashboard.rows(kernel, _tenant(request), root)
    used = await request.app[USAGE].usage([r["id"] for r in rows])
    for row in rows:
        models = used.get(row["id"])
        row["usage"] = None if models is None else {name: asdict(u) for name, u in models.items()}
        row["waiting_for"] = _view(request, row)["waiting_for"]
    mode = "real"
    if dispatcher:
        mode = "subscription" if dispatcher.config.subscription else "mock" if dispatcher.config.mock else "real"
    return web.json_response({"tasks": rows, "totals": dashboard.totals(kernel, rows), "mode": mode})


@routes.get("/v1/dashboard")
async def overview(request: web.Request) -> web.Response:
    return await _dashboard(request, None)


@routes.get(PROJECT + "/dashboard")
async def project_dashboard(request: web.Request) -> web.Response:
    return await _dashboard(request, _chat(request)[1])


async def _probe(request: web.Request, contract: dict, profile: str, base: bytes | None) -> dict | None:
    """冻结之前先试跑，返回试跑用的检查环境，和契约一起冻结。

    在没有任何产物时就能通过的程序项，判断不了做没做。带入项目时在原项目上试跑；回归项反过来，
    现在就必须通过。每项跑两次，结果不一致的也不能批准。
    """
    if not (verifier := request.app.get(VERIFIER)):
        return None
    env = await verifier.freeze(contract, profile)
    runs: dict[str, list[tuple[bool, dict]]] = {}
    passed = await verifier.probe(contract, env, base, runs)
    items = [i for i in contract["acceptance"] if i["kind"] == "program"]

    def names(found: list[dict]) -> str:
        return "、".join(f"[{i['id']}] {i['description']}" for i in found)

    def outputs(found: list[dict]) -> str:
        return "".join(
            f"\n[{i['id']}] 第 {n} 次{'通过' if ok else '不通过'}，退出码 {e['exit_code']}"
            + ("，超时" if e["timed_out"] else "") + "".join(f"\n{e[k][-500:]}" for k in ("stdout", "stderr") if e[k])
            for i in found for n, (ok, e) in enumerate(runs[i["id"]], 1))

    if flaky := [i for i in items if len({ok for ok, _ in runs[i["id"]]}) > 1]:
        raise Conflict(f"没有批准：以下验收项两次试跑结果不一致：{names(flaky)}。"
                       "可能的原因：用了没固定种子的随机数、依赖当前时间、依赖网络、并发或执行顺序。"
                       "请让检查结果稳定后再批准" + outputs(flaky))
    if broken := [i for i in items if i.get("regression")
                  and (i["id"] not in passed or len(runs[i["id"]]) < 2)]:
        raise Conflict(f"没有批准：以下回归项在原项目上就没通过：{names(broken)}。"
                       f"回归项只能是现在就能通过的检查{outputs(broken)}")
    if vacuous := [i for i in items if not i.get("regression") and i["id"] in passed]:
        where = "在还没做任何修改的原项目上" if base is not None else "在没有任何产物时"
        raise Conflict(f"没有批准：以下验收项{where}也能通过：{names(vacuous)}。"
                       + ("请让命令检查这次要做的改动；原本就该通过的检查请标 regression"
                          if base is not None else
                          "请让命令依赖产物，例如在前面加 test -e <产物路径> && ，改好后再批准"))
    return env
