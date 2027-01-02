"""内核操作。每个公开方法是一次事务：检查前置条件、改变状态、记录事件。"""

import hashlib
import json
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import board
from . import contract as contracts
from .profiles import FRONT, PROFILES, TIERS, Profile
from .states import FRONT_ONLY, RETRYABLE, Actor, IllegalTransition, Reason, State, check
from .store import Store


MAX_MESSAGE = 20000  # 一条消息、目标或意见的字符数上限
MAX_NOTICE = 2000  # 通知里带的模型文字截到这么长
MAX_PROPOSED = 10  # 同时等批准的子任务，也是一份计划的任务数上限
KEY = re.compile(r"[a-z0-9][a-z0-9-]{0,30}")  # 计划里任务的代号，也是 inputs/ 下的目录名
FRONT_ANSWER_WAIT = 180  # 子任务的提问归前台处理这么久（秒）
ENDED = (State.DONE, State.CANCELLED, State.FAILED)  # 不再占预算余额的状态
ANSWERERS = {"human": "人", "front": "前台代人"}
NOTICES = {
    "drafted": "子任务 {} 的契约起草好了，等人批准",
    "draft_failed": "子任务 {} 的契约没有起草成",
    "review": "子任务 {} 的程序项通过了，等人判定",
    "judged": "子任务 {} 的模型意见出来了（仅供参考），等人判定",
    "done": "子任务 {} 完成了",
    "failed": "子任务 {} 失败了",
    "cancelled": "子任务 {} 已取消",
}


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


def _text(name: str, value: Any) -> None:
    _nonempty(name, value)
    if len(value) > MAX_MESSAGE:
        raise ValueError(f"{name} 不能超过 {MAX_MESSAGE} 字符")
    value.encode()


def _clip(text: str) -> str:
    return text if len(text) <= MAX_NOTICE else text[:MAX_NOTICE] + "……（已截断）"


def _is_front(task: sqlite3.Row) -> bool:
    return task["profile"] == FRONT


def _not_front(task: sqlite3.Row, what: str) -> None:
    if _is_front(task):
        raise Conflict(f"前台任务不能{what}")


def _need_front(task: sqlite3.Row) -> None:
    if not _is_front(task):
        raise Conflict("只有前台任务能做这个操作")


def _ids(ids: list[int]) -> str:
    return "、".join(map(str, ids))


def _tier(profile: Profile, name: str, value: Any) -> str:
    if not isinstance(value, str) or value not in profile.tiers:
        raise ValueError(f"{name}必须是以下之一：{'、'.join(profile.tiers)}")
    return value


