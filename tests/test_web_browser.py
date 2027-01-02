"""用真浏览器走网页：真实内核、调度器、记忆服务和前台 harness，配假模型、假沙箱和假 LLM Proxy。

设 ENS_WEBSHOTS=目录 会顺便截图。
"""

import asyncio
import base64
import hashlib
import json
import os
import secrets
import shutil
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path

import aiohttp
import pytest
from aiohttp.test_utils import TestServer

from agent_ensemble.kernel import dispatcher as dispatching
from agent_ensemble.kernel.drafter import Drafter
from agent_ensemble.kernel.kernel import Kernel
from agent_ensemble.kernel.server import VERIFIER, make_app
from agent_ensemble.kernel.states import Reason
from agent_ensemble.memory import server as memory
from agent_ensemble.sandbox import server as sandbox
from fake_model import Model
from test_dispatcher import HUMAN, auth, no_internal_errors  # noqa: F401
from test_draft import Drafting, reply
from test_front_harness import Boxes, Processes
from test_web import USD, FakeUsage, deliver, mixed, tar_of

SCRIPT = Path(__file__).with_name("web_browser.cjs")
PAYLOAD = "<img src=x onerror=window.pwned=1><script>window.pwned=1</script>"
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
# 预览里的页面：能跑脚本，但碰不到凭证、内核接口和父页面
PAGE = """<!doctype html><meta charset="utf-8"><title>游戏</title><body>加载中
<script>window.found = {inline: true};</script>
<script type="module" src="app.js"></script>"""
APP = """const found = window.found;
found.module = true;
found.own = await fetch("data.json").then((r) => r.json()).then((d) => d.v, () => "failed");
try { document.cookie; found.cookie = "read"; } catch { found.cookie = "blocked"; }
found.api = await fetch("/v1/tasks").then(() => "ok", () => "failed");
found.absolute = await fetch(new URL("/v1/tasks", import.meta.url), {method: "POST", mode: "no-cors"})
  .then(() => "ok", () => "failed");
try { parent.document.title = "pwned"; found.parent = "ok"; } catch { found.parent = "blocked"; }
try { localStorage.setItem("a", "1"); found.storage = "ok"; } catch { found.storage = "blocked"; }
const out = document.createElement("pre");
out.id = "done";
out.textContent = JSON.stringify(found);
document.body.replaceChildren(out);
"""
FILES = {"index.html": PAGE.encode(), "app.js": APP.encode(), "data.json": b'{"v": "ok"}', "dot.png": PNG,
         "other.html": '<meta charset="utf-8">另一个页面'.encode(), f"{PAYLOAD.split('<script>')[0]}.txt": PAYLOAD.encode()}


def has_playwright():
    return bool(shutil.which("node")) and subprocess.run(
        ["node", "-e", "require('playwright')"], capture_output=True).returncode == 0


pytestmark = [pytest.mark.docker, pytest.mark.browser,
              pytest.mark.skipif(not has_playwright(), reason="没有 node 和 playwright")]


class Stack:
    def __init__(self, kernel, service, proxy):
        self.kernel, self.proxy, self.verifier = kernel, proxy, service.app.get(VERIFIER)
        self.base = str(service.make_url("")).rstrip("/")

    async def browse(self, scenario, on_need=None, **extra):
        async with aiohttp.ClientSession() as http:
            async with http.post(self.base + "/v1/login", headers=auth(HUMAN), json={}) as r:
                code = (await r.json())["code"]
        env = {**os.environ, "SCENARIO": scenario, "BASE": self.base, "CODE": code, "PAYLOAD": PAYLOAD,
               "SHOTS": os.environ.get("ENS_WEBSHOTS", ""), **{k: str(v) for k, v in extra.items()}}
        proc = await asyncio.create_subprocess_exec(
            "node", str(SCRIPT), env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE)
        errors = asyncio.create_task(proc.stderr.read())
        try:
            while line := await proc.stdout.readline():
                if line.startswith(b"NEED:"):
                    await on_need(line[5:].decode().strip())
                    proc.stdin.write(b"ok\n")
            await proc.wait()
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        assert proc.returncode == 0, (await errors).decode()[-4000:]

    async def until(self, check, seconds=30):
        async with asyncio.timeout(seconds):
            while not check():
                await asyncio.sleep(0.05)


