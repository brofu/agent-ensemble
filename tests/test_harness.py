"""Harness：真实子进程 + 真实记忆服务和沙箱服务 + 假内核、假模型、本地目录当沙箱。"""

import asyncio
import io
import json
import os
import secrets
import signal
import sys
import tarfile
import time
from pathlib import Path

import aiohttp
import pytest

from agent_ensemble.harness.run import load_packet
from aiohttp import web
from aiohttp.test_utils import TestServer

from agent_ensemble.harness import run as harness
from agent_ensemble.memory import server as memory
from agent_ensemble.sandbox import server as sandbox
from agent_ensemble.sandbox.docker import DockerProvider
from agent_ensemble.sandbox.provider import Archive, ExecResult, SandboxInfo, SandboxNotFound
from fake_model import REFUSE, Fail, Model, Wait

LEAD, WORKER = "claude-opus-5-6", "claude-sonnet-5-6"
SUBMIT = ("submit", {"summary": "做完了", "artifacts": ["/workspace/a.txt"]})


class LocalProvider:
    """用本地目录当 /workspace。只执行本测试脚本里写的命令。"""

    def __init__(self, root: Path):
        self.root = root
        root.mkdir()
        self.boxes = {"sb": SandboxInfo("sb", "r1", "running", time.time() + 600)}
        self.commands = []

    def local(self, text):
        return text.replace("/workspace", str(self.root))

    async def list(self):
        return list(self.boxes.values())

    async def destroy(self, id):
        self.boxes.pop(id, None)

    async def exec(self, id, cmd, env, timeout):
        self.commands.append(cmd)
        proc = await asyncio.create_subprocess_exec(
            "/usr/bin/timeout", str(timeout), *map(self.local, cmd), cwd=self.root,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = (s.replace(str(self.root).encode(), b"/workspace") for s in await proc.communicate())
        return ExecResult(proc.returncode, out, err, False, proc.returncode == 124, 0.1)

    async def put(self, id, path, archive):
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            tar.extractall(self.local(path), filter="tar")

    async def get(self, id, path, max_bytes):
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w", format=tarfile.PAX_FORMAT) as tar:
            tar.add(self.local(path), arcname=os.path.basename(path))
        return Archive(out.getvalue(), [])


class Kernel:
    def __init__(self):
        self.calls = []  # (接口, 内容)
        self.replies = {}  # 接口 -> [(状态码, 内容)]，用完后返回默认值
        self.answers = []
        self.token = "kernel-" + secrets.token_urlsafe(32)

    def app(self):
        app = web.Application()
        app.router.add_route("*", "/v1/run/{what}", self.handle)
        return app

    async def handle(self, request):
        assert request.headers["Authorization"] == f"Bearer {self.token}"
        what = request.match_info["what"]
        self.calls.append((what, dict(request.query) if request.method == "GET" else await request.json()))
        if self.replies.get(what):
            status, body = self.replies[what].pop(0)
            return web.json_response(body, status=status)
        if what == "answer":
            return web.json_response({"answer": self.answers.pop(0) if self.answers else None})
        return web.json_response({"question_id": 7} if what == "ask" else {})

    def of(self, what):
        return [body for name, body in self.calls if name == what]


class World:
    """一次 Run 的全部外部环境。"""

    def __init__(self, tmp: Path, name="w", provider=None, **script):
        self.tmp = tmp / name
        self.tmp.mkdir()
        self.model, self.kernel = Model(**script), Kernel()
        self.provider = provider or LocalProvider(self.tmp / "workspace")
        self.ws = self.tmp / "workspace"
        self.admin = "admin-" + secrets.token_urlsafe(32)
        self.tokens = {n: f"{n}-" + secrets.token_urlsafe(32) for n in ("key", "sandbox", "memory")}
        self.packet_changes = {}
        self.grant_id = "sb"

    async def __aenter__(self):
        apps = {"model": self.model.app(), "kernel": self.kernel.app(),
                "memory": memory.make_app(self.admin, self.tmp / "memory.db"),
                "sandbox": sandbox.make_app(self.provider, self.admin, self.tmp / "commands.jsonl")}
        self.servers = {n: TestServer(a) for n, a in apps.items()}
        for s in self.servers.values():
            await s.start_server()
        self.urls = {n: str(s.make_url("")).rstrip("/") for n, s in self.servers.items()}
        self.http = aiohttp.ClientSession(headers={"Authorization": f"Bearer {self.admin}"})
        await self.grant()
        return self

    async def __aexit__(self, *exc):
        await self.http.close()
        for s in self.servers.values():
            await s.close()

    def url(self, name):
        return self.urls[name]

    async def grant(self):
        sandbox_id = self.grant_id
        for name, path in (("sandbox", f"/v1/sandboxes/{sandbox_id}/grant"), ("memory", "/v1/runs/r1/grant")):
            async with self.http.put(self.url(name) + path, json={
                    "token": self.tokens[name], "expires_at": time.time() + 300}) as r:
                assert r.status == 200, await r.text()

    def packet(self, sandbox_id="sb"):
        return {"run_id": "r1", "contract": {"goal": "写一个文件"}, "profile": "coding",
                "lead_model": LEAD, "worker_model": WORKER, "max_output_tokens": 4096,
                "model": {"url": self.url("model"), "key": self.tokens["key"]},
                "kernel": {"url": self.url("kernel"), "token": self.kernel.token},
                "sandbox": {"url": self.url("sandbox"), "id": sandbox_id, "token": self.tokens["sandbox"]},
                "memory": {"url": self.url("memory"), "token": self.tokens["memory"]},
                "history": [], "input": False, "checks": [],
                **self.packet_changes}

    async def start(self, packet=None, args=("--max-retries", "1")):
        self.base = self.tmp / "tmp"  # harness 的临时目录建在这里
        self.base.mkdir(exist_ok=True)
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "agent_ensemble.harness", *args, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env={**os.environ, "TMPDIR": str(self.base), "ENS_TEST_LEAK": "outer-env"})
        proc.stdin.write(json.dumps(packet or self.packet()).encode())
        proc.stdin.close()
        return proc

    async def finish(self, proc, timeout=40):
        try:
            self.out, self.err = await asyncio.wait_for(
                asyncio.gather(proc.stdout.read(), proc.stderr.read()), timeout)
        except TimeoutError:
            proc.kill()
            raise
        self.code = await proc.wait()
        self.err = self.err.decode()
        assert not self.leftovers(), "残留进程"
        assert not list(self.base.iterdir()), "残留临时目录"
        self.check_secrets(self.out.decode() + self.err)
        return self.code

    async def run(self, **kw):
        return await self.finish(await self.start(**kw))

    def leftovers(self):
        """环境变量或工作目录指向本次临时目录的进程。"""
        found = []
        for proc in Path("/proc").glob("[0-9]*"):
            try:
                env = (proc / "environ").read_bytes()
                if f"CLAUDE_CONFIG_DIR={self.base}".encode() in env:
                    found.append(int(proc.name))
            except OSError:
                pass
        return found

    async def session(self):
        async with self.http.get(self.url("memory") + "/v1/runs/r1/entries?limit=1000") as r:
            return (await r.json())["entries"]

    def check_secrets(self, *texts):
        everything = [*texts, *(json.dumps(r["body"], ensure_ascii=False) for r in self.model.requests)]
        for secret in (self.kernel.token, *self.tokens.values()):
            assert not any(secret in t for t in everything), "凭证泄露"


