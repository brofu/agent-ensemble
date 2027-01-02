"""任务依赖、成果交接和整份批准：内核、合并归档，以及配假沙箱的全程。"""

import asyncio
import contextlib
import hashlib
import io
import json
import sqlite3
import tarfile

import pytest

from agent_ensemble.kernel.artifacts import Artifacts
from agent_ensemble.kernel.contract import InvalidContract
from agent_ensemble.kernel.kernel import Conflict, Kernel
from agent_ensemble.kernel.proxy import ServiceError
from agent_ensemble.kernel.run_api import _drop_inputs
from agent_ensemble.kernel.states import Reason, State
from test_dispatcher import idle_script, no_internal_errors, run  # noqa: F401
from test_front import front_world
from test_judge import World as Judged, opinion, says
from test_verifier import program

USD = 1_000_000
HUMAN = {"goal": "g", "acceptance": [{"id": "h", "kind": "human", "description": "d"}]}


def item(key, needs=(), budget=USD, goal=None):
    return {"key": key, "goal": goal or f"做 {key}", "profile": "coding", "budget_micros": budget,
            "needs": list(needs)}


@pytest.fixture
def k(tmp_path):
    kernel = Kernel(tmp_path / "k.db")
    yield kernel
    kernel.store.close()


def front(k, budget=20 * USD):
    root = k.create_chat("聊", budget)
    k.message(root, "做")
    return root, k.start_run(root)


def approve(k, task, contract=HUMAN):
    k.approve(task, k.set_contract(task, contract))


def finish(k, task, passed=True):
    """执行、交付、人判。"""
    run_id = k.start_run(task)
    k.submit(run_id, {"artifacts": []})
    k.record_checks(run_id, {})
    k.review(task, run_id, {"h": passed}, "" if passed else "重做")


def test_plan_is_checked_and_created_as_a_whole(k):
    root, run_id = front(k)
    made = k.propose_plan(run_id, [item("c", ["a", "b"]), item("a"), item("b")])
    assert list(made) == ["c", "a", "b"] and made["a"] < made["b"] < made["c"]
    c = k.task(made["c"])
    assert [(n["alias"], n["task_id"], n["state"]) for n in c["needs"]] == [
        ("a", made["a"], "proposed"), ("b", made["b"], "proposed")]
    assert k.task(made["a"])["needed_by"] == [made["c"]]

    other_root, other_run = front(k)
    foreign = k.propose(other_run, "别处", "coding", USD)
    alone = k.propose(run_id, "单独", "coding", USD)
    k.cancel(alone)
    before = len(k.tasks())
    for bad, message in (
            ([item("a", ["b"]), item("b", ["a"])], "成环"), ([item("a"), item("a")], "重复"),
            ([item("a", ["a"])], "自己"), ([item("a", ["x"])], "不是本计划"), ([item("A")], "key"),
            ([item("a", [foreign])], "本 project"), ([item("a", [alone])], "已取消"),
            ([item("a", budget=10 * USD), item("b", budget=10 * USD)], "预算不够"),
            ([item(f"t{i}") for i in range(11)], "1 到 10"),
            ([item(f"t{i}", budget=1) for i in range(8)], "最多 10"),
            ([item("a"), item("b", ["a", made["a"]])], "代号都是 a"), ([], "1 到 10")):
        with pytest.raises((ValueError, Conflict), match=message):
            k.propose_plan(run_id, bad)
    assert len(k.tasks()) == before
    # 已有任务用它当初的代号，单独提的用 task-编号
    single = k.propose(run_id, "单独", "coding", USD)
    more = k.propose_plan(run_id, [item("d", [made["c"], single])])
    assert [n["alias"] for n in k.task(more["d"])["needs"]] == ["c", f"task-{single}"]


