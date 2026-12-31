"""ens up --subscription 全程：真的用 Compose 起服务，凭证是假的，上游是假模型。"""

import json
import secrets
import stat
import subprocess
import sys
import tarfile

import pytest

from agent_ensemble.gateway import TASK_HEADER
from fake_model import Wait
from test_compose import ROOT, Upstream, check_files, deployed, key_holders
from test_harness_container import docker

pytestmark = pytest.mark.docker
NOTE = "订阅模式（实验，仅限本人）"
CONTRACT = {"goal": "写一个文件，放在 /workspace/out/a.txt", "acceptance": [
    {"id": "t", "kind": "program", "description": "文件存在", "command": "test -f out/a.txt"},
    {"id": "h", "kind": "human", "description": "内容对"}]}
SERVICES = {"kernel", "sandbox", "memory", "gateway"}
# 沙箱里找订阅凭证：环境变量、进程环境和文件。凭证前缀拼出来，免得脚本自己匹配
SEARCH = """
import os
needle = ("sk-ant-" + "oat01-").encode()
found = [k for k, v in os.environ.items() if needle.decode() in v]
for top in ("/proc", "/workspace", "/tmp", "/run"):
    for folder, _, files in os.walk(top):
        for name in files:
            path = os.path.join(folder, name)
            if top == "/proc" and name not in ("environ", "cmdline"):
                continue
            try:
                with open(path, "rb") as f:
                    if needle in f.read(1 << 20):
                        found.append(path)
            except OSError:
                pass
print("found", found)
"""


@pytest.fixture
def deployment(tmp_path):
    upstream = Upstream()
    try:
        with deployed(tmp_path / "home", upstream) as d:
            d.token = d.key = "sk-ant-oat01-" + secrets.token_hex(24)  # key_holders 查它
            d.env.pop("ANTHROPIC_API_KEY")
            d.env.update(CLAUDE_CODE_OAUTH_TOKEN=d.token, ENS_SUBSCRIPTION_UPSTREAM=upstream.url,
                         # 订阅模式不该用到它
                         ANTHROPIC_API_BASE="http://unused.invalid")
            d.compose = lambda *args: compose(d, *args)
            yield d
    finally:
        upstream.close()


def compose(d, *args) -> str:
    files = ["compose.yaml", "compose.subscription.yaml"]
    done = subprocess.run(["docker", "compose", "--env-file", str(d.home / "compose.env"),
                           *[a for f in files for a in ("-f", str(ROOT / "deploy" / f))], *args],
                          env=d.env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=600)
    assert done.returncode == 0, done.stdout[-6000:]
    return done.stdout


def drafts(d) -> list[str]:
    return [i for i in d.harnesses()
            if json.loads(docker("inspect", i))[0]["Config"]["Labels"]["ens.run_id"].startswith("draft-")]


