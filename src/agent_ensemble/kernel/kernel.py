"""内核操作。每个公开方法是一次事务：检查前置条件、改变状态、记录事件。"""

import hashlib
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import contract as contracts
from .profiles import PROFILES, TIERS, Profile
from .states import RETRYABLE, Actor, Reason, State, check
from .store import Store


class NotFound(LookupError):
    pass


class Conflict(Exception):
    """请求与当前记录不符，例如契约已被修改或 Run 已结束。"""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _positive(name: str, value: Any) -> None:
    if type(value) is not int or not 0 < value < 2**53:
        raise ValueError(f"{name} 必须是正整数")


def _nonempty(name: str, value: Any) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} 不能为空")


def _tier(profile: Profile, name: str, value: Any) -> str:
    if not isinstance(value, str) or value not in profile.tiers:
        raise ValueError(f"{name}必须是以下之一：{'、'.join(profile.tiers)}")
    return value


class Kernel:
    def __init__(self, path: Path | str):
        self.store = Store(path)
        self.inputs = Path(path).parent / "inputs"  # 带入项目的归档
        self.instance: str = self.store.db.execute("SELECT id FROM instance").fetchone()[0]

    # ---- 人的操作 ----

    def create_project(
        self,
        goal: str,
        budget_micros: int,
        profile: str = "coding",
        max_attempts: int = 3,
        timeout_s: int = 3600,
        lead_tier: str | None = None,
        worker_tier: str | None = None,
    ) -> int:
        """新建 project 及其根任务，返回根任务编号。"""
        _nonempty("目标", goal)
        _positive("预算", budget_micros)
        _positive("尝试次数", max_attempts)
        _positive("时长上限", timeout_s)
        if not isinstance(profile, str) or profile not in PROFILES:
            raise ValueError(f"模板必须是以下之一：{'、'.join(PROFILES)}")
        template = PROFILES[profile]
        lead_tier = _tier(template, "主模型档位", template.lead if lead_tier is None else lead_tier)
        worker_tier = _tier(
            template, "干活模型档位", template.worker if worker_tier is None else worker_tier)
        with self.store.write() as db:
            name = goal.strip().splitlines()[0][:80]
            project = db.execute(
                "INSERT INTO projects(name, created_at) VALUES (?, ?)", (name, _now())
            ).lastrowid
            task = db.execute(
                "INSERT INTO tasks(project_id, state, contract, profile, budget_micros,"
                " max_attempts, timeout_s, lead_tier, worker_tier, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (project, State.PROPOSED, _dump(contracts.draft(goal)), profile, budget_micros,
                 max_attempts, timeout_s, lead_tier, worker_tier, _now()),
            ).lastrowid
            self._event(db, task, Actor.HUMAN, "created", {"goal": goal}, to_state=State.PROPOSED)
        return task

    def set_contract(self, task_id: int, contract: dict[str, Any], *,
                     drafted_from: int | None = None, model: str = "") -> int:
        """修改草稿，返回新版本号。批准后契约冻结，不能再改。

        模型起草时给出 drafted_from（起草所依据的版本）和型号：期间被改过就不覆盖。
        """
        contracts.check_shape(contract)
        with self.store.write() as db:
            task = self._task(db, task_id)
            if drafted_from is not None and (task["state"], task["contract_version"]) != (
                    State.PROPOSED, drafted_from):
                raise Conflict("起草期间契约被改过或任务状态变了，这次的结果没有保存。请查看后重新起草")
            if task["state"] != State.PROPOSED:
                raise Conflict("契约已冻结。要修改，请等任务失败后重开时提供新契约")
            if drafted_from is None:
                return self._save_contract(db, task, contract)
            return self._save_contract(db, task, contract, Actor.MODEL, model=model)

    def set_input(self, task_id: int, sha256: str, size: int, files: int, context: list[str]) -> None:
        """记录带入的项目。批准前可以换，批准后冻结。归档要先放到 input_path。"""
        with self.store.write() as db:
            task = self._task(db, task_id)
            if task["state"] != State.PROPOSED:
                raise Conflict(f"任务当前是 {task['state']}，只有 {State.PROPOSED} 的任务能带入项目")
            db.execute("INSERT OR REPLACE INTO inputs VALUES (?, ?, ?, ?, ?)",
                       (task_id, sha256, size, files, _dump(context)))
            self._event(db, task_id, Actor.HUMAN, "input", {"sha256": sha256, "size": size, "files": files})

    def input(self, task_id: int) -> dict[str, Any] | None:
        row = self.store.db.execute("SELECT * FROM inputs WHERE task_id = ?", (task_id,)).fetchone()
        return {**dict(row), "context": json.loads(row["context"])} if row else None

    def input_path(self, task_id: int, sha256: str) -> Path:
        return self.inputs / f"task-{task_id}-{sha256}.tar"

    def input_data(self, task_id: int) -> bytes | None:
        """读出归档并核对。没有带入项目返回 None。"""
        if not (record := self.input(task_id)):
            return None
        try:
            data = self.input_path(task_id, record["sha256"]).read_bytes()
        except OSError:
            raise Conflict(f"读不到任务 {task_id} 带入的项目归档") from None
        if hashlib.sha256(data).hexdigest() != record["sha256"]:
            raise Conflict(f"任务 {task_id} 带入的项目归档与记录不一致")
        return data

    def approvable(self, task_id: int, version: int) -> tuple[dict[str, Any], str]:
        """不改任何东西地检查能否批准，返回契约和模板名。试跑验收项之前用。"""
        task = self._task(self.store.db, task_id)
        contract = self._check_approval(task, version, self.input(task_id))
        if task["state"] != State.PROPOSED:
            raise Conflict(f"任务当前是 {task['state']}，此操作要求 {State.PROPOSED}")
        return contract, task["profile"]

    @staticmethod
    def _check_approval(task: sqlite3.Row, version: int, record: dict | None) -> dict[str, Any]:
        if task["contract_version"] != version:
            raise Conflict(f"契约已更新到第 {task['contract_version']} 版，请重新查看")
        contract = json.loads(task["contract"])
        contracts.check_complete(contract, record is not None)
        return contract

    def approve(self, task_id: int, version: int, probed: str | None = None) -> None:
        """批准指定版本的契约。版本不符说明人看到的不是最新内容。"""
        with self.store.write() as db:
            task = self._task(db, task_id)
            record = self.input(task_id)
            self._check_approval(task, version, record)
            if probed is not None and probed != (record["sha256"] if record else ""):
                raise Conflict("试跑期间带入的项目换过了，请重新批准")
            self._move(db, task, State.READY, Actor.HUMAN, {"contract_version": version},
                       require=State.PROPOSED)

    def answer(self, task_id: int, text: str) -> None:
        _nonempty("答复", text)
        with self.store.write() as db:
            task = self._task(db, task_id)
            self._move(db, task, State.READY, Actor.HUMAN, {"answer": text},
                       require=State.WAITING, run_id=run["id"]
                       if (run := self._open_run(db, task_id)) else None)
            db.execute(
                "UPDATE questions SET answer = ? WHERE task_id = ? AND answer IS NULL",
                (text, task_id),
            )

    def cancel(self, task_id: int) -> None:
        with self.store.write() as db:
            task = self._task(db, task_id)
            self._move(db, task, State.CANCELLED, Actor.HUMAN)
            if run := self._open_run(db, task_id):
                self._end_run(db, run["id"], "cancelled")

    def reopenable(self, task_id: int, **changes: Any) -> str:
        """不改任何东西地检查能否重开，返回模板名。试跑验收项之前用。"""
        task = self._task(self.store.db, task_id)
        self._check_reopen(task, self.input(task_id), **changes)
        return task["profile"]

    @staticmethod
    def _check_reopen(task: sqlite3.Row, record: dict | None, budget_micros: int | None = None,
                      contract: dict[str, Any] | None = None, lead_tier: str | None = None,
                      worker_tier: str | None = None) -> tuple[str, str]:
        if budget_micros is not None:
            _positive("预算", budget_micros)
        elif task["reason"] == Reason.BUDGET_EXHAUSTED:
            raise ValueError("任务因额度用完而失败，重开时必须提供新的预算上限")
        if budget_micros is not None and budget_micros < task["budget_micros"]:
            raise ValueError("新预算不能低于原预算，因为它包含已花掉的部分")
        if contract is not None:
            contracts.check_complete(contract, record is not None)
        template = PROFILES[task["profile"]]
        tiers = (_tier(template, "主模型档位", task["lead_tier"] if lead_tier is None else lead_tier),
                 _tier(template, "干活模型档位", task["worker_tier"] if worker_tier is None else worker_tier))
        if task["state"] != State.FAILED:
            raise Conflict(f"任务当前是 {task['state']}，此操作要求 {State.FAILED}")
        return tiers

    def reopen(
        self,
        task_id: int,
        budget_micros: int | None = None,
        contract: dict[str, Any] | None = None,
        lead_tier: str | None = None,
        worker_tier: str | None = None,
    ) -> None:
        """重开失败的任务，可同时提高预算、修改契约、更换模型档位。尝试次数重新计算。"""
        with self.store.write() as db:
            task = self._task(db, task_id)
            lead_tier, worker_tier = self._check_reopen(
                task, self.input(task_id), budget_micros, contract, lead_tier, worker_tier)
            data = {"budget_micros": budget_micros,
                    "lead_tier": lead_tier, "worker_tier": worker_tier}
            self._move(db, task, State.READY, Actor.HUMAN, data, require=State.FAILED)
            if contract is not None:
                self._save_contract(db, task, contract)
            db.execute(
                "UPDATE tasks SET attempts_used = 0, budget_micros = ?, lead_tier = ?,"
                " worker_tier = ? WHERE id = ?",
                (budget_micros or task["budget_micros"], lead_tier, worker_tier, task_id),
            )

    # ---- 调度器 ----

    def start_run(self, task_id: int) -> int:
        """开始执行，返回 Run 编号。答复提问后沿用原来的 Run，其余情况新开。

        上一个 Run 是被释放的（等得太久或内核重启），新开的这个不多占尝试次数。
        """
        with self.store.write() as db:
            task = self._task(db, task_id)
            run = self._open_run(db, task_id) if task["state"] == State.READY else None
            if run:
                self._move(db, task, State.RUNNING, Actor.SCHEDULER, run_id=run["id"])
                return run["id"]
            check(State(task["state"]), State.RUNNING, Actor.SCHEDULER)
            run_id = db.execute(
                "INSERT INTO runs(task_id, lead_model, worker_model, started_at)"
                " VALUES (?, ?, ?, ?)",
                (task_id, TIERS[task["lead_tier"]], TIERS[task["worker_tier"]], _now()),
            ).lastrowid
            previous = db.execute(
                "SELECT outcome FROM runs WHERE task_id = ? AND id < ? ORDER BY id DESC LIMIT 1",
                (task_id, run_id)).fetchone()
            if previous is None or previous["outcome"] != "released":
                db.execute("UPDATE tasks SET attempts_used = attempts_used + 1 WHERE id = ?",
                           (task_id,))
            self._move(db, task, State.RUNNING, Actor.SCHEDULER, run_id=run_id)
            return run_id

    def fail_run(self, run_id: int, reason: Reason, detail: str = "") -> State:
        """Run 没有做成。可重试且还有次数就回到就绪，否则任务失败。"""
        with self.store.write() as db:
            task, _ = self._active(db, run_id)
            self._end_run(db, run_id, "failed", reason)
            return self._retry_or_fail(db, task, reason, Actor.SCHEDULER, run_id, {"detail": detail})

    def release(self, run_id: int, detail: str = "") -> None:
        """结束 Run 但不改任务状态（任务在等答复或等恢复），之后新开 Run 继续。"""
        with self.store.write() as db:
            task, _ = self._active(db, run_id)
            if task["state"] == State.RUNNING:
                raise Conflict("执行中的 Run 不能释放")
            self._end_run(db, run_id, "released")
            self._event(db, task["id"], Actor.SCHEDULER, "released", {"detail": detail}, run_id)

    # ---- 执行者的请求 ----

    def submit(self, run_id: int, delivery: dict[str, Any]) -> None:
        """申请验收。只会进入待验收，不能宣布完成。"""
        if not isinstance(delivery, dict):
            raise ValueError("交付包必须是一个对象")
        with self.store.write() as db:
            task, _ = self._active(db, run_id)
            self._move(db, task, State.ACCEPTING, Actor.RUN, run_id=run_id)
            self._end_run(db, run_id, "submitted", delivery=delivery)

    def ask(self, run_id: int, question: str) -> int:
        """提问并等待。Run 保持未结束。"""
        _nonempty("问题", question)
        with self.store.write() as db:
            task, _ = self._active(db, run_id)
            question_id = db.execute(
                "INSERT INTO questions(task_id, run_id, question) VALUES (?, ?, ?)",
                (task["id"], run_id, question),
            ).lastrowid
            self._move(db, task, State.WAITING, Actor.RUN, {"question": question}, run_id=run_id)
            return question_id

    def record_spent(self, task_id: int, micros: int) -> None:
        """任务累计花费，只增不减。"""
        with self.store.write() as db:
            db.execute("UPDATE tasks SET spent_micros = ? WHERE id = ? AND spent_micros < ?",
                       (micros, task_id, micros))

    def note(self, run_id: int, kind: str, data: dict[str, Any]) -> None:
        """记一条不改变状态的事件。Run 结束后也能记。"""
        with self.store.write() as db:
            self._event(db, self.run(run_id)["task_id"], Actor.SCHEDULER, kind, data, run_id)

    # ---- 验收 ----

    def record_checks(self, run_id: int, results: dict[str, bool], evidence: Any = None) -> State:
        """验收程序记录程序项结果。有不通过的就算失败；全过且有人工项则等人判定。"""
        _positive("Run 编号", run_id)
        with self.store.write() as db:
            run = db.execute("SELECT task_id FROM runs WHERE id = ?", (run_id,)).fetchone()
            if run is None:
                raise NotFound(f"没有 Run {run_id}")
            task = self._task(db, run["task_id"])
            self._accepting(db, task, run_id)
            if self._checked(db, run_id):
                raise Conflict("这次 Run 的程序项结果已经记录过")
            items = self._items(task, "program", results)
            data = {"results": results, "evidence": evidence, "items": items}
            if not all(results.values()):
                return self._retry_or_fail(
                    db, task, Reason.ACCEPTANCE_FAILED, Actor.VERIFIER, run_id, data)
            if any(i["kind"] == "human" for i in json.loads(task["contract"])["acceptance"]):
                self._event(db, task["id"], Actor.VERIFIER, "checked", data, run_id)
                return State.ACCEPTING
            self._move(db, task, State.DONE, Actor.VERIFIER, data, run_id=run_id)
            return State.DONE

    def review(self, task_id: int, run_id: int, results: dict[str, bool], comment: str = "") -> State:
        """人判定人工项。不通过时意见必填，会进入下一次 Run 的历史记录。"""
        _positive("Run 编号", run_id)
        if not isinstance(comment, str):
            raise ValueError("意见必须是文字")
        comment.encode()
        with self.store.write() as db:
            task = self._task(db, task_id)
            self._accepting(db, task, run_id)
            if not self._checked(db, run_id):
                raise Conflict("程序项还没有验收完")
            items = self._items(task, "human", results)
            passed = all(results.values())
            if not passed:
                _nonempty("意见（判为不通过时必填）", comment)
            data = {"results": results, "items": items, "comment": comment}
            self._event(db, task["id"], Actor.HUMAN, "reviewed", data, run_id)
            if passed:
                self._move(db, task, State.DONE, Actor.VERIFIER, data, run_id=run_id)
                return State.DONE
            return self._retry_or_fail(
                db, task, Reason.ACCEPTANCE_FAILED, Actor.VERIFIER, run_id, data)

    def accepting(self) -> list[dict[str, Any]]:
        """待验收的任务：最近一次 Run，以及程序项是否已经验收完。"""
        rows = self.store.db.execute(
            "SELECT t.id AS task_id, max(r.id) AS run_id FROM tasks t JOIN runs r ON r.task_id = t.id"
            " WHERE t.state = ? GROUP BY t.id ORDER BY t.id", (State.ACCEPTING,)).fetchall()
        return [{**dict(r), "checked": self._checked(self.store.db, r["run_id"])} for r in rows]

    @staticmethod
    def _accepting(db: sqlite3.Connection, task: sqlite3.Row, run_id: int) -> None:
        if task["state"] != State.ACCEPTING:
            raise Conflict("任务不在待验收状态")
        last = db.execute("SELECT id, outcome FROM runs WHERE task_id = ? ORDER BY id DESC LIMIT 1",
                          (task["id"],)).fetchone()
        if last is None or last["id"] != run_id or last["outcome"] != "submitted":
            raise Conflict("结果不是针对当前这次 Run 的")

    @staticmethod
    def _checked(db: sqlite3.Connection, run_id: int) -> bool:
        return db.execute("SELECT 1 FROM events WHERE run_id = ? AND kind = 'checked'",
                          (run_id,)).fetchone() is not None

    @staticmethod
    def _items(task: sqlite3.Row, kind: str, results: Any) -> dict[str, str]:
        """结果必须与这一类验收项一一对应。返回 {id: 描述}。"""
        items = {i["id"]: ("（回归）" if i.get("regression") else "") + i["description"]
                 for i in json.loads(task["contract"])["acceptance"] if i["kind"] == kind}
        if not isinstance(results, dict) or set(results) != set(items) \
                or not all(type(v) is bool for v in results.values()):
            label = "程序项" if kind == "program" else "人工项"
            raise ValueError(f"结果必须与契约的{label}一一对应，值为 true 或 false")
        return items

    # ---- 查询 ----

    def tasks(self) -> list[dict[str, Any]]:
        rows = self.store.db.execute("SELECT * FROM tasks ORDER BY id").fetchall()
        return [self._view(r) for r in rows]

    def task(self, task_id: int) -> dict[str, Any]:
        db = self.store.db
        view = self._view(self._task(db, task_id))
        view["input"] = self.input(task_id)

        def rows(table: str) -> list[dict[str, Any]]:
            found = db.execute(f"SELECT * FROM {table} WHERE task_id = ? ORDER BY id", (task_id,))
            return [dict(r) for r in found]

        view["runs"] = rows("runs")
        view["questions"] = rows("questions")
        view["events"] = [{**e, "data": json.loads(e["data"])} for e in rows("events")]
        for run in view["runs"]:
            run["delivery"] = json.loads(run["delivery"]) if run["delivery"] else None
        return view

    def run(self, run_id: int) -> dict[str, Any]:
        """一个 Run，附带任务当前的状态。"""
        row = self.store.db.execute(
            "SELECT r.*, t.state AS task_state FROM runs r JOIN tasks t ON t.id = r.task_id"
            " WHERE r.id = ?", (run_id,)).fetchone()
        if row is None:
            raise NotFound(f"没有 Run {run_id}")
        return dict(row)

    def open_runs(self) -> list[dict[str, Any]]:
        rows = self.store.db.execute("SELECT id FROM runs WHERE ended_at IS NULL ORDER BY id")
        return [self.run(r["id"]) for r in rows.fetchall()]

    # ---- 内部 ----

    @staticmethod
    def _view(row: sqlite3.Row) -> dict[str, Any]:
        return {**dict(row), "contract": json.loads(row["contract"])}

    @staticmethod
    def _task(db: sqlite3.Connection, task_id: int) -> sqlite3.Row:
        row = db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise NotFound(f"没有任务 {task_id}")
        return row

    @staticmethod
    def _open_run(db: sqlite3.Connection, task_id: int) -> sqlite3.Row | None:
        return db.execute(
            "SELECT * FROM runs WHERE task_id = ? AND ended_at IS NULL", (task_id,)
        ).fetchone()

    def _active(self, db: sqlite3.Connection, run_id: int) -> tuple[sqlite3.Row, sqlite3.Row]:
        """已结束的 Run 不能再提任何请求，防止没退出干净的旧执行者干扰新 Run。"""
        run = db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if run is None:
            raise NotFound(f"没有 Run {run_id}")
        if run["ended_at"] is not None:
            raise Conflict(f"Run {run_id} 已结束")
        return self._task(db, run["task_id"]), run

    @staticmethod
    def _save_contract(db: sqlite3.Connection, task: sqlite3.Row, contract: dict[str, Any],
                       actor: Actor = Actor.HUMAN, **extra: str) -> int:
        version = task["contract_version"] + 1
        db.execute("UPDATE tasks SET contract = ?, contract_version = ? WHERE id = ?",
                   (_dump(contract), version, task["id"]))
        Kernel._event(db, task["id"], actor, "contract",
                      data={"version": version, "contract": contract, **extra})
        return version

    @staticmethod
    def _end_run(db: sqlite3.Connection, run_id: int, outcome: str, reason: Reason | None = None,
                 delivery: dict[str, Any] | None = None) -> None:
        db.execute(
            "UPDATE runs SET outcome = ?, reason = ?, delivery = ?, ended_at = ? WHERE id = ?",
            (outcome, reason, None if delivery is None else _dump(delivery), _now(), run_id))

    def _retry_or_fail(self, db: sqlite3.Connection, task: sqlite3.Row, reason: Reason,
                       actor: Actor, run_id: int, data: dict[str, Any]) -> State:
        retry = reason in RETRYABLE and task["attempts_used"] < task["max_attempts"]
        target = State.READY if retry else State.FAILED
        self._move(db, task, target, actor, {"reason": reason, **data}, run_id=run_id,
                   reason=None if retry else reason)
        return target

    def _move(self, db: sqlite3.Connection, task: sqlite3.Row, target: State, actor: Actor,
              data: dict[str, Any] | None = None, *, require: State | None = None,
              run_id: int | None = None, reason: Reason | None = None) -> None:
        """唯一改变任务状态的地方。"""
        current = State(task["state"])
        if require is not None and current is not require:
            raise Conflict(f"任务当前是 {current}，此操作要求 {require}")
        check(current, target, actor)
        db.execute("UPDATE tasks SET state = ?, reason = ? WHERE id = ?",
                   (target, reason, task["id"]))
        self._event(db, task["id"], actor, "state", data, run_id, current, target)

    @staticmethod
    def _event(db: sqlite3.Connection, task_id: int, actor: Actor, kind: str,
               data: dict[str, Any] | None = None, run_id: int | None = None,
               from_state: State | None = None, to_state: State | None = None) -> None:
        db.execute(
            "INSERT INTO events(task_id, run_id, at, actor, kind, from_state, to_state, data)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (task_id, run_id, _now(), actor, kind, from_state, to_state, _dump(data or {})))
