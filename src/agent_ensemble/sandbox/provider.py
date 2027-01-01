"""沙箱接口（设计 10.3）。具体实现见 docker.py。"""

from __future__ import annotations

import math
import posixpath
import re
from dataclasses import dataclass
from datetime import timedelta
from enum import IntEnum
from typing import Protocol

from .egress import valid_pattern

RUN_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}")
WORKSPACE = "/workspace"


class SandboxError(Exception):
    """消息会原样返回给调用方，不要放底层报错。"""


class PlatformError(SandboxError):
    pass


class Unsupported(SandboxError):
    pass


class ImageNotFound(Unsupported):
    pass


class SandboxNotFound(SandboxError):
    pass


class ResourceExceeded(SandboxError):
    pass


class Isolation(IntEnum):
    CONTAINER = 1
    GVISOR = 2
    VM = 3


@dataclass(frozen=True)
class Capabilities:
    isolation: Isolation
    suspend: bool
    egress: bool


@dataclass(frozen=True)
class Resources:
    cpus: float
    memory_mb: int
    disk_mb: int
    pids: int

    def __post_init__(self) -> None:
        for name in ("cpus", "memory_mb", "disk_mb", "pids"):
            value = getattr(self, name)
            kinds = (int, float) if name == "cpus" else int
            if isinstance(value, bool) or not isinstance(value, kinds) or not 0 < value <= 10**9:
                raise ValueError(f"{name} 必须是大于 0 的{'数' if name == 'cpus' else '整数'}")
        if not math.isfinite(self.cpus) or self.cpus < 0.01:
            raise ValueError("cpus 至少为 0.01")


def valid_image(image: object) -> bool:
    return isinstance(image, str) and bool(image) and not image.startswith("-") and image.isprintable() \
        and " " not in image


@dataclass(frozen=True)
class SandboxSpec:
    run_id: str
    image: str
    resources: Resources
    egress: tuple[str, ...] = ()
    min_isolation: Isolation = Isolation.CONTAINER
    max_lifetime: timedelta = timedelta(hours=1)

    def __post_init__(self) -> None:
        if not isinstance(self.run_id, str) or not RUN_ID.fullmatch(self.run_id):
            raise ValueError("run_id 不合法")
        if not valid_image(self.image):
            raise ValueError("image 不合法")
        if not isinstance(self.resources, Resources):
            raise ValueError("resources 不合法")
        if not isinstance(self.egress, (tuple, list)) or len(self.egress) > 100 \
                or not all(isinstance(p, str) and valid_pattern(p) for p in self.egress):
            raise ValueError("egress 只能是小写域名或 *.域名")
        object.__setattr__(self, "egress", tuple(self.egress))
        if not isinstance(self.min_isolation, Isolation):
            raise ValueError("min_isolation 不合法")
        if not isinstance(self.max_lifetime, timedelta) \
                or not timedelta() < self.max_lifetime <= timedelta(days=365):
            raise ValueError("max_lifetime 必须大于 0 且不超过一年")


@dataclass(frozen=True)
class ExecResult:
    exit_code: int | None
    stdout: bytes
    stderr: bytes
    truncated: bool
    timed_out: bool
    duration_s: float


@dataclass(frozen=True)
class Archive:
    data: bytes
    skipped: list[str]
    is_dir: bool = False  # 取的是目录（归档内容是目录里面的东西）


@dataclass(frozen=True)
class SandboxInfo:
    id: str
    run_id: str
    status: str  # running / suspended / exited / broken / creating
    expires_at: float  # UTC 时间戳


def workspace_path(path: str) -> str:
    """规范化并检查路径，只接受 /workspace 或其下。"""
    if not isinstance(path, str) or "\0" in path or ".." in path.split("/") or len(path) > 4000:
        raise ValueError("路径不合法")
    path.encode()  # 拒绝无法编码的字符
    clean = posixpath.normpath(path)
    if clean != WORKSPACE and not clean.startswith(WORKSPACE + "/"):
        raise ValueError("路径必须在 /workspace 之下")
    return clean


class SandboxProvider(Protocol):
    def capabilities(self) -> Capabilities: ...
    async def pin(self, image: str) -> str: ...  # 返回不会再变的引用，可以当 SandboxSpec 的 image
    async def create(self, spec: SandboxSpec) -> str: ...
    async def exec(self, id: str, cmd: list[str], env: dict[str, str], timeout: float) -> ExecResult: ...
    async def put(self, id: str, path: str, archive: bytes) -> None: ...
    async def get(self, id: str, path: str, max_bytes: int) -> Archive: ...
    async def suspend(self, id: str) -> None: ...
    async def resume(self, id: str) -> None: ...
    async def destroy(self, id: str) -> None: ...
    async def list(self) -> list[SandboxInfo]: ...
