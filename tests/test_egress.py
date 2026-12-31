"""出口代理的单元测试，不需要 Docker 和外网。"""

import asyncio

import pytest

from agent_ensemble.sandbox import egress
from agent_ensemble.sandbox.egress import Proxy, allowed, is_public, normalize, valid_pattern

PUBLIC = "93.184.216.34"


def test_patterns():
    assert all(map(valid_pattern, ["a.com", "*.a.com", "x_y.a-b.io", "xn--fiq228c.xn--fiqs8s"]))
    bad = ["*", "*.com", "a", "localhost", "A.com", "1.2.3.4", "127.1", "0x7f.0x1", "a.com:443",
           "https://a.com", "a.com/", "a.*.com", "-a.com", "a..com", "a.com.", "[::1]", "a.com\nb.com", ""]
    assert not any(map(valid_pattern, bad))


def test_matching():
    assert normalize("API.A.com.") == "api.a.com"
    assert normalize("a.com..") is None and normalize("ａ.com") is None and normalize("a.com\0.b.com") is None
    assert allowed("a.com", ["a.com"]) and not allowed("x.a.com", ["a.com"])
    assert allowed("x.y.a.com", ["*.a.com"])
    for host in ("a.com", "evila.com", "a.com.evil.com"):
        assert not allowed(host, ["*.a.com"])


@pytest.mark.parametrize("address", [
    "127.0.0.1", "10.0.0.1", "172.17.0.1", "192.168.1.1", "169.254.169.254", "100.64.0.1", "0.0.0.0",
    "224.0.0.1", "255.255.255.255", "::1", "::", "fe80::1", "fe80::1%eth0", "fd00::1", "ff02::1", "ff0e::1",
    "::ffff:127.0.0.1", "::ffff:169.254.169.254", "64:ff9b::a00:1", "2002:a00:1::", "garbage"])
def test_private_addresses(address):
    assert not is_public(address)


def test_public_addresses():
    assert is_public(PUBLIC) and is_public("2606:4700:4700::1111") and is_public("::ffff:8.8.8.8")


async def talk(request: bytes, *, answers=(PUBLIC,), patterns=("ok.com",), upstream=None, **kw):
    """发一个请求，返回 (响应, 解析过的域名, 连接过的地址, 日志)。"""
    resolved, connected, logs = [], [], []

    async def echo(reader, writer):
        # 读到 EOF 才回复，用来检验半关闭
        data = await reader.read()
        writer.write(b"got:" + data)
        writer.close()

    server = await asyncio.start_server(upstream or echo, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    async def resolver(host):
        resolved.append(host)
        if isinstance(answers, Exception):
            raise answers
        return list(answers)

    async def connector(address, p):
        connected.append((address, p))
        return await asyncio.open_connection("127.0.0.1", port)

    proxy = Proxy(patterns, resolver, connector, logger=lambda *a: logs.append(a), **kw)
    listener = await proxy.start("127.0.0.1", 0)
    reader, writer = await asyncio.open_connection("127.0.0.1", listener.sockets[0].getsockname()[1])
    writer.write(request)
    head, sep, rest = request.partition(b"\r\n\r\n")
    writer.write_eof()
    response = await asyncio.wait_for(reader.read(), 10)
    writer.close()
    listener.close()
    server.close()
    return response, resolved, connected, logs


def go(*args, **kw):
    return asyncio.run(talk(*args, **kw))


def connect(target: str) -> bytes:
    return f"CONNECT {target} HTTP/1.1\r\nHost: x\r\n\r\n".encode()


def test_forward_and_half_close():
    response, resolved, connected, logs = go(connect("OK.com.:443") + b"hello")
    assert response == b"HTTP/1.1 200 Connection Established\r\n\r\ngot:hello"
    assert resolved == ["ok.com"] and connected == [(PUBLIC, 443)]  # 只解析一次，连检查过的 IP
    assert logs == [("ok.com", "allow", PUBLIC)]


@pytest.mark.parametrize("request_,status", [
    (b"GET http://ok.com/ HTTP/1.1\r\n\r\n", 405),
    (b"POST / HTTP/1.1\r\n\r\n", 405),
    (connect("ok.com:80"), 403),
    (connect("ok.com:22"), 403),
    (connect("ok.com"), 403),
    (connect("bad.com:443"), 403),
    (connect("ok.com.bad.com:443"), 403),
    (connect(f"{PUBLIC}:443"), 403),
    (connect("[::1]:443"), 403),
    (connect("user@ok.com:443"), 403),
    (connect("bad.com:443@ok.com:443"), 403),
    (b"CONNECT  ok.com:443 HTTP/1.1\r\n\r\n", 400),
    (b"\x00\xff\x16\x03\r\n\r\n", 400),
    (b"CONNECT ok.com:443 HTTP/1.1\r\nX: " + b"a" * 9000 + b"\r\n\r\n", 431),
])
def test_refused(request_, status):
    response, resolved, connected, logs = go(request_)
    assert response.startswith(f"HTTP/1.1 {status}".encode())
    assert not resolved and not connected and logs[0][1] == "deny"


@pytest.mark.parametrize("answers", [
    ["127.0.0.1"], ["169.254.169.254"], [PUBLIC, "10.0.0.1"], ["2606:4700:4700::1111", "::1"]])
def test_private_resolution_refused(answers):
    response, _, connected, logs = go(connect("ok.com:443"), answers=answers)
    assert response.startswith(b"HTTP/1.1 403") and not connected
    assert logs == [("ok.com", "deny", "解析到非公网地址")]


def test_resolution_failure():
    for answers in (OSError("x"), []):
        assert go(connect("ok.com:443"), answers=answers)[0].startswith(b"HTTP/1.1 502")


def test_timeouts_and_limit():
    async def main():
        proxy = Proxy(["ok.com"], header_timeout=0.3, max_connections=1, logger=lambda *a: None)
        listener = await proxy.start("127.0.0.1", 0)
        port = listener.sockets[0].getsockname()[1]
        slow, w1 = await asyncio.open_connection("127.0.0.1", port)
        w1.write(b"CONNECT ")
        await asyncio.sleep(0.05)
        extra, w2 = await asyncio.open_connection("127.0.0.1", port)
        assert (await extra.read()).startswith(b"HTTP/1.1 503")
        assert (await asyncio.wait_for(slow.read(), 3)).startswith(b"HTTP/1.1 408")
        w1.close()
        w2.close()
        listener.close()

    asyncio.run(main())


def test_idle_tunnel_closed():
    async def silent(reader, writer):
        await asyncio.sleep(5)

    async def main():
        async def resolver(host):
            return [PUBLIC]

        server = await asyncio.start_server(silent, "127.0.0.1", 0)

        async def connector(address, port):
            return await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])

        proxy = Proxy(["ok.com"], resolver, connector, idle_timeout=0.3, logger=lambda *a: None)
        listener = await proxy.start("127.0.0.1", 0)
        reader, writer = await asyncio.open_connection("127.0.0.1", listener.sockets[0].getsockname()[1])
        writer.write(connect("ok.com:443"))
        assert (await asyncio.wait_for(reader.read(), 3)).startswith(b"HTTP/1.1 200")
        assert proxy.active == 0
        writer.close()
        listener.close()
        server.close()

    asyncio.run(main())


def test_single_file_stdlib_only():
    source = open(egress.__file__, encoding="utf-8").read()
    assert "from ." not in source and "aiohttp" not in source
