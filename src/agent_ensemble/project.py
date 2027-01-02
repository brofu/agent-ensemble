"""任务带入的已有项目：打包、检查、过滤交付物、给起草用的摘要、和原样比较。

归档一律在内存里处理，不解包到磁盘。项目内容和交付物都不可信。
"""

from __future__ import annotations

import fnmatch
import io
import os
import posixpath
import stat
import subprocess
import tarfile
import tempfile
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path

from .sandbox.archive import MAX_STEPS, _parts, _stays_inside, clean_archive
from .sandbox.provider import SandboxError

MAX_BYTES = 100 << 20
MAX_FILES = 20_000
MAX_TAR = MAX_BYTES + MAX_FILES * 3072  # 加上归档头和补齐
MAX_CONTEXT = 100  # --context 的个数
LIST_LIMIT = 40_000  # 给起草模型的文件列表、文件内容各自的字符上限
TEXT_LIMIT = 100_000
NOTES = ("AGENTS.md", "CLAUDE.md", "README.md")
# 安装目录和缓存：交付时去掉，原项目里本来就有的除外
CACHES = {"node_modules", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
          ".tox", ".nox", ".gradle", ".next", ".cache"}
SECRETS = (".env", ".env.*", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore", "id_rsa*", "id_dsa*",
           "id_ecdsa*", "id_ed25519*", ".npmrc", ".netrc", ".pypirc", ".git-credentials", "credentials",
           "credentials.json")
NOT_SECRETS = ("*.example", "*.sample", "*.template", "*.pub")

Entries = dict[str, tuple[str, bytes]]  # 路径 -> (git 的文件模式, 内容或链接目标)


def secret_name(name: str) -> bool:
    name = name.lower()
    return any(fnmatch.fnmatchcase(name, p) for p in SECRETS) \
        and not any(fnmatch.fnmatchcase(name, p) for p in NOT_SECRETS)


def _inside(path: str, links: dict[tuple[str, ...], str]) -> bool:
    return _stays_inside(tuple(path.split("/")), links, [MAX_STEPS])


# ---- 打包（命令行） ----


