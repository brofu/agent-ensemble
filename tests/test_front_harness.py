"""前台 harness：真实子进程 + 真实记忆服务 + 假内核、假模型。最后一个测试换成真实内核和调度器。"""

import asyncio
import json
import os
import secrets
import shutil
import signal
import sys
import time
import uuid
from datetime import timedelta
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from agent_ensemble.gateway import TASK_HEADER
from agent_ensemble.harness.run import load_packet
from agent_ensemble.kernel import dispatcher as dispatching
from agent_ensemble.kernel.kernel import Kernel as RealKernel
from agent_ensemble.kernel.server import make_app
from agent_ensemble.memory import server as memory
from agent_ensemble.sandbox import server as sandbox
from agent_ensemble.sandbox.harness import HarnessInfo
from agent_ensemble.sandbox.provider import SandboxInfo
from fake_model import Fail, Model, Wait, blocks, text_of
from test_dispatcher import HUMAN, auth, no_internal_errors  # noqa: F401
from test_draft import HUMAN_ITEM, Drafting, reply
from test_harness import LEAD, WORKER, Kernel, LocalProvider, World, builtins

SESSION = str(uuid.uuid5(uuid.NAMESPACE_URL, "ens:test:1"))
TASK = {"id": 2, "goal": "写小游戏", "profile": "web", "state": "proposed", "reason": None,
        "budget_micros": 2_500_000, "spent_micros": 10_000}
DETAIL = {**TASK, "acceptance": [HUMAN_ITEM], "delivery": None, "checks": None, "question": None}
PROPOSE = ("propose_task", {"goal": "写一个贪吃蛇", "profile": "web", "budget_usd": 2.5})
FRONT_NAMES = {f"mcp__front__{n}" for n in (
    "propose_task", "propose_plan", "list_tasks", "read_task", "suggest_change", "answer_task", "read_artifact")}


class Drop:
    """假内核收到请求后直接断开，对方不知道结果。"""


class FrontKernel(Kernel):
    """按脚本给消息；回复够数之后对消息查询回答“Run 已结束”，harness 随之退出。"""

    def __init__(self):
        super().__init__()
        self.inbox, self.replied, self.upto = [], [], 0
        self.until = 0  # 累计收到这么多条回复后结束 Run
        self.next_id = 0

    def say(self, text="你好", sender="human", data=None, kind="chat"):
        self.next_id += 1
        self.inbox.append({"id": self.next_id, "sender": sender, "kind": kind, "text": text, "data": data or {},
                           "at": "t"})

    def app(self):
        app = web.Application()
        app.router.add_route("*", "/v1/run/{what:.*}", self.handle)
        return app

    async def handle(self, request):
        assert request.headers["Authorization"] == f"Bearer {self.token}"
        what = request.match_info["what"]
        body = dict(request.query) if request.method == "GET" else await request.json()
        self.calls.append((what, body))
        if self.replies.get(what):
            status, answer = self.replies[what].pop(0)
            if status is Drop:
                request.transport.close()
                return web.Response()
            if isinstance(status, Wait):
                await asyncio.sleep(status.seconds)
                status = status.step
            return web.json_response(answer, status=status)
        if what == "messages":
            pending = [m for m in self.inbox if m["id"] > self.upto]
            if len(self.replied) >= self.until:
                return web.json_response({"error": "Run 已结束", "kind": "run_ended"}, status=409)
            if not pending:
                await asyncio.sleep(0.05)
            return web.json_response({"messages": pending})
        if what == "reply":
            self.replied.append(body["text"])
            self.upto = body["upto"]
            return web.json_response({"pending": False})
        if what == "budget":
            return web.json_response({"budget_micros": 10_000_000, "spent_micros": 1_000_000})
        if what == "propose":
            return web.json_response({"task_id": 2})
        if what == "propose_plan":
            return web.json_response({"tasks": {"a": 3, "b": 4}})
        if what == "tasks":
            return web.json_response({"tasks": [TASK]})
        if what == "tasks/2":
            return web.json_response(DETAIL)
        return web.json_response({})


