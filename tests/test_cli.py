"""启动真实的内核进程，用真实的 ens 命令走一遍。"""

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from agent_ensemble import cli
from agent_ensemble.kernel.kernel import Kernel
from agent_ensemble.kernel.profiles import TIERS
from agent_ensemble.kernel.states import Reason

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class Boxes(BaseHTTPRequestHandler):
    """假沙箱服务：批准时要锁定镜像。这里没有沙箱。"""

    def reply(self, body):
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.reply([])

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.reply({"image": "sha256:test"})

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def ens(tmp_path_factory):
    home = tmp_path_factory.mktemp("home") / "ens"
    home.mkdir()
    (home / "sandbox-admin-token").write_text("test")
    boxes = ThreadingHTTPServer(("127.0.0.1", 0), Boxes)
    threading.Thread(target=boxes.serve_forever, daemon=True).start()
    env = {**os.environ, "ENS_HOME": str(home), "ENS_LISTEN": "127.0.0.1, 127.0.0.2",
           "ENS_SANDBOX_URL": f"http://127.0.0.1:{boxes.server_port}"}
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
        boxes.shutdown()
        boxes.server_close()


def test_draft_approve_cancel(ens, tmp_path):
    code, out = ens("new", "导出 CSV", "--budget", "5")
    assert code == 0 and "T1  提议" in out and "$5.00" in out
    code, out = ens("approve", "T1", "--yes")
    assert code == 1 and "至少需要一个验收项" in out

    contract = json.loads(ens("contract", "T1")[1])
    contract["acceptance"].append({"id": "ok", "kind": "human", "description": "可以"})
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


def test_web_prints_a_one_time_link(ens):
    code, out = ens("web", "--no-open")
    assert code == 0 and f"http://{cli.HOST}:{cli.PORT}/login#" in out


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
    ("/v1/tasks", b'{"goal": "x", "budget_micros": 1, "lead_tier": "opus"}'),
    ("/v1/tasks", b'{"goal": "x", "budget_micros": 1, "worker_tier": 1}'),
    ("/v1/tasks/1/reopen", b'{"lead_tier": "opus"}'),
    ("/v1/tasks/1/reopen", b'{"worker_tier": []}'),
])
def test_bad_requests_get_400(ens, path, body):
    if path.endswith("/reopen"):
        ens("new", "x", "--budget", "1")  # 保证 T1 存在，单独运行本测试时也成立
    token = (ens.home / "token").read_text()
    request = urllib.request.Request(f"http://{cli.HOST}:{cli.PORT}{path}", data=body, method="POST",
                                     headers={"Authorization": f"Bearer {token}"})
    with pytest.raises(urllib.error.HTTPError) as e:
        OPENER.open(request)
    assert e.value.code == 400


@pytest.mark.parametrize("bad", ["0", "-1", "NaN", "inf", "abc", "0.0000001"])
def test_bad_budget(ens, bad):
    assert ens("new", "x", f"--budget={bad}")[0] == 2


def test_model_tiers_and_runs(ens, tmp_path):
    code, out = ens("new", "选模型", "--budget", "5", "--lead", "light")
    assert code == 0 and "主模型 light，干活模型 standard" in out
    task = out.split()[0]
    number = int(task.removeprefix("T"))
    assert ens("new", "x", "--budget", "5", "--worker", "opus")[0] == 2

    contract = json.loads(ens("contract", task)[1])
    contract["acceptance"].append({"id": "ok", "kind": "human", "description": "可以"})
    path = tmp_path / "c.json"
    path.write_text(json.dumps(contract))
    assert ens("contract", task, "--set", str(path))[0] == 0
    assert ens("approve", task, "--yes")[0] == 0

    # 调度不对外开放，直接用内核开 Run
    kernel = Kernel(ens.home / "kernel.db")
    try:
        kernel.fail_run(kernel.start_run(number), Reason.MODEL_REFUSED)
        assert ens("reopen", task, "--lead", "strong", "--worker", "light")[0] == 0
        kernel.start_run(number)
    finally:
        kernel.store.close()
    out = ens("status", task)[1]
    assert "主模型 strong，干活模型 light" in out
    assert f"主模型 {TIERS['light']}，干活模型 {TIERS['standard']}，结果 失败（" in out
    assert f"主模型 {TIERS['strong']}，干活模型 {TIERS['light']}，结果 未结束" in out


def test_status_shows_why_nothing_starts_and_what_was_delivered(ens, tmp_path):
    task = ens("new", "交付", "--budget", "5")[1].split()[0]
    number = int(task.removeprefix("T"))
    contract = json.loads(ens("contract", task)[1])
    contract["acceptance"].append({"id": "ok", "kind": "human", "description": "可以"})
    path = tmp_path / "c.json"
    path.write_text(json.dumps(contract))
    ens("contract", task, "--set", str(path))
    assert ens("approve", task, "--yes")[0] == 0
    for _ in range(50):
        out = ens("status", task)[1]
        if "无法启动" in out:
            break
        time.sleep(0.2)
    # 没有 proxy 的管理凭证，本文件里的调度器不会开任何 Run
    assert "正在等：调度器无法启动" in out and "proxy-admin-key" in out
    assert "proxy-admin-key" in ens("status")[1]

    kernel = Kernel(ens.home / "kernel.db")
    try:
        run = kernel.start_run(number)
        item = {"path": "/workspace/报告.md", "file": "001.tar", "size": 2048, "sha256": "ab" * 32,
                "skipped": {"names": ["x"], "total": 1, "truncated": False}}
        kernel.submit(run, {"summary": "做完了", "known_issues": ["没测"], "artifacts": [item]})
    finally:
        kernel.store.close()
    out = ens("status", task)[1]
    assert "正在等：等待验收" in out and "遗留问题：没测" in out
    assert f"产物 /workspace/报告.md -> {ens.home}/artifacts/run-{run}/001.tar（2.0 KiB" in out
    assert "跳过 1 项" in out
    # 第二个监听地址也通
    token = (ens.home / "token").read_text()
    request = urllib.request.Request(f"http://127.0.0.2:{cli.PORT}/v1/tasks",
                                     headers={"Authorization": f"Bearer {token}"})
    assert OPENER.open(request).status == 200


def test_serve_refuses_an_old_database(tmp_path):
    path = tmp_path / "kernel.db"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE tasks (id INTEGER PRIMARY KEY)")
    db.close()
    before = path.read_bytes()
    r = subprocess.run(
        [sys.executable, "-c", "from agent_ensemble.cli import main; main()", "serve"],
        env={**os.environ, "ENS_HOME": str(tmp_path)}, capture_output=True, text=True, timeout=30)
    assert r.returncode != 0 and "启动失败" in r.stderr and "Traceback" not in r.stderr
    assert path.read_bytes() == before
