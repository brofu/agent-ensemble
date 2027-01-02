"""冻结检查环境、默认断网、批准前重复试跑：真实的内核应用配假的沙箱服务。真沙箱见 test_acceptance.py。"""

import sqlite3

import pytest

from agent_ensemble import cli
from agent_ensemble.kernel import store as storing
from agent_ensemble.kernel import verifier
from agent_ensemble.kernel.contract import InvalidContract, check_shape
from agent_ensemble.kernel.kernel import Kernel
from agent_ensemble.kernel.profiles import PROFILES
from agent_ensemble.kernel.states import State
from test_dispatcher import idle_script, no_internal_errors, run  # noqa: F401
from test_input import attach, regression
from test_verifier import checked, contract, program

OLD, NEW = "sha256:coding-1", "sha256:coding-2"
PACKAGES = list(PROFILES["coding"].egress)
RESOURCES = {"cpus": 2, "memory_mb": 2048, "disk_mb": 2048, "pids": 512}
WARNING = "检查时会联网，结果可能随时间变化"


def frozen(image=OLD, egress=()):
    return {"image": image, "image_name": "ens-coding:dev", "egress": list(egress), "resources": RESOURCES,
            "timeout": verifier.COMMAND_TIMEOUT}


def boxes(w, kind):
    """kind 是 probe、run（执行）或验收用的 Run 编号。"""
    mark = f"-{kind}-" if kind != "run" else "run-"
    return [b for b in w.sb.bodies if (b["run_id"].startswith(mark) if kind == "run" else mark in b["run_id"])]


def environment(body):
    return body["image"], body["egress"], body["resources"]


async def approve(w, c):
    task, version = w.draft(c)
    status, body = await w.post(f"/v1/tasks/{task}/approve", {"version": version})
    return task, status, body


@pytest.mark.parametrize("network,egress", [(False, []), (True, PACKAGES)])
def test_the_probed_environment_is_frozen_and_used(tmp_path, network, egress):
    async def main():
        async with checked(tmp_path) as w:
            w.sb.script = idle_script
            c = contract(program("needs-artifact"))
            if network:
                c["check_network"] = True
            task, status, body = await approve(w, c)
            assert status == 200, body
            env = frozen(egress=egress)
            assert w.task(task)["check_env"] == env == body["check_env"]
            (moved,) = [e for e in w.task(task)["events"] if e["to_state"] == State.READY]
            assert moved["data"]["check_env"] == env
            probes = boxes(w, "probe")
            assert len(probes) == 2 and probes[0]["run_id"] != probes[1]["run_id"]
            assert all(environment(b) == (OLD, egress, RESOURCES) for b in probes)

            # 重新构建、模板改了：之后执行和验收仍用冻结的那一份
            w.sb.images["ens-coding:dev"] = NEW
            await w.until(lambda: w.sb.packets)
            (box,) = boxes(w, "run")
            assert environment(box) == (OLD, PACKAGES, RESOURCES)  # 干活的沙箱网络仍按模板
            w.kernel.submit(1, {})
            await w.until(lambda: boxes(w, 1))
            (check,) = boxes(w, 1)
            assert environment(check) == (OLD, egress, RESOURCES)
            await w.until(lambda: w.sb.commands[-1][2] == env["timeout"])  # 先有一条清位置的命令
            out = (await w.ens("status", f"T{task}"))[1]
            assert (WARNING in out) is network

    run(main())


def test_frozen_timeout_and_resources_are_used(tmp_path, monkeypatch):
    async def main():
        async with checked(tmp_path) as w:
            w.sb.script = idle_script
            monkeypatch.setattr(verifier, "COMMAND_TIMEOUT", 45)
            task, status, body = await approve(w, contract(program("needs-artifact")))
            assert status == 200, body
            monkeypatch.setattr(verifier, "COMMAND_TIMEOUT", 600)
            await w.until(lambda: w.sb.packets)
            w.kernel.submit(1, {})
            await w.until(lambda: boxes(w, 1) and len(w.sb.commands) == 3)
            assert [t for *_, t in w.sb.commands] == [45, 45, 45]  # 试跑也不超过冻结的超时

    run(main())


