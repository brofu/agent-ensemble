"""消息板：旧库升级、事务、提问归谁处理、前台代答的权限、前台读产物。"""

import asyncio
import random
import sqlite3

import pytest

from agent_ensemble.kernel import board
from agent_ensemble.kernel import store as storing
from agent_ensemble.kernel.dispatcher import Config
from agent_ensemble.kernel.kernel import Conflict, Kernel, NotFound
from agent_ensemble.kernel.states import Reason, State
from test_dispatcher import HUMAN, auth, no_internal_errors, run  # noqa: F401
from test_front import HUMAN_ONLY, USD, approve, chat, front_world, k, propose, say_reply  # noqa: F401
from test_web import deliver

# 版本 6 的表结构，原样抄下来造旧库。5 没有 messages 和 projects.tenant_id，4 还没有 inputs
V6 = """
-- 本内核库的随机标识，区分不同库里重复的 Run 编号
CREATE TABLE IF NOT EXISTS instance (id TEXT NOT NULL);
INSERT INTO instance SELECT lower(hex(randomblob(6))) WHERE NOT EXISTS (SELECT 1 FROM instance);
CREATE TABLE IF NOT EXISTS projects (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    tenant_id TEXT NOT NULL DEFAULT 'local'
);
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL REFERENCES projects(id),
    parent_id INTEGER REFERENCES tasks(id),
    state TEXT NOT NULL,
    reason TEXT,
    contract TEXT NOT NULL,
    contract_version INTEGER NOT NULL DEFAULT 1,
    profile TEXT NOT NULL,
    budget_micros INTEGER NOT NULL CHECK (budget_micros > 0),  -- 百万分之一美元
    max_attempts INTEGER NOT NULL CHECK (max_attempts > 0),
    attempts_used INTEGER NOT NULL DEFAULT 0,                  -- 重开后归零
    timeout_s INTEGER NOT NULL CHECK (timeout_s > 0),
    created_at TEXT NOT NULL,
    lead_tier TEXT NOT NULL,
    worker_tier TEXT NOT NULL,
    spent_micros INTEGER NOT NULL DEFAULT 0                    -- 已花的钱，只增不减
);
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    outcome TEXT,          -- 空表示未结束；submitted / failed / cancelled / released
    reason TEXT,
    delivery TEXT,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    lead_model TEXT NOT NULL,    -- 开始时由档位解析出的型号
    worker_model TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS inputs (  -- 任务带入的已有项目，归档在 inputs/ 下
    task_id INTEGER PRIMARY KEY REFERENCES tasks(id),
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL,
    files INTEGER NOT NULL,
    context TEXT NOT NULL      -- 起草时要给模型看的文件，JSON 列表
);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_run ON runs(task_id) WHERE ended_at IS NULL;
CREATE TABLE IF NOT EXISTS questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    run_id INTEGER NOT NULL REFERENCES runs(id),
    question TEXT NOT NULL,
    answer TEXT
);
CREATE TABLE IF NOT EXISTS messages (  -- 前台根任务上的对话
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    run_id INTEGER REFERENCES runs(id),
    role TEXT NOT NULL CHECK (role IN ('human', 'front', 'system')),
    text TEXT NOT NULL,
    data TEXT NOT NULL,
    upto INTEGER,          -- 前台回复处理到哪一条
    at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS messages_no_update BEFORE UPDATE ON messages
BEGIN SELECT RAISE(ABORT, 'messages are append-only'); END;
CREATE TRIGGER IF NOT EXISTS messages_no_delete BEFORE DELETE ON messages
BEGIN SELECT RAISE(ABORT, 'messages are append-only'); END;
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL REFERENCES tasks(id),
    run_id INTEGER REFERENCES runs(id),
    at TEXT NOT NULL,
    actor TEXT NOT NULL,
    kind TEXT NOT NULL,
    from_state TEXT,
    to_state TEXT,
    data TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS runs_final BEFORE UPDATE ON runs WHEN OLD.ended_at IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'ended runs are immutable'); END;
CREATE TRIGGER IF NOT EXISTS runs_no_delete BEFORE DELETE ON runs
BEGIN SELECT RAISE(ABORT, 'runs are kept forever'); END;
"""


# ---- 升级 ----


def dump(path):
    db = sqlite3.connect(path)
    try:
        return db.execute("PRAGMA user_version").fetchone()[0], list(db.iterdump())
    finally:
        db.close()


AT = "2026-01-0{}T00:00:00.000+00:00"


