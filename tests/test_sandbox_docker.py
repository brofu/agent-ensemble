"""DockerProvider：统一测试集加 Docker 专有的测试，另有归档清理的单元测试。"""

import asyncio
import io
import secrets
import socket
import subprocess
import tarfile
import time
from datetime import timedelta

import pytest

from agent_ensemble.sandbox.archive import clean_archive
from agent_ensemble.sandbox.docker import DockerProvider
from agent_ensemble.sandbox.provider import (ImageNotFound, Isolation, ResourceExceeded, SandboxError,
                                             SandboxNotFound, Unsupported)
from agent_ensemble.sandbox.server import SERVICE, make_app
from sandbox_conformance import (DIAL, IMAGE, MB, Conformance, box, build_marked, host_addresses, py,
                                 remove_images, sh, spec)


def docker(*args: str, input: bytes | None = None) -> str:
    return subprocess.run(["docker", *args], input=input, capture_output=True, timeout=60,
                          check=True).stdout.decode()


def leftovers() -> str:
    return (docker("ps", "-a", "-q", "--filter", "label=ens.managed")
            + docker("network", "ls", "-q", "--filter", "label=ens.managed")).strip()


@pytest.fixture(scope="module")
def available():
    try:
        docker("image", "inspect", IMAGE)
    except (OSError, subprocess.SubprocessError):
        pytest.skip("Docker 或镜像不可用")


@pytest.fixture
def provider(available):
    return DockerProvider()