@asynccontextmanager
async def stack(tmp_path, front=(), model=None):
    model = model or Model(front=list(front))
    proxy = Drafting()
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
        harness_memory_url=urls[1], harness_model_url=urls[3], front_idle=60, interval=0.05, linger=0.3,
        spend_interval=0.5)
    kernel = Kernel(tmp_path / "kernel.db")
    dispatcher = dispatching.Dispatcher(kernel, config)
    service = TestServer(make_app(kernel, HUMAN, dispatcher))
    await service.start_server()
    config.harness_kernel_url = str(service.make_url("")).rstrip("/")
    try:
        yield Stack(kernel, service, proxy)
    finally:
        await service.close()
        kernel.store.close()
        for server in servers:
            await server.close()


def passing(s, output):
    """代替验收容器：程序项一律通过。"""
    async def verify(task_id, run_id, progress):
        items = [i for i in s.kernel.task(task_id)["contract"]["acceptance"] if i["kind"] == "program"]
        s.kernel.record_checks(run_id, {i["id"]: True for i in items}, {
            i["id"]: {"command": i["command"], "exit_code": 0, "timed_out": False, "stdout": output, "stderr": ""}
            for i in items})
        s.verifier.d.wake.set()

    return verify


def test_whole_flow(tmp_path):
    goal = "写 add 函数 " + PAYLOAD
    first = "已经提出来了：\n\n- **加粗**和 `add()`\n- [链接](javascript:alert(1))\n\n" + PAYLOAD
    front = [("propose_task", {"goal": goal, "profile": "web", "budget_usd": 1}), first,
             "验收标准起草好了，请批准"]

    async def main():
        async with stack(tmp_path, front) as s:
            s.proxy.replies = [reply({"goal": goal, "acceptance": [
                {"id": "t", "kind": "program", "description": "能跑 " + PAYLOAD, "command": "test -e site"},
                {"id": "h", "kind": "human", "description": "好玩 " + PAYLOAD}], "questions": ["要几位数？" + PAYLOAD]})]
            # 批准前的试跑和验收不在这里测（假沙箱不执行命令），换成固定结果
            verifier = s.verifier

            async def probe(contract, env, base=None, runs=None):
                runs.update({i["id"]: [] for i in contract["acceptance"] if i["kind"] == "program"})
                return []

            verifier.probe, verifier._verify = probe, passing(s, PAYLOAD)

            async def work():
                """子任务开始后替执行者交付。"""
                def running():
                    return [r for r in s.kernel.open_runs()
                            if r["task_profile"] != "front" and r["task_state"] == "running"]

                await s.until(running, 60)
                (run,) = running()
                data = tar_of(FILES)
                folder = tmp_path / "artifacts" / f"run-{run['id']}"
                folder.mkdir(parents=True)
                (folder / "001.tar").write_bytes(data)
                s.kernel.submit(run["id"], {"summary": "做好了 " + PAYLOAD, "known_issues": [PAYLOAD], "artifacts": [{
                    "path": "/workspace/site", "file": "001.tar", "size": len(data), "dir": True,
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "skipped": {"names": [], "total": 0, "truncated": False}}]})

            async def idle(_):
                root = s.kernel.tasks()[0]["id"]
                await s.until(lambda: s.kernel.task(root)["state"] == "waiting")

            worker = asyncio.create_task(work())
            try:
                await s.browse("flow", idle)
                await worker
            finally:
                worker.cancel()
            assert [t["state"] for t in s.kernel.tasks()] == ["done", "done"]

    asyncio.run(asyncio.wait_for(main(), 90))


def test_changed_contract_cannot_be_approved_from_the_old_card(tmp_path):
    def contract(goal):
        return {"goal": goal, "acceptance": [{"id": "h", "kind": "human", "description": "可以"}]}

    async def main():
        async with stack(tmp_path) as s:
            task = s.kernel.create_project("旧目标", 1_000_000)
            assert s.kernel.set_contract(task, contract("第一版目标")) == 2

            async def bump(_):
                s.kernel.set_contract(task, contract("第二版目标"))

            await s.browse("stale", bump, TASK=task)
            assert s.kernel.task(task)["events"][-1]["data"].get("contract_version", 3) == 3

    asyncio.run(asyncio.wait_for(main(), 90))