def make_old(path, version):
    """1 是前台根任务；2 是它的子任务，提问没答复、Run 还开着；3 是已完成的子任务，提问答过；
    4 是没有前台的任务，答过一问又问一问，Run 已释放。"""
    db = sqlite3.connect(path)
    db.executescript(V6)
    db.execute("INSERT INTO projects(name, created_at) VALUES ('p', 't')")
    for task, parent, state, profile in ((1, None, "waiting", "front"), (2, 1, "waiting", "coding"),
                                         (3, 1, "done", "coding"), (4, None, "waiting", "coding")):
        db.execute("INSERT INTO tasks(id, project_id, parent_id, state, contract, profile, budget_micros,"
                   " max_attempts, timeout_s, created_at, lead_tier, worker_tier)"
                   " VALUES (?, 1, ?, ?, '{\"goal\": \"g\", \"acceptance\": []}', ?, 9000000, 3, 600, 't',"
                   " 'strong', 'standard')", (task, parent, state, profile))
    for run_id, task, ended in ((1, 2, None), (2, 3, AT.format(5)), (3, 4, AT.format(6))):
        db.execute("INSERT INTO runs(id, task_id, outcome, started_at, ended_at, lead_model, worker_model)"
                   " VALUES (?, ?, ?, ?, ?, 'm', 'm')",
                   (run_id, task, ended and "released", AT.format(1), ended))
    db.executemany("INSERT INTO questions(id, task_id, run_id, question, answer) VALUES (?, ?, ?, ?, ?)",
                   [(1, 3, 2, "旧问三", "旧答三"), (2, 2, 1, "哪种？", None), (3, 4, 3, "一问", "一答"),
                    (4, 4, 3, "二问", None)])
    moves = [(3, 2, 2, "running", "waiting"), (3, 2, 3, "waiting", "ready"), (2, 1, 4, "running", "waiting"),
             (4, 3, 2, "running", "waiting"), (4, 3, 3, "waiting", "ready"), (4, 3, 4, "running", "waiting")]
    db.executemany("INSERT INTO events(task_id, run_id, at, actor, kind, from_state, to_state, data)"
                   " VALUES (?, ?, ?, 'run', 'state', ?, ?, '{\"question\": \"旧事件里的原文\"}')",
                   [(t, r, AT.format(day), a, b) for t, r, day, a, b in moves])
    if version == 6:
        db.executemany(
            "INSERT INTO messages(id, task_id, run_id, role, text, data, upto, at) VALUES (?, 1, NULL, ?, ?, ?, ?, 't')",
            [(1, "human", "甲", "{}", None), (2, "front", "好", "{}", 1),
             (3, "system", "子任务 2 有提问", '{"task_id": 2, "kind": "question", "question": "哪种？"}', None),
             (4, "human", "乙", "{}", None)])
    if version < 6:
        db.executescript("DROP TABLE messages; ALTER TABLE projects DROP COLUMN tenant_id;")
    if version < 5:
        db.executescript("DROP TABLE inputs;")
    db.execute(f"PRAGMA user_version = {version}")
    db.commit()
    db.close()


@pytest.mark.parametrize("version", [4, 5, 6])
def test_old_database_is_upgraded(tmp_path, version):
    path = tmp_path / "k.db"
    make_old(path, version)
    for _ in range(2):  # 升级后能再次打开
        k = Kernel(path)
        assert k.store.db.execute("PRAGMA user_version").fetchone()[0] == 9
        assert not k.store.db.execute("SELECT 1 FROM sqlite_master WHERE name IN ('questions', 'old_messages')"
                                      ).fetchall()
        k.store.close()
    k = Kernel(path)
    if version == 6:  # 旧编号不变，未处理的还是那两条，旧提问不算新消息
        old = [m for m in k.messages(1) if m["id"] <= 4]
        assert [(m["id"], m["sender"], m["kind"], m["task_id"], m["upto"]) for m in old] == [
            (1, "human", "chat", 1, None), (2, "front", "chat", 1, 1), (3, "system", "notice", 2, None),
            (4, "human", "chat", 1, None)]
        assert [m["id"] for m in k.pending(1)] == [3, 4]
    else:
        assert k.messages(1) and k.pending(1) == []
    (three,), (two,), (first, second) = (k.task(t)["questions"] for t in (3, 2, 4))
    assert (three["question"], three["answer"], three["answered_by"], three["with"]) == ("旧问三", "旧答三", "human", None)
    assert (two["answer"], two["answered_by"], two["with"], two["run_id"]) == (None, None, "human", 1)
    assert (first["answer"], second["answer"], second["with"]) == ("一答", None, "human")
    times = {m["id"]: m["at"] for c in (1, 4) for m in k.messages(c)}
    assert times[three["id"]] == AT.format(2) and times[two["id"]] == AT.format(4)
    assert (times[first["id"]], times[second["id"]]) == (AT.format(2), AT.format(4))
    answered = {m["reply_to"]: m["at"] for c in (1, 4) for m in k.messages(c) if m["kind"] == "answer"}
    assert answered == {three["id"]: AT.format(3), first["id"]: AT.format(3)}
    assert k.task(2)["events"][-1]["data"] == {"question": "旧事件里的原文"}
    # 正在等的任务能继续：Run 还在就沿用，释放了就新开
    k.answer(2, "这种", two["id"])
    assert k.start_run(2) == 1
    k.answer(4, "二答")
    assert k.start_run(4) > 3
    assert [q["answer"] for q in k.task(4)["questions"]] == ["一答", "二答"]
    k.store.close()


