"""验收程序、批准前试跑和验收命令：真实的内核应用，配假的沙箱服务。真沙箱见 test_acceptance.py。"""

import asyncio
import base64
import contextlib
import hashlib
import io
import json
import os
import sys
import tarfile
from contextlib import asynccontextmanager
from types import SimpleNamespace

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from agent_ensemble import cli
from agent_ensemble.verifier import checks
from agent_ensemble.verifier.run import execute
from agent_ensemble.kernel.states import Reason, State
from test_dispatcher import HUMAN, SUBMIT, Sandbox, World, auth, idle_script, no_internal_errors, run  # noqa: F401

HUMAN_ITEM = {"id": "nice", "kind": "human", "description": "易读"}


def program(command, id="p"):
    return {"id": id, "kind": "program", "description": f"检查 {id}", "command": command}


def contract(*items, files=None):
    return {"goal": "g", "acceptance": list(items), "check_files": files or {}}


class Checking(Sandbox):
    """假沙箱多了执行、放文件和验收组。命令的行为由名字决定；验收容器在本进程里跑真的 verifier。"""

    def __init__(self):
        super().__init__()
        self.puts: dict[str, list] = {}  # 沙箱 id -> [(路径, 归档里的文件)]
        self.commands: list[tuple[str, str, float]] = []
        self.behave: dict[str, list[str]] = {}  # 命令 -> 依次的行为，最后一个一直沿用
        self.release = asyncio.Event()
        self.groups: dict[str, dict] = {}
        self.verifiers: list[dict] = []  # 验收容器的运行包；packets 只放干活的
        self.manual = False  # 验收容器起了但什么也不做，由测试代它发请求
        self.before_verify = None

    def app(self):
        app = super().app()
        grant, member = "/v1/groups/{group}/grant", "/v1/groups/{group}/sandboxes"
        one = member + "/{id}"
        app.add_routes([
            self.route("PUT", grant, "put_group", self.put_group),
            self.route("DELETE", grant, "delete_group", self.delete_group),
            self.route("POST", member, "create_box", self.group_create, admin=False),
            self.route("GET", one, "box_alive", self.group_alive, admin=False),
            self.route("DELETE", one, "delete_box", self.group_delete, admin=False),
            self.route("POST", one + "/exec", "exec", self.exec, admin=False),
            self.route("PUT", one + "/files", "put_files", self.put, admin=False),
            # 干活的沙箱放带入的项目
            self.route("PUT", "/v1/sandboxes/{id}/files", "put_files", self.put, admin=False)])
        return app

    async def put_group(self, request):
        self.groups[request.match_info["group"]] = await request.json()
        return web.json_response({})

    async def list_groups(self, request):
        return web.json_response([{"name": name} for name in self.groups])

    async def delete_group(self, request):
        name = request.match_info["group"]
        self.groups.pop(name, None)
        for id, box in list(self.boxes.items()):
            if box["run_id"].startswith(name + "."):
                self.boxes.pop(id)
                self.grants.pop(id, None)
        return web.json_response({})

    def member(self, request):
        group = self.groups.get(request.match_info["group"])
        return group if group and request.headers.get("Authorization") == f"Bearer {group['token']}" else None

    async def group_create(self, request):
        if not (group := self.member(request)):
            return web.json_response({"error": "x", "kind": "unauthorized"}, status=401)
        assert await request.json() == {}
        if group["image"] in self.gone:
            return self.no_image()
        self.count += 1
        id, run_id = f"sb-{self.count}", f"{request.match_info['group']}.{self.count}"
        self.bodies.append({"run_id": run_id, **{k: group[k] for k in ("image", "resources", "egress")}})
        self.boxes[id] = {"id": id, "run_id": run_id, "status": "running", "expires_at": group["expires_at"]}
        self.grants[id] = group["token"]
        return web.json_response({"id": id, "expires_at": group["expires_at"]})

    async def group_alive(self, request):
        if not self.member(request):
            return web.json_response({"error": "x", "kind": "unauthorized"}, status=401)
        return web.json_response({"alive": request.match_info["id"] in self.boxes})

    async def group_delete(self, request):
        if not self.member(request):
            return web.json_response({"error": "x", "kind": "unauthorized"}, status=401)
        return await self.delete(request)

    async def start(self, request):
        body = await request.json()
        if "verify" not in body["packet"]:
            return await super().start(request)
        self.count += 1
        id = f"h-{self.count}"
        record = self.harnesses[id] = {"id": id, "run_id": body["run_id"], "status": "running",
                                       "exit_code": None, "error": ""}
        self.verifiers.append(body["packet"])

        async def run():
            if self.manual:
                await asyncio.Event().wait()
            if self.before_verify:
                self.before_verify()
            record.update(status="exited", exit_code=await execute(body["packet"]))

        record["task"] = task = asyncio.create_task(run())
        self.tasks.add(task)
        return web.json_response({"id": id})

    def allowed(self, request):
        return request.headers.get("Authorization") == f"Bearer {self.grants.get(request.match_info['id'])}"

    async def put(self, request):
        assert self.allowed(request)
        with tarfile.open(fileobj=io.BytesIO(await request.read())) as tar:
            files = {m.name: tar.extractfile(m).read() for m in tar if m.isreg()}
        self.puts.setdefault(request.match_info["id"], []).append((request.query["path"], files))
        return web.json_response({})

    async def exec(self, request):
        id = request.match_info["id"]
        if not self.allowed(request):
            return web.json_response({"error": "x", "kind": "unauthorized"}, status=401)
        body = await request.json()
        command, code, timed_out = body["cmd"][2], 0, False
        if command != checks.CLEAR:
            self.commands.append((id, command, body["timeout"]))
            queue = self.behave.get(command, [command])
            how = queue.pop(0) if len(queue) > 1 else queue[0]
            if how == "break":
                self.boxes.pop(id, None)
                self.grants.pop(id, None)
                return web.json_response({"error": "沙箱已停止", "kind": "sandbox_not_found"}, status=409)
            if how == "hang":
                await self.release.wait()
                how = "fail"
            if how == "needs-artifact":
                code = 0 if any("a.txt" in files for _, files in self.puts.get(id, ())) else 1
            timed_out = how == "timeout"
            code = 1 if how == "fail" else 124 if timed_out else code
        return web.json_response({
            "exit_code": code, "timed_out": timed_out, "truncated": False, "duration_s": 0.1,
            "stdout": base64.b64encode(b"out-" + command[:20].encode() + b"\xff").decode(),
            "stderr": base64.b64encode(b"x" * 9000 + b"THE-END").decode()})