def _git(root: str, *args: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
    # --no-optional-locks：连索引也不刷新，原目录一个字节都不写
    return subprocess.run(["git", "--no-optional-locks", "-C", root, *args], capture_output=True, env=env)


def _listing(root: str) -> tuple[list[str], bool | None]:
    """要带的相对路径，以及是否含未提交的改动（不是 git 仓库时为 None）。"""
    repo = any((p / ".git").exists() for p in (Path(root), *Path(root).parents))
    try:
        inside = _git(root, "rev-parse", "--is-inside-work-tree").stdout.strip() == b"true"
    except FileNotFoundError:
        inside = False
    if inside:
        listed = _git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
        status = _git(root, "status", "--porcelain", "-z", "--untracked-files=all", "--", ".")
        if listed.returncode or status.returncode:
            raise ValueError("git 列不出文件：" + (listed.stderr or status.stderr).decode("utf-8", "replace"))
        return sorted({os.fsdecode(p) for p in listed.stdout.split(b"\0") if p}), bool(status.stdout)
    if repo:  # 当成普通目录会把忽略的文件也带上
        raise ValueError("目录在 git 仓库里，但 git 用不了（没安装，或拒绝访问这个仓库）")

    def fail(error: OSError) -> None:
        raise error

    found: list[str] = []
    for folder, dirs, files in os.walk(root, onerror=fail):
        links = [d for d in dirs if os.path.islink(os.path.join(folder, d))]
        dirs[:] = [d for d in dirs if d != ".git" and d not in links]
        found += [os.path.relpath(os.path.join(folder, n), root) for n in files + links]
        if len(found) > MAX_FILES * 2:
            raise ValueError(f"文件数超过上限 {MAX_FILES}")
    return sorted(found), None


def pack(directory: str, exclude: Path | None = None) -> tuple[bytes, dict]:
    """把目录打成 tar。返回归档和给人看的情况。只读原目录。"""
    root = os.path.realpath(directory)
    if not os.path.isdir(root):
        raise ValueError(f"不是目录：{directory}")
    hidden = os.path.realpath(exclude) if exclude else None
    names, dirty = _listing(root)
    info: dict = {"dirty": dirty, "secrets": [], "special": [], "files": [], "size": 0}
    entries: list[tuple[str, os.stat_result, str]] = []  # (相对路径, 状态, 链接目标)
    for name in names:
        name = name.rstrip("/")
        path = os.path.join(root, name)
        parts = name.split("/")
        if ".git" in (p.lower() for p in parts) or hidden and (path + os.sep).startswith(hidden + os.sep):
            continue
        # 上级被换成了链接的话，内容其实在别处
        if os.path.realpath(os.path.dirname(path)) != os.path.dirname(path):
            info["special"].append(name)
            continue
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            continue  # 删了还没提交
        if not (stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode)):
            info["special"].append(name)  # 管道、设备、子模块和嵌套仓库的目录
            continue
        if secret_name(parts[-1]):
            info["secrets"].append(name)
            continue
        entries.append((name, st, os.readlink(path) if stat.S_ISLNK(st.st_mode) else ""))
    links = {tuple(n.split("/")): target for n, _, target in entries if target}
    if outside := [n for n, _, target in entries if target and not _inside(n, links)]:
        raise ValueError("这些符号链接指向目录之外，请先处理：" + "、".join(outside[:20]))
    total = sum(st.st_size for _, st, target in entries if not target)
    if len(entries) > MAX_FILES or total > MAX_BYTES:
        raise ValueError(f"超过上限：{len(entries)} 个文件、{total >> 20} MiB"
                         f"（最多 {MAX_FILES} 个、{MAX_BYTES >> 20} MiB）")
    if not entries:
        raise ValueError("没有可带入的文件（目录是空的，或全被忽略了）")
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for name, st, target in entries:
            member = tarfile.TarInfo(name)
            member.mtime = max(0, int(st.st_mtime))
            if target:
                member.type, member.linkname, member.mode = tarfile.SYMTYPE, target, 0o777
                tar.addfile(member)
            else:
                with open(os.open(os.path.join(root, name), os.O_RDONLY | os.O_NOFOLLOW), "rb") as f:
                    data = f.read(MAX_BYTES + 1)
                member.size, member.mode = len(data), 0o755 if st.st_mode & 0o111 else 0o644
                info["size"] += len(data)
                tar.addfile(member, io.BytesIO(data))
            info["files"].append(name)
    return out.getvalue(), info


# ---- 内核 ----


def check(data: bytes) -> tuple[bytes, int, int, set[str]]:
    """检查上传的归档。返回重建的归档、文件数、内容大小和文件路径。"""
    try:
        archive = clean_archive(data, MAX_BYTES)
    except SandboxError as e:
        raise ValueError(f"项目归档不合格：{e}") from None
    if archive.skipped:
        raise ValueError("项目归档里有不允许的内容（链接指到外面、特殊文件或重名）："
                         + "、".join(archive.skipped[:10]))
    with tarfile.open(fileobj=io.BytesIO(archive.data), mode="r:") as tar:
        members = [m for m in tar if not m.isdir()]
    if any(not (m.isreg() or m.issym()) or ".git" in m.name.lower().split("/") for m in members):
        raise ValueError("项目归档只能有普通文件和链接，且不能含 .git")
    if len(members) > MAX_FILES:
        raise ValueError(f"项目的文件数超过上限 {MAX_FILES}")
    return archive.data, len(members), sum(m.size for m in members), {m.name for m in members}


def _parents(path: str) -> list[str]:
    parts = path.split("/")
    return ["/".join(parts[:i]) for i in range(1, len(parts))]


