"""把沙箱里打出来的 tar 重建成干净的归档。只在内存中处理，绝不解包到磁盘。"""

import io
import tarfile

from .provider import Archive, ResourceExceeded, SandboxError


MAX_MEMBERS = 100_000
MAX_NAME = 4096  # 成员名和链接目标的长度上限
MAX_STEPS = 1_000_000  # 解析全部链接的总步数


def _parts(name: str) -> tuple[str, ...] | None:
    """成员名拆成各级；绝对路径、含 .. 或过长返回 None。"""
    if len(name) > MAX_NAME or name.startswith("/") or ".." in name.split("/"):
        return None
    return tuple(p for p in name.split("/") if p not in ("", "."))


def _stays_inside(where: tuple[str, ...], links: dict[tuple[str, ...], str], budget: list[int]) -> bool:
    """按归档内的链接逐级解析，任何时候越过根目录都算越界。"""
    pending = [where[-1]]  # 倒序存放，末尾是下一级
    current = list(where[:-1])
    for _ in range(4096):
        if not pending:
            return True
        budget[0] -= 1
        if budget[0] < 0:
            raise SandboxError("归档里的链接过于复杂")
        part = pending.pop()
        if part in ("", "."):
            continue
        if part == "..":
            if not current:
                return False
            current.pop()
            continue
        target = links.get((*current, part))
        if target is None:
            current.append(part)
        elif target.startswith("/") or len(target) > MAX_NAME:
            return False
        else:
            pending.extend(reversed(target.split("/")))
    return False  # 链接成环或过长


def clean_archive(data: bytes, max_bytes: int) -> Archive:
    try:
        return _clean(data, max_bytes)
    except SandboxError:
        raise
    except Exception as e:  # tarfile 对畸形输入抛的异常种类很多
        raise SandboxError("归档格式错误") from e


def _layout(members: list[tarfile.TarInfo]):
    """按成员顺序排出目录结构，返回 [(成员, 各级名字)] 和跳过的名字。

    重名、父级不是目录、先当过目录后又改成别的，只会出现在伪造的归档里。
    """
    accepted: list[tuple[tarfile.TarInfo, tuple[str, ...]]] = []
    skipped: list[str] = []
    dirs: set[tuple[str, ...]] = set()  # 已占用且是目录
    used: set[tuple[str, ...]] = set()  # 已占用但不是目录
    declared: set[tuple[str, ...]] = set()
    for m in members:
        where = _parts(m.name)
        if where == ():
            if not m.isdir():
                skipped.append(m.name)
            continue
        if where is None or len(where) > 256:
            skipped.append(m.name)
            continue
        parents = [where[:i] for i in range(1, len(where))]
        if where in declared or where in used or (where in dirs and not m.isdir()) \
                or any(p in used for p in parents):
            skipped.append(m.name)
            continue
        dirs.update(parents)
        declared.add(where)
        (dirs if m.isdir() else used).add(where)
        accepted.append((m, where))
    return accepted, skipped


def _clean(data: bytes, max_bytes: int) -> Archive:
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as source:
        members = []
        for member in source:
            members.append(member)
            if len(members) > MAX_MEMBERS:
                raise ResourceExceeded("取出的文件数超过限制")
        end = data[source.offset:]
        if len(end) < 512 or end.count(0) != len(end):
            raise SandboxError("归档格式错误")
        accepted, skipped = _layout(members)
        is_dir = any(m.isdir() and _parts(m.name) == () for m in members)  # 打包目录时才有 "./"
        links = {where: m.linkname for m, where in accepted if m.issym()}
        budget = [MAX_STEPS]
        files: set[tuple[str, ...]] = set()
        total = 0
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode="w:", format=tarfile.PAX_FORMAT) as target:
            for m, where in accepted:
                info = tarfile.TarInfo("/".join(where))
                info.mode, info.mtime = m.mode & 0o777, max(0, int(m.mtime))
                body = None
                if m.isdir():
                    info.type = tarfile.DIRTYPE
                elif m.isreg() and m.sparse is None:
                    total += m.size
                    if total > max_bytes:
                        raise ResourceExceeded("取出的内容超过大小限制")
                    info.size = m.size
                    body = source.extractfile(m)
                    files.add(where)
                elif m.issym() and _stays_inside(where, links, budget):
                    info.type, info.linkname = tarfile.SYMTYPE, m.linkname
                elif m.islnk() and _parts(m.linkname) in files:
                    info.type, info.linkname = tarfile.LNKTYPE, "/".join(_parts(m.linkname))
                else:
                    skipped.append(m.name)
                    continue
                target.addfile(info, body)
    return Archive(out.getvalue(), skipped, is_dir)