def test_inconsistent_checks_are_not_approved(tmp_path):
    async def main():
        async with checked(tmp_path) as w:
            w.sb.behave["flaky"] = ["pass", "fail"]
            task, status, body = await approve(w, contract(program("flaky", "f"), program("fail", "ok")))
            error = body["error"]
            assert status == 409 and "两次试跑结果不一致" in error and "[f] 检查 f" in error, body
            assert "退出码 0" in error and "退出码 1" in error and "out-flaky" in error and "THE-END" in error
            assert all(word in error for word in ("随机", "时间", "网络", "并发"))
            assert "[ok]" not in error
            t = w.task(task)
            assert t["state"] == State.PROPOSED and t["check_env"] is None

    run(main())


def test_a_regression_item_must_pass_both_times(tmp_path):
    async def main():
        async with checked(tmp_path) as w:
            task, _ = w.draft(contract(program("x")))
            attach(w.kernel, task, {"orig": "1"})
            w.sb.behave["old"] = ["pass", "fail"]
            version = w.kernel.set_contract(task, contract(program("fail"), regression("old")))
            status, body = await w.post(f"/v1/tasks/{task}/approve", {"version": version})
            assert status == 409 and "不一致" in body["error"] and "[r]" in body["error"], body
            assert w.task(task)["state"] == State.PROPOSED and w.task(task)["check_env"] is None

            w.sb.behave["old"] = ["fail"]
            status, body = await w.post(f"/v1/tasks/{task}/approve", {"version": version})
            assert status == 409 and "回归项在原项目上就没通过" in body["error"], body

    run(main())


def test_a_broken_sandbox_is_not_an_inconsistency(tmp_path):
    async def main():
        async with checked(tmp_path) as w:
            w.sb.script = idle_script
            w.sb.behave["boom"] = ["break", "fail"]
            task, status, body = await approve(w, contract(program("boom")))
            assert status == 200, body
            assert len(w.sb.commands) == 3  # 坏掉的那次重试了

    run(main())


def test_missing_image_is_a_platform_fault(tmp_path):
    async def main():
        async with checked(tmp_path) as w:
            w.sb.script = idle_script
            w.sb.behave["later"] = ["fail", "fail", "pass"]  # 试跑两次不过，验收时过
            task, status, body = await approve(w, contract(program("later")))
            assert status == 200, body
            await w.until(lambda: w.sb.packets)
            w.sb.gone.add(OLD)
            w.kernel.submit(1, {})
            await w.until(lambda: "不在了" in w.verifier.waiting_for(task))
            why = w.verifier.waiting_for(task)
            assert OLD in why and "ens-coding:dev" in why and "恢复" in why and "取消" in why
            t = w.task(task)
            assert t["state"] == State.ACCEPTING and not any("results" in e["data"] for e in t["events"])
            w.sb.gone.clear()  # 恢复镜像后自动重试
            await w.state(task, State.DONE)
            await w.until(w.clean)

    run(main())