class Checked(World):
    def __init__(self, home):
        super().__init__(home, retry_max=0.05, timeout=5, create_timeout=5, delete_timeout=5)
        self.sb = Checking()

    def new(self, c, **kw):
        task = self.kernel.create_project("g", 1_000_000, **kw)
        self.kernel.approve(task, self.kernel.set_contract(task, c))
        self.d.wake.set()
        return task

    def draft(self, c):
        task = self.kernel.create_project("g", 1_000_000)
        return task, self.kernel.set_contract(task, c)

    @property
    def verifier(self):
        from agent_ensemble.kernel.server import VERIFIER
        return self.server.app[VERIFIER]

    def clean(self):
        return super().clean() and not self.verifier.jobs and not self.verifier.destroying \
            and not self.sb.groups and not self.verifier.tokens and not self.verifier.active

    async def until(self, condition, seconds=20):
        await super().until(condition, seconds)

    async def post(self, path, body):
        async with aiohttp.ClientSession() as session:
            async with session.post(self.url + path, headers=auth(HUMAN), json=body) as r:
                return r.status, await r.json()

    async def ens(self, *args, stdin=""):
        (self.home / "token").write_text(HUMAN)
        p = await asyncio.create_subprocess_exec(
            sys.executable, "-c", "from agent_ensemble.cli import main; main()", *args,
            env={**os.environ, "ENS_HOME": str(self.home), "ENS_URL": self.url},
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        out = (await p.communicate(stdin.encode()))[0].decode()
        return p.returncode, out


@asynccontextmanager
async def checked(home):
    w = Checked(home)
    await w.open()
    try:
        yield w
    finally:
        w.sb.release.set()
        await w.close()


def test_checks_then_human_judgement(tmp_path):
    async def main():
        async with checked(tmp_path) as w:
            files = {"tests/check.py": "assert True\n"}
            task = w.new(contract(program("needs-artifact"), program("pass", "q"), HUMAN_ITEM, files=files))
            await w.until(lambda: w.kernel.accepting() and w.kernel.accepting()[0]["checked"])
            await w.until(w.clean)
            assert w.task(task)["state"] == State.ACCEPTING
            first, second = (id for id, *_ in w.sb.commands)
            assert first != second  # 每项一个沙箱
            assert w.sb.puts[first] == [("/workspace", {"a.txt": b"hello"}),
                                        ("/workspace", {"tests/check.py": b"assert True\n"})]
            assert [t for *_, t in w.sb.commands] == [600, 600]
            assert all(b["run_id"].startswith(f"check-{w.kernel.instance}-1-") and len(b["run_id"]) <= 63
                       for b in w.sb.bodies[1:])
            event = w.task(task)["events"][-1]
            assert event["kind"] == "checked" and event["data"]["results"] == {"p": True, "q": True}
            e = event["data"]["evidence"]["p"]
            assert e["command"] == "needs-artifact" and e["exit_code"] == 0 and not e["timed_out"]
            assert e["stdout"].endswith("\ufffd") and len(e["stderr"]) == 4000 and e["stderr"].endswith("THE-END")

            code, out = await w.ens("status", f"T{task}")
            assert code == 0 and "验收 [p] 通过" in out and "待你判定 [nice] 易读" in out and "ens accept" in out
            assert (await w.ens("accept", f"T{task}"))[0] == 1  # 没有确认
            code, out = await w.ens("accept", f"T{task}", stdin="y\n")
            assert code == 0 and "完成" in out, out
            code, out = await w.ens("status", f"T{task}")
            assert "验收 [nice] 通过" in out and "人判定 Run 1 通过" in out
            assert (await w.ens("accept", f"T{task}", "--yes"))[0] == 1

            target = tmp_path / "got"
            target.mkdir()
            code, out = await w.ens("fetch", f"T{task}", str(target))
            assert code == 0 and (target / "a.txt").read_bytes() == b"hello", out
            code, out = await w.ens("fetch", f"T{task}", str(target))
            assert code == 1 and "不是空目录" in out

    run(main())


def test_reject_reaches_the_next_run(tmp_path):
    async def main():
        async with checked(tmp_path) as w:
            other = {"id": "short", "kind": "human", "description": "简短"}
            task = w.new(contract(HUMAN_ITEM, other))  # 只有人工项，也要先记 checked
            await w.until(lambda: w.kernel.accepting() and w.kernel.accepting()[0]["checked"])
            assert not w.sb.commands
            assert (await w.ens("reject", f"T{task}", "不行", "--item", "nope"))[0] == 1
            w.sb.script = idle_script
            code, out = await w.ens("reject", f"T{task}", "太啰嗦", "--item", "short")
            assert code == 0 and "就绪" in out or "执行中" in out, out
            await w.until(lambda: len(w.sb.packets) == 2)
            (note,) = w.sb.packets[1]["history"]
            assert "[nice] 通过：易读" in note and "[short] 不通过：简短" in note and "太啰嗦" in note
            assert "人的意见：太啰嗦" in (await w.ens("status", f"T{task}"))[1]

    run(main())


def test_failed_check_retries_with_output_in_history(tmp_path):
    async def main():
        async with checked(tmp_path) as w:
            w.sb.behave["check-it"] = ["fail"]
            task = w.new(contract(program("check-it"), HUMAN_ITEM), max_attempts=2)
            await w.state(task, State.FAILED)
            await w.until(w.clean)
            assert w.task(task)["reason"] == Reason.ACCEPTANCE_FAILED
            (note,) = w.sb.packets[1]["history"]
            assert all(t in note for t in ("[p] 不通过：检查 p", "check-it", "退出码 1", "out-check-it", "THE-END"))
            out = (await w.ens("status", f"T{task}"))[1]
            assert "验收 [p] 不通过" in out and "THE-END" in out and "待你判定" not in out

    run(main())


def test_platform_faults_are_not_failures(tmp_path):
    async def main():
        async with checked(tmp_path) as w:
            w.sb.faults["put_files"] = ["fail"] * 3
            w.sb.faults["exec"] = ["fail"] * 4  # 沙箱还在，算平台故障，超过三次也不判不通过
            gate = ["fail"] * 10**6
            w.sb.faults["delete_box"] = ["fail"] * 2
            w.sb.script = idle_script
            task = w.new(contract(program("pass")))
            await w.until(lambda: w.sb.packets)
            w.sb.faults["create_box"] = gate
            w.kernel.submit(1, {})
            await w.until(lambda: "沙箱服务返回 502" in w.verifier.waiting_for(task))
            assert w.task(task)["state"] == State.ACCEPTING
            gate.clear()
            await w.state(task, State.DONE)
            await w.until(w.clean)

    run(main())


@pytest.mark.parametrize("behaviour,state", [
    (["break", "break", "pass"], State.DONE), (["break"], State.FAILED)])
def test_a_command_that_keeps_breaking_the_sandbox_fails(tmp_path, behaviour, state):
    async def main():
        async with checked(tmp_path) as w:
            w.sb.behave["boom"] = list(behaviour)
            task = w.new(contract(program("boom")), max_attempts=1)
            await w.state(task, state)
            await w.until(w.clean)
            assert len(w.sb.commands) == 3
            if state == State.FAILED:
                assert "3 次" in w.task(task)["events"][-1]["data"]["evidence"]["p"]["note"]

    run(main())


def test_cancel_stops_and_cleans(tmp_path):
    async def main():
        async with checked(tmp_path) as w:
            tasks = [w.new(contract(program("hang"))) for _ in range(3)]
            await w.until(lambda: len(w.sb.commands) == 2)
            await asyncio.sleep(0.2)
            assert len(w.sb.commands) == 2 and len(w.verifier.jobs) == 2  # 同时最多验收 2 个
            for task in tasks:
                w.kernel.cancel(task)
            w.sb.release.set()
            await w.until(w.clean)
            assert all(w.task(t)["state"] == State.CANCELLED for t in tasks)

    run(main())


def test_restart_verifies_again_and_removes_leftovers(tmp_path):
    async def main():
        async with checked(tmp_path) as w:
            w.sb.behave["slow"] = ["hang", "pass"]
            task = w.new(contract(program("slow")))
            await w.until(lambda: w.sb.commands)
            await w.shutdown()
            await w.until(lambda: not w.sb.boxes)
            mine = f"check-{w.kernel.instance}-1-left"
            for name in (mine, "check-000000000000-1-other"):
                w.sb.boxes[name] = {"id": name, "run_id": name, "status": "running", "expires_at": 0}
            w.sb.release.set()
            await w.boot()
            await w.state(task, State.DONE)
            await w.until(lambda: list(w.sb.boxes) == ["check-000000000000-1-other"])

    run(main())


def test_tampered_artifacts_are_a_platform_fault(tmp_path):
    async def main():
        async with checked(tmp_path) as w:
            w.sb.script = idle_script
            task = w.new(contract(program("pass")))
            await w.until(lambda: w.sb.packets)
            path = tmp_path / "artifacts" / "run-1" / "001.tar"
            path.parent.mkdir(parents=True)
            path.write_bytes(b"changed")
            item = {"path": "/workspace/a", "file": "001.tar", "sha256": hashlib.sha256(b"original").hexdigest()}
            w.kernel.submit(1, {"artifacts": [item]})
            await w.until(lambda: "不一致" in w.verifier.waiting_for(task))
            path.unlink()
            await w.until(lambda: "读不到" in w.verifier.waiting_for(task))
            assert w.task(task)["state"] == State.ACCEPTING and not w.sb.commands

    run(main())


# ---- 验收容器和内核之间 ----


async def send(w, path, token, method="POST", **kw):
    async with aiohttp.ClientSession() as session:
        async with session.request(method, w.url + path, headers=auth(token), **kw) as r:
            return r.status, await r.read()


def honest(packet):
    """照运行包写一份全部通过的报告。"""
    p = packet["verify"]
    return {"contract_version": p["contract_version"], "artifacts": [a["sha256"] for a in p["artifacts"]],
            "results": {i["id"]: True for i in p["items"]},
            "evidence": {i["id"]: {"command": i["command"], "exit_code": 0, "timed_out": False, "duration_s": 0.1,
                                   "stdout": "", "stderr": ""} for i in p["items"]}}


def test_a_report_must_match_on_every_count(tmp_path):
    async def main():
        async with checked(tmp_path) as w:
            w.sb.manual = True
            task = w.new(contract(program("pass", "a"), program("pass", "b"), HUMAN_ITEM))
            await w.until(lambda: w.sb.verifiers)
            (packet,) = w.sb.verifiers
            p, token = packet["verify"], packet["verify"]["kernel"]["token"]
            good = honest(packet)
            assert good["artifacts"] and p["contract_version"] == w.task(task)["contract_version"]
            assert p["items"] == [{"id": i, "command": "pass", "timeout": 600} for i in "ab"]
            run_token = w.sb.packets[0]["kernel"]["token"]

            def untouched():
                t = w.task(task)
                assert t["state"] == State.ACCEPTING
                assert not [e for e in t["events"] if e["kind"] == "checked"]

            # 伪造报告：干活 Run 的凭证、人的凭证、验收组凭证、瞎编的凭证
            for wrong in (run_token, HUMAN, p["sandbox"]["token"], "x" * 43, ""):
                for path, method in (("/v1/verify/report", "POST"), ("/v1/verify/progress", "POST"),
                                     ("/v1/verify/artifact?index=0", "GET"), ("/v1/verify/input", "GET")):
                    status, _ = await send(w, path, wrong, method, json=good)
                    assert status == 401, (path, wrong)
            # 验收凭证调不了别的接口
            for method, path in (("POST", "/v1/run/submit"), ("POST", "/v1/run/ask"), ("POST", "/v1/run/fail"),
                                 ("GET", "/v1/tasks"), ("POST", f"/v1/tasks/{task}/review"),
                                 ("POST", f"/v1/tasks/{task}/cancel"), ("GET", "/v1/dashboard")):
                status, _ = await send(w, path, token, method, json=SUBMIT)
                assert status == 401, path
            untouched()

            bad_evidence = {**good["evidence"], "a": {"command": "pass", "exit_code": "0"}}

            def claims(ok, **changed):  # a 的结果和证据对不上
                return {**good, "results": {**good["results"], "a": ok},
                        "evidence": {**good["evidence"], "a": {**good["evidence"]["a"], **changed}}}
            note_only = {**good, "evidence": {**good["evidence"], "a": {"command": "pass", "note": "没执行"}}}
            for bad in (
                    {**good, "artifacts": []}, {**good, "artifacts": ["0" * 64]},
                    {**good, "artifacts": good["artifacts"] * 2},
                    {**good, "contract_version": p["contract_version"] + 1},
                    {**good, "contract_version": str(p["contract_version"])},
                    {**good, "results": {"a": True}},  # 少一项
                    {**good, "results": {**good["results"], "nice": True}},  # 多一项（人工项）
                    {**good, "results": {**good["results"], "z": True}},
                    {**good, "results": {"a": True, "b": 1}}, {**good, "results": [True, True]},
                    {**good, "evidence": {"a": good["evidence"]["a"]}}, {**good, "evidence": bad_evidence},
                    claims(True, exit_code=1), claims(True, timed_out=True), claims(True, exit_code=None),
                    claims(False), note_only,
                    {**good, "extra": 1}, {"results": good["results"]}, [good]):
                status, body = await send(w, "/v1/verify/report", token, json=bad)
                assert status == 409, (bad, body)
                untouched()
            assert "验收报告被拒绝" in w.verifier.waiting_for(task)
            for raw in (b"{", b'{"a": NaN}', json.dumps(good).replace('""', '"\\ud800"').encode()):
                assert (await send(w, "/v1/verify/report", token, data=raw))[0] == 409, raw
                untouched()
            for bad in ({"broken": {"a": 3}}, {"broken": {"z": 1}}, {"done": {"z": [True, {}]}},
                        {"done": {"a": [1, good["evidence"]["a"]]}}, {"done": {"a": [False, good["evidence"]["a"]]}}, {"state": "done"}, {"why": 1}):
                assert (await send(w, "/v1/verify/progress", token, json=bad))[0] == 400, bad
            for path in ("artifact?index=1", "artifact?index=-1", "artifact?index=../x", "artifact", "input"):
                assert (await send(w, "/v1/verify/" + path, token, "GET"))[0] == 404, path
            status, data = await send(w, "/v1/verify/artifact?index=0", token, "GET")
            assert status == 200 and hashlib.sha256(data).hexdigest() == good["artifacts"][0]
            untouched()

            # 证据里的命令以契约为准
            forged = {**good, "evidence": {**good["evidence"], "a": {**good["evidence"]["a"], "command": "rm"}}}
            raw = json.dumps(forged).encode()
            assert (await send(w, "/v1/verify/report", token, data=raw))[0] == 200
            # 原样重交照样答应，换了内容不行，都不会记第二次
            for _ in range(2):
                assert (await send(w, "/v1/verify/report", token, data=raw))[0] == 200
            assert (await send(w, "/v1/verify/report", token, json={**good, "results": {"a": False, "b": True}}))[0] == 409
            (event,) = [e for e in w.task(task)["events"] if e["kind"] == "checked"]
            assert event["data"]["results"] == {"a": True, "b": True}
            assert event["data"]["evidence"]["a"]["command"] == "pass"
            await w.until(w.clean)
            assert (await send(w, "/v1/verify/report", token, data=raw))[0] == 200  # 容器收掉之后的重交
            assert (await send(w, "/v1/verify/progress", token, json={}))[0] == 401
            assert (await send(w, "/v1/verify/artifact?index=0", token, "GET"))[0] == 401

    run(main())


def test_a_report_for_a_cancelled_or_restarted_verification_is_refused(tmp_path):
    async def main():
        async with checked(tmp_path) as w:
            w.sb.manual = True
            task = w.new(contract(program("pass")))
            await w.until(lambda: w.sb.verifiers)
            old = w.sb.verifiers[0]
            await w.shutdown()
            await w.boot()
            await w.until(lambda: len(w.sb.verifiers) == 2)
            status, _ = await send(w, "/v1/verify/report", old["verify"]["kernel"]["token"], json=honest(old))
            assert status == 401
            assert old["verify"]["sandbox"]["group"] not in w.sb.groups
            new = w.sb.verifiers[1]
            w.kernel.cancel(task)
            await w.until(w.clean)
            status, _ = await send(w, "/v1/verify/report", new["verify"]["kernel"]["token"], json=honest(new))
            assert status == 401 and w.task(task)["state"] == State.CANCELLED

    run(main())


def test_a_killed_verifier_is_replaced_and_keeps_finished_items(tmp_path):
    async def main():
        async with checked(tmp_path) as w:
            w.sb.behave["slow"] = ["hang", "pass"]
            task = w.new(contract(program("pass", "a"), program("slow", "b")))
            await w.until(lambda: len(w.sb.commands) == 2)
            (record,) = [h for h in w.sb.harnesses.values() if h["run_id"].startswith("check-")]
            record["task"].cancel()
            record.update(status="exited", exit_code=137)
            await w.state(task, State.DONE)
            w.sb.release.set()
            await w.until(w.clean)
            assert len(w.sb.verifiers) == 2 and [c for _, c, _ in w.sb.commands] == ["pass", "slow", "slow"]

    run(main())


def test_broken_counts_survive_a_new_verifier(tmp_path):
    async def main():
        async with checked(tmp_path) as w:
            # 弄坏两次之后平台出故障、换了容器，第三次弄坏就判不通过
            w.sb.behave["boom"] = ["break"]
            original = w.sb.group_create
            calls = []

            async def create(request):
                calls.append(1)
                if len(calls) == 3:
                    return web.json_response({"error": "x", "kind": "platform_error"}, status=502)
                return await original(request)

            w.sb.group_create = create
            await w.shutdown()  # 换掉路由上的处理函数要重建假服务
            await w.sb_server.close()
            w.sb_server = TestServer(w.sb.app())
            await w.sb_server.start_server()
            await w.boot()
            task = w.new(contract(program("boom")), max_attempts=1)
            await w.state(task, State.FAILED)
            await w.until(w.clean)
            assert len(w.sb.commands) == 3 and len(w.sb.verifiers) == 2
            assert w.sb.verifiers[1]["verify"]["broken"] == {"p": 2}

    run(main())


def test_an_artifact_changed_after_the_kernel_checked_it(tmp_path):
    async def main():
        async with checked(tmp_path) as w:
            path = tmp_path / "artifacts" / "run-1" / "001.tar"
            w.sb.before_verify = lambda: path.write_bytes(b"changed")
            task = w.new(contract(program("needs-artifact")))
            await w.until(lambda: "001.tar 与交付记录不一致" in w.verifier.waiting_for(task))
            assert w.task(task)["state"] == State.ACCEPTING and not w.sb.commands
            w.kernel.cancel(task)
            await w.until(w.clean)

    run(main())


# ---- 批准前试跑 ----


def test_approve_probes_every_program_item(tmp_path):
    async def main():
        async with checked(tmp_path) as w:
            w.sb.behave["slow"] = ["timeout"]
            items = [program("needs-artifact", "a"), program("pass", "b"), program("slow", "c"), HUMAN_ITEM]
            task, version = w.draft(contract(*items, files={"x.py": "1"}))
            url = f"/v1/tasks/{task}/approve"
            status, body = await w.post(url, {"version": version + 1})
            assert status == 409 and not w.sb.commands
            status, body = await w.post(url, {"version": version})
            assert status == 409 and "[b] 检查 b" in body["error"] and "test -e" in body["error"], body
            assert "[a]" not in body["error"] and "[c]" not in body["error"]
            assert w.task(task)["state"] == State.PROPOSED
            assert [t for *_, t in w.sb.commands] == [60] * 6  # 每项两次
            assert all(puts == [("/workspace", {"x.py": b"1"})] for puts in w.sb.puts.values())
            await w.until(w.clean)
            code, out = await w.ens("approve", f"T{task}", "--yes")
            assert code == 1 and "正在试跑验收项" in out and "没有批准" in out and "| 1" in out, out

    run(main())


def test_approve_when_the_probe_cannot_run_or_things_change(tmp_path):
    async def main():
        async with checked(tmp_path) as w:
            task, version = w.draft(contract(program("boom")))
            url = f"/v1/tasks/{task}/approve"
            w.sb.faults["create_box"] = ["fail"]
            status, body = await w.post(url, {"version": version})
            assert status == 503 and "沙箱服务" in body["error"]
            assert w.task(task)["state"] == State.PROPOSED

            w.sb.behave["boom"] = ["hang"]  # 试跑期间改了契约
            pending = asyncio.create_task(w.post(url, {"version": version}))
            await w.until(lambda: w.sb.commands)
            version = w.kernel.set_contract(task, contract(program("fail")))
            w.sb.behave["boom"] = ["fail"]
            w.sb.release.set()
            status, body = await pending
            assert status == 409 and "契约已更新" in body["error"]

            both = await asyncio.gather(*(w.post(url, {"version": version}) for _ in range(2)))
            assert sorted(status for status, _ in both) == [200, 409]
            await w.until(lambda: not w.sb.commands or w.clean() or w.sb.harnesses)

    run(main())


def test_client_that_disconnects_leaves_no_sandbox(tmp_path):
    async def main():
        async with checked(tmp_path) as w:
            w.sb.behave["slow"] = ["hang"]
            task, version = w.draft(contract(program("slow")))
            pending = asyncio.create_task(w.post(f"/v1/tasks/{task}/approve", {"version": version}))
            await w.until(lambda: w.sb.commands)
            pending.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await pending
            w.sb.release.set()
            await w.until(lambda: not w.sb.boxes and not w.verifier.probes)

    run(main())


def test_reopen_with_a_new_contract_is_probed(tmp_path):
    async def main():
        async with checked(tmp_path) as w:
            w.sb.behave["never"] = ["fail"]
            task = w.new(contract(program("never")), max_attempts=1)
            await w.state(task, State.FAILED)
            url = f"/v1/tasks/{task}/reopen"
            status, body = await w.post(url, {"contract": contract(program("pass", "z"))})
            assert status == 409 and "[z]" in body["error"] and w.task(task)["state"] == State.FAILED
            w.sb.script = idle_script
            status, body = await w.post(url, {"contract": contract(program("never", "z"))})
            assert status == 200, body

    run(main())


# ---- 取产物 ----


def archive(*members):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for name, kind, value in members:
            info = tarfile.TarInfo(name)
            if kind == "file":
                info.size = len(value)
                tar.addfile(info, io.BytesIO(value))
            else:
                info.type = {"sym": tarfile.SYMTYPE, "hard": tarfile.LNKTYPE, "dev": tarfile.CHRTYPE}[kind]
                info.linkname = value
                tar.addfile(info)
    return out.getvalue()


def delivery(tmp_path, monkeypatch, *tars):
    monkeypatch.setenv("ENS_HOME", str(tmp_path))
    directory = tmp_path / "artifacts" / "run-1"
    directory.mkdir(parents=True)
    items = []
    for n, (path, is_dir, data) in enumerate(tars):
        (directory / f"{n}.tar").write_bytes(data)
        items.append({"path": path, "dir": is_dir, "file": f"{n}.tar", "sha256": hashlib.sha256(data).hexdigest()})
    return items


def fetch(items, tmp_path, monkeypatch):
    task = {"runs": [{"id": 1, "outcome": "submitted", "delivery": {"artifacts": items}}]}
    monkeypatch.setattr(cli, "call", lambda *a, **k: task)
    cli.fetch(SimpleNamespace(id=1, directory=str(tmp_path / "out" / "t")))


def test_fetch_keeps_the_layout(tmp_path, monkeypatch):
    items = delivery(tmp_path, monkeypatch,
                     ("/workspace/src", True, archive(("m/a", "file", b"1"), ("m/l", "sym", "a"))),
                     ("/workspace/docs/r.md", False, archive(("r.md", "file", b"2"))))
    fetch(items, tmp_path, monkeypatch)
    out = tmp_path / "out" / "t"
    assert (out / "src/m/l").read_bytes() == b"1" and (out / "docs/r.md").read_bytes() == b"2"


@pytest.mark.parametrize("tars", [
    [("/workspace", True, archive(("../evil", "file", b"x")))],
    [("/workspace", True, archive(("l", "sym", "/etc/passwd")))],
    [("/workspace", True, archive(("l", "sym", "../..")))],
    [("/workspace", True, archive(("l", "hard", "../../x")))],
    [("/workspace", True, archive(("d", "dev", "")))],
    [("/workspace/../..", True, archive(("evil", "file", b"x")))],
    [("/etc", True, archive(("evil", "file", b"x")))],
])
def test_fetch_refuses_hostile_archives(tmp_path, monkeypatch, tars):
    items = delivery(tmp_path, monkeypatch, *tars)
    with pytest.raises(SystemExit) as e:
        fetch(items, tmp_path, monkeypatch)
    assert "失败" in str(e.value)
    assert list((tmp_path / "out").iterdir()) == []  # 什么也没留下，也没写到外面
    assert not list(tmp_path.rglob("evil"))


def test_fetch_never_writes_outside_through_chained_links(tmp_path, monkeypatch):
    # 单看每个链接都在目录里，接起来指到外面。新版解释器会先化简链接，旧版靠最后的检查
    items = delivery(tmp_path, monkeypatch,
                     ("/workspace", True, archive(("a", "sym", "b/.."), ("b", "sym", "."))),
                     ("/workspace/a", True, archive(("evil", "file", b"x"))))
    with contextlib.suppress(SystemExit):
        fetch(items, tmp_path, monkeypatch)
    out = tmp_path / "out" / "t"
    assert all(p.resolve().is_relative_to(out) for p in (tmp_path / "out").rglob("evil"))
    assert not (tmp_path / "out" / "evil").exists() and not (tmp_path / "evil").exists()


def test_fetch_checks_the_digest(tmp_path, monkeypatch):
    items = delivery(tmp_path, monkeypatch, ("/workspace", True, archive(("a", "file", b"1"))))
    (tmp_path / "artifacts/run-1/0.tar").write_bytes(archive(("a", "file", b"2")))
    with pytest.raises(SystemExit):
        fetch(items, tmp_path, monkeypatch)