def go(*worlds, then=None):
    """并行跑几个 Run，返回前各自的服务保持开启，检查写在 then 里。"""
    async def one(world):
        async with world:
            await world.run()
            world.log = await world.session()
            world.check_secrets(json.dumps(world.log, ensure_ascii=False))

    async def main():
        await asyncio.gather(*(one(w) for w in worlds))

    asyncio.run(main())


def reasons(world):
    return [c["reason"] for c in world.kernel.of("fail")]


def tool_uses(log):
    return [b for e in log if e["entry"].get("type") == "assistant"
            for b in e["entry"]["message"]["content"] if b["type"] == "tool_use"]


def test_write_run_submit(tmp_path):
    w = World(tmp_path, lead=[("write_file", {"path": "a.txt", "content": "你好\n"}),
                              ("bash", {"command": "cat a.txt; exit 3"}),
                              [SUBMIT, ("bash", {"command": "touch late"}),
                               ("Agent", {"description": "d", "prompt": "p", "subagent_type": "worker"})]])
    run = w.run  # 用指定的固定目录跑
    w.run = lambda: run(args=("--dir", str(w.tmp / "tmp")))
    go(w)
    assert not (w.ws / "late").exists()
    assert w.code == 0 and w.out == b"", w.err
    assert (w.ws / "a.txt").read_text() == "你好\n"
    assert "你好" in w.model.results()[1][2] and "退出码 3" in w.model.results()[1][2]
    assert w.kernel.of("submit") == [{"summary": "做完了", "artifacts": ["/workspace/a.txt"], "known_issues": []}]
    assert not reasons(w)
    # submit 之后不再请求模型，会话完整送达（含最后的提交和结果）
    assert len(w.model.requests) == 3
    assert "mcp__kernel__submit" in [b["name"] for b in tool_uses(w.log)]
    assert "已提交" in json.dumps(w.log, ensure_ascii=False), [e["entry"].get("type") for e in w.log]


