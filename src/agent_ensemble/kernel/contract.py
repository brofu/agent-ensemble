"""任务契约：做什么，以及怎样算完成。"""

import posixpath
from typing import Any

LISTS = ("non_goals", "constraints", "assumptions")
KINDS = ("program", "model", "human")
MAX_CHECK_FILES = 100
MAX_CHECK_BYTES = 1 << 20
MAX_COMMAND = 32 * 1024
MAX_RULES = 8000
# 每类验收项在 id、kind、description 之外必须有的字段
EXTRA = {"program": {"command"}, "model": {"rules"}, "human": set()}


class InvalidContract(ValueError):
    pass


def draft(goal: str) -> dict[str, Any]:
    return {"goal": goal, "non_goals": [], "constraints": [], "assumptions": [], "acceptance": [],
            "check_files": {}}


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def judged(c: dict[str, Any]) -> list[dict[str, Any]]:
    """要人判的验收项。model 项由模型先给意见（见 judge.py），仍由人拍板。"""
    return [i for i in c.get("acceptance", []) if i["kind"] != "program"]


def check_shape(c: Any) -> None:
    """格式检查，保存草稿时执行。允许验收项为空。"""
    if not isinstance(c, dict):
        raise InvalidContract("契约必须是一个 JSON 对象")
    if unknown := set(c) - {"goal", "acceptance", "check_files", "check_network", *LISTS}:
        raise InvalidContract(f"未知字段：{', '.join(sorted(unknown))}")
    if not _text(c.get("goal")):
        raise InvalidContract("goal 不能为空")
    for name in LISTS:
        if not isinstance(c.get(name, []), list) or not all(map(_text, c.get(name, []))):
            raise InvalidContract(f"{name} 必须是非空文字的列表")
    _check_files(c.get("check_files", {}))
    if not isinstance(c.get("check_network", False), bool):  # 省略即 false：检查时断网
        raise InvalidContract("check_network 必须是 true 或 false")
    items = c.get("acceptance", [])
    if not isinstance(items, list):
        raise InvalidContract("acceptance 必须是列表")
    seen: set[str] = set()
    for i, item in enumerate(items, 1):
        if not isinstance(item, dict):
            raise InvalidContract(f"第 {i} 个验收项必须是对象")
        kind = item.get("kind")
        if kind not in KINDS:
            raise InvalidContract(f"第 {i} 个验收项的 kind 必须是 program、model 或 human")
        required = {"id", "kind", "description"} | EXTRA[kind]
        optional = {"regression"} if kind == "program" else set()
        if not isinstance(item.get("regression", False), bool):
            raise InvalidContract(f"第 {i} 个验收项的 regression 必须是 true 或 false")
        if not required <= set(item) <= required | optional or not all(_text(item[k]) for k in required):
            raise InvalidContract(f"第 {i} 个验收项必须且只能包含：{', '.join(sorted(required))}")
        command = item.get("command", "")
        if "\0" in command or len(command.encode("utf-8", "replace")) > MAX_COMMAND:
            raise InvalidContract(f"第 {i} 个验收项的命令含空字符或超过 32 KiB，长脚本请放进 check_files")
        if len(item.get("rules", "")) > MAX_RULES:
            raise InvalidContract(f"第 {i} 个验收项的 rules 不能超过 {MAX_RULES} 字符")
        if item["id"] in seen:
            raise InvalidContract(f"验收项 id 重复：{item['id']}")
        seen.add(item["id"])


def _check_files(files: Any) -> None:
    """{相对 /workspace 的路径: 文本内容}。"""
    if not isinstance(files, dict) or not all(isinstance(v, str) for v in files.values()):
        raise InvalidContract("check_files 必须是 {路径: 文本内容}")
    if len(files) > MAX_CHECK_FILES:
        raise InvalidContract(f"check_files 最多 {MAX_CHECK_FILES} 个")
    total = 0
    for path, text in files.items():
        # printable 同时排除了换行、空字符和无法编码的字符
        if (not path or not path.isprintable() or len(path.encode()) > 500 or path != posixpath.normpath(path)
                or path.startswith("/") or path == "." or ".." in path.split("/")
                or any(len(part.encode()) > 255 for part in path.split("/"))):
            raise InvalidContract(f"check_files 的路径不合法，须是规范的相对路径：{path!r}")
        parts = path.split("/")
        if any("/".join(parts[:i]) in files for i in range(1, len(parts))):
            raise InvalidContract(f"check_files 的路径不能互为父子：{path}")
        try:
            total += len(text.encode())
        except UnicodeError:
            raise InvalidContract(f"check_files 的内容含无法编码的字符：{path}") from None
    if total > MAX_CHECK_BYTES:
        raise InvalidContract("check_files 合计不能超过 1 MiB")


def check_inputs(c: dict[str, Any]) -> None:
    """有前置任务时 inputs/ 下放前置成果，检查文件不能放在那里。"""
    if bad := [p for p in c.get("check_files", {}) if p.split("/")[0] == "inputs"]:
        raise InvalidContract(f"inputs/ 下是前置任务的成果，check_files 不能放在那里：{bad[0]}")


def check_complete(c: dict[str, Any], has_input: bool = False) -> None:
    """批准前的检查：没有验收项就无法判定完成。"""
    check_shape(c)
    if not c.get("acceptance"):
        raise InvalidContract("至少需要一个验收项")
    if any(i.get("regression") for i in c["acceptance"]):
        if not has_input:
            raise InvalidContract("只有带入已有项目的任务才能用 regression")
        if all(i.get("regression") for i in c["acceptance"]):
            raise InvalidContract("至少需要一个不带 regression 的验收项，否则什么都不做也算完成")
