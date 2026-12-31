"""各 HTTP 服务共用的请求、响应处理。"""

from __future__ import annotations

import hashlib
import hmac
import json

from aiohttp import web

from .sandbox.provider import ResourceExceeded

MAX_JSON = 1024 * 1024


def error(status: int, kind: str, message: str) -> web.Response:
    return web.json_response({"error": message, "kind": kind}, status=status)


def unauthorized() -> web.Response:
    return error(401, "unauthorized", "凭证无效")


def bearer(request: web.Request) -> bytes:
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    return token.encode("utf-8", "surrogateescape") if scheme == "Bearer" else b""


async def read(request: web.Request, limit: int) -> bytes:
    data = bytearray()
    async for chunk in request.content.iter_chunked(65536):
        data += chunk
        if len(data) > limit:
            raise ResourceExceeded("请求内容超过大小限制")
    return bytes(data)


async def json_body(request: web.Request, required: set[str], optional: set[str] = frozenset()) -> dict:
    try:
        body = json.loads(await read(request, MAX_JSON))
    except (ValueError, RecursionError):
        raise ValueError("请求内容不是合法的 JSON") from None
    if not isinstance(body, dict) or not required <= set(body) <= required | optional:
        raise ValueError(f"需要字段 {sorted(required)}，可选 {sorted(optional)}")
    return body


def parse_grant(body: dict, admin: bytes) -> tuple[bytes, float]:
    """校验登记请求，返回 token 的哈希和过期时间。过期时间的范围由调用方检查。"""
    token, expires = body["token"], body["expires_at"]
    if not isinstance(token, str) or not 32 <= len(token) <= 512 or not token.isascii() \
            or not token.isprintable() or " " in token:
        raise ValueError("token 须为 32 到 512 个可见 ASCII 字符")
    if isinstance(expires, bool) or not isinstance(expires, (int, float)):
        raise ValueError("expires_at 须为 UTC 时间戳（秒）")
    digest = hashlib.sha256(token.encode()).digest()
    if hmac.compare_digest(digest, admin):
        raise ValueError("不能用管理凭证作为 Run 凭证")
    return digest, expires
