"""仪表盘的只读汇总：几条批量查询取回整页，不带契约全文和事件全文。"""

import json
from datetime import UTC, datetime
from typing import Any

from .kernel import Kernel
from .profiles import FRONT, TIERS
from .states import State

GOAL = 120  # 目标只带第一行的这么多字
ENDED = (State.DONE, State.CANCELLED, State.FAILED)


def _seconds(start: str, end: str) -> float:
    return (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()


def _stage(task: dict, items: list[dict], events: list[dict]) -> int:
    """当前（或停下时）在哪一步：0 起草、1 待批准、2 执行、3 验收、4 人工判定、5 完成。"""
    state = task["state"]
    if state == State.DONE:
        return 5
    if state in (State.FAILED, State.CANCELLED):  # 看是从哪个状态停下的
        last = next(e for e in reversed(events) if e["to_state"] == state)
        if last["from_state"] == State.FAILED:  # 失败后又取消的，看失败时
            last = next(e for e in reversed(events) if e["to_state"] == State.FAILED)
        if last["from_state"] == State.PROPOSED:
            return 1 if items else 0
        if last["from_state"] != State.ACCEPTING:
            return 2
        state = State.ACCEPTING
    if state == State.PROPOSED:
        return 1 if items else 0
    if state == State.ACCEPTING:
        run = max((e["run_id"] for e in events if e["run_id"]), default=None)
        return 4 if any(e["run_id"] == run and e["kind"] in ("checked", "reviewed") for e in events) else 3
    return 2


def rows(kernel: Kernel, tenant: str, root: int | None = None) -> list[dict[str, Any]]:
    """一个 project（root 是它的根任务）或该租户的全部任务，一行一个。"""
    db = kernel.store.db
    where = ("FROM tasks t JOIN projects p ON p.id = t.project_id"
             " WHERE p.tenant_id = ? AND (? IS NULL OR t.id = ? OR t.parent_id = ?)")
    args = (tenant, root, root, root)
    tasks = db.execute(f"SELECT t.*, p.name AS project {where} ORDER BY t.id", args).fetchall()
    ids = f"SELECT t.id {where}"
    events: dict[int, list[dict]] = {}
    for e in db.execute(
            "SELECT task_id, run_id, at, kind, from_state, to_state,"  # 只取程序项的逐项结果，不取输出
            " CASE WHEN json_type(data, '$.evidence') IS NOT NULL THEN json_extract(data, '$.results') END AS results"
            f" FROM events WHERE task_id IN ({ids}) ORDER BY id", args):
        events.setdefault(e["task_id"], []).append(dict(e))
    runs: dict[int, list[dict]] = {}
    for r in db.execute("SELECT task_id, lead_model, worker_model, started_at, ended_at FROM runs"
                        f" WHERE task_id IN ({ids}) ORDER BY id", args):
        runs.setdefault(r["task_id"], []).append(dict(r))
    said = dict(db.execute(f"SELECT conversation, max(at) FROM messages WHERE conversation IN ({ids})"
                           " GROUP BY conversation",
                           args).fetchall())
    needs: dict[int, list[dict]] = {}
    for d in db.execute("SELECT d.task_id, d.needs, d.alias, t.state FROM deps d JOIN tasks t ON t.id = d.needs"
                        f" WHERE d.task_id IN ({ids}) ORDER BY d.task_id, d.needs", args):
        needs.setdefault(d["task_id"], []).append({"task_id": d["needs"], "alias": d["alias"], "state": d["state"]})
    now = datetime.now(UTC).isoformat(timespec="milliseconds")
    found = []
    for row in tasks:
        task = dict(row)
        contract = json.loads(task["contract"])
        history, ran = events.get(task["id"], []), runs.get(task["id"], [])
        items = contract.get("acceptance", [])
        program = sum(i["kind"] == "program" for i in items)
        results = next((json.loads(e["results"]) for e in reversed(history) if e["results"]), None)
        executed, since = 0.0, None
        for e in history:
            if e["to_state"] == State.RUNNING:
                since = e["at"]
            elif e["from_state"] == State.RUNNING and since:
                executed, since = executed + _seconds(since, e["at"]), None
        if since:
            executed += _seconds(since, now)
        started = ran[0]["started_at"] if ran else None
        elapsed = None
        if started:  # 结束了的算到最后一次状态变化，没结束的算到现在
            end = next((e["at"] for e in reversed(history) if e["to_state"]), now) if task["state"] in ENDED else now
            elapsed = _seconds(started, end)
        front = task["profile"] == FRONT
        models = ran[-1] if ran else {"lead_model": TIERS[task["lead_tier"]], "worker_model": TIERS[task["worker_tier"]]}
        found.append({
            **{k: task[k] for k in ("id", "parent_id", "project", "profile", "state", "reason", "budget_micros",
                                    "spent_micros", "attempts_used", "max_attempts", "created_at")},
            "root_id": task["parent_id"] or task["id"],
            "needs": needs.get(task["id"], []),
            "goal": contract["goal"].strip().split("\n")[0][:GOAL],
            "lead_model": models["lead_model"], "worker_model": None if front else models["worker_model"],
            "stage": None if front else _stage(task, items, history),
            "checks": None if front or not program else {
                "passed": None if results is None else sum(results.values()), "total": program},
            "executed_s": round(executed, 1), "elapsed_s": None if elapsed is None else round(elapsed, 1),
            "started_at": started,
            "activity_at": max([task["created_at"], said.get(task["id"]) or "",
                                *(e["at"] for e in history[-1:])]),
        })
    return found


def totals(kernel: Kernel, found: list[dict[str, Any]]) -> dict[str, int]:
    """总预算只算根任务（子任务的预算从里面划出）；前台 project 的剩余还要扣掉子任务占用。"""
    roots = [r for r in found if r["parent_id"] is None]
    return {
        "budget_micros": sum(r["budget_micros"] for r in roots),
        "spent_micros": sum(r["spent_micros"] for r in found),
        "remaining_micros": sum(max(0, r["budget_micros"] - r["spent_micros"]
                                    - (kernel.committed(r["id"]) if r["profile"] == FRONT else 0)) for r in roots),
    }
