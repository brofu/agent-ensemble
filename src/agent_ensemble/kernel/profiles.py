"""环境模板与模型档位。由人维护，模型只能选择，不能修改。"""

from dataclasses import dataclass

from ..sandbox.provider import Resources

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
    egress: tuple[str, ...]  # 沙箱可访问的域名
    image: str = "ens-coding:dev"
    resources: Resources = Resources(cpus=2, memory_mb=2048, disk_mb=2048, pids=512)
    max_output_tokens: int = 16000


PACKAGES = ("pypi.org", "files.pythonhosted.org", "registry.npmjs.org")
# research 的白名单以后再定，暂时断网
PROFILES = {
    name: Profile(name, tuple(TIERS), lead="strong", worker="standard", egress=egress)
    for name, egress in (("coding", PACKAGES), ("research", ()))
}
