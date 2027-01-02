"""任务带入已有项目：打包、过滤、比较、内核记录，以及内核加假沙箱的一条全程。"""

import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import tarfile

import pytest

from agent_ensemble import project
from agent_ensemble.kernel import contract as contracts
from agent_ensemble.kernel.kernel import Conflict, Kernel
from agent_ensemble.kernel.states import State
from test_dispatcher import idle_script, no_internal_errors, run  # noqa: F401
from test_draft import drafting, reply
from test_verifier import HUMAN_ITEM, checked, contract, program


def git(repo, *args):
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                          check=True, capture_output=True, env=env).stdout


def write(root, files):
    for name, body in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body.encode() if isinstance(body, str) else body)


def snapshot(root):
    """目录里每一项的类型、内容和权限，用来确认一个字节都没变。"""
    found = {}
    for path in sorted(root.rglob("*")):
        st = path.lstat()
        body = os.readlink(path) if path.is_symlink() else path.read_bytes() if path.is_file() else None
        found[str(path.relative_to(root))] = (st.st_mode, body, st.st_mtime_ns)
    return found


def tar_of(files, links=(), extra=()):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for name, body in files.items():
            info = tarfile.TarInfo(name)
            body = body.encode() if isinstance(body, str) else body
            info.size, info.mode = len(body), 0o644
            tar.addfile(info, io.BytesIO(body))
        for name, target in dict(links).items():
            info = tarfile.TarInfo(name)
            info.type, info.linkname = tarfile.SYMTYPE, target
            tar.addfile(info)
        for info in extra:
            tar.addfile(info)
    return out.getvalue()


def names(data):
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        return sorted(m.name for m in tar)


# ---- 打包 ----


def test_pack_git_repository(tmp_path):
    repo = tmp_path / "repo"
    write(repo, {".gitignore": "ignored.log\nbuild/\n", "a.py": "old\n", "gone.py": "x\n", "sub/b.py": "b\n",
                 "forced.log": "tracked though ignored\n", ".env.example": "KEY=\n"})
    git(repo, "init", "-q")
    git(repo, "add", "-A")
    git(repo, "add", "-f", "forced.log")
    git(repo, "commit", "-qm", "x")
    write(repo, {"a.py": "new\n", "untracked.py": "u\n", "ignored.log": "no", "build/out": "no", ".env": "S=1",
                 "deploy.pem": "k", "sub/id_rsa": "k"})
    (repo / "gone.py").unlink()
    (repo / "link").symlink_to("sub/b.py")
    os.mkfifo(repo / "pipe")
    before = snapshot(repo)
    data, info = project.pack(str(repo))
    assert snapshot(repo) == before
    assert names(data) == [".env.example", ".gitignore", "a.py", "forced.log", "link", "sub/b.py", "untracked.py"]
    assert info["dirty"] and sorted(info["secrets"]) == [".env", "deploy.pem", "sub/id_rsa"]
    assert project.entries(data)[0]["a.py"] == ("100644", b"new\n")
    assert project.check(data)[1] == 7
    # 子目录单独带入时只有它自己的文件
    assert names(project.pack(str(repo / "sub"))[0]) == ["b.py"]
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "y")
    assert project.pack(str(repo / "sub"))[1]["dirty"] is False


def test_pack_plain_directory_and_refusals(tmp_path, monkeypatch):
    root = tmp_path / "dir"
    write(root, {"a.txt": "a", "node_modules/m.js": "m", "sub/.git/config": "x", "home/token": "t"})
    (root / "run.sh").write_text("#!/bin/sh\n")
    (root / "run.sh").chmod(0o755)
    data, info = project.pack(str(root), exclude=root / "home")  # ENS_HOME 在里面时不带
    assert names(data) == ["a.txt", "node_modules/m.js", "run.sh"] and info["dirty"] is None
    assert project.entries(data)[0]["run.sh"][0] == "100755"

    (tmp_path / "outside").write_text("secret")
    (root / "abs").symlink_to(tmp_path / "outside")
    (root / "rel").symlink_to("../outside")
    (root / "chain").symlink_to("rel")
    with pytest.raises(ValueError, match="指向目录之外") as error:
        project.pack(str(root))
    assert all(n in str(error.value) for n in ("abs", "rel", "chain"))
    for name in ("abs", "rel", "chain"):
        (root / name).unlink()

    monkeypatch.setattr(project, "MAX_BYTES", 5)
    with pytest.raises(ValueError, match="超过上限"):
        project.pack(str(root))
    monkeypatch.setattr(project, "MAX_BYTES", 1 << 20)
    monkeypatch.setattr(project, "MAX_FILES", 2)
    with pytest.raises(ValueError, match="超过上限"):
        project.pack(str(root))
    with pytest.raises(ValueError, match="不是目录"):
        project.pack(str(root / "a.txt"))