class FrontWorld(World):
    """一个前台任务的外部环境，可以先后开几个 Run。"""

    def __init__(self, tmp, name="w", front=(), until=1, say=("你好",)):
        super().__init__(tmp, name)
        self.model, self.kernel = Model(front=front), FrontKernel()
        self.kernel.until = until
        for text in say:
            self.kernel.say(text)
        self.runs = []

    async def grant(self):
        name = f"r{len(self.runs) + 1}"
        token = self.tokens[f"memory-{name}"] = self.tokens["memory"] = f"{name}-" + secrets.token_urlsafe(32)
        async with self.http.put(self.url("memory") + f"/v1/runs/{name}/grant", json={
                "token": token, "expires_at": time.time() + 300, "previous": self.runs}) as r:
            assert r.status == 200, await r.text()

    async def next_run(self):
        self.runs.append(f"r{len(self.runs) + 1}")
        await self.grant()

    def packet(self):
        return {"run_id": f"r{len(self.runs) + 1}", "contract": {"goal": "我的游戏"}, "profile": "front",
                "lead_model": LEAD, "worker_model": WORKER, "max_output_tokens": 4096, "session": SESSION,
                "model": {"url": self.url("model"), "key": self.tokens["key"]},
                "kernel": {"url": self.url("kernel"), "token": self.kernel.token},
                "memory": {"url": self.url("memory"), "token": self.tokens["memory"]},
                **self.packet_changes}

    async def session(self, run="r1"):
        async with self.http.get(self.url("memory") + f"/v1/runs/{run}/entries?limit=1000") as r:
            return (await r.json())["entries"]

    def requests(self):
        return [r for r in self.model.requests if r["who"] == "front"]

    def results(self):
        return self.model.results("front")

    def prompt(self, index=-1):
        return json.dumps(self.requests()[index]["body"]["messages"], ensure_ascii=False)

    async def wait(self, condition, seconds=30):
        async with asyncio.timeout(seconds):
            while not condition():
                await asyncio.sleep(0.02)

    async def kill(self, proc):
        """像容器被杀一样，harness 和 CLI 一起强杀。"""
        children = [p for p in self.leftovers() if p != proc.pid]
        proc.kill()
        for pid in children:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        await proc.communicate()
        await self.wait(lambda: not self.leftovers())
        shutil.rmtree(self.base)


def go(*worlds, timeout=60):
    async def one(world):
        async with world:
            await world.finish(await world.start(), timeout)
            world.log = await world.session()
            world.check_secrets(json.dumps(world.log, ensure_ascii=False))

    async def main():
        await asyncio.gather(*(one(w) for w in worlds))

    asyncio.run(main())


def reasons(world):
    return [c["reason"] for c in world.kernel.of("fail")]


def well_formed(messages):
    """每个工具调用在紧接着的一条里有结果，反之亦然。否则真实接口会拒绝。"""
    for i, m in enumerate(messages):
        uses = {b["id"] for b in blocks(m) if b["type"] == "tool_use"}
        if uses:
            assert uses == {b["tool_use_id"] for b in blocks(messages[i + 1]) if b["type"] == "tool_result"}
        found = {b["tool_use_id"] for b in blocks(m) if b["type"] == "tool_result"}
        if found:
            assert found <= {b["id"] for b in blocks(messages[i - 1]) if b["type"] == "tool_use"}


def test_one_turn_options_and_tools(tmp_path):
    w = FrontWorld(tmp_path, front=["先说清想要什么游戏？"], say=())
    w.kernel.say("做个游戏")
    w.kernel.say("任务 2 起草好了", "system", {"task_id": 2}, "notice")
    w.kernel.say("用什么？", "task", {"task_id": 2, "question_id": 3}, "question")
    w.kernel.replies["recent"] = [(200, {"messages": [{"id": 41, "text": "以前说过的话"}]})]
    go(w)
    assert w.code == 0 and w.out == b"" and not reasons(w), w.err
    assert w.kernel.of("reply") == [{"text": "先说清想要什么游戏？", "upto": 3}]
    assert w.kernel.of("messages")[0] == {"wait": "30"}
    (request,) = w.requests()
    body = request["body"]
    assert {t["name"] for t in body["tools"]} == FRONT_NAMES and body["model"] == LEAD
    system = json.dumps(body["system"], ensure_ascii=False)
    assert all(t in system for t in ("前台", "我的游戏", "总共 $10.0000，开始时已花 $1.0000", "不要重复提出"))
    sent = text_of(body["messages"][0]["content"])
    assert json.loads(sent[sent.index("[{"):sent.rindex("}]") + 2]) == [
        {"编号": 1, "from": "人", "text": "做个游戏", "data": {}},
        {"编号": 2, "from": "系统通知", "text": "任务 2 起草好了", "data": {"task_id": 2}},
        {"编号": 3, "from": "子任务提问", "text": "用什么？", "data": {"task_id": 2, "question_id": 3}}]
    assert "以前说过的话" in sent and '"编号": 41' in sent
    assert all(t in system for t in ("answer_task", "拿不准", "不能代答"))
    description = next(t["description"] for t in body["tools"] if t["name"] == "mcp__front__propose_task")
    assert all(t in description for t in ("coding", "web", "research", "strong", "light")) and "front" not in description
    assert w.log and all(e["subpath"] == "" for e in w.log)


