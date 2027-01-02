"""调度器和 Run 接口：真实的内核应用，配假的沙箱服务、记忆服务和 harness。"""

import asyncio
import base64
import contextlib
import hashlib
import io
import json
import secrets
import tarfile
import time
from contextlib import asynccontextmanager

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from agent_ensemble import cli
from agent_ensemble.harness.run import load_packet
from agent_ensemble.kernel import dispatcher as dispatching
from agent_ensemble.kernel import run_api
from agent_ensemble.kernel.kernel import Kernel
from agent_ensemble.kernel.profiles import PROFILES, TIERS
from agent_ensemble.kernel.server import make_app
from agent_ensemble.kernel.states import State

HUMAN = "human-" + secrets.token_urlsafe(32)
CONTRACT = {"goal": "g", "acceptance": [{"id": "a", "kind": "human", "description": "d"}]}
SUBMIT = {"summary": "做完了", "artifacts": ["/workspace/a.txt"], "known_issues": []}


@pytest.fixture(autouse=True)
def no_internal_errors(caplog):
    """调度器和接口里不该有意料之外的异常。故意制造异常的测试自己清掉记录。"""
    yield
    assert [r.getMessage() for r in caplog.get_records("call")
            if r.levelname == "ERROR" and r.name.startswith(("agent_ensemble", "aiohttp"))] == []


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def make_tar(name, data):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        info = tarfile.TarInfo(name)
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


def make_workspace(files):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        root = tarfile.TarInfo("workspace")
        root.type = tarfile.DIRTYPE
        tar.addfile(root)
        for path, data in files.items():
            info = tarfile.TarInfo(path.lstrip("/"))
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


class Service:
    """假服务的公共部分：核对管理凭证，按需注入故障。"""

    def __init__(self):
        self.admin = secrets.token_urlsafe(32)
        self.faults: dict[str, list[str]] = {}  # 操作 -> 依次发生的故障
        self.seen: list[str] = []

    def route(self, method, path, name, handler, admin=True):
        async def wrapped(request):
            self.seen.append(name)
            if admin and request.headers.get("Authorization") != f"Bearer {self.admin}":
                return web.json_response({"error": "x", "kind": "unauthorized"}, status=401)
            fault = self.faults[name].pop(0) if self.faults.get(name) else ""
            if fault == "fail":
                return web.json_response({"error": "x", "kind": "platform_error"}, status=502)
            if fault == "late":  # 调用方超时之后才生效
                await asyncio.sleep(0.4)
            response = await handler(request)
            if fault == "lost":  # 生效了但回复丢了
                return web.json_response({"error": "x", "kind": "internal"}, status=500)
            return response

        return web.route(method, path, wrapped)


class Sandbox(Service):
    def __init__(self):
        super().__init__()
        self.boxes: dict[str, dict] = {}
        self.grants: dict[str, str] = {}
        self.harnesses: dict[str, dict] = {}
        self.packets: list[dict] = []
        self.bodies: list[dict] = []
        self.files = {"/workspace/a.txt": b"hello"}
        self.skipped: list[str] = []
        self.gate: asyncio.Event | None = None  # 设置后取文件卡在这里
        self.script = submit_script
        self.tasks: set[asyncio.Task] = set()
        self.count = 0
        self.images = {"ens-coding:dev": "sha256:coding-1", "ens-web:dev": "sha256:web-1"}  # 名字 -> 现在的 ID
        self.gone: set[str] = set()  # 不在了的镜像

    def app(self):
        app = web.Application()
        one, harness = "/v1/sandboxes/{id}", "/v1/harnesses"
        app.add_routes([
            self.route("POST", "/v1/images/pin", "pin", self.pin),
            self.route("POST", "/v1/sandboxes", "create_box", self.create),
            self.route("GET", "/v1/sandboxes", "list_boxes", self.list),
            self.route("GET", "/v1/groups", "list_groups", self.list_groups),
            self.route("DELETE", one, "delete_box", self.delete),
            self.route("PUT", one + "/grant", "put_box_grant", self.put_grant),
            self.route("DELETE", one + "/grant", "delete_box_grant", self.delete_grant),
            self.route("GET", one + "/files", "get_files", self.get_files, admin=False),
            self.route("POST", harness, "create_harness", self.start),
            self.route("GET", harness, "list_harnesses", self.list_harnesses),
            self.route("DELETE", harness + "/{id}", "delete_harness", self.stop),
        ])
        return app

    def no_image(self):
        return web.json_response({"error": "本地没有这个镜像", "kind": "image_not_found"}, status=422)

    async def pin(self, request):
        image = (await request.json())["image"]
        id = self.images.get(image, image if image in self.images.values() else None)
        if id is None or id in self.gone:
            return self.no_image()
        return web.json_response({"image": id})

    async def create(self, request):
        body = await request.json()
        if body["image"] in self.gone:
            return self.no_image()
        self.bodies.append(body)
        self.count += 1
        id = f"sb-{self.count}"
        self.boxes[id] = {"id": id, "run_id": body["run_id"], "status": "running",
                          "expires_at": time.time() + body["max_lifetime_s"]}
        return web.json_response({"id": id, "expires_at": self.boxes[id]["expires_at"]})

    async def list(self, request):
        return web.json_response(list(self.boxes.values()))

    async def list_groups(self, request):
        return web.json_response([])

    async def delete(self, request):
        self.boxes.pop(request.match_info["id"], None)
        self.grants.pop(request.match_info["id"], None)
        return web.json_response({})

    async def put_grant(self, request):
        id, body = request.match_info["id"], await request.json()
        if id not in self.boxes:
            return web.json_response({"error": "x", "kind": "sandbox_not_found"}, status=404)
        assert body["expires_at"] <= self.boxes[id]["expires_at"]
        self.grants[id] = body["token"]
        return web.json_response({})

    async def delete_grant(self, request):
        self.grants.pop(request.match_info["id"], None)
        return web.json_response({})

    async def get_files(self, request):
        id = request.match_info["id"]
        if request.headers.get("Authorization") != f"Bearer {self.grants.get(id)}":
            return web.json_response({"error": "x", "kind": "unauthorized"}, status=401)
        if self.gate:
            await self.gate.wait()
        path = request.query["path"]
        if path == "/workspace":
            return web.Response(body=make_workspace(self.files), headers={"X-Dir": "1"})
        if path not in self.files:
            return web.json_response({"error": "路径不存在", "kind": "sandbox_error"}, status=409)
        header = {"names": self.skipped, "total": len(self.skipped), "truncated": False}
        return web.Response(body=make_tar(path.rsplit("/", 1)[1], self.files[path]), headers={
            "X-Skipped": base64.b64encode(json.dumps(header).encode()).decode()})

    async def start(self, request):
        body = await request.json()
        if any(h["run_id"] == body["run_id"] and h["status"] == "running" for h in self.harnesses.values()):
            return web.json_response({"error": "x", "kind": "conflict"}, status=409)
        self.count += 1
        id = f"h-{self.count}"
        record = self.harnesses[id] = {"id": id, "run_id": body["run_id"], "status": "running",
                                       "exit_code": None, "error": ""}
        self.packets.append(body["packet"])

        async def run():
            async with aiohttp.ClientSession() as session:
                try:
                    code, message = await self.script(Harness(session, body["packet"])), ""
                except Exception as e:
                    code, message = 1, repr(e)
            record.update(status="exited", exit_code=code, error=message)

        record["task"] = task = asyncio.create_task(run())
        self.tasks.add(task)
        return web.json_response({"id": id})

    async def list_harnesses(self, request):
        return web.json_response([{k: v for k, v in h.items() if k != "task"} for h in self.harnesses.values()])

    async def stop(self, request):
        if record := self.harnesses.pop(request.match_info["id"], None):
            record["task"].cancel()
        return web.json_response({})