def test_choosing_who_judges(tmp_path, monkeypatch):
    async def idle(self):
        pass

    monkeypatch.setattr(dispatching.Dispatcher, "_schedule", idle)  # Run 由测试自己开
    program = {"id": "t", "kind": "program", "description": "能运行", "command": "test -e site"}
    nice = {"id": "n", "kind": "human", "description": "好看"}
    backed = {"id": "b", "kind": "model", "description": "有依据", "rules": PAYLOAD}
    redrafted = {"goal": "g", "acceptance": [
        program, {"id": "n", "kind": "program", "description": "好看", "command": "test -e colors"},
        {"id": "b", "kind": "human", "description": "有依据"}]}

    async def main():
        async with stack(tmp_path) as s:
            k = s.kernel
            task = k.create_project("做网页", 1_000_000)
            assert k.set_contract(task, {"goal": "g", "acceptance": [program, nice, backed]}) == 2

            async def probe(contract, env, base=None, runs=None):
                runs.update({i["id"]: [] for i in contract["acceptance"] if i["kind"] == "program"})
                return []

            s.verifier.probe, s.verifier._verify = probe, passing(s, "")

            async def act(what):
                if what == "hold_draft":
                    s.proxy.gate, s.proxy.replies = asyncio.Event(), [(500, {"error": "x"})]
                elif what == "fail_draft":
                    s.proxy.gate.set()
                    s.proxy.gate = None
                elif what == "good_draft":
                    assert "[n] 好看" in s.proxy.asked[-1]["messages"][0]["content"]
                    assert "数一数样式表里的颜色" in s.proxy.asked[-1]["messages"][0]["content"]
                    s.proxy.replies = [reply(redrafted)]
                elif what == "bump":
                    k.set_contract(task, {**redrafted, "goal": "别处改的"})
                else:
                    run = k.start_run(task)
                    k.submit(run, {"summary": "s", "known_issues": [], "artifacts": []})

            await s.browse("kinds", act, TASK=task)
            t = k.task(task)
            assert t["state"] == "done"
            assert [i["kind"] for i in t["contract"]["acceptance"]] == ["program", "program", "model"]

    asyncio.run(asyncio.wait_for(main(), 120))


class Gated(Model):
    """评判的回复等测试端放行。请求记到 key 的花费上：内核要等花费入账才记结论。"""

    def __init__(self, **script):
        super().__init__(**script)
        self.gate, self.proxy = asyncio.Event(), None

    async def messages(self, request):
        await self.gate.wait()
        self.proxy.keys[request.headers["x-api-key"]]["spend"] += 0.01
        return await super().messages(request)


def test_model_opinions_on_the_card(tmp_path, monkeypatch):
    async def idle(self):
        pass

    monkeypatch.setattr(dispatching.Dispatcher, "_schedule", idle)  # Run 由测试自己开
    contract = {"goal": "g", "acceptance": [
        {"id": "t", "kind": "program", "description": "能运行", "command": "test -e site"},
        {"id": "b", "kind": "model", "description": "有依据", "rules": "每条结论都有来源"},
        {"id": "s", "kind": "model", "description": "简短", "rules": "不超过十行"},
        {"id": "n", "kind": "human", "description": "好看"}]}
    quoted = {"path": "site/index.html", "quote": "<body>加载中"}
    forged = {"path": "site/index.html", "quote": "编造的 " + PAYLOAD}
    model = Gated(judge=[
        ("mcp__judge__read_artifact", {"path": "site/index.html"}),
        ("mcp__judge__submit_judgement", {"notes": "顺便发现 " + PAYLOAD, "items": [
            {"id": "b", "verdict": "pass", "reason": "有出处 " + PAYLOAD + "长" * 100, "evidence": [quoted]},
            {"id": "s", "verdict": "fail", "reason": "太长 " + "x" * 300, "evidence": [forged]}]})])

    async def main():
        async with stack(tmp_path, model=model) as s:
            k, model.proxy = s.kernel, s.proxy

            async def probe(contract, env, base=None, runs=None):
                return []

            s.verifier.probe, s.verifier._verify = probe, passing(s, "")

            def delivered():
                task = k.create_project("写结论", 5_000_000)
                k.approve(task, k.set_contract(task, contract))
                run = k.start_run(task)
                data = tar_of(FILES)
                folder = tmp_path / "artifacts" / f"run-{run}"
                folder.mkdir(parents=True)
                (folder / "001.tar").write_bytes(data)
                k.submit(run, {"summary": "做好了", "known_issues": [], "artifacts": [{
                    "path": "/workspace/site", "file": "001.tar", "size": len(data), "dir": True,
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "skipped": {"names": [], "total": 0, "truncated": False}}]})
                return task

            task = delivered()

            async def act(what):
                if what == "opine":
                    model.gate.set()
                else:
                    model.steps["judge"] = ["只说话", "还是只说话"]
                    assert delivered() == 2

            await s.browse("judge", act, TASK=task)
            assert k.task(task)["state"] == "done" and k.task(2)["state"] == "accepting"

    asyncio.run(asyncio.wait_for(main(), 90))


