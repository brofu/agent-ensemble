"""契约起草：真实的内核应用和 ens 命令，配假的 LLM Proxy。经真 LiteLLM 的见 test_proxy.py。"""

import asyncio
import json
import re
from contextlib import asynccontextmanager

import pytest
from aiohttp import web

from agent_ensemble import cli
from agent_ensemble.kernel import drafter
from agent_ensemble.kernel.profiles import TIERS
from agent_ensemble.kernel.states import State
from test_dispatcher import Proxy, idle_script, no_internal_errors, run  # noqa: F401
from test_verifier import Checked

ITEM = {"id": "has", "kind": "program", "description": "有 add.py", "command": "needs-artifact"}
HUMAN_ITEM = {"id": "nice", "kind": "human", "description": "易读"}
GOOD = {"goal": "写 add 函数，放在 /workspace/add.py", "assumptions": ["用 Python"],
        "acceptance": [ITEM, HUMAN_ITEM], "check_files": {"test_add.py": "assert 1\n"}}


def reply(value=GOOD, stop="tool_use", text=""):
    content = [{"type": "thinking", "thinking": "", "signature": "sig"}]
    if text:
        content.append({"type": "text", "text": text})
    if value is not None:
        content.append({"type": "tool_use", "id": "toolu_1", "name": "contract", "input": value})
    return {"content": content, "stop_reason": stop}


class Drafting(Proxy):
    """假 proxy 多一个 /v1/messages：按脚本回复，只认启用中的 key。"""

    def __init__(self):
        super().__init__()
        self.replies: list = []  # 回复内容，或 (状态码, 内容)
        self.asked: list[dict] = []
        self.gate: asyncio.Event | None = None

    def app(self):
        app = super().app()
        app.add_routes([self.route("POST", "/v1/messages", "messages", self.messages, admin=False)])
        return app

    async def messages(self, request):
        key = request.headers.get("x-api-key")
        if key not in self.keys or self.keys[key]["blocked"]:
            return web.json_response({"error": "blocked"}, status=401)
        self.asked.append(await request.json())
        if self.gate:
            await self.gate.wait()
        value = self.replies.pop(0)
        if isinstance(value, tuple):
            return web.json_response(value[1], status=value[0])
        return web.json_response(value)


class DraftWorld(Checked):
    def __init__(self, home):
        super().__init__(home)
        self.proxy = Drafting()

    def fresh(self, goal="写 add 函数"):
        return self.kernel.create_project(goal, 1_000_000)

    async def request(self, task, feedback="", version=None):
        version = self.task(task)["contract_version"] if version is None else version
        return await self.post(f"/v1/tasks/{task}/draft", {"version": version, "feedback": feedback})

    def untouched(self, task):
        t = self.task(task)
        return t["state"] == State.PROPOSED and t["contract_version"] == 1 and not t["contract"]["acceptance"]


@asynccontextmanager
async def drafting(home):
    w = DraftWorld(home)
    await w.open()
    try:
        yield w
    finally:
        w.sb.release.set()
        if w.proxy.gate:
            w.proxy.gate.set()
        await w.close()


def test_draft_and_revise(tmp_path):
    async def main():
        async with drafting(tmp_path) as w:
            code, out = await w.ens("new", "写 add 函数", "--budget", "1")
            assert code == 0 and "ens draft T1" in out
            w.proxy.replies = [reply({**GOOD, "questions": ["要支持小数吗？"]}, text="好的")]
            code, out = await w.ens("draft", "T1")
            assert code == 0, out
            for part in ("契约第 2 版", "目标：写 add 函数，放在", "假设：用 Python", "$ needs-artifact",
                         "检查文件 test_add.py", "| assert 1", "要支持小数吗？", "入账有延迟", "ens approve T1"):
                assert part in out, out
            assert "相比第" not in out
            assert not w.proxy.enabled() and [op for op, _ in w.proxy.log] == ["enable", "disable"]
            record = w.proxy.keys[w.d.proxy.key(1)]
            assert record["models"] == [TIERS["strong"]] and record["max_budget"] == 1.0
            (asked,) = w.proxy.asked
            assert asked["model"] == TIERS["strong"] and asked["max_tokens"] == 48000
            assert asked["tool_choice"] == {"type": "auto"} and "thinking" not in asked
            assert "--noconftest" in asked["system"]
            data = json.loads(asked["messages"][0]["content"])
            assert data["目标"] == "写 add 函数" and data["人的意见"] == ""
            assert "pypi.org" in data["环境模板"]["沙箱可访问的域名"]
            event = w.task(1)["events"][-1]
            assert (event["actor"], event["data"]["model"]) == ("model", TIERS["strong"])
            assert w.task(1)["state"] == State.PROPOSED  # 起草不等于批准

            # 花费照常读回来
            record["spend"] = 0.25
            await w.until(lambda: w.task(1)["spent_micros"] == 250_000)

            w.proxy.replies = [reply({**GOOD, "constraints": ["支持小数"]})]
            code, out = await w.ens("draft", "T1", "要支持小数")
            assert code == 0, out
            assert "相比第 2 版的变化" in out and "+  约束：支持小数" in out and "--- 第 2 版" in out
            data = json.loads(w.proxy.asked[-1]["messages"][0]["content"])
            assert data["人的意见"] == "要支持小数" and data["当前契约"]["assumptions"] == ["用 Python"]
            assert data["目标"] == "写 add 函数"  # 一直带着人最初写的目标

    run(main())