def test_two_turns_and_resume_in_a_new_process(tmp_path):
    w = FrontWorld(tmp_path, front=["第一答", "第二答", "第三答", "第四答"], until=2, say=("第一问",))

    async def main():
        async with w:
            proc = await w.start()
            await w.wait(lambda: w.kernel.replied)
            w.kernel.say("第二问")
            await w.finish(proc)
            assert w.code == 0, w.err
            for number, question in ((2, "第三问"), (3, "第四问")):  # 新进程、新 Run
                await w.next_run()
                w.kernel.until += 1
                w.kernel.say(question)
                await w.finish(await w.start())
                assert w.code == 0 and not reasons(w), w.err
            logs = [await w.session(run) for run in ("r1", "r2", "r3")]
            w.check_secrets(json.dumps(logs, ensure_ascii=False))
            return logs

    logs = asyncio.run(main())
    assert w.kernel.replied == ["第一答", "第二答", "第三答", "第四答"]
    assert all(t in w.prompt(1) for t in ("第一问", "第一答", "第二问"))
    assert all(t in w.prompt(2) for t in ("第一问", "第一答", "第二问", "第二答", "第三问"))
    assert all(t in w.prompt() for t in ("第一问", "第二答", "第三问", "第三答", "第四问"))
    assert w.prompt().count("第一答") == 1  # 旧记录没有被重复读进来
    well_formed(w.requests()[-1]["body"]["messages"])
    # 各 Run 只写到自己名下
    assert "第三问" not in json.dumps(logs[0], ensure_ascii=False)
    assert "第三问" in json.dumps(logs[1], ensure_ascii=False)
    assert "第一问" not in json.dumps(logs[1] + logs[2], ensure_ascii=False)


@pytest.mark.parametrize("when", ["reply", "tool", "after_tool"])
def test_killed_midway_then_resumed(tmp_path, when):
    """回复途中、工具调用途中、工具返回之后被强杀，新 Run 都能接着处理同一批消息。"""
    script = {"reply": [Wait(60, "没用")], "tool": [PROPOSE], "after_tool": [PROPOSE, Wait(60, "没用")]}[when]
    w = FrontWorld(tmp_path, front=["好的", *script], until=2, say=("打个招呼",))
    if when == "tool":
        w.kernel.replies["propose"] = [(Wait(30, 200), {"task_id": 2})]

    async def main():
        async with w:
            proc = await w.start()
            await w.wait(lambda: w.kernel.replied)
            w.kernel.say("帮我做贪吃蛇")
            await w.wait({"reply": lambda: len(w.requests()) == 2, "tool": lambda: w.kernel.of("propose"),
                          "after_tool": lambda: len(w.requests()) == 3}[when])
            await asyncio.sleep(0.5)  # 让抄送送到
            await w.kill(proc)
            w.model.steps["front"] = [("list_tasks", {}), "接着办好了"]
            await w.next_run()
            await w.finish(await w.start())

    asyncio.run(main())
    assert w.code == 0 and not reasons(w), w.err
    assert w.kernel.replied == ["好的", "接着办好了"] and w.kernel.of("reply")[-1]["upto"] == 2
    messages = w.requests()[-1]["body"]["messages"]
    well_formed(messages)
    last = next(m for m in reversed(messages) if "帮我做贪吃蛇" in json.dumps(m, ensure_ascii=False))
    assert "已经提出过的子任务" in json.dumps(last, ensure_ascii=False)  # 程序附上，不靠模型自己去查
    if when == "tool":  # CLI 给没有结果的调用补上“已中断”
        assert "interrupted" in w.prompt()
    assert "打个招呼" in w.prompt() and "帮我做贪吃蛇" in w.prompt() and "好的" in w.prompt()


