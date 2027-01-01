"""验收项的三种方式：契约格式、状态变化、人在批准前改由谁判。网页部分见 test_web_browser.py。"""

import asyncio

import aiohttp
import pytest

from agent_ensemble.kernel import contract as contracts
from agent_ensemble.kernel.contract import InvalidContract
from agent_ensemble.kernel.kernel import Conflict, Kernel
from agent_ensemble.kernel.states import State
from test_dispatcher import auth, idle_script, no_internal_errors, run  # noqa: F401
from test_draft import drafting, reply
from test_front import USD, front_world, propose

P = {"id": "p", "kind": "program", "description": "能跑", "command": "needs-artifact"}
M = {"id": "m", "kind": "model", "description": "结论有依据", "rules": "每条结论都有摘录支持才算过"}
H = {"id": "h", "kind": "human", "description": "有用"}


def contract(*items):
    return {"goal": "g", "acceptance": list(items)}


@pytest.fixture
def k(tmp_path):
    kernel = Kernel(tmp_path / "k.db")
    yield kernel
    kernel.store.close()


def proposed(k, *items, **kw):
    task = k.create_project("g", USD, **kw)
    return task, k.set_contract(task, contract(*items))


def running(k, *items):
    task, version = proposed(k, *items)
    k.approve(task, version)
    run_id = k.start_run(task)
    k.submit(run_id, {})
    return task, run_id


def test_contract_fields_for_each_kind():
    contracts.check_complete(contract(P, M, H))
    contracts.check_shape(contract({**M, "rules": "x" * 8000}))
    for bad in ({**M, "rules": "x" * 8001}, {**M, "rules": " "}, {**M, "rules": 1}, {**M, "command": "x"},
                {**M, "regression": False}, {**P, "rules": "r"}, {**H, "rules": "r"}, {**H, "command": "x"},
                {k: v for k, v in M.items() if k != "rules"}, {k: v for k, v in P.items() if k != "command"}):
        with pytest.raises(InvalidContract):
            contracts.check_shape(contract(bad))
    assert [i["id"] for i in contracts.judged(contract(P, M, H))] == ["m", "h"]


@pytest.mark.parametrize("items", [(M,), (H,), (P, M), (P, M, H)])
def test_everything_but_program_items_waits_for_the_person(k, items):
    task, run_id = running(k, *items)
    programs = {i["id"]: True for i in items if i["kind"] == "program"}
    waiting = {i["id"]: True for i in items if i["kind"] != "program"}
    assert k.record_checks(run_id, programs) is State.ACCEPTING
    assert k.accepting() == [{"task_id": task, "run_id": run_id, "checked": True}]
    for bad in ({}, {**waiting, **{i: True for i in programs}, "x": True}, dict(list(waiting.items())[1:])):
        with pytest.raises(ValueError):
            k.review(task, run_id, bad)
    assert k.review(task, run_id, waiting) is State.DONE
    reviewed = next(e["data"] for e in k.task(task)["events"] if e["kind"] == "reviewed")
    assert reviewed["items"] == {i["id"]: i["description"] for i in items if i["kind"] != "program"}
    assert reviewed["kinds"] == {i["id"]: i["kind"] for i in items if i["kind"] != "program"}


def test_failed_program_item_cannot_be_overruled(k):
    task, run_id = running(k, P, M, H)
    assert k.record_checks(run_id, {"p": False}) is State.READY
    with pytest.raises(Conflict):
        k.review(task, run_id, {"m": True, "h": True})
    assert k.task(task)["state"] == State.READY


def test_assign(k):
    program = {**P, "regression": False}
    task, version = proposed(k, program, M, H)
    k.assign(task, version, {"p": {"kind": "model", "rules": "看输出"}, "m": {"kind": "human"},
                             "h": {"kind": "model", "rules": "有三条以上建议"}})
    t = k.task(task)
    assert t["contract_version"] == version + 1 and t["state"] == State.PROPOSED
    assert t["contract"]["acceptance"] == [
        {"id": "p", "description": "能跑", "kind": "model", "rules": "看输出"},
        {"id": "m", "description": "结论有依据", "kind": "human"},
        {"id": "h", "description": "有用", "kind": "model", "rules": "有三条以上建议"}]
    event = t["events"][-1]
    assert (event["kind"], event["actor"]) == ("contract", "human")
    assert event["data"]["changes"] == {"p": {"from": "program", "to": "model"}, "m": {"from": "model", "to": "human"},
                                        "h": {"from": "human", "to": "model"}}
    k.assign(task, version + 1, {"p": {"kind": "model", "rules": "看退出码"}})  # 只改规则
    assert k.task(task)["contract"]["acceptance"][0]["rules"] == "看退出码"