def test_pack_does_not_follow_a_replaced_parent(tmp_path):
    """已跟踪文件的上级目录被换成指向外面的链接，不能把外面的内容带上。"""
    repo, outside = tmp_path / "repo", tmp_path / "outside"
    write(repo, {"d/f": "inside", "a": "a"})
    write(outside, {"f": "OUTSIDE"})
    git(repo, "init", "-q")
    git(repo, "add", "-A")
    shutil.rmtree(repo / "d")
    (repo / "d").symlink_to(outside)
    with pytest.raises(ValueError, match="指向目录之外"):
        project.pack(str(repo))


def test_broken_git_is_not_treated_as_plain_directory(tmp_path):
    write(tmp_path / "repo", {".git/HEAD": "nonsense", "a": "a"})
    with pytest.raises(ValueError, match="git"):
        project.pack(str(tmp_path / "repo"))


@pytest.mark.parametrize("data", [
    tar_of({"a": "a", ".git/hooks/x": "x"}),
    tar_of({"a": "a"}, {"l": "../x"}),
    tar_of({"a": "a"}, {"l": "/etc/passwd"}),
    tar_of({"../a": "a"}),
    tar_of({}, extra=[type("Fifo", (tarfile.TarInfo,), {})("p")]) + b"junk",
    b"not a tar",
])
def test_kernel_refuses_bad_archives(data):
    with pytest.raises(ValueError):
        project.check(data)


# ---- 过滤和比较 ----


def test_strip_delivery(tmp_path):
    original = tar_of({"a.py": "a", "vendored/node_modules/keep.js": "k"})
    delivered = tar_of({
        "a.py": "a2", "vendored/node_modules/keep.js": "k2", "node_modules/x.js": "x", "web/node_modules/y": "y",
        ".git/config": "c", "sub/.GIT/config": "c", ".home/.cache/pip": "p", "docs/.home": "kept",
        "__pycache__/a.pyc": "p", "stray.pyc": "p", "dist/out.js": "d"})
    hard = tarfile.TarInfo("copy")
    hard.type, hard.linkname = tarfile.LNKTYPE, "node_modules/x.js"
    path = tmp_path / "001.tar"
    path.write_bytes(tar_of({"a.py": "a", "node_modules/x.js": "x"}, extra=[hard]))
    project.strip(path, original)
    assert project.entries(path.read_bytes())[0] == {"a.py": ("100644", b"a"), "copy": ("100644", b"x")}
    path.write_bytes(delivered)
    project.strip(path, original)
    assert names(path.read_bytes()) == ["a.py", "dist/out.js", "docs/.home", "vendored/node_modules/keep.js"]


