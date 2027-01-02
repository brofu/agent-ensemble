import itertools
import json
import sqlite3

import pytest

from agent_ensemble.kernel.contract import InvalidContract
from agent_ensemble.kernel.kernel import Conflict, Kernel
from agent_ensemble.kernel.profiles import PROFILES, TIERS
from agent_ensemble.kernel.states import TRANSITIONS, Actor, IllegalTransition, Reason, State, check
from agent_ensemble.kernel.store import SchemaMismatch

CONTRACT = {
    "goal": "导出 CSV",
    "acceptance": [
        {"id": "tests", "kind": "program", "description": "测试通过", "command": "pytest"},
        {"id": "readable", "kind": "human", "description": "易读"},
    ],
}
PASS = {"tests": True}
OK = {"readable": True}


def finish(k, task, passed=True):
    """程序项和人工项都记录完。"""
    run = k.task(task)["runs"][-1]["id"]
    if not passed:
        return k.record_checks(run, {"tests": False})
    k.record_checks(run, PASS)
    return k.review(task, run, OK)


@pytest.fixture
def k(tmp_path):
    kernel = Kernel(tmp_path / "k.db")
    yield kernel
    kernel.store.close()


@pytest.fixture
def ready(k):
    task = k.create_project("导出 CSV", 5_000_000, max_attempts=2)
    k.approve(task, k.set_contract(task, CONTRACT))
    return task


def state(k, task):
    return k.task(task)["state"]


def test_only_listed_transitions_and_actors_are_allowed():
    for a, b, actor in itertools.product(State, State, Actor):
        if actor in TRANSITIONS.get((a, b), ()):
            check(a, b, actor)
        else:
            with pytest.raises(IllegalTransition):
                check(a, b, actor)


def test_only_verifier_can_finish_and_finished_is_final():
    assert {k for k in TRANSITIONS if k[1] is State.DONE} == {(State.ACCEPTING, State.DONE), (State.WAITING, State.DONE)}
    assert TRANSITIONS[State.ACCEPTING, State.DONE] == {Actor.VERIFIER}
    assert TRANSITIONS[State.WAITING, State.DONE] == {Actor.HUMAN}  # 只用于前台，见 test_front
    assert not [k for k in TRANSITIONS if k[0] in (State.DONE, State.CANCELLED)]


def test_happy_path(k, ready):
    run = k.start_run(ready)
    k.submit(run, {"summary": "做完了"})
    assert state(k, ready) == State.ACCEPTING  # 说做完了不等于完成
    assert finish(k, ready) is State.DONE
    moves = [(e["from_state"], e["to_state"]) for e in k.task(ready)["events"] if e["kind"] == "state"]
    assert moves == [("proposed", "ready"), ("ready", "running"), ("running", "accepting"),
                     ("accepting", "done")]


def test_approval_needs_acceptance_items_and_the_version_seen(k):
    task = k.create_project("x", 1)
    with pytest.raises(InvalidContract):
        k.approve(task, 1)
    k.set_contract(task, CONTRACT)
    with pytest.raises(Conflict):
        k.approve(task, 1)
    assert state(k, task) == State.PROPOSED


def test_contract_is_frozen_after_approval(k, ready):
    with pytest.raises(Conflict):
        k.set_contract(ready, CONTRACT)


@pytest.mark.parametrize("bad", [
    [], {"goal": " "}, {"goal": "x", "extra": 1}, {"goal": "x", "constraints": "x"},
    {"goal": "x", "acceptance": [{"id": "a", "kind": "program", "description": "没有命令"}]},
    {"goal": "x", "acceptance": [{"id": "a", "kind": "model", "description": "d"}]},
    {"goal": "x", "acceptance": [{"id": "a", "kind": "human", "description": "d"}] * 2},
])
def test_malformed_contracts_are_rejected(k, bad):
    task = k.create_project("x", 1)
    with pytest.raises(InvalidContract):
        k.set_contract(task, bad)


@pytest.mark.parametrize("results", [
    {}, {**PASS, "other": True}, {"tests": 1}, {**PASS, **OK}, OK, [True]])
def test_checks_must_cover_exactly_the_program_items(k, ready, results):
    run = k.start_run(ready)
    k.submit(run, {})
    with pytest.raises(ValueError):
        k.record_checks(run, results)
    assert state(k, ready) == State.ACCEPTING


@pytest.mark.parametrize("results", [{}, {**OK, **PASS}, PASS, {"readable": 1}])
def test_review_must_cover_exactly_the_human_items(k, ready, results):
    run = k.start_run(ready)
    k.submit(run, {})
    k.record_checks(run, PASS)
    with pytest.raises(ValueError):
        k.review(ready, run, results, "x")
    assert state(k, ready) == State.ACCEPTING