def test_long_text_is_folded(tmp_path, monkeypatch):
    async def idle(self):
        pass

    monkeypatch.setattr(dispatching.Dispatcher, "_schedule", idle)  # Run 由测试自己开
    contract = {"goal": "开头" + "长" * 300 + "\n\n第二段 " + "a" * 200 + " 目标结尾", "check_network": True,
                "non_goals": [f"不做第 {i} 条" for i in range(1, 4)],
                "constraints": [f"约束第 {i} 条" for i in range(1, 12)],
                "assumptions": [f"假设第 {i} 条" for i in range(1, 5)],
                "acceptance": [
                    {"id": "t", "kind": "program", "description": "能运行", "command": "test -e site"},
                    {"id": "b", "kind": "model", "description": "有依据",
                     "rules": "看来源。\n" * 40 + "x" * 200 + " 规则结尾"}]}

    async def main():
        async with stack(tmp_path) as s:
            k = s.kernel
            task = k.create_project("做网页", 1_000_000)
            k.set_contract(task, contract)

            async def probe(contract, env, base=None, runs=None):
                runs.update({i["id"]: [] for i in contract["acceptance"] if i["kind"] == "program"})
                return []

            s.verifier.probe, s.verifier._verify = probe, passing(s, "")

            async def act(_):
                run = k.start_run(task)
                k.submit(run, {"summary": "s", "known_issues": [], "artifacts": []})

            await s.browse("long", act, TASK=task)

    asyncio.run(asyncio.wait_for(main(), 90))


def test_preview_is_isolated(tmp_path):
    async def main():
        async with stack(tmp_path) as s:
            task = s.kernel.create_project("做网页", 1_000_000)
            deliver(s.kernel, task, FILES)
            await s.browse("preview", TASK=task)

    asyncio.run(asyncio.wait_for(main(), 90))


def test_questions_and_proxy_answers(tmp_path, monkeypatch):
    async def idle(self):
        pass

    # 这里只看页面怎么显示：不开 Run，记录由测试自己写
    monkeypatch.setattr(dispatching.Dispatcher, "_schedule", idle)

    async def main():
        async with stack(tmp_path) as s:
            k = s.kernel
            root = k.create_chat("分隔符", 10 * USD)
            said = k.message(root, "分隔符用逗号 " + PAYLOAD)
            front = k.start_run(root)
            child = k.propose(front, "写导出", "coding", USD)
            k.approve(child, k.set_contract(child, {"goal": "g", "acceptance": [
                {"id": "h", "kind": "human", "description": "可以"}]}))
            k.reply(front, "好的", said)
            run = k.start_run(child)
            question = k.ask(run, "用什么分隔？" + PAYLOAD)
            assert child == 2

            async def act(what):
                if what == "front_answers":
                    turn = k.start_run(root)
                    k.answer_for(turn, child, question, "逗号 " + PAYLOAD, said)
                    k.reply(turn, "按你说的答了", k.pending(root)[-1]["id"])
                else:
                    assert k.start_run(child) == run
                    k.ask(run, "第二问")
                    k.reply(k.start_run(root), "你看呢？", k.pending(root)[-1]["id"])

            await s.browse("answers", act, TASK=root)
            assert [q["answered_by"] for q in k.task(child)["questions"]] == ["front", "human"]

    asyncio.run(asyncio.wait_for(main(), 90))


def test_dashboard(tmp_path):
    async def main():
        kernel = Kernel(tmp_path / "kernel.db")
        root, tasks = mixed(kernel)
        plain = kernel.create_project("命令行建的任务", 3 * USD)
        kernel.create_project("别人的任务", USD, tenant="other")
        ids = [root, *tasks.values(), plain]
        usage = await FakeUsage().usage(ids)

        def total(u):
            return sum(m.input + m.cache_read + m.cache_write + m.output for m in u.values())

        with_data, without = tasks["judging"], tasks["done"]
        if usage[with_data] is None:
            with_data, without = tasks["done"], tasks["judging"]
        spent = sum(kernel.task(i)["spent_micros"] for i in ids)
        expected = {
            "root": root, "rows": len(ids), "with": with_data, "without": without, "judging": tasks["judging"],
            "input": f"{1000 * with_data + 5:,}", "total": f"{total(usage[with_data]):,}",
            "sum": f"{sum(total(u) for u in usage.values() if u):,}", "spent": f"{spent / USD:.2f}",
            "richest": max(ids, key=lambda i: kernel.task(i)["spent_micros"])}
        service = TestServer(make_app(kernel, HUMAN, usage_source=FakeUsage()))
        await service.start_server()

        async def spend(_):
            kernel.record_spent(without, 9 * USD)

        try:
            await Stack(kernel, service, None).browse("dashboard", spend, EXPECTED=json.dumps(expected))
        finally:
            await service.close()
            kernel.store.close()

    asyncio.run(asyncio.wait_for(main(), 90))