def test_run_without_the_image_says_why_and_reopen_locks_again(tmp_path):
    async def main():
        async with checked(tmp_path) as w:
            task, version = w.draft(contract(program("needs-artifact")))
            w.kernel.approve(task, version, check_env=frozen())
            w.sb.gone.add(OLD)
            w.d.wake.set()
            await w.state(task, State.FAILED)
            detail = w.task(task)["events"][-1]["data"]["detail"]
            assert "冻结的镜像" in detail and OLD in detail and "重开" in detail, detail

            # 不换契约：环境不动
            w.sb.images["ens-coding:dev"] = NEW
            w.sb.script = idle_script
            status, body = await w.post(f"/v1/tasks/{task}/reopen", {})
            assert status == 200 and w.task(task)["check_env"] == frozen(), body
            await w.state(task, State.FAILED)

            # 带契约重开：重新锁定现在的镜像，并用它试跑
            probed = len(boxes(w, "probe"))
            c = {**contract(program("needs-artifact")), "check_network": True}
            status, body = await w.post(f"/v1/tasks/{task}/reopen", {"contract": c})
            assert status == 200, body
            assert w.task(task)["check_env"] == frozen(NEW, PACKAGES)
            new = boxes(w, "probe")[probed:]
            assert len(new) == 2 and all(environment(b) == (NEW, PACKAGES, RESOURCES) for b in new)
            (moved,) = [e for e in w.task(task)["events"] if "check_env" in e["data"] and e["from_state"] == "failed"
                        and e["data"]["check_env"]]
            assert moved["data"]["check_env"] == frozen(NEW, PACKAGES)
            await w.until(lambda: w.sb.packets)
            assert boxes(w, "run")[-1]["image"] == NEW

    run(main())


def test_missing_template_image_is_reported_on_approval(tmp_path):
    async def main():
        async with checked(tmp_path) as w:
            del w.sb.images["ens-coding:dev"]
            task, status, body = await approve(w, contract(program("needs-artifact")))
            assert status == 409 and "没有镜像 ens-coding:dev" in body["error"] and "build.sh" in body["error"], body
            assert w.task(task)["state"] == State.PROPOSED and not w.sb.commands

    run(main())


def test_check_network_must_be_a_boolean():
    for bad in ("false", 0, None):
        with pytest.raises(InvalidContract, match="check_network"):
            check_shape({"goal": "g", "check_network": bad})
    check_shape({"goal": "g", "check_network": True})
    assert WARNING in "\n".join(cli.contract_lines({"goal": "g", "check_network": True}))
    assert WARNING not in "\n".join(cli.contract_lines({"goal": "g", "check_network": False}))


# ---- 升级 ----


def make_previous(path, version):
    """一个任务批准后在执行中，库退回到旧版本。版本 4 到 6 在表结构上的其余差别见 test_board。"""
    k = Kernel(path)
    task = k.create_project("g", 1_000_000)
    k.approve(task, k.set_contract(task, contract(program("needs-artifact"))))
    k.start_run(task)
    k.store.close()
    db = sqlite3.connect(path)
    db.executescript("ALTER TABLE tasks DROP COLUMN check_env;"
                     + ("DROP TABLE inputs;" if version == 4 else "") + f"PRAGMA user_version = {version};")
    db.close()
    return task


@pytest.mark.parametrize("version", [4, 5, 6, 7])
def test_old_tasks_can_still_be_accepted(tmp_path, version):
    task = make_previous(tmp_path / "kernel.db", version)

    async def main():
        async with checked(tmp_path) as w:  # 启动时升级，没结束的 Run 结束后重做
            assert w.kernel.store.db.execute("PRAGMA user_version").fetchone()[0] == 9
            assert w.task(task)["check_env"] is None
            await w.state(task, State.DONE)
            await w.until(w.clean)
            (check,) = [b for b in w.sb.bodies if b["run_id"].startswith("check-")]
            assert environment(check) == ("ens-coding:dev", PACKAGES, RESOURCES)  # 照旧按模板
            assert "pin" not in w.sb.seen

    run(main())


@pytest.mark.parametrize("version", [4, 7])
def test_failed_upgrade_to_check_env_changes_nothing(tmp_path, monkeypatch, version):
    path = tmp_path / "kernel.db"
    make_previous(path, version)

    def dump():
        db = sqlite3.connect(path)
        try:
            return db.execute("PRAGMA user_version").fetchone()[0], list(db.iterdump())
        finally:
            db.close()

    before = dump()
    monkeypatch.setattr(storing, "SCHEMA", storing.SCHEMA + "SELECT * FROM no_such_table;")
    with pytest.raises(sqlite3.OperationalError):
        Kernel(path)
    assert dump() == before and before[0] == version