def test_runs_cannot_start_before_the_needed_tasks_are_done(k):
    root, run_id = front(k)
    made = k.propose_plan(run_id, [item("a"), item("b", ["a"])])
    approve(k, made["a"])
    approve(k, made["b"])
    with pytest.raises(Conflict, match="没有验收通过"):
        k.start_run(made["b"])
    with pytest.raises(sqlite3.IntegrityError), k.store.write() as db:  # 触发器是最后一道
        db.execute("INSERT INTO runs(task_id, lead_model, worker_model, started_at) VALUES (?, 'm', 'm', 'x')",
                   (made["b"],))
    for sql in ("UPDATE deps SET alias = 'x'", "DELETE FROM deps"):
        with pytest.raises(sqlite3.IntegrityError):
            k.store.db.execute(sql)
    run_a = k.start_run(made["a"])
    k.submit(run_a, {"artifacts": []})
    k.record_checks(run_a, {})  # 等人判定不算完成
    with pytest.raises(Conflict):
        k.start_run(made["b"])
    k.review(made["a"], run_a, {"h": True})
    assert k.handoff(made["b"]) == [("a", run_a, [])]
    k.start_run(made["b"])


def test_failure_blocks_and_cancel_cascades(k):
    root, run_id = front(k)
    made = k.propose_plan(run_id, [item("a"), item("b", ["a"]), item("c", ["b"]), item("d")])
    for task in made.values():
        approve(k, task)
    k.fail_run(k.start_run(made["a"]), Reason.MODEL_REFUSED)
    notice = [m for m in k.messages(root) if m["data"].get("kind") == "failed"][-1]
    assert notice["data"]["blocked"] == [made["b"], made["c"]] and "停住等人处理" in notice["text"]
    assert k.task(made["b"])["state"] == State.READY
    k.cancel(made["a"])  # 放弃失败的任务，依赖它的一起取消
    assert [k.task(made[x])["state"] for x in "abcd"] == ["cancelled"] * 3 + ["ready"]
    for task, because in ((made["b"], made["a"]), (made["c"], made["a"])):
        assert k.task(task)["events"][-1]["data"] == {"because": because}
    k.cancel(root)
    assert k.task(made["d"])["state"] == State.CANCELLED


def test_front_is_woken_once_when_the_whole_plan_is_drafted(k):
    root, run_id = front(k)
    made = k.propose_plan(run_id, [item("a"), item("b", ["a"])])
    k.reply(run_id, "好", k.pending(root)[-1]["id"])
    assert k.task(root)["state"] == State.WAITING
    k.set_contract(made["a"], HUMAN, drafted_from=1, model="m", questions=[])
    assert k.task(root)["state"] == State.WAITING  # b 还没起草
    k.set_contract(made["b"], HUMAN, drafted_from=1, model="m", questions=[])
    assert k.task(root)["state"] == State.READY
    assert [m["data"]["kind"] for m in k.pending(root)] == ["drafted"] * 2


def test_cancel_also_cancels_failed_dependents(k):
    _, run_id = front(k)
    made = k.propose_plan(run_id, [item("a"), item("b", ["a"]), item("c", ["b"])])
    for task in made.values():
        approve(k, task)
    k.store.db.execute("UPDATE tasks SET state = 'failed' WHERE id = ?", (made["b"],))
    k.cancel(made["a"])  # b 留着的话，重开后会永远等着
    assert [k.task(t)["state"] for t in made.values()] == ["cancelled"] * 3


def test_links_into_inputs_are_not_delivered(tmp_path):
    path = tmp_path / "001.tar"
    with tarfile.open(path, "w:", format=tarfile.PAX_FORMAT) as tar:
        for name, link in (("inputs/a/x", ""), ("out/real", ""), ("out/bad", "../inputs/a/x"),
                           ("top", "inputs"), ("out/good", "real")):
            m = tarfile.TarInfo(name)
            if link:
                m.type, m.linkname = tarfile.SYMTYPE, link
                tar.addfile(m)
            else:
                m.size = 1
                tar.addfile(m, io.BytesIO(b"x"))
    assert _drop_inputs(path, ".") == ["out/bad", "top"]
    with tarfile.open(path) as tar:
        assert tar.getnames() == ["out/real", "out/good"]


