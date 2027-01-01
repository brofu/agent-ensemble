"""token 用量的统一口径和取数接口。现在不采集。

以后接 LiteLLM 或订阅网关时只新增 UsageSource 的实现，仪表盘接口和网页不用改。
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class ModelUsage:
    requests: int
    input: int  # 不含缓存
    cache_read: int
    cache_write: int
    output: int


class UsageSource(Protocol):
    async def usage(self, task_ids: Sequence[int]) -> dict[int, dict[str, ModelUsage] | None]:
        """按任务批量取：任务 -> {型号: 用量}，没有数据为 None。"""


class NoUsage:
    async def usage(self, task_ids: Sequence[int]) -> dict[int, dict[str, ModelUsage] | None]:
        return dict.fromkeys(task_ids)
