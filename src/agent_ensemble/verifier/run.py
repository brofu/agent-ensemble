"""一次验收：按运行包执行检查，把报告交给内核。由 harness 镜像的入口按运行包的 verify 字段进来。

报告和进度只发给内核；做不成时说明原因后以非零码退出，重试由内核决定。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import sys
from typing import Any

import aiohttp

from .checks import (MAX_BROKEN, MAX_PROBE, MAX_PUT, PROBE_RUNS, Boxes, Broke, ServiceError, Unplaceable,
                     check)

DELAYS = (0.2, 0.5, 1, 2, 5)


class Kernel:
    """内核给验收的接口（kernel/verify_api.py），只认本次验收的凭证。"""

    def __init__(self, session: aiohttp.ClientSession, url: str, token: str) -> None:
        self.session = session
        self.url = f"{url.rstrip('/')}/v1/verify/"
        self.headers = {"Authorization": f"Bearer {token}"}

    async def _download(self, path: str, limit: int, **params: str) -> tuple[str, bytes | None]:
        """返回内容的 sha256 和内容；超过 limit 时内容是 None，不占内存。"""
        digest, data = hashlib.sha256(), bytearray()
        size = 0
        try:
            async with self.session.get(
                    self.url + path, params=params, headers=self.headers, allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=600)) as r:
                if r.status != 200:
                    raise ServiceError(f"从内核取文件失败：{r.status}")
                async for chunk in r.content.iter_chunked(1 << 20):
                    digest.update(chunk)
                    size += len(chunk)
                    if size <= limit:
                        data += chunk
        except (aiohttp.ClientError, TimeoutError) as e:
            raise ServiceError(f"从内核取文件时连接中断（{type(e).__name__}）") from None
        return digest.hexdigest(), bytes(data) if size <= limit else None

    async def artifact(self, index: int, item: dict) -> bytes:
        """取一个产物归档并与交付记录核对。"""
        sha256, data = await self._download("artifact", MAX_PUT, index=str(index))
        if sha256 != item["sha256"]:
            raise ServiceError(f"产物文件 {item['file']} 与交付记录不一致")
        if data is None:
            raise Unplaceable(f"往 {item['path']} 放文件失败：请求内容超过大小限制")
        return data

    async def project(self, sha256: str) -> bytes:
        found, data = await self._download("input", MAX_PUT)
        if found != sha256 or data is None:
            raise ServiceError("取到的原项目与记录不一致")
        return data

    async def needs(self, sha256: str) -> bytes:
        """前置成果，内核从原件合成。"""
        found, data = await self._download("needs", MAX_PUT)
        if found != sha256 or data is None:
            raise ServiceError("取到的前置成果与记录不一致")
        return data

    async def progress(self, **body: Any) -> None:
        """进度只为给人看和重试时接着做，发不出去不要紧。"""
        with contextlib.suppress(aiohttp.ClientError, TimeoutError):
            async with self.session.post(
                    self.url + "progress", json=body, headers=self.headers, allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=15)):
                pass

    async def report(self, body: dict) -> bool:
        """交报告。回复丢了就原样再交，内核不会记两次。"""
        data = json.dumps(body).encode()
        for delay in (*DELAYS, None):
            try:
                async with self.session.post(
                        self.url + "report", data=data, headers=self.headers, allow_redirects=False,
                        timeout=aiohttp.ClientTimeout(total=60)) as r:
                    if r.status < 500:
                        if r.status != 200:
                            print(f"内核拒绝了报告：{r.status}", file=sys.stderr)
                        return r.status == 200
            except (aiohttp.ClientError, TimeoutError):
                pass
            if delay is not None:
                await asyncio.sleep(delay)
        print("交不出报告", file=sys.stderr)
        return False


async def _verify(p: dict, boxes: Boxes, kernel: Kernel) -> dict:
    """正式验收。做过的项和弄坏沙箱的次数随进度交给内核，换一个容器重试时接着算。"""
    done, broken = dict(p["done"]), dict(p["broken"])
    base_delay, max_delay = p["retry"]
    needs = await kernel.needs(p["needs"]) if p.get("needs") else None
    for item in p["items"]:
        id = item["id"]
        while id not in done:
            try:
                done[id] = await check(boxes, p["check_files"], item["command"], item["timeout"],
                                       p["artifacts"], kernel.artifact, needs=needs)
            except Unplaceable as e:
                done[id] = False, {"command": item["command"], "note": str(e)}
            except Broke as e:
                broken[id] = count = broken.get(id, 0) + 1
                if count < MAX_BROKEN:
                    await kernel.progress(why=f"验收项 {id} 执行中沙箱坏了（第 {count} 次）", broken={id: count})
                    await asyncio.sleep(min(base_delay * 2 ** (count - 1), max_delay))
                else:
                    done[id] = False, {"command": item["command"], "note": f"执行中沙箱 {count} 次坏掉或消失：{e}"}
        await kernel.progress(why="", done={id: done[id]})
    return {"results": {i: ok for i, (ok, _) in done.items()},
            "evidence": {i: evidence for i, (_, evidence) in done.items()}}


async def _probe(p: dict, boxes: Boxes, kernel: Kernel) -> dict:
    """在没有产物的沙箱里把每个程序项执行两次。沙箱一直坏的那次没有记录。"""
    base = await kernel.project(p["base"]) if p["base"] else None
    limit = asyncio.Semaphore(MAX_PROBE)

    async def one(item: dict) -> tuple[bool, dict] | None:
        async with limit:
            for _ in range(MAX_BROKEN):
                with contextlib.suppress(Broke):
                    try:
                        return await check(boxes, p["check_files"], item["command"], item["timeout"], base=base)
                    except Unplaceable as e:
                        raise ServiceError(str(e)) from None
            return None

    tasks = [asyncio.create_task(one(i)) for i in p["items"] for _ in range(PROBE_RUNS)]
    try:
        results = await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.wait(tasks)
    return {"runs": {item["id"]: [r for r in results[n * PROBE_RUNS:(n + 1) * PROBE_RUNS] if r is not None]
                     for n, item in enumerate(p["items"])}}


async def execute(packet: dict) -> int:
    p = packet["verify"]
    async with aiohttp.ClientSession() as session:
        kernel = Kernel(session, p["kernel"]["url"], p["kernel"]["token"])
        sandbox = p["sandbox"]
        boxes = Boxes(session, sandbox["url"], sandbox["group"], sandbox["token"])
        try:
            report = await (_probe if p["mode"] == "probe" else _verify)(p, boxes, kernel)
        except ServiceError as e:
            await kernel.progress(why=str(e), kind=e.kind)
            print(f"验收没做成：{e}", file=sys.stderr)
            return 1
        except Exception as e:  # 只报类型：别的异常文字可能带着请求内容
            await kernel.progress(why=type(e).__name__)
            print(f"验收出错：{type(e).__name__}", file=sys.stderr)
            return 1
        report |= {"contract_version": p["contract_version"],
                   "artifacts": [a["sha256"] for a in p["artifacts"]]}
        return 0 if await kernel.report(report) else 1