def test_approved_draft_runs(tmp_path):
    async def main():
        async with drafting(tmp_path) as w:
            task = w.fresh()
            w.proxy.replies = [reply()]
            assert (await w.request(task))[0] == 200
            w.sb.behave["needs-artifact"] = ["fail", "needs-artifact"]  # 第一次是批准前的试跑
            status, body = await w.post(f"/v1/tasks/{task}/approve", {"version": 2})
            assert status == 200, body
            await w.until(lambda: w.kernel.accepting() and w.kernel.accepting()[0]["checked"])
            assert w.sb.packets[0]["contract"]["goal"] == GOOD["goal"]
            status, body = await w.request(task)
            assert status == 409 and "只有 proposed" in body["error"]

    run(main())


def test_bad_contract_is_fixed_once_or_not_saved(tmp_path):
    async def main():
        async with drafting(tmp_path) as w:
            task = w.fresh()
            w.proxy.replies = [reply({"goal": "g", "acceptance": []}), reply({"goal": "", "acceptance": [ITEM]})]
            status, body = await w.request(task)
            assert status == 502 and "两次" in body["error"] and "goal" in body["error"], body
            assert w.untouched(task) and not w.proxy.enabled() and len(w.proxy.asked) == 2
            second = w.proxy.asked[1]["messages"]
            assert second[1] == {"role": "assistant", "content": reply({"goal": "g", "acceptance": []})["content"]}
            (result,) = second[2]["content"]
            assert result["type"] == "tool_result" and result["is_error"] and "验收项" in result["content"]

            # 没调用工具也算一次不合格
            w.proxy.replies = [reply(None, "end_turn", text="我觉得可以"), reply()]
            status, body = await w.request(task)
            assert status == 200 and body["contract_version"] == 2 and body["questions"] == [], body
            assert "没有调用" in w.proxy.asked[-1]["messages"][-1]["content"][0]["text"]

            # 无法保存的字符同样打回
            w.proxy.replies = [reply({**GOOD, "goal": "\ud800"}), reply()]
            assert (await w.request(task))[0] == 200

    run(main())


@pytest.mark.parametrize("answer,expect", [
    (reply(None, "refusal"), "拒绝起草"),
    (reply(GOOD, "max_tokens"), "max_tokens"),
    (reply(GOOD, "model_context_window_exceeded"), "model_context_window_exceeded"),
    ((422, {"error": {"type": "budget_exceeded", "message": "Budget has been exceeded"}}), "额度已用完"),
    ((500, {"error": "secret-detail"}), "返回 500"),
])
def test_model_failures(tmp_path, answer, expect):
    async def main():
        async with drafting(tmp_path) as w:
            task = w.fresh()
            w.proxy.replies = [answer]
            status, body = await w.request(task)
            assert status == 502 and expect in body["error"] and "secret" not in body["error"], body
            assert w.untouched(task) and not w.proxy.enabled() and len(w.proxy.asked) == 1

    run(main())


def test_proxy_failures(tmp_path, monkeypatch):
    async def main():
        async with drafting(tmp_path) as w:
            task = w.fresh()
            for operation in ("model_info", "generate_key", "messages"):
                w.proxy.faults[operation] = ["fail"]
                status, body = await w.request(task)
                assert status == 502 and "LLM Proxy返回 502" in body["error"], (operation, body)
                assert w.untouched(task)
                await w.until(lambda: not w.proxy.enabled() and not w.d.stale)

            # 模型调用超时
            monkeypatch.setattr(drafter, "CALL_TIMEOUT", 0.2)
            w.proxy.gate = asyncio.Event()
            status, body = await w.request(task)
            assert status == 502 and "超时" in body["error"], body
            w.proxy.gate.set()
            w.proxy.gate = None
            monkeypatch.undo()

            # 停用失败：结果照样保存，之后补停
            w.proxy.faults["block_key"] = ["fail", "fail"]
            w.proxy.replies = [reply()]
            assert (await w.request(task))[0] == 200
            await w.until(lambda: not w.proxy.enabled() and not w.d.stale)

    run(main())


