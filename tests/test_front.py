"""前台内核：真实的内核应用和调度器，配假的沙箱服务、记忆服务、LLM Proxy 和 harness。"""

import asyncio
import contextlib
import json
import sqlite3
from contextlib import asynccontextmanager

import aiohttp
import pytest
from aiohttp.test_utils import TestServer

from agent_ensemble import gateway
from agent_ensemble.harness.run import load_packet
from agent_ensemble.kernel import server
from agent_ensemble.kernel import store as storing
from agent_ensemble.kernel.dispatcher import Config
from agent_ensemble.kernel.kernel import Conflict, Kernel, NotFound
from agent_ensemble.kernel.proxy import Proxy as Client
from agent_ensemble.kernel.proxy import ServiceError
from agent_ensemble.kernel.states import Actor, IllegalTransition, Reason, State
from test_dispatcher import HUMAN, SUBMIT, Harness, World, auth, idle_script, no_internal_errors, run  # noqa: F401
from test_draft import GOOD, Drafting, reply

USD = 1_000_000
HUMAN_ONLY = {"goal": "g", "acceptance": [{"id": "a", "kind": "human", "description": "d"}]}
CHECKED = {"goal": "g", "acceptance": [
    {"id": "p", "kind": "program", "description": "p", "command": "x"},
    {"id": "h", "kind": "human", "description": "h"}]}


@pytest.fixture
def k(tmp_path):
    kernel = Kernel(tmp_path / "k.db")
    yield kernel
    kernel.store.close()


def chat(k, budget=10 * USD, **kw):
    return k.create_chat("做个小游戏", budget, **kw)


def turn(k, root, text="你好"):
    """人发一条消息并开始执行，返回 Run 编号。"""
    k.message(root, text)
    return k.start_run(root)


def answer_all(k, run_id, root, text="好的"):
    return k.reply(run_id, text, k.pending(root)[-1]["id"])


def state(k, task):
    return k.task(task)["state"]


def notices(k, root):
    return [(m["data"]["task_id"], m["data"]["kind"]) for m in k.messages(root) if m["role"] == "system"]


def approve(k, task, contract=HUMAN_ONLY):
    k.approve(task, k.set_contract(task, contract))


# ---- 库 ----


def make_v5(path):
    """v6 只比 v5 多一张 messages 表和 projects.tenant_id。"""
    k = Kernel(path)
    task = k.create_project("旧任务", USD)
    approve(k, task)
    k.start_run(task)
    k.store.close()
    db = sqlite3.connect(path)
    db.executescript("DROP TRIGGER messages_no_update; DROP TRIGGER messages_no_delete; DROP TABLE messages;"
                     "ALTER TABLE projects DROP COLUMN tenant_id; PRAGMA user_version = 5;")
    db.close()
    return task


def dump(path):
    db = sqlite3.connect(path)
    try:
        return db.execute("PRAGMA user_version").fetchone()[0], list(db.iterdump())
    finally:
        db.close()


def test_version_5_database_is_upgraded_atomically(tmp_path, monkeypatch):
    path = tmp_path / "k.db"
    task = make_v5(path)
    before = dump(path)
    monkeypatch.setattr(storing, "SCHEMA", storing.SCHEMA + "SELECT * FROM no_such_table;")
    with pytest.raises(sqlite3.OperationalError):
        Kernel(path)
    assert dump(path) == before and before[0] == 5
    monkeypatch.undo()
    for _ in range(2):  # 升级后能再次打开
        k = Kernel(path)
        assert k.store.db.execute("PRAGMA user_version").fetchone()[0] == 6
        k.owned("local", task)
        assert k.task(task)["runs"] and [t["id"] for t in k.tasks("local")] == [task]
        k.store.close()


def test_messages_are_append_only(k):
    root = chat(k)
    k.message(root, "a")
    for sql in ("UPDATE messages SET text = 'x'", "DELETE FROM messages"):
        with pytest.raises(sqlite3.IntegrityError):
            k.store.db.execute(sql)


# ---- 建 project、状态机 ----


def test_create_chat(k):
    root = k.create_chat("名称\n第二行", 5 * USD, lead_tier="light")
    t = k.task(root)
    assert (t["state"], t["profile"], t["timeout_s"], t["max_attempts"], t["parent_id"]) == (
        "waiting", "front", 600, 3, None)
    assert (t["lead_tier"], t["worker_tier"]) == ("light", "standard")
    assert t["contract"]["goal"] == "名称\n第二行" and [i["kind"] for i in t["contract"]["acceptance"]] == ["human"]
    for bad in (lambda: k.create_chat(" ", USD), lambda: k.create_chat("x", 0),
                lambda: k.create_project("x", USD, "front")):
        with pytest.raises(ValueError):
            bad()
    with pytest.raises(ValueError):
        k.propose(turn(k, root), "g", "front", USD)


def test_front_only_transitions_are_refused_for_other_tasks(k):
    task = k.create_project("x", USD)
    approve(k, task)
    k.ask(k.start_run(task), "?")
    for target, actor in ((State.READY, Actor.SCHEDULER), (State.DONE, Actor.HUMAN)):
        with pytest.raises(IllegalTransition), k.store.write() as db:
            k._move(db, k._task(db, task), target, actor)
    other = k.create_project("y", USD)
    with pytest.raises(IllegalTransition), k.store.write() as db:
        k._move(db, k._task(db, other), State.CANCELLED, Actor.SCHEDULER)
    for operation in (lambda: k.close(task), lambda: k.message(task, "a"), lambda: k.raise_budget(task, 2 * USD)):
        with pytest.raises(Conflict):
            operation()
    assert state(k, task) == "waiting"