def strip(path: Path, original: bytes) -> None:
    """从交付归档里去掉 .git、安装目录和缓存。原项目里本来就有的保留。"""
    with tarfile.open(fileobj=io.BytesIO(original), mode="r:") as tar:
        known = {""}
        for member in tar:
            known.update([*_parents(member.name), member.name])

    def keep(member: tarfile.TarInfo) -> bool:
        parts = _parts(member.name)
        if parts is None or ".git" in (p.lower() for p in parts):
            return False
        for i, part in enumerate(parts):
            cache = part in CACHES or (i == 0 and part == ".home") or part.endswith(".pyc")
            if cache and "/".join(parts[:i + 1]) not in known:
                return False
        return True

    _filter(path, keep)


def _filter(path: Path, keep: Callable[[tarfile.TarInfo], bool]) -> None:
    """按 keep 重写归档。"""
    out = path.with_suffix(".stripped")
    with tarfile.open(path, "r:") as source, tarfile.open(out, "w:", format=tarfile.PAX_FORMAT) as target:
        for member in source:
            if not keep(member):
                continue
            body = None
            if member.islnk() and not keep(source.getmember(member.linkname)):  # 指向的文件去掉了，内容写进这里
                real = source.getmember(member.linkname)
                body = source.extractfile(real)
                member.type, member.size, member.linkname = tarfile.REGTYPE, real.size, ""
                member.pax_headers = {}
            elif member.isreg():
                body = source.extractfile(member)
            target.addfile(member, body)
    out.replace(path)


# ---- 给执行者的检查文件副本 ----


def placeable(paths: Iterable[str], original: bytes | None) -> tuple[list[str], set[str]]:
    """哪些检查文件放进 /workspace 不会动到项目原有的东西；第二个返回值是会因此新建的目录。"""
    known: set[str] = set()
    files: set[str] = set()  # 不是目录的
    if original is not None:
        with tarfile.open(fileobj=io.BytesIO(original), mode="r:") as tar:
            for member in tar:
                known.update([*_parents(member.name), member.name])
                if not member.isdir():
                    files.add(member.name)
    chosen = [p for p in paths if p not in known and files.isdisjoint(_parents(p))]
    return chosen, {d for p in chosen for d in _parents(p)} - known


def drop_copies(path: Path, base: str, copies: dict[str, bytes], made: set[str]) -> None:
    """从目录产物里去掉没改过的检查文件副本，以及因放它们才有、现在空了的目录。

    base 是产物相对 /workspace 的目录。
    """
    dropped: set[str] = set()
    empty: set[str] = set()
    with tarfile.open(path, "r:") as tar:
        members = tar.getmembers()
        for m in members:
            expected = copies.get(posixpath.join(base, m.name))
            if expected is None or not (m.isreg() or m.islnk()):
                continue
            real = tar.getmember(m.linkname) if m.islnk() else m
            if real.size == len(expected) and tar.extractfile(real).read() == expected:
                dropped.add(m.name)
        used = {d for m in members if m.name not in dropped
                and not (m.isdir() and posixpath.join(base, m.name) in made) for d in _parents(m.name)}
        empty = {m.name for m in members
                 if m.isdir() and m.name not in used and posixpath.join(base, m.name) in made}
    if dropped or empty:
        _filter(path, lambda m: m.name not in dropped | empty)


def entries(data: bytes) -> tuple[Entries, list[str]]:
    """归档里的文件和链接。第二个返回值是因为不安全而略过的路径。"""
    found: Entries = {}
    skipped: list[str] = []
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as tar:
        for m in tar:
            if m.isdir():
                continue
            parts = _parts(m.name)
            name = "/".join(parts or ())
            if not parts or ".git" in (p.lower() for p in parts):
                skipped.append(m.name)
            elif m.isreg():
                found[name] = ("100755" if m.mode & 0o100 else "100644", tar.extractfile(m).read())
            elif m.islnk() and (target := "/".join(_parts(m.linkname) or ())) in found:
                found[name] = found[target]
            elif m.issym():
                found[name] = ("120000", os.fsencode(m.linkname))
            else:
                skipped.append(m.name)
    links = {tuple(n.split("/")): os.fsdecode(body) for n, (mode, body) in found.items() if mode == "120000"}
    for where in [w for w, target in links.items() if not _inside("/".join(w), links)]:
        skipped.append("/".join(where))
        del found["/".join(where)]
    return found, skipped