@pytest.mark.parametrize("version", [4, 5, 6])
def test_failed_upgrade_leaves_the_old_database_untouched(tmp_path, monkeypatch, version):
    path = tmp_path / "k.db"
    make_old(path, version)
    before = dump(path)
    # 数据已经搬完才出错
    monkeypatch.setattr(storing, "MOVE_QUESTIONS", storing.MOVE_QUESTIONS + "SELECT * FROM no_such_table;")
    with pytest.raises(sqlite3.OperationalError):
        Kernel(path)
    assert dump(path) == before and before[0] == version
    monkeypatch.undo()
    Kernel(path).store.close()


# ---- 提问 ----


def asking(k, text="用逗号分隔", question="用什么分隔？"):
    """人说一句话，前台派一个子任务并回复，子任务开始后提问。返回 (根, 子任务, 子任务的 Run, 提问, 人的消息)。"""
    root = chat(k)
    said = k.message(root, text)
    front = k.start_run(root)
    child = k.propose(front, "g", "coding", USD)
    k.reply(front, "好", said)
    approve(k, child)
    child_run = k.start_run(child)
    return root, child, child_run, k.ask(child_run, question), said


def question_of(k, task):
    return k.task(task)["questions"][-1]


def snapshot(k):
    return list(k.store.db.iterdump())


def test_question_goes_to_the_front_conversation(k):
    root, child, child_run, question, said = asking(k)
    m = k.messages(root)[-1]
    assert (m["id"], m["conversation"], m["task_id"], m["run_id"], m["sender"], m["kind"], m["text"]) == (
        question, root, child, child_run, "task", "question", "用什么分隔？")
    assert k.task(root)["state"] == State.READY and [p["id"] for p in k.pending(root)] == [question]
    assert question_of(k, child)["with"] == "front"
    assert k.task(child)["events"][-1]["data"] == {"question_id": question}
    front = k.start_run(root)
    k.answer_for(front, child, question, "逗号", said)
    q = question_of(k, child)
    assert (q["answer"], q["answered_by"], q["basis"], q["with"]) == (
        "逗号", "front", {"id": said, "text": "用逗号分隔"}, None)
    event = k.task(child)["events"][-1]
    assert (event["actor"], event["from_state"], event["to_state"]) == ("run", "waiting", "ready")
    assert event["data"] == {"question_id": question, "answer_id": k.messages(root)[-1]["id"], "by": "front"}
    assert k.start_run(child) == child_run
    # 答复只是记录，不算前台没处理的消息
    assert [p["id"] for p in k.pending(root)] == [question]


@pytest.mark.parametrize("step", ["ask", "answer", "answer_for"])
def test_message_and_state_change_together_or_not_at_all(k, monkeypatch, step):
    root, child, child_run, question, said = asking(k)
    front = k.start_run(root)
    if step == "ask":
        k.answer_for(front, child, question, "逗号", said)
        k.start_run(child)
    operation = {"ask": lambda: k.ask(child_run, "再问"), "answer": lambda: k.answer(child, "甲"),
                 "answer_for": lambda: k.answer_for(front, child, question, "甲", said)}[step]
    before = snapshot(k)

    def crash(*a, **kw):
        raise RuntimeError("崩溃")

    for name in ("_move", "_event"):  # 消息已经写了，状态还没改或事件还没记
        with monkeypatch.context() as patch:
            patch.setattr(k, name, crash)
            with pytest.raises(RuntimeError):
                operation()
        assert snapshot(k) == before
    operation()
    assert snapshot(k) != before