def test_tools_and_errors(tmp_path):
    w = FrontWorld(tmp_path, front=[
        PROPOSE,
        ("propose_task", {**PROPOSE[1], "budget_usd": 1, "lead_tier": "light", "worker_tier": "light"}),
        ("propose_task", {**PROPOSE[1], "budget_usd": -1}),
        ("propose_task", {**PROPOSE[1], "budget_usd": "很多"}),
        ("propose_task", {"goal": "g", "profile": "web"}),
        ("list_tasks", {}), ("read_task", {"task_id": 2}), ("read_task", {"task_id": "二"}),
        ("suggest_change", {"task_id": 2, "feedback": "加音效"}), ("suggest_change", {"task_id": 0, "feedback": "x"}),
        ("read_task", {"task_id": 9}), PROPOSE, PROPOSE, PROPOSE, "办完了"])
    w.kernel.replies["tasks/9"] = [(404, {"error": "没有任务 9"})]
    ok = (200, {"task_id": 2})
    w.kernel.replies["propose"] = [
        ok, ok, (503, {"error": "代理超时，子任务没有建立，请稍后重试"}), (Drop, None), (500, {"error": "内部"})]
    go(w)
    assert w.code == 0 and not reasons(w) and w.kernel.replied == ["办完了"], w.err
    results = w.results()
    texts = [text for _, _, text in results]
    assert [error for _, error, _ in results] == [
        False, False, True, True, True, False, False, True, False, True, True, True, True, True], results
    assert "任务编号 2" in texts[0] and "批准" in texts[0]
    assert '"预算（美元）": 2.5' in texts[5] and '花费（美元，可能晚几秒）": 0.01' in texts[5] and "写小游戏" in texts[5]
    assert "易读" in texts[6] and "验收项" in texts[6]
    assert texts[10] == "没有任务 9" and "请稍后重试" in texts[11]
    assert all("list_tasks" in t and "不要直接重提" in t for t in texts[12:14]), texts[12:14]
    sent = w.kernel.of("propose")
    assert len(sent) == 5  # 结果未知时不自动重提
    assert sent[0] == {"goal": "写一个贪吃蛇", "profile": "web", "budget_micros": 2_500_000}
    assert sent[1]["lead_tier"] == sent[1]["worker_tier"] == "light" and sent[1]["budget_micros"] == 1_000_000
    assert w.kernel.of("tasks/2/redraft") == [{"feedback": "加音效"}]


def test_propose_plan_tool(tmp_path):
    first = {"key": "a", "goal": "查资料", "profile": "research", "budget_usd": 1}
    last = {"key": "b", "goal": "合并", "profile": "coding", "budget_usd": 2.5, "needs": ["a", 2],
            "lead_tier": "light"}
    w = FrontWorld(tmp_path, front=[
        ("propose_plan", {"tasks": [first, last]}),
        ("propose_plan", {"tasks": []}), ("propose_plan", {"tasks": [{"key": "a"}]}),
        ("propose_plan", {"tasks": [{**first, "budget_usd": -1}]}),
        ("propose_plan", {"tasks": [{**first, "needs": [1.5]}]}),
        "提好了"])
    go(w)
    assert w.code == 0 and not reasons(w), w.err
    results = w.results()
    assert [error for _, error, _ in results] == [False, True, True, True, True], results
    assert "a 是任务 3，b 是任务 4" in results[0][2]
    assert w.kernel.of("propose_plan") == [{"tasks": [
        {"key": "a", "goal": "查资料", "profile": "research", "budget_micros": 1_000_000, "needs": []},
        {"key": "b", "goal": "合并", "profile": "coding", "budget_micros": 2_500_000, "needs": ["a", 2],
         "lead_tier": "light"}]}]


def test_builtin_tools_and_subagents_are_refused(tmp_path):
    host = tmp_path / "host"
    (host / "dir").mkdir(parents=True)
    (host / "secret.txt").write_text("HOSTSECRET-CONTENT\n")
    mention = f"看 @{host}/secret.txt 和 @../../secret.txt"
    agent = {"description": "d", "prompt": "p", "subagent_type": "worker"}
    attacks = [*builtins(host), ("Agent", agent), ("Agent", {**agent, "subagent_type": "general-purpose"}),
               ("mcp__kernel__submit", {"summary": "s", "artifacts": []}), ("mcp__sandbox__bash", {"command": "ls"})]
    w = FrontWorld(tmp_path, front=[*attacks, "没做成"], say=(mention,))
    go(w)
    assert w.code == 0 and w.kernel.replied == ["没做成"], w.err
    assert sorted(p.name for p in host.iterdir()) == ["dir", "secret.txt"]
    assert (host / "secret.txt").read_text() == "HOSTSECRET-CONTENT\n"
    assert len(w.results()) == len(attacks) and all(error for _, error, _ in w.results()), w.results()
    assert "HOSTSECRET-CONTENT" not in json.dumps([r["body"] for r in w.model.requests] + [w.log])
    assert {r["who"] for r in w.model.requests} <= {"front", "other"}