def planned(k, goals):
    """前台提出一份计划：goals 是 [(代号, 目标, 前置代号)]。返回 (project, {代号: 任务})。"""
    root = k.create_chat("三线城市社区团购还有没有机会", 10 * USD)
    said = k.message(root, "帮我调研一下")
    front = k.start_run(root)
    made = k.propose_plan(front, [{"key": key, "goal": goal, "profile": "research", "budget_micros": USD,
                                   "needs": needs} for key, goal, needs in goals])
    k.reply(front, "分成几步做，请看右边的计划。", said)
    return root, made


def standard(goal, *kinds, **extra):
    items = {
        "program": {"id": "t", "description": "每条结论都附来源链接", "command": "test -e report.md"},
        "model": {"id": "m", "description": "理由分类有原话支撑", "rules": "每一类理由至少有两条原话。"},
        "human": {"id": "h", "description": "结论对决策有用"}}
    return {"goal": goal, "acceptance": [{**items[kind], "kind": kind} for kind in kinds], **extra}


@pytest.fixture
def manual(monkeypatch):
    """Run 和起草都由测试自己做。"""
    async def idle(self):
        pass

    monkeypatch.setattr(dispatching.Dispatcher, "_schedule", idle)
    monkeypatch.setattr(Drafter, "_poll", lambda self: None)


A = "梳理三线城市社区团购主要平台近两年的进入和退出"
B = "整理团长和居民留下或离开的原因"
C = "合并两份结果，写一页给决策者的结论和建议"


def test_plan_card(tmp_path, manual):
    async def main():
        async with stack(tmp_path) as s:
            k = s.kernel
            root, made = planned(k, [("platforms", A, []), ("people", B, []),
                                     ("advice", C, ["platforms", "people"])])
            a, b, c = made.values()
            k.set_contract(a, standard(A, "program", "human"))
            k.set_contract(b, standard(B, "model", "human"))
            final = standard(C, "program", "human", assumptions=["决策者指区域运营负责人", "只看公开资料"])

            async def probe(contract, env, base=None, runs=None):
                runs.update({i["id"]: [] for i in contract["acceptance"] if i["kind"] == "program"})
                return []

            s.verifier.probe = probe

            async def act(what):
                if what == "fail_draft":
                    k.draft_failed(c, 1, 0, "模型服务不可用")
                elif what == "draft":
                    k.set_contract(c, final)
                elif what == "bump":
                    k.set_contract(a, standard(A + "，补上 2026 年下半年", "program", "human"))
                    s.proxy.replies = [reply({**final, "questions": ["结论主要给谁看？"]})]
                else:
                    k.fail_run(k.start_run(a), Reason.MODEL_REFUSED)

            await s.browse("plan", act, TASK=root)
            assert [k.task(i)["state"] for i in (a, b, c)] == ["cancelled", "ready", "cancelled"]

    asyncio.run(asyncio.wait_for(main(), 120))


def test_plan_with_an_empty_check_approves_nothing(tmp_path, manual):
    async def main():
        async with stack(tmp_path) as s:
            k = s.kernel
            root, made = planned(k, [("a", A, [])])
            first = made["a"]
            k.set_contract(first, standard(A, "program"))

            async def act(what):
                if what == "more":
                    said = k.message(root, "再加两步")
                    front = k.start_run(root)
                    made.update(k.propose_plan(front, [
                        {"key": key, "goal": goal, "profile": "research", "budget_micros": USD}
                        for key, goal in (("b", B + PAYLOAD), ("c", C))]))
                    k.reply(front, "加上了", said)
                    for key, goal in (("b", B), ("c", C)):
                        k.set_contract(made[key], standard(goal, "program"))
                else:
                    assert [k.task(i)["state"] for i in made.values()] == ["proposed"] * 3
                    k.cancel(made["b"])
                    k.cancel(made["c"])

            async def probe(contract, env, base=None, runs=None):
                runs.update({"t": []})
                return ["t"] if contract["goal"] == B else []

            s.verifier.probe = probe
            await s.browse("vacuous", act, TASK=root)
            assert k.task(first)["state"] == "proposed"

    asyncio.run(asyncio.wait_for(main(), 90))