def test_drafting_order_stale_contracts_and_inputs_paths(k):
    root, run_id = front(k)
    made = k.propose_plan(run_id, [item("a"), item("b", ["a"])])
    assert [i["task_id"] for i in k.undrafted()] == [made["a"]]
    k.draft_failed(made["a"], 1, 0, "坏了")
    assert [i["task_id"] for i in k.undrafted()] == [made["b"]]
    k.set_contract(made["b"], HUMAN)
    assert not k.task(made["b"])["stale_contract"]
    k.set_contract(made["a"], HUMAN)
    assert k.task(made["b"])["stale_contract"] and not k.task(made["a"])["stale_contract"]
    k.set_contract(made["b"], HUMAN)
    assert not k.task(made["b"])["stale_contract"]
    for path in ("inputs/a/x.py", "inputs"):
        with pytest.raises(InvalidContract, match="前置任务"):
            k.set_contract(made["b"], {**HUMAN, "check_files": {path: "x"}})
    k.set_contract(made["a"], {**HUMAN, "check_files": {"inputs/x": "x"}})  # 没有前置的不限制
    with pytest.raises(Conflict, match="前置"):
        k.set_input(made["b"], "0" * 64, 1, 1, [])


def test_approving_a_plan_is_all_or_nothing(k):
    root, run_id = front(k)
    made = k.propose_plan(run_id, [item("a"), item("b", ["a"])])
    versions = {made[x]: k.set_contract(made[x], HUMAN) for x in "ab"}
    b = made["b"]
    for wrong, message in (({b: versions[b]}, "还没批准"), ({**versions, b: 1}, f"任务 {b}：契约已更新"),
                           ({**versions, root: 1}, f"任务 {root}：")):
        with pytest.raises((Conflict, LookupError), match=message):
            k.approve_plan(root, wrong)
        assert {k.task(t)["state"] for t in made.values()} == {"proposed"}
    k.approve_plan(root, versions)
    assert {k.task(t)["state"] for t in made.values()} == {"ready"}


def test_version_8_database_is_upgraded(tmp_path):
    path = tmp_path / "k.db"
    k = Kernel(path)
    old = k.create_project("旧任务", USD)
    approve(k, old)
    k.store.close()
    db = sqlite3.connect(path)
    db.executescript("DROP TRIGGER runs_need_deps; DROP TABLE deps; PRAGMA user_version = 8;")
    db.close()
    k = Kernel(path)
    assert k.store.db.execute("PRAGMA user_version").fetchone()[0] == 9
    assert k.task(old)["needs"] == [] and k.start_run(old)
    assert k.store.db.execute("SELECT 1 FROM sqlite_master WHERE name = 'runs_need_deps'").fetchone()
    k.store.close()


# ---- 合并归档 ----


def pack(root, run_id, members, path="/workspace", is_dir=True):
    """members 是 (名字, 内容) 或 (名字, 类型, 链接目标)。返回交付清单里的一项。"""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for name, *rest in members:
            info = tarfile.TarInfo(name)
            if len(rest) == 1:
                info.size = len(rest[0])
                tar.addfile(info, io.BytesIO(rest[0]))
            else:
                info.type, info.linkname = rest
                tar.addfile(info)
    directory = root / f"run-{run_id}"
    directory.mkdir(parents=True, exist_ok=True)
    name = f"{len(list(directory.iterdir())) + 1:03}.tar"
    (directory / name).write_bytes(out.getvalue())
    return {"path": path, "dir": is_dir, "file": name, "sha256": hashlib.sha256(out.getvalue()).hexdigest()}


def test_merging_keeps_files_and_links_inside_their_own_directory(tmp_path):
    sym, hard = tarfile.SYMTYPE, tarfile.LNKTYPE
    first = pack(tmp_path, 1, [
        ("same.txt", b"one"), ("in", sym, "same.txt"), ("hard", hard, "same.txt"), ("out", sym, "../b/same.txt"),
        ("abs", sym, "/etc/passwd"), ("up", sym, "."), ("through", sym, "up/../x"), ("../evil", b"x"),
        ("/abs", b"x"), ("ghost", hard, "nothing"), ("d/inner", sym, "../same.txt"), ("d/far", sym, "../../x")])
    second = pack(tmp_path, 2, [("same.txt", b"two")], path="/workspace/sub")
    single = pack(tmp_path, 2, [("r.md", b"r")], path="/workspace/notes/r.md", is_dir=False)
    out = tmp_path / "merged.tar"
    sha = Artifacts(tmp_path).merge([("a", 1, [first]), ("b", 2, [second, single])], out, 1000_000)
    assert sha == hashlib.sha256(out.read_bytes()).hexdigest()
    with tarfile.open(out) as tar:
        found = {m.name: m.linkname if m.issym() or m.islnk() else tar.extractfile(m).read()
                 for m in tar if not m.isdir()}
    assert found == {
        "inputs/a/same.txt": b"one", "inputs/a/in": "same.txt", "inputs/a/hard": "inputs/a/same.txt",
        "inputs/a/up": ".", "inputs/a/d/inner": "../same.txt", "inputs/b/sub/same.txt": b"two",
        "inputs/b/notes/r.md": b"r"}
    with pytest.raises(ServiceError, match="超过"):
        Artifacts(tmp_path).merge([("a", 1, [first])], out, 2)
    with pytest.raises(ServiceError, match="不一致"):
        Artifacts(tmp_path).merge([("a", 1, [{**first, "sha256": "0" * 64}])], out, 1000_000)