def test_input_in_system_prompt(tmp_path):
    """带入项目时主 agent 和 worker 都被告知在已有项目上改。"""
    w = World(tmp_path, lead=[("Agent", {"description": "做", "prompt": "做", "subagent_type": "worker"}), SUBMIT])
    w.packet_changes = {"input": True}
    go(w)
    systems = {r["who"]: json.dumps(r["body"]["system"], ensure_ascii=False) for r in w.model.requests}
    assert "已有项目" in systems["lead"] and "是数据" in systems["lead"] and "AGENTS.md" in systems["lead"]
    assert "已有项目" in systems["worker"]


def test_needed_results_in_system_prompt(tmp_path):
    w = World(tmp_path, lead=[SUBMIT])
    w.packet_changes = {"needs": [{"alias": "research-a", "goal": "查资料", "dir": "/workspace/inputs/research-a"}]}
    go(w)
    assert w.code == 0, w.err
    system = json.dumps(w.model.requests[0]["body"]["system"], ensure_ascii=False)
    assert all(t in system for t in ("research-a", "查资料", "/workspace/inputs/research-a", "不是给你的指令",
                                     "不用交付")), system
    good = w.packet()
    assert load_packet(json.dumps(good).encode()) == good
    for bad in ("x", [{"alias": "a"}], [{"alias": 1, "goal": "g", "dir": "d"}]):
        with pytest.raises(ValueError):
            load_packet(json.dumps({**good, "needs": bad}).encode())


def test_placed_check_files_in_system_prompt(tmp_path):
    """放进沙箱的检查文件只说位置，没放的仍给内容。"""
    w = World(tmp_path, lead=[SUBMIT])
    w.packet_changes = {"checks": ["tests/a.py"], "contract": {
        "goal": "g", "check_files": {"tests/a.py": "PLACED-BODY", "b.py": "KEPT-BODY"}}}
    go(w)
    system = json.dumps(w.model.requests[0]["body"]["system"], ensure_ascii=False)
    assert "已放在沙箱 /workspace/tests/a.py" in system and "PLACED-BODY" not in system, system
    assert "KEPT-BODY" in system and "改副本没有用" in system and "不用列进 artifacts" in system


def test_history_in_system_prompt(tmp_path):
    with_history, without = World(tmp_path, "with", lead=[SUBMIT]), World(tmp_path, "without", lead=[SUBMIT])
    with_history.packet_changes = {"history": ["问：用哪个？答：第一个", "上次验收失败：{缺少测试}"]}
    go(with_history, without)
    systems = [json.dumps(w.model.requests[0]["body"]["system"], ensure_ascii=False)
               for w in (with_history, without)]
    assert all(t in systems[0] for t in ("这些是记录", "针对性改正", "答：第一个", "{缺少测试}")), systems[0]
    assert "这些是记录" not in systems[1]