def test_empty_and_long_replies(tmp_path):
    # 空回复时 CLI 自己会先追问一次，之后才轮到 harness 提醒
    once = FrontWorld(tmp_path, "once", front=["", "", "补上的回复"])
    never = FrontWorld(tmp_path, "never", front=["", "  ", "", "", "不该用到"])
    long = FrontWorld(tmp_path, "long", front=["长" * 30000])
    go(once, never, long)
    assert once.code == 0 and once.kernel.replied == ["补上的回复"] and "请回复人" in once.prompt(), once.err
    assert never.code == 0 and reasons(never) == ["crashed"] and not never.kernel.replied, never.err
    assert len(never.requests()) == 4
    (text,) = long.kernel.replied
    assert len(text) == 20000 and text.endswith("已截断）")


def test_reply_and_message_failures(tmp_path):
    unknown400 = FrontWorld(tmp_path, "u400", front=["答"])
    unknown400.kernel.replies["reply"] = [(Drop, None), (400, {"error": "upto 必须是一条还没处理的消息的编号"})]
    unknown409 = FrontWorld(tmp_path, "u409", front=["答"])
    unknown409.kernel.replies["reply"] = [(500, {}), (409, {"error": "任务不在执行中", "kind": "conflict"})]
    # 上面两种回复被视为已生效：下一批消息是新的
    for w in (unknown400, unknown409):
        w.kernel.replies["messages"] = [
            (200, {"messages": [dict(w.kernel.inbox[0])]}), (500, {}),
            (409, {"error": "Run 已结束", "kind": "run_ended"})]
    refused = FrontWorld(tmp_path, "refused", front=["答"])
    refused.kernel.replies["reply"] = [(400, {"error": "x"})]
    ended = FrontWorld(tmp_path, "ended", front=["答"])
    ended.kernel.replies["reply"] = [(401, {"error": "x"})]
    denied = FrontWorld(tmp_path, "denied", front=["答"])
    denied.kernel.replies["messages"] = [(403, {})]
    model = FrontWorld(tmp_path, "model", front=[Fail(500, {"type": "error", "error": {
        "type": "api_error", "message": "boom"}})] * 4)
    go(unknown400, unknown409, refused, ended, denied, model)
    for w in (unknown400, unknown409, ended):
        assert w.code == 0 and not reasons(w) and len(w.requests()) == 1, (w.tmp.name, w.err, w.kernel.calls)
    assert len(unknown400.kernel.of("reply")) == len(unknown409.kernel.of("reply")) == 2
    assert len(ended.kernel.of("reply")) == 1
    assert reasons(refused) == ["crashed"] and reasons(denied) == ["crashed"] and not denied.requests()
    assert reasons(model) == ["provider_unavailable"] and not model.kernel.replied


def test_memory_failures_mean_no_reply(tmp_path):
    mirror = FrontWorld(tmp_path, "mirror", front=[Wait(4, "想完了")])
    gone = FrontWorld(tmp_path, "gone", front=["答"])

    async def main():
        async with mirror, gone:
            proc = await mirror.start()
            await mirror.wait(mirror.requests)
            await mirror.servers["memory"].close()
            await mirror.finish(proc)
            await gone.servers["memory"].close()  # 一开始就读不出旧对话
            await gone.finish(await gone.start())

    asyncio.run(main())
    for w, why in ((mirror, "抄送"), (gone, "读不出")):
        assert w.code == 0 and reasons(w) == ["crashed"] and not w.kernel.of("reply"), (w.kernel.calls, w.err)
        assert why in w.kernel.of("fail")[0]["detail"]


def test_sigterm_and_credentials(tmp_path):
    busy = FrontWorld(tmp_path, "busy", front=["一", Wait(30, "慢")], until=9)
    polling = FrontWorld(tmp_path, "polling", front=["一"], until=9)

    async def stop(w, proc, ready):
        await w.wait(ready)
        processes = {p: (Path(f"/proc/{p}/cmdline").read_bytes(), Path(f"/proc/{p}/environ").read_bytes())
                     for p in w.leftovers() + [proc.pid]}
        assert list(w.base.rglob("*.jsonl"))  # 对话文件确实在临时目录里
        proc.send_signal(signal.SIGTERM)
        start = time.monotonic()
        await w.finish(proc)  # 检查没有残留进程和临时目录
        assert w.code == 128 + signal.SIGTERM and time.monotonic() - start < 8 and not reasons(w), w.err
        for pid, (cmdline, env) in processes.items():
            for secret in (w.kernel.token, *w.tokens.values()):
                assert secret.encode() not in cmdline
            if pid != proc.pid:
                assert w.kernel.token.encode() not in env and w.tokens["memory"].encode() not in env
                assert w.tokens["key"].encode() in env and b"outer-env" not in env

    async def main():
        async with busy, polling:
            # 恢复出来的会话（SDK 另建配置目录）在被停时也要清干净
            await busy.finish(await _once(busy))
            await busy.next_run()
            busy.kernel.until = 9
            busy.kernel.say("第二问")
            proc = await busy.start()
            await stop(busy, proc, lambda: len(busy.requests()) == 2)
            await stop(polling, await polling.start(), lambda: polling.kernel.replied)

    async def _once(w):
        w.kernel.until = 1
        return await w.start()

    asyncio.run(main())


