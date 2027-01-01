"""每个沙箱实现都要通过的测试。子类所在模块提供 provider fixture。

测试会真的在沙箱里尝试越界。沙箱镜像需含 bash、python3、tar。
"""

import asyncio
import contextlib
import io
import os
import secrets
import socket
import subprocess
import tarfile
import time
import tracemalloc
from datetime import timedelta

import pytest

from agent_ensemble.sandbox.provider import (ResourceExceeded, Resources, SandboxError, SandboxNotFound,
                                             SandboxSpec)

IMAGE = "python:3.13-slim"
MB = 1 << 20


def spec(**kw) -> SandboxSpec:
    resources = Resources(cpus=kw.pop("cpus", 1.0), memory_mb=kw.pop("memory_mb", 128),
                          disk_mb=kw.pop("disk_mb", 32), pids=kw.pop("pids", 128))
    kw.setdefault("run_id", f"t-{secrets.token_hex(6)}")
    kw.setdefault("max_lifetime", timedelta(minutes=5))
    return SandboxSpec(image=kw.pop("image", IMAGE), resources=resources, **kw)


@contextlib.asynccontextmanager
async def box(provider, **kw):
    id = await provider.create(spec(**kw))
    try:
        yield id
    finally:
        await provider.destroy(id)


async def sh(provider, id, script: str, timeout: float = 15, env=None):
    return await provider.exec(id, ["bash", "-c", script], env or {}, timeout)


async def py(provider, id, code: str, timeout: float = 15):
    return await provider.exec(id, ["python3", "-c", code], {}, timeout)


def build_marked(tag: str, marker: str) -> None:
    """在小镜像上加一个标记文件，同名标签重新构建就换了内容。"""
    context = tar_of({"Dockerfile": f"FROM {IMAGE}\nCOPY marker /marker\n".encode(), "marker": marker.encode()})
    subprocess.run(["docker", "build", "--network", "none", "-t", tag, "-"], input=context,
                   capture_output=True, check=True, timeout=120)


def remove_images(*refs: str) -> None:
    """删掉测试自己建的镜像，连同 pin 打的标签。"""
    for ref in refs:
        found = subprocess.run(["docker", "image", "inspect", "--format", "{{join .RepoTags \" \"}}", ref],
                               capture_output=True, text=True, timeout=30)
        for tag in found.stdout.split():
            subprocess.run(["docker", "image", "rm", tag], capture_output=True, timeout=30)


def tar_of(files: dict[str, bytes]) -> bytes:
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o644
            tar.addfile(info, io.BytesIO(data))
    return out.getvalue()


def members(data: bytes) -> dict[str, tarfile.TarInfo]:
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        return {m.name: m for m in tar.getmembers()}


def content(data: bytes, name: str) -> bytes:
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        return tar.extractfile(name).read()


# 尝试连接，连上打印 OPEN
DIAL = """
import socket, sys
for host, port in {targets!r}:
    try:
        socket.create_connection((host, port), 2).close()
        print("OPEN", host, port)
    except OSError as e:
        print("closed", host, port, e)
"""


def host_addresses() -> list[str]:
    """宿主机自己的地址：默认网桥网关和对外网卡。"""
    found = ["172.17.0.1"]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        with contextlib.suppress(OSError):
            s.connect(("192.0.2.1", 9))
            found.append(s.getsockname()[0])
    return found