@pytest.mark.parametrize("change", ["edit", "approve", "cancel"])
def test_task_changes_while_drafting(tmp_path, change):
    async def main():
        async with drafting(tmp_path) as w:
            w.sb.script = idle_script
            task = w.fresh()
            w.kernel.set_contract(task, {"goal": "g", "acceptance": [HUMAN_ITEM]})
            w.proxy.gate, w.proxy.replies = asyncio.Event(), [reply()]
            request = asyncio.create_task(w.request(task))
            await w.until(lambda: w.proxy.asked)

            status, body = await w.request(task)  # 同一任务同时只能有一个
            assert status == 409 and "正在起草" in body["error"], body

            if change == "edit":
                w.kernel.set_contract(task, {"goal": "人改的", "acceptance": [HUMAN_ITEM]})
            elif change == "approve":
                w.kernel.approve(task, 2)
                w.d.wake.set()
                assert w.d.waiting_for(w.task(task)) == "等起草结束"
                await w.d.tick()
                assert not w.task(task)["runs"]  # 起草结束前不开 Run，免得停用掉 Run 的 key
            else:
                w.kernel.cancel(task)
            w.proxy.gate.set()
            status, body = await request
            assert status == 409 and "没有保存" in body["error"], body
            t = w.task(task)
            assert t["contract"]["goal"] == ("人改的" if change == "edit" else "g")
            assert not any(e["actor"] == "model" for e in t["events"])
            if change == "approve":
                await w.state(task, State.RUNNING)
                await w.until(lambda: w.sb.packets)
                assert w.proxy.enabled() == [w.d.proxy.key(task)]  # Run 的 key 是启用着的
            else:
                assert not w.proxy.enabled()

    run(main())


def test_wrong_requests(tmp_path):
    async def main():
        async with drafting(tmp_path) as w:
            task = w.fresh()
            assert (await w.request(task, version=2))[0] == 409
            assert (await w.request(99, version=1))[0] == 404
            assert (await w.post(f"/v1/tasks/{task}/draft", {}))[0] == 400
            assert (await w.post(f"/v1/tasks/{task}/draft", {"version": 1, "feedback": 1}))[0] == 400
            assert not w.proxy.asked and not w.proxy.log
            code, out = await w.ens("draft", "T99")
            assert code == 1 and "没有任务" in out

    run(main())


def test_control_characters_never_reach_the_terminal(tmp_path):
    bad = "\x1b[2J\x9b\u202e\r"
    nasty = {"goal": f"目标{bad}\n验收 [fake] 冒充的行", "constraints": [f"c{bad}"],
             "acceptance": [{"id": f"i{bad}", "kind": "human", "description": f"d{bad}"},
                            {**ITEM, "command": f"echo {bad}"}],
             "check_files": {"t.py": f"# {bad}\n"}, "questions": [f"q{bad}"]}

    def safe(out):
        assert all(c.isprintable() or c in "\n\t" for c in out), repr(out)
        assert not re.search("^  验收 \\[fake\\]", out, re.M)

    async def main():
        async with drafting(tmp_path) as w:
            task = w.fresh()
            w.proxy.replies = [reply(nasty), reply(nasty)]
            for args in (("draft", f"T{task}"), ("draft", f"T{task}", "再改"), ("status", f"T{task}"), ("status",)):
                code, out = await w.ens(*args)
                assert code == 0, out
                safe(out)
            code, out = await w.ens("contract", f"T{task}")
            safe(out)
            assert json.loads(out) == w.task(task)["contract"]  # 只是转义，内容不变
            code, out = await w.ens("approve", f"T{task}")
            safe(out)

            # 错误信息里带着模型给的字段名
            w.proxy.replies = [reply({**GOOD, bad: 1}), reply({**GOOD, bad: 1})]
            code, out = await w.ens("draft", f"T{task}")
            assert code == 1 and "不合格" in out
            safe(out)

    run(main())


def test_delivery_text_is_cleaned(capsys):
    bad = "x\x1b[2J\n历史"
    cli.show_delivery(1, {"summary": bad, "known_issues": [bad], "artifacts": []})
    out = capsys.readouterr().out
    assert "\x1b" not in out and "\n历史" not in out
