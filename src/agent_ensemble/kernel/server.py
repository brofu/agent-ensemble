"""内核的 HTTP 接口。目前只有人的操作；调度、执行和验收不对外开放。"""

import hmac
import json
from typing import Any

from aiohttp import web

from .kernel import Conflict, Kernel, NotFound
from .states import IllegalTransition

KERNEL = web.AppKey("kernel", Kernel)


def make_app(kernel: Kernel, token: str) -> web.Application:
    expected = f"Bearer {token}".encode()

    @web.middleware
    async def guard(request: web.Request, handler: Any) -> web.StreamResponse:
        given = request.headers.get("Authorization", "").encode("utf-8", "surrogateescape")
        if not hmac.compare_digest(given, expected):
            return web.json_response({"error": "凭证无效"}, status=401)
        try:
            return await handler(request)
        except NotFound as e:
            return web.json_response({"error": str(e)}, status=404)
        except (Conflict, IllegalTransition) as e:
            return web.json_response({"error": str(e)}, status=409)
        except (ValueError, TypeError) as e:
            return web.json_response({"error": str(e)}, status=400)

    app = web.Application(middlewares=[guard])
    app[KERNEL] = kernel
    app.add_routes(routes)
    return app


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


def _task(kernel: Kernel, task_id: int) -> web.Response:
    return web.json_response(kernel.task(task_id))


@routes.get("/v1/tasks")
async def list_tasks(request: web.Request) -> web.Response:
    return web.json_response(request.app[KERNEL].tasks())


@routes.post("/v1/tasks")
async def create(request: web.Request) -> web.Response:
    kernel = request.app[KERNEL]
    body = await _body(request, {"goal", "budget_micros"},
                       {"profile", "max_attempts", "timeout_s", "lead_tier", "worker_tier"})
    return _task(kernel, kernel.create_project(**body))


@routes.get(TASK)
async def show(request: web.Request) -> web.Response:
    return _task(*_target(request))


@routes.put(TASK + "/contract")
async def set_contract(request: web.Request) -> web.Response:
    kernel, task_id = _target(request)
    kernel.set_contract(task_id, (await _body(request, {"contract"}))["contract"])
    return _task(kernel, task_id)


@routes.post(TASK + "/approve")
async def approve(request: web.Request) -> web.Response:
    kernel, task_id = _target(request)
    kernel.approve(task_id, (await _body(request, {"version"}))["version"])
    return _task(kernel, task_id)


@routes.post(TASK + "/answer")
async def answer(request: web.Request) -> web.Response:
    kernel, task_id = _target(request)
    kernel.answer(task_id, (await _body(request, {"text"}))["text"])
    return _task(kernel, task_id)


@routes.post(TASK + "/cancel")
async def cancel(request: web.Request) -> web.Response:
    kernel, task_id = _target(request)
    kernel.cancel(task_id)
    return _task(kernel, task_id)


@routes.post(TASK + "/reopen")
async def reopen(request: web.Request) -> web.Response:
    kernel, task_id = _target(request)
    optional = {"budget_micros", "contract", "lead_tier", "worker_tier"}
    kernel.reopen(task_id, **await _body(request, set(), optional))
    return _task(kernel, task_id)