def test_front_task_refuses_ordinary_operations(k):
    root = chat(k)
    run_id = turn(k, root)
    for operation in (lambda: k.submit(run_id, {}), lambda: k.ask(run_id, "?"), lambda: k.answer(root, "a"),
                      lambda: k.approve(root, 1), lambda: k.approvable(root, 1),
                      lambda: k.set_contract(root, HUMAN_ONLY), lambda: k.set_input(root, "0", 1, 1, []),
                      lambda: k.review(root, run_id, {"close": True})):
        with pytest.raises(Conflict):
            operation()
    assert state(k, root) == "running" and k.task(root)["contract_version"] == 1


def test_ordinary_run_cannot_use_front_operations(k):
    task = k.create_project("x", USD)
    approve(k, task)
    run_id = k.start_run(task)
    for operation in (lambda: k.reply(run_id, "a", 1), lambda: k.propose(run_id, "g", "coding", 1),
                      lambda: k.redraft(run_id, task, "f")):
        with pytest.raises(Conflict):
            operation()


# ---- 消息 ----


def test_messages_and_replies(k):
    root = chat(k)
    for bad in ("", "  ", "x" * 20001, "\ud800", 1):
        with pytest.raises(ValueError):
            k.message(root, bad)
    first = k.message(root, "x" * 20000)
    assert state(k, root) == "ready"
    run_id = k.start_run(root)
    second = k.message(root, "再说一句")  # 回复期间来的新消息
    assert state(k, root) == "running"
    assert k.reply(run_id, "答一", first) is True
    assert state(k, root) == "running" and [m["id"] for m in k.pending(root)] == [second]
    for upto in (first, 999, True):
        with pytest.raises(ValueError):
            k.reply(run_id, "x", upto)
    assert k.reply(run_id, "答二", second) is False
    assert state(k, root) == "waiting" and not k.pending(root) and not k.run(run_id)["ended_at"]
    assert [m["role"] for m in k.messages(root)] == ["human", "human", "front", "front"]
    assert k.messages(root, after=second)[0]["upto"] == first
    with pytest.raises(Conflict):
        k.reply(run_id, "x", second)
    k.message(root, "c")
    assert k.start_run(root) == run_id  # 容器还在就沿用


def test_crash_keeps_pending_and_failed_front_resumes_on_message(k):
    root = chat(k)
    k.message(root, "a")
    for attempt in range(3):
        run_id = k.start_run(root)
        assert [m["text"] for m in k.pending(root)] == ["a"]
        result = k.fail_run(run_id, Reason.CRASHED)
        assert result == (State.FAILED if attempt == 2 else State.READY)
    k.message(root, "b")
    assert (state(k, root), k.task(root)["attempts_used"]) == ("ready", 0)
    assert [m["text"] for m in k.pending(root)] == ["a", "b"]


def test_reply_resets_attempts_but_resumed_runs_still_have_a_limit(k):
    root = chat(k)
    run_id = turn(k, root)
    answer_all(k, run_id, root)
    assert k.task(root)["attempts_used"] == 0
    k.message(root, "b")
    assert k.start_run(root) == run_id and k.task(root)["attempts_used"] == 1
    results = [k.fail_run(run_id, Reason.CRASHED)]
    while results[-1] is State.READY:
        results.append(k.fail_run(k.start_run(root), Reason.CRASHED))
    assert len(results) == 3


def test_budget_exhaustion_needs_a_higher_total(k):
    root = chat(k, USD)
    k.fail_run(turn(k, root), Reason.BUDGET_EXHAUSTED)
    with pytest.raises(Conflict, match="总预算"):
        k.message(root, "a")
    with pytest.raises(ValueError):
        k.raise_budget(root, USD - 1)
    k.raise_budget(root, 2 * USD)
    t = k.task(root)
    assert (t["state"], t["budget_micros"], t["attempts_used"]) == ("ready", 2 * USD, 0)
    assert any(e["kind"] == "budget" for e in t["events"]) and k.pending(root)


# ---- 派生和预算 ----


def test_propose_limits_and_budget(k):
    root = chat(k, 10 * USD)
    run_id = turn(k, root)
    k.record_spent(root, USD)
    with pytest.raises(ValueError, match="还剩"):
        k.propose(run_id, "g", "coding", 9 * USD + 1)
    children = [k.propose(run_id, f"目标{i}", "web", USD, lead_tier="light") for i in range(5)]
    with pytest.raises(Conflict):
        k.propose(run_id, "g", "coding", 1)
    t = k.task(children[0])
    assert (t["state"], t["parent_id"], t["project_id"], t["max_attempts"], t["timeout_s"], t["lead_tier"]) == (
        "proposed", root, k.task(root)["project_id"], 3, 3600, "light")
    assert t["contract"]["goal"] == "目标0" and t["events"][0]["actor"] == "run"
    assert k.committed(root) == 5 * USD and k.cap(root) == 5 * USD


def test_unused_budget_returns_and_overspending_counts(k):
    root = chat(k, 10 * USD)
    run_id = turn(k, root)
    a, b = k.propose(run_id, "a", "coding", 4 * USD), k.propose(run_id, "b", "coding", 2 * USD)
    approve(k, a)
    k.record_spent(a, 5 * USD)  # 超出自己的预算
    assert k.committed(root) == 7 * USD
    k.cancel(b)
    assert k.committed(root) == 5 * USD
    child_run = k.start_run(a)
    k.fail_run(child_run, Reason.MODEL_REFUSED)
    assert k.committed(root) == 5 * USD
    k.record_spent(a, 20 * USD)
    assert k.cap(root) == 0


