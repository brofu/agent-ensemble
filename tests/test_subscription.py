"""订阅模式的 harness：真实的 CLI + 订阅网关 + 假上游 + 假内核。不需要 Docker。"""

import asyncio
import json
import secrets
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from agent_ensemble import cli, deploy, gateway
from agent_ensemble.kernel.drafter import ATTEMPTS, PROMPT, TOOL, Inbox
from agent_ensemble.kernel.proxy import Proxy
from fake_model import CUT, Wait
from test_harness import LEAD, SUBMIT, WORKER, World, reasons
from test_mock import home  # noqa: F401  fixture

TOKEN = "sk-ant-oat01-" + secrets.token_hex(24)
CONTRACT = {"goal": "写 add 函数", "acceptance": [{"id": "h", "kind": "human", "description": "可以"}]}


class Subscribed(World):
    """harness 经订阅网关访问假模型。"""

    def __init__(self, tmp, name="w", budget=5.0, **script):
        super().__init__(tmp, name, **script)
        self.budget, self.drafted = budget, []
        self.upstream_headers = {}

    async def __aenter__(self):
        await super().__aenter__()
        upstream = self.model.app()

        async def add_headers(request, response):
            response.headers.update(self.upstream_headers)

        upstream.on_response_prepare.append(add_headers)
        (self.tmp / "proxy-admin-key").write_text("sk-admin")
        self.upstream = TestServer(upstream)
        await self.upstream.start_server()
        self.gateway = TestServer(gateway.make_app("sk-admin", self.tmp / "gateway.db",
                                                   str(self.upstream.make_url(""))))
        await self.gateway.start_server()
        self.proxy = Proxy(str(self.gateway.make_url("")).rstrip("/"), self.tmp, "i")
        self.proxy.session = self.http_plain = aiohttp.ClientSession()
        self.task = {"id": 1, "budget_micros": int(self.budget * 1_000_000)}
        await self.proxy.enable(self.task, (LEAD, WORKER), 300)
        self.tokens["key"] = self.proxy.key(1)
        return self

    async def __aexit__(self, *exc):
        await self.http_plain.close()
        await self.gateway.close()
        await self.upstream.close()
        await super().__aexit__(*exc)

    def packet(self, sandbox_id="sb"):
        packet = super().packet(sandbox_id)
        packet["model"] = {"url": self.proxy.url, "key": self.tokens["key"], "oauth": TOKEN}
        return packet

    def draft_packet(self):
        return {"run_id": "draft-x-1", "lead_model": LEAD, "max_output_tokens": 4096,
                "draft": {"system": PROMPT, "input": '{"目标": "写 add"}', "description": TOOL["description"],
                          "schema": TOOL["input_schema"]},
                "model": {"url": self.proxy.url, "key": self.tokens["key"], "oauth": TOKEN},
                "kernel": {"url": self.url("kernel"), "token": self.kernel.token}}

    def check_upstream(self):
        """凭证确实以 Authorization 到达上游，任务 key 不会。"""
        assert self.model.requests
        for r in self.model.requests:
            headers = {k.lower(): v for k, v in r["headers"].items()}
            assert headers["authorization"] == f"Bearer {TOKEN}", headers
            assert "x-api-key" not in headers and gateway.TASK_HEADER not in headers
            assert "oauth-2025-04-20" in headers["anthropic-beta"] and headers["anthropic-version"]
            assert self.tokens["key"] not in json.dumps([headers, r["body"]], ensure_ascii=False)
        assert not [r for r in self.model.requests if r["who"] == "other"], "CLI 访问了别的接口"

    def check_secrets(self, *texts):
        super().check_secrets(*texts)
        everything = [*texts, *(json.dumps(r["body"]) for r in self.model.requests)]
        assert not any(TOKEN in t for t in everything), "订阅凭证泄露"