class Memory(Service):
    def __init__(self):
        super().__init__()
        self.grants: dict[str, str] = {}
        self.previous: dict[str, list | None] = {}  # 登记时带的以前的 Run，没带是 None
        self.log: list[tuple[str, str]] = []

    def app(self):
        app = web.Application()
        one = "/v1/runs/{run_id}"
        app.add_routes([
            self.route("PUT", one + "/grant", "put_mem_grant", self.put_grant),
            self.route("DELETE", one + "/grant", "delete_mem_grant", self.delete_grant),
            self.route("GET", one + "/entries", "mem_entries", self.entries),
        ])
        return app

    async def put_grant(self, request):
        body = await request.json()
        self.grants[request.match_info["run_id"]] = body["token"]
        self.previous[request.match_info["run_id"]] = body.get("previous")
        return web.json_response({})

    async def delete_grant(self, request):
        self.grants.pop(request.match_info["run_id"], None)
        return web.json_response({})

    async def entries(self, request):
        return web.json_response({"entries": [], "next": None})


class Proxy(Service):
    """假 LiteLLM：行为照真实的接口。"""

    def __init__(self):
        super().__init__()
        self.keys: dict[str, dict] = {}
        self.prices = {model: (1e-6, 2e-6) for model in TIERS.values()}
        self.log: list[tuple[str, str]] = []  # (操作, key)

    def app(self):
        app = web.Application()
        app.add_routes([
            self.route("POST", "/key/generate", "generate_key", self.generate),
            self.route("POST", "/key/update", "update_key", self.update),
            self.route("POST", "/key/block", "block_key", self.block),
            self.route("GET", "/key/info", "key_info", self.info),
            self.route("GET", "/model/info", "model_info", self.models),
        ])
        return app

    async def generate(self, request):
        body = await request.json()
        self.keys.setdefault(body["key"], {**body, "spend": 0.0, "blocked": False})  # 已存在则不改
        return web.json_response({})

    async def update(self, request):
        body = await request.json()
        if body["key"] not in self.keys:
            return web.json_response({"error": "x"}, status=404)
        self.keys[body["key"]].update(body)
        self.log.append(("enable", body["key"]))
        return web.json_response({})

    async def block(self, request):
        key = (await request.json())["key"]
        if key not in self.keys:
            return web.json_response({"error": "x"}, status=404)
        self.keys[key]["blocked"] = True
        self.log.append(("disable", key))
        return web.json_response({})

    async def info(self, request):
        hashed = request.query["key"]
        for key, record in self.keys.items():
            if hashlib.sha256(key.encode()).hexdigest() == hashed:
                return web.json_response({"info": {"spend": record["spend"]}})
        return web.json_response({"error": "x"}, status=404)

    async def models(self, request):
        return web.json_response({"data": [
            {"model_name": name, "model_info": {"input_cost_per_token": i, "output_cost_per_token": o}}
            for name, (i, o) in self.prices.items()]})

    def enabled(self):
        return [key for key, record in self.keys.items() if not record["blocked"]]


class Harness:
    """按运行包调用内核接口。"""

    def __init__(self, session, packet):
        self.session, self.packet = session, packet

    async def call(self, method, path, **kw):
        kernel = self.packet["kernel"]
        async with self.session.request(method, kernel["url"] + path, headers=auth(kernel["token"]), **kw) as r:
            return r.status, await r.json()

    async def submit(self, **changes):
        return await self.call("POST", "/v1/run/submit", json={**SUBMIT, **changes})

    async def ask(self, question="用逗号吗？"):
        status, body = await self.call("POST", "/v1/run/ask", json={"question": question})
        assert status == 200, body
        return body["question_id"]

    async def answer(self, question_id):
        while True:
            status, body = await self.call("GET", "/v1/run/answer",
                                           params={"question_id": str(question_id), "wait": "1"})
            if status != 200:
                return None
            if body["answer"] is not None:
                return body["answer"]


