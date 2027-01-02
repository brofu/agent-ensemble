"""交付产物的读取：按内核记录的清单读归档，先核对哈希。网页和前台接口共用。"""

import copy
import hashlib
import os
import posixpath
import stat
import tarfile
from pathlib import Path
from typing import Any

from ..sandbox.archive import MAX_STEPS, _layout, _parts, _stays_inside
from .kernel import NotFound
from .proxy import ServiceError

MAX_FILE = 100 << 20  # 单个文件在线读取的上限


class Artifacts:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.indexes: dict[tuple[Path, str], tuple[tuple, dict[str, tuple[int, int]]]] = {}  # 归档 -> (指纹, 文件位置)

    def _open(self, run_id: int, item: dict) -> tuple[Any, dict[str, tuple[int, int]]]:
        """打开一个产物归档并核对哈希，返回文件对象和其中普通文件的 {相对 /workspace 的路径: (偏移, 长度)}。

        item 里带 run 和 prefix 的是前置任务的产物（见 judge.py），路径前面加上 prefix。
        """
        prefix = item.get("prefix", "")
        path = self.root / f"run-{int(item.get('run', run_id))}" / posixpath.basename(item["file"])
        try:
            f = os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb")
        except OSError:
            raise NotFound("读不到产物文件") from None
        try:
            s = os.fstat(f.fileno())
            if not stat.S_ISREG(s.st_mode):
                raise NotFound("读不到产物文件")
            mark = (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns, item["sha256"])
            if (cached := self.indexes.get((path, prefix))) and cached[0] == mark:
                return f, cached[1]
            if hashlib.file_digest(f, "sha256").hexdigest() != item["sha256"]:
                raise NotFound("产物文件与交付记录不一致")
            base = posixpath.relpath(item["path"], "/workspace")
            if not item.get("dir"):
                base = posixpath.dirname(base)
            found: dict[str, tuple[int, int]] = {}
            f.seek(0)
            with tarfile.open(fileobj=f, mode="r:") as tar:
                for m in tar:
                    name = posixpath.normpath(posixpath.join(prefix, base, m.name))
                    if m.name.startswith("/") or ".." in m.name.split("/"):
                        continue
                    found.pop(name, None)  # 同名时以后面的为准
                    if m.isreg() and m.sparse is None and name.isprintable():
                        found[name] = (m.offset_data, m.size)
            self.indexes[path, prefix] = (mark, found)
            return f, found
        except tarfile.TarError:
            f.close()
            raise NotFound("产物归档损坏") from None
        except BaseException:
            f.close()
            raise

    def merge(self, sources: list[tuple[str, int, list[dict]]], out: Path, limit: int) -> str:
        """把各前置任务的产物合成一个 tar：inputs/<代号>/<相对 /workspace 的路径>。返回它的 sha256。

        链接只保留指在自己 inputs/<代号>/ 之内的。逐个成员流式复制，不整个读进内存。
        """
        opened: list = []
        try:
            with tarfile.open(out, "w:", format=tarfile.PAX_FORMAT) as target:
                total = 0
                for alias, run_id, artifacts in sources:
                    total = self._merge_one(target, f"inputs/{alias}", run_id, artifacts, opened, total, limit)
            if out.stat().st_size > limit:
                raise ServiceError(f"前置成果打包后超过沙箱一次能放入的 {limit >> 20} MiB")
            with open(out, "rb") as f:
                return hashlib.file_digest(f, "sha256").hexdigest()
        except (OSError, tarfile.TarError) as e:
            raise ServiceError(f"前置成果打包失败（{type(e).__name__}）") from None
        finally:
            for f in reversed(opened):
                f.close()

    def _merge_one(self, target: tarfile.TarFile, prefix: str, run_id: int, artifacts: list[dict],
                   opened: list, total: int, limit: int) -> int:
        found: dict[str, tuple] = {}  # 相对 /workspace 的路径 -> (归档, 成员)，后面的覆盖前面的
        for item in artifacts:
            f = open(self.root / f"run-{int(run_id)}" / posixpath.basename(item["file"]), "rb")
            opened.append(f)
            if hashlib.file_digest(f, "sha256").hexdigest() != item["sha256"]:
                raise ServiceError(f"前置任务的产物文件与交付记录不一致（Run {run_id}）")
            f.seek(0)
            source = tarfile.open(fileobj=f, mode="r:")
            opened.append(source)
            base = posixpath.relpath(item["path"], "/workspace")
            if not item.get("dir"):
                base = posixpath.dirname(base)
            for m in source:
                if m.name.startswith("/") or not (parts := _parts(posixpath.join(base, m.name))):
                    continue
                new = copy.copy(m)
                new.name, new.pax_headers = "/".join(parts), {}
                if m.islnk():
                    new.linkname = "/".join(_parts(posixpath.join(base, m.linkname)) or ())
                found[new.name] = (source, m, new)
        accepted, _ = _layout([new for _, _, new in found.values()])
        links = {where: m.linkname for m, where in accepted if m.issym()}
        budget = [MAX_STEPS]
        files = {m.name for m, _ in accepted if m.isreg() and m.sparse is None}
        # 硬链接要排在目标后面，符号链接放最后
        for new, where in sorted(accepted, key=lambda a: (a[0].issym(), a[0].islnk())):
            source, original, _ = found[new.name]
            info = tarfile.TarInfo(f"{prefix}/{new.name}")
            info.mode, info.mtime = new.mode & 0o777, new.mtime
            body = None
            if new.isdir():
                info.type = tarfile.DIRTYPE
            elif new.name in files:
                info.size = original.size
                if (total := total + info.size) > limit:
                    raise ServiceError(f"前置成果合计超过沙箱一次能放入的 {limit >> 20} MiB")
                body = source.extractfile(original)
            elif new.islnk() and new.linkname in files:
                info.type, info.linkname = tarfile.LNKTYPE, f"{prefix}/{new.linkname}"
            elif new.issym() and _stays_inside(where, links, budget):
                info.type, info.linkname = tarfile.SYMTYPE, new.linkname
            else:
                continue
            target.addfile(info, body)
        return total

    def listing(self, run_id: int, artifacts: list[dict]) -> dict[str, int]:
        found: dict[str, int] = {}
        for item in artifacts:
            f, files = self._open(run_id, item)
            f.close()
            found |= {name: size for name, (_, size) in files.items()}
        return found

    def head(self, run_id: int, artifacts: list[dict], name: str, limit: int) -> tuple[bytes, int] | None:
        """文件开头最多 limit 字节和它的完整大小。清单里没有这个路径返回 None。"""
        for item in reversed(artifacts):
            f, files = self._open(run_id, item)
            with f:
                if name in files:
                    offset, size = files[name]
                    f.seek(offset)
                    return f.read(min(size, limit)), size
        return None

    def read(self, run_id: int, artifacts: list[dict], name: str) -> bytes | None:
        """整个文件。清单里没有这个路径返回 None。"""
        if (found := self.head(run_id, artifacts, name, MAX_FILE)) is None:
            return None
        if found[1] > MAX_FILE:
            raise ValueError(f"文件超过 {MAX_FILE >> 20} MiB，请在本机用 ens fetch 取")
        return found[0]