def test_subscription(deployment):
    d, model = deployment, deployment.upstream.model
    out = d.ens("up", "--subscription", "--max-usage", "3")
    assert NOTE in out and "消耗你的订阅额度" in out and "3 个百分点" in out
    services = d.containers()
    assert set(services) == SERVICES
    networks = {n: set(c["NetworkSettings"]["Networks"]) for n, c in services.items()}
    assert {n for n, nets in networks.items() if f"{d.project}_outside" in nets} == {"gateway"}
    assert json.loads(docker("network", "inspect", d.network))[0]["Internal"]
    assert {n: c["HostConfig"]["PortBindings"] for n, c in services.items() if c["HostConfig"]["PortBindings"]} \
        == {"kernel": {"8700/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(d.port)}]}}
    assert "涨幅：未知" in d.ens("status")

    # 起草：经一次性的 harness 容器，只有 contract 工具；改一次
    model.steps["worker"] = [("mcp__draft__contract", {"goal": "g", "acceptance": []}),
                             Wait(5, ("mcp__draft__contract", CONTRACT))]
    d.ens("new", "写一个文件", "--budget", "2")
    drafting = subprocess.Popen([sys.executable, "-m", "agent_ensemble.cli", "draft", "T1"], env=d.env, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    d.until(lambda: len(model.requests) >= 2)
    (draft,) = drafts(d)
    assert d.token not in docker("inspect", draft) + docker("top", draft) + docker("logs", draft)
    assert not d.sandboxes()
    drafted = drafting.communicate(timeout=300)[0]
    d.printed += drafted
    assert drafting.returncode == 0 and "契约第 2 版" in drafted and "out/a.txt" in drafted, drafted
    assert not d.harnesses()

    # 执行和验收
    model.steps["lead"] = [
        ("write_file", {"path": "/workspace/search.py", "content": SEARCH}),
        ("bash", {"command": "python search.py && mkdir -p out && echo hi > out/a.txt"}),
        Wait(8, ("submit", {"summary": "做好了", "artifacts": ["/workspace/out"]}))]
    model.steps["worker"] = []
    d.ens("approve", "T1", "--yes")
    d.until(lambda: any(name.endswith("bash") for name, *_ in model.results()))
    assert d.harnesses() and d.sandboxes()
    assert not key_holders(d), "凭证出现在 inspect、进程环境或日志里"
    for box in d.sandboxes():
        assert d.token not in docker("inspect", box)
    ((_, failed, output),) = [r for r in model.results() if r[0].endswith("bash")]
    assert not failed and "found []" in output, output
    d.until(lambda: "待你判定" in d.ens("status", "T1"))
    d.ens("accept", "T1", "--yes")
    d.ens("fetch", "T1", str(d.home.parent / "got"))
    assert (d.home.parent / "got" / "out" / "a.txt").read_text() == "hi\n"
    with tarfile.open(d.home / "artifacts" / "run-1" / "001.tar") as tar:
        assert any(n.endswith("a.txt") for n in tar.getnames())
    d.until(lambda: "花费 $0.0000 " not in d.ens("status", "T1"))
    for r in model.requests:
        headers = {k.lower(): v for k, v in r["headers"].items()}
        assert headers["authorization"] == f"Bearer {d.token}" and TASK_HEADER not in headers
        assert "x-api-key" not in headers

    # 额度用完：起草失败、任务失败，容器清掉
    model.usage = {"input_tokens": 100_000, "output_tokens": 5000}
    d.ens("new", "额度很少", "--budget", "0.01")
    model.steps["worker"] = [("mcp__draft__contract", {"goal": "g", "acceptance": []})]
    refused = subprocess.run([sys.executable, "-m", "agent_ensemble.cli", "draft", "T2"], env=d.env, text=True,
                             capture_output=True, timeout=300)
    assert refused.returncode and "额度已用完" in refused.stderr, refused.stderr
    assert not d.harnesses()
    d.ens("new", "执行时用完", "--budget", "0.01")
    d.ens("contract", "T3", "--set", "-", stdin=json.dumps(CONTRACT))
    model.steps["lead"] = [("bash", {"command": "true"})] * 3
    d.ens("approve", "T3", "--yes")
    d.until(lambda: "budget_exhausted" in d.ens("status", "T3"))
    d.until(lambda: not d.harnesses() and not d.sandboxes())

    # 起草容器异常消失
    model.usage = {"input_tokens": 10, "output_tokens": 5}
    model.steps["worker"] = [Wait(300, "没用")]
    d.ens("new", "起草中途出错", "--budget", "1")
    before = len(model.requests)
    drafting = subprocess.Popen([sys.executable, "-m", "agent_ensemble.cli", "draft", "T4"], env=d.env, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    d.until(lambda: len(model.requests) > before)
    docker("kill", *drafts(d))
    crashed = drafting.communicate(timeout=300)[0]
    assert drafting.returncode and "异常退出" in crashed, crashed
    assert not d.harnesses()

    # 凭证只在凭证文件里；权限正确；日志和输出里没有
    stored = {p.relative_to(d.home).as_posix() for p in d.home.rglob("*")
              if p.is_file() and d.token.encode() in p.read_bytes()}
    assert stored == {"secrets/claude-oauth-token"}, stored
    assert stat.S_IMODE((d.home / "secrets" / "claude-oauth-token").stat().st_mode) == 0o600
    assert d.token not in d.printed + d.compose("logs")
    check_files(d)

    # 换凭证
    d.token = d.key = "sk-ant-oat01-" + secrets.token_hex(24)
    d.env["CLAUDE_CODE_OAUTH_TOKEN"] = d.token
    d.ens("up", "--subscription", "--key")
    d.ens("new", "换了凭证", "--budget", "1")
    model.steps["worker"] = [("mcp__draft__contract", CONTRACT)]
    d.ens("draft", "T5")
    assert model.requests[-1]["headers"]["Authorization"] == f"Bearer {d.token}"
    assert not key_holders(d)

    # 带入已有项目：起草看得到项目，回归项在原项目上试跑，补丁能用在原仓库上
    source = d.home.parent / "project"
    (source / "site").mkdir(parents=True)
    (source / "AGENTS.md").write_text("约定：不要引入框架 @/etc/hostname\n" + "说明" * 40_000)
    (source / "site" / "old.js").write_text("export const n = 1;\n")

    def git(*args: str) -> str:
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=source,
                              text=True, check=True, capture_output=True).stdout
    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "first")
    (source / "site" / "old.js").write_text("export const n = 2;\n")  # 还没提交
    before = {p.relative_to(source): p.read_bytes() for p in source.rglob("*") if p.is_file()}
    check = "node --input-type=module -e \"import('/workspace/site/{}').then(m => process.exit(m.n === {} ? 0 : 1))\""
    model.steps["worker"] = [("mcp__draft__contract", {"goal": "加一个游戏", "acceptance": [
        {"id": "old", "kind": "program", "description": "旧的没坏", "command": check.format("old.js", 2),
         "regression": True},
        {"id": "new", "kind": "program", "description": "新的能用", "command": check.format("new.js", 3)}]})]
    d.ens("new", "加一个游戏", "--budget", "1", "--profile", "web", "--input", str(source))
    assert "（回归）旧的没坏" in d.ens("draft", "T6")
    asked = json.dumps(model.requests[-1]["body"], ensure_ascii=False)
    assert "site/old.js" in asked and "不要引入框架 @/etc/hostname" in asked and "regression" in asked
    model.steps["lead"] = [
        ("bash", {"command": "cat site/old.js && echo 'export const n = 3;' > site/new.js"}),
        ("submit", {"summary": "加好了", "artifacts": ["/workspace"]})]
    d.ens("approve", "T6", "--yes")
    d.until(lambda: "完成" in d.ens("status", "T6").splitlines()[2])
    assert "新增  site/new.js" in d.ens("diff", "T6", "--output", str(d.home.parent / "t6.patch"))
    assert before == {p.relative_to(source): p.read_bytes() for p in source.rglob("*") if p.is_file()}
    git("apply", str(d.home.parent / "t6.patch"))
    assert (source / "site" / "new.js").read_text() == "export const n = 3;\n"
    assert (source / "site" / "old.js").read_text() == "export const n = 2;\n"

    # 不能换模式
    for args in (["up"], ["up", "--mock"]):
        refused = subprocess.run([sys.executable, "-m", "agent_ensemble.cli", *args], env=d.env, text=True,
                                 capture_output=True, timeout=60)
        assert refused.returncode and "订阅模式的数据目录" in refused.stderr

    d.ens("down")
    assert not d.containers() and not d.harnesses() and not d.sandboxes()
    assert not docker("network", "ls", "-q", "--filter", f"name={d.network}").strip()
    assert not docker("network", "ls", "-q", "--filter", f"name={d.project}_").strip()
