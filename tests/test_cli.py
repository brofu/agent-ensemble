"""启动真实的内核进程，用真实的 ens 命令走一遍。"""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

import pytest

from agent_ensemble import cli

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


@pytest.fixture(scope="module")
def ens(tmp_path_factory):
    home = tmp_path_factory.mktemp("home") / "ens"
    env = {**os.environ, "ENS_HOME": str(home)}
    main = [sys.executable, "-c", "from agent_ensemble.cli import main; main()"]

    def run(*args, stdin=""):
        r = subprocess.run([*main, *args], env=env, input=stdin, capture_output=True, text=True, timeout=30)
        return r.returncode, r.stdout + r.stderr

    run.home = home
    code, out = run("status")
    assert code == 1 and "ens serve" in out
    server = subprocess.Popen([*main, "serve"], env=env, stdout=subprocess.DEVNULL)
    try:
        for _ in range(100):
            if server.poll() is not None:
                pytest.fail("内核没有启动，端口可能被占用")
            if (home / "token").exists() and run("status")[0] == 0:
                break
            time.sleep(0.1)
        yield run
    finally:
        server.terminate()
        server.wait(10)


def test_draft_approve_cancel(ens, tmp_path):
    code, out = ens("new", "导出 CSV", "--budget", "5")
    assert code == 0 and "T1  提议" in out and "$5.00" in out
    code, out = ens("approve", "T1", "--yes")
    assert code == 1 and "至少需要一个验收项" in out

    contract = json.loads(ens("contract", "T1")[1])
    contract["acceptance"].append(
        {"id": "tests", "kind": "program", "description": "测试通过", "command": "pytest"})
    path = tmp_path / "c.json"
    path.write_text(json.dumps(contract))
    assert ens("contract", "T1", "--set", str(path))[0] == 0

    assert ens("approve", "T1")[0] == 1  # 没有确认就不批准
    code, out = ens("approve", "T1", stdin="y\n")
    assert code == 0 and "就绪" in out
    code, out = ens("contract", "T1", "--set", str(path))
    assert code == 1 and "冻结" in out
    assert "已取消" in ens("cancel", "T1")[1]
    assert ens("cancel", "T1")[0] == 1
    assert "就绪 -> 已取消" in ens("status", "T1")[1]
    assert ens("status", "T99")[0] == 1


def test_api_needs_the_token(ens):
    for headers in ({}, {"Authorization": "Bearer wrong"}):
        with pytest.raises(urllib.error.HTTPError) as e:
            OPENER.open(urllib.request.Request(f"http://{cli.HOST}:{cli.PORT}/v1/tasks", headers=headers))
        assert e.value.code == 401
    assert (ens.home / "token").stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("path,body", [
    ("/v1/tasks", b"{"), ("/v1/tasks", b"[]"), ("/v1/tasks", b'{"goal": "x"}'),
    ("/v1/tasks", b'{"goal": "x", "budget_micros": 1.5}'),
    ("/v1/tasks", b'{"goal": "x", "budget_micros": true}'),
    ("/v1/tasks", b'{"goal": 1, "budget_micros": 1}'),
    ("/v1/tasks", b'{"goal": "x", "budget_micros": 1, "profile": []}'),
])
def test_bad_requests_get_400(ens, path, body):
    token = (ens.home / "token").read_text()
    request = urllib.request.Request(f"http://{cli.HOST}:{cli.PORT}{path}", data=body, method="POST",
                                     headers={"Authorization": f"Bearer {token}"})
    with pytest.raises(urllib.error.HTTPError) as e:
        OPENER.open(request)
    assert e.value.code == 400


@pytest.mark.parametrize("bad", ["0", "-1", "NaN", "inf", "abc", "0.0000001"])
def test_bad_budget(ens, bad):
    assert ens("new", "x", f"--budget={bad}")[0] == 2