@pytest.mark.parametrize("items,expect", [
    ({}, "至少改一项"),
    ([], "items"),
    ({"nope": {"kind": "human"}}, "没有验收项 nope"),
    ({"h": {"kind": "human"}}, "没有变化"),
    ({"m": {"kind": "model", "rules": M["rules"]}}, "没有变化"),
    ({"h": {"kind": "program"}}, "重新起草"),
    ({"h": {"kind": "program", "command": "true"}}, "重新起草"),
    ({"h": {"kind": "robot"}}, "只能改成"),
    ({"h": "model"}, "只能改成"),
    ({"h": {"kind": "model"}}, "只能改成"),
    ({"p": {"kind": "human", "rules": "r"}}, "只能改成"),
    ({"p": {"kind": "human", "command": "x"}}, "只能改成"),
    ({"h": {"kind": "model", "rules": " "}}, "rules"),
    ({"h": {"kind": "model", "rules": "x" * 8001}}, "8000"),
    ({"h": {"kind": "model", "rules": "\ud800"}}, "surrogates"),
    # 一项可以、另一项不行：整个不改
    ({"p": {"kind": "human"}, "nope": {"kind": "human"}}, "nope"),
    ({"p": {"kind": "human"}, "h": {"kind": "model", "rules": ""}}, "rules"),
])
def test_assign_rejects_and_changes_nothing(k, items, expect):
    task, version = proposed(k, P, M, H)
    before = k.task(task)
    with pytest.raises(ValueError, match=expect):
        k.assign(task, version, items)
    assert k.task(task) == before


def test_assign_needs_a_proposed_task_and_the_current_version(k):
    change = {"h": {"kind": "model", "rules": "r"}}
    task, version = proposed(k, P, H)
    for bad in (version - 1, version + 1):
        with pytest.raises(Conflict, match="请重新查看"):
            k.assign(task, bad, change)
    for bad in (str(version), None, True):
        with pytest.raises(ValueError):
            k.assign(task, bad, change)
    k.approve(task, version)
    with pytest.raises(Conflict, match="proposed"):
        k.assign(task, version, change)
    with pytest.raises(Conflict):
        k.assign(k.create_chat("聊", USD), 1, {"close": {"kind": "model", "rules": "r"}})


def test_assign_over_http_only_for_the_owner(tmp_path):
    async def main():
        async with front_world(tmp_path) as w:
            root = w.chat()
            h, _ = await w.front(root)
            child = (await propose(h, USD))[1]["task_id"]
            await w.until(lambda: w.task(child)["contract_version"] == 2)
            url = f"/v1/tasks/{child}/kinds"
            body = {"version": 2, "items": {"nice": {"kind": "model", "rules": "r"}}}
            token = h.packet["kernel"]["token"]
            async with aiohttp.ClientSession() as session:  # 前台（也就是 Run）的凭证
                for headers in (auth(token), {}):
                    async with session.post(w.url + url, headers=headers, json=body) as r:
                        assert r.status == 401
            assert (await h.call("POST", url, json=body))[0] == 401
            assert w.task(child)["contract_version"] == 2

            other = w.kernel.create_project("别人的", USD, tenant="other")
            w.kernel.set_contract(other, contract(H))
            status, found = await w.request("POST", f"/v1/tasks/{other}/kinds",
                                            json={"version": 2, "items": {"h": {"kind": "model", "rules": "r"}}})
            assert status == 404 and w.task(other)["contract_version"] == 2, found
            assert (await w.request("POST", url, json={"version": 2}))[0] == 400
            assert (await w.request("POST", url, json={**body, "version": 1}))[0] == 409
            status, found = await w.request("POST", url, json={"version": 2, "items": {"nice": {"kind": "program"}}})
            assert status == 400 and "重新起草" in found["error"]
            status, found = await w.request("POST", url, json=body)
            assert status == 200 and found["contract_version"] == 3, found

            # 前台看得到类别和规则
            status, shown = await h.call("GET", f"/v1/run/tasks/{child}")
            assert {"kind": "model", "rules": "r"}.items() <= next(
                i for i in shown["acceptance"] if i["id"] == "nice").items()

    run(main())