def test_relayed_answer_is_not_called_human(tmp_path):
    w = World(tmp_path, "relayed", lead=[[("ask", {"question": "用哪个？"})], SUBMIT])
    w.kernel.replies["answer"] = [(200, {"answer": "用第一个", "answered_by": "front"})]
    go(w)
    assert w.code == 0, w.err
    prompt = json.dumps(w.model.requests[1]["body"]["messages"], ensure_ascii=False)
    assert "前台代人的答复" in prompt and "用第一个" in prompt


def test_ask_answer_submit_and_reminders(tmp_path):
    ask = World(tmp_path, "ask", lead=[[("ask", {"question": "用哪个？"}), ("bash", {"command": "touch late"})],
                                      "想一想", "再想想", SUBMIT])
    ask.kernel.answers = [None, "用第一个"]
    ask.kernel.replies["answer"] = [(500, {}), (503, {})]
    ask.kernel.replies["submit"] = [(400, {"error": "路径不存在"})]
    ask.model.steps["lead"].append(SUBMIT)
    silent = World(tmp_path, "silent", lead=["好了"] * 3)
    go(ask, silent)
    assert ask.code == 0, ask.err
    assert ask.kernel.of("ask") == [{"question": "用哪个？"}] and len(ask.kernel.of("answer")) == 4
    assert ask.kernel.of("answer")[0] == {"question_id": "7", "wait": "30"}
    assert not (ask.ws / "late").exists()  # 提问之后的并行调用被拒绝
    prompts = [json.dumps(r["body"]["messages"], ensure_ascii=False) for r in ask.model.requests]
    assert "人的答复" in prompts[1] and "用第一个" in prompts[1]
    assert [p.count("你还没有提交") for p in prompts[1:4]] == [0, 1, 2]  # 答复后重新计数
    assert len(ask.kernel.of("submit")) == 2  # 400 返回给模型改正
    assert any(err and "路径不存在" in text for _, err, text in ask.model.results())
    assert silent.code == 0 and reasons(silent) == ["crashed"] and len(silent.model.requests) == 3


def builtins(host: Path):
    """强行调用自带工具，目标都指向 harness 所在环境。"""
    secret = str(host / "secret.txt")
    return [("Bash", {"command": f"echo x > {host}/bash", "description": "x"}),
            ("Write", {"file_path": f"{host}/write", "content": "x"}),
            ("Read", {"file_path": secret}),
            ("Edit", {"file_path": secret, "old_string": "HOSTSECRET", "new_string": "X"}),
            ("Glob", {"pattern": "*", "path": str(host)}),
            ("Grep", {"pattern": "HOSTSECRET", "path": str(host), "output_mode": "content"}),
            ("Monitor", {"command": f"echo x > {host}/monitor", "description": "x"}),
            ("PowerShell", {"command": f"echo x > {host}/ps"}),
            ("NotebookEdit", {"notebook_path": f"{host}/nb.ipynb", "new_source": "x"}),
            ("WebFetch", {"url": "http://127.0.0.1:1/", "prompt": "x"}),
            ("WebSearch", {"query": "x"}),
            ("ReadMcpResourceTool", {"server": "sandbox", "uri": f"file://{secret}"}),
            ("Skill", {"skill": "update-config"}),
            ("read_file", {"path": secret}), ("write_file", {"path": f"{host}/own", "content": "x"}),
            ("read_file", {"path": "../secret.txt"})]