# ---- 全程 ----


class World(Judged):
    """假沙箱、真验收容器和评判接口，前台由测试代它派生任务。"""

    def __init__(self, home):
        super().__init__(home)
        self.sb.files = {}
        self.sb.script = self.script
        self.deliver: dict[str, dict] = {}  # 目标 -> /workspace 里交付什么
        self.contents: dict[str, bytes] = {}
        self.started: list[str] = []
        self.results: list[tuple[int, dict]] = []

    async def script(self, h):
        if h.packet["profile"] == "front":
            return await idle_script(h)
        goal = h.packet["contract"]["goal"]
        self.started.append(goal)
        name = f"{goal[-1]}.md"
        if goal not in self.deliver:  # 交一个和代号同名的文件
            self.sb.files[f"/workspace/{name}"] = self.contents.get(goal, goal.encode())
            self.results.append(await h.submit(artifacts=[f"/workspace/{name}"]))
        else:  # 交整个工作目录
            self.sb.files = self.deliver[goal]
            self.results.append(await h.submit(artifacts=["/workspace"]))
        return 0

    async def plan(self, items):
        root = self.kernel.create_chat("聊", 20 * USD)
        self.kernel.message(root, "做")
        self.d.wake.set()
        await self.until(lambda: self.kernel.open_runs() and self.task(root)["state"] == State.RUNNING)
        run_id = self.kernel.open_runs()[0]["id"]
        return root, self.kernel.propose_plan(run_id, items)


@contextlib.asynccontextmanager
async def world(home):
    w = World(home)
    await w.open()
    try:
        yield w
    finally:
        w.sb.release.set()
        await w.close()


def goal_contract(goal, *items):
    return {"goal": goal, "acceptance": list(items), "check_files": {}}


def test_parallel_then_dependent_with_the_original_results(tmp_path):
    async def main():
        async with world(tmp_path) as w:
            w.sb.files = {}
            root, made = await w.plan([item("a"), item("b"), item("c", ["a", "b"])])
            a, b, c = (made[x] for x in "abc")
            nice = {"id": "nice", "kind": "human", "description": "好看"}
            backed = {"id": "backed", "kind": "model", "description": "有依据", "rules": "要引用前置成果"}
            w.sb.scripts = [says({"items": [opinion("backed", quote="第一份成果的原文", path="inputs/a/a.md")]})]
            w.contents = {"做 a": "第一份成果的原文".encode()}
            w.deliver = {"做 c": {"out.txt": b"merged", "inputs/a/a.md": b"TAMPERED"}}
            for task, goal in ((a, "做 a"), (b, "做 b")):
                w.kernel.approve(task, w.kernel.set_contract(task, goal_contract(goal, program("pass"), nice)))
            w.kernel.approve(c, w.kernel.set_contract(c, goal_contract("做 c", program("check"), backed)))
            w.d.wake.set()
            for task in (a, b):
                await w.state(task, State.ACCEPTING)
                await w.until(lambda: w.verifier.jobs == {})
            await asyncio.sleep(0.1)
            assert sorted(w.started) == ["做 a", "做 b"] and w.task(c)["state"] == State.READY
            assert w.d.waiting_for(w.task(c)) == f"等任务 {a}、{b} 验收通过"
            for task in (a, b):
                status, _ = await w.post(f"/v1/tasks/{task}/review",
                                         {"run_id": w.task(task)["runs"][-1]["id"], "results": {"nice": True}})
                assert status == 200
            await w.until(lambda: w.events(c, "judged", "judge_failed"))
            assert [r[0] for r in w.results] == [200] * 3

            packet = next(p for p in w.sb.packets if p.get("needs"))
            assert packet["needs"] == [{"alias": x, "goal": f"做 {x}", "dir": f"/workspace/inputs/{x}"}
                                       for x in "ab"]
            given = [files for puts in w.sb.puts.values() for _, files in puts if "inputs/a/a.md" in files]
            assert len(given) == 2  # 执行的沙箱和检查的沙箱
            assert all(f["inputs/a/a.md"] == "第一份成果的原文".encode() for f in given)
            # 交付里去掉了 inputs/
            delivered = w.d.artifacts.listing(w.task(c)["runs"][-1]["id"],
                                              w.task(c)["runs"][-1]["delivery"]["artifacts"])
            assert "out.txt" in delivered and not [p for p in delivered if p.startswith("inputs")]
            # 评判看得到前置成果，摘录核对认它
            data = w.events(c, "judged")[-1]["data"]["opinions"]["backed"]
            assert data["verdict"] == "pass" and data["evidence"][0]["found"], data
            judge = w.sb.judges[-1]["judge"]
            assert "inputs/" in judge["system"] and "前置任务" in judge["input"]
            w.kernel.cancel(root)
            w.d.wake.set()
            await w.until(w.clean)
            assert not list((tmp_path / "artifacts").glob(".tmp-*"))

    run(main())