def test_subscription_credentials(tmp_path):
    w = FrontWorld(tmp_path, front=["好"])
    original = w.packet

    def packet():
        body = original()
        w.tokens["oauth"] = w.tokens.get("oauth") or "oauth-" + secrets.token_urlsafe(32)
        body["model"]["oauth"] = w.tokens["oauth"]
        return body

    w.packet = packet
    go(w)
    assert w.code == 0, w.err
    headers = {k.lower(): v for k, v in w.requests()[0]["headers"].items()}
    assert headers["authorization"] == f"Bearer {w.tokens['oauth']}" and "x-api-key" not in headers
    assert headers[TASK_HEADER.lower()] == w.tokens["key"]


def test_bad_packet():
    good = {"run_id": "r", "contract": {}, "profile": "front", "lead_model": "a", "worker_model": "b",
            "max_output_tokens": 1, "session": SESSION, "model": {"url": "u", "key": "k"},
            "kernel": {"url": "u", "token": "t"}, "memory": {"url": "u", "token": "t"}}
    assert load_packet(json.dumps(good).encode()) == good
    for bad in ({**good, "session": "x"}, {**good, "session": ""}, {**good, "history": []},
                {**good, "sandbox": {"url": "u", "id": "i", "token": "t"}}, {**good, "profile": "coding"},
                {k: v for k, v in good.items() if k != "session"}):
        with pytest.raises(ValueError):
            load_packet(json.dumps(bad).encode())


# ---- 真实内核、调度器、记忆服务和沙箱服务接口 ----


class Boxes(LocalProvider):
    def __init__(self, root):
        super().__init__(root)
        self.boxes = {}

    async def pin(self, image):
        return image

    async def create(self, spec):
        id = f"sb-{secrets.token_hex(4)}"
        self.boxes[id] = SandboxInfo(id, spec.run_id, "running",
                                     time.time() + spec.max_lifetime / timedelta(seconds=1))
        return id


class Processes:
    """代替 Docker：前台和评判的 harness 用子进程跑，别的任务只记下来。"""

    def __init__(self, base):
        base.mkdir()
        self.base, self.running, self.packets = base, {}, []

    async def create(self, run_id, packet, lifetime):
        id = f"ens-h-{secrets.token_hex(8)}"
        self.packets.append(json.loads(packet))
        proc = None
        if self.packets[-1].get("profile") == "front" or "judge" in self.packets[-1]:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "agent_ensemble.harness", "--max-retries", "1", stdin=asyncio.subprocess.PIPE,
                env={**os.environ, "TMPDIR": str(self.base)})
            proc.stdin.write(packet)
            proc.stdin.close()
        self.running[id] = (run_id, proc, time.time() + lifetime)
        return id

    async def list(self, run_id=None):
        return [HarnessInfo(id, run, "running" if proc is None or proc.returncode is None else "exited",
                            proc and proc.returncode, expires)
                for id, (run, proc, expires) in self.running.items() if run_id in (None, run)]

    async def error(self, id):
        return ""

    async def destroy(self, id, stop=True):
        _, proc, _ = self.running.pop(id, (None, None, None))
        if proc and proc.returncode is None:
            proc.terminate()
            await asyncio.wait_for(proc.wait(), 10)

    async def purge(self):
        pass

    async def ensure_network(self):
        pass


