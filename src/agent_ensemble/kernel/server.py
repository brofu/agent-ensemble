"""内核的 HTTP 接口：人的操作，加上给执行者的 /v1/run/*（见 run_api.py）。调度和验收程序不对外开放。"""

import hmac
import json
from typing import Any

from aiohttp import web

from . import run_api
from .dispatcher import Dispatcher, ServiceError
from .drafter import DraftFailed, Drafter
from .kernel import Conflict, Kernel, NotFound
from .states import IllegalTransition, State
from .verifier import Verifier

KERNEL = web.AppKey("kernel", Kernel)
VERIFIER = web.AppKey("verifier", Verifier)
DRAFTER = web.AppKey("drafter", Drafter)
MAX_BODY = 8 << 20  # 契约里有 check_files


def make_app(kernel: Kernel, token: str, dispatcher: Dispatcher | None = None) -> web.Application:
    expected = f"Bearer {token}".encode()

    @web.middleware
    async def guard(request: web.Request, handler: Any) -> web.StreamResponse:
        resource = request.match_info.route.resource
        if dispatcher and resource and resource.canonical.startswith(run_api.PREFIX):
            return await handler(request)  # 由 run_api 自己核对 Run 凭证
        given = request.headers.get("Authorization", "").encode("utf-8", "surrogateescape")
        if not hmac.compare_digest(given, expected):
            return web.json_response({"error": "凭证无效"}, status=401)
        try:
            response = await handler(request)
            if dispatcher and request.method != "GET":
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
    app.add_routes(routes)
    if dispatcher:
        app[run_api.DISPATCHER] = dispatcher
        app.add_routes(run_api.routes)
        app[VERIFIER] = Verifier(dispatcher)
        app[DRAFTER] = Drafter(dispatcher)
        app.cleanup_ctx.append(_dispatching)
    return app


async def _dispatching(app: web.Application):
    await app[run_api.DISPATCHER].start()
    await app[VERIFIER].start()
    yield
    await app[VERIFIER].stop()
    await app[run_api.DISPATCHER].stop()


routes = web.RouteTableDef()
TASK = r"/v1/tasks/{id:\d{1,15}}"


async def _body(request: web.Request, required: set[str], optional: set[str] = frozenset()) -> dict:
    try:
        body = await request.json()
    except json.JSONDecodeError:
        raise ValueError("请求内容不是合法的 JSON") from None
    if not isinstance(body, dict) or not required <= set(body) <= required | optional:
        raise ValueError(f"需要字段 {sorted(required)}，可选 {sorted(optional)}")
    return body


def _target(request: web.Request) -> tuple[Kernel, int]:
    return request.app[KERNEL], int(request.match_info["id"])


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
    return web.json_response([_view(request, t) for t in request.app[KERNEL].tasks()])


@routes.post("/v1/tasks")
async def create(request: web.Request) -> web.Response:
    kernel = request.app[KERNEL]
    body = await _body(request, {"goal", "budget_micros"},
                       {"profile", "max_attempts", "timeout_s", "lead_tier", "worker_tier"})
    return _task(request, kernel.create_project(**body))


@routes.get(TASK)
async def show(request: web.Request) -> web.Response:
    return _task(request, _target(request)[1])


@routes.put(TASK + "/contract")
async def set_contract(request: web.Request) -> web.Response:
    kernel, task_id = _target(request)
    kernel.set_contract(task_id, (await _body(request, {"contract"}))["contract"])
    return _task(request, task_id)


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
    await _probe(request, *kernel.approvable(task_id, version))
    kernel.approve(task_id, version)  # 试跑期间契约或状态变了，这里会拒绝
    return _task(request, task_id)


@routes.post(TASK + "/answer")
async def answer(request: web.Request) -> web.Response:
    kernel, task_id = _target(request)
    kernel.answer(task_id, (await _body(request, {"text"}))["text"])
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
    if changes.get("contract") is not None:
        profile = kernel.reopenable(task_id, **changes)
        await _probe(request, changes["contract"], profile)
    kernel.reopen(task_id, **changes)
    return _task(request, task_id)


@routes.post(TASK + "/review")
async def review(request: web.Request) -> web.Response:
    kernel, task_id = _target(request)
    body = await _body(request, {"run_id", "results"}, {"comment"})
    kernel.review(task_id, **body)
    return _task(request, task_id)


async def _probe(request: web.Request, contract: dict, profile: str) -> None:
    """冻结之前先试跑：在没有任何产物时就能通过的程序项，判断不了做没做。"""
    if not (verifier := request.app.get(VERIFIER)):
        return
    if passed := await verifier.probe(contract, profile):
        names = "、".join(f"[{i['id']}] {i['description']}" for i in contract["acceptance"] if i["id"] in passed)
        raise Conflict(f"没有批准：以下验收项在没有任何产物时也能通过：{names}。"
                       "请让命令依赖产物，例如在前面加 test -e <产物路径> && ，改好后再批准")
