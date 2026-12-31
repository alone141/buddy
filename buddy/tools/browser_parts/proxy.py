"""The proxy inside Buddy that every request of a page goes through."""

from __future__ import annotations

import asyncio
import re
import socket
from dataclasses import dataclass
from typing import Awaitable, Callable, Sequence

from .sites import canonical_host, split_port, tcp_table


@dataclass
class NetworkProblem:
    host: str
    reason: str
    blocked: bool  # refused by the rules, not a failure of the site


_NO_FREE_PORT = (10048, 10055)  # Windows had no local port or buffer left for a moment


class GuardProxy:
    """A forward proxy on a loopback port. It connects only to hosts that the rules permit."""

    _HOP_HEADERS = {"connection", "proxy-connection", "proxy-authorization", "keep-alive", "te", "upgrade", "host"}

    def __init__(self, check_host: Callable[[str, int], str | None],
                 check_address: Callable[[str, int, str], str | None],
                 on_problem: Callable[[NetworkProblem], None], may_use: Callable[[int], bool] | None = None) -> None:
        self._check_host = check_host
        self._check_address = check_address
        self._on_problem = on_problem
        self._may_use = may_use  # asked with the process id of the caller
        self.port = 0
        self._server: asyncio.Server | None = None
        self._connections: set[asyncio.Task[None]] = set()

    async def start(self) -> int:
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0, limit=512 * 1024)
        self.port = self._server.sockets[0].getsockname()[1]
        return self.port

    def _caller_is_known(self, writer: asyncio.StreamWriter) -> bool:
        """The port is open to every program on this PC, so look up which process is at the other end."""
        if self._may_use is None:
            return True
        address, theirs = writer.get_extra_info("peername")[:2]
        if address != "127.0.0.1":
            return False
        ends = (address, theirs, "127.0.0.1", self.port)
        pid = next((row[4] for row in tcp_table(socket.AF_INET) if row[:4] == ends), 0)
        return bool(pid) and self._may_use(pid)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
        for task in list(self._connections):
            task.cancel()
        await asyncio.gather(*self._connections, return_exceptions=True)

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._connections.add(task)
        try:
            if self._caller_is_known(writer):
                await self._serve(reader, writer)
        except (OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError, ValueError):
            pass
        except asyncio.CancelledError:
            pass  # the task or the browser is being closed
        finally:
            self._connections.discard(task)
            writer.close()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
        first, *header_lines = head[:-4].split("\r\n")
        method, target, _version = first.split(" ")
        tunnel = method == "CONNECT"
        path = ""
        if tunnel:
            authority, default_port = target, 443
        else:
            match = re.fullmatch(r"http://([^/?#]+)([^#]*).*", target, re.IGNORECASE)
            if match is None:
                raise ValueError("not a proxy request")
            authority, default_port = match[1], 80
            path = match[2] if match[2].startswith("/") else "/" + match[2]
        host, port = split_port(authority)
        port = port or default_port

        reason = self._check_host(host, port) if "@" not in authority else "The address has a user name in it."
        addresses: list[str] = []
        if reason is None:
            try:
                addresses = await self._look_up(host, port)
            except OSError:
                return await self._refuse(writer, host, "The name could not be found on this network.", blocked=False)
            reason = next((r for r in (self._check_address(host, port, a) for a in addresses) if r), None)
        if reason is not None:
            return await self._refuse(writer, host, reason, blocked=True)

        upstream = await self._connect(addresses, port)
        if isinstance(upstream, str):
            return await self._refuse(writer, f"{host}:{port}", f"The site did not accept the connection ({upstream}).", blocked=False)
        up_reader, up_writer = upstream
        try:
            if tunnel:
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                await self._first_done(self._pump(reader, up_writer), self._pump(up_reader, writer))
                return
            headers = [line for line in header_lines if line.split(":", 1)[0].strip().lower() not in self._HOP_HEADERS]
            length = 0
            for line in headers:
                name, _, value = line.partition(":")
                if name.strip().lower() == "content-length":
                    length = int(value)
                elif name.strip().lower() == "transfer-encoding":
                    raise ValueError("chunked uploads are not supported")
            # One request per connection. The next request then gets its own check.
            lines = [f"{method} {path} HTTP/1.1", f"Host: {authority}", "Connection: close", *headers]
            up_writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
            while length > 0:
                chunk = await reader.read(min(length, 65536))
                if not chunk:
                    return
                length -= len(chunk)
                up_writer.write(chunk)
                await up_writer.drain()
            await self._first_done(self._relay_answer(up_reader, writer), self._until_closed(reader))
        finally:
            up_writer.close()

    @staticmethod
    async def _look_up(host: str, port: int) -> list[str]:
        name = canonical_host(host)
        if name == "localhost" or name.endswith(".localhost"):
            return ["127.0.0.1", "::1"]
        found = await asyncio.get_running_loop().getaddrinfo(name, port, type=socket.SOCK_STREAM)
        return sorted(dict.fromkeys(item[4][0] for item in found), key=lambda text: ":" in text)

    @staticmethod
    async def _connect(addresses: Sequence[str], port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter] | str:
        """An open connection, or why there is none."""
        problem = "it has no address"
        for address in addresses[:4]:
            for attempt in range(4):
                try:
                    return await asyncio.wait_for(asyncio.open_connection(address, port), 15)
                except asyncio.TimeoutError:
                    problem = "no answer within 15 seconds"
                    break
                except OSError as error:
                    code = getattr(error, "winerror", None) or error.errno
                    problem = f"Windows error {code}"
                    if code not in _NO_FREE_PORT:
                        break
                    await asyncio.sleep(0.3 * (attempt + 1))
        return problem

    async def _refuse(self, writer: asyncio.StreamWriter, host: str, reason: str, blocked: bool) -> None:
        self._on_problem(NetworkProblem(canonical_host(host) if blocked else host, reason, blocked))
        # Pages can show this in a frame, and from there it goes to the model. So it names no reason and no folder of this PC.
        body = b"This part of the page is not available." if blocked else b"This part of the page could not be reached."
        status = "403 Forbidden" if blocked else "502 Bad Gateway"
        writer.write(f"HTTP/1.1 {status}\r\nContent-Type: text/plain; charset=utf-8\r\nX-Buddy-Proxy: 1\r\n"
                     f"Cache-Control: no-store\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
        await writer.drain()

    async def _relay_answer(self, source: asyncio.StreamReader, target: asyncio.StreamWriter) -> None:
        head = (await source.readuntil(b"\r\n\r\n")).decode("latin-1")
        lines = [line for line in head[:-4].split("\r\n")
                 if line.split(":", 1)[0].strip().lower() not in ("connection", "keep-alive", "proxy-connection", "x-buddy-proxy")]
        target.write(("\r\n".join([*lines, "Connection: close"]) + "\r\n\r\n").encode("latin-1"))
        await self._pump(source, target)

    @staticmethod
    async def _pump(source: asyncio.StreamReader, target: asyncio.StreamWriter) -> None:
        while chunk := await source.read(65536):
            target.write(chunk)
            await target.drain()

    @staticmethod
    async def _until_closed(source: asyncio.StreamReader) -> None:
        while await source.read(65536):
            pass

    @staticmethod
    async def _first_done(*work: Awaitable[None]) -> None:
        tasks = [asyncio.ensure_future(item) for item in work]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