async def submit_script(h):
    status, body = await h.submit()
    return 0 if status == 200 or body.get("kind") == "run_ended" else 1


async def idle_script(h):
    await asyncio.Event().wait()


async def ask_script(h):
    if h.packet["history"]:
        return await submit_script(h)
    if await h.answer(await h.ask()) is None:
        await asyncio.Event().wait()
    return await submit_script(h)


class World:
    def __init__(self, home, **config):
        self.home, self.options = home, config
        self.sb, self.mem, self.proxy = Sandbox(), Memory(), Proxy()

    async def open(self):
        self.home.mkdir(exist_ok=True)
        (self.home / "sandbox-admin-token").write_text(self.sb.admin)
        (self.home / "memory-admin-token").write_text(self.mem.admin)
        (self.home / "proxy-admin-key").write_text(self.proxy.admin)
        self.sb_server, self.mem_server = TestServer(self.sb.app()), TestServer(self.mem.app())
        self.proxy_server = TestServer(self.proxy.app())
        await self.sb_server.start_server()
        await self.mem_server.start_server()
        await self.proxy_server.start_server()
        await self.boot()

    async def boot(self):
        """启动内核（可在停掉之后再调用，模拟重启）。"""
        options = {"interval": 0.02, "retry_base": 0.01, "linger": 0.3, "timeout": 0.25,
                   "create_timeout": 0.25, "delete_timeout": 0.25, "stop_timeout": 3,
                   "spend_interval": 0.02, "spend_settle": 0.3, **self.options}
        config = dispatching.Config(
            self.home, sandbox_url=str(self.sb_server.make_url("")).rstrip("/"),
            memory_url=str(self.mem_server.make_url("")).rstrip("/"),
            proxy_url=str(self.proxy_server.make_url("")).rstrip("/"), **options)
        self.kernel = Kernel(self.home / "kernel.db")
        self.d = dispatching.Dispatcher(self.kernel, config)
        self.server = TestServer(make_app(self.kernel, HUMAN, self.d))
        await self.server.start_server()
        self.url = str(self.server.make_url("")).rstrip("/")
        config.harness_kernel_url, config.harness_sandbox_url = self.url, config.sandbox_url

    async def shutdown(self):
        await self.server.close()
        self.kernel.store.close()

    async def close(self):
        await self.shutdown()
        for task in self.sb.tasks:
            task.cancel()
        await self.sb_server.close()
        await self.mem_server.close()
        await self.proxy_server.close()

    def key(self, task):
        return self.d.proxy.key(task)

    def new(self, **kw):
        task = self.kernel.create_project("g", 1_000_000, **kw)
        self.kernel.approve(task, self.kernel.set_contract(task, CONTRACT))
        self.d.wake.set()
        return task

    def task(self, id):
        return self.kernel.task(id)

    async def until(self, condition, seconds=4):
        deadline = time.monotonic() + seconds
        while not condition():
            assert time.monotonic() < deadline, ("等不到", [
                (t["id"], t["state"], self.task(t["id"])["events"][-1]["data"]) for t in self.kernel.tasks()],
                self.d.blocked, self.sb.boxes, self.sb.harnesses, self.mem.grants, self.proxy.enabled())
            await asyncio.sleep(0.01)

    async def state(self, id, state):
        await self.until(lambda: self.task(id)["state"] == state)

    def clean(self):
        return not (self.sb.boxes or self.sb.grants or self.sb.harnesses or self.mem.grants or self.d.lives
                    or self.proxy.enabled())

    async def human(self, method, path, **kw):
        async with aiohttp.ClientSession() as session:
            async with session.request(method, self.url + path, headers=auth(HUMAN), **kw) as r:
                assert r.status == 200, await r.text()
                return await r.json()


@asynccontextmanager
async def world(home, **config):
    w = World(home, **config)
    await w.open()
    try:
        yield w
    finally:
        await w.close()


def run(coroutine):
    asyncio.run(asyncio.wait_for(coroutine, 30))