class Kernel:
    def __init__(self, path: Path | str):
        self.store = Store(path)
        self.inputs = Path(path).parent / "inputs"  # 带入项目的归档
        self.instance: str = self.store.db.execute("SELECT id FROM instance").fetchone()[0]
        self.front_answer_wait: float = FRONT_ANSWER_WAIT  # 调度器按配置改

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
        tenant: str = "local",
    ) -> int:
        """新建 project 及其根任务，返回根任务编号。"""
        _nonempty("目标", goal)
        _positive("预算", budget_micros)
        _positive("尝试次数", max_attempts)
        _positive("时长上限", timeout_s)
        _nonempty("租户", tenant)
        template = self._template(profile)
        lead_tier = _tier(template, "主模型档位", template.lead if lead_tier is None else lead_tier)
        worker_tier = _tier(
            template, "干活模型档位", template.worker if worker_tier is None else worker_tier)
        with self.store.write() as db:
            name = goal.strip().splitlines()[0][:80]
            project = self._project(db, name, tenant)
            task = db.execute(
                "INSERT INTO tasks(project_id, state, contract, profile, budget_micros,"
                " max_attempts, timeout_s, lead_tier, worker_tier, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (project, State.PROPOSED, _dump(contracts.draft(goal)), profile, budget_micros,
                 max_attempts, timeout_s, lead_tier, worker_tier, _now()),
            ).lastrowid
            self._event(db, task, Actor.HUMAN, "created", {"goal": goal}, to_state=State.PROPOSED)
        return task

    def create_chat(self, name: str, budget_micros: int, tenant: str = "local",
                    lead_tier: str | None = None, worker_tier: str | None = None) -> int:
        """新建一个和前台对话的 project，返回根任务编号。不需要批准，直接等人发消息。"""
        _text("名称", name)
        _positive("预算", budget_micros)
        _nonempty("租户", tenant)
        template = PROFILES[FRONT]
        lead_tier = _tier(template, "主模型档位", template.lead if lead_tier is None else lead_tier)
        worker_tier = _tier(
            template, "干活模型档位", template.worker if worker_tier is None else worker_tier)
        contract = {**contracts.draft(name), "acceptance": [
            {"id": "close", "kind": "human", "description": "人宣布结束"}]}
        contracts.check_shape(contract)
        with self.store.write() as db:
            project = self._project(db, name.strip().splitlines()[0][:80], tenant)
            task = db.execute(
                "INSERT INTO tasks(project_id, state, contract, profile, budget_micros,"
                " max_attempts, timeout_s, lead_tier, worker_tier, created_at)"
                " VALUES (?, ?, ?, ?, ?, 3, 600, ?, ?, ?)",
                (project, State.WAITING, _dump(contract), FRONT, budget_micros, lead_tier, worker_tier,
                 _now()),
            ).lastrowid
            self._event(db, task, Actor.HUMAN, "created", {"goal": name}, to_state=State.WAITING)
        return task

    def set_contract(self, task_id: int, contract: dict[str, Any], *,
                     drafted_from: int | None = None, model: str = "", request: int = 0,
                     questions: list[str] | None = None) -> int:
        """修改草稿，返回新版本号。批准后契约冻结，不能再改。

        模型起草时给出 drafted_from（起草所依据的版本）和型号：期间被改过就不覆盖。
        request 是这次起草回应的重新起草请求；给了 questions 就同时通知上级“起草好了”。
        """
        contracts.check_shape(contract)
        with self.store.write() as db:
            task = self._task(db, task_id)
            _not_front(task, "改契约")
            if drafted_from is not None and (task["state"], task["contract_version"]) != (
                    State.PROPOSED, drafted_from):
                raise Conflict("起草期间契约被改过或任务状态变了，这次的结果没有保存。请查看后重新起草")
            if task["state"] != State.PROPOSED:
                raise Conflict("契约已冻结。要修改，请等任务失败后重开时提供新契约")
            if self._needs(db, task_id):
                contracts.check_inputs(contract)
            if drafted_from is None:
                return self._save_contract(db, task, contract)
            extra = {"request": request} if request else {}
            version = self._save_contract(db, task, contract, Actor.MODEL, model=model, **extra)
            if questions is not None:
                # 同批还有没起草过的就先不叫醒前台，都好了让它一次讲清
                more = db.execute("SELECT 1 FROM tasks t WHERE parent_id = ? AND state = ? AND id != ? AND NOT EXISTS"
                                  " (SELECT 1 FROM events WHERE task_id = t.id AND kind IN ('contract', 'draft_failed'))",
                                  (task["parent_id"], State.PROPOSED, task_id)).fetchone()
                self._notify(db, task, "drafted", {"questions": [_clip(q) for q in questions]}, wake=not more)
            return version

    def assign(self, task_id: int, version: int, items: dict[str, Any]) -> None:
        """人在批准前改某几项由谁判。要么全部改成、产生一个新版本，要么什么都不改。

        items 是 {验收项 id: {"kind": "human"} 或 {"kind": "model", "rules": 规则}}。
        """
        _positive("version", version)
        if not isinstance(items, dict) or not items:
            raise ValueError('items 必须是 {验收项 id: {"kind": ...}}，至少改一项')
        with self.store.write() as db:
            task = self._task(db, task_id)
            _not_front(task, "改验收项")
            if task["state"] != State.PROPOSED:
                raise Conflict(f"任务当前是 {task['state']}，只有 {State.PROPOSED} 的任务能改由谁判")
            if task["contract_version"] != version:
                raise Conflict(f"契约已更新到第 {task['contract_version']} 版，请重新查看")
            contract = json.loads(task["contract"])
            found = {i["id"]: i for i in contract["acceptance"]}
            changes = {}
            for id, wanted in items.items():
                if id not in found:
                    raise ValueError(f"没有验收项 {id}，请按当前版本里的验收项 id 修改")
                kind = wanted.get("kind") if isinstance(wanted, dict) else None
                if kind == "program":
                    raise ValueError(f"验收项 {id} 不能直接改成 program：没有可用的检查程序。"
                                     "请重新起草（draft），在意见里说明怎么用程序检查")
                if kind not in ("model", "human") or set(wanted) != {"kind"} | contracts.EXTRA[kind]:
                    raise ValueError(f'验收项 {id} 只能改成 {{"kind": "human"}} 或 {{"kind": "model", "rules": 规则}}')
                old = found[id]
                new = {**{k: old[k] for k in ("id", "description")}, **wanted}
                if new == old:
                    raise ValueError(f"验收项 {id} 没有变化，请从 items 里去掉")
                changes[id] = {"from": old["kind"], "to": kind}
                found[id] = new
            contract["acceptance"] = list(found.values())
            contracts.check_shape(contract)
            self._save_contract(db, task, contract, changes=changes)

    def set_input(self, task_id: int, sha256: str, size: int, files: int, context: list[str]) -> None:
        """记录带入的项目。批准前可以换，批准后冻结。归档要先放到 input_path。"""
        with self.store.write() as db:
            task = self._task(db, task_id)
            _not_front(task, "带入项目")
            if task["state"] != State.PROPOSED:
                raise Conflict(f"任务当前是 {task['state']}，只有 {State.PROPOSED} 的任务能带入项目")
            if self._needs(db, task_id):
                raise Conflict("有前置任务的任务不能带入项目")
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
        _not_front(task, "批准")
        contract = self._check_approval(task, version, self.input(task_id), self._needs(self.store.db, task_id))
        if task["state"] != State.PROPOSED:
            raise Conflict(f"任务当前是 {task['state']}，此操作要求 {State.PROPOSED}")
        return contract, task["profile"]

    @staticmethod
    def _check_approval(task: sqlite3.Row, version: int, record: dict | None,
                        needs: list[int]) -> dict[str, Any]:
        if task["contract_version"] != version:
            raise Conflict(f"契约已更新到第 {task['contract_version']} 版，请重新查看")
        contract = json.loads(task["contract"])
        contracts.check_complete(contract, record is not None)
        if needs:
            contracts.check_inputs(contract)
        return contract

    def approve(self, task_id: int, version: int, probed: str | None = None,
                check_env: dict[str, Any] | None = None) -> None:
        """批准指定版本的契约。版本不符说明人看到的不是最新内容。check_env 是试跑用的环境，一起冻结。"""
        with self.store.write() as db:
            self._approve(db, self._task(db, task_id), version, probed, check_env)

    def _approve(self, db: sqlite3.Connection, task: sqlite3.Row, version: int, probed: str | None,
                 check_env: dict[str, Any] | None) -> None:
        _not_front(task, "批准")
        record = self.input(task["id"])
        self._check_approval(task, version, record, self._needs(db, task["id"]))
        if probed is not None and probed != (record["sha256"] if record else ""):
            raise Conflict("试跑期间带入的项目换过了，请重新批准")
        self._move(db, task, State.READY, Actor.HUMAN,
                   {"contract_version": version, "check_env": check_env}, require=State.PROPOSED)
        self._save_env(db, task["id"], check_env)

    def approve_plan(self, root: int, versions: dict[int, int],
                     probes: dict[int, tuple[str | None, dict[str, Any] | None]] | None = None) -> None:
        """一次批准一批子任务：全部通过，或全部不批准。probes 是 {任务: (试跑时的项目, 检查环境)}。"""
        with self.store.write() as db:
            for task_id in sorted(versions):
                try:
                    self._check_planned(db, root, task_id, versions)
                    self._approve(db, self._task(db, task_id), versions[task_id],
                                  *(probes or {}).get(task_id, (None, None)))
                except (NotFound, Conflict, ValueError) as e:
                    raise type(e)(f"任务 {task_id}：{e}") from None

    def approvable_plan(self, root: int, versions: dict[int, int]) -> dict[int, tuple[dict[str, Any], str]]:
        """不改任何东西地检查整批能否批准，返回 {任务: (契约, 模板名)}。试跑之前用。"""
        if not versions:
            raise ValueError("tasks 至少要有一个任务")
        found = {}
        for task_id in sorted(versions):
            try:
                self._check_planned(self.store.db, root, task_id, versions)
                found[task_id] = self.approvable(task_id, versions[task_id])
            except (NotFound, Conflict, ValueError) as e:
                raise type(e)(f"任务 {task_id}：{e}") from None
        return found

    def _check_planned(self, db: sqlite3.Connection, root: int, task_id: int, versions: dict[int, int]) -> None:
        if self._task(db, task_id)["parent_id"] != root:
            raise NotFound("这个 project 里没有它")
        left = [n for n in self._needs(db, task_id)
                if n not in versions and self._task(db, n)["state"] == State.PROPOSED]
        if left:
            raise Conflict(f"前置任务 {_ids(left)} 还没批准，请一起批准")

    def answer(self, task_id: int, text: str, question_id: int | None = None) -> None:
        """人答复提问。给了 question_id 就只答这一个，防止答到别的提问上。和前台代答先到先得。"""
        _nonempty("答复", text)
        if question_id is not None:
            _positive("question_id", question_id)
        with self.store.write() as db:
            task = self._task(db, task_id)
            _not_front(task, "答复提问，请直接发消息")
            asked = board.questions(db, task_id)
            question = asked[-1] if asked else None
            if question_id is not None:
                question = next((q for q in asked if q["id"] == question_id), None)
                if question:
                    self._unanswered(question)
                if question is None or question is not asked[-1]:
                    raise Conflict("这不是当前没答复的提问，请刷新后再看")
            elif question and question["answered_by"] == "front" and task["state"] != State.WAITING:
                self._unanswered(question)
            self._answer(db, task, question, Actor.HUMAN, "human", text)

    def answer_for(self, run_id: int, task_id: int, question_id: int, text: str, basis: int) -> None:
        """前台代人答复子任务的提问。basis 必须是本对话里人发的消息；理解得对不对程序查不了。"""
        _text("答复", text)
        _positive("question_id", question_id)
        _positive("basis", basis)
        with self.store.write() as db:
            root = self._front_turn(db, run_id)
            task = self._task(db, task_id)
            if task["parent_id"] != root["id"]:
                raise NotFound(f"没有任务 {task_id}")
            question = next((q for q in board.questions(db, task_id) if q["id"] == question_id), None)
            if question is None:
                raise NotFound(f"任务 {task_id} 没有提问 {question_id}")
            self._unanswered(question)
            said = board.get(db, basis)
            # 对话里说的话，或人以前对这个任务的答复。对别的任务的答复不算
            if not said or said["conversation"] != root["id"] or said["sender"] != "human" \
                    or said["task_id"] not in (root["id"], task_id):
                raise ValueError("basis 必须是本对话里人发的一条消息的编号")
            self._answer(db, task, question, Actor.RUN, "front", text, {"basis": basis}, run_id)

    @staticmethod
    def _unanswered(question: dict[str, Any]) -> None:
        if question["answer"] is not None:
            raise Conflict(f"这个提问已经由{ANSWERERS[question['answered_by']]}答复过了，这次的答复没有保存")

    def _answer(self, db: sqlite3.Connection, task: sqlite3.Row, question: dict[str, Any] | None, actor: Actor,
                sender: str, text: str, data: dict[str, Any] | None = None, run_id: int | None = None) -> None:
        """保存答复和恢复就绪在同一事务里。"""
        if task["state"] != State.WAITING or question is None:
            raise Conflict(f"任务当前是 {task['state']}，此操作要求 {State.WAITING}")
        answer_id = board.post(db, question["conversation"], task["id"], sender, "answer", text,
                               data=data, run_id=run_id, reply_to=question["id"])
        run = self._open_run(db, task["id"])
        self._move(db, task, State.READY, actor,
                   {"question_id": question["id"], "answer_id": answer_id, "by": sender},
                   run_id=run["id"] if run else None)

    def asking(self, task_id: int) -> str | None:
        """任务没答复的提问现在归谁处理（human / front），没有则 None。"""
        db = self.store.db
        asked = board.questions(db, task_id)
        if not asked or asked[-1]["answer"] is not None:
            return None
        return self._with(db, self._task(db, task_id), asked[-1])

    def _with(self, db: sqlite3.Connection, task: sqlite3.Row, question: dict[str, Any]) -> str:
        """由记录推出，不另存状态，只看编号、状态和时间。"""
        root = self._front_root(db, task)
        if question["migrated"] or root is None or root["state"] in ENDED:  # 旧提问升级前就在等人
            return "human"
        if board.handled(db, root["id"]) >= question["id"]:  # 前台回复过了却没有代答
            return "human"
        age = (datetime.now(UTC) - datetime.fromisoformat(question["at"])).total_seconds()
        return "human" if age >= self.front_answer_wait else "front"

    def _front_root(self, db: sqlite3.Connection, task: sqlite3.Row) -> sqlite3.Row | None:
        if task["parent_id"] is None:
            return None
        root = self._task(db, task["parent_id"])
        return root if _is_front(root) else None

    def cancel(self, task_id: int) -> None:
        with self.store.write() as db:
            task = self._task(db, task_id)
            self._cancel(db, task)
            if _is_front(task):  # 子任务一并取消
                for child in self._children(db, task_id):
                    if self._task(db, child["id"])["state"] not in ENDED:  # 可能已经随前置任务取消了
                        self._cancel(db, self._task(db, child["id"]))
            else:  # 依赖它的任务永远不可能开始
                for other in self._dependents(db, task_id):
                    if other["state"] not in (State.DONE, State.CANCELLED):  # 失败的也取消，免得重开后永远等着
                        self._cancel(db, other, {"because": task_id})
                        self._notify(db, other, "cancelled", wake=False)
            self._notify(db, task, "cancelled", wake=False)

    def _cancel(self, db: sqlite3.Connection, task: sqlite3.Row, data: dict[str, Any] | None = None) -> None:
        self._move(db, task, State.CANCELLED, Actor.HUMAN, data)
        if run := self._open_run(db, task["id"]):
            self._end_run(db, run["id"], "cancelled")

    def reopenable(self, task_id: int, **changes: Any) -> str:
        """不改任何东西地检查能否重开，返回模板名。试跑验收项之前用。"""
        task = self._task(self.store.db, task_id)
        self._check_reopen(task, self.input(task_id), **changes)
        if changes.get("contract") is not None and self._needs(self.store.db, task_id):
            contracts.check_inputs(changes["contract"])
        self._check_family(self.store.db, task, changes.get("budget_micros"), changes.get("contract"))
        return task["profile"]

    def _check_family(self, db: sqlite3.Connection, task: sqlite3.Row, budget_micros: int | None,
                      contract: dict[str, Any] | None) -> None:
        """重开时和前台有关的限制：根任务的契约固定；子任务受根任务的总预算限制。"""
        if _is_front(task) and contract is not None:
            raise Conflict("前台任务的契约是固定的")
        if task["parent_id"] is None:
            return
        root = self._task(db, task["parent_id"])
        if not _is_front(root):
            return
        if root["state"] in (State.DONE, State.CANCELLED):
            raise Conflict("所属的 project 已经结束，不能重开子任务")
        # 这个子任务现在是失败状态，占用里算的是它已花的钱
        left = root["budget_micros"] - root["spent_micros"] - (
            self._committed(db, root["id"]) - task["spent_micros"])
        if max(budget_micros or task["budget_micros"], task["spent_micros"]) > left:
            raise ValueError(f"project 预算不够：最多还能给这个任务 {max(0, left) / 1_000_000:.6f} 美元")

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
        check_env: dict[str, Any] | None = None,
    ) -> None:
        """重开失败的任务，可同时提高预算、修改契约、更换模型档位。尝试次数重新计算。

        换契约就是重新冻结，check_env 是新契约试跑用的环境；不换契约时原来的环境不动。
        """
        with self.store.write() as db:
            task = self._task(db, task_id)
            lead_tier, worker_tier = self._check_reopen(
                task, self.input(task_id), budget_micros, contract, lead_tier, worker_tier)
            if contract is not None and self._needs(db, task_id):
                contracts.check_inputs(contract)
            self._check_family(db, task, budget_micros, contract)
            data = {"budget_micros": budget_micros,
                    "lead_tier": lead_tier, "worker_tier": worker_tier}
            if contract is not None:
                data["check_env"] = check_env
            self._move(db, task, State.READY, Actor.HUMAN, data, require=State.FAILED)
            if contract is not None:
                self._save_contract(db, task, contract)
                self._save_env(db, task_id, check_env)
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
                self._count_turn(db, task)
                return run["id"]
            check(State(task["state"]), State.RUNNING, Actor.SCHEDULER)
            if left := [n for n in self._needs(db, task_id) if self._task(db, n)["state"] != State.DONE]:
                raise Conflict(f"前置任务 {_ids(left)} 还没有验收通过")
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
            self._count_turn(db, task)
            self._move(db, task, State.RUNNING, Actor.SCHEDULER, run_id=run_id)
            return run_id

    @staticmethod
    def _count_turn(db: sqlite3.Connection, task: sqlite3.Row) -> None:
        """前台回复后尝试次数归零，沿用或接替原 Run 时也至少算一次，崩溃重试才有退避和上限。"""
        if _is_front(task):
            db.execute("UPDATE tasks SET attempts_used = max(attempts_used, 1) WHERE id = ?", (task["id"],))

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
            _not_front(task, "提交验收")
            self._move(db, task, State.ACCEPTING, Actor.RUN, run_id=run_id)
            self._end_run(db, run_id, "submitted", delivery=delivery)

    def ask(self, run_id: int, question: str) -> int:
        """提问并等待，返回提问的消息编号。Run 保持未结束。前台的子任务问到前台的对话里并唤醒它。"""
        _nonempty("问题", question)
        with self.store.write() as db:
            task, _ = self._active(db, run_id)
            _not_front(task, "提问，请直接回复")
            root = self._front_root(db, task)
            question_id = board.post(db, root["id"] if root else task["id"], task["id"], "task", "question",
                                     question, run_id=run_id)
            self._move(db, task, State.WAITING, Actor.RUN, {"question_id": question_id}, run_id=run_id)
            if root:
                self._wake(db, root, {"task_id": task["id"], "kind": "question"})
            return question_id

    # ---- 前台：对话、派生子任务、预算 ----

    def message(self, task_id: int, text: str) -> int:
        """人发给前台的消息，返回消息编号。"""
        _text("消息", text)
        with self.store.write() as db:
            task = self._task(db, task_id)
            _need_front(task)
            state = task["state"]
            if state == State.FAILED and task["reason"] == Reason.BUDGET_EXHAUSTED:
                raise Conflict("预算已用完，请先提高总预算")
            if state not in (State.WAITING, State.READY, State.RUNNING, State.FAILED):
                raise Conflict(f"任务当前是 {state}，不能再发消息")
            message_id = board.post(db, task_id, task_id, "human", "chat", text)
            if state in (State.WAITING, State.FAILED):
                run = self._open_run(db, task_id)
                self._move(db, task, State.READY, Actor.HUMAN, {"message": message_id},
                           run_id=run["id"] if run else None)
                if state == State.FAILED:
                    db.execute("UPDATE tasks SET attempts_used = 0 WHERE id = ?", (task_id,))
            return message_id

    def messages(self, task_id: int, after: int = 0) -> list[dict[str, Any]]:
        return board.messages(self.store.db, task_id, after)

    def pending(self, task_id: int) -> list[dict[str, Any]]:
        return board.pending(self.store.db, task_id)

    def recent(self, task_id: int) -> list[dict[str, Any]]:
        return board.recent(self.store.db, task_id)

    def reply(self, run_id: int, text: str, upto: int) -> bool:
        """前台回复，处理到第 upto 条。返回是否还有未处理的消息。"""
        _text("回复", text)
        _positive("upto", upto)
        with self.store.write() as db:
            task = self._front_turn(db, run_id)
            if upto not in {m["id"] for m in self.pending(task["id"])}:
                raise ValueError("upto 必须是一条还没处理的消息的编号")
            board.post(db, task["id"], task["id"], "front", "chat", text, run_id=run_id, upto=upto)
            db.execute("UPDATE tasks SET attempts_used = 0 WHERE id = ?", (task["id"],))
            if self.pending(task["id"]):
                return True
            self._move(db, task, State.WAITING, Actor.RUN, run_id=run_id)
            return False

    def propose(self, run_id: int, goal: str, profile: str, budget_micros: int,
                lead_tier: str | None = None, worker_tier: str | None = None) -> int:
        """前台派生子任务，返回编号。只是提议，人批准后才执行。"""
        spec = self._spec(goal, profile, budget_micros, lead_tier, worker_tier)
        with self.store.write() as db:
            root = self._front_turn(db, run_id)
            self._room(db, root, 1, budget_micros)
            return self._spawn(db, root, run_id, spec)

    def propose_plan(self, run_id: int, tasks: list[dict[str, Any]]) -> dict[str, int]:
        """前台一次派生一组有依赖关系的子任务，返回 {代号: 任务编号}。全部建成或全部不建。

        每项：key、goal、profile、budget_micros、needs（本计划里的代号，或已有任务的编号），可选模型档位。
        """
        if not isinstance(tasks, list) or not 0 < len(tasks) <= MAX_PROPOSED:
            raise ValueError(f"tasks 须有 1 到 {MAX_PROPOSED} 个任务")
        specs: dict[str, tuple] = {}
        needs: dict[str, list] = {}
        fields = {"key", "goal", "profile", "budget_micros"}
        for item in tasks:
            if not isinstance(item, dict) or not fields <= set(item) <= fields | {"needs", "lead_tier", "worker_tier"}:
                raise ValueError("每个任务需要 key、goal、profile、budget_micros，可选 needs、lead_tier、worker_tier")
            key, wanted = item["key"], item.get("needs", [])
            if not isinstance(key, str) or not KEY.fullmatch(key):
                raise ValueError(f"key 只能用小写字母、数字和连字符，最多 31 个字符，不能以连字符开头：{key!r}")
            if key in specs:
                raise ValueError(f"key 重复：{key}")
            if not isinstance(wanted, list) or not all(type(n) in (str, int) for n in wanted):
                raise ValueError(f"{key} 的 needs 须是列表，元素是本计划里的 key 或已有任务的编号")
            if len(set(wanted)) != len(wanted) or key in wanted:
                raise ValueError(f"{key} 的 needs 不能重复，也不能依赖自己")
            specs[key] = self._spec(item["goal"], item["profile"], item["budget_micros"],
                                    item.get("lead_tier"), item.get("worker_tier"))
            needs[key] = wanted
        if unknown := [n for wanted in needs.values() for n in wanted if type(n) is str and n not in specs]:
            raise ValueError(f"needs 里的 {unknown[0]!r} 不是本计划里的 key；已有任务请用整数编号")
        order: list[str] = []  # 前置在前
        while len(order) < len(specs):
            ready = [k for k in specs if k not in order
                     and all(type(n) is int or n in order for n in needs[k])]
            if not ready:
                raise ValueError("依赖不能成环：" + "、".join(k for k in specs if k not in order))
            order += ready
        with self.store.write() as db:
            root = self._front_turn(db, run_id)
            self._room(db, root, len(specs), sum(spec[2] for spec in specs.values()))
            made: dict[str, int] = {}
            for key in order:
                links: dict[str, int] = {}  # 代号 -> 任务
                for n in needs[key]:
                    alias, other = (n, made[n]) if type(n) is str else self._existing(db, root, n)
                    if alias in links:
                        raise ValueError(f"{key} 的前置任务里有两个代号都是 {alias}")
                    links[alias] = other
                made[key] = self._spawn(db, root, run_id, specs[key], key)
                for alias, other in links.items():
                    db.execute("INSERT INTO deps VALUES (?, ?, ?)", (made[key], other, alias))
        return {key: made[key] for key in specs}

    def _spec(self, goal: Any, profile: Any, budget_micros: Any, lead_tier: Any, worker_tier: Any) -> tuple:
        _text("目标", goal)
        _positive("预算", budget_micros)
        template = self._template(profile)
        lead_tier = _tier(template, "主模型档位", template.lead if lead_tier is None else lead_tier)
        worker_tier = _tier(
            template, "干活模型档位", template.worker if worker_tier is None else worker_tier)
        return goal, profile, budget_micros, lead_tier, worker_tier

    def _room(self, db: sqlite3.Connection, root: sqlite3.Row, count: int, budget_micros: int) -> None:
        """再派生 count 个、合计预算 budget_micros 的子任务放不放得下。"""
        waiting = sum(c["state"] == State.PROPOSED for c in self._children(db, root["id"]))
        if waiting + count > MAX_PROPOSED:
            raise Conflict(f"等批准的子任务最多 {MAX_PROPOSED} 个，现在已有 {waiting} 个，请先让人处理")
        left = root["budget_micros"] - self._committed(db, root["id"]) - root["spent_micros"]
        if budget_micros > left:
            raise ValueError(f"project 预算不够：还剩 {max(0, left) / 1_000_000:.6f} 美元")

    def _existing(self, db: sqlite3.Connection, root: sqlite3.Row, task_id: int) -> tuple[str, int]:
        """计划依赖的已有任务：返回它的代号和编号。"""
        row = db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone() \
            if 0 < task_id < 2**53 else None
        if row is None or row["parent_id"] != root["id"]:
            raise ValueError(f"needs 里的任务 {task_id} 不是本 project 的子任务")
        if row["state"] == State.CANCELLED:
            raise Conflict(f"任务 {task_id} 已取消，不能依赖它")
        created = db.execute("SELECT data FROM events WHERE task_id = ? AND kind = 'created'",
                             (task_id,)).fetchone()
        return json.loads(created["data"]).get("key") or f"task-{task_id}", task_id

    def _spawn(self, db: sqlite3.Connection, root: sqlite3.Row, run_id: int, spec: tuple, key: str = "") -> int:
        goal, profile, budget_micros, lead_tier, worker_tier = spec
        task = db.execute(
            "INSERT INTO tasks(project_id, parent_id, state, contract, profile, budget_micros,"
            " max_attempts, timeout_s, lead_tier, worker_tier, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, 3, 3600, ?, ?, ?)",
            (root["project_id"], root["id"], State.PROPOSED, _dump(contracts.draft(goal)), profile,
             budget_micros, lead_tier, worker_tier, _now()),
        ).lastrowid
        self._event(db, task, Actor.RUN, "created", {"goal": goal, **({"key": key} if key else {})}, run_id,
                    to_state=State.PROPOSED)
        return task

    def withdraw(self, run_id: int, task_id: int) -> None:
        """撤销这个 Run 派生、还在提议中的子任务，派生没做完时回滚用。Run 结束了也要能撤。"""
        with self.store.write() as db:
            task = self._task(db, task_id)
            if not db.execute("SELECT 1 FROM events WHERE task_id = ? AND run_id = ? AND kind = 'created'"
                              " AND actor = ?", (task_id, run_id, Actor.RUN)).fetchone():
                raise Conflict("只能撤销这次 Run 派生的子任务")
            if task["state"] != State.CANCELLED:  # 取消根任务时已经一起取消了
                self._move(db, task, State.CANCELLED, Actor.SCHEDULER, {"detail": "派生没有完成，撤销"},
                           require=State.PROPOSED, run_id=run_id)

    def redraft(self, run_id: int, task_id: int, feedback: str) -> None:
        """前台请内核按意见重新起草子任务的契约。"""
        _text("意见", feedback)
        with self.store.write() as db:
            root = self._front_turn(db, run_id)
            task = self._task(db, task_id)
            if task["parent_id"] != root["id"]:
                raise NotFound(f"没有任务 {task_id}")
            if task["state"] != State.PROPOSED:
                raise Conflict(f"任务当前是 {task['state']}，只有 {State.PROPOSED} 的任务能重新起草")
            self._event(db, task_id, Actor.RUN, "redraft", {"feedback": feedback}, run_id)

    def undrafted(self) -> list[dict[str, Any]]:
        """该自动起草的子任务：从没起草过，或有还没回应的重新起草请求。只看库里的记录。"""
        db, found = self.store.db, []
        rows = db.execute("SELECT id, contract_version FROM tasks WHERE state = ? AND parent_id IS NOT NULL"
                          " ORDER BY id", (State.PROPOSED,)).fetchall()
        for row in rows:
            attempted, covered, request, feedback = False, 0, 0, ""
            for e in db.execute("SELECT id, actor, kind, data FROM events WHERE task_id = ?"
                                " AND kind IN ('contract', 'draft_failed', 'redraft') ORDER BY id",
                                (row["id"],)).fetchall():
                data = json.loads(e["data"])
                if e["kind"] == "redraft":
                    request, feedback = e["id"], data["feedback"]
                    continue
                attempted = True
                # 人改过契约，之前的请求就作废
                covered = max(covered, e["id"] if e["actor"] == Actor.HUMAN else data.get("request", 0))
            if any(self._task(db, n)["state"] == State.PROPOSED and not db.execute(
                    "SELECT 1 FROM events WHERE task_id = ? AND kind IN ('contract', 'draft_failed')",
                    (n,)).fetchone() for n in self._needs(db, row["id"])):
                continue  # 等前置任务的标准先起草出来
            if request > covered or not (attempted or request):
                found.append({"task_id": row["id"], "version": row["contract_version"],
                              "request": request, "feedback": feedback})
        return found

    def draft_request(self, task_id: int) -> int:
        """最近一次重新起草请求的编号，没有则 0。"""
        return self.store.db.execute(
            "SELECT coalesce(max(id), 0) FROM events WHERE task_id = ? AND kind = 'redraft'",
            (task_id,)).fetchone()[0]

    def draft_failed(self, task_id: int, version: int, request: int, error: str) -> None:
        """记下自动起草失败并通知上级。期间任务或契约变了就什么都不记。"""
        with self.store.write() as db:
            task = self._task(db, task_id)
            if (task["state"], task["contract_version"]) != (State.PROPOSED, version):
                return
            self._event(db, task_id, Actor.SCHEDULER, "draft_failed", {"request": request, "error": error})
            self._notify(db, task, "draft_failed", {"error": _clip(error)})

    def raise_budget(self, task_id: int, budget_micros: int) -> None:
        """提高 project 的总预算。因预算用完而失败的前台随之恢复。"""
        _positive("预算", budget_micros)
        with self.store.write() as db:
            task = self._task(db, task_id)
            _need_front(task)
            if task["state"] in (State.DONE, State.CANCELLED):
                raise Conflict(f"任务当前是 {task['state']}，不能再改预算")
            if budget_micros < task["budget_micros"]:
                raise ValueError("新预算不能低于原预算，因为它包含已花掉的部分")
            self._event(db, task_id, Actor.HUMAN, "budget", {"budget_micros": budget_micros})
            db.execute("UPDATE tasks SET budget_micros = ? WHERE id = ?", (budget_micros, task_id))
            if task["state"] == State.FAILED and task["reason"] == Reason.BUDGET_EXHAUSTED:
                self._move(db, task, State.READY, Actor.HUMAN, {"budget_micros": budget_micros})
                db.execute("UPDATE tasks SET attempts_used = 0 WHERE id = ?", (task_id,))

    def close(self, task_id: int) -> None:
        """人结束 project。"""
        with self.store.write() as db:
            task = self._task(db, task_id)
            _need_front(task)
            if task["state"] != State.WAITING:
                raise Conflict(f"任务当前是 {task['state']}，此操作要求 {State.WAITING}")
            if left := [c["id"] for c in self._children(db, task_id) if c["state"] not in ENDED]:
                raise Conflict("还有没结束的子任务：" + "、".join(map(str, left)))
            run = self._open_run(db, task_id)
            self._move(db, task, State.DONE, Actor.HUMAN, run_id=run["id"] if run else None)
            if run:
                self._end_run(db, run["id"], "released")

    def committed(self, root: int) -> int:
        """子任务占掉的预算：没结束的按预算和已花中大的算，结束的按已花算。"""
        return self._committed(self.store.db, root)

    def cap(self, root: int) -> int:
        """前台自己累计能花的上限。"""
        return max(0, self._task(self.store.db, root)["budget_micros"] - self.committed(root))

    @staticmethod
    def _committed(db: sqlite3.Connection, root: int) -> int:
        return db.execute(
            "SELECT coalesce(sum(CASE WHEN state IN (?, ?, ?) THEN spent_micros"
            " ELSE max(budget_micros, spent_micros) END), 0) FROM tasks WHERE parent_id = ?",
            (*ENDED, root)).fetchone()[0]

    @staticmethod
    def _children(db: sqlite3.Connection, root: int) -> list[sqlite3.Row]:
        return db.execute("SELECT * FROM tasks WHERE parent_id = ? ORDER BY id", (root,)).fetchall()

    def _front_turn(self, db: sqlite3.Connection, run_id: int) -> sqlite3.Row:
        """前台正在执行中的 Run 才能提的请求。返回根任务。"""
        task, _ = self._active(db, run_id)
        _need_front(task)
        if task["state"] != State.RUNNING:
            raise Conflict("任务不在执行中")
        return task

    def _notify(self, db: sqlite3.Connection, task: sqlite3.Row, kind: str,
                data: dict[str, Any] | None = None, *, wake: bool = True, more: str = "") -> None:
        """子任务有进展时给前台根任务留一条消息，前台在等着就唤醒它。"""
        root = self._front_root(db, task)
        if root is None or root["state"] in (State.DONE, State.CANCELLED):
            return
        data = {"task_id": task["id"], "kind": kind, **(data or {})}
        board.post(db, root["id"], task["id"], "system", "notice", NOTICES[kind].format(task["id"]) + more,
                   data=data)
        if wake:
            self._wake(db, root, {"task_id": task["id"], "kind": kind})

    def _wake(self, db: sqlite3.Connection, root: sqlite3.Row, data: dict[str, Any]) -> None:
        if root["state"] == State.WAITING:
            run = self._open_run(db, root["id"])
            self._move(db, root, State.READY, Actor.SCHEDULER, data, run_id=run["id"] if run else None)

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
        """验收程序记录程序项结果。有不通过的就算失败；全过且有要人判的项则等人判定。"""
        _positive("Run 编号", run_id)
        with self.store.write() as db:
            run = db.execute("SELECT task_id FROM runs WHERE id = ?", (run_id,)).fetchone()
            if run is None:
                raise NotFound(f"没有 Run {run_id}")
            task = self._task(db, run["task_id"])
            self._accepting(db, task, run_id)
            if self._checked(db, run_id):
                raise Conflict("这次 Run 的程序项结果已经记录过")
            contract = json.loads(task["contract"])
            programs = [i for i in contract["acceptance"] if i["kind"] == "program"]
            data = {"results": results, "evidence": evidence, **self._items(programs, "程序项", results)}
            if not all(results.values()):
                return self._retry_or_fail(
                    db, task, Reason.ACCEPTANCE_FAILED, Actor.VERIFIER, run_id, data)
            if contracts.judged(contract):
                self._event(db, task["id"], Actor.VERIFIER, "checked", data, run_id)
                self._notify(db, task, "review")
                return State.ACCEPTING
            self._move(db, task, State.DONE, Actor.VERIFIER, data, run_id=run_id)
            self._notify(db, task, "done")
            return State.DONE

    def review(self, task_id: int, run_id: int, results: dict[str, bool], comment: str = "") -> State:
        """人判定人工项。不通过时意见必填，会进入下一次 Run 的历史记录。"""
        _positive("Run 编号", run_id)
        if not isinstance(comment, str):
            raise ValueError("意见必须是文字")
        comment.encode()
        with self.store.write() as db:
            task = self._task(db, task_id)
            _not_front(task, "判定人工项")
            self._accepting(db, task, run_id)
            if not self._checked(db, run_id):
                raise Conflict("程序项还没有验收完")
            items = self._items(contracts.judged(json.loads(task["contract"])), "人工项", results)
            passed = all(results.values())
            if not passed:
                _nonempty("意见（判为不通过时必填）", comment)
            data = {"results": results, **items, "comment": comment}
            self._event(db, task["id"], Actor.HUMAN, "reviewed", data, run_id)
            if passed:
                self._move(db, task, State.DONE, Actor.VERIFIER, data, run_id=run_id)
                self._notify(db, task, "done")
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
    def _items(expected: list[dict], label: str, results: Any) -> dict[str, dict[str, str]]:
        """结果必须与这些验收项一一对应。返回记进事件的描述和类别。"""
        items = {i["id"]: ("（回归）" if i.get("regression") else "") + i["description"] for i in expected}
        if not isinstance(results, dict) or set(results) != set(items) \
                or not all(type(v) is bool for v in results.values()):
            raise ValueError(f"结果必须与契约的{label}一一对应，值为 true 或 false")
        return {"items": items, "kinds": {i["id"]: i["kind"] for i in expected}}

    # ---- 模型评判：只记意见，这里的方法都不改任务状态 ----

    def judge_pending(self) -> list[dict[str, Any]]:
        """该评判的：待验收、程序项已过、有 model 项、还没有结论的 Run。"""
        found = []
        for t in self.accepting():
            if not t["checked"] or self.judging(t["run_id"])["ended"]:
                continue
            contract = json.loads(self._task(self.store.db, t["task_id"])["contract"])
            if any(i["kind"] == "model" for i in contract["acceptance"]):
                found.append({"task_id": t["task_id"], "run_id": t["run_id"]})
        return found

    def judging(self, run_id: int) -> dict[str, Any]:
        """这次 Run 评判过几次、第一次开始前任务已花多少（算花费和上限用）、有没有结论。"""
        rows = self.store.db.execute(
            "SELECT kind, data FROM events WHERE run_id = ? AND kind IN ('judging', 'judged', 'judge_failed')"
            " ORDER BY id", (run_id,)).fetchall()
        bases = [json.loads(r["data"]).get("base_micros") for r in rows if r["kind"] == "judging"]
        return {"attempts": len(bases), "base_micros": next((b for b in bases if b is not None), None),
                "ended": any(r["kind"] != "judging" for r in rows)}

    def _judgeable(self, db: sqlite3.Connection, run_id: int) -> sqlite3.Row:
        """只收当前这次待验收 Run 的，且还没有结论。迟到的、重复的都拒收。"""
        run = db.execute("SELECT task_id FROM runs WHERE id = ?", (run_id,)).fetchone()
        if run is None:
            raise NotFound(f"没有 Run {run_id}")
        task = self._task(db, run["task_id"])
        self._accepting(db, task, run_id)
        if not self._checked(db, run_id):
            raise Conflict("程序项还没有验收完")
        if self.judging(run_id)["ended"]:
            raise Conflict("这次 Run 已经有评判结论")
        return task

    def judge_open(self, run_id: int) -> bool:
        try:
            self._judgeable(self.store.db, run_id)
        except (Conflict, NotFound):
            return False
        return True

    def judge_started(self, run_id: int, data: dict[str, Any]) -> None:
        with self.store.write() as db:
            task = self._judgeable(db, run_id)
            self._event(db, task["id"], Actor.SCHEDULER, "judging", data, run_id)

    def record_judgement(self, run_id: int, opinions: dict[str, Any], notes: str, model: str,
                         cost_micros: int | None) -> None:
        with self.store.write() as db:
            task = self._judgeable(db, run_id)
            expected = {i["id"] for i in json.loads(task["contract"])["acceptance"] if i["kind"] == "model"}
            if set(opinions) != expected:
                raise ValueError("意见必须与契约的 model 项一一对应")
            self._event(db, task["id"], Actor.MODEL, "judged", {
                "opinions": opinions, "notes": notes, "model": model, "cost_micros": cost_micros}, run_id)
            self._notify(db, task, "judged", {"verdicts": {i: o["verdict"] for i, o in opinions.items()}})

    def judge_failed(self, run_id: int, error: str, model: str, cost_micros: int | None) -> None:
        with self.store.write() as db:
            task = self._judgeable(db, run_id)
            self._event(db, task["id"], Actor.SCHEDULER, "judge_failed",
                        {"error": error, "model": model, "cost_micros": cost_micros}, run_id)

    # ---- 查询 ----

    def owned(self, tenant: str, task_id: int) -> None:
        """不属于该租户的任务当作不存在。"""
        if not self.store.db.execute(
                "SELECT 1 FROM tasks t JOIN projects p ON p.id = t.project_id"
                " WHERE t.id = ? AND p.tenant_id = ?", (task_id, tenant)).fetchone():
            raise NotFound(f"没有任务 {task_id}")

    def tasks(self, tenant: str | None = None) -> list[dict[str, Any]]:
        """tenant 为 None 时不过滤，只给内核内部用。"""
        rows = self.store.db.execute(
            "SELECT t.* FROM tasks t JOIN projects p ON p.id = t.project_id"
            " WHERE ? IS NULL OR p.tenant_id = ? ORDER BY t.id", (tenant, tenant)).fetchall()
        return self._linked([self._view(r) for r in rows])

    def task(self, task_id: int) -> dict[str, Any]:
        db = self.store.db
        view = self._linked([self._view(self._task(db, task_id))])[0]
        view["input"] = self.input(task_id)

        def rows(table: str) -> list[dict[str, Any]]:
            found = db.execute(f"SELECT * FROM {table} WHERE task_id = ? ORDER BY id", (task_id,))
            return [dict(r) for r in found]

        view["runs"] = rows("runs")
        view["questions"] = [{
            **{k: q[k] for k in ("id", "run_id", "question", "answer", "answered_by", "basis")},
            "with": None if q["answer"] is not None else self._with(db, view, q),
        } for q in board.questions(db, task_id)]
        view["events"] = [{**e, "data": json.loads(e["data"])} for e in rows("events")]
        for run in view["runs"]:
            run["delivery"] = json.loads(run["delivery"]) if run["delivery"] else None
        return view

    def _linked(self, views: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """附上依赖关系，以及前置任务的标准是否在本任务起草之后又变过。"""
        db = self.store.db
        needs: dict[int, list[dict]] = {}
        needed_by: dict[int, list[int]] = {}
        for d in db.execute("SELECT d.task_id, d.needs, d.alias, t.state FROM deps d"
                            " JOIN tasks t ON t.id = d.needs ORDER BY d.task_id, d.needs").fetchall():
            needs.setdefault(d["task_id"], []).append(
                {"task_id": d["needs"], "alias": d["alias"], "state": d["state"]})
            needed_by.setdefault(d["needs"], []).append(d["task_id"])
        for view in views:
            view["needs"] = needs.get(view["id"], [])
            view["needed_by"] = needed_by.get(view["id"], [])
            view["stale_contract"] = bool(
                view["needs"] and view["state"] in (State.PROPOSED, State.READY) and db.execute(
                    "SELECT 1 FROM deps d JOIN events e ON e.task_id = d.needs AND e.kind = 'contract'"
                    " WHERE d.task_id = ? AND e.id > (SELECT max(id) FROM events WHERE task_id = ?"
                    " AND kind = 'contract')", (view["id"], view["id"])).fetchone())
        return views

    def handoff(self, task_id: int) -> list[tuple[str, int, list[dict]]]:
        """各前置任务验收通过的那次交付：[(代号, Run 编号, 产物清单)]。"""
        found = []
        for need in self.task(task_id)["needs"]:
            run = self.store.db.execute(
                "SELECT id, delivery FROM runs WHERE task_id = ? AND outcome = 'submitted'"
                " ORDER BY id DESC LIMIT 1", (need["task_id"],)).fetchone()
            if need["state"] != State.DONE or run is None:
                raise Conflict(f"前置任务 {need['task_id']} 还没有验收通过")
            found.append((need["alias"], run["id"], json.loads(run["delivery"]).get("artifacts", [])))
        return found

    def run(self, run_id: int) -> dict[str, Any]:
        """一个 Run，附带任务当前的状态。"""
        row = self.store.db.execute(
            "SELECT r.*, t.state AS task_state, t.profile AS task_profile FROM runs r JOIN tasks t ON t.id = r.task_id"
            " WHERE r.id = ?", (run_id,)).fetchone()
        if row is None:
            raise NotFound(f"没有 Run {run_id}")
        return dict(row)

    def open_runs(self) -> list[dict[str, Any]]:
        rows = self.store.db.execute("SELECT id FROM runs WHERE ended_at IS NULL ORDER BY id")
        return [self.run(r["id"]) for r in rows.fetchall()]

    # ---- 内部 ----

    @staticmethod
    def _template(profile: Any) -> Profile:
        """人和前台能选的模板：有沙箱的那些。"""
        names = [name for name, p in PROFILES.items() if p.image]
        if not isinstance(profile, str) or profile not in names:
            raise ValueError(f"模板必须是以下之一：{'、'.join(names)}")
        return PROFILES[profile]

    @staticmethod
    def _project(db: sqlite3.Connection, name: str, tenant: str) -> int:
        return db.execute("INSERT INTO projects(name, created_at, tenant_id) VALUES (?, ?, ?)",
                          (name, _now(), tenant)).lastrowid

    @staticmethod
    def _view(row: sqlite3.Row) -> dict[str, Any]:
        return {**dict(row), "contract": json.loads(row["contract"]),
                "check_env": json.loads(row["check_env"]) if row["check_env"] else None}

    @staticmethod
    def _task(db: sqlite3.Connection, task_id: int) -> sqlite3.Row:
        row = db.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            raise NotFound(f"没有任务 {task_id}")
        return row

    @staticmethod
    def _needs(db: sqlite3.Connection, task_id: int) -> list[int]:
        return [r[0] for r in db.execute("SELECT needs FROM deps WHERE task_id = ? ORDER BY needs", (task_id,))]

    @staticmethod
    def _dependents(db: sqlite3.Connection, task_id: int) -> list[sqlite3.Row]:
        """直接和间接依赖它的任务。"""
        return db.execute(
            "WITH RECURSIVE after(id) AS (SELECT task_id FROM deps WHERE needs = ?"
            " UNION SELECT d.task_id FROM deps d JOIN after a ON d.needs = a.id)"
            " SELECT t.* FROM tasks t JOIN after a ON a.id = t.id ORDER BY t.id", (task_id,)).fetchall()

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
                       actor: Actor = Actor.HUMAN, **extra: Any) -> int:
        version = task["contract_version"] + 1
        db.execute("UPDATE tasks SET contract = ?, contract_version = ? WHERE id = ?",
                   (_dump(contract), version, task["id"]))
        Kernel._event(db, task["id"], actor, "contract",
                      data={"version": version, "contract": contract, **extra})
        return version

    @staticmethod
    def _save_env(db: sqlite3.Connection, task_id: int, check_env: dict[str, Any] | None) -> None:
        db.execute("UPDATE tasks SET check_env = ? WHERE id = ?",
                   (None if check_env is None else _dump(check_env), task_id))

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
        if not retry:
            blocked = [t["id"] for t in self._dependents(db, task["id"]) if t["state"] not in ENDED]
            self._notify(db, task, "failed", {"reason": reason, **({"blocked": blocked} if blocked else {})},
                         more=f"。任务 {_ids(blocked)} 依赖它，停住等人处理" if blocked else "")
        return target

    def _move(self, db: sqlite3.Connection, task: sqlite3.Row, target: State, actor: Actor,
              data: dict[str, Any] | None = None, *, require: State | None = None,
              run_id: int | None = None, reason: Reason | None = None) -> None:
        """唯一改变任务状态的地方。"""
        current = State(task["state"])
        if require is not None and current is not require:
            raise Conflict(f"任务当前是 {current}，此操作要求 {require}")
        check(current, target, actor)
        if (current, target, actor) in FRONT_ONLY:
            # 撤销只用于前台派生的子任务，另两项只用于前台根任务
            owner = task
            if target is State.CANCELLED or actor is Actor.RUN:  # 这两项看的是上级
                owner = None if task["parent_id"] is None else self._task(db, task["parent_id"])
            if owner is None or not _is_front(owner) or owner["parent_id"] is not None:
                raise IllegalTransition(f"{current} -> {target}（由 {actor} 触发）只用于前台")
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