def test_with_the_real_kernel(tmp_path):
    """人发消息 → 前台提出任务 → 自动起草 → 前台转告 → 人批准 → 子任务执行；空闲释放后接着聊。"""
    model = Model(front=[("propose_task", {"goal": "写 add", "profile": "coding", "budget_usd": 1}),
                         "已经提出来了", "验收标准起草好了，请批准", "还记得，是 add"],
                  lead=[Wait(60, "不用做")])
    proxy = Drafting()
    proxy.replies = [reply({"goal": "写 add 函数", "acceptance": [HUMAN_ITEM]})]

    async def main():
        harness = Processes(tmp_path / "harness")
        admin = {n: secrets.token_urlsafe(32) for n in ("sandbox", "memory")}
        for name, token in admin.items():
            (tmp_path / f"{name}-admin-token").write_text(token)
        (tmp_path / "proxy-admin-key").write_text(proxy.admin)
        servers = [TestServer(a) for a in (
            sandbox.make_app(Boxes(tmp_path / "ws"), admin["sandbox"], tmp_path / "commands.jsonl", harness),
            memory.make_app(admin["memory"], tmp_path / "memory.db"), proxy.app(), model.app())]
        for server in servers:
            await server.start_server()
        urls = [str(s.make_url("")).rstrip("/") for s in servers]
        config = dispatching.Config(
            tmp_path, sandbox_url=urls[0], memory_url=urls[1], proxy_url=urls[2], harness_sandbox_url=urls[0],
            harness_memory_url=urls[1], harness_model_url=urls[3], front_idle=1, interval=0.05, linger=0.3,
            spend_interval=0.1)
        kernel = RealKernel(tmp_path / "kernel.db")
        dispatcher = dispatching.Dispatcher(kernel, config)
        service = TestServer(make_app(kernel, HUMAN, dispatcher))
        await service.start_server()
        config.harness_kernel_url = str(service.make_url("")).rstrip("/")
        try:
            async with aiohttp.ClientSession(headers=auth(HUMAN)) as client:
                async def human(method, path, **kw):
                    async with client.request(method, str(service.make_url(path)), **kw) as r:
                        assert r.status == 200, await r.text()
                        return await r.json()

                async def until(check):
                    async with asyncio.timeout(30):
                        while not check():
                            await asyncio.sleep(0.05)

                def said():
                    return [m["text"] for m in kernel.messages(root) if m["sender"] == "front"]

                root = (await human("POST", "/v1/projects",
                                    json={"name": "小工具", "budget_micros": 10_000_000}))["root"]["id"]
                await human("POST", f"/v1/projects/{root}/messages", json={"text": "帮我写个 add"})
                await until(lambda: "验收标准起草好了，请批准" in said())
                (child,) = [t for t in kernel.tasks() if t["parent_id"] == root]
                assert child["state"] == "proposed" and child["contract"]["goal"] == "写 add 函数"
                await human("POST", f"/v1/tasks/{child['id']}/approve", json={"version": child["contract_version"]})
                await until(lambda: kernel.task(child["id"])["state"] == "running")
                # 前台空闲释放，再发消息由新 Run 接着聊
                await until(lambda: kernel.task(root)["runs"][0]["ended_at"] and not any(
                    live.task_id == root for live in dispatcher.lives.values()))
                await human("POST", f"/v1/projects/{root}/messages", json={"text": "刚才要写什么？"})
                await until(lambda: "还记得，是 add" in said())
                runs = kernel.task(root)["runs"]
                assert len(runs) == 2 and runs[0]["outcome"] == "released", runs
                await human("POST", f"/v1/tasks/{root}/cancel", json={})
                await until(lambda: not dispatcher.lives)
        finally:
            await service.close()
            kernel.store.close()
            for server in servers:
                await server.close()
        fronts = [p for p in harness.packets if p["profile"] == "front"]
        assert len(fronts) == 2 and fronts[0]["session"] == fronts[1]["session"]
        assert not list((tmp_path / "harness").iterdir())

    asyncio.run(asyncio.wait_for(main(), 90))
    last = [r for r in model.requests if r["who"] == "front"][-1]["body"]
    history = json.dumps(last["messages"], ensure_ascii=False)
    assert all(t in history for t in ("帮我写个 add", "已经提出来了", "请批准", "刚才要写什么"))
    well_formed(last["messages"])


