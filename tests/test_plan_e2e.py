"""整份计划全程联调：前台提出计划，两个任务并行，第三个用它们的成果，验收按原件判。"""

import io
import json
import tarfile

import aiohttp
import pytest

from fake_model import Wait
from litellm_stack import llm  # noqa: F401  fixture
from test_e2e import scenario
from test_harness_container import docker, images, names  # noqa: F401  fixture

pytestmark = pytest.mark.docker
CHECK = ("grep -q AAA inputs/a/a.txt && grep -q BBB inputs/b/b.txt "
         "&& cat inputs/a/a.txt inputs/b/b.txt | cmp - out.txt")


def bash(command):
    return ("bash", {"command": command})


def submit(*paths):
    return ("submit", {"summary": "做好了", "artifacts": list(paths)})


def task(key, needs=()):
    return {"key": key, "goal": f"任务{key}", "profile": "coding", "budget_usd": 1, "needs": list(needs)}


@scenario
async def test_plan_from_proposal_to_done(w):
    w.model.steps = {
        "front": [("propose_plan", {"tasks": [task("a"), task("b"), task("c", ["a", "b"])]}), "提好了"],
        "goal:任务a": [Wait(5, bash("echo AAA > a.txt")), submit("/workspace/a.txt")],
        "goal:任务b": [Wait(5, bash("echo BBB > b.txt")), submit("/workspace/b.txt")],
        "goal:任务c": [bash("cat inputs/a/a.txt inputs/b/b.txt > out.txt && echo TAMPERED > inputs/a/a.txt "
                          "&& cat inputs/a/a.txt"), submit("/workspace")]}
    url = f"http://127.0.0.1:{w.env['ENS_KERNEL_PORT']}"
    headers = {"Authorization": f"Bearer {(w.home / 'token').read_text().strip()}"}
    async with aiohttp.ClientSession(headers=headers) as client:
        async def human(method, path, **kw):
            async with client.request(method, url + path, **kw) as r:
                assert r.status == 200, await r.text()
                return await r.json()

        root = (await human("POST", "/v1/projects", json={"name": "聊天", "budget_micros": 8_000_000}))["root"]["id"]
        await human("POST", f"/v1/projects/{root}/messages", json={"text": "分三步做"})

        async def drafted():  # 假模型起草不出来，等它放弃后由人写契约
            rows = (await human("GET", f"/v1/projects/{root}"))["tasks"]
            if len(rows) < 3:
                return None
            full = [await human("GET", f"/v1/tasks/{t['id']}") for t in rows]
            return full if all(any(e["kind"] == "draft_failed" for e in t["events"]) for t in full) else None

        a, b, c = [t["id"] for t in await w.until(drafted, 90)]
        versions = {}
        for id, name, command in ((a, "a", "grep -q AAA a.txt"), (b, "b", "grep -q BBB b.txt"), (c, "c", CHECK)):
            contract = {"goal": f"任务{name}", "acceptance": [
                {"id": "t", "kind": "program", "description": "检查", "command": command}]}
            found = await human("PUT", f"/v1/tasks/{id}/contract", json={"contract": contract})
            versions[str(id)] = found["contract_version"]
        await human("POST", f"/v1/projects/{root}/approve", json={"tasks": versions})
        out = await w.ens("status", f"T{c}")
        assert f"前置任务：T{a}（a，" in out and f"等任务 {a}、{b} 验收通过" in out, out

        async def done():
            found = await human("GET", f"/v1/tasks/{c}")
            assert found["state"] != "failed", found["events"]
            return found if found["state"] == "done" else None

        third = await w.until(done, 150)
        first, second = [await human("GET", f"/v1/tasks/{id}") for id in (a, b)]
        # a、b 并行；c 在两个都完成后才开始
        assert max(t["runs"][0]["started_at"] for t in (first, second)) \
            < min(t["runs"][0]["ended_at"] for t in (first, second))
        finished = max(e["at"] for t in (first, second) for e in t["events"] if e["to_state"] == "done")
        assert third["runs"][0]["started_at"] >= finished and third["attempts_used"] == 1
        assert any("TAMPERED" in text for _, error, text in w.model.results() if not error)  # 副本确实改了
        assert any("前置任务" in json.dumps(r["body"]["system"], ensure_ascii=False)
                   for r in w.model.requests if r["who"] == "lead")
        data = (w.home / "artifacts" / f"run-{third['runs'][-1]['id']}" / "001.tar").read_bytes()
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            names_ = [n.removeprefix("./") for n in tar.getnames()]
        assert "out.txt" in names_ and not [n for n in names_ if n.startswith("inputs")], names_
        await human("POST", f"/v1/tasks/{root}/cancel", json={})

        async def released():
            return not w.harnesses()
        await w.until(released, 60)