class InboxKernel:
    """假内核多一个收稿接口，用真实的 Inbox 校验。"""

    def __init__(self, world):
        self.world = world
        self.inbox = None

    def install(self):
        kernel = self.world.kernel
        inner = kernel.app

        def app():
            application = web.Application()

            async def draft(request):
                assert request.headers["Authorization"] == f"Bearer {kernel.token}"
                value = (await request.json())["input"]
                self.world.drafted.append(value)
                self.inbox = self.inbox or Inbox()
                return web.json_response(self.inbox.receive(value))

            application.router.add_post("/v1/run/draft", draft)
            for route in inner().router.routes():
                application.router.add_route(route.method, route.resource.canonical, route.handler)
            return application

        kernel.app = app


def go(*worlds):
    async def one(w):
        async with w:
            packet = w.draft_packet() if getattr(w, "inbox", None) else None
            await w.run(packet=packet)
            w.check_upstream()
            w.log = await w.session()
            w.check_secrets(json.dumps(w.log, ensure_ascii=False), w.err)
            w.spent = await w.proxy.spent(w.task)
            w.stored = b"".join(p.read_bytes() for p in w.tmp.rglob("*") if p.is_file())
            assert TOKEN.encode() not in w.stored, "订阅凭证落盘"

    async def main():
        await asyncio.gather(*(one(w) for w in worlds))

    asyncio.run(main())


def test_run_with_oauth(tmp_path):
    w = Subscribed(tmp_path, lead=[
        ("write_file", {"path": "a.txt", "content": "你好\n"}),
        ("Agent", {"description": "d", "prompt": "跑一下", "subagent_type": "worker"}),
        SUBMIT],
        worker=[("bash", {"command": "env"}), "好了"])
    go(w)
    assert w.code == 0, w.err
    assert w.kernel.of("submit") and not reasons(w) and w.spent > 0
    assert {r["who"] for r in w.model.requests} >= {"lead", "worker"}
    # 沙箱里执行命令看不到订阅凭证
    assert TOKEN not in w.model.results("worker")[0][2]


def test_budget_and_brake_are_classified(tmp_path):
    step = ("bash", {"command": "true"})
    broke = Subscribed(tmp_path, "broke", budget=0.001, lead=[step, SUBMIT])
    broke.model.usage = {"input_tokens": 1000, "output_tokens": 1000}
    braked = Subscribed(tmp_path, "braked", lead=[step, step, step, SUBMIT])
    braked.upstream_headers = {"anthropic-ratelimit-unified-5h-utilization": "0.5"}
    inner = braked.model.messages

    async def climbing(request):  # 第二个请求起涨 3 个百分点
        if braked.model.requests:
            braked.upstream_headers["anthropic-ratelimit-unified-5h-utilization"] = "0.53"
        return await inner(request)

    braked.model.messages = climbing
    go(broke, braked)
    assert reasons(broke) == ["budget_exhausted"], broke.err
    assert reasons(braked) == ["provider_unavailable"], braked.err
    assert "账号用量刹车" in braked.kernel.of("fail")[0]["detail"]
    assert len(braked.model.requests) == 2  # 拒绝后 CLI 没有反复重试到上游


@pytest.mark.parametrize("script,calls,outcome", [
    ([("mcp__draft__contract", CONTRACT)], 1, "ok"),
    ([("mcp__draft__contract", {"goal": "g", "acceptance": []}), ("mcp__draft__contract", CONTRACT)], 2, "ok"),
    (["我觉得可以", ("mcp__draft__contract", CONTRACT)], 2, "ok"),
    (["只说不做"] * 3, ATTEMPTS, "两次"),
])
def test_draft_mode(tmp_path, script, calls, outcome):
    # 只有 contract 工具：假模型按工具名把请求算成 worker
    w = Subscribed(tmp_path, worker=list(script))
    w.inbox = InboxKernel(w)
    w.inbox.install()
    go(w)
    assert w.code == 0 and not reasons(w), w.err
    assert len(w.drafted) == calls, w.drafted
    for r in w.model.requests:
        assert [t["name"] for t in r["body"]["tools"]] == ["mcp__draft__contract"]
        assert PROMPT[:40] in json.dumps(r["body"]["system"], ensure_ascii=False).replace("\\n", "\n")
    assert len(w.model.requests) == len(script[:calls]) and not w.log and w.spent > 0

    future = w.inbox.inbox.result
    if outcome == "ok":
        assert future.result()[0]["goal"] == CONTRACT["goal"]
    else:
        assert outcome in str(future.exception())


