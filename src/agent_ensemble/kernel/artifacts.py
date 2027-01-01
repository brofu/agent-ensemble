"""交付产物的读取：按内核记录的清单读归档，先核对哈希。网页和前台接口共用。"""

import hashlib
import os
import posixpath
import stat
import tarfile
from pathlib import Path
from typing import Any

from .kernel import NotFound

MAX_FILE = 100 << 20  # 单个文件在线读取的上限


class Artifacts:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.indexes: dict[Path, tuple[tuple, dict[str, tuple[int, int]]]] = {}  # 归档 -> (指纹, 文件位置)

    def _open(self, run_id: int, item: dict) -> tuple[Any, dict[str, tuple[int, int]]]:
        """打开一个产物归档并核对哈希，返回文件对象和其中普通文件的 {相对 /workspace 的路径: (偏移, 长度)}。"""
        path = self.root / f"run-{int(run_id)}" / posixpath.basename(item["file"])
        try:
            f = os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb")
        except OSError:
            raise NotFound("读不到产物文件") from None
        try:
            s = os.fstat(f.fileno())
            if not stat.S_ISREG(s.st_mode):
                raise NotFound("读不到产物文件")
            mark = (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns, item["sha256"])
            if (cached := self.indexes.get(path)) and cached[0] == mark:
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
                    name = posixpath.normpath(posixpath.join(base, m.name))
                    if m.name.startswith("/") or ".." in m.name.split("/"):
                        continue
                    found.pop(name, None)  # 同名时以后面的为准
                    if m.isreg() and m.sparse is None and name.isprintable():
                        found[name] = (m.offset_data, m.size)
            self.indexes[path] = (mark, found)
            return f, found
        except tarfile.TarError:
            f.close()
            raise NotFound("产物归档损坏") from None
        except BaseException:
            f.close()
            raise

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