def test_reopening_a_child_is_limited_by_the_project(k):
    root = chat(k, 10 * USD)
    run_id = turn(k, root)
    a, b = k.propose(run_id, "a", "coding", 4 * USD), k.propose(run_id, "b", "coding", 4 * USD)
    approve(k, a)
    k.record_spent(a, USD)
    k.fail_run(k.start_run(a), Reason.MODEL_REFUSED)
    k.record_spent(root, USD)
    for operation in (k.reopen, k.reopenable):
        with pytest.raises(ValueError, match="5.000000"):
            operation(a, budget_micros=5 * USD + 1)
    k.reopen(a, budget_micros=5 * USD)
    assert k.cap(root) == USD and state(k, b) == "proposed"


def test_withdraw_only_own_fresh_children(k):
    root = chat(k)
    run_id = turn(k, root)
    child = k.propose(run_id, "g", "coding", USD)
    k.fail_run(run_id, Reason.CRASHED)
    other = k.start_run(root)
    with pytest.raises(Conflict):
        k.withdraw(other, child)
    k.withdraw(run_id, child)  # 派生它的 Run 结束了也能撤
    assert state(k, child) == "cancelled" and k.committed(root) == 0
    approved = k.propose(other, "g", "coding", USD)
    approve(k, approved)
    with pytest.raises(Conflict):
        k.withdraw(other, approved)
    with pytest.raises(Conflict):
        k.withdraw(other, root)


# ---- 通知、结束、取消 ----


def test_child_progress_wakes_the_front(k):
    root = chat(k, 20 * USD)
    run_id = turn(k, root)
    child = k.propose(run_id, "g", "coding", USD)
    bad = k.propose(run_id, "g2", "coding", USD)
    answer_all(k, run_id, root)

    def woken(kind, task=child):
        assert notices(k, root)[-1] == (task, kind) and state(k, root) == "ready"
        assert k.task(root)["events"][-1]["actor"] == "scheduler"
        answer_all(k, k.start_run(root), root)
        assert state(k, root) == "waiting"

    version = k.set_contract(child, CHECKED, drafted_from=1, model="m", questions=["用什么？" + "长" * 3000])
    assert len(k.messages(root)[-1]["data"]["questions"][0]) < 2100
    woken("drafted")
    k.draft_failed(bad, 1, 0, "坏了")
    woken("draft_failed", bad)
    k.approve(child, version)
    child_run = k.start_run(child)
    k.ask(child_run, "问" * 3000)
    assert len(k.messages(root)[-1]["data"]["question"]) < 2100 and "问问" not in k.messages(root)[-1]["text"]
    woken("question")
    k.answer(child, "a")
    k.start_run(child)
    k.submit(child_run, {"summary": "s"})
    k.record_checks(child_run, {"p": True})
    woken("review")
    k.review(child, child_run, {"h": False}, "不行")  # 可重试的失败不通知
    assert state(k, child) == "ready" and state(k, root) == "waiting"
    child_run = k.start_run(child)
    k.submit(child_run, {})
    k.record_checks(child_run, {"p": True})
    woken("review")
    k.review(child, child_run, {"h": True})
    woken("done")

    approve(k, bad)
    before = len(k.messages(root))
    k.fail_run(k.start_run(bad), Reason.CRASHED)
    assert len(k.messages(root)) == before
    k.fail_run(k.start_run(bad), Reason.MODEL_REFUSED)
    woken("failed", bad)
    k.reopen(bad)
    k.cancel(bad)  # 取消只存消息，不唤醒
    assert notices(k, root)[-1] == (bad, "cancelled") and state(k, root) == "waiting"


def test_close_and_cancel_cascade(k):
    root = chat(k)
    run_id = turn(k, root)
    a, b = k.propose(run_id, "a", "coding", USD), k.propose(run_id, "b", "coding", USD)
    with pytest.raises(Conflict):  # 执行中不能结束
        k.close(root)
    answer_all(k, run_id, root)
    with pytest.raises(Conflict, match=f"{a}、{b}"):
        k.close(root)
    approve(k, a)
    k.fail_run(k.start_run(a), Reason.MODEL_REFUSED)
    answer_all(k, k.start_run(root), root)
    k.cancel(b)
    k.close(root)
    assert state(k, root) == "done" and k.run(run_id)["outcome"] == "released"
    with pytest.raises(Conflict):
        k.reopen(a)  # project 结束后不能再花钱
    with pytest.raises(Conflict):
        k.message(root, "x")

    root = chat(k)
    run_id = turn(k, root)
    a, b, c = (k.propose(run_id, x, "coding", USD) for x in "abc")
    approve(k, a)
    approve(k, b)
    a_run = k.start_run(a)
    k.fail_run(k.start_run(b), Reason.MODEL_REFUSED)
    before = len(k.messages(root))
    k.cancel(root)
    assert [state(k, t) for t in (root, a, b, c)] == ["cancelled", "cancelled", "failed", "cancelled"]
    assert k.run(a_run)["outcome"] == k.run(run_id)["outcome"] == "cancelled"
    assert len(k.messages(root)) == before