def test_review_waits_for_checks_and_records_once(k, ready):
    run = k.start_run(ready)
    k.submit(run, {})
    with pytest.raises(Conflict):
        k.review(ready, run, OK)
    assert k.record_checks(run, PASS, {"tests": {"command": "pytest"}}) is State.ACCEPTING
    with pytest.raises(Conflict):
        k.record_checks(run, PASS)
    with pytest.raises(ValueError):  # 不通过要写意见
        k.review(ready, run, {"readable": False}, " ")
    assert k.accepting() == [{"task_id": ready, "run_id": run, "checked": True}]
    assert k.review(ready, run, {"readable": False}, "太绕") is State.READY
    kinds = [(e["kind"], e["actor"]) for e in k.task(ready)["events"][-3:]]
    assert kinds == [("checked", "verifier"), ("reviewed", "human"), ("state", "verifier")]
    assert k.task(ready)["events"][-1]["data"]["comment"] == "太绕"
    with pytest.raises(Conflict):
        k.review(ready, run, OK)


def test_results_of_an_old_run_are_refused(k, ready):
    old = k.start_run(ready)
    k.submit(old, {})
    finish(k, ready, passed=False)
    new = k.start_run(ready)
    k.submit(new, {})
    for record in (lambda: k.record_checks(old, PASS), lambda: k.review(ready, old, OK)):
        with pytest.raises(Conflict):
            record()
    k.record_checks(new, PASS)
    with pytest.raises(Conflict):
        k.review(ready, old, OK)


def test_results_after_cancel_are_refused(k, ready):
    run = k.start_run(ready)
    k.submit(run, {})
    k.record_checks(run, PASS)
    k.cancel(ready)
    for record in (lambda: k.record_checks(run, PASS), lambda: k.review(ready, run, OK)):
        with pytest.raises(Conflict):
            record()


def test_contract_without_human_items_finishes_on_checks_alone(k):
    task = k.create_project("x", 1)
    k.approve(task, k.set_contract(task, {"goal": "g", "acceptance": CONTRACT["acceptance"][:1]}))
    run = k.start_run(task)
    k.submit(run, {})
    assert k.record_checks(run, PASS) is State.DONE


@pytest.mark.parametrize("files", [
    [], {"a": 1}, {"": "x"}, {"/etc/x": "x"}, {"a/../b": "x"}, {"..": "x"}, {".": "x"}, {"a/": "x"},
    {"./a": "x"}, {"a//b": "x"}, {"a\nb": "x"}, {"a": "x", "a/b": "x"}, {"a": "\ud800"},
    {"a": "x" * (1 << 20), "b": "x"}, {f"f{i}": "" for i in range(101)}])
def test_bad_check_files_are_rejected(k, files):
    task = k.create_project("x", 1)
    assert k.task(task)["contract"]["check_files"] == {}
    with pytest.raises(InvalidContract):
        k.set_contract(task, {**CONTRACT, "check_files": files})
    k.set_contract(task, {**CONTRACT, "check_files": {"tests/a.py": "x" * (1 << 20)}})


def test_failed_acceptance_retries_then_fails(k, ready):
    k.submit(k.start_run(ready), {})
    assert finish(k, ready, passed=False) is State.READY
    k.submit(k.start_run(ready), {})
    assert finish(k, ready, passed=False) is State.FAILED
    assert k.task(ready)["reason"] == Reason.ACCEPTANCE_FAILED


def test_crash_retries_but_budget_exhaustion_does_not(k, ready):
    assert k.fail_run(k.start_run(ready), Reason.CRASHED) is State.READY
    assert k.fail_run(k.start_run(ready), Reason.BUDGET_EXHAUSTED) is State.FAILED
    with pytest.raises(ValueError):
        k.reopen(ready)
    with pytest.raises(ValueError):
        k.reopen(ready, budget_micros=1)
    k.reopen(ready, budget_micros=8_000_000)
    t = k.task(ready)
    assert (t["state"], t["reason"], t["attempts_used"], t["budget_micros"]) == ("ready", None, 0, 8_000_000)


def test_stale_run_cannot_touch_the_new_run(k, ready):
    old = k.start_run(ready)
    k.fail_run(old, Reason.CRASHED)
    k.start_run(ready)
    for request in (lambda: k.submit(old, {}), lambda: k.ask(old, "?"),
                    lambda: k.fail_run(old, Reason.CRASHED)):
        with pytest.raises(Conflict):
            request()
    assert state(k, ready) == State.RUNNING


def test_answer_resumes_the_same_run_without_using_an_attempt(k, ready):
    run = k.start_run(ready)
    k.ask(run, "用逗号还是分号？")
    assert state(k, ready) == State.WAITING
    k.answer(ready, "逗号")
    assert k.start_run(ready) == run
    t = k.task(ready)
    assert t["attempts_used"] == 1
    assert t["questions"][0]["answer"] == "逗号"


