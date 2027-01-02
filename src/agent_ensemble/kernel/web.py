"""网页：登录、静态文件、交付产物的读取和预览。页面和脚本在 ../web/。

会话、登录码和预览链接只记在内存里，内核重启后重新运行 ens web。
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import mimetypes
import posixpath
import re
import secrets
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

from aiohttp import web

from .artifacts import Artifacts
from .kernel import Kernel, NotFound

SESSION_S = 7 * 86400
CODE_S = 60
PREVIEW_S = 3600
MAX_LISTED = 5000
STATIC = Path(__file__).resolve().parent.parent / "web"
ASSETS = {"app.js": "text/javascript", "ui.js": "text/javascript", "task.js": "text/javascript",
          "dashboard.js": "text/javascript", "plan.js": "text/javascript",
          "login.js": "text/javascript", "style.css": "text/css"}
# 不要求凭证的路由。其中非 GET 的请求仍要核对来源
PUBLIC = {"/", "/login", "/static/{name}", "/preview/{token}/{path}"}
HOST = re.compile(r"(?:127\.0\.0\.1|localhost):(\d{1,5})")
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data: blob:; "
       "frame-src 'self'; form-action 'none'; base-uri 'none'; frame-ancestors 'none'")
HEADERS = {"Content-Security-Policy": CSP, "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
           "Cache-Control": "no-store"}
MIME = {".js": "text/javascript", ".mjs": "text/javascript", ".css": "text/css", ".html": "text/html",
        ".htm": "text/html", ".json": "application/json", ".svg": "image/svg+xml", ".wasm": "application/wasm"}

WEB = web.AppKey("web", object)
TENANT = getattr(web, "RequestKey", web.AppKey)("tenant", str)  # 旧版 aiohttp 没有 RequestKey


def _digest(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8", "surrogateescape")).hexdigest()


def _refuse(status: int, message: str) -> web.Response:
    return web.json_response({"error": message}, status=status)


def _live(table: dict, key: str) -> Any:
    """取一条还没过期的记录，顺便丢掉过期的。每条的第一项是到期时间。"""
    now = time.monotonic()
    for old in [k for k, v in table.items() if v[0] <= now]:
        del table[old]
    return table.get(key)


class Web:
    def __init__(self, kernel: Kernel, artifacts: Path) -> None:
        self.kernel = kernel
        self.codes: dict[str, tuple[float, str]] = {}  # 登录码哈希 -> (到期, 租户)
        self.sessions: dict[str, tuple[float, str]] = {}  # 会话哈希 -> (到期, 租户)
        self.previews: dict[str, tuple[float, int, list[dict]]] = {}  # 链接里的随机串 -> (到期, Run, 清单)
        self.files = Artifacts(artifacts)

    def delivery(self, tenant: str, task_id: int, run_id: int) -> list[dict]:
        self.kernel.owned(tenant, task_id)
        for run in self.kernel.task(task_id)["runs"]:
            if run["id"] == run_id and run["delivery"] is not None:
                return run["delivery"].get("artifacts", [])
        raise NotFound(f"任务 {task_id} 没有 Run {run_id} 的交付")


# ---- 认证 ----


def authenticate(request: web.Request, bearer: bytes) -> web.Response | None:
    """通过则记下租户（request[TENANT]）（公开路由没有），否则返回拒绝的响应。"""
    resource = request.match_info.route.resource
    public = resource is not None and resource.canonical in PUBLIC
    given = request.headers.get("Authorization")
    if given is not None and not public:  # harness、命令行等，不看 Cookie 和 Host
        if not hmac.compare_digest(given.encode("utf-8", "surrogateescape"), bearer):
            return _refuse(401, "凭证无效")
        request[TENANT] = "local"
        return None
    host = request.headers.get("Host", "")
    match = HOST.fullmatch(host)
    web_request = public or request.path == "/logout" or "Cookie" in request.headers
    if not match:
        return _refuse(403, "只能用 127.0.0.1 或 localhost 访问") if web_request else _refuse(401, "凭证无效")
    preview = public and resource.canonical.startswith("/preview/")
    if not public:
        session = _live(request.app[WEB].sessions, _digest(request.cookies.get(f"ens_session_{match[1]}", "")))
        if not session:
            return _refuse(401, "请在终端运行 ens web 登录")
        request[TENANT] = session[1]
    if request.method not in ("GET", "HEAD") and not preview:
        upload = request.method == "PUT" and request.path.endswith("/input")
        if (upload or request.headers.get("Origin") != f"http://{host}"
                or request.content_type != "application/json"):
            return _refuse(403, "请求来源或类型不对")
    return None


def session_of(request: web.Request) -> tuple[str, str] | None:
    """Cookie 会话的 (哈希, 租户)。"""
    if not (match := HOST.fullmatch(request.headers.get("Host", ""))):
        return None
    key = _digest(request.cookies.get(f"ens_session_{match[1]}", ""))
    found = _live(request.app[WEB].sessions, key)
    return (key, found[1]) if found else None


async def _headers(request: web.Request, response: web.StreamResponse) -> None:
    for name, value in HEADERS.items():
        response.headers.setdefault(name, value)


# ---- 路由 ----

routes = web.RouteTableDef()
RUN = r"/v1/tasks/{id:\d{1,15}}/runs/{run_id:\d{1,15}}"


def _static(name: str, kind: str) -> web.Response:
    return web.Response(body=(STATIC / name).read_bytes(), content_type=kind, charset="utf-8")


@routes.get("/")
async def index(request: web.Request) -> web.Response:
    return _static("index.html" if session_of(request) else "nologin.html", "text/html")


@routes.get("/login")
async def login_page(request: web.Request) -> web.Response:
    return _static("login.html", "text/html")


@routes.get("/static/{name}")
async def asset(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    if name not in ASSETS:
        raise NotFound("没有这个文件")
    return _static(name, ASSETS[name])


@routes.post("/v1/login")
async def new_code(request: web.Request) -> web.Response:
    """只接受本机凭证：发一个 60 秒内用一次的登录码。"""
    if "Authorization" not in request.headers:
        return _refuse(403, "登录码只能用命令行申请")
    state: Web = request.app[WEB]
    code = secrets.token_urlsafe(32)
    _live(state.codes, "")
    state.codes[_digest(code)] = (time.monotonic() + CODE_S, request[TENANT])
    return web.json_response({"code": code})


@routes.post("/login")
async def login(request: web.Request) -> web.Response:
    state: Web = request.app[WEB]
    try:
        code = (await request.json())["code"]
        key = _digest(code)
    except (ValueError, TypeError, KeyError, AttributeError):
        raise ValueError("需要字段 code") from None
    if not (found := _live(state.codes, key)):
        return _refuse(403, "登录链接无效或已过期，请在终端重新运行 ens web")
    del state.codes[key]
    token = secrets.token_urlsafe(32)
    state.sessions[_digest(token)] = (time.monotonic() + SESSION_S, found[1])
    response = web.json_response({})
    port = HOST.fullmatch(request.headers["Host"])[1]
    response.set_cookie(f"ens_session_{port}", token, max_age=SESSION_S, path="/", httponly=True,
                        samesite="Strict")
    return response


@routes.post("/logout")
async def logout(request: web.Request) -> web.Response:
    response = web.json_response({})
    if found := session_of(request):
        request.app[WEB].sessions.pop(found[0], None)
        response.del_cookie(f"ens_session_{HOST.fullmatch(request.headers['Host'])[1]}", path="/")
    return response


def _delivery(request: web.Request) -> tuple[Web, int, list[dict]]:
    state: Web = request.app[WEB]
    run_id = int(request.match_info["run_id"])
    return state, run_id, state.delivery(request[TENANT], int(request.match_info["id"]), run_id)


@routes.get(RUN + "/files")
async def list_files(request: web.Request) -> web.Response:
    state, run_id, artifacts = _delivery(request)
    found = await asyncio.to_thread(state.files.listing, run_id, artifacts)
    files = [{"path": path, "size": found[path]} for path in sorted(found)]
    return web.json_response({"files": files[:MAX_LISTED], "total": len(files)})


@routes.get(RUN + "/files/{path:.+}")
async def get_file(request: web.Request) -> web.Response:
    state, run_id, artifacts = _delivery(request)
    name = request.match_info["path"]
    if (data := await asyncio.to_thread(state.files.read, run_id, artifacts, name)) is None:
        raise NotFound("交付里没有这个文件")
    return web.Response(body=data, content_type="application/octet-stream", headers={
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(posixpath.basename(name), safe='')}"})


@routes.post(RUN + "/preview")
async def new_preview(request: web.Request) -> web.Response:
    try:
        if await request.json() != {}:
            raise ValueError("不需要任何字段")
    except json.JSONDecodeError:
        raise ValueError("请求内容不是合法的 JSON") from None
    state, run_id, artifacts = _delivery(request)
    found = await asyncio.to_thread(state.files.listing, run_id, artifacts)
    # index.html 和层级浅的排前面
    pages = sorted((p for p in found if p.lower().endswith((".html", ".htm"))),
                   key=lambda p: (posixpath.basename(p).lower() != "index.html", p.count("/"), p))
    if not pages:
        raise ValueError("这次交付里没有网页")
    token = secrets.token_urlsafe(32)
    _live(state.previews, "")
    state.previews[token] = (time.monotonic() + PREVIEW_S, run_id, artifacts)
    return web.json_response({"url": f"/preview/{token}/", "entries": pages[:MAX_LISTED]})


@routes.get("/preview/{token}/{path:.*}")
async def preview(request: web.Request) -> web.Response:
    """模型写的网页，不可信。只认链接里的随机串，不看任何凭证。"""
    state: Web = request.app[WEB]
    token, path = request.match_info["token"], request.match_info["path"]
    if not (found := _live(state.previews, token)):
        return web.Response(status=404, text="预览链接已过期，请回到任务页重新打开")
    _, run_id, artifacts = found
    if not path or path.endswith("/"):
        path += "index.html"
    # 不透明源下 'self' 的含义不可靠，写成这个链接自己的前缀，页面加载和请求不了别的地址
    source = f"http://{request.headers['Host']}/preview/{token}/"
    headers = {
        "Content-Security-Policy": f"sandbox allow-scripts allow-pointer-lock; default-src {source} "
                                   f"'unsafe-inline' data: blob:; connect-src {source}; form-action 'none'",
        "Access-Control-Allow-Origin": "*"}
    if (data := await asyncio.to_thread(state.files.read, run_id, artifacts, path)) is None:
        if f"{path}/index.html" in await asyncio.to_thread(state.files.listing, run_id, artifacts):
            raise web.HTTPFound(f"/preview/{token}/{quote(path)}/", headers=headers)
        return web.Response(status=404, text="交付里没有这个文件", headers=headers)
    suffix = posixpath.splitext(path)[1].lower()
    kind = MIME.get(suffix) or mimetypes.guess_type("x" + suffix)[0] or "application/octet-stream"
    if kind.startswith("text/") or kind == "application/json":
        kind += "; charset=utf-8"
    return web.Response(body=data, headers={**headers, "Content-Type": kind})


def setup(app: web.Application, kernel: Kernel, artifacts: Path) -> None:
    app[WEB] = Web(kernel, artifacts)
    app.add_routes(routes)
    app.on_response_prepare.append(_headers)