def test_draft_returns_model_items_and_the_command_line_shows_them(tmp_path):
    async def main():
        async with drafting(tmp_path) as w:
            task = w.fresh()
            w.proxy.replies = [reply({"goal": "g", "acceptance": [M, H]})]
            code, out = await w.ens("draft", f"T{task}")
            assert code == 0 and "按规则判" in out and M["rules"] in out, out
            asked = w.proxy.asked[-1]
            schema = asked["tools"][0]["input_schema"]["properties"]["acceptance"]["items"]["properties"]
            assert schema["kind"]["enum"] == ["program", "model", "human"] and "rules" in schema
            assert "kind=model" in asked["system"] and "由程序和人" not in asked["system"]
            assert w.task(task)["contract"]["acceptance"] == [M, H]
            for args in (("contract", f"T{task}"), ("status", f"T{task}")):
                assert M["rules"] in (await w.ens(*args))[1]

            w.sb.script = idle_script
            code, out = await w.ens("approve", f"T{task}", "--yes")
            assert code == 0, out
            await w.state(task, State.RUNNING)
            run_id = w.task(task)["runs"][-1]["id"]
            w.kernel.submit(run_id, {"summary": "s", "known_issues": [], "artifacts": []})
            w.d.wake.set()
            await w.until(lambda: w.kernel.accepting() and w.kernel.accepting()[0]["checked"])
            code, out = await w.ens("status", f"T{task}")
            assert "待你判定 [m] 结论有依据（按规则判）" in out and "规则：" + M["rules"] in out, out
            code, out = await w.ens("accept", f"T{task}", "--yes")
            assert code == 0 and "完成" in out, out
            assert "通过  （按规则判）结论有依据" in (await w.ens("status", f"T{task}"))[1]

    run(main())


@pytest.mark.parametrize("auto", [False, True])
def test_drafting_does_not_overwrite_an_assignment(tmp_path, auto):
    async def main():
        async with drafting(tmp_path) as w:
            request = None
            if auto:
                root = w.kernel.create_chat("聊", 10 * USD)
                w.kernel.message(root, "x")
                front = w.kernel.start_run(root)
                task = w.kernel.propose(front, "写 add", "coding", USD)
                w.kernel.set_contract(task, contract(P, H))
                w.proxy.gate, w.proxy.replies = asyncio.Event(), [reply()]
                w.kernel.redraft(front, task, "加点东西")  # 自动起草
                w.d.wake.set()
            else:
                task = w.fresh()
                w.kernel.set_contract(task, contract(P, H))
                w.proxy.gate, w.proxy.replies = asyncio.Event(), [reply()]
                request = asyncio.create_task(w.request(task))
            await w.until(lambda: w.proxy.asked)
            status, body = await w.post(f"/v1/tasks/{task}/kinds",
                                        {"version": 2, "items": {"h": {"kind": "model", "rules": "人定的"}}})
            assert status == 200, body
            w.proxy.gate.set()
            if request:
                status, body = await request
                assert status == 409 and "没有保存" in body["error"], body
            await w.until(lambda: not w.d.drafting and not w.proxy.enabled())
            await asyncio.sleep(0.3)
            t = w.task(task)
            assert t["contract_version"] == 3 and t["contract"]["acceptance"][1]["rules"] == "人定的"
            assert not any(e["actor"] == "model" or e["kind"] == "draft_failed" for e in t["events"])
            assert len(w.proxy.asked) == 1 and not w.kernel.undrafted()  # 人改过，之前的请求作废

    run(main())
