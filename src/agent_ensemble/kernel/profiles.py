"""环境模板与模型档位。由人维护，模型只能选择，不能修改。"""

from dataclasses import dataclass

TIERS = {
    "strong": "claude-opus-5-6",
    "standard": "claude-sonnet-5-6",
    "light": "claude-haiku-5-5",
}


@dataclass(frozen=True)
class Profile:
    name: str
    tiers: tuple[str, ...]  # 允许的档位
    lead: str  # 默认主模型档位
    worker: str  # 默认干活模型档位


PROFILES = {
    name: Profile(name, tuple(TIERS), lead="strong", worker="standard")
    for name in ("coding", "research")
}
