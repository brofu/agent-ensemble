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
    tools: str  # 沙箱里有什么，告诉起草和执行的模型
    image: str = "ens-coding:dev"
    purpose: str = ""  # 告诉前台什么任务选它
    resources: Resources = Resources(cpus=2, memory_mb=2048, disk_mb=2048, pids=512)
    max_output_tokens: int = 16000
    judge: str = "strong"  # 评判 model 项的模型档位


PACKAGES = ("pypi.org", "files.pythonhosted.org", "registry.npmjs.org")
CODING = "Python 3.13、pytest、Node 24、npm、git 和编译工具链"
WEB = """Node 26、npm、git 和全局安装的 Playwright 1.66.1（含 Chromium 和 WebKit），没有 Python。\
浏览器脚本写成 .cjs，用 require('playwright') 引入（ES 模块里用 import 找不到它）；\
页面用脚本自己起的 http 服务提供；检查触屏网页时两种浏览器都跑，WebKit 接近 iPad 的浏览器"""
# research 的白名单以后再定，暂时断网
PROFILES = {
    name: Profile(name, tuple(TIERS), lead="strong", worker="standard", egress=egress, tools=tools, image=image,
                  purpose=purpose)
    for name, egress, tools, image, purpose in (
        ("coding", PACKAGES, CODING, "ens-coding:dev", "写程序、脚本，修改代码"),
        ("web", PACKAGES, WEB, "ens-web:dev", "网页和浏览器里运行的应用、小游戏"),
        ("research", (), CODING, "ens-coding:dev", "整理和分析、写报告（目前不能联网）"),
        ("front", (), "没有沙箱，只和人对话、派生子任务", "", ""))  # image 为空表示没有沙箱
}
FRONT = "front"  # 只用于 create_chat 建的根任务，不能手选
