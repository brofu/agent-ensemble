"""LLM Proxy（LiteLLM）管理接口的薄客户端。一个任务一个 key，key 就是预算凭证。

key 由内核算出，不入库；日志和错误信息里只有服务名和状态码。
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import aiohttp

from ..tokens import load_or_create


class ServiceError(Exception):
    """调用外部服务失败。消息里只有服务名和状态码。kind 是对方给的错误类别。"""

    def __init__(self, message: str, kind: str = "") -> None:
        super().__init__(message)
        self.kind = kind


class Proxy:
    def __init__(self, url: str, home: Path, instance: str, timeout: float = 15) -> None:
        self.url, self.home, self.instance, self.timeout = url.rstrip("/"), home, instance, timeout
        self.session: aiohttp.ClientSession | None = None

    def key(self, task_id: int) -> str:
        secret = load_or_create(self.home / "key-secret").encode()
        return "sk-ens-" + hmac.new(secret, f"{self.instance}/{task_id}".encode(), hashlib.sha256).hexdigest()

    def _hash(self, task_id: int) -> str:
        """LiteLLM 也认 key 的哈希，用它查询，key 本身不会进它的访问日志。"""
        return hashlib.sha256(self.key(task_id).encode()).hexdigest()

    async def _call(self, method: str, path: str, *, body: Any = None, params: dict | None = None,
                    ok: tuple[int, ...] = (200,)) -> tuple[int, Any]:
        try:
            token = (self.home / "proxy-admin-key").read_text().strip()
        except OSError:
            raise ServiceError("读不到LLM Proxy的管理凭证文件 proxy-admin-key") from None
        try:
            async with self.session.request(
                    method, self.url + path, headers={"Authorization": f"Bearer {token}"}, json=body,
                    params=params, allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=self.timeout)) as r:
                if r.status == 503 and r.status not in ok:  # 订阅网关的暂停要让人看到原因
                    with contextlib.suppress(ValueError, KeyError, TypeError):
                        raise ServiceError(str(json.loads(await r.read())["paused"]))
                if r.status not in ok:
                    raise ServiceError(f"LLM Proxy返回 {r.status}")
                return r.status, json.loads(await r.read())
        except TimeoutError:
            raise ServiceError("LLM Proxy超时") from None
        except (aiohttp.ClientError, ValueError) as e:
            raise ServiceError(f"连不上LLM Proxy（{type(e).__name__}）") from None

    async def enable(self, task: dict[str, Any], models: Iterable[str], lifetime: float) -> None:
        """保证 key 存在、启用，且上限、型号、寿命是本次的。可以重复执行。"""
        settings = {"key": self.key(task["id"]), "max_budget": task["budget_micros"] / 1_000_000,
                    "models": sorted(set(models)), "duration": f"{int(lifetime)}s",
                    "metadata": {"task_id": task["id"]}}
        # 已存在时创建不改任何设置（有的版本会报错），所以一律再更新一次
        await self._call("POST", "/key/generate", body=settings, ok=(200, 400, 409))
        await self._call("POST", "/key/update", body={**settings, "blocked": False})

    async def set_budget(self, task_id: int, micros: int) -> None:
        """只改上限。型号、寿命和停用状态不动。"""
        await self._call("POST", "/key/update",
                         body={"key": self.key(task_id), "max_budget": micros / 1_000_000})

    async def disable(self, task: dict[str, Any]) -> None:
        """停用但不删除，花费记录还在。"""
        await self._call("POST", "/key/block", body={"key": self.key(task["id"])}, ok=(200, 404))

    async def spent(self, task: dict[str, Any]) -> int | None:
        """已花的钱（百万分之一美元）。还没有 key 时返回 None。"""
        status, body = await self._call("GET", "/key/info", params={"key": self._hash(task["id"])},
                                        ok=(200, 404))
        if status == 404:
            return None
        try:
            return round(float(body["info"]["spend"]) * 1_000_000)
        except (KeyError, TypeError, ValueError, OverflowError):
            raise ServiceError("LLM Proxy返回的花费读不懂") from None

    async def usage(self, max_usage: float | None = None) -> dict[str, Any]:
        """订阅网关的用量刹车状态；给了 max_usage 就按它重新起算。"""
        if max_usage is None:
            return (await self._call("GET", "/usage"))[1]
        return (await self._call("POST", "/usage/reset", body={"max_usage": max_usage}))[1]

    async def check_models(self, models: Iterable[str]) -> None:
        """型号必须存在且有价格；价格缺失时花费记为 0，额度形同虚设。"""
        _, body = await self._call("GET", "/model/info")
        try:
            prices: dict[str, list[bool]] = {}
            for m in body["data"]:
                info = m["model_info"]
                prices.setdefault(m["model_name"], []).append(all(
                    (info.get(f"{side}_cost_per_token") or 0) > 0 for side in ("input", "output")))
        except (KeyError, TypeError):
            raise ServiceError("LLM Proxy返回的型号列表读不懂") from None
        for name in sorted(set(models)):
            if name not in prices:
                raise ServiceError(f"LLM Proxy没有配置型号 {name}")
            if not all(prices[name]):
                raise ServiceError(f"LLM Proxy不知道型号 {name} 的价格，额度会失效")
