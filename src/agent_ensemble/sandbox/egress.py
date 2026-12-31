"""出口代理：只放行到白名单域名 443 端口的 CONNECT。

单文件、只用标准库，会原样打进代理镜像。
"""

import asyncio
import ipaddress
import json
import re
import socket
import sys
from datetime import datetime, timezone

PORT = 3128
MAX_HEADER = 8192
MAX_CONNECTIONS = 64
HEADER_TIMEOUT = 10.0
CONNECT_TIMEOUT = 10.0
IDLE_TIMEOUT = 300.0

_LABEL = r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?"
# 至少两段，末段以字母开头：IP 的各种写法都匹配不上
DOMAIN = re.compile(rf"(?:{_LABEL}\.)+[a-z](?:[a-z0-9-]{{0,61}}[a-z0-9])?")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def valid_pattern(pattern: str) -> bool:
    host = pattern.removeprefix("*.")
    return len(host) <= 253 and DOMAIN.fullmatch(host) is not None


def normalize(host: str) -> str | None:
    if not host.isascii():
        return None
    host = host.lower().removesuffix(".")
    return host if len(host) <= 253 and DOMAIN.fullmatch(host) else None


def allowed(host: str, patterns) -> bool:
    return any(host.endswith(p[1:]) if p.startswith("*.") else host == p for p in patterns)


def is_public(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if ip.version == 6:
        if ip.scope_id or ip.sixtofour or ip.teredo:
            return False
        if ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        elif ip in _NAT64:
            ip = ipaddress.ip_address(int(ip) & 0xFFFFFFFF)
    return ip.is_global and not ip.is_multicast


async def resolve(host: str) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(info[4][0] for info in infos))


async def connect(address: str, port: int):
    return await asyncio.open_connection(address, port)


def log(host: str, result: str, reason: str) -> None:
    print(json.dumps({"time": datetime.now(timezone.utc).isoformat(), "host": host[:253],
                      "result": result, "reason": reason}), flush=True)


class Proxy:
    def __init__(self, patterns, resolver=resolve, connector=connect, *,
                 max_connections=MAX_CONNECTIONS, header_timeout=HEADER_TIMEOUT,
                 idle_timeout=IDLE_TIMEOUT, logger=log):
        self.patterns = tuple(patterns)
        self.resolver, self.connector, self.log = resolver, connector, logger
        self.max_connections = max_connections
        self.header_timeout, self.idle_timeout = header_timeout, idle_timeout
        self.active = 0

    async def start(self, host: str = "0.0.0.0", port: int = PORT) -> asyncio.Server:
        return await asyncio.start_server(self.handle, host, port, limit=MAX_HEADER)

    async def handle(self, reader, writer) -> None:
        if self.active >= self.max_connections:
            self.log("", "deny", "连接数超限")
            await self._refuse(writer, "503 Service Unavailable")
            return
        self.active += 1
        try:
            await self._serve(reader, writer)
        except (OSError, asyncio.IncompleteReadError):
            pass
        finally:
            self.active -= 1
            writer.close()

    async def _refuse(self, writer, status: str) -> None:
        try:
            writer.write(f"HTTP/1.1 {status}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode())
            await asyncio.wait_for(writer.drain(), 5)
        except (OSError, TimeoutError):
            pass
        finally:
            writer.close()

    async def _serve(self, reader, writer) -> None:
        async def deny(host: str, status: str, reason: str) -> None:
            self.log(host, "deny", reason)
            await self._refuse(writer, status)

        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), self.header_timeout)
        except TimeoutError:
            return await deny("", "408 Request Timeout", "读取请求超时")
        except asyncio.LimitOverrunError:
            return await deny("", "431 Request Header Fields Too Large", "请求头过大")
        if len(head) > MAX_HEADER:
            return await deny("", "431 Request Header Fields Too Large", "请求头过大")
        parts = head.split(b"\r\n", 1)[0].decode("latin-1").split(" ")
        if len(parts) != 3 or not parts[2].startswith("HTTP/1."):
            return await deny("", "400 Bad Request", "请求行无法解析")
        method, target, _ = parts
        if method != "CONNECT":
            return await deny(target, "405 Method Not Allowed", "只支持 CONNECT")
        raw, _, port = target.rpartition(":")
        if port != "443":
            return await deny(target, "403 Forbidden", "只允许 443 端口")
        host = normalize(raw)
        if host is None:
            return await deny(raw, "403 Forbidden", "不是合法域名")
        if not allowed(host, self.patterns):
            return await deny(host, "403 Forbidden", "域名不在白名单")
        try:
            addresses = await asyncio.wait_for(self.resolver(host), CONNECT_TIMEOUT)
        except (OSError, UnicodeError, TimeoutError):
            return await deny(host, "502 Bad Gateway", "域名解析失败")
        if not addresses:
            return await deny(host, "502 Bad Gateway", "域名解析失败")
        if not all(is_public(a) for a in addresses):
            return await deny(host, "403 Forbidden", "解析到非公网地址")
        # 只连检查过的 IP，不再解析
        for address in sorted(addresses, key=lambda a: ":" in a)[:4]:
            try:
                up_reader, up_writer = await asyncio.wait_for(self.connector(address, 443), CONNECT_TIMEOUT)
                break
            except (OSError, TimeoutError):
                continue
        else:
            return await deny(host, "502 Bad Gateway", "连接失败")
        self.log(host, "allow", address)
        try:
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await self._relay(reader, writer, up_reader, up_writer)
        finally:
            up_writer.close()

    async def _relay(self, reader, writer, up_reader, up_writer) -> None:
        loop = asyncio.get_running_loop()
        last = loop.time()

        async def pump(source, sink) -> None:
            nonlocal last
            while data := await source.read(16384):
                last = loop.time()
                sink.write(data)
                await sink.drain()
                last = loop.time()
            if sink.can_write_eof():
                sink.write_eof()

        pumps = {asyncio.create_task(pump(reader, up_writer)), asyncio.create_task(pump(up_reader, writer))}
        try:
            pending = pumps
            while pending:
                wait = last + self.idle_timeout - loop.time()
                if wait <= 0:
                    break
                done, pending = await asyncio.wait(pending, timeout=wait, return_when=asyncio.FIRST_COMPLETED)
                if any(task.exception() for task in done):
                    break
        finally:
            for task in pumps:
                task.cancel()
            await asyncio.gather(*pumps, return_exceptions=True)
            # 对端不读时 close 会一直等缓冲区排空，直接丢弃
            for w in (writer, up_writer):
                if w.transport.get_write_buffer_size():
                    w.transport.abort()


async def main(patterns: list[str]) -> None:
    server = await Proxy(patterns).start()
    print(json.dumps({"event": "listening", "port": PORT}), flush=True)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1:]))
