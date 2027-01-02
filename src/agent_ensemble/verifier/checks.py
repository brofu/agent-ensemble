"""每个程序项在一个全新的沙箱里执行（design.md 8）：放产物、放检查文件、执行、收集证据。

平台故障（ServiceError）不算不通过，交给内核稍后重试。
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import json
import posixpath
import tarfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from typing import Any

import aiohttp

from ..sandbox.provider import WORKSPACE

MAX_BROKEN = 3  # 同一项累计弄坏这么多次沙箱才算不通过
PROBE_RUNS = 2  # 批准前每项试跑几次，挑出时好时坏的
MAX_PROBE = 4  # 同时试跑的沙箱数
MAX_PUT = 200 * 1024 * 1024  # 沙箱服务一次最多收这么多
TAIL = 4000
CREATE_TIMEOUT = 180
DELETE_TIMEOUT = 40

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


class ServiceError(Exception):
    def __init__(self, message: str, kind: str = "") -> None:
        super().__init__(message)
        self.kind = kind


class Broke(Exception):
    """命令开始执行后沙箱坏掉或消失。"""


class Unplaceable(Exception):
    """产物或检查文件放不进沙箱，重试也一样。"""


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


class Boxes:
    """验收组里的沙箱。镜像、规格和网络是内核登记组时定的，这里选不了。"""

    def __init__(self, session: aiohttp.ClientSession, url: str, group: str, token: str) -> None:
        self.session = session
        self.url = f"{url.rstrip('/')}/v1/groups/{group}/sandboxes"
        self.headers = {"Authorization": f"Bearer {token}"}

    async def _request(self, method: str, path: str, timeout: float, **kw: Any) -> tuple[int, dict]:
        try:
            async with self.session.request(
                    method, self.url + path, headers=self.headers, allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=timeout), **kw) as r:
                return r.status, json.loads(await r.read())
        except TimeoutError:
            raise ServiceError("沙箱服务超时") from None
        except (aiohttp.ClientError, ValueError) as e:
            raise ServiceError(f"连不上沙箱服务（{type(e).__name__}）") from None

    @contextlib.asynccontextmanager
    async def box(self) -> AsyncIterator[str]:
        status, body = await self._request("POST", "", CREATE_TIMEOUT, json={})
        if status != 200:
            raise ServiceError(f"沙箱服务返回 {status}", str(body.get("kind", "")))
        try:
            yield body["id"]
        finally:
            await self._destroy(body["id"])

    async def _destroy(self, id: str) -> None:
        """尽力而为：没删掉的在内核回收验收组时一起销毁。"""
        for _ in range(3):
            with contextlib.suppress(ServiceError):
                if (await self._request("DELETE", f"/{id}", DELETE_TIMEOUT))[0] == 200:
                    return
            await asyncio.sleep(0.2)

    async def put(self, id: str, path: str, data: bytes) -> None:
        status, body = await self._request("PUT", f"/{id}/files", 180, params={"path": path}, data=data)
        if status == 200:
            return
        if status in (400, 413) or body.get("kind") in ("sandbox_error", "resource_exceeded"):
            raise Unplaceable(f"往 {path} 放文件失败：{body.get('error', status)}")
        raise ServiceError(f"放文件时沙箱服务返回 {status}")

    async def exec(self, id: str, cmd: list[str], timeout: float) -> dict:
        status, body = await self._request(
            "POST", f"/{id}/exec", timeout + 60, json={"cmd": cmd, "timeout": timeout})
        if status == 200:
            return body
        if body.get("kind") in ("sandbox_not_found", "resource_exceeded") or not await self._alive(id):
            raise Broke(body.get("error", status))
        raise ServiceError(f"执行命令时沙箱服务返回 {status}")

    async def _alive(self, id: str) -> bool:
        status, body = await self._request("GET", f"/{id}", 30)
        if status != 200:
            raise ServiceError(f"沙箱服务返回 {status}")
        return body.get("alive") is True


async def _clear(boxes: Boxes, id: str, paths: Sequence[str] | dict, what: str) -> None:
    """腾出位置。"""
    try:
        cleared = await boxes.exec(id, ["bash", "-c", CLEAR, "sh", *paths], 60)
    except Broke as e:  # 还没开始执行检查命令
        raise ServiceError(f"放{what}时沙箱坏了：{e}") from None
    if cleared["exit_code"] != 0:
        raise Unplaceable(f"产物占住了{what}的位置，清不掉：" + _tail(cleared["stderr"]))


async def check(boxes: Boxes, files: dict[str, str], command: str, timeout: float,
                artifacts: Sequence[dict] = (), fetch: Callable[[int, dict], Awaitable[bytes]] | None = None,
                base: bytes | None = None, needs: bytes | None = None) -> tuple[bool, dict]:
    """在全新的沙箱里放好产物和检查文件，执行一项。返回是否通过和证据。"""
    async with boxes.box() as id:
        if base is not None:
            await boxes.put(id, WORKSPACE, base)
        for n, artifact in enumerate(artifacts):
            data = await fetch(n, artifact)
            path = artifact["path"] if artifact.get("dir") else posixpath.dirname(artifact["path"])
            await boxes.put(id, path, data)
        if needs is not None:  # 产物带来的 inputs 整个清掉，只认内核给的原件
            await _clear(boxes, id, ["inputs"], "前置成果")
            await boxes.put(id, WORKSPACE, needs)
        if files:
            await _clear(boxes, id, files, "检查文件")
            await boxes.put(id, WORKSPACE, _tar(files))
        r = await boxes.exec(id, ["bash", "-c", command], timeout)
    evidence = {"command": command, "exit_code": r["exit_code"], "timed_out": r["timed_out"],
                "duration_s": round(r["duration_s"], 3),
                "stdout": _tail(r["stdout"]), "stderr": _tail(r["stderr"])}
    if r["truncated"]:
        evidence["note"] = "输出超过上限，保留的末尾不是真正的末尾"
    return r["exit_code"] == 0 and not r["timed_out"], evidence