def test_undrafted_is_decided_by_records_only(k):
    root = chat(k)
    run_id = turn(k, root)
    child = k.propose(run_id, "g", "coding", USD)
    due = lambda: [(i["task_id"], i["feedback"]) for i in k.undrafted()]  # noqa: E731
    assert due() == [(child, "")]
    k.draft_failed(child, 1, 0, "x")
    assert due() == []
    k.redraft(run_id, child, "改一下")
    assert due() == [(child, "改一下")]
    request = k.draft_request(child)
    k.redraft(run_id, child, "再改")  # 起草期间的新请求不能丢
    k.set_contract(child, HUMAN_ONLY, drafted_from=1, model="m", request=request)
    assert due() == [(child, "再改")]
    k.set_contract(child, HUMAN_ONLY)  # 人改过，请求作废
    assert due() == []
    other = k.propose(run_id, "g", "coding", USD)
    k.set_contract(other, HUMAN_ONLY)
    assert due() == []


def test_tenants_do_not_see_each_other(k):
    mine, theirs = chat(k), chat(k, tenant="other")
    plain = k.create_project("x", USD, tenant="other")
    assert [t["id"] for t in k.tasks("local")] == [mine]
    assert [t["id"] for t in k.tasks("other")] == [theirs, plain]
    assert len(k.tasks()) == 3
    for task, tenant in ((theirs, "local"), (mine, "other"), (99, "local")):
        with pytest.raises(NotFound) as e:
            k.owned(tenant, task)
        assert str(e.value) == f"没有任务 {task}"


# ---- 加上调度器和接口 ----


class FrontProxy(Drafting):
    async def messages(self, request):
        if not self.replies:
            self.replies.append(reply({**GOOD, "questions": ["要不要音效？"]}))
        return await super().messages(request)


class FrontWorld(World):
    def __init__(self, home, **config):
        super().__init__(home, **{"retry_max": 0.05, "timeout": 2, "create_timeout": 2, "delete_timeout": 2,
                                  **config})
        self.proxy = FrontProxy()
        self.sb.script = idle_script

    def chat(self, budget=10 * USD):
        return self.kernel.create_chat("聊", budget)

    def say(self, root, text="你好"):
        self.kernel.message(root, text)
        self.d.wake.set()

    def live(self, task):
        return next((live for live in self.d.lives.values() if live.task_id == task), None)

    async def front(self, root, text="你好"):
        """发消息，等这个前台的 harness 起来，返回 (harness, Run 编号)。"""
        self.say(root, text)
        await self.until(lambda: self.live(root) and self.live(root).harness_id
                         and self.task(root)["state"] == State.RUNNING)
        live = self.live(root)
        packet = next(p for p in reversed(self.sb.packets) if p["run_id"] == live.name)
        return Harness(self.session, packet), live.run_id

    def cap_of(self, root):
        return self.proxy.keys[self.key(root)]["max_budget"]

    async def request(self, method, path, **kw):
        async with self.session.request(method, self.url + path, headers=auth(HUMAN), **kw) as r:
            return r.status, await r.json()


@asynccontextmanager
async def front_world(home, **config):
    w = FrontWorld(home, **config)
    await w.open()
    try:
        async with aiohttp.ClientSession() as w.session:
            yield w
    finally:
        await w.close()


async def say_reply(h, text="好的"):
    status, body = await h.call("GET", "/v1/run/messages", params={"wait": "2"})
    assert status == 200 and body["messages"], body
    return await h.call("POST", "/v1/run/reply", json={"text": text, "upto": body["messages"][-1]["id"]})


async def propose(h, budget=USD, **extra):
    return await h.call("POST", "/v1/run/propose",
                        json={"goal": "写 add", "profile": "coding", "budget_micros": budget, **extra})


def test_front_runs_without_a_sandbox_and_talks(tmp_path):
    async def main():
        async with front_world(tmp_path) as w:
            root = w.chat()
            assert w.d.waiting_for(w.task(root)) == "等你发消息"
            h, run_id = await w.front(root)
            packet = h.packet
            assert load_packet(json.dumps(packet).encode()) == packet and packet["profile"] == "front"
            assert not {"sandbox", "input", "history"} & set(packet) and w.mem.previous[packet["run_id"]] == []
            assert packet["model"]["key"] == w.key(root) and w.cap_of(root) == 10
            assert not w.sb.bodies and not w.sb.boxes and packet["memory"]["token"]
            assert (await h.submit())[0] == 409
            assert (await h.call("POST", "/v1/run/ask", json={"question": "?"}))[0] == 409

            status, body = await h.call("GET", "/v1/run/messages")
            assert status == 200 and [m["text"] for m in body["messages"]] == ["你好"]
            assert set(body["messages"][0]) == {"id", "role", "text", "data", "at"}
            w.say(root, "还有")
            upto = body["messages"][0]["id"]
            status, body = await h.call("POST", "/v1/run/reply",
                                        json={"text": f"密钥是 {packet['kernel']['token']}", "upto": upto})
            assert (status, body) == (200, {"pending": True})
            assert packet["kernel"]["token"] not in w.kernel.messages(root)[-1]["text"]
            assert (await say_reply(h))[1] == {"pending": False}
            assert w.task(root)["state"] == State.WAITING and w.d.waiting_for(w.task(root)) == "等你发消息"
            # 等待中的长轮询超时返回空
            assert (await h.call("GET", "/v1/run/messages", params={"wait": "0.1"}))[1] == {"messages": []}
            # 容器还在，新消息由同一个 Run 接着处理
            w.say(root, "第三句")
            status, body = await h.call("GET", "/v1/run/messages", params={"wait": "2"})
            assert [m["text"] for m in body["messages"]] == ["第三句"] and len(w.sb.packets) == 1
            for bad in ({"text": 1, "upto": 1}, {"text": "a", "upto": "1"}, {"text": "a"}):
                assert (await h.call("POST", "/v1/run/reply", json=bad))[0] == 400
            w.kernel.cancel(root)
            w.d.wake.set()
            await w.until(w.clean)

    run(main())