def test_run_from_start_to_delivery(tmp_path):
    async def main():
        async with world(tmp_path) as w:
            replies = []

            async def script(h):
                replies.append(await h.submit())
                replies.append(await h.submit())  # 提交之后 Run 已结束
                await asyncio.sleep(0.15)
                assert w.mem.grants and not w.sb.boxes  # 沙箱先销毁，会话凭证等 harness 退出
                return 0

            w.sb.script, w.sb.skipped = script, ["link"]
            task = w.new()
            await w.state(task, State.ACCEPTING)
            await w.until(w.clean)
            assert [r[0] for r in replies] == [200, 409] and replies[1][1]["kind"] == "run_ended"

            packet, body = w.sb.packets[0], w.sb.bodies[0]
            name = f"run-{w.kernel.instance}-1"
            assert packet["run_id"] == body["run_id"] == name and len(name) <= 63
            assert body["image"] == "ens-coding:dev" and body["egress"] == list(PROFILES["coding"].egress)
            assert body["resources"] == {"cpus": 2, "memory_mb": 2048, "disk_mb": 2048, "pids": 512}
            assert packet["max_output_tokens"] == 16000 and packet["history"] == []
            assert packet["lead_model"] == TIERS["strong"] and packet["contract"]["goal"] == "g"
            key = w.key(task)
            assert packet["model"]["key"] == key and packet["sandbox"]["id"] == "sb-1"
            assert key.startswith("sk-ens-") and len(key) == len("sk-ens-") + 64
            record = w.proxy.keys[key]
            assert record["max_budget"] == 1.0 and record["metadata"] == {"task_id": task}
            assert record["models"] == sorted([TIERS["strong"], TIERS["standard"]])
            assert record["duration"] == f"{3600 + 86400 + 600}s" and record["blocked"]
            assert load_packet(json.dumps(packet).encode()) == packet  # 真实 harness 认得这份运行包
            tokens = [packet[n]["token"] for n in ("kernel", "sandbox", "memory")]
            assert len(set(tokens)) == 3

            directory = tmp_path / "artifacts" / "run-1"
            delivery = w.task(task)["runs"][0]["delivery"]
            assert json.loads((directory / "manifest.json").read_text()) == delivery
            (item,) = delivery["artifacts"]
            data = (directory / item["file"]).read_bytes()
            assert item["path"] == "/workspace/a.txt" and item["size"] == len(data)
            assert item["sha256"] == hashlib.sha256(data).hexdigest() and item["skipped"]["names"] == ["link"]
            assert [p.name for p in (tmp_path / "artifacts").iterdir()] == ["run-1"]
            records = json.dumps(w.task(task), ensure_ascii=False)
            assert not any(secret in records for secret in [*tokens, key])
            assert all(key.encode() not in p.read_bytes() for p in tmp_path.rglob("*") if p.is_file())
            await w.until(lambda: w.kernel.accepting()[0]["checked"])
            shown = await w.human("GET", f"/v1/tasks/{task}")
            assert shown["waiting_for"] == "等你判定人工项（ens accept / reject）"

            # 验收没通过：下一次 Run 带着结果和人的意见
            w.sb.script = idle_script
            await w.human("POST", f"/v1/tasks/{task}/review",
                          json={"run_id": 1, "results": {"a": False}, "comment": "缺少表头"})
            await w.until(lambda: len(w.sb.packets) == 2)
            (note,) = w.sb.packets[1]["history"]
            assert "acceptance_failed" in note and "[a] 不通过：d" in note and "缺少表头" in note

    run(main())


def test_credentials_and_bad_requests(tmp_path):
    async def main():
        async with world(tmp_path) as w:
            w.sb.script = idle_script
            task = w.new()
            await w.until(lambda: w.sb.packets)
            h_token = w.sb.packets[0]["kernel"]["token"]
            async with aiohttp.ClientSession() as session:
                async def status(method, path, token, **kw):
                    async with session.request(method, w.url + path, headers=auth(token), **kw) as r:
                        return r.status, await r.json()

                for bad in (HUMAN, "x" * 40, ""):
                    for path in ("submit", "ask", "fail"):
                        assert (await status("POST", f"/v1/run/{path}", bad, json={}))[0] == 401
                    assert (await status("GET", "/v1/run/answer", bad))[0] == 401
                assert (await status("GET", "/v1/tasks", h_token))[0] == 401
                cases = [
                    ("submit", {}), ("submit", {**SUBMIT, "artifacts": []}),
                    ("submit", {**SUBMIT, "artifacts": ["/etc/passwd"]}),
                    ("submit", {**SUBMIT, "artifacts": ["/workspace/../etc"]}),
                    ("submit", {**SUBMIT, "artifacts": ["/workspace/a"] * 101}),
                    ("submit", {**SUBMIT, "known_issues": "x"}), ("submit", {**SUBMIT, "summary": 1}),
                    ("ask", {"question": "x" * 20001}), ("ask", {"question": " "}), ("ask", {"question": 1}),
                    ("fail", {"reason": "timeout", "detail": ""}), ("fail", {"reason": [], "detail": ""}),
                    ("fail", {"reason": "crashed", "detail": 1}),
                ]
                for path, body in cases:
                    code, reply = await status("POST", f"/v1/run/{path}", h_token, json=body)
                    assert code == 400, (path, body, reply)
                for params in ({"question_id": "x"}, {"question_id": "1", "wait": "31"},
                               {"question_id": "1", "wait": "nan"}):
                    assert (await status("GET", "/v1/run/answer", h_token, params=params))[0] == 400
                assert (await status("GET", "/v1/run/answer", h_token, params={"question_id": "9"}))[0] == 404
                assert w.task(task)["state"] == State.RUNNING and w.sb.grants

                await w.human("POST", f"/v1/tasks/{task}/cancel", json={})
                await w.until(w.clean)
                code, reply = await status("POST", "/v1/run/submit", h_token, json=SUBMIT)
                assert (code, reply["kind"]) == (409, "run_ended")
                assert w.task(task)["state"] == State.CANCELLED

    run(main())


def test_correctable_submit_errors_restore_the_credential(tmp_path, monkeypatch):
    async def main():
        async with world(tmp_path) as w:
            seen = []

            async def script(h):
                original = h.packet["sandbox"]["token"]
                seen.append(await h.submit(artifacts=["/workspace/a.txt", "/workspace/missing"]))
                assert list(w.sb.grants.values()) == [original]
                monkeypatch.setattr(run_api, "MAX_TOTAL", 100)
                seen.append(await h.submit())
                assert list(w.sb.grants.values()) == [original]
                monkeypatch.setattr(run_api, "MAX_TOTAL", 1 << 30)
                return await submit_script(h)

            w.sb.script = script
            task = w.new()
            await w.state(task, State.ACCEPTING)
            await w.until(w.clean)
            assert [code for code, _ in seen] == [400, 400]
            assert "missing" in seen[0][1]["error"] and "1 GiB" in seen[1][1]["error"]
            assert [p.name for p in (tmp_path / "artifacts").iterdir()] == ["run-1"]

    run(main())