def test_human_actions_are_not_interchangeable(k):
    """提议、等待、失败都能回到就绪，但各自只能用对应的操作，不能绕过批准。"""
    task = k.create_project("x", 1)
    for bypass in (lambda: k.answer(task, "好"), lambda: k.reopen(task)):
        with pytest.raises(Conflict):
            bypass()
    assert state(k, task) == State.PROPOSED


def test_approve_cannot_replace_answer_or_reopen(k, ready):
    version = k.task(ready)["contract_version"]
    k.ask(k.start_run(ready), "?")
    with pytest.raises(Conflict):
        k.approve(ready, version)
    k.answer(ready, "好")
    k.fail_run(k.start_run(ready), Reason.MODEL_REFUSED)
    with pytest.raises(Conflict):
        k.approve(ready, version)


def test_cancel_ends_the_open_run(k, ready):
    run = k.start_run(ready)
    k.cancel(ready)
    assert k.task(ready)["runs"][0]["outcome"] == "cancelled"
    with pytest.raises(Conflict):
        k.submit(run, {})


def test_rejected_operation_leaves_no_trace(k, ready):
    before = k.task(ready)
    with pytest.raises(IllegalTransition):
        k.start_run(k.create_project("x", 1))
    k.start_run(ready)
    with pytest.raises(IllegalTransition):
        k.start_run(ready)
    after = k.task(ready)
    assert len(after["runs"]) == 1 and after["attempts_used"] == 1
    assert len(after["events"]) == len(before["events"]) + 1


def test_history_cannot_be_rewritten(k, ready):
    k.fail_run(k.start_run(ready), Reason.CRASHED)
    for sql in ("UPDATE events SET actor = 'x'", "DELETE FROM events",
                "UPDATE runs SET outcome = 'submitted'", "DELETE FROM runs"):
        with pytest.raises(sqlite3.IntegrityError):
            k.store.db.execute(sql)


def test_records_survive_restart(tmp_path, k, ready):
    run = k.start_run(ready)
    k.store.close()
    k.store = Kernel(tmp_path / "k.db").store
    assert state(k, ready) == State.RUNNING
    k.submit(run, {"summary": "好"})
    assert json.dumps(k.task(ready), ensure_ascii=False)


def tiers(k, task):
    t = k.task(task)
    return t["lead_tier"], t["worker_tier"]


def models(k, task):
    return [(r["lead_model"], r["worker_model"]) for r in k.task(task)["runs"]]


def test_tiers_default_to_the_profile_and_can_be_chosen(k):
    for profile in (p for p in PROFILES if p != "front"):
        assert tiers(k, k.create_project("x", 1, profile)) == ("strong", "standard")
    task = k.create_project("x", 1, lead_tier="light", worker_tier="strong")
    assert tiers(k, task) == ("light", "strong")


@pytest.mark.parametrize("bad", ["opus", "", "claude-opus-5-6", 1, [], {}, True])
@pytest.mark.parametrize("field", ["lead_tier", "worker_tier"])
def test_tiers_outside_the_profile_are_rejected(k, ready, field, bad):
    with pytest.raises(ValueError):
        k.create_project("x", 1, **{field: bad})
    k.fail_run(k.start_run(ready), Reason.MODEL_REFUSED)
    before = k.task(ready)
    with pytest.raises(ValueError):
        k.reopen(ready, **{field: bad})
    assert k.task(ready) == before and len(k.tasks()) == 1


def test_reopen_can_change_tiers_without_rewriting_old_runs(k, ready):
    first = k.start_run(ready)
    k.ask(first, "?")
    k.answer(ready, "好")
    assert k.start_run(ready) == first
    k.fail_run(first, Reason.MODEL_REFUSED)
    old = (TIERS["strong"], TIERS["standard"])
    assert models(k, ready) == [old]

    k.reopen(ready, worker_tier="light")
    assert tiers(k, ready) == ("strong", "light")
    data = k.task(ready)["events"][-1]["data"]
    assert (data["lead_tier"], data["worker_tier"]) == ("strong", "light")
    k.start_run(ready)
    assert models(k, ready) == [old, (TIERS["strong"], TIERS["light"])]


@pytest.mark.parametrize("version", [0, 1, 2, 3, 10])
def test_database_of_another_version_is_refused_untouched(tmp_path, version):
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE tasks (id INTEGER PRIMARY KEY)")
    db.execute(f"PRAGMA user_version = {version}")
    db.commit()
    db.close()
    before = path.read_bytes()
    with pytest.raises(SchemaMismatch):
        Kernel(path)
    assert path.read_bytes() == before


def test_empty_database_file_is_initialised(tmp_path):
    path = tmp_path / "empty.db"
    path.touch()
    kernel = Kernel(path)
    assert kernel.store.db.execute("PRAGMA user_version").fetchone()[0] == 9
    kernel.store.close()