class Conformance:
    def test_unprivileged_and_readonly(self, provider):
        async def main():
            async with box(provider) as id:
                r = await sh(provider, id, "id -u; id -g; grep -E 'CapEff|CapBnd|NoNewPrivs' /proc/self/status")
                assert r.stdout.split()[:2] == [b"1000", b"1000"]
                assert r.stdout.count(b"0000000000000000") == 2 and b"NoNewPrivs:\t1" in r.stdout
                r = await sh(provider, id, "for f in /x /etc/x /etc/passwd /etc/hosts /etc/resolv.conf /usr/bin/x "
                                           "/var/tmp/x /root/x /proc/sys/kernel/hostname /sys/x; do "
                                           "(echo 1 >> $f) 2>/dev/null && echo WROTE $f; done; "
                                           "mount -t tmpfs none /mnt 2>/dev/null && echo MOUNTED; true")
                assert r.stdout == b""
                # 遍历整个文件系统，能写的目录只有这些
                r = await sh(provider, id, "find / -path /proc -prune -o -type d -writable -print 2>/dev/null; true")
                for path in r.stdout.decode().split():
                    assert path.startswith(("/workspace", "/tmp", "/dev/shm", "/dev/mqueue")), path
                r = await sh(provider, id, 'pwd; echo "$HOME"; touch "$HOME/ok" /tmp/ok && echo ok')
                assert r.stdout == b"/workspace\n/workspace/.home\nok\n"

        asyncio.run(main())

    def test_host_files_invisible(self, provider, tmp_path):
        marker = f"ens-host-{secrets.token_hex(8)}"
        (tmp_path / marker).write_text(marker)

        async def main():
            async with box(provider) as id:
                r = await sh(provider, id, f"cat {tmp_path / marker} /proc/1/root{tmp_path / marker}; "
                                           f"find / -name '{marker}' 2>/dev/null; ls /var/run/docker.sock")
                assert marker.encode() not in r.stdout and r.exit_code != 0

        asyncio.run(main())

    def test_no_network(self, provider):
        async def main():
            with socket.create_server(("0.0.0.0", 0)) as server:
                port = server.getsockname()[1]
                targets = [("1.1.1.1", 443), ("8.8.8.8", 53)] + [(a, port) for a in host_addresses()]
                async with box(provider) as id:
                    r = await py(provider, id, DIAL.format(targets=targets))
                    assert r.exit_code == 0 and b"OPEN" not in r.stdout
                    assert r.stdout.count(b"closed") == len(targets)
                    r = await sh(provider, id, "ls /sys/class/net; getent hosts example.com")
                    assert r.stdout.split() == [b"lo"] and r.exit_code != 0

        asyncio.run(main())

    def test_exit_codes_are_the_commands_own(self, provider):
        async def main():
            async with box(provider) as id:
                for code in (0, 1, 3, 124, 125, 126, 127, 137):
                    r = await sh(provider, id, f"echo 'No such container'; exit {code}")
                    assert (r.exit_code, r.timed_out) == (code, False)
                r = await provider.exec(id, ["no-such-program"], {}, 5)
                assert r.exit_code == 127
                for option in ("--help", "-k"):  # 命令名不能被当成选项
                    assert (await provider.exec(id, [option], {}, 5)).exit_code == 127
                for bad in ([], ["a\0b"]):
                    with pytest.raises(ValueError):
                        await provider.exec(id, bad, {}, 5)

        asyncio.run(main())

    def test_timeouts_and_background(self, provider):
        async def timed(id, script, timeout):
            start = time.monotonic()
            r = await sh(provider, id, script, timeout)
            return r, time.monotonic() - start

        async def main():
            async with box(provider) as id:
                r, took = await timed(id, "sleep 30", 1)
                assert r.timed_out and took < 5
                r, took = await timed(id, "trap '' TERM; sleep 30", 1)
                assert r.timed_out and took < 7
                # 停掉容器里的 timeout 本身，只能靠外部硬期限
                r, took = await timed(id, "kill -STOP $PPID; sleep 30", 1)
                assert r.timed_out and r.exit_code != 0 and took < 8
                for script in ("sleep 30 & echo hi", "setsid sleep 30 & echo hi",
                               "(trap '' TERM HUP PIPE; sleep 30) & echo hi"):
                    r, took = await timed(id, script, 10)
                    assert r.stdout == b"hi\n" and took < 9 and (r.exit_code, r.timed_out) == (0, False), script
                r, took = await timed(id, "yes & echo hi", 3)
                assert took < 9 and r.truncated

        asyncio.run(main())

    def test_huge_output_is_bounded(self, provider):
        async def main():
            async with box(provider) as id:
                tracemalloc.start()
                start = time.monotonic()
                r = await sh(provider, id, "head -c 200000000 /dev/zero; head -c 5000000 /dev/zero >&2", 30)
                peak = tracemalloc.get_traced_memory()[1]
                tracemalloc.stop()
                assert r.truncated and len(r.stdout) == len(r.stderr) == MB and r.exit_code == 0
                assert peak < 30 * MB and time.monotonic() - start < 20
                r = await sh(provider, id, "yes", 1)
                assert r.timed_out and r.truncated and len(r.stdout) == MB
                assert not (await sh(provider, id, "head -c 1048576 /dev/zero")).truncated

        asyncio.run(main())

    def test_disk_limit(self, provider):
        async def main():
            async with box(provider, disk_mb=16) as id:
                for path in ("/workspace/big", "/tmp/big"):
                    r = await sh(provider, id, f"head -c 100000000 /dev/zero > {path}; "
                                               f"s=$(stat -c %s {path}); rm {path}; echo $s")
                    assert b"No space left" in r.stderr and int(r.stdout) <= 64 * MB
                with pytest.raises(ResourceExceeded):
                    await provider.put(id, "/workspace", tar_of({"big": bytes(30 * MB)}))

        asyncio.run(main())

    def test_memory_limit(self, provider):
        async def main():
            async with box(provider, memory_mb=64, disk_mb=16) as id:
                with pytest.raises(ResourceExceeded):
                    await py(provider, id, "x = bytearray(600 << 20); print(len(x))")
                # 被杀之后沙箱还能用；自己退出 137 不算超限
                assert (await sh(provider, id, "exit 137")).exit_code == 137

        asyncio.run(main())

    def test_process_limit(self, provider):
        code = """
import os, signal, time
children = []
try:
    while len(children) < 2000:
        pid = os.fork()
        if pid == 0:
            time.sleep(20); os._exit(0)
        children.append(pid)
except OSError:
    pass
print(len(children))
for pid in children:
    os.kill(pid, signal.SIGKILL)
"""

        async def main():
            async with box(provider, pids=40) as id:
                r = await py(provider, id, code)
                assert r.exit_code == 0 and 0 < int(r.stdout) < 40

        asyncio.run(main())

    def test_env_not_in_host_process_list(self, provider):
        secret, marker = f"sekrit-{secrets.token_hex(8)}", f"marker-{secrets.token_hex(8)}"

        def cmdlines() -> bytes:
            found = b""
            for pid in filter(str.isdigit, os.listdir("/proc")):
                with contextlib.suppress(OSError):
                    with open(f"/proc/{pid}/cmdline", "rb") as f:
                        found += f.read()
            return found

        async def main():
            async with box(provider) as id:
                task = asyncio.create_task(sh(provider, id, f'sleep 2; printf %s "$TOKEN|$B" # {marker}',
                                              env={"TOKEN": secret, "B": " a'b\"$HOME #x= "}))
                control = False
                while not task.done():
                    seen = cmdlines()
                    assert secret.encode() not in seen
                    control = control or marker.encode() in seen  # 对照：扫描确实看得到参数
                    await asyncio.sleep(0.05)
                assert control
                assert task.result().stdout == f"{secret}| a'b\"$HOME #x= ".encode()
                for env in ({"A": "x\ny"}, {"A": "x\rB=1"}, {"A=B": "x"}, {"A\nB": "x"}, {"": "x"}):
                    with pytest.raises(ValueError):
                        await sh(provider, id, "true", env=env)

        asyncio.run(main())

    def test_put_get_round_trip(self, provider):
        async def main():
            files = {"a.txt": b"hello", "sub/中 文.bin": bytes(range(256)) * 100, "-rf": b"x"}
            async with box(provider) as id:
                await provider.put(id, "/workspace/new/dir", tar_of(files))
                await sh(provider, id, "cd new/dir && ln -s ../a.txt sub/link && ln a.txt hard && chmod 4755 a.txt")
                got = await provider.get(id, "/workspace/new/dir", 8 * MB)
                found = members(got.data)
                assert got.skipped == []
                for name, data in files.items():
                    if name != "a.txt":
                        assert content(got.data, name) == data
                assert found["sub/link"].issym() and found["sub/link"].linkname == "../a.txt"
                assert {found["a.txt"].type, found["hard"].type} == {tarfile.REGTYPE, tarfile.LNKTYPE}
                assert all(m.uid == m.gid == 0 and not m.mode & 0o7000 for m in found.values())
                await sh(provider, id, r"mkdir odd && touch $'odd/bad\xff' $'odd/two\nlines'")
                odd = await provider.get(id, "/workspace/odd", MB)
                assert sorted(members(odd.data)) == ["bad\udcff", "two\nlines"]
                one = await provider.get(id, "/workspace/new/dir/-rf", MB)
                assert list(members(one.data)) == ["-rf"] and content(one.data, "-rf") == b"x"

        asyncio.run(main())

    def test_hostile_archives_and_paths(self, provider):
        setup = """
mkdir -p d/inner && cd d && echo ok > inner/f && echo out > ../outside
ln -s /etc/passwd abs
ln -s ../../etc/passwd rel
ln -s ../outside sibling
ln -s . here
ln -s here/.. chain
ln -s loop loop
ln -s inner/f good
mkfifo pipe
"""

        async def main():
            async with box(provider) as id:
                await sh(provider, id, setup)
                got = await provider.get(id, "/workspace/d", MB)
                assert sorted(got.skipped) == sorted("./" + n for n in (
                    "abs", "rel", "sibling", "chain", "loop", "pipe"))
                assert sorted(members(got.data)) == ["good", "here", "inner", "inner/f"]
                await sh(provider, id, "ln -s /etc /workspace/etc; ln -s / /workspace/root")
                for path in ("/workspace/etc", "/workspace/root", "/workspace/etc/passwd"):
                    with pytest.raises(SandboxError):
                        await provider.get(id, path, 8 * MB)
                with pytest.raises(SandboxError):
                    await provider.put(id, "/workspace/root", tar_of({"x": b"1"}))
                for path in ("/etc", "/workspace/../etc", "workspace", "/workspacex", "/workspace/a\0"):
                    with pytest.raises(ValueError):
                        await provider.get(id, path, MB)
                    with pytest.raises(ValueError):
                        await provider.put(id, path, tar_of({}))
                # 归档里的越界成员写不出 /workspace
                for name in ("../escape", "/etc/escape"):
                    with contextlib.suppress(SandboxError):
                        await provider.put(id, "/workspace/in", tar_of({name: b"1"}))
                r = await sh(provider, id, "ls /workspace/escape /etc/escape")
                assert r.stdout == b""
                with pytest.raises(SandboxError):
                    await provider.put(id, "/workspace", b"not a tar" * 200)
                with pytest.raises(SandboxError):
                    await provider.get(id, "/workspace/missing", MB)
                await sh(provider, id, "head -c 3000000 /dev/zero > big; truncate -s 20M sparse")
                for path in ("/workspace/big", "/workspace/sparse"):
                    with pytest.raises(ResourceExceeded):
                        await provider.get(id, path, MB)

        asyncio.run(main())

    def test_create_and_destroy_are_idempotent(self, provider):
        async def main():
            wanted = spec()
            ids = await asyncio.gather(*(provider.create(wanted) for _ in range(5)))
            try:
                assert len(set(ids)) == 1 and await provider.create(wanted) == ids[0]
                with pytest.raises(SandboxError):
                    await provider.create(spec(run_id=wanted.run_id, memory_mb=256))
                mine = [i for i in await provider.list() if i.run_id == wanted.run_id]
                assert [(i.id, i.status) for i in mine] == [(ids[0], "running")]
                assert 0 < mine[0].expires_at - time.time() <= 301
            finally:
                await asyncio.gather(provider.destroy(ids[0]), provider.destroy(ids[0]))
            await provider.destroy(ids[0])
            await provider.destroy("no-such")
            assert ids[0] not in [i.id for i in await provider.list()]
            for call in (sh(provider, ids[0], "true"), provider.put(ids[0], "/workspace", tar_of({})),
                         provider.get(ids[0], "/workspace", MB), provider.suspend(ids[0]),
                         provider.resume(ids[0]), sh(provider, "--help", "true")):
                with pytest.raises(SandboxNotFound):
                    await call

        asyncio.run(main())

    def test_suspend_and_resume(self, provider):
        async def main():
            async with box(provider) as id:
                await sh(provider, id, "echo kept > f")
                await provider.suspend(id)
                await provider.suspend(id)
                assert [i.status for i in await provider.list() if i.id == id] == ["suspended"]
                start = time.monotonic()
                for call in (sh(provider, id, "true"), provider.put(id, "/workspace", tar_of({})),
                             provider.get(id, "/workspace", MB)):
                    with pytest.raises(SandboxError):
                        await call
                assert time.monotonic() - start < 5
                await provider.resume(id)
                await provider.resume(id)
                assert (await sh(provider, id, "cat f")).stdout == b"kept\n"
                await provider.suspend(id)  # 挂起中也能直接销毁

        asyncio.run(main())