def test_platform_failure_during_submit_crashes_the_run(tmp_path):
    async def one(home, operation, mode):
        async with world(home) as w:
            async def script(h):
                if len(w.sb.packets) == 1:
                    w.sb.faults[operation] = [mode]
                return await submit_script(h)

            w.sb.script = script
            task = w.new()
            await w.state(task, State.ACCEPTING)
            await w.until(w.clean)
            runs = w.task(task)["runs"]
            assert [r["outcome"] for r in runs] == ["failed", "submitted"], (operation, mode)
            assert runs[0]["reason"] == "crashed"
            assert not list((home / "artifacts").glob(".tmp*"))

    async def main():
        await asyncio.gather(*(one(tmp_path / f"{op}-{mode}", op, mode) for op, mode in (
            ("put_box_grant", "fail"), ("put_box_grant", "late"), ("get_files", "fail"),
            ("get_files", "lost"))))

    run(main())


@pytest.mark.parametrize("interrupt", ["cancel", "timeout"])
def test_cancel_or_timeout_during_submit(tmp_path, interrupt):
    async def main():
        async with world(tmp_path) as w:
            w.sb.gate, w.sb.script = asyncio.Event(), idle_script
            task = w.new(timeout_s=100, max_attempts=1)
            await w.until(lambda: w.sb.packets)
            others = []
            # 用自己的连接提交：Run 一结束，假 harness 就会被清掉
            async with aiohttp.ClientSession() as session:
                h = Harness(session, w.sb.packets[0])
                submitting = asyncio.create_task(h.submit())
                await w.until(lambda: "get_files" in w.sb.seen)
                for path, body in (("ask", {"question": "?"}), ("submit", SUBMIT),
                                   ("fail", {"reason": "crashed", "detail": ""})):
                    others.append(await h.call("POST", f"/v1/run/{path}", json=body))
                if interrupt == "cancel":
                    w.kernel.cancel(task)
                else:  # 已在提交中才缩短时限，机器慢时也稳定
                    with w.kernel.store.write() as db:
                        db.execute("UPDATE tasks SET timeout_s = 1 WHERE id = ?", (task,))
                await w.until(lambda: w.task(task)["runs"][0]["ended_at"])
                w.sb.gate.set()
                others.append(await submitting)
            await w.until(w.clean)
            assert w.task(task)["state"] == (State.CANCELLED if interrupt == "cancel" else State.FAILED)
            assert [(c, b["kind"]) for c, b in others] == [(409, "conflict")] * 3 + [(409, "run_ended")]
            assert w.task(task)["runs"][0]["delivery"] is None
            assert not list((tmp_path / "artifacts").iterdir())
            if interrupt == "timeout":
                assert w.task(task)["reason"] == "timeout"

    run(main())


def test_ask_resumes_the_same_run_and_frees_its_slot(tmp_path):
    async def main():
        async with world(tmp_path, max_runs=1) as w:
            got = []

            async def script(h):
                if h.packet["contract"] and len(w.sb.packets) == 1:
                    question = await h.ask()
                    got.append((await h.answer(question), w.task(first)["state"]))
                return await submit_script(h)

            w.sb.script = script
            first, second = w.new(timeout_s=1), w.new()
            await w.state(first, State.WAITING)
            await w.state(second, State.ACCEPTING)  # 等答复的不占名额
            await asyncio.sleep(1.2)  # 等待不计入时长
            assert w.task(first)["state"] == State.WAITING and w.sb.boxes and w.sb.harnesses
            listed = await w.human("GET", "/v1/tasks")
            assert listed[0]["waiting_for"] == "等你答复提问"

            await w.human("POST", f"/v1/tasks/{first}/answer", json={"text": "逗号"})
            await w.state(first, State.ACCEPTING)
            assert got == [("逗号", "running")]
            assert w.task(first)["attempts_used"] == 1 and len(w.task(first)["runs"]) == 1
            await w.until(w.clean)

    run(main())


@pytest.mark.parametrize("how", ["waited_too_long", "harness_died", "kernel_restart"])
def test_released_run_does_not_use_an_attempt(tmp_path, how):
    async def main():
        async with world(tmp_path, wait_max=0.2 if how == "waited_too_long" else 100) as w:
            async def script(h):
                if h.packet["history"]:
                    return await submit_script(h)
                await h.ask()
                if how == "harness_died":
                    return 3
                await asyncio.Event().wait()

            w.sb.script = script
            task = w.new(max_attempts=1)
            await w.state(task, State.WAITING)
            if how == "kernel_restart":
                await w.shutdown()
                assert not w.sb.harnesses and not w.sb.boxes  # 正常停止时停掉 harness
                await w.boot()
            await w.until(lambda: w.task(task)["runs"][0]["outcome"] == "released")
            await w.until(w.clean)
            assert w.task(task)["state"] == State.WAITING
            w.kernel.answer(task, "逗号")
            await w.state(task, State.ACCEPTING)
            assert w.task(task)["attempts_used"] == 1 and len(w.task(task)["runs"]) == 2
            history = w.sb.packets[-1]["history"]
            assert "用逗号吗？" in history[0] and "模型" in history[0] and "逗号" in history[0]

    run(main())


def test_dead_harness_crashes_retries_with_backoff_and_records_history(tmp_path):
    async def main():
        async with world(tmp_path, retry_base=0.3) as w:
            started = []

            async def script(h):
                started.append(time.monotonic())
                raise RuntimeError("炸了 " + h.packet["sandbox"]["token"])

            w.sb.script = script
            task = w.new(max_attempts=3)
            await w.until(lambda: len(started) == 1 and w.task(task)["state"] == State.READY)
            assert "后重试" in w.d.waiting_for(w.task(task))
            await w.state(task, State.FAILED)
            await w.until(w.clean)
            assert w.task(task)["reason"] == "crashed" and len(started) == 3
            assert started[1] - started[0] >= 0.3 and started[2] - started[1] >= 0.6
            history = w.sb.packets[-1]["history"]
            assert len(history) == 1 and "crashed" in history[0] and "退出码 1" in history[0]
            assert "炸了 ***" in history[0] and "模型或沙箱" in history[0]

    run(main())