def test_draft_cut_off_stops_at_once(tmp_path):
    """回复超过输出上限：不让 CLI 反复续写花钱，并给出真正的原因。"""
    w = Subscribed(tmp_path, worker=[CUT, Wait(20, CUT)])
    w.inbox = InboxKernel(w)
    w.inbox.install()
    go(w)
    assert reasons(w) == ["output_limit"], w.err
    assert len(w.model.requests) <= 2  # 续写请求可能已经发出

    async def told():
        inbox = Inbox()
        inbox.fail("output_limit", "")
        return str(inbox.result.exception())

    assert "max_tokens" in asyncio.run(told())


def test_deploy_token_and_modes(home, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api-unused")
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setattr(deploy.sys.stdin, "isatty", lambda: False, raising=False)
    with pytest.raises(SystemExit, match="claude setup-token"):
        deploy.prepare(False, subscription=True)
    monkeypatch.setattr(deploy.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(deploy.getpass, "getpass", lambda prompt: TOKEN)  # 终端里不回显输入
    deploy.prepare(False, subscription=True)
    assert "claude setup-token" in capsys.readouterr().out
    stored = {p.relative_to(home).as_posix(): p for p in home.rglob("*") if p.is_file()}
    assert [n for n, p in stored.items() if TOKEN.encode() in p.read_bytes()] == ["secrets/claude-oauth-token"]
    assert stored["secrets/claude-oauth-token"].stat().st_mode & 0o077 == 0
    assert not {"secrets/litellm.env", "secrets/anthropic-api-key", "secrets/db-password"} & set(stored)

    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-other")
    deploy.prepare(False, subscription=True)
    assert stored["secrets/claude-oauth-token"].read_text() == TOKEN  # 不带 --key 不换
    deploy.prepare(True, subscription=True)
    assert stored["secrets/claude-oauth-token"].read_text() == "sk-ant-oat01-other"
    seen = {}
    monkeypatch.setattr(deploy.subprocess, "run",
                        lambda args, env, **kw: seen.update(env) or deploy.subprocess.CompletedProcess(args, 0))
    deploy.run("docker", "version")
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in seen and "ANTHROPIC_API_KEY" not in seen

    assert deploy.compose_files()[-1].endswith("compose.subscription.yaml")
    settings = deploy.settings()
    assert (settings["ENS_COMPOSE_PROJECT"], settings["ENS_HARNESS_NETWORK"], settings["ENS_HARNESS_SCOPE"]) == (
        "agent-ensemble-sub", "ens-control-sub", "1-sub")
    deploy.check_mode(False, True)
    for mock in (False, True):
        with pytest.raises(SystemExit, match="订阅模式"):
            deploy.check_mode(mock)


def test_cli(home, monkeypatch, capsys):  # noqa: F811
    with pytest.raises(SystemExit, match="--subscription"):
        args = cli.parser().parse_args(["up", "--max-usage", "3"])
        args.fn(args)
    for bad in (["up", "--max-usage", "0"], ["up", "--mock", "--subscription"]):
        with pytest.raises(SystemExit):
            cli.parser().parse_args(bad)
    home.mkdir()
    (home / "mode").write_text("subscription")
    state = {"max": 2.0, "paused": "", "windows": {}}
    monkeypatch.setattr(cli, "call", lambda method, path, *a, **kw: state if path == "/v1/usage" else [])
    args = cli.parser().parse_args(["status"])
    capsys.readouterr()
    args.fn(args)
    out = capsys.readouterr().out
    assert cli.SUBSCRIPTION_NOTE in out and "涨幅：未知" in out
    state.update(windows={"5h": 2.1}, paused="账号用量刹车：……")
    args.fn(args)
    out = capsys.readouterr().out
    assert "5h 窗口 +2.10" in out and "账号用量刹车" in out
