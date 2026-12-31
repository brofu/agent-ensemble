"""ens up --mock：假模型的剧本，以及两种模式不混用。不需要 Docker。"""

import asyncio
import json

from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from agent_ensemble import cli, deploy, mock
from agent_ensemble.kernel.drafter import TOOL, _parse

LEAD_TOOLS = [{"name": "Agent"}, {"name": "mcp__sandbox__bash"}, {"name": "mcp__kernel__submit"}]


def run_script(system="任务契约"):
    """按执行请求一轮轮问下去，返回工具调用。"""
    body = {"system": [{"type": "text", "text": system}], "tools": LEAD_TOOLS,
            "messages": [{"role": "user", "content": "请开始执行任务。"}]}
    calls = []
    while True:
        content, stop = mock.script(body)
        if stop != "tool_use":
            return calls
        (block,) = content
        calls.append((block["name"], block["input"]))
        body["messages"] += [{"role": "assistant", "content": content}, {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": block["id"], "content": "好", "is_error": True}]}]
        assert len(calls) < 10


@pytest.mark.parametrize("system,right", [
    ("任务契约", False),
    ("以前的记录：上一次失败的原因：acceptance_failed\\n验收结果：", True),
])
def test_script_run(system, right):
    calls = run_script(system)
    assert [name.rsplit("__", 1)[1] for name, _ in calls] == ["write_file", "bash", "submit"]
    space: dict = {}
    exec(calls[0][1]["content"], space)
    assert (space["add"](2, 3) == 5) is right
    assert calls[2][1]["artifacts"] == ["/workspace/add.py"] and "mock" in calls[2][1]["summary"]
    assert run_script(system) == calls  # 无状态


def test_script_draft_and_others():
    # 不管目标是什么，起草出的契约都能通过内核的检查
    content, stop = mock.script({"tools": [TOOL], "messages": [{"role": "user", "content": "写一本小说"}]})
    contract, questions = _parse(content[0]["input"])
    assert stop == "tool_use" and content[0]["name"] == "contract" and not questions
    assert "mock" in contract["goal"] and {i["kind"] for i in contract["acceptance"]} == {"program", "human"}
    assert "test_add.py" in contract["check_files"]
    assert mock.script({"messages": [{"role": "user", "content": "起个标题"}]})[1] == "end_turn"


@pytest.mark.parametrize("stream", [False, True])
def test_server(stream):
    async def main():
        async with TestClient(TestServer(mock.make_app())) as client:
            body = {"model": "m", "stream": stream, "tools": [TOOL],
                    "messages": [{"role": "user", "content": "x"}]}
            replies = [await (await client.post("/v1/messages?beta=true", json=body)).text() for _ in range(2)]
            counted = await (await client.post("/v1/messages/count_tokens", json=body)).json()
            return replies, counted

    replies, counted = asyncio.run(main())
    assert counted["input_tokens"] > 0
    if stream:
        kinds = [line.split()[1] for line in replies[0].splitlines() if line.startswith("event:")]
        assert kinds[0] == "message_start" and kinds[-2:] == ["message_delta", "message_stop"]
        assert "input_json_delta" in replies[0]
    else:
        first, second = map(json.loads, replies)
        assert first["id"] != second["id"]  # 花费记录按 id 区分
        assert first["usage"]["input_tokens"] > 0 and first["usage"]["output_tokens"] > 0


@pytest.fixture
def home(tmp_path, monkeypatch):
    for name in ("ENS_HARNESS_NETWORK", "ENS_HARNESS_SCOPE", "ENS_COMPOSE_PROJECT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ENS_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


def test_mock_never_touches_the_real_key(home, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-real-secret")
    monkeypatch.setenv("ANTHROPIC_API_BASE", "http://real.example")
    monkeypatch.setattr(deploy, "api_key", lambda *a: pytest.fail("读了 key"))
    deploy.check_mode(True)
    deploy.prepare(False, True)
    assert not (home / "secrets" / "anthropic-api-key").exists()
    env = (home / "secrets" / "litellm.env").read_text()
    assert "ANTHROPIC_API_BASE='http://mock:8703'" in env and "ANTHROPIC_API_KEY='mock-not-a-key'" in env
    stored = b"".join(p.read_bytes() for p in home.rglob("*") if p.is_file())
    assert b"sk-ant-real-secret" not in stored and b"real.example" not in stored
    assert cli.is_mock() and "compose.mock.yaml" in " ".join(deploy.compose_files())
    settings = deploy.settings()
    assert (settings["ENS_COMPOSE_PROJECT"], settings["ENS_HARNESS_NETWORK"], settings["ENS_HARNESS_SCOPE"]) == (
        "agent-ensemble-mock", "ens-control-mock", "1-mock")


def test_modes_do_not_mix(home, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-x")
    deploy.check_mode(False)  # 新目录两种都行
    deploy.check_mode(True)
    deploy.prepare(False, False)
    assert not cli.is_mock() and deploy.compose_files()[-1].endswith("compose.yaml")
    settings = deploy.settings()
    assert (settings["ENS_COMPOSE_PROJECT"], settings["ENS_HARNESS_NETWORK"], settings["ENS_HARNESS_SCOPE"]) == (
        "agent-ensemble", "ens-control", "1")
    deploy.check_mode(False)
    with pytest.raises(SystemExit, match="ENS_HOME"):
        deploy.check_mode(True)
    (home / "mode").write_text("mock")
    with pytest.raises(SystemExit, match="ENS_HOME"):
        deploy.check_mode(False)
    (home / "mode").unlink()  # 有模式记录之前就用过的目录算真实模式
    deploy.check_mode(False)
    with pytest.raises(SystemExit, match="ENS_HOME"):
        deploy.check_mode(True)


def test_output_is_marked(home, monkeypatch, capsys):
    monkeypatch.setattr(cli, "call", lambda *a, **kw: [])
    args = cli.parser().parse_args(["status"])
    args.fn(args)
    assert cli.MOCK_NOTE not in capsys.readouterr().out
    home.mkdir()
    (home / "mode").write_text("mock")
    args.fn(args)
    assert capsys.readouterr().out.startswith(cli.MOCK_NOTE)


@pytest.mark.parametrize("platform,host", [("darwin", "host.docker.internal"), ("linux", "127.0.0.1")])
def test_build_proxy(monkeypatch, platform, host):
    """macOS 上构建在虚拟机里，本机代理的地址要换掉。"""
    calls = []
    monkeypatch.setattr(deploy.sys, "platform", platform)
    monkeypatch.setenv("HTTPS_PROXY", "http://u:p@127.0.0.1:7890")
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.setattr(deploy, "run", lambda *a, **kw: calls.append(a) or deploy.subprocess.CompletedProcess(a, 0, ""))
    deploy.build_images()
    build = next(c for c in calls if c[0] == "sh")
    assert build[build.index("--proxy") + 1] == f"http://u:p@{host}:7890"


@pytest.mark.parametrize("version, mock, ok", [
    ("28.0.0", False, True), ("29.10.2", True, True), ("25.0.3", True, True),
    ("25.0.3", False, False), ("27.5.1", True, False), ("", False, False)])
def test_old_engine_is_refused_for_real_models(monkeypatch, capsys, version, mock, ok):
    monkeypatch.setattr(deploy, "run", lambda *a, **k: SimpleNamespace(stdout=version + "\n"))
    if ok:
        deploy.check_engine(mock)
        assert ("警告" in capsys.readouterr().out) == (version == "25.0.3")
    else:
        with pytest.raises(SystemExit, match="太旧"):
            deploy.check_engine(mock)