@pytest.mark.docker
class TestDocker(Conformance):
    def test_container_settings(self, provider):
        async def main():
            async with box(provider, memory_mb=100, disk_mb=20) as id:
                import json
                info = json.loads(docker("inspect", id))[0]
                host = info["HostConfig"]
                assert host["ReadonlyRootfs"] and host["CapDrop"] == ["ALL"] and not host["Privileged"]
                assert host["NetworkMode"] == "none" and host["LogConfig"]["Type"] == "none"
                assert host["Memory"] == host["MemorySwap"] == 184 * MB and host["PidsLimit"] == 128
                assert info["Mounts"] == [] and not host["Binds"]

        asyncio.run(main())

    def test_cannot_fill_host_disk_with_logs(self, provider):
        async def main():
            async with box(provider) as id:
                r = await sh(provider, id, "echo flood > /proc/1/fd/1 && echo sent")
                got = subprocess.run(["docker", "logs", id], capture_output=True, timeout=20)
                assert got.returncode != 0 and b"flood" not in got.stdout, r

        asyncio.run(main())

    def test_dead_container_is_not_found(self, provider):
        async def main():
            async with box(provider) as id:
                # 沙箱里杀掉主进程，容器随之退出
                with pytest.raises(SandboxNotFound):
                    await sh(provider, id, "pkill() { :; }; for p in /proc/[0-9]*; do "
                                           "grep -q '^/bin/sleep' $p/cmdline 2>/dev/null && kill ${p#/proc/}; "
                                           "done; sleep 3")
                with pytest.raises(SandboxNotFound):
                    await sh(provider, id, "true")
                assert [i.status for i in await provider.list() if i.id == id] == ["exited"]

        asyncio.run(main())

    def test_pin_survives_a_rebuild(self, provider):
        tag = f"ens-test-pin:{secrets.token_hex(6)}"
        pinned = []

        async def main():
            pinned.append(await provider.pin(tag))
            assert pinned[0].startswith("sha256:") and await provider.pin(tag) == pinned[0]
            assert await provider.pin(pinned[0]) == pinned[0]
            build_marked(tag, "v2")
            pinned.append(await provider.pin(tag))
            assert pinned[1] != pinned[0]
            frozen = f"ens-frozen:{pinned[0].removeprefix('sha256:')[:32]}"
            assert frozen in docker("image", "inspect", "--format", "{{join .RepoTags \" \"}}", pinned[0]).split()
            for image, marker in ((pinned[0], b"v1"), (tag, b"v2")):
                async with box(provider, image=image) as id:
                    assert (await sh(provider, id, "cat /marker")).stdout == marker
            for missing in ("ens-no-such-image:1", "sha256:" + "0" * 64):
                with pytest.raises(ImageNotFound):
                    await provider.pin(missing)
                with pytest.raises(ImageNotFound):
                    await provider.create(spec(image=missing))
            with pytest.raises(ValueError):
                await provider.pin("--help")

        try:
            build_marked(tag, "v1")
            asyncio.run(main())
        finally:
            remove_images(tag, *pinned)

    def test_unsupported(self, provider):
        tag = "ens-test-volume:1"

        async def main():
            with pytest.raises(Unsupported):
                await provider.create(spec(min_isolation=Isolation.GVISOR))
            with pytest.raises(Unsupported):
                await provider.create(spec(image="ens-no-such-image:1"))
            with pytest.raises(Unsupported):
                await provider.create(spec(image=tag))

        docker("build", "--network", "none", "-t", tag, "-",
               input=f"FROM {IMAGE}\nVOLUME /data\n".encode())
        try:
            asyncio.run(main())
        finally:
            docker("image", "rm", tag)
        assert provider.capabilities().isolation is Isolation.CONTAINER

    def test_failed_create_leaves_nothing(self, provider):
        async def main():
            before = leftovers()
            with pytest.raises(SandboxError) as e:
                await provider.create(spec(cpus=10000.0, egress=("a.example.com",)))
            assert "docker" not in str(e.value).lower() and leftovers() == before

        asyncio.run(main())

    def test_partial_leftovers_are_listed_and_removed(self, provider):
        id = "ens-sb-00000000000000aa"
        docker("network", "create", "--internal", "--label", "ens.managed=1", "--label", f"ens.id={id}",
               "--label", "ens.run_id=t-orphan", "--label", "ens.expires=1", f"{id}-net")

        async def main():
            mine = [(i.status, i.expires_at) for i in await provider.list() if i.id == id]
            assert mine == [("broken", 1.0)]
            await provider.destroy(id)
            assert id not in [i.id for i in await provider.list()]

        try:
            asyncio.run(main())
        finally:
            subprocess.run(["docker", "network", "rm", f"{id}-net"], capture_output=True)

    def test_expired_are_cleaned(self, provider, tmp_path):
        async def main():
            expired = await provider.create(spec(max_lifetime=timedelta(seconds=1)))
            async with box(provider) as alive:
                await asyncio.sleep(2)
                await make_app(provider, "a" * 40, tmp_path / "log")[SERVICE].clean()
                ids = [i.id for i in await provider.list()]
                assert alive in ids and expired not in ids

        asyncio.run(main())

    def test_egress(self, provider):
        allowed = ("allowed.example.com", "*.wild.example.com")
        connect = """
import os, socket
assert os.environ["HTTPS_PROXY"] == os.environ["https_proxy"] == "http://ens-proxy:3128"
for line in ["CONNECT evil.example.com:443", "CONNECT wild.example.com:443", "CONNECT allowed.example.com:80",
             "CONNECT 1.1.1.1:443", "CONNECT 172.17.0.1:443", "GET http://allowed.example.com/",
             "CONNECT allowed.example.com:443"]:
    s = socket.create_connection(("ens-proxy", 3128), 5)
    s.sendall((line + " HTTP/1.1\\r\\n\\r\\n").encode())
    s.settimeout(20)
    print(s.recv(100).split()[1].decode())
    s.close()
"""

        async def main():
            with socket.create_server(("0.0.0.0", 0)) as server:
                port = server.getsockname()[1]
                # 对照：默认网桥上的容器连得到这个端口
                control = docker("run", "--rm", "--pull", "never", IMAGE, "python3", "-c",
                                 DIAL.format(targets=[("172.17.0.1", port)]))
                assert control.startswith("OPEN")
                async with box(provider, egress=allowed) as id, box(provider, egress=allowed) as other:
                    r = await py(provider, id, connect, 30)
                    statuses = r.stdout.split()
                    assert statuses[:6] == [b"403", b"403", b"403", b"403", b"403", b"405"], r
                    # 白名单内的域名放行到解析这一步；测试环境没有外网
                    assert statuses[6] in (b"502", b"200", b"403"), r
                    other_ip = docker("inspect", "-f",
                                      f'{{{{(index .NetworkSettings.Networks "{other}-net").IPAddress}}}}',
                                      f"{other}-proxy").strip()
                    bridge_ip = docker("inspect", "-f", "{{.NetworkSettings.Networks.bridge.IPAddress}}",
                                       f"{id}-proxy").strip()
                    own = docker("inspect", "-f",
                                 f'{{{{(index .NetworkSettings.Networks "{id}-net").IPAddress}}}}', id).strip()
                    subnet = own.rsplit(".", 1)[0]
                    targets = [("1.1.1.1", 443), ("8.8.8.8", 53), (other_ip, 3128), (bridge_ip, 3128),
                               (f"{subnet}.254", port)]
                    targets += [(a, port) for a in host_addresses()]
                    r = await py(provider, id, DIAL.format(targets=targets), 30)
                    assert r.stdout.count(b"closed") == len(targets), r
                    # 对照：本沙箱的代理是连得上的
                    r = await py(provider, id, DIAL.format(targets=[("ens-proxy", 3128)]))
                    assert r.stdout.startswith(b"OPEN")
                    r = await sh(provider, id, "getent hosts example.com; echo $?; cat /etc/resolv.conf; "
                                               "cat /proc/net/if_inet6")
                    assert r.stdout.startswith(b"2\n") and b"host(" not in r.stdout
                    assert b"fe80" not in r.stdout
                    # 直接向外部 DNS 发包
                    r = await py(provider, id, "import socket\ns=socket.socket(2, 2)\n"
                                               "s.sendto(b'x', ('8.8.8.8', 53))")
                    assert b"unreachable" in r.stderr
                    logs = docker("logs", f"{id}-proxy")
                    assert '"host": "evil.example.com", "result": "deny"' in logs
                    import json
                    info = json.loads(docker("inspect", f"{id}-proxy"))[0]
                    assert info["Config"]["User"] == "1000:1000" and info["HostConfig"]["ReadonlyRootfs"]
                    assert info["HostConfig"]["Memory"] == 64 * MB and info["HostConfig"]["PidsLimit"] == 64
                    assert info["HostConfig"]["CapDrop"] == ["ALL"]
                    wanted = spec(egress=allowed)
                    first = await provider.create(wanted)
                    try:
                        docker("rm", "-f", f"{first}-proxy")  # 代理没了就重建
                        second = await provider.create(wanted)
                        assert second != first
                    finally:
                        await provider.destroy(first)
                        await provider.destroy(second)
            assert leftovers() == ""

        asyncio.run(main())