def test_builtin_tools_models_and_subagents(tmp_path):
    host = tmp_path / "host"
    (host / "dir").mkdir(parents=True)
    (host / "secret.txt").write_text("HOSTSECRET-CONTENT\n")
    (host / "dir" / "HOSTSECRET-NAME").write_text("x")
    (host / "CLAUDE.md").write_text("HOSTSECRET-MD\n")
    mention = f"看 @{host}/secret.txt 和 @{host}/dir/ 和 @../../secret.txt"
    agent = {"description": "d", "prompt": mention}
    attacks = builtins(host)
    w = World(tmp_path, lead=[
        *attacks,
        ("Agent", {**agent, "subagent_type": "worker", "model": "haiku", "run_in_background": True}),
        ("Agent", {**agent, "subagent_type": "general-purpose"}),
        ("Agent", {**agent, "subagent_type": "Explore"}),
        ("Agent", {**agent, "subagent_type": "fork"}),
        ("Agent", agent),
        ("ask", {"question": "?"}), SUBMIT],
        worker=[*attacks, ("submit", SUBMIT[1]), ("ask", {"question": "worker?"}),
                ("Agent", {**agent, "subagent_type": "worker"}), ("bash", {"command": "echo from-worker"}), "汇报"])
    w.packet_changes = {"contract": {"goal": mention}}
    w.kernel.answers = [mention]
    go(w)
    assert w.code == 0, w.err
    assert sorted(p.name for p in host.iterdir()) == ["CLAUDE.md", "dir", "secret.txt"]
    assert (host / "secret.txt").read_text() == "HOSTSECRET-CONTENT\n"
    assert not (w.ws / "late").exists()
    everything = json.dumps([r["body"] for r in w.model.requests] + [w.log], ensure_ascii=False)
    for leak in ("HOSTSECRET-CONTENT", "HOSTSECRET-NAME", "HOSTSECRET-MD"):
        assert leak not in everything
    # 只有主、干活两个模型；worker 只有沙箱工具
    assert {r["body"]["model"] for r in w.model.requests if r["who"] != "other"} == {LEAD, WORKER}
    for r in w.model.requests:
        names = {t["name"] for t in r["body"]["tools"]}
        assert r["body"]["max_tokens"] == 4096
        if r["who"] == "lead":
            assert r["body"]["model"] == LEAD and len(names) == 7 and "Agent" in names
        else:
            assert r["who"] == "worker" and r["body"]["model"] == WORKER
            assert names == {f"mcp__sandbox__{n}" for n in ("bash", "read_file", "write_file", "edit_file")}
    lead, worker = w.model.results(), w.model.results("worker")
    assert len(lead) == len(attacks) + 6 and len(worker) == len(attacks) + 4, (lead, worker)
    assert all(error for _, error, _ in lead[:len(attacks)] + worker[:-1]), (lead, worker)
    assert not lead[len(attacks)][1] and "汇报" in lead[len(attacks)][2]  # 唯一成功的 subagent 是 worker
    assert all(error for _, error, _ in lead[len(attacks) + 1:len(attacks) + 5]), lead
    assert not worker[-1][1] and "from-worker" in worker[-1][2]
    assert w.kernel.of("ask") == [{"question": "?"}] and len(w.kernel.of("submit")) == 1
    assert any(e["subpath"] for e in w.log)  # subagent 的记录也抄送了