def test_backoff_is_capped(tmp_path):
    async def main():
        async with world(tmp_path, retry_base=5, retry_max=300) as w:
            task = w.kernel.create_project("g", 1, max_attempts=20)
            w.kernel.approve(task, w.kernel.set_contract(task, CONTRACT))
            delays = []
            for _ in range(9):  # 这里没有 await，调度器插不进来
                w.kernel.fail_run(w.kernel.start_run(task), dispatching.Reason.CRASHED)
                delays.append(round(w.d.backoff(w.task(task))))
            assert delays == [5, 10, 20, 40, 80, 160, 300, 300, 300]

    run(main())


def test_reported_failures(tmp_path):
    async def one(home, reason, state):
        async with world(home) as w:
            async def script(h):
                status, _ = await h.call("POST", "/v1/run/fail", json={
                    "reason": reason, "detail": h.packet["model"]["key"] + "x" * 5000})
                return 0 if status == 200 else 1

            w.sb.script = script
            task = w.new(max_attempts=1)
            await w.state(task, state)
            await w.until(w.clean)
            assert w.task(task)["reason"] == reason
            detail = [e for e in w.task(task)["events"] if e["kind"] == "state"][-1]["data"]["detail"]
            assert detail.startswith("***") and len(detail) <= 2000

    async def main():
        await asyncio.gather(*(one(tmp_path / r, r, State.FAILED) for r in (
            "budget_exhausted", "provider_unavailable", "model_refused", "crashed")))

    run(main())


def test_timeout(tmp_path):
    async def main():
        async with world(tmp_path) as w:
            w.sb.script = idle_script
            task = w.new(timeout_s=1, max_attempts=1)
            await w.state(task, State.RUNNING)
            start = time.monotonic()
            await w.state(task, State.FAILED)
            assert 0.8 < time.monotonic() - start < 2.5
            assert w.task(task)["reason"] == "timeout"
            await w.until(w.clean)

    run(main())


@pytest.mark.parametrize("operation", ["create_box", "put_box_grant", "put_mem_grant", "create_harness"])
def test_cancel_during_startup(tmp_path, operation):
    async def main():
        async with world(tmp_path, timeout=2, create_timeout=2) as w:
            service = w.mem if "mem" in operation else w.sb
            service.faults[operation] = ["late"]
            task = w.new()
            await w.until(lambda: operation in service.seen)
            w.kernel.cancel(task)
            await w.until(w.clean)
            await asyncio.sleep(0.1)
            assert w.clean() and w.task(task)["state"] == State.CANCELLED

    run(main())


def test_answered_run_waits_for_a_slot_but_goes_first(tmp_path):
    async def main():
        async with world(tmp_path, max_runs=1) as w:
            async def script(h):
                if len(w.sb.packets) == 1:
                    await h.answer(await h.ask())
                return await idle_script(h)

            w.sb.script = script
            asker, busy = w.new(), w.new()
            await w.state(asker, State.WAITING)
            await w.state(busy, State.RUNNING)
            queued = w.new()
            await w.human("POST", f"/v1/tasks/{asker}/answer", json={"text": "逗号"})
            await asyncio.sleep(0.2)
            assert [w.task(t)["state"] for t in (asker, busy, queued)] == ["ready", "running", "ready"]
            assert "已答复，等空闲名额" in w.d.waiting_for(w.task(asker))
            w.kernel.cancel(busy)
            await w.state(asker, State.RUNNING)
            await asyncio.sleep(0.2)
            assert w.task(queued)["state"] == State.READY and len(w.task(asker)["runs"]) == 1

    run(main())


def test_waiting_runs_have_their_own_limit(tmp_path):
    async def main():
        async with world(tmp_path, max_runs=1, max_open=2) as w:
            async def script(h):
                await h.answer(await h.ask())

            w.sb.script = script
            tasks = [w.new() for _ in range(3)]
            await w.state(tasks[1], State.WAITING)
            await asyncio.sleep(0.2)
            assert [w.task(t)["state"] for t in tasks] == ["waiting", "waiting", "ready"]
            assert "最多 2 个" in w.d.waiting_for(w.task(tasks[2]))
            w.kernel.cancel(tasks[0])
            await w.state(tasks[2], State.WAITING)

    run(main())


def test_order_and_run_limit(tmp_path):
    async def main():
        async with world(tmp_path, max_runs=2) as w:
            w.sb.script = idle_script
            tasks = [w.kernel.create_project("g", 1) for _ in range(3)]
            for task in tasks:
                w.kernel.approve(task, w.kernel.set_contract(task, CONTRACT))
            await w.until(lambda: len(w.sb.packets) == 2)
            await asyncio.sleep(0.1)
            assert [w.task(t)["state"] for t in tasks] == ["running", "running", "ready"]
            assert len(w.sb.boxes) == 2
            w.kernel.cancel(tasks[0])
            await w.state(tasks[2], State.RUNNING)

    run(main())


def test_an_error_in_one_task_does_not_stop_the_others(tmp_path, caplog):
    async def main():
        async with world(tmp_path) as w:
            original = w.kernel.start_run

            def start_run(task_id):
                if task_id == 1:
                    raise RuntimeError("坏了")
                return original(task_id)

            w.kernel.start_run = start_run
            bad, good = w.new(), w.new()
            await w.state(good, State.ACCEPTING)
            w.sb.faults["list_harnesses"] = ["fail"]
            later = w.new()
            await w.state(later, State.ACCEPTING)
            assert w.task(bad)["state"] == State.READY

    run(main())
    caplog.clear()