def forged(*entries, tail=None) -> bytes:
    """(名字, 类型, 链接目标) 拼出恶意归档。"""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        for name, kind, link in entries:
            info = tarfile.TarInfo(name)
            info.type, info.linkname, info.mode = kind, link, 0o6755
            info.uid = info.gid = 1000
            tar.addfile(info)
    return out.getvalue()


def names(data: bytes) -> list[str]:
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        return tar.getnames()


F, D, S, H = tarfile.REGTYPE, tarfile.DIRTYPE, tarfile.SYMTYPE, tarfile.LNKTYPE


def test_forged_members_dropped():
    got = clean_archive(forged(
        ("/etc/abs", F, ""), ("../up", F, ""), ("a/../../up2", F, ""), ("dev", tarfile.CHRTYPE, ""),
        ("blk", tarfile.BLKTYPE, ""), ("fifo", tarfile.FIFOTYPE, ""), ("hard-out", H, "/etc/passwd"),
        ("hard-up", H, "../x"), ("hard-missing", H, "nothing"), ("ok", F, ""), ("hard-ok", H, "ok"),
        ("lnk", S, "sub"), ("lnk/through", F, ""), ("ok", S, "/etc"), ("ok/child", F, ""),
        ("x", S, "y/.."), ("y", S, "."), ("p", S, "q"), ("q", S, "/etc")), MB)
    assert names(got.data) == ["ok", "hard-ok", "lnk", "y"]
    assert len(got.skipped) == 15
    with tarfile.open(fileobj=io.BytesIO(got.data)) as tar:
        assert all(not m.mode & 0o7000 and m.uid == 0 for m in tar)


@pytest.mark.parametrize("data", [
    b"", b"garbage" * 100, forged(("a", F, ""))[:100], forged(("a", F, ""))[:512],
    forged(("a", F, ""))[:512] + b"\xff" * 1024])
def test_malformed_archive(data):
    with pytest.raises(SandboxError):
        clean_archive(data, MB)


def test_link_over_earlier_directory_dropped():
    # a 先当目录用，再声明成链接：解析时若信了链接，d 就能越界
    got = clean_archive(forged(("a/keep", F, ""), ("a", S, "x/y/z"), ("d", S, "a/../.."), ("a/keep", F, "")), MB)
    assert names(got.data) == ["a/keep"] and sorted(got.skipped) == ["a", "a/keep", "d"]


def test_archive_complexity_is_bounded():
    start = time.monotonic()
    chain = forged(*[(f"l{i}", S, "/".join(["l0"] * 900 if i else ["."])) for i in range(2000)])
    with pytest.raises(SandboxError):
        clean_archive(chain, 64 * MB)
    deep = forged(("a/" * 100_000 + "f", F, ""), ("s", S, "a/" * 100_000))
    assert names(clean_archive(deep, MB).data) == [] and time.monotonic() - start < 10


def test_sparse_cannot_expand():
    info = tarfile.TarInfo("sparse")
    info.size, info.pax_headers = 0, {"GNU.sparse.map": "0,0", "GNU.sparse.size": str(1 << 40)}
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.PAX_FORMAT) as tar:
        tar.addfile(info)
    start = time.monotonic()
    got = clean_archive(out.getvalue(), MB)
    assert got.skipped == ["sparse"] and len(got.data) < MB and time.monotonic() - start < 2


def test_declared_size_over_limit():
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w") as tar:
        info = tarfile.TarInfo("a")
        info.size = 2000
        tar.addfile(info, io.BytesIO(bytes(2000)))
    with pytest.raises(ResourceExceeded):
        clean_archive(out.getvalue(), 1000)