def test_diff_patch_applies(tmp_path, monkeypatch):
    base = tmp_path / "base"
    write(base, {"a.txt": "one\ntwo\n", "gone.txt": "bye\n", "bin": b"\0\1\2" * 100, "no-eol": "x",
                 "with space/中 文\".txt": "旧\n", "crlf": "a\r\nb\r\n", "mode.sh": "#!/bin/sh\n",
                 "becomes-link": "text\n", ".gitattributes": "*.txt filter=evil diff=evil\n"})
    # 使用者的全局配置和项目里的属性都不能让比较时执行命令
    marker = tmp_path / "ran"
    (tmp_path / "gitconfig").write_text(f'[filter "evil"]\n\tclean = touch {marker}\n'
                                        f'[diff "evil"]\n\ttextconv = touch {marker}\n'
                                        f"[diff]\n\texternal = touch {marker}\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    old = project.pack(str(base))[0]

    changed = tmp_path / "changed"
    shutil.copytree(base, changed)
    write(changed, {"a.txt": "one\n2\x1b[31m\n", "new/added.txt": "hi\n", "bin": b"\0\3" * 200, "no-eol": "y",
                    "with space/中 文\".txt": "新\n", "crlf": "a\r\nc\r\n", "newbin": b"\0new"})
    (changed / "gone.txt").unlink()
    (changed / "mode.sh").chmod(0o755)
    (changed / "becomes-link").unlink()
    (changed / "becomes-link").symlink_to("a.txt")
    new = project.pack(str(changed))[0]

    changes, text, patch = project.diff(project.entries(old)[0], project.entries(new)[0])
    kinds = {path: (kind, binary) for kind, path, binary in changes}
    assert kinds == {"a.txt": ("M", False), "gone.txt": ("D", False), "bin": ("M", True), "no-eol": ("M", False),
                     "with space/中 文\".txt": ("M", False), "crlf": ("M", False), "mode.sh": ("M", False),
                     "becomes-link": ("T", False), "new/added.txt": ("A", False), "newbin": ("A", True)}
    assert b"\x1b[31m" in patch and b"GIT binary patch" in patch and b"GIT binary patch" not in text
    assert not marker.exists()

    target = tmp_path / "target"
    shutil.copytree(base, target)
    (tmp_path / "p.patch").write_bytes(patch)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    git(target, "init", "-q")
    git(target, "apply", str(tmp_path / "p.patch"))
    shutil.rmtree(target / ".git")
    assert project.entries(project.pack(str(target))[0]) == project.entries(new)


def test_entries_drop_unsafe_links():
    data = tar_of({"a": "a"}, {"out": "../a", "abs": "/a", "via": "out", "fine": "a"})
    found, skipped = project.entries(data)
    assert set(found) == {"a", "fine"} and sorted(skipped) == ["abs", "out", "via"]


def test_summary_is_limited(monkeypatch):
    monkeypatch.setattr(project, "TEXT_LIMIT", 20)
    monkeypatch.setattr(project, "LIST_LIMIT", 30)
    data = tar_of({"README.md": "r" * 50, "docs/guide.md": "g" * 15, "real.md": "rules", "bin.dat": b"\0"},
                  {"AGENTS.md": "real.md"})
    found = project.summary(data, ["docs/guide.md", "bin.dat"])
    assert found["文件内容"]["docs/guide.md"] == "g" * 15
    assert found["文件内容"]["AGENTS.md"] == "rules"  # 链接指向的内容
    assert found["文件内容"]["bin.dat"] == "（二进制文件，略）"
    assert found["文件内容"]["README.md"].startswith("\n（已截断，全文 50")
    assert found["文件列表"][-1] == "（已截断，共 5 个）"


# ---- 内核 ----


def regression(command, id="r"):
    return {**program(command, id), "regression": True}


def test_regression_rules():
    new, old = program("x"), regression("y")
    contracts.check_complete(contract(new, old), True)
    contracts.check_complete(contract({**new, "regression": False}))
    contracts.check_complete(contract(old, HUMAN_ITEM), True)
    for items, has_input, message in (((new, old), False, "带入已有项目"), ((old,), True, "不带 regression")):
        with pytest.raises(contracts.InvalidContract, match=message):
            contracts.check_complete(contract(*items), has_input)
    for bad in ({**new, "regression": "yes"}, {**HUMAN_ITEM, "regression": True}):
        with pytest.raises(contracts.InvalidContract):
            contracts.check_shape(contract(bad))


def attach(k, task, files, context=()):
    data, count, size, _ = project.check(tar_of(files))
    import hashlib
    sha = hashlib.sha256(data).hexdigest()
    k.inputs.mkdir(exist_ok=True)
    k.input_path(task, sha).write_bytes(data)
    k.set_input(task, sha, size, count, list(context))
    return sha


def test_input_is_frozen_on_approval(tmp_path):
    k = Kernel(tmp_path / "kernel.db")
    task = k.create_project("g", 1_000_000)
    assert k.input(task) is None and k.input_data(task) is None
    first = attach(k, task, {"a": "1"})
    k.set_contract(task, contract(program("x")))
    with pytest.raises(Conflict, match="换过了"):  # 试跑的是另一份
        k.approve(task, 2, "")
    sha = attach(k, task, {"a": "2"}, ["a"])
    assert k.task(task)["input"] == {"task_id": task, "sha256": sha, "size": 1, "files": 1, "context": ["a"]}
    with pytest.raises(Conflict):
        k.approve(task, 2, first)
    k.approve(task, 2, sha)
    with pytest.raises(Conflict, match="只有"):
        attach(k, task, {"a": "3"})
    assert k.input(task)["sha256"] == sha
    k.input_path(task, sha).write_bytes(b"tampered")
    with pytest.raises(Conflict, match="不一致"):
        k.input_data(task)


def test_version_4_database_is_upgraded(tmp_path):
    path = tmp_path / "kernel.db"
    k = Kernel(path)
    k.create_project("旧任务", 1_000_000)
    k.store.close()
    db = sqlite3.connect(path)
    db.executescript("DROP TABLE inputs; PRAGMA user_version = 4;")
    db.close()
    k = Kernel(path)
    assert k.task(1)["contract"]["goal"] == "旧任务" and k.task(1)["input"] is None
    assert k.store.db.execute("PRAGMA user_version").fetchone()[0] == 9


# ---- 内核加假沙箱 ----


def workspace_puts(w, box):
    return [sorted(files) for path, files in w.sb.puts.get(box, ()) if path == "/workspace"]


def test_from_new_to_diff(tmp_path):
    source = tmp_path / "src"
    write(source, {"main.py": "print(1)\n", "README.md": "说明\n", ".env": "SECRET=1"})

    async def main():
        async with checked(tmp_path / "home") as w:
            code, out = await w.ens("new", "加 a.txt", "--budget", "1", "--context", "x")
            assert code == 1 and "--input" in out
            code, out = await w.ens("new", "g", "--budget", "1", "--input", str(source), "--context", "nope")
            assert code == 1 and "nope" in out and not w.kernel.tasks()
            code, out = await w.ens("new", "加 a.txt", "--budget", "1", "--input", str(source),
                                    "--context", "./main.py")
            assert code == 0 and "带入 2 个文件" in out and ".env" in out and "会发给模型" in out, out
            assert "带入的项目：2 个文件" in out and w.kernel.input(1)["context"] == ["main.py"]

            # 回归项现在就不过、新增项现在就过，都不能批准
            for items, message in (((program("needs-artifact"), regression("fail")), "回归项在原项目上就没通过"),
                                   ((program("pass"),), "原项目上也能通过")):
                w.kernel.set_contract(1, contract(*items))
                code, out = await w.ens("approve", "T1", "--yes")
                assert code == 1 and message in out, out
            w.kernel.set_contract(1, contract(program("needs-artifact"), regression("pass"),
                                              files={"check.py": "c"}))
            w.sb.files = {"a.txt": b"hello", "main.py": b"print(2)\n", "node_modules/x": b"junk"}
            puts, bodies = len(w.sb.puts), len(w.sb.bodies)
            code, out = await w.ens("approve", "T1", "--yes")
            assert code == 0 and "（回归）" in out, out
            probed = sum("-probe-" in b["run_id"] for b in w.sb.bodies[bodies:])
            # 试跑：每项一个沙箱，原项目在先，检查文件在后
            seen = [workspace_puts(w, box) for box in list(w.sb.puts)[puts:]]
            assert probed == 4 and seen.count([["README.md", "main.py"], ["check.py"]]) >= 2, seen
            await w.until(lambda: w.task(1)["state"] == State.DONE)
            await w.until(w.clean)
            # 执行：harness 启动前放进原项目
            box = w.sb.packets[0]["sandbox"]["id"]
            assert workspace_puts(w, box) == [["README.md", "main.py"], ["check.py"]]  # 再放检查文件的副本
            assert w.sb.packets[0]["input"] is True and w.sb.packets[0]["checks"] == ["check.py"]
            # 固定交付整个工作目录（剧本提交的是 a.txt），去掉安装目录
            (artifact,) = w.task(1)["runs"][0]["delivery"]["artifacts"]
            assert artifact["path"] == "/workspace"
            stored = (tmp_path / "home/artifacts/run-1" / artifact["file"]).read_bytes()
            assert sorted(project.entries(stored)[0]) == ["a.txt", "main.py"]

            code, out = await w.ens("status", "T1")
            assert "验收 [r] 通过  （回归）" in out and "带入项目" in out and "ens diff T1" in out, out
            code, out = await w.ens("diff", "T1")
            assert code == 0 and "新增  a.txt" in out and "删除  README.md" in out and "修改  main.py" in out, out
            assert "+print(2)" in out
            code, out = await w.ens("diff", "T1", "--output", str(tmp_path / "t.patch"))
            assert code == 0 and "git apply" in out and "先看改动" in out, out
            copy = tmp_path / "copy"
            shutil.copytree(source, copy)
            git(copy, "init", "-q")
            git(copy, "apply", str(tmp_path / "t.patch"))
            assert (copy / "main.py").read_text() == "print(2)\n" and (copy / "a.txt").read_text() == "hello"
            assert not (copy / "README.md").exists()

    before = (write(source, {}), snapshot(source))[1]
    run(main())
    assert snapshot(source) == before


def test_retry_starts_from_the_original(tmp_path):
    async def main():
        async with checked(tmp_path) as w:
            w.sb.script = idle_script
            task = w.kernel.create_project("g", 1_000_000)
            attach(w.kernel, task, {"orig": "1"})
            w.kernel.approve(task, w.kernel.set_contract(task, contract(program("pass"))))
            w.d.wake.set()
            await w.until(lambda: len(w.sb.packets) == 1)
            w.sb.harnesses.clear()  # harness 不见了
            await w.until(lambda: len(w.sb.packets) == 2)
            first, second = (p["sandbox"]["id"] for p in w.sb.packets)
            assert first != second and workspace_puts(w, first) == workspace_puts(w, second) == [["orig"]]
            w.kernel.cancel(task)
            w.d.wake.set()
            await w.until(w.clean)

    run(main())


def test_draft_sees_the_project(tmp_path):
    async def main():
        async with drafting(tmp_path) as w:
            task = w.fresh()
            attach(w.kernel, task, {"AGENTS.md": "用 tabs", "a.py": "x = 1\n"}, ["a.py"])
            good = {"goal": "g", "acceptance": [program("test -f new"), regression("python a.py")]}
            w.proxy.replies = [reply(good)]
            status, body = await w.request(task)
            assert status == 200 and body["contract"]["acceptance"][1]["regression"] is True, body
            sent = w.proxy.asked[0]
            data = json.loads(sent["messages"][0]["content"])
            assert data["项目"] == {"文件列表": ["AGENTS.md", "a.py"],
                                  "文件内容": {"a.py": "x = 1\n", "AGENTS.md": "用 tabs"}}
            assert "regression" in sent["system"] and "还没做任何修改" in sent["system"]

            plain = w.fresh()  # 没带项目的任务看不到这些，用了 regression 要改
            w.proxy.replies = [reply(good), reply({"goal": "g", "acceptance": [program("test -f new")]})]
            assert (await w.request(plain))[0] == 200
            sent = w.proxy.asked[1]
            assert "项目" not in json.loads(sent["messages"][0]["content"]) and "regression" not in sent["system"]
            assert "带入已有项目" in json.dumps(w.proxy.asked[2]["messages"][-1], ensure_ascii=False)

    run(main())


# ---- 给执行者的检查文件副本 ----


def folder(name):
    info = tarfile.TarInfo(name)
    info.type = tarfile.DIRTYPE
    return info


def test_placeable_leaves_the_project_alone():
    original = tar_of({"have.txt": "x", "dir/f": "x", "file": "x", "old/a": "x"}, {"link": "dir"},
                      extra=[folder("empty")])
    paths = ["have.txt", "dir", "empty", "file/under", "link/under", "link", "old/new", "t/u/c.py", "top.py"]
    chosen, made = project.placeable(paths, original)
    assert chosen == ["old/new", "t/u/c.py", "top.py"] and made == {"t", "t/u"}
    assert project.placeable(["t/c.py"], None) == (["t/c.py"], {"t"})


def test_drop_unchanged_copies(tmp_path):
    copies = {"sub/t/same": b"1", "sub/t/changed": b"1", "sub/made/only": b"2", "sub/busy/c": b"3", "sub/hard": b"4"}
    hard = tarfile.TarInfo("hard-link")
    hard.type, hard.linkname = tarfile.LNKTYPE, "hard"
    path = tmp_path / "001.tar"
    path.write_bytes(tar_of({"t/same": "1", "t/changed": "9", "made/only": "2", "busy/c": "3", "busy/mine": "m",
                             "same": "1", "hard": "4"}, {"t/link": "changed"},
                            extra=[folder("t"), folder("made"), folder("busy"), folder("mine"), hard]))
    project.drop_copies(path, "sub", copies, {"sub/t", "sub/made", "sub/busy"})
    assert names(path.read_bytes()) == ["busy", "busy/mine", "hard-link", "mine", "same", "t", "t/changed", "t/link"]
    assert project.entries(path.read_bytes())[0]["hard-link"] == ("100644", b"4")  # 指向的副本去掉了


COPIES = {"tests/check.py": "assert True\n", "kept.sh": "echo 1\n", "have.txt": "check\n"}


async def submit_workspace(h):
    return 0 if (await h.submit(artifacts=["/workspace"]))[0] == 200 else 1


@pytest.mark.parametrize("has_input", [False, True])
def test_executor_gets_copies_and_delivery_drops_unchanged(tmp_path, has_input):
    async def main():
        async with checked(tmp_path) as w:
            w.sb.script = submit_workspace
            w.sb.files = {"a.txt": b"hello", "tests/check.py": b"assert True\n", "kept.sh": b"changed",
                          "have.txt": b"original"}
            task = w.kernel.create_project("g", 1_000_000)
            if has_input:
                attach(w.kernel, task, {"have.txt": "original"})
            w.kernel.approve(task, w.kernel.set_contract(task, contract(HUMAN_ITEM, files=COPIES)))
            w.d.wake.set()
            await w.state(task, State.ACCEPTING)
            await w.until(w.clean)
            (packet,) = w.sb.packets
            placed = [p for p in COPIES if not (has_input and p == "have.txt")]
            assert packet["checks"] == placed and packet["contract"]["check_files"] == COPIES
            path, files = w.sb.puts[packet["sandbox"]["id"]][-1]
            assert path == "/workspace" and files == {p: COPIES[p].encode() for p in placed}
            (item,) = w.task(task)["runs"][0]["delivery"]["artifacts"]
            stored = (tmp_path / "artifacts/run-1" / item["file"]).read_bytes()
            assert item["size"] == len(stored) and item["sha256"] == hashlib.sha256(stored).hexdigest()
            delivered = project.entries(stored)[0]
            assert sorted(delivered) == ["a.txt", "have.txt", "kept.sh"]
            assert delivered["kept.sh"][1] == b"changed"
            if has_input:  # 比较原项目看不到检查文件
                changes = project.diff(project.entries(w.kernel.input_data(task))[0], delivered)[0]
                assert [(kind, p) for kind, p, _ in changes] == [("A", "a.txt"), ("A", "kept.sh")]

    run(main())


def test_only_copies_is_an_empty_workspace(tmp_path):
    async def main():
        async with checked(tmp_path) as w:
            async def script(h):
                await h.call("POST", "/v1/run/fail", json={"reason": "budget_exhausted", "detail": "x"})
                return 0

            w.sb.script, w.sb.files = script, {"check.py": b"c"}
            task = w.new(contract(HUMAN_ITEM, files={"check.py": "c"}))
            await w.state(task, State.FAILED)
            await w.until(w.clean)
            assert w.sb.seen.count("get_files") == 1
            assert not (tmp_path / "artifacts/run-1-partial").exists()
            assert not [e for e in w.task(task)["events"] if e["kind"] == "partial"]

    run(main())


def test_failing_to_place_copies_is_a_platform_failure(tmp_path):
    async def main():
        async with checked(tmp_path) as w:
            w.sb.faults["put_files"] = ["fail"]
            task = w.new(contract(HUMAN_ITEM, files={"check.py": "c"}), max_attempts=1)
            await w.state(task, State.FAILED)
            await w.until(w.clean)
            (r,) = w.task(task)["runs"]
            assert r["reason"] == "crashed" and not w.sb.packets
            assert "放入检查文件" in json.dumps(w.task(task), ensure_ascii=False)

    run(main())