@pytest.mark.parametrize("problem", ["proxy_key", "proxy", "price", "model", "create_box", "list_harnesses",
                                     "memory", "token"])
def test_nothing_starts_while_something_is_missing(tmp_path, monkeypatch, problem):
    async def main():
        async with world(tmp_path) as w:
            prices = dict(w.proxy.prices)
            if problem == "proxy_key":
                (tmp_path / "proxy-admin-key").unlink()
            elif problem == "proxy":
                w.proxy.faults["model_info"] = ["fail"] * 1000
            elif problem == "price":
                w.proxy.prices[TIERS["standard"]] = (1e-6, 0)
            elif problem == "model":
                del w.proxy.prices[TIERS["strong"]]
            elif problem == "create_box":
                w.sb.faults["list_boxes"] = ["fail"] * 1000
            elif problem == "list_harnesses":
                w.sb.faults["list_harnesses"] = ["fail"] * 1000
            elif problem == "memory":
                w.mem.faults["mem_entries"] = ["fail"] * 1000
            else:
                (tmp_path / "memory-admin-token").unlink()
            task = w.new(max_attempts=1)
            await w.until(lambda: w.d.blocked)
            await asyncio.sleep(0.1)
            assert w.task(task)["state"] == State.READY and not w.task(task)["runs"]
            assert "无法启动" in (await w.human("GET", f"/v1/tasks/{task}"))["waiting_for"]
            assert not any(s.admin in w.d.blocked for s in (w.sb, w.mem, w.proxy))
            if problem in ("price", "model"):
                assert TIERS["standard" if problem == "price" else "strong"] in w.d.blocked
            (tmp_path / "proxy-admin-key").write_text(w.proxy.admin)
            w.proxy.prices = prices
            w.proxy.faults.clear()
            w.sb.faults.clear()
            w.mem.faults.clear()
            (tmp_path / "memory-admin-token").write_text(w.mem.admin)
            await w.state(task, State.ACCEPTING)

    run(main())


def test_restart_cleans_only_this_instance(tmp_path):
    async def main():
        async with world(tmp_path) as w:
            w.sb.script = idle_script
            task = w.new()
            await w.until(lambda: w.sb.packets)
            instance = w.kernel.instance
            # 模拟内核被强杀：不走正常停止，外部资源都留着
            w.d.loop_task.cancel()
            leftovers = (dict(w.sb.boxes), dict(w.sb.harnesses), dict(w.mem.grants))
            await w.shutdown()
            w.sb.boxes, w.sb.harnesses, w.mem.grants = leftovers
            for name, id in (("run-ffffffffffff-1", "foreign"), (f"run-{instance}-99", "orphan")):
                w.sb.boxes[id] = {"id": id, "run_id": name, "status": "running", "expires_at": time.time() + 99}
                w.sb.harnesses[id] = {"id": id, "run_id": name, "status": "exited", "exit_code": 0,
                                      "error": "", "task": asyncio.create_task(asyncio.sleep(0))}
            w.options["max_runs"] = 0  # 只看清理
            await w.boot()
            assert w.kernel.instance == instance
            runs = w.task(task)["runs"]
            assert (runs[0]["outcome"], runs[0]["reason"]) == ("failed", "crashed")
            await w.until(lambda: set(w.sb.boxes) == set(w.sb.harnesses) == {"foreign"} and not w.mem.grants
                          and not w.d.lives)

    run(main())


def test_answered_but_not_resumed_run_is_released_on_restart(tmp_path):
    async def main():
        async with world(tmp_path) as w:
            w.sb.script = ask_script
            task = w.new(max_attempts=1)
            await w.state(task, State.WAITING)
            w.d.loop_task.cancel()
            w.kernel.answer(task, "好")
            await w.shutdown()
            await w.boot()
            await w.state(task, State.ACCEPTING)
            assert [r["outcome"] for r in w.task(task)["runs"]] == ["released", "submitted"]
            assert w.task(task)["attempts_used"] == 1

    run(main())


def test_cleanup_is_retried_until_it_succeeds(tmp_path):
    async def main():
        async with world(tmp_path) as w:
            for name in ("delete_box", "delete_box_grant", "delete_harness"):
                w.sb.faults[name] = ["fail"] * 5
            w.mem.faults["delete_mem_grant"] = ["fail"] * 5
            task = w.new()
            await w.state(task, State.ACCEPTING)
            await w.until(w.clean, 8)

    run(main())


OPERATIONS = ("list_boxes", "create_box", "put_box_grant", "delete_box_grant", "delete_box", "get_files",
              "create_harness", "list_harnesses", "delete_harness", "put_mem_grant", "delete_mem_grant",
              "mem_entries", "model_info", "generate_key", "update_key", "block_key", "key_info")


def test_fault_injection_leaves_nothing_and_never_wedges(tmp_path):
    """每个外部调用依次失败、回复丢失、超时后才生效。"""
    async def one(operation, mode, cancel):
        async with world(tmp_path / f"{operation}-{mode}-{cancel}") as w:
            service = w.mem if "mem" in operation else w.proxy if operation.endswith(("_key", "_info")) else w.sb
            service.faults[operation] = [mode]
            if cancel:
                w.sb.script = idle_script
            task = w.new(max_attempts=4)
            if cancel:
                await w.until(lambda: w.sb.packets)
                w.kernel.cancel(task)
            else:
                await w.state(task, State.ACCEPTING)
            await w.until(w.clean, 8)
            await asyncio.sleep(0.5)  # 迟到的创建也要被扫掉
            with contextlib.suppress(AssertionError):
                await w.until(w.clean, 2)
            assert w.clean(), (operation, mode, cancel, w.sb.boxes, w.sb.harnesses, w.mem.grants)

    async def main():
        cases = [(o, m, False) for o in OPERATIONS for m in ("fail", "lost", "late")]
        cases += [(o, m, True) for o in ("delete_box", "delete_harness", "delete_mem_grant", "list_boxes",
                                         "block_key")
                  for m in ("fail", "late")]
        for start in range(0, len(cases), 11):
            await asyncio.gather(*(one(*case) for case in cases[start:start + 11]))

    asyncio.run(asyncio.wait_for(main(), 40))