def test_failure_stops_dependents_until_the_task_is_reopened(tmp_path):
    async def main():
        async with world(tmp_path) as w:
            root, made = await w.plan([item("a"), item("b", ["a"])])
            a, b = made["a"], made["b"]
            w.sb.behave = {"flaky": ["fail", "fail", "fail", "pass"]}
            w.kernel.approve(a, w.kernel.set_contract(a, goal_contract("做 a", program("flaky"))))
            w.kernel.approve(b, w.kernel.set_contract(b, goal_contract("做 b", program("pass"))))
            w.d.wake.set()
            await w.state(a, State.FAILED)
            assert w.task(b)["state"] == State.READY and not w.task(b)["runs"]
            assert w.d.waiting_for(w.task(b)) == f"前置任务 {a} 失败，等你处理"
            w.kernel.reopen(a)
            w.d.wake.set()
            await w.state(b, State.DONE)

    run(main())


def test_delivering_inputs_is_refused(tmp_path):
    async def main():
        async with world(tmp_path) as w:
            root, made = await w.plan([item("a"), item("b", ["a"])])
            w.sb.files = {}

            async def script(h):
                if h.packet["profile"] == "front":
                    return await idle_script(h)
                if h.packet.get("needs"):
                    w.results.append(await h.submit(artifacts=["/workspace/inputs/a/out.txt"]))
                w.sb.files = {"/workspace/out.txt": b"x"}
                w.results.append(await h.submit(artifacts=["/workspace/out.txt"]))
                return 0

            w.sb.script = script
            for task in made.values():
                w.kernel.approve(task, w.kernel.set_contract(task, goal_contract("g", program("pass"))))
            w.d.wake.set()
            await w.state(made["b"], State.DONE)
            assert [r[0] for r in w.results] == [200, 400, 200] and "不用交付" in w.results[1][1]["error"]

    run(main())