def test_when_the_question_belongs_to_the_human(tmp_path):
    path = tmp_path / "k.db"
    k = Kernel(path)

    def check(task, expect):
        """重启前后一致。"""
        nonlocal k
        assert question_of(k, task)["with"] == k.asking(task) == expect
        k.store.close()
        k = Kernel(path)
        assert question_of(k, task)["with"] == k.asking(task) == expect

    # 没有前台
    plain = k.create_project("x", USD)
    approve(k, plain)
    k.ask(k.start_run(plain), "?")
    check(plain, "human")
    # 前台根任务失败了
    root, child, *_ = asking(k)
    check(child, "front")
    front = k.start_run(root)
    k.fail_run(front, Reason.MODEL_REFUSED)
    check(child, "human")
    # 前台回复过、覆盖了提问却没代答；回复没覆盖到的还归前台
    root, child, child_run, question, _ = asking(k)
    front = k.start_run(root)
    k.answer(child, "甲")
    k.start_run(child)
    batch = k.pending(root)[-1]["id"]
    later = k.ask(child_run, "又一问")
    assert k.reply(front, "看到了第一问", batch) is True
    check(child, "front")
    k.reply(front, "你看呢？", later)
    check(child, "human")
    # 超时
    root, child, *_ = asking(k)
    k.front_answer_wait = 3600
    assert k.asking(child) == "front"
    k.front_answer_wait = 0
    assert question_of(k, child)["with"] == "human"
    k.store.close()


def test_environment_sets_the_answer_wait(tmp_path):
    assert Config.from_env(tmp_path, {}).front_answer_wait == 180
    assert Config.from_env(tmp_path, {"ENS_FRONT_ANSWER_WAIT": "7"}).front_answer_wait == 7


def test_only_the_first_answer_counts(k):
    root, child, child_run, question, said = asking(k)
    front = k.start_run(root)
    k.answer(child, "人先答", question)
    with pytest.raises(Conflict, match="已经由人答复"):
        k.answer_for(front, child, question, "晚了", said)
    k.start_run(child)
    second = k.ask(child_run, "再问")
    with pytest.raises(Conflict, match="已经由人答复"):  # 带旧编号不会答到新提问上
        k.answer(child, "迟到", question)
    k.answer_for(front, child, second, "前台先答", said)
    for late in (lambda: k.answer(child, "晚了", second), lambda: k.answer(child, "晚了"),
                 lambda: k.answer_for(front, child, second, "又答", said)):
        with pytest.raises(Conflict, match="前台代人答复过了"):
            late()
    assert [q["answer"] for q in k.task(child)["questions"]] == ["人先答", "前台先答"]
    with pytest.raises(sqlite3.IntegrityError), k.store.write() as db:  # 库里也保证
        board.post(db, root, child, "human", "answer", "第二个", reply_to=second)
    for bad in (True, "1", 0):
        with pytest.raises(ValueError):
            k.answer(child, "a", bad)


def test_basis_must_be_something_the_human_said_here(k):
    root, child, child_run, question, said = asking(k)
    front = k.start_run(root)
    other_root, other_child, _, _, other_said = asking(k)
    sibling = k.propose(front, "g2", "coding", USD)
    approve(k, sibling)
    sibling_run = k.start_run(sibling)
    sibling_question = k.ask(sibling_run, "兄弟问")
    k.answer(sibling, "给兄弟的答复", sibling_question)
    sibling_answer = k.messages(root)[-1]["id"]
    k.draft_failed(k.propose(front, "g3", "coding", USD), 1, 0, "x")
    notice = k.messages(root)[-1]["id"]
    front_message = next(m["id"] for m in k.messages(root) if m["sender"] == "front")
    before = snapshot(k)
    for basis in (999999, other_said, front_message, notice, question, sibling_answer, True, "1", None, 0):
        with pytest.raises(ValueError):
            k.answer_for(front, child, question, "逗号", basis)
    assert snapshot(k) == before
    # 对同一个任务以前的答复可以作依据
    k.answer(child, "以后都用逗号", question)
    earlier = k.messages(root)[-1]["id"]
    k.start_run(child)
    again = k.ask(child_run, "还是逗号？")
    k.answer_for(front, child, again, "逗号", earlier)