def _clip_lines(lines: list[str], limit: int) -> list[str]:
    total = 0
    for i, line in enumerate(lines):
        total += len(line) + 1
        if total > limit:
            return [*lines[:i], f"（已截断，共 {len(lines)} 个）"]
    return lines


def summary(data: bytes, context: Sequence[str]) -> dict:
    """给起草模型：文件列表和几个说明文件的内容。"""
    files, _ = entries(data)
    contents: dict[str, str] = {}
    left = TEXT_LIMIT
    for name in dict.fromkeys([*context, *NOTES]):  # 人指定的先放，免得被截掉
        path = name
        for _ in range(8):  # 说明文件常常是互相链接的
            if path not in files or files[path][0] != "120000":
                break
            path = posixpath.normpath(posixpath.join(posixpath.dirname(path), os.fsdecode(files[path][1])))
        if path not in files:
            continue
        body = files[path][1]
        if b"\0" in body:
            contents[name] = "（二进制文件，略）"
            continue
        text = body.decode("utf-8", "replace")
        if len(text) > left:
            text = text[:left] + f"\n（已截断，全文 {len(text)} 字符）"
        left = max(0, left - len(text))
        contents[name] = text
    names = [n.encode("utf-8", "replace").decode() for n in sorted(files)]
    return {"文件列表": _clip_lines(names, LIST_LIMIT), "文件内容": contents}


# ---- 比较 ----


def _quote(path: str) -> bytes:
    return b'"' + os.fsencode(path).replace(b"\\", b"\\\\").replace(b'"', b'\\"').replace(b"\n", b"\\n") + b'"'


def diff(old: Entries, new: Entries) -> tuple[list[tuple[str, str, bool]], bytes, bytes]:
    """返回 [(A/M/D/T, 路径, 是否二进制)]、给人看的差异、git apply 能用的补丁。

    在一个临时的空裸库里比较：不读任何现有的 git 配置和项目里的属性，不执行过滤器。
    """
    stream = io.BytesIO()
    for ref, files in (("old", old), ("new", new)):
        stream.write(f"commit refs/heads/{ref}\ncommitter ens <ens> 0 +0000\ndata 0\n".encode())
        for path, (mode, body) in sorted(files.items()):
            stream.write(f"M {mode} inline ".encode() + _quote(path) + f"\ndata {len(body)}\n".encode())
            stream.write(body + b"\n")
    with tempfile.TemporaryDirectory(prefix="ens-diff-") as tmp:
        env = {"PATH": os.environ.get("PATH", os.defpath), "HOME": tmp, "XDG_CONFIG_HOME": tmp,
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ATTR_NOSYSTEM": "1"}

        def git(*args: str, data: bytes | None = None) -> bytes:
            try:
                done = subprocess.run(["git", *args], cwd=tmp, env=env, input=data, capture_output=True)
            except FileNotFoundError:
                raise ValueError("需要安装 git") from None
            if done.returncode:
                raise ValueError("git 比较失败：" + done.stderr.decode("utf-8", "replace")[-500:])
            return done.stdout

        git("init", "-q", "--bare", "--template=", "repo")
        git("--git-dir=repo", "fast-import", "--quiet", data=stream.getvalue())

        def compare(*args: str) -> bytes:
            return git("--git-dir=repo", "diff-tree", "-r", "--no-renames", "--no-ext-diff", "--no-textconv",
                       *args, "refs/heads/old", "refs/heads/new")

        status = compare("--name-status", "-z").split(b"\0")[:-1]
        binary = {line.split(b"\t", 2)[2] for line in compare("--numstat", "-z").split(b"\0")
                  if line.startswith(b"-\t-\t")}
        changes = [(kind.decode(), os.fsdecode(path), path in binary)
                   for kind, path in zip(status[::2], status[1::2])]
        options = ("-p", "--src-prefix=a/", "--dst-prefix=b/")
        return changes, compare(*options), compare(*options, "--binary", "--full-index")
