"""任务契约：做什么，以及怎样算完成。"""

from typing import Any

LISTS = ("non_goals", "constraints", "assumptions")
KINDS = ("program", "human")


class InvalidContract(ValueError):
    pass


def draft(goal: str) -> dict[str, Any]:
    return {"goal": goal, "non_goals": [], "constraints": [], "assumptions": [], "acceptance": []}


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def check_shape(c: Any) -> None:
    """格式检查，保存草稿时执行。允许验收项为空。"""
    if not isinstance(c, dict):
        raise InvalidContract("契约必须是一个 JSON 对象")
    if unknown := set(c) - {"goal", "acceptance", *LISTS}:
        raise InvalidContract(f"未知字段：{', '.join(sorted(unknown))}")
    if not _text(c.get("goal")):
        raise InvalidContract("goal 不能为空")
    for name in LISTS:
        if not isinstance(c.get(name, []), list) or not all(map(_text, c.get(name, []))):
            raise InvalidContract(f"{name} 必须是非空文字的列表")
    items = c.get("acceptance", [])
    if not isinstance(items, list):
        raise InvalidContract("acceptance 必须是列表")
    seen: set[str] = set()
    for i, item in enumerate(items, 1):
        if not isinstance(item, dict):
            raise InvalidContract(f"第 {i} 个验收项必须是对象")
        kind = item.get("kind")
        if kind not in KINDS:
            raise InvalidContract(f"第 {i} 个验收项的 kind 必须是 program 或 human")
        required = {"id", "kind", "description"} | ({"command"} if kind == "program" else set())
        if set(item) != required or not all(_text(item[k]) for k in required):
            raise InvalidContract(f"第 {i} 个验收项必须且只能包含：{', '.join(sorted(required))}")
        if item["id"] in seen:
            raise InvalidContract(f"验收项 id 重复：{item['id']}")
        seen.add(item["id"])


def check_complete(c: dict[str, Any]) -> None:
    """批准前的检查：没有验收项就无法判定完成。"""
    check_shape(c)
    if not c.get("acceptance"):
        raise InvalidContract("至少需要一个验收项")