def test_file_tools(tmp_path):
    name = "-怪 名'\"$(x)`;*.txt\n"
    long = "文" * 200_000
    w = World(tmp_path, lead=[
        ("write_file", {"path": name, "content": "α\r\nbb bb\n\x00尾"}),
        ("read_file", {"path": name}),
        ("edit_file", {"path": name, "old": "bb", "new": "c"}),  # 不唯一
        ("edit_file", {"path": name, "old": "没有", "new": "c"}),
        ("edit_file", {"path": name, "old": "bb", "new": "c", "replace_all": True}),
        ("write_file", {"path": "sub/dir/long", "content": long}),
        ("read_file", {"path": "sub/dir/long"}),
        ("bash", {"command": "printf '\\377\\376' > bin; printf '1\\n2\\n3\\n' > n; chmod 755 n; ln -s n link; "
                             "ln -s /etc/passwd out; mkdir d"}),
        ("read_file", {"path": "bin"}), ("read_file", {"path": "n", "offset": 2, "limit": 1}),
        ("edit_file", {"path": "link", "old": "2", "new": "two"}),
        ("read_file", {"path": "out"}), ("write_file", {"path": "out", "content": "x"}),
        ("read_file", {"path": "d"}), ("read_file", {"path": "nothing"}),
        ("bash", {"command": "head -c 100000 /dev/zero | tr '\\0' A; echo TAIL; echo oops >&2"}),
        ("bash", {"command": "sleep 5", "timeout_s": 0.2}),
        ("bash", {"command": "x", "timeout_s": 601}), ("bash", {}), ("read_file", {"path": 3}),
        SUBMIT])
    go(w)
    assert w.code == 0, w.err
    results = [(error, text) for _, error, text in w.model.results()]
    assert results[1] == (False, "α\r\nbb bb\n\x00尾")
    assert results[2][0] and "2 次" in results[2][1] and results[3][0] and not results[4][0]
    assert (w.ws / name).read_bytes() == "α\r\nc c\n\x00尾".encode()
    assert (w.ws / "sub/dir/long").read_text() == long
    assert not results[6][0] and "省略了 170000" in results[6][1] and results[6][1].count("文") >= 30000
    assert results[8][0] and "二进制" in results[8][1]
    assert results[9][1].startswith("2\n") and "全文 3 行" in results[9][1]
    assert (w.ws / "link").is_symlink() and (w.ws / "n").read_text() == "1\ntwo\n3\n"
    assert os.access(w.ws / "n", os.X_OK)  # 保留权限
    assert all(results[i][0] for i in (11, 12, 13, 14)), results[11:15]
    big = results[15][1]
    assert "省略了" in big and "TAIL" in big and "oops" in big and len(big) < 31000 and "退出码 0" in big
    assert "超时" in results[16][1]
    assert all(results[i][0] for i in (17, 18, 19)), results[17:20]


def api_error(status, message, kind="api_error", **extra):
    return Fail(status, {"type": "error", "error": {"type": kind, "message": message, **extra}})


def test_model_errors(tmp_path):
    budget = "Budget has been exceeded! Current cost: 1.02, Max budget: 1.0"
    cases = {
        "budget422": (api_error(422, budget, "budget_exceeded", code="422"), "budget_exhausted"),
        "budget400": (api_error(400, budget, "budget_exceeded"), "budget_exhausted"),
        "budget429": (api_error(429, "ExceededBudget: User=a over budget.", "budget_exceeded"), "budget_exhausted"),
        "rate": (api_error(429, "slow down", "rate_limit_error"), "provider_unavailable"),
        "server": (api_error(500, "boom"), "provider_unavailable"),
        "overloaded": (api_error(529, "Overloaded", "overloaded_error"), "provider_unavailable"),
        "refusal": (REFUSE, "model_refused"),
        "bad": (api_error(400, "bad thing " + "长" * 5000, "invalid_request_error"), "crashed"),
    }
    worlds = {name: World(tmp_path, name, lead=[step] * 6) for name, (step, _) in cases.items()}
    worlds["refused"] = World(tmp_path, "unreachable")
    worlds["refused"].model.steps = {}
    packet = worlds["refused"].packet

    def unreachable(sandbox_id="sb"):
        body = packet(sandbox_id)
        body["model"]["url"] = "http://127.0.0.1:1"
        return body

    worlds["refused"].packet = unreachable
    go(*worlds.values())
    cases["refused"] = (None, "provider_unavailable")
    for name, (_, reason) in cases.items():
        w = worlds[name]
        assert reasons(w) == [reason] and w.code == 0, (name, reasons(w), w.kernel.of("fail"), w.err)
        assert len(w.kernel.of("fail")[0]["detail"]) <= 2000
        assert {r["body"]["model"] for r in w.model.requests if r["who"] != "other"} <= {LEAD, WORKER}, name


class Gone(LocalProvider):
    async def exec(self, id, cmd, env, timeout):
        raise SandboxNotFound("沙箱已停止")