def test_approve_endpoint_trials_every_task_first(tmp_path):
    async def main():
        async with world(tmp_path) as w:
            root, made = await w.plan([item("a"), item("b"), item("c", ["a", "b"])])
            commands = {"a": "needs-artifact", "b": "needs-artifact", "c": "pass"}  # c 空手也能过
            versions = {str(made[x]): w.kernel.set_contract(made[x], goal_contract(x, program(commands[x])))
                        for x in "abc"}
            url = f"/v1/projects/{root}/approve"
            status, body = await w.post(url, {"tasks": versions})
            assert status == 409 and body["error"].startswith(f"任务 {made['c']}："), body
            status, body = await w.post(url, {"tasks": {str(made["c"]): versions[str(made["c"])]}})
            assert status == 409 and "还没批准" in body["error"], body
            status, body = await w.post(url, {"tasks": {**versions, str(made["a"]): 1}})
            assert status == 409 and body["error"].startswith(f"任务 {made['a']}：契约已更新"), body
            assert {w.task(t)["state"] for t in made.values()} == {"proposed"}
            for bad in ({}, {"x": 1}, []):
                assert (await w.post(url, {"tasks": bad}))[0] == 400
            versions[str(made["c"])] = w.kernel.set_contract(
                made["c"], goal_contract("c", program("needs-artifact")))
            w.sb.script = idle_script
            status, body = await w.post(url, {"tasks": versions})
            assert status == 200, body
            rows = {t["id"]: t for t in body["tasks"]}
            third = rows[made["c"]]
            assert [n["alias"] for n in third["needs"]] == ["a", "b"] and third["contract"]["goal"] == "c"
            assert third["stale_contract"] is False and rows[made["a"]]["needed_by"] == [made["c"]]
            assert all(w.task(t)["check_env"] for t in made.values())
            w.kernel.cancel(root)
            w.d.wake.set()
            await w.until(w.clean)

    run(main())


def test_status_command_shows_needs_and_draft_failures(tmp_path):
    async def main():
        async with world(tmp_path) as w:
            root, made = await w.plan([item("a"), item("b", ["a"])])
            w.kernel.draft_failed(made["a"], 1, 0, "坏了")
            code, out = await w.ens("status", f"T{made['a']}")
            assert code == 0 and "契约起草失败：坏了" in out, out
            code, out = await w.ens("status")
            assert code == 0 and f"前置任务：T{made['a']}（a，提议）" in out, out

    run(main())


# ---- 前台接口和起草 ----


def plan_body(*items):
    return {"tasks": [item(*i) for i in items]}


def test_propose_plan_over_the_run_api_drafts_in_order(tmp_path):
    async def main():
        async with front_world(tmp_path) as w:
            root = w.chat()
            h, _ = await w.front(root)
            status, body = await h.call("POST", "/v1/run/propose_plan",
                                        json=plan_body(("b", ["a"]), ("a",)))
            assert status == 200, body
            a, b = body["tasks"]["a"], body["tasks"]["b"]
            await w.until(lambda: w.task(b)["contract_version"] == 2, 10)
            first, second = (json.loads(r["messages"][0]["content"]) for r in w.proxy.asked)
            assert "前置任务" not in first and "前置任务" not in w.proxy.asked[0]["system"]
            (needed,) = second["前置任务"]
            assert needed["代号"] == "a" and needed["目录"] == "/workspace/inputs/a/"
            assert set(needed["验收项"][0]) == {"id", "kind", "description"}
            assert "inputs/<代号>/" in w.proxy.asked[1]["system"]
            status, body = await h.call("GET", "/v1/run/tasks")
            assert [t["needs"] for t in body["tasks"] if t["id"] == b][0][0]["task_id"] == a
            status, out = await w.request("GET", f"/v1/tasks/{b}")
            assert out["needs"][0]["alias"] == "a" and out["waiting_for"] == ""
            for bad in ({"tasks": "x"}, {"tasks": [{"key": "a"}]}, {}):
                assert (await h.call("POST", "/v1/run/propose_plan", json=bad))[0] == 400

    run(main())


@pytest.mark.parametrize("fault", ["update_key", "overspent"])
def test_propose_plan_rolls_back_as_a_whole(tmp_path, fault):
    async def main():
        async with front_world(tmp_path, spend_interval=60) as w:
            root = w.chat()
            h, _ = await w.front(root)
            await asyncio.sleep(0.1)
            if fault == "overspent":
                w.proxy.keys[w.key(root)]["spend"] = 8.0
            else:
                w.proxy.faults[fault] = ["fail"]
            status, body = await h.call("POST", "/v1/run/propose_plan",
                                        json=plan_body(("a", [], 2 * USD), ("b", ["a"], 2 * USD)))
            assert status == (400 if fault == "overspent" else 503), body
            children = [t for t in w.kernel.tasks() if t["parent_id"] == root]
            assert [t["state"] for t in children] == ["cancelled"] * 2 and w.kernel.committed(root) == 0
            await w.until(lambda: w.cap_of(root) == 10)
            assert not w.proxy.asked

    run(main())