def test_ordinary_run_gets_refused_on_front_endpoints(tmp_path):
    async def main():
        async with front_world(tmp_path) as w:
            task = w.new()
            await w.until(lambda: w.sb.packets)
            h = Harness(w.session, w.sb.packets[0])
            for method, path, body in (
                    ("GET", "messages", None), ("POST", "reply", {"text": "a", "upto": 1}),
                    ("POST", "propose", {"goal": "g", "profile": "coding", "budget_micros": 1}),
                    ("GET", "tasks", None), ("GET", f"tasks/{task}", None),
                    ("POST", f"tasks/{task}/redraft", {"feedback": "f"})):
                status, reply_ = await h.call(method, f"/v1/run/{path}", json=body)
                assert status in (404, 409), (path, reply_)
            assert len(w.kernel.tasks()) == 1

    run(main())


def test_idle_front_is_released_and_resumes_with_a_new_run(tmp_path):
    async def main():
        async with front_world(tmp_path, front_idle=0.3) as w:
            root = w.chat()
            h, first = await w.front(root)
            await say_reply(h)
            await w.until(lambda: w.kernel.run(first)["outcome"] == "released")
            await w.until(w.clean)
            assert w.task(root)["state"] == State.WAITING
            session, name = h.packet["session"], h.packet["run_id"]
            h, second = await w.front(root, "又来了")
            assert h.packet["session"] == session and w.mem.previous[h.packet["run_id"]] == [name]
            assert second != first and w.proxy.enabled() == [w.key(root)]
            assert [m["text"] for m in w.kernel.pending(root)] == ["又来了"]

    run(main())


def test_unanswered_messages_reach_the_next_run(tmp_path):
    async def main():
        async with front_world(tmp_path) as w:
            root = w.chat()
            _, first = await w.front(root, "别丢了")
            await w.shutdown()
            await w.boot()
            await w.until(lambda: len(w.sb.packets) == 2)
            h = Harness(w.session, w.sb.packets[1])
            status, body = await h.call("GET", "/v1/run/messages")
            assert [m["text"] for m in body["messages"]] == ["别丢了"]
            assert w.kernel.run(first)["outcome"] == "failed"

    run(main())


def test_slots_are_counted_separately(tmp_path):
    async def main():
        async with front_world(tmp_path, max_runs=1, max_fronts=1) as w:
            a, b = w.chat(), w.chat()
            busy = w.new()
            await w.state(busy, State.RUNNING)
            queued = w.new()
            h, _ = await w.front(a)  # 任务名额满了，前台照样能开
            w.say(b)
            await asyncio.sleep(0.15)
            assert w.task(b)["state"] == State.READY and w.task(queued)["state"] == State.READY
            assert "1 个前台" in w.d.waiting_for(w.task(b)) and "1 个 Run" in w.d.waiting_for(w.task(queued))
            await say_reply(h)  # a 进入等待，不再占名额
            await w.state(b, State.RUNNING)
            w.say(a)
            await asyncio.sleep(0.15)
            assert w.task(a)["state"] == State.READY and "前台" in w.d.waiting_for(w.task(a))
            w.kernel.cancel(busy)  # 前台满了，任务照样能开
            await w.state(queued, State.RUNNING)

    run(main())


def test_front_timeout_only_counts_the_current_turn(tmp_path):
    async def main():
        async with front_world(tmp_path) as w:
            root = w.chat()
            with w.kernel.store.write() as db:
                db.execute("UPDATE tasks SET timeout_s = 1 WHERE id = ?", (root,))
            h, run_id = await w.front(root)
            await say_reply(h)
            await asyncio.sleep(1.2)
            w.say(root, "再来")
            await w.state(root, State.RUNNING)
            await asyncio.sleep(0.2)
            assert not w.kernel.run(run_id)["ended_at"]
            await w.until(lambda: w.kernel.run(run_id)["ended_at"])
            assert w.kernel.run(run_id)["reason"] == "timeout"

    run(main())