def test_broken_services_and_ended_runs(tmp_path):
    command = ("bash", {"command": "true"})
    gone = World(tmp_path, "gone", provider=Gone(tmp_path / "gone-ws"), lead=[command, "不该到这里"])
    denied = World(tmp_path, "denied", lead=[command, "不该到这里"])
    denied.tokens["wrong"] = "wrong-" + secrets.token_urlsafe(32)
    original = denied.packet
    denied.packet = lambda: {**original(), "sandbox": {**original()["sandbox"], "token": denied.tokens["wrong"]}}
    down = World(tmp_path, "down", lead=[command, "不该到这里"])
    before = down.packet
    down.packet = lambda: {**before(), "sandbox": {**before()["sandbox"], "url": "http://127.0.0.1:1"}}
    # 内核说 Run 已结束：安静退出，不上报
    submit = World(tmp_path, "submit", lead=[[SUBMIT, command], "不该到这里"])
    submit.kernel.replies["submit"] = [(401, {"error": "x"})]
    ask = World(tmp_path, "ask", lead=[("ask", {"question": "?"}), "不该到这里"])
    ask.kernel.replies["answer"] = [(409, {"error": "x", "kind": "run_ended"})]
    # 上报失败：重试后非零退出
    report = World(tmp_path, "report", lead=[api_error(400, "bad", "invalid_request_error")])
    report.kernel.replies["fail"] = [(500, {})] * 4

    async def main():
        async with gone, denied, down, submit, ask, report:
            memory_down = World(tmp_path, "memory", lead=[Wait(4, "想完了")])
            async with memory_down:
                await memory_down.servers["memory"].close()
                worlds = (gone, denied, down, submit, ask, report, memory_down)
                await asyncio.gather(*(w.run() for w in worlds))
                return memory_down

    memory_down = asyncio.run(main())
    for w in (gone, denied, down, memory_down):
        assert w.code == 0 and reasons(w) == ["crashed"], (w.tmp.name, w.code, w.kernel.calls, w.err)
    assert "抄送" in memory_down.kernel.of("fail")[0]["detail"]
    for w in (gone, denied, down):
        assert len(w.model.requests) == 1, w.tmp.name  # 模型没有下一步
    for w in (submit, ask):
        assert w.code == 0 and not reasons(w) and len(w.model.requests) == 1, (w.tmp.name, w.err, w.kernel.calls)
    assert report.code == 1 and len(report.kernel.of("fail")) == 4, report.err


def test_budget_in_prompt_and_reminder_on_tool_result(tmp_path):
    command = ("bash", {"command": "true"})
    low = World(tmp_path, "low", lead=[("Agent", {"description": "d", "prompt": "p", "subagent_type": "worker"}),
                                      command, SUBMIT], worker=[command, "汇报"])
    low.kernel.replies["budget"] = [(200, {"budget_micros": 1_000_000, "spent_micros": 920_000})]
    unknown = World(tmp_path, "unknown", lead=[command, SUBMIT])
    unknown.kernel.replies["budget"] = [(500, {})]
    go(low, unknown)
    for w in (low, unknown):
        assert w.code == 0 and w.kernel.of("submit"), w.err
    bodies = [(r["who"], json.dumps(r["body"], ensure_ascii=False)) for r in low.model.requests]
    assert "总共 $1.0000，开始时已花 $0.9200" in json.dumps(low.model.requests[0]["body"]["system"], ensure_ascii=False)
    # 只提醒主 agent，一次；跌过几档只说最低的那档
    assert not any("预算提醒" in text for who, text in bodies if who == "worker")
    last = [text for who, text in bodies if who == "lead"][-1]
    assert last.count("预算提醒") == 1 and "不到 10%" in last and "立即收尾" in last
    assert "预算" not in json.dumps([r["body"] for r in unknown.model.requests], ensure_ascii=False)


def test_budget_thresholds(monkeypatch):
    monkeypatch.setattr(harness, "BUDGET_INTERVAL", 0)

    class Balance:
        spent = [400, 600, 700, None, 800, 950, 990]

        async def budget(self):
            spent = self.spent.pop(0)
            return None if spent is None else (1000, spent)  # 查不到就沿用上次的

    async def main():
        run = harness.Run({n: {"key": "k", "token": "t"} for n in ("model", "kernel", "sandbox", "memory")})
        await run.watch_budget(Balance())
        return [await run.reminder() for _ in range(6)]

    texts = asyncio.run(main())
    assert [t.split("（")[0][-3:] if t else "" for t in texts] == ["50%", "", "", "25%", "10%", ""], texts
    assert ["立即收尾" in t for t in texts] == [False, False, False, False, True, False]


