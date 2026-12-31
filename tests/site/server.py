"""The web server behind the browser tests. It serves tests/site and records every request."""

from __future__ import annotations

import os
import re
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs, urlsplit

SITE = Path(__file__).parent
QUIRKS = os.environ.get("BUDDY_TEST_QUIRKS") == "1"  # serve every page without a doctype, as old sites do


class SiteServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.requests: list[tuple[str, str, str]] = []  # method, host name, path
        self.bodies: list[str] = []
        self.pages: dict[str, str] = {}  # extra pages that a test adds, by path
        self.raw: dict[str, tuple[bytes, str]] = {}  # the same, sent exactly as they are: bytes and content type
        self.apps: dict[str, Callable[[_Handler, dict[str, str], dict[str, str]], tuple[int, list[tuple[str, str]], str]]] = {}
        self.cookies: list[tuple[str, str, str]] = []  # host with port, path and the cookies that came along
        self.gate = threading.Event()  # /gate answers when a test opens it
        self.streamed = 0  # bytes of /endless.bin sent so far
        self.port = self.server_port
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def seen(self, host: str, method: str | None = None) -> list[str]:
        return [path for verb, name, path in self.requests if name == host and method in (None, verb)]

    def handle_error(self, request: object, client_address: object) -> None:
        pass  # the browser drops connections when a page closes


class _Handler(BaseHTTPRequestHandler):
    server: SiteServer

    def log_message(self, *_args: object) -> None:
        pass

    def _answer(self, body: bytes, kind: str = "text/html; charset=utf-8", status: int = 200, **headers: str) -> None:
        if QUIRKS:
            body = re.sub(rb"(?i)^<!doctype html>", b"", body)
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _handle(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode()
        parts = urlsplit(self.path)
        query = {name: values[0] for name, values in parse_qs(parts.query).items()}
        self.server.requests.append((self.command, self.headers["Host"].rsplit(":", 1)[0], self.path))
        self.server.cookies.append((self.headers["Host"], parts.path, self.headers.get("Cookie") or ""))
        if body:
            self.server.bodies.append(body)
        if parts.path in self.server.apps:  # a small site with a memory: gets cookies and form, gives status, headers and page
            sent = {name.strip(): value for name, _, value in (item.partition("=") for item in (self.headers.get("Cookie") or "").split(";")) if name.strip()}
            status, headers, html = self.server.apps[parts.path](self, sent, {**query, **{name: values[0] for name, values in parse_qs(body).items()}})
            data = ("<!doctype html><meta charset=utf-8>" + html).encode()
            self.send_response(status)
            for name, value in [("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(data))), ("Cache-Control", "no-store"), *headers]:
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(data)
            return
        if parts.path == "/redirect":
            return self._answer(b"", status=int(query.get("code", 302)), Location=query["to"])
        if parts.path == "/slow":
            time.sleep(int(query["ms"]) / 1000)
            return self._answer(b"arrived", "text/plain")
        if parts.path == "/gate":
            self.server.gate.wait(60)
            return self._answer(b"arrived", "text/plain")
        if parts.path == "/submit":
            return self._answer(f"<title>Done</title><h1>Order received</h1><p>{body}</p>".encode())
        if parts.path == "/file.bin":
            return self._answer(b"\x00binary\x01" * 10, "application/octet-stream",
                                Content_Disposition='attachment; filename="..\\con.bin"')
        if parts.path == "/plain.txt":
            return self._answer(b"plain words", "text/plain")
        if parts.path == "/endless.bin":
            return self._stream()
        if parts.path in self.server.raw:
            return self._answer(*self.server.raw[parts.path])
        if parts.path in self.server.pages:
            return self._answer(("<!doctype html><meta charset=utf-8>" + self.server.pages[parts.path]).encode())
        if parts.path == "/blank":
            return self._answer(b"<!doctype html><title>Blank</title><p>blank page</p>")
        file = SITE / parts.path.lstrip("/")
        if self.command == "GET" and file.parent == SITE and file.is_file():
            return self._answer(file.read_bytes())
        self._answer(b"<h1>No such page</h1>", status=404)

    def _stream(self) -> None:
        """A download that never says its size and goes on for a long time."""
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Disposition", 'attachment; filename="endless.bin"')
        self.end_headers()
        for _turn in range(2000):
            self.wfile.write(b"x" * 65536)
            self.server.streamed += 65536
            time.sleep(0.02)

    do_GET = do_POST = do_PUT = do_OPTIONS = do_HEAD = _handle


class ConnectionCounter:
    """A port that only counts who connects."""

    def __init__(self) -> None:
        self.count = 0
        self._socket = socket.create_server(("127.0.0.1", 0))
        self.port = self._socket.getsockname()[1]
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        while True:
            try:
                connection, _address = self._socket.accept()
            except OSError:
                return
            self.count += 1
            connection.close()

    def close(self) -> None:
        self._socket.close()