def test_propose_lowers_the_cap_and_child_is_drafted(tmp_path):
    async def main():
        async with front_world(tmp_path) as w:
            root = w.chat()
            h, _ = await w.front(root)
            w.proxy.keys[w.key(root)]["spend"] = 0.5
            status, body = await propose(h, 3 * USD, lead_tier="light")
            assert status == 200, body
            child = body["task_id"]
            assert w.cap_of(root) == 7 and w.task(root)["spent_micros"] == USD // 2
            assert (await h.call("GET", "/v1/run/budget"))[1] == {
                "budget_micros": 7 * USD, "spent_micros": USD // 2}
            await w.until(lambda: w.task(child)["contract_version"] == 2)
            assert notices(w.kernel, root) == [(child, "drafted")]
            assert w.kernel.messages(root)[-1]["data"]["questions"] == ["要不要音效？"]

            status, body = await h.call("GET", "/v1/run/tasks")
            assert [t["id"] for t in body["tasks"]] == [child] and body["tasks"][0]["budget_micros"] == 3 * USD
            status, body = await h.call("GET", f"/v1/run/tasks/{child}")
            assert status == 200 and body["goal"] == GOOD["goal"] and body["acceptance"] == GOOD["acceptance"]
            assert "check_files" not in str(body) and body["delivery"] is None and body["checks"] is None
            foreign = w.kernel.create_project("x", USD)
            for other in (foreign, root, 999):
                assert (await h.call("GET", f"/v1/run/tasks/{other}"))[0] == 404
                assert (await h.call("POST", f"/v1/run/tasks/{other}/redraft", json={"feedback": "f"}))[0] == 404

            w.proxy.replies = [reply({**GOOD, "goal": "改过的"})]
            assert (await h.call("POST", f"/v1/run/tasks/{child}/redraft", json={"feedback": "加音效"}))[0] == 200
            await w.until(lambda: w.task(child)["contract"]["goal"] == "改过的")
            assert "加音效" in w.proxy.asked[-1]["messages"][0]["content"]
            asked = len(w.proxy.asked)
            await asyncio.sleep(0.15)
            assert len(w.proxy.asked) == asked  # 起草过就不再起草

            # 提问、交付、程序项结果都能看到
            w.kernel.approve(child, w.kernel.set_contract(child, CHECKED))
            await w.state(child, State.RUNNING)
            child_run = w.kernel.open_runs()[-1]["id"]
            w.kernel.ask(child_run, "哪种？")
            w.kernel.answer(child, "甲")
            w.kernel.start_run(child)
            w.kernel.submit(child_run, {"summary": "好了", "known_issues": [], "artifacts": []})
            w.kernel.record_checks(child_run, {"p": True})
            w.kernel.review(child, child_run, {"h": True})
            status, body = await h.call("GET", f"/v1/run/tasks/{child}")
            assert body["delivery"]["summary"] == "好了" and body["checks"]["results"] == {"p": True}
            assert body["question"] == {"question": "哪种？", "answer": "甲"}
            await w.until(lambda: w.cap_of(root) == 10)  # 没花的钱退回来

    run(main())


@pytest.mark.parametrize("broken", [False, True])
def test_draft_cost_is_recorded_before_the_front_is_told(tmp_path, monkeypatch, broken):
    async def main():
        async with front_world(tmp_path) as w:
            w.proxy.gate = asyncio.Event()
            root = w.chat()
            h, _ = await w.front(root)
            child = (await propose(h, USD))[1]["task_id"]
            await w.until(lambda: w.proxy.asked)
            w.proxy.keys[w.key(child)]["spend"] = 0.2
            if broken:  # 读不到花费不影响起草
                async def fail(self, task):
                    raise ServiceError("坏了")
                monkeypatch.setattr(Client, "spent", fail)
            save, seen = w.kernel.set_contract, []
            monkeypatch.setattr(w.kernel, "set_contract", lambda task, *a, **k: (
                seen.append(w.task(task)["spent_micros"]), save(task, *a, **k))[1])
            w.proxy.gate.set()
            await w.until(lambda: w.task(child)["contract_version"] == 2)
            assert seen == [0 if broken else USD // 5]

    run(main())


@pytest.mark.parametrize("fault", ["update_key", "key_info", "lost_update", "overspent"])
def test_propose_rolls_back(tmp_path, fault):
    async def main():
        async with front_world(tmp_path, spend_interval=60) as w:
            root = w.chat()
            h, _ = await w.front(root)
            await asyncio.sleep(0.1)
            if fault == "overspent":
                w.proxy.keys[w.key(root)]["spend"] = 8.0
            else:
                w.proxy.faults["update_key" if fault == "lost_update" else fault] = [
                    "lost" if fault == "lost_update" else "fail"]
            status, body = await propose(h, 3 * USD)
            if fault == "overspent":
                assert status == 400 and "已花" in body["error"], body
            else:
                assert status == 503, body
            (child,) = [t for t in w.kernel.tasks() if t["parent_id"] == root]
            assert child["state"] == State.CANCELLED and w.kernel.committed(root) == 0
            await w.until(lambda: w.cap_of(root) == 10)
            assert not w.proxy.asked

    run(main())


def test_abandoned_propose_request_still_settles(tmp_path):
    async def main():
        async with front_world(tmp_path) as w:
            root = w.chat()
            await w.front(root)
            w.proxy.faults["update_key"] = ["late"]
            request = asyncio.create_task(w.d.propose(w.live(root), goal="g", profile="coding",
                                                      budget_micros=3 * USD))
            await w.until(lambda: w.d.proposing)
            request.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await request
            await w.until(lambda: not w.d.proposals)
            assert w.cap_of(root) == 7 and w.kernel.committed(root) == 3 * USD

    run(main())


def test_child_waits_until_the_front_cap_is_lowered(tmp_path):
    async def main():
        async with front_world(tmp_path) as w:
            root = w.chat()
            h, _ = await w.front(root)
            status, body = await propose(h, 2 * USD)
            child = body["task_id"]
            await w.until(lambda: w.task(child)["contract_version"] == 2)
            w.kernel.approve(child, w.kernel.set_contract(child, HUMAN_ONLY))
            await w.state(child, State.RUNNING)
            w.kernel.fail_run(w.kernel.open_runs()[-1]["id"], Reason.MODEL_REFUSED)
            await w.until(lambda: w.task(child)["state"] == State.FAILED and w.cap_of(root) == 10)
            await w.until(lambda: not w.live(child))
            w.proxy.faults["update_key"] = ["fail"] * 10_000
            w.kernel.reopen(child, budget_micros=4 * USD)
            w.d.wake.set()
            await asyncio.sleep(0.2)
            assert w.task(child)["state"] == State.READY and "额度上限" in w.d.waiting_for(w.task(child))
            w.proxy.faults["update_key"] = []
            await w.state(child, State.RUNNING)
            assert w.cap_of(root) == 6

    run(main())


def test_front_with_nothing_left_is_stopped_and_blocked(tmp_path):
    async def main():
        async with front_world(tmp_path) as w:
            root = w.chat(2 * USD)
            h, run_id = await w.front(root)
            status, body = await propose(h, 2 * USD)
            assert status == 400, body  # 前台一分钱不剩的派生不收
            status, body = await propose(h, USD)
            assert status == 200, body
            w.kernel.record_spent(body["task_id"], 3 * USD)
            w.d.wake.set()
            await w.state(root, State.FAILED)
            assert w.task(root)["reason"] == "budget_exhausted"
            await w.until(lambda: not w.live(root) and w.key(root) not in w.proxy.enabled())
            w.kernel.raise_budget(root, 3 * USD)  # 子任务仍占满
            w.d.wake.set()
            await w.state(root, State.FAILED)
            await w.until(lambda: not w.live(root))
            assert w.key(root) not in w.proxy.enabled()
            w.kernel.raise_budget(root, 10 * USD)
            w.d.wake.set()
            await w.state(root, State.RUNNING)

    run(main())


def test_cancel_cascades_to_running_children(tmp_path):
    async def main():
        async with front_world(tmp_path) as w:
            root = w.chat()
            h, _ = await w.front(root)
            child = (await propose(h))[1]["task_id"]
            await w.until(lambda: w.task(child)["contract_version"] == 2)
            w.kernel.approve(child, w.kernel.set_contract(child, HUMAN_ONLY))
            await w.state(child, State.RUNNING)
            assert (await w.request("POST", f"/v1/tasks/{root}/cancel", json={}))[0] == 200
            await w.until(w.clean)
            assert w.task(child)["state"] == State.CANCELLED

    run(main())


def test_failed_draft_is_not_retried_and_restart_resumes_drafting(tmp_path):
    async def main():
        async with front_world(tmp_path) as w:
            root = w.chat()
            h, run_id = await w.front(root)
            w.proxy.replies = [(500, {})]
            bad = (await propose(h))[1]["task_id"]
            await w.until(lambda: notices(w.kernel, root) == [(bad, "draft_failed")])
            assert "500" in w.kernel.messages(root)[-1]["data"]["error"]
            await asyncio.sleep(0.15)
            assert len(w.proxy.asked) == 1

            # 一个起草卡住时别的照常
            w.proxy.gate = asyncio.Event()
            stuck = (await propose(h))[1]["task_id"]
            await w.until(lambda: len(w.proxy.asked) == 2)
            held, w.proxy.gate = w.proxy.gate, None
            other = (await propose(h))[1]["task_id"]
            await w.until(lambda: w.task(other)["contract_version"] == 2)
            assert w.task(stuck)["contract_version"] == 1
            status, body = await w.request("POST", f"/v1/tasks/{stuck}/draft", json={"version": 1})
            assert status == 409 and "正在起草" in body["error"], body
            await w.shutdown()
            held.set()
            await w.boot()
            await w.until(lambda: w.task(stuck)["contract_version"] == 2)
            assert w.task(bad)["contract_version"] == 1

    run(main())


@pytest.mark.parametrize("change", ["edit", "cancel"])
def test_human_changes_win_over_auto_drafting(tmp_path, change):
    async def main():
        async with front_world(tmp_path) as w:
            root = w.chat()
            h, _ = await w.front(root)
            w.proxy.gate = asyncio.Event()
            child = (await propose(h))[1]["task_id"]
            await w.until(lambda: w.proxy.asked)
            if change == "edit":
                w.kernel.set_contract(child, HUMAN_ONLY)
            else:
                w.kernel.cancel(child)
            w.proxy.gate.set()
            await w.until(lambda: not w.d.drafting)
            await asyncio.sleep(0.15)
            assert len(w.proxy.asked) == 1 and w.task(child)["contract"]["goal"] != GOOD["goal"]
            assert (child, "draft_failed") not in notices(w.kernel, root)

    run(main())


def test_project_api(tmp_path):
    async def main():
        async with front_world(tmp_path) as w:
            status, body = await w.request("POST", "/v1/projects", json={"name": "游戏", "budget_micros": 10 * USD})
            assert status == 200, body
            root = body["root"]["id"]
            assert body["root"]["waiting_for"] == "等你发消息" and body["tasks"] == []
            plain = w.kernel.create_project("x", USD)
            status, body = await w.request("GET", "/v1/projects")
            assert [p["id"] for p in body] == [root]
            assert (await w.request("GET", f"/v1/projects/{plain}"))[0] == 404
            path = f"/v1/projects/{root}"

            poll = asyncio.create_task(w.request("GET", path + "/messages", params={"wait": "5"}))
            await asyncio.sleep(0.05)
            status, body = await w.request("POST", path + "/messages", json={"text": "开始"})
            assert status == 200 and (await poll)[1]["messages"][0]["text"] == "开始"
            assert (await w.request("GET", path + "/messages", params={"after": str(body["id"])}))[1] == {
                "messages": []}
            assert (await w.request("GET", path + "/messages", params={"wait": "31"}))[0] == 400
            assert (await w.request("POST", path + "/messages", json={"text": ""}))[0] == 400

            await w.until(lambda: w.sb.packets and w.live(root).harness_id)
            h = Harness(w.session, next(p for p in w.sb.packets if p["profile"] == "front"))
            child = (await propose(h, 2 * USD))[1]["task_id"]
            w.proxy.keys[w.key(root)]["spend"] = 1.0
            await w.until(lambda: w.task(root)["spent_micros"] == USD and w.task(child)["contract_version"] == 2)
            status, body = await w.request("GET", path)
            assert (body["committed_micros"], body["cap_micros"], body["front_spent_micros"]) == (
                2 * USD, 8 * USD, USD)
            assert body["total_spent_micros"] == USD + body["tasks"][0]["spent_micros"]
            assert body["tasks"][0]["id"] == child and body["tasks"][0]["goal"]

            status, body = await w.request("POST", path + "/budget", json={"budget_micros": 12 * USD})
            assert status == 200 and body["cap_micros"] == 10 * USD
            await w.until(lambda: w.cap_of(root) == 10)
            assert (await w.request("POST", path + "/close", json={}))[0] == 409
            await say_reply(h)
            assert (await w.request("POST", f"/v1/tasks/{child}/cancel", json={}))[0] == 200
            await w.until(lambda: w.task(root)["state"] == State.WAITING)
            status, body = await w.request("POST", path + "/close", json={})
            assert status == 200 and body["root"]["state"] == "done", body
            await w.until(w.clean)
            await w.state(plain, State.PROPOSED)

    run(main())


def test_tenant_isolation_over_http(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "_tenant", lambda request: request.headers.get("X-Tenant", "local"))

    async def main():
        async with front_world(tmp_path) as w:
            async def as_(tenant, method, path, **kw):
                async with w.session.request(method, w.url + path, headers={**auth(HUMAN), "X-Tenant": tenant},
                                             **kw) as r:
                    return r.status, await r.json()

            ids = {}
            for tenant in ("甲".encode().hex(), "b"):
                status, body = await as_(tenant, "POST", "/v1/projects", json={"name": "n", "budget_micros": USD})
                status, task = await as_(tenant, "POST", "/v1/tasks", json={"goal": "g", "budget_micros": USD})
                ids[tenant] = body["root"]["id"], task["id"]
            (first, second) = ids
            for tenant, other in ((first, second), (second, first)):
                root, task = ids[other]
                assert [t["id"] for t in (await as_(tenant, "GET", "/v1/tasks"))[1]] == list(ids[tenant])
                assert [t["id"] for t in (await as_(tenant, "GET", "/v1/projects"))[1]] == [ids[tenant][0]]
                calls = [("GET", "/v1/projects/{}", None), ("GET", "/v1/projects/{}/messages", None),
                         ("POST", "/v1/projects/{}/messages", {"text": "a"}),
                         ("POST", "/v1/projects/{}/budget", {"budget_micros": 2 * USD}),
                         ("POST", "/v1/projects/{}/close", {}), ("GET", "/v1/tasks/{}", None),
                         ("PUT", "/v1/tasks/{}/contract", {"contract": HUMAN_ONLY}),
                         ("GET", "/v1/tasks/{}/input", None), ("PUT", "/v1/tasks/{}/input", {}),
                         ("POST", "/v1/tasks/{}/draft", {"version": 1}),
                         ("POST", "/v1/tasks/{}/approve", {"version": 1}),
                         ("POST", "/v1/tasks/{}/answer", {"text": "a"}), ("POST", "/v1/tasks/{}/cancel", {}),
                         ("POST", "/v1/tasks/{}/reopen", {}),
                         ("POST", "/v1/tasks/{}/review", {"run_id": 1, "results": {}})]
                for method, path, body in calls:
                    for target in (root, task):
                        status, reply_ = await as_(tenant, method, path.format(target), json=body)
                        assert (status, reply_) == (404, {"error": f"没有任务 {target}"}), (path, reply_)
            assert all(t["state"] in ("waiting", "proposed") for t in w.kernel.tasks())
            assert not w.kernel.messages(ids[first][0])

    run(main())


def test_environment_sets_front_slots(tmp_path):
    assert Config.from_env(tmp_path, {}).max_fronts == 4
    assert Config.from_env(tmp_path, {"ENS_MAX_FRONTS": "2"}).max_fronts == 2


def test_gateway_changes_only_the_cap_and_zero_means_nothing(tmp_path):
    async def main():
        (tmp_path / "proxy-admin-key").write_text("sk-admin")
        app = gateway.make_app("sk-admin", tmp_path / "gateway.db", "http://127.0.0.1:9")
        async with TestServer(app) as up, aiohttp.ClientSession() as session:
            client = Client(str(up.make_url("")), tmp_path, "i")
            client.session = session
            await client.enable({"id": 1, "budget_micros": USD}, ["claude-opus-5-6"], 300)
            await client.disable({"id": 1})
            await client.set_budget(1, 0)
            stored = sqlite3.connect(tmp_path / "gateway.db")
            row = stored.execute("SELECT budget, models, blocked FROM keys").fetchone()
            stored.close()
            assert row == (0, '["claude-opus-5-6"]', 1)  # 停用状态和型号不动
            await client.enable({"id": 1, "budget_micros": 0}, ["claude-opus-5-6"], 300)
            async with session.post(str(up.make_url("/v1/messages")), headers={
                    gateway.TASK_HEADER: client.key(1)},
                    json={"model": "claude-opus-5-6", "max_tokens": 1}) as r:
                assert r.status == 400 and "budget_exceeded" in await r.text()

    run(main())