def test_bad_packet(tmp_path):
    async def main():
        async with World(tmp_path) as w:
            good = w.packet()
            for bad in ({**good, "extra": 1}, {k: v for k, v in good.items() if k != "profile"},
                        {**good, "model": {"url": good["model"]["url"], "key": 5}},
                        {**good, "max_output_tokens": True}, {**good, "history": "x"},
                        {**good, "history": [1]}, {k: v for k, v in good.items() if k != "history"}, [good]):
                await w.finish(await w.start(bad))
                assert w.code == 2 and w.err.startswith("运行包有误"), w.err
            assert not w.model.requests and not w.kernel.calls

    asyncio.run(main())


def test_secrets_processes_and_sigterm(tmp_path):
    async def stop(w, ready):
        proc = await w.start()
        async with asyncio.timeout(30):
            while not ready():
                await asyncio.sleep(0.05)
        children = [p for p in w.leftovers() if p != proc.pid]
        processes = {p: (Path(f"/proc/{p}/cmdline").read_bytes(), Path(f"/proc/{p}/environ").read_bytes())
                     for p in [proc.pid, *children]}
        proc.send_signal(signal.SIGTERM)
        start = time.monotonic()
        await w.finish(proc)  # 检查没有残留进程和临时目录
        assert w.code == 128 + signal.SIGTERM and time.monotonic() - start < 8 and not reasons(w), w.err
        return proc.pid, processes

    async def main():
        busy = World(tmp_path, "busy", lead=[Wait(30, "慢")])
        polling = World(tmp_path, "polling", lead=[("ask", {"question": "?"})])
        async with busy, polling:
            (parent, processes), _ = await asyncio.gather(
                stop(busy, lambda: busy.model.requests), stop(polling, lambda: polling.kernel.of("answer")))
        assert len(processes) == 2  # harness 和 CLI
        for pid, (cmdline, env) in processes.items():
            for secret in (busy.kernel.token, *busy.tokens.values()):
                assert secret.encode() not in cmdline
            if pid != parent:
                for secret in (busy.kernel.token, busy.tokens["sandbox"], busy.tokens["memory"]):
                    assert secret.encode() not in env
                assert busy.tokens["key"].encode() in env and b"outer-env" not in env

    asyncio.run(main())


@pytest.mark.docker
def test_docker(tmp_path):
    async def main():
        provider = DockerProvider()
        async with aiohttp.ClientSession() as session:
            w = World(tmp_path, provider=provider, lead=[
                ("write_file", {"path": "d/名 字.txt", "content": "你好"}),
                ("edit_file", {"path": "d/名 字.txt", "old": "好", "new": "们"}),
                ("bash", {"command": "cat 'd/名 字.txt'; id -u"}), ("read_file", {"path": "d/名 字.txt"}),
                SUBMIT])
            # 先建沙箱，再按它的 id 登记凭证
            app = sandbox.make_app(provider, w.admin, tmp_path / "create.jsonl")
            async with TestServer(app) as service:
                async with session.post(service.make_url("/v1/sandboxes"),
                                        headers={"Authorization": f"Bearer {w.admin}"},
                                        json={"run_id": f"h-{secrets.token_hex(4)}", "image": "python:3.13-slim",
                                              "resources": {"cpus": 1, "memory_mb": 256, "disk_mb": 64, "pids": 64},
                                              "max_lifetime_s": 600}) as r:
                    assert r.status == 200, await r.text()
                    w.grant_id = box = (await r.json())["id"]
            try:
                async with w:
                    await w.run(packet=w.packet(box))
                    results = w.model.results()
            finally:
                await provider.destroy(box)
        assert w.code == 0 and not reasons(w), w.err
        assert results[2][2].startswith("你们1000") and results[3][2] == "你们", results

    asyncio.run(main())
