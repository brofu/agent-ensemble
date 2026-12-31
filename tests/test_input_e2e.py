"""带入已有项目的全程：真服务、真容器，只有上游模型是假的。"""

import shutil

import pytest

from agent_ensemble import project
from litellm_stack import llm  # noqa: F401  fixture
from test_e2e import scenario
from test_harness_container import images, names  # noqa: F401  fixture
from test_input import git, snapshot, write

pytestmark = pytest.mark.docker

# 改一个、加一个、删一个，顺带造出安装目录和缓存
WORK = ("bash", {"command": "cat calc.py ignored.log; ls -A; sed -i 's/a - b/a + b/' calc.py && "
                            "printf 'def twice(x):\\n    return 2 * x\\n' > twice.py && rm gone.txt && "
                            "mkdir -p node_modules/m && echo x > node_modules/m/i.js && "
                            "python -m pytest -q test_old.py"})
SUBMIT = ("submit", {"summary": "改好了", "artifacts": ["/workspace/twice.py"]})  # 写什么都交付整个目录
CONTRACT = {"goal": "修好 add，加 twice", "acceptance": [
    {"id": "old", "kind": "program", "description": "原有测试", "regression": True,
     "command": "python -m pytest --noconftest -q test_old.py"},
    {"id": "new", "kind": "program", "description": "新增的部分",
     "command": "python -m pytest --noconftest -q test_new.py && test ! -e gone.txt && test ! -e node_modules"}],
    "check_files": {"test_new.py": "from calc import add\nfrom twice import twice\n\n"
                                   "def test_new():\n    assert add(2, 3) == 5 and twice(2) == 4\n"}}


@scenario
async def test_change_an_existing_project(w):
    source = w.home.parent / f"{w.home.name}-project"
    write(source, {".gitignore": "ignored.log\n", "calc.py": "def add(a, b):\n    return 0\n",
                   "gone.txt": "删掉我\n", "AGENTS.md": "只改需要改的\n",
                   "test_old.py": "from calc import add\n\ndef test_old():\n    assert add(0, 0) == 0\n"})
    git(source, "init", "-q")
    git(source, "add", "-A")
    git(source, "commit", "-qm", "init")
    write(source, {"calc.py": "def add(a, b):\n    return a - b  # 还没提交\n", "ignored.log": "IGNORED-CONTENT\n"})
    before = snapshot(source)
    try:
        w.model.steps["lead"], w.model.requests = [WORK, SUBMIT], []
        out = await w.ens("new", "修好 add，加 twice", "--budget", "1", "--input", str(source))
        assert "带入 5 个文件" in out and "含未提交的改动" in out, out
        await w.ens("contract", "T1", "--set", "-", stdin=__import__("json").dumps(CONTRACT))
        await w.ens("approve", "T1", "--yes")
        out = await w.shows("T1", "完成", 90)
        assert "[old] 通过" in out and "[new] 通过" in out and "尝试 1/3" in out, out
        # 沙箱里看到的是未提交的版本，没有被忽略的文件
        seen = w.model.results()[0][2]
        assert "还没提交" in seen and "AGENTS.md" in seen and "IGNORED-CONTENT" not in seen, seen
        assert "已有项目" in w.lead_system(0)

        stored = (w.home / "artifacts/run-1/001.tar").read_bytes()
        delivered, _ = project.entries(stored)
        assert sorted(delivered) == [".gitignore", "AGENTS.md", "calc.py", "test_old.py", "twice.py"], delivered
        patch = w.home / "t1.patch"
        out = await w.ens("diff", "T1", "--output", str(patch))
        assert "修改  calc.py" in out and "新增  twice.py" in out and "删除  gone.txt" in out, out
        assert snapshot(source) == before

        copy = w.home.parent / f"{w.home.name}-copy"
        shutil.copytree(source, copy)
        git(copy, "apply", str(patch))
        applied, _ = project.entries(project.pack(str(copy))[0])
        assert applied == delivered
        assert (copy / "ignored.log").exists()
        shutil.rmtree(copy)
        assert snapshot(source) == before
    finally:
        shutil.rmtree(source)