def test_front_cannot_answer_beyond_its_reach(k):
    root, child, child_run, question, said = asking(k)
    front = k.start_run(root)
    _, foreign, _, foreign_question, _ = asking(k)
    plain = k.create_project("x", USD)
    approve(k, plain)
    plain_question = k.ask(k.start_run(plain), "?")
    for task, q in ((foreign, foreign_question), (plain, plain_question), (root, question)):
        with pytest.raises(NotFound):
            k.answer_for(front, task, q, "a", said)
    with pytest.raises(NotFound):
        k.answer_for(front, child, foreign_question, "a", said)
    with pytest.raises(Conflict):  # 子任务自己的 Run 不能代答
        k.answer_for(child_run, child, question, "a", said)
    k.cancel(child)
    with pytest.raises(Conflict):
        k.answer_for(front, child, question, "a", said)
    assert question_of(k, child)["answer"] is None


def test_kernel_does_not_depend_on_any_text(tmp_path):
    rng = random.Random(1)

    def garble(_):
        return "".join(chr(rng.randrange(0x4E00, 0x9FA5)) for _ in range(rng.randrange(1, 60)))

    def play(name, say):
        k = Kernel(tmp_path / name)
        k.front_answer_wait = 3600
        root = k.create_chat(say("聊"), 10 * USD)
        said = k.message(root, say("用逗号"))
        front = k.start_run(root)
        child = k.propose(front, say("目标"), "coding", USD)
        k.reply(front, say("好"), said)
        approve(k, child)
        child_run = k.start_run(child)
        seen = []
        question = k.ask(child_run, say("问一"))
        seen.append(k.asking(child))
        front = k.start_run(root)
        k.answer_for(front, child, question, say("答一"), said)
        k.start_run(child)
        k.ask(child_run, say("问二"))
        k.reply(front, say("你看呢"), k.pending(root)[-1]["id"])
        seen.append(k.asking(child))
        k.message(root, say("就这样"))
        k.answer(child, say("答二"))
        k.start_run(child)
        k.submit(child_run, {"summary": say("好了")})
        k.review(child, child_run, {"a": False}, say("不行")) if k.record_checks(child_run, {}) else None
        moves = [(e["task_id"], e["actor"], e["from_state"], e["to_state"], e["data"].get("reason"),
                  e["data"].get("question_id"), e["data"].get("answer_id"), e["data"].get("by"))
                 for t in (root, child) for e in k.task(t)["events"] if e["kind"] == "state"]
        events = str([e["data"] for e in k.task(child)["events"] if e["to_state"] == State.WAITING])
        k.store.close()
        return moves, seen, events

    plain, garbled = play("a.db", lambda s: s), play("b.db", garble)
    assert plain == garbled and plain[1] == ["front", "human"]
    assert "问" not in plain[2]  # 状态事件里只有编号


# ---- 接口 ----


async def child_of(w, h):
    """前台派一个子任务，起草好之后批准。"""
    child = (await propose(h))[1]["task_id"]
    await w.until(lambda: w.task(child)["contract_version"] == 2)
    return child