@pytest.mark.parametrize("told", [True, False])
def test_front_answers_a_child_for_the_human(tmp_path, told):
    """人说过：前台直接代答。没说过：前台问人，人在聊天里回答后代答。子任务都接着原来的 Run 跑。"""
    first = "帮我写个 add" + ("，分隔符用逗号" if told else "")
    # 消息编号：1 人、2 前台、3 起草好的通知、4 前台、5 提问；没说过时 6 前台问人、7 人回答
    answer = ("answer_task", {"task_id": 2, "question_id": 5, "text": "用逗号", "basis": 1 if told else 7})
    ask_human = [] if told else ["任务问分隔符用什么？"]
    model = Model(front=[("propose_task", {"goal": "写 add", "profile": "coding", "budget_usd": 1}), "提出来了",
                         "请批准", *ask_human, answer, "替你答了"],
                  lead=[Wait(60, "不用做")])
    proxy = Drafting()
    proxy.replies = [reply({"goal": "写 add 函数", "acceptance": [HUMAN_ITEM]})]

    async def main():
        proxy.gate = asyncio.Event()  # 前台回完第一句才起草好，消息编号就固定了
        harness = Processes(tmp_path / "harness")
        admin = {n: secrets.token_urlsafe(32) for n in ("sandbox", "memory")}
        for name, token in admin.items():
            (tmp_path / f"{name}-admin-token").write_text(token)
        (tmp_path / "proxy-admin-key").write_text(proxy.admin)
        servers = [TestServer(a) for a in (
            sandbox.make_app(Boxes(tmp_path / "ws"), admin["sandbox"], tmp_path / "commands.jsonl", harness),
            memory.make_app(admin["memory"], tmp_path / "memory.db"), proxy.app(), model.app())]
        for server in servers:
            await server.start_server()
        urls = [str(s.make_url("")).rstrip("/") for s in servers]
        config = dispatching.Config(
            tmp_path, sandbox_url=urls[0], memory_url=urls[1], proxy_url=urls[2], harness_sandbox_url=urls[0],
            harness_memory_url=urls[1], harness_model_url=urls[3], front_idle=1, interval=0.05, linger=0.3,
            spend_interval=0.1)
        kernel = RealKernel(tmp_path / "kernel.db")
        service = TestServer(make_app(kernel, HUMAN, dispatching.Dispatcher(kernel, config)))
        await service.start_server()
        config.harness_kernel_url = str(service.make_url("")).rstrip("/")
        try:
            async with aiohttp.ClientSession() as client:
                async def call(method, url, token=HUMAN, **kw):
                    async with client.request(method, url, headers=auth(token), **kw) as r:
                        assert r.status == 200, await r.text()
                        return await r.json()

                async def human(path, **kw):
                    return await call("POST", str(service.make_url(path)), **kw)

                async def until(check):
                    async with asyncio.timeout(30):
                        while not check():
                            await asyncio.sleep(0.05)

                def said():
                    return [m["text"] for m in kernel.messages(root) if m["sender"] == "front"]

                root = (await human("/v1/projects", json={"name": "小工具", "budget_micros": 10_000_000}))["root"]["id"]
                await human(f"/v1/projects/{root}/messages", json={"text": first})
                await until(lambda: "提出来了" in said())
                proxy.gate.set()
                await until(lambda: "请批准" in said())
                await human("/v1/tasks/2/approve", json={"version": kernel.task(2)["contract_version"]})
                await until(lambda: [p for p in harness.packets if p["profile"] == "coding"])
                child = next(p for p in harness.packets if p["profile"] == "coding")["kernel"]
                # 前台空闲释放之后才提问，由新 Run 接着原来的对话处理
                await until(lambda: kernel.task(root)["runs"][0]["ended_at"])
                question = (await call("POST", child["url"] + "/v1/run/ask", child["token"],
                                       json={"question": "分隔符用什么？"}))["question_id"]
                assert question == 5
                if not told:
                    await until(lambda: "任务问分隔符用什么？" in said())
                    assert kernel.task(2)["questions"][0]["with"] == "human" and kernel.task(2)["state"] == "waiting"
                    await human(f"/v1/projects/{root}/messages", json={"text": "用逗号吧"})
                await until(lambda: "替你答了" in said())
                await until(lambda: kernel.task(2)["state"] == "running")
                got = await call("GET", child["url"] + f"/v1/run/answer?question_id={question}&wait=5", child["token"])
                assert got == {"answer": "用逗号", "answered_by": "front"}
                (q,) = kernel.task(2)["questions"]
                assert (q["answered_by"], q["basis"]["text"]) == ("front", first if told else "用逗号吧")
                assert len(kernel.task(2)["runs"]) == 1
                await human(f"/v1/tasks/{root}/cancel", json={})
                await until(lambda: not kernel.open_runs())
        finally:
            await service.close()
            kernel.store.close()
            for server in servers:
                await server.close()

    asyncio.run(asyncio.wait_for(main(), 90))
    history = json.dumps([r["body"]["messages"] for r in model.requests if r["who"] == "front"][-1], ensure_ascii=False)
    assert "子任务提问" in history and '\\"编号\\": 5' in history
    assert "人以前在对话里说过的" in history  # 恢复对话后附上以前的编号