def test_key_is_reused_by_retries_and_disabled_between_them(tmp_path):
    async def main():
        async with world(tmp_path) as w:
            w.proxy.faults["block_key"] = ["fail"] * 5

            async def script(h):
                record = w.proxy.keys[h.packet["model"]["key"]]
                assert not record["blocked"]
                record["spend"] += 0.25
                return 3 if len(w.sb.packets) == 1 else await submit_script(h)

            w.sb.script = script
            task = w.new()
            await w.state(task, State.ACCEPTING)
            await w.until(w.clean)
            key = w.key(task)
            assert [p["model"]["key"] for p in w.sb.packets] == [key, key] and list(w.proxy.keys) == [key]
            # 旧 Run 停用成功（重试过）之后才启用给新 Run
            assert [what for what, _ in w.proxy.log] == ["enable", "disable", "enable", "disable"]
            await w.until(lambda: w.task(task)["spent_micros"] == 500_000)
            assert w.proxy.keys[key]["spend"] == 0.5

    run(main())


def test_new_run_waits_for_the_old_one_to_be_cleaned(tmp_path):
    async def main():
        async with world(tmp_path) as w:
            w.proxy.faults["block_key"] = ["fail"] * 1000

            async def script(h):
                return 3

            w.sb.script = script
            task = w.new(max_attempts=2)
            await w.until(lambda: w.task(task)["state"] == State.READY and w.task(task)["runs"])
            await asyncio.sleep(0.2)
            assert len(w.task(task)["runs"]) == 1 and "清理完" in w.d.waiting_for(w.task(task))
            w.proxy.faults.clear()
            await w.state(task, State.FAILED)
            await w.until(w.clean)

    run(main())


def test_restart_disables_keys_left_enabled(tmp_path):
    async def main():
        async with world(tmp_path) as w:
            task = w.new()
            await w.state(task, State.ACCEPTING)
            await w.until(w.clean)
            await w.shutdown()
            w.proxy.keys[w.key(task)].update(blocked=False, spend=0.125)  # 停用前内核就没了
            w.proxy.faults["block_key"] = ["fail"] * 3
            await w.boot()
            await w.until(lambda: w.clean() and w.task(task)["spent_micros"] == 125_000)

    run(main())


def test_spending_is_tracked_and_shown(tmp_path, caplog):
    async def main():
        async with world(tmp_path) as w:
            seen, go = [], asyncio.Event()

            async def script(h):
                w.proxy.faults["key_info"] = ["fail"] * 3  # 读不到只记警告
                w.proxy.keys[h.packet["model"]["key"]]["spend"] = 0.0123
                await go.wait()
                seen.append(await h.call("GET", "/v1/run/budget"))
                return await submit_script(h)

            w.sb.script = script
            task = w.new()
            await w.until(lambda: w.task(task)["spent_micros"] == 12_300)
            go.set()
            await w.state(task, State.ACCEPTING)
            assert seen == [(200, {"budget_micros": 1_000_000, "spent_micros": 12_300})]
            record = w.proxy.keys[w.key(task)]
            record["spend"] = 0.02  # Run 结束后才入账
            await w.until(lambda: w.task(task)["spent_micros"] == 20_000)
            record["spend"] = 0.001  # 只增不减
            await w.until(lambda: not w.d.metered)
            shown = await w.human("GET", f"/v1/tasks/{task}")
            assert shown["spent_micros"] == 20_000
            assert "花费 $0.0200 / 预算 $1.00" in cli.line(shown)

    run(main())
    assert any("读花费失败" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("case", ["kept", "empty", "too_big", "unreadable"])
def test_unfinished_work_is_kept_when_the_budget_runs_out(tmp_path, monkeypatch, capsys, case):
    async def main():
        async with world(tmp_path) as w:
            if case == "empty":
                w.sb.files = {}
            if case == "too_big":
                monkeypatch.setattr(run_api, "MAX_TOTAL", 100)

            async def script(h):
                if case == "unreadable":
                    w.sb.faults["get_files"] = ["fail"]
                await h.call("POST", "/v1/run/fail", json={"reason": "budget_exhausted", "detail": "x"})
                return 0

            w.sb.script = script
            task = w.new()
            await w.state(task, State.FAILED)
            await w.until(w.clean)
            directory = tmp_path / "artifacts" / "run-1-partial"
            notes = [e["data"] for e in w.task(task)["events"] if e["kind"] == "partial"]
            cli.show(await w.human("GET", f"/v1/tasks/{task}"))
            out = capsys.readouterr().out
            if case == "kept":
                (item,) = json.loads((directory / "manifest.json").read_text())["artifacts"]
                assert item["path"] == "/workspace"
                with tarfile.open(directory / item["file"]) as tar:
                    assert "workspace/a.txt" in tar.getnames()
                assert notes == [{"path": str(directory)}] and f"未完成的产物：{directory}" in out
            else:
                assert not directory.exists() and w.sb.seen.count("get_files") == 1
                if case == "empty":
                    assert not notes
                else:
                    assert len(notes) == 1 and "没能保存" in out, notes
            artifacts = tmp_path / "artifacts"
            assert not list(artifacts.glob(".tmp*"))

    run(main())