def test_answering_over_http(tmp_path):
    async def main():
        async with front_world(tmp_path) as w:
            root = w.chat()
            h, _ = await w.front(root, "分隔符用逗号")
            said = w.kernel.messages(root)[0]["id"]
            child = await child_of(w, h)
            await say_reply(h)
            w.kernel.approve(child, w.kernel.set_contract(child, HUMAN_ONLY))
            await w.state(child, State.RUNNING)
            child_run = next(r["id"] for r in w.kernel.open_runs() if r["task_id"] == child)
            question = w.kernel.ask(child_run, "问" * 3000)
            assert w.d.waiting_for(w.task(child)) == "等前台答复提问"
            w.d.wake.set()
            await w.state(root, State.RUNNING)
            status, body = await h.call("GET", "/v1/run/messages", params={"wait": "2"})
            asked = body["messages"][-1]
            assert (asked["id"], asked["sender"], asked["data"]) == (
                question, "task", {"task_id": child, "question_id": question})
            assert len(asked["text"]) < 2100
            assert (await h.call("GET", "/v1/run/recent"))[1]["messages"] == [{"id": said, "text": "分隔符用逗号"}]

            # 前台的 Run 仍然做不了批准类的操作
            token = h.packet["kernel"]["token"]
            for path, json_ in (("answer", {"text": "a"}), ("approve", {"version": 2}), ("cancel", {}),
                                ("review", {"run_id": 1, "results": {}}), ("reopen", {})):
                async with w.session.post(f"{w.url}/v1/tasks/{child}/{path}", headers=auth(token), json=json_) as r:
                    assert r.status == 401, path
            answer = f"/v1/run/tasks/{child}/answer"
            good = {"question_id": question, "text": f"逗号，凭证 {token}", "basis": said}
            for bad in ({**good, "text": 1}, {**good, "basis": question}, {"text": "a", "basis": said}):
                assert (await h.call("POST", answer, json=bad))[0] == 400, bad
            other = w.kernel.create_project("x", USD)
            for target in (other, root, 999):
                assert (await h.call("POST", f"/v1/run/tasks/{target}/answer", json=good))[0] == 404
            assert (await h.call("POST", answer, json=good))[0] == 200
            assert token not in w.task(child)["questions"][0]["answer"]
            status, body = await h.call("POST", answer, json=good)
            assert status == 409 and "已经" in body["error"]
            status, body = await w.request("POST", f"/v1/tasks/{child}/answer",
                                           json={"text": "晚了", "question_id": question})
            assert status == 409 and "前台代人答复过了" in body["error"], body
            status, body = await w.request("GET", f"/v1/tasks/{child}")
            assert body["questions"][0]["answered_by"] == "front"
            assert body["questions"][0]["basis"] == {"id": said, "text": "分隔符用逗号"}
            status, body = await h.call("GET", f"/v1/run/tasks/{child}")
            assert body["question"]["answered_by"] == "front" and body["question"]["id"] == question

            # 没代答就回复：归人
            await w.state(child, State.RUNNING)
            w.kernel.ask(child_run, "再问")
            await say_reply(h, "你看呢？")
            assert w.d.waiting_for(w.task(child)) == "等你答复提问"
            status, rows = await w.request("GET", "/v1/dashboard")
            assert next(r for r in rows["tasks"] if r["id"] == child)["waiting_for"] == "等你答复提问"

    run(main())


def test_front_reads_artifacts(tmp_path):
    long = "长" * 30000
    files = {"a.txt": "内容<b>".encode(), "long.txt": long.encode(), "bin": b"\x00\x01", "latin": b"\xff\xfe\xfd",
             "huge.txt": ("汉" * 40000).encode(), "exact.txt": ("x" * 20000).encode(),
             **{f"many/{i:03}.txt": b"" for i in range(210)}}

    async def main():
        async with front_world(tmp_path) as w:
            root = w.chat()
            h, _ = await w.front(root)
            child = (await propose(h))[1]["task_id"]
            status, body = await h.call("GET", f"/v1/run/tasks/{child}/files", params={"path": "site/a.txt"})
            assert status == 404 and "还没有交付" in body["error"]
            await w.until(lambda: w.task(child)["contract_version"] == 2)
            run_id = deliver(w.kernel, child, files, links=[("link", "/etc/passwd")])

            async def read(path, task=child):
                return await h.call("GET", f"/v1/run/tasks/{task}/files", params={"path": path})

            status, body = await h.call("GET", f"/v1/run/tasks/{child}")
            listed = body["files"]
            assert listed["total"] == len(files) and len(listed["files"]) == 200
            assert {"path": "site/a.txt", "size": len(files["a.txt"])} in listed["files"]
            status, body = await read("site/a.txt")
            assert status == 200 and body["content"] == "内容<b>" and not body["truncated"] and "数据" in body["note"]
            for name in ("long.txt", "huge.txt"):
                status, body = await read(f"site/{name}")
                assert status == 200 and len(body["content"]) == 20000 and body["truncated"], name
            assert (await read("site/exact.txt"))[1]["truncated"] is False
            for name in ("bin", "latin"):
                status, body = await read(f"site/{name}")
                assert status == 400 and "二进制" in body["error"], name
            for path in ("../a.txt", "/etc/passwd", "site/../site/a.txt", "a.txt", "site/link", "", "../../k.db"):
                assert (await read(path))[0] == 404, path
            foreign = w.kernel.create_project("x", USD)
            deliver(w.kernel, foreign, {"a.txt": b"secret"})
            for other in (foreign, root, 999):
                assert (await read("site/a.txt", other))[0] == 404
            archive = w.home / "artifacts" / f"run-{run_id}" / "001.tar"
            archive.write_bytes(archive.read_bytes() + b"\0")
            status, body = await read("site/a.txt")
            assert status == 404 and "不一致" in body["error"], body
            status, body = await h.call("GET", f"/v1/run/tasks/{child}")
            assert status == 200 and "不一致" in body["files"]["error"]

    run(main())
