"""Speaks the Model Context Protocol (MCP) with one connector: a program on this PC, or an address.

Only tools are supported. Everything that a connector sends is foreign data. Buddy answers its questions for
the model, for folders or for user input with "not supported", because a connector may only answer.

There are two kinds of connectors. The modern one (2026-07-28) keeps no session: every request says for itself
which version it speaks. The older ones want to be greeted with "initialize". Buddy first asks "server/discover",
which only a modern one knows, and otherwise greets the old way. The kind holds as long as the connector runs.

A call is never sent twice by itself, since nobody knows what the first one did. That is stricter than the
protocol. There is one exception: a connector may ask for it, by answering "input_required" with a state to send
back. Not supported: input that a tool wants from the user, lasting subscriptions, taking up a broken stream again,
tasks, and the oldest way over HTTP with two addresses. Instead of a subscription, the list of tools is read again.
"""

from __future__ import annotations

import base64
import http.client
import itertools
import json
import math
import queue
import re
import socket
import ssl
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from . import __version__
from .processes import ProcessError, ProcessManager

if TYPE_CHECKING:
    from .processes import Connection

MODERN_VERSIONS = ("2026-07-28",)
ASKED_VERSION = "2025-11-25"  # of the older ones
KNOWN_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
MAX_MESSAGE = 2_000_000  # bytes; reading one holds up all of Buddy for a moment
MAX_WITH_PICTURES = 20_000_000  # a picture is one long text, which is read quickly
MAX_PER_MINUTE = 200_000_000
MAX_QUESTIONS = 8  # of an address, that wait for Buddy's answer
MAX_PAGES = 50
MAX_LISTED = 500
MAX_ROUNDS = 4  # how often one call is continued because the connector asked for it
START_SECONDS = 30.0
LIST_SECONDS = 30.0  # for the whole list of tools
CONNECT_SECONDS = 20.0
NOTE_SECONDS = 10.0  # for a message that has no answer
PROBE_SECONDS = 3.0  # so long a program may be silent about server/discover before it is greeted the old way as well
PROBE_ADDRESS_SECONDS = 10.0
_METHOD_NOT_FOUND = -32601
_HEADER_MISMATCH, _MISSING_CAPABILITY, _UNSUPPORTED_VERSION = -32020, -32021, -32022
_META = "io.modelcontextprotocol/"
_TOKEN = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]{1,100}")


class ConnectorError(Exception):
    """The connector failed. The message is safe to show. ``uncertain`` when a call may have had an effect."""

    def __init__(self, message: str, uncertain: bool = False) -> None:
        super().__init__(message)
        self.uncertain = uncertain


class Stopped(ConnectorError):
    """The user or a time limit ended the wait."""


class Ended(ConnectorError):
    """The program ended when it was asked which kind it is. Some old ones do that."""


class _Waiter:
    def __init__(self) -> None:
        self.done = threading.Event()
        self.answer: dict[str, Any] | None = None
        self.problem = ""
        self.status = 0  # of an HTTP answer
        self.forgotten = False

    def code(self) -> int | None:
        """The number of the error that came, if one came."""
        error = (self.answer or {}).get("error")
        code = error.get("code") if isinstance(error, dict) else None
        return code if isinstance(code, int) else None


def _whole(text: str) -> str:
    """Halves of characters cannot be sent on or saved."""
    return text if text.isascii() else text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


def repaired(value: Any) -> Any:
    """The same as strict JSON: no numbers without an end, and no halves of characters."""
    if isinstance(value, str):
        return _whole(value)
    if isinstance(value, float) and not math.isfinite(value):
        return "NaN" if value != value else "Infinity" if value > 0 else "-Infinity"
    if isinstance(value, dict):
        return {_whole(name): repaired(item) for name, item in value.items()}
    if isinstance(value, list):
        return [repaired(item) for item in value]
    return value


def _text_size(value: Any) -> int:
    """All text in an answer but the data of pictures."""
    if isinstance(value, str):
        return len(value)
    if isinstance(value, dict):
        picture = value.get("type") == "image"
        return sum(len(name) + (0 if picture and name == "data" else _text_size(item)) for name, item in value.items())
    return sum(map(_text_size, value)) if isinstance(value, list) else 0


def is_strict(value: Any) -> bool:
    return json.dumps(repaired(value)) == json.dumps(value)


class _Meter:
    """How much came in the last minute, roughly."""

    def __init__(self) -> None:
        self._start, self._count = time.monotonic(), 0

    def problem(self, size: int) -> str:
        now = time.monotonic()
        if now - self._start > 60:
            self._start, self._count = now, 0
        self._count += size
        return f"it sent more than {MAX_PER_MINUTE // 1_000_000} MB in one minute" if self._count > MAX_PER_MINUTE else ""


def too_large(data: bytes) -> str:
    """Why a message is not read, or "". What counts is how long Buddy would stand still while it reads."""
    if len(data) <= MAX_MESSAGE:
        return ""
    if len(data) > MAX_WITH_PICTURES:
        return f"it sent an answer of more than {MAX_WITH_PICTURES // 1_000_000} MB"
    if b'"image"' in data and sum(data.count(mark) for mark in (b"[", b"{", b",", b"\\")) < 100_000:
        return ""
    return f"it sent an answer of more than {MAX_MESSAGE // 1_000_000} MB"


_TOO_MANY = "it asked more questions than Buddy answers"


def _short(value: object, limit: int = 300) -> str:
    text = _whole(" ".join(str(value).split()))
    return text if len(text) <= limit else text[:limit] + "..."


def _own_answer(message: dict[str, Any]) -> dict[str, Any]:
    """Buddy's answer to a question of the connector."""
    if message.get("method") == "ping":
        return {"jsonrpc": "2.0", "id": message["id"], "result": {}}
    return {"jsonrpc": "2.0", "id": message["id"],
            "error": {"code": _METHOD_NOT_FOUND, "message": "Buddy does not support this."}}


def _messages(value: Any) -> Iterator[dict[str, Any]]:
    """One message, or a batch as version 2025-03-26 allows."""
    for item in value if isinstance(value, list) else [value]:
        if isinstance(item, dict):
            yield item


def header_value(text: str) -> str:
    """Text as an HTTP header may carry it. Everything unusual is wrapped, so no text can add a header."""
    if all(" " <= char <= "~" for char in text) and text == text.strip() and not text.startswith("=?base64?"):
        return text
    return f"=?base64?{base64.b64encode(text.encode('utf-8', 'replace')).decode('ascii')}?="


def header_marks(schema: Any) -> list[tuple[list[str], str]]:
    """The arguments that a modern connector wants to see as HTTP headers too: the way to each one, and its name.

    Raises ValueError with the reason when a mark breaks the rules. Such a tool must not be used over HTTP.
    """
    found: list[tuple[list[str], str]] = []
    waiting: list[tuple[Any, list[str], bool]] = [(schema, [], True)]  # a rule, the way to it, reached by properties only
    while waiting:
        rule, way, direct = waiting.pop()
        if isinstance(rule, list):
            waiting += [(item, way, False) for item in rule]
        if not isinstance(rule, dict):
            continue
        if "x-mcp-header" in rule:
            name, kind = rule["x-mcp-header"], rule.get("type")
            if not isinstance(name, str) or not _TOKEN.fullmatch(name):
                raise ValueError("it asks for a header with a name that is not allowed")
            if not direct or not way:
                raise ValueError("a header is asked for at a place where none can be")
            if kind not in ("integer", "string", "boolean"):
                raise ValueError("a header is asked for a value that is no text, whole number, or yes and no")
            if any(name.lower() == other.lower() for _, other in found):
                raise ValueError("two arguments ask for the same header")
            found.append((way, name))
        for key, item in rule.items():
            if key == "properties" and isinstance(item, dict):
                waiting += [(inner, [*way, str(argument)], direct) for argument, inner in item.items()]
            elif key in ("$defs", "definitions", "patternProperties", "dependentSchemas") and isinstance(item, dict):
                waiting += [(inner, way, False) for inner in item.values()]
            elif key not in ("default", "const", "enum", "examples"):  # those hold values, not rules
                waiting.append((item, way, False))
    return found


def argument_headers(marks: Sequence[Sequence[Any]], arguments: Mapping[str, Any]) -> dict[str, str]:
    """The headers for one call. Raises ConnectorError when a value cannot be sent."""
    headers = {}
    for way, name in marks:
        value: Any = arguments
        for step in way:
            value = value.get(step) if isinstance(value, dict) else None
        if value is None:
            continue
        if isinstance(value, bool):
            text = "true" if value else "false"
        elif isinstance(value, int) and abs(value) < 2 ** 53:
            text = str(value)
        elif isinstance(value, str):
            text = header_value(value)
        else:
            raise ConnectorError(f"The value of {_short('.'.join(way), 100)} cannot be sent to this connector.")
        if len(text) > 8_000:
            raise ConnectorError(f"The value of {_short('.'.join(way), 100)} is too long for this connector.")
        headers[f"Mcp-Param-{name}"] = text
    return headers


class Transport(ABC):
    """Carries messages. ``on_notice`` gets the name of each notification from the connector."""

    on_notice: Callable[[str], None] = staticmethod(lambda _method: None)
    modern = False
    version = ASKED_VERSION
    expired = False  # the other side forgot the session, which is no fault

    @abstractmethod
    def begin(self, message: dict[str, Any], headers: Mapping[str, str]) -> _Waiter:
        """Send a request without waiting. Raises ConnectorError when it cannot be sent."""

    @abstractmethod
    def forget(self, message: dict[str, Any], waiter: _Waiter) -> None:
        """Nobody waits for this answer any more."""

    @abstractmethod
    def tell(self, message: dict[str, Any], seconds: float = 0.0) -> None:
        """Send a notification. Problems are ignored. ``seconds``: wait so long at most until it has arrived."""

    @abstractmethod
    def close(self) -> None: ...

    @property
    @abstractmethod
    def alive(self) -> bool: ...

    def error_text(self) -> str:
        return ""


class ProgramTransport(Transport):
    """A program that Buddy starts. One message is one line on its standard input or output."""

    def __init__(self, processes: ProcessManager, argv: Sequence[str], cwd: str | Path, env: Mapping[str, str],
                 *, label: str, memory: int) -> None:
        self._waiting: dict[int, _Waiter] = {}
        self._lock = threading.Lock()
        self._buffer = bytearray()
        self._meter = _Meter()
        self._skipping = False  # the rest of a line that is too long
        self._problem = ""
        self._connection: Connection | None = None
        try:
            self._connection = processes.connect(argv, cwd, env, self._take, label=label, memory=memory)
        except ProcessError as exc:
            raise ConnectorError(str(exc)) from None

    @property
    def alive(self) -> bool:
        return self._connection is not None and self._connection.running and not self._problem

    def error_text(self) -> str:
        return self._connection.error_text() if self._connection else ""

    def close(self) -> None:
        self._fail("The connector was closed.")
        if self._connection is not None:
            self._connection.close()

    def begin(self, message: dict[str, Any], headers: Mapping[str, str]) -> _Waiter:
        waiter = _Waiter()
        with self._lock:
            if self._problem:
                raise ConnectorError(self._problem)
            self._waiting[message["id"]] = waiter
        try:
            self._send(message)
        except ConnectorError:
            self.forget(message, waiter)
            raise
        return waiter

    def forget(self, message: dict[str, Any], waiter: _Waiter) -> None:
        with self._lock:
            self._waiting.pop(message["id"], None)

    def tell(self, message: dict[str, Any], seconds: float = 0.0) -> None:
        try:
            self._send(message)
        except ConnectorError:
            pass

    def _send(self, message: dict[str, Any]) -> None:
        connection = self._connection
        if connection is None:
            raise ConnectorError("The connector does not run.")
        try:
            connection.write(json.dumps(message).encode("ascii") + b"\n")  # json escapes line breaks
        except ProcessError as exc:
            raise ConnectorError(f"The connector cannot be reached: {exc}") from None

    def _fail(self, problem: str) -> None:
        with self._lock:
            self._problem = self._problem or problem
            waiting = list(self._waiting.values())
        for waiter in waiting:
            waiter.problem = problem
            waiter.done.set()

    def _take(self, data: bytes) -> None:
        """Runs on the reading thread. It must never wait, or the program and Buddy could block each other."""
        if not data:
            return self._fail("The program of the connector ended.")
        if self._problem:
            return
        if problem := self._meter.problem(len(data)):
            return self._give_up(problem)
        if self._skipping:
            end = data.find(b"\n")
            if end < 0:
                return
            data, self._skipping = data[end + 1:], False
        start = len(self._buffer)
        self._buffer += data
        while (end := self._buffer.find(b"\n", start)) >= 0:
            line = bytes(self._buffer[:end])
            del self._buffer[:end + 1]
            start = 0
            if problem := too_large(line):
                self._refuse(line, problem)
            else:
                self._take_line(line)
            if self._problem:
                return
        if len(self._buffer) > MAX_WITH_PICTURES:
            self._refuse(bytes(self._buffer), too_large(self._buffer))
            self._buffer.clear()
            self._skipping = True

    def _refuse(self, line: bytes, problem: str) -> None:
        """An answer that is not read. Its call fails, and the program goes on."""
        ends = line[:200], line[-200:]
        numbers = {int(number) for part in ends for number in re.findall(rb'"id"\s*:\s*(\d{1,15})\b', part)}
        with self._lock:
            meant = [waiter for number, waiter in self._waiting.items() if number in numbers] or list(self._waiting.values())
        for waiter in meant:
            if not waiter.done.is_set():
                waiter.problem = f"The answer of the connector was not read: {problem}."
                waiter.done.set()

    def _give_up(self, problem: str) -> None:
        """End a program that does not behave. Not on this thread, which reads its output."""
        self._buffer.clear()
        self._fail(f"The connector was ended: {problem}.")
        if self._connection is not None:
            threading.Thread(target=self._connection.close, name="connector-end", daemon=True).start()

    def _take_line(self, line: bytes) -> None:
        try:
            value = json.loads(line)
        except (ValueError, RecursionError):
            return  # many programs print other text here as well, although they should not
        for message in _messages(value):
            if "method" in message:
                if "id" in message:
                    try:
                        self._send(_own_answer(message))  # does not wait: there is room for some answers
                    except ConnectorError:
                        return self._give_up(_TOO_MANY)
                else:
                    self.on_notice(str(message["method"]))
                continue
            number = message.get("id")
            with self._lock:
                waiter = self._waiting.get(number) if isinstance(number, int) else None
            if waiter is not None and not waiter.done.is_set():
                waiter.answer = message
                waiter.done.set()


class _Line:
    """One connection of an address, which any thread can end at any time."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._socket: socket.socket | None = None
        self._ended = False

    def open(self, connection: http.client.HTTPConnection, seconds: float | None) -> None:
        connection.connect()
        with self._lock:
            self._socket, ended = connection.sock, self._ended  # http.client drops its own reference during a stream
        if ended:
            raise OSError("it was ended")
        connection.sock.settimeout(seconds)

    @property
    def ended(self) -> bool:
        return self._ended

    def end(self) -> None:
        with self._lock:
            self._ended, sock = True, self._socket
        try:
            if sock is not None:
                socket.socket.shutdown(sock, socket.SHUT_RDWR)  # below any encryption, so that a reader wakes up
        except OSError:
            pass  # it is closed already


class AddressTransport(Transport):
    """The "streamable HTTP" form: every message is one POST, and the answer is JSON or a stream of events.

    One exact address. Redirects are errors, and the system proxy is not used. Each request has one thread, which ends
    with the request. Everything else that Buddy sends goes through one more thread, one message after the other.
    """

    def __init__(self, url: str, headers: Mapping[str, str], ca_file: Path | None) -> None:
        parts = urlsplit(url)
        self._host, self._port, self._secure = parts.hostname or "", parts.port, parts.scheme == "https"
        self._path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        self._headers = dict(headers)
        self._session: str | None = None
        self._lock = threading.Lock()
        self._lines: dict[_Waiter, _Line] = {}  # what is open now
        self._notes: queue.Queue[tuple[dict[str, Any], _Waiter]] = queue.Queue(MAX_QUESTIONS)
        self._noting = False
        self._meter = _Meter()
        self._closed = False
        self._context: ssl.SSLContext | None = None
        if self._secure:
            try:
                self._context = ssl.create_default_context()
                if ca_file:
                    self._context.load_verify_locations(cafile=str(ca_file))  # on top of those that Windows trusts
            except (OSError, ssl.SSLError) as exc:
                raise ConnectorError(f"The certificate file cannot be used: {exc}") from None

    @property
    def alive(self) -> bool:
        return not self._closed

    def close(self) -> None:
        with self._lock:
            session, self._session, self._closed = self._session, None, True
            lines = list(self._lines.values())
        for line in lines:
            line.end()
        if session and not self.expired:
            waiter = _Waiter()
            headers = {"Mcp-Session-Id": session}
            threading.Thread(target=self._exchange, args=("DELETE", None, waiter, None, headers), daemon=True).start()
            if not waiter.done.wait(2):
                self.forget({}, waiter)

    def begin(self, message: dict[str, Any], headers: Mapping[str, str]) -> _Waiter:
        waiter = _Waiter()
        threading.Thread(target=self._exchange, args=("POST", message, waiter, message["id"], headers),
                         name="connector-http", daemon=True).start()
        return waiter

    def forget(self, message: dict[str, Any], waiter: _Waiter) -> None:
        with self._lock:
            line = self._lines.pop(waiter, None)
            waiter.forgotten = True
        if line is not None and not waiter.done.is_set():
            line.end()  # a modern connector takes this as "cancel"

    def tell(self, message: dict[str, Any], seconds: float = 0.0) -> None:
        waiter = _Waiter()
        if self._note(message, waiter):
            waiter.done.wait(seconds)

    def _note(self, message: dict[str, Any], waiter: _Waiter) -> bool:
        """Line up a message that has no answer. False when too many wait already."""
        try:
            self._notes.put_nowait((message, waiter))
        except queue.Full:
            return False
        with self._lock:
            start, self._noting = not self._noting, True
        if start:
            threading.Thread(target=self._send_notes, name="connector-notes", daemon=True).start()
        return True

    def _send_notes(self) -> None:
        while not self._closed:
            try:
                message, waiter = self._notes.get(timeout=1)
            except queue.Empty:
                with self._lock:
                    if self._notes.empty():
                        self._noting = False
                        return
                continue
            self._exchange("POST", message, waiter, None, {})

    def _exchange(self, method: str, message: dict[str, Any] | None, waiter: _Waiter, wanted: int | None,
                  more: Mapping[str, str]) -> None:
        line = _Line()
        with self._lock:
            ended = waiter.forgotten or self._closed and method != "DELETE"
            if not ended:
                self._lines[waiter] = line
        try:
            if ended:
                raise OSError("the connector was closed")
            self._talk(method, message, waiter, line, wanted, more)
            if wanted is not None and waiter.answer is None and not waiter.problem:
                waiter.problem = "The connector sent no answer to the call."
        except Exception as exc:
            waiter.problem = "The call was stopped, because the connector was ended." if ended or line.ended else self._reason(exc)
        finally:
            with self._lock:
                self._lines.pop(waiter, None)
            waiter.done.set()

    @staticmethod
    def _reason(exc: Exception) -> str:
        if isinstance(exc, ConnectionRefusedError):
            return "The connector cannot be reached: nothing answers at its address."
        if isinstance(exc, ssl.SSLCertVerificationError):
            return f"The connector cannot be reached: its certificate is not trusted ({exc.verify_message})."
        return f"The connection to the connector failed: {_short(exc) or type(exc).__name__}"

    def _talk(self, method: str, message: dict[str, Any] | None, waiter: _Waiter,
              line: _Line, wanted: int | None, more: Mapping[str, str]) -> None:
        connection = http.client.HTTPSConnection(self._host, self._port, timeout=CONNECT_SECONDS, context=self._context) \
            if self._secure else http.client.HTTPConnection(self._host, self._port, timeout=CONNECT_SECONDS)
        try:
            line.open(connection, NOTE_SECONDS if wanted is None else None)  # whoever waits for an answer ends the line
            headers = {**more, **self._headers, "Accept": "application/json, text/event-stream", "User-Agent": "Buddy"}
            if message is not None:
                headers["Content-Type"] = "application/json"
            if self._session:
                headers["Mcp-Session-Id"] = self._session
            if message is None or message.get("method") != "initialize":
                headers["MCP-Protocol-Version"] = self.version
            if self.modern and message is not None and "method" in message:
                headers["Mcp-Method"] = message["method"]
            connection.request(method, self._path, None if message is None else json.dumps(message).encode("ascii"), headers)
            response = connection.getresponse()
            waiter.status = response.status
            if 300 <= response.status < 400:
                raise ValueError("the address leads somewhere else, and Buddy does not follow that")
            if response.status >= 400:
                return self._refused(response, waiter, wanted)
            session = response.getheader("Mcp-Session-Id")
            if session and message is not None and message.get("method") == "initialize" \
                    and re.fullmatch(r"[\x21-\x7e]{1,1000}", session):
                self._session = session
            if wanted is None:
                return
            kind = (response.getheader("Content-Type") or "").partition(";")[0].strip().lower()
            if kind == "text/event-stream":
                self._events(response, waiter, wanted)
            else:
                data = response.read(MAX_WITH_PICTURES + 1)
                if problem := too_large(data):
                    raise ValueError(problem)
                self._count(len(data))
                self._sort(json.loads(data), waiter, wanted)
        finally:
            connection.close()

    def _refused(self, response: http.client.HTTPResponse, waiter: _Waiter, wanted: int | None) -> None:
        """An error status. A connector may say in JSON what is wrong; that is an answer like any other."""
        if response.status == 404 and self._session and wanted is not None:
            self.expired = self._closed = True  # the next call starts a new session
            raise ValueError("the connector has forgotten the session")
        data = response.read(100_000)
        try:
            value = json.loads(data)
        except (ValueError, RecursionError):
            value = None
        if isinstance(value, dict) and isinstance(value.get("error"), dict) and value.get("id") in (None, wanted):
            waiter.answer = value
        else:
            raise ValueError(f"it answered with status {response.status}: {_short(data[:2_000].decode('utf-8', 'replace'))}")

    def _events(self, response: http.client.HTTPResponse, waiter: _Waiter, wanted: int) -> None:
        """Read events until the wanted answer comes."""
        lines: list[bytes] = []
        size = 0
        while waiter.answer is None:
            line = response.readline(MAX_WITH_PICTURES + 1)
            size += len(line)
            self._count(len(line))
            if size > MAX_WITH_PICTURES:
                raise ValueError(f"it sent an answer of more than {MAX_WITH_PICTURES // 1_000_000} MB")
            text = line.rstrip(b"\r\n")
            if text.startswith(b"data:"):
                lines.append(text[5:].removeprefix(b" "))
            elif not text and lines:
                data = b"\n".join(lines)
                if problem := too_large(data):
                    raise ValueError(problem)
                self._sort(json.loads(data), waiter, wanted)
                lines = []
            if not text:
                size = 0
            if not line:
                return

    def _count(self, size: int) -> None:
        if problem := self._meter.problem(size):
            self._closed = True
            raise ValueError(problem)

    def _sort(self, value: Any, waiter: _Waiter, wanted: int) -> None:
        for message in _messages(value):
            if "method" in message:
                if "id" in message:
                    if not self._note(_own_answer(message), _Waiter()):
                        self._closed = True
                        raise ValueError(_TOO_MANY)
                else:
                    self.on_notice(str(message["method"]))
            elif message.get("id") == wanted:
                waiter.answer = message


class Client:
    """One started connector."""

    def __init__(self, transport: Transport) -> None:
        self._transport = transport
        self._numbers = itertools.count(1)
        self.name = self.release = ""
        self.tools_changed = threading.Event()
        self.announces_changes = False  # else the list has to be read again now and then
        transport.on_notice = self._notice

    @property
    def alive(self) -> bool:
        return self._transport.alive

    @property
    def expired(self) -> bool:
        return self._transport.expired

    @property
    def modern(self) -> bool:
        return self._transport.modern

    @property
    def wants_headers(self) -> bool:
        """Whether some arguments have to be repeated as HTTP headers."""
        return self.modern and isinstance(self._transport, AddressTransport)

    def error_text(self) -> str:
        return self._transport.error_text()

    def close(self) -> None:
        self._transport.close()

    def _notice(self, method: str) -> None:
        if method == "notifications/tools/list_changed":
            self.tools_changed.set()

    # One request

    def _message(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if self.modern:
            params = {**params, "_meta": {f"{_META}protocolVersion": self._transport.version, f"{_META}clientCapabilities": {},
                                          f"{_META}clientInfo": {"name": "Buddy", "version": __version__}}}
        return {"jsonrpc": "2.0", "id": next(self._numbers), "method": method, "params": params}

    @staticmethod
    def _wait(waiters: Sequence[_Waiter], deadline: float, cancel: threading.Event | None) -> _Waiter | None:
        """The first that is done, or None when the time is up."""
        while True:
            for waiter in waiters:
                if waiter.done.is_set():
                    return waiter
            if cancel is not None and cancel.is_set():
                raise Stopped("The call was stopped.")
            if time.monotonic() > deadline:
                return None
            waiters[0].done.wait(0.05)

    def _exchange(self, method: str, params: dict[str, Any], deadline: float, cancel: threading.Event | None = None,
                  headers: Mapping[str, str] | None = None) -> _Waiter:
        """Send one request and wait for whatever answers it. Raises when nothing does."""
        message = self._message(method, params)
        waiter = self._transport.begin(message, headers or {})
        try:
            if self._wait([waiter], deadline, cancel) is None:
                raise Stopped("The connector did not answer in time.")
        except Stopped as exc:
            exc.uncertain = method == "tools/call"
            # The protocol forbids to cancel a greeting, and a modern connector on HTTP sees that the stream is closed.
            if method != "initialize" and not self.wants_headers:
                self._transport.tell({"jsonrpc": "2.0", "method": "notifications/cancelled",
                                      "params": {"requestId": message["id"], "reason": "stopped"}})
            raise
        finally:
            self._transport.forget(message, waiter)
        return waiter

    @staticmethod
    def _result(waiter: _Waiter) -> dict[str, Any]:
        if waiter.answer is None:
            sure = waiter.problem.startswith("The connector cannot be reached") or waiter.status == 404
            raise ConnectorError(waiter.problem, uncertain=not sure)
        error = waiter.answer.get("error")
        if error is not None:
            detail = error if isinstance(error, dict) else {}
            text = _short(detail.get("message") or "without a reason", 2_000)
            if waiter.code() in (_HEADER_MISMATCH, _MISSING_CAPABILITY, _UNSUPPORTED_VERSION):
                raise ConnectorError(f"The connector refused the request before it did anything: {text}")
            raise ConnectorError(f"The connector reports an error: {text}")
        result = waiter.answer.get("result")
        if not isinstance(result, dict):
            raise ConnectorError("The connector sent an answer that Buddy does not understand.", uncertain=True)
        return result

    # The beginning

    def start(self, seconds: float = START_SECONDS, cancel: threading.Event | None = None, probe: bool = True) -> None:
        """Find out which kind of connector this is, and greet an older one. Without ``probe`` it is an older one."""
        deadline = time.monotonic() + seconds
        if probe:
            find = self._probe_address if isinstance(self._transport, AddressTransport) else self._probe_program
            if find(deadline, cancel):
                return
        self._speak(None)
        self._greet(self._exchange("initialize", self._greeting(), deadline, cancel))

    def _speak(self, modern: str | None) -> None:
        self._transport.modern = modern is not None
        self._transport.version = modern or ASKED_VERSION

    @staticmethod
    def _greeting() -> dict[str, Any]:
        return {"protocolVersion": ASKED_VERSION, "capabilities": {}, "clientInfo": {"name": "Buddy", "version": __version__}}

    def _greet(self, waiter: _Waiter) -> None:
        """Take the answer to ``initialize``."""
        if waiter.answer is None and waiter.status in (400, 404, 405):
            raise ConnectorError(f"{waiter.problem} Perhaps it only speaks the old form of the protocol with two addresses, which "
                                 "Buddy does not support.")
        result = self._result(waiter)
        version = result.get("protocolVersion")
        if not isinstance(version, str) or not re.fullmatch(r"\d{4}-\d\d-\d\d", version):
            raise ConnectorError("The connector does not name a version of the protocol.")
        if version not in KNOWN_VERSIONS:
            raise self._other_versions([version])
        self._transport.version = version
        self._name(result.get("serverInfo"))
        capabilities = result.get("capabilities")
        tools = capabilities.get("tools") if isinstance(capabilities, dict) else None
        # Over HTTP the news would come on a stream of its own, which Buddy does not open.
        self.announces_changes = isinstance(tools, dict) and tools.get("listChanged") is True \
            and not isinstance(self._transport, AddressTransport)
        self._transport.tell({"jsonrpc": "2.0", "method": "notifications/initialized"}, seconds=5.0)  # before anything else

    @staticmethod
    def _other_versions(offered: Sequence[str]) -> ConnectorError:
        return ConnectorError("The connector speaks other versions of the protocol than this Buddy: "
                              f"{_short(', '.join(offered) or 'none', 200)}.")

    def _name(self, server: Any) -> None:
        if isinstance(server, dict):
            self.name, self.release = _short(server.get("name") or "", 100), _short(server.get("version") or "", 40)

    def _discovered(self, waiter: _Waiter) -> bool:
        """Take the answer to ``server/discover``. False when it comes from an older connector."""
        result = (waiter.answer or {}).get("result")
        if isinstance(result, dict) and isinstance(result.get("supportedVersions"), list):
            offered, meta = result["supportedVersions"], result.get("_meta")
            self._name(meta.get(f"{_META}serverInfo") if isinstance(meta, dict) else None)
        elif waiter.code() == _UNSUPPORTED_VERSION:
            data = (waiter.answer or {})["error"].get("data")
            offered = data.get("supported") if isinstance(data, dict) else None
        else:
            return False
        offered = [item for item in offered if isinstance(item, str)] if isinstance(offered, list) else []
        for version in MODERN_VERSIONS:
            if version in offered:
                self._speak(version)
                return True
        if any(version in offered for version in KNOWN_VERSIONS):
            return False
        raise self._other_versions(offered)

    def _probe_program(self, deadline: float, cancel: threading.Event | None) -> bool:
        """True when the connector is ready, False when it has to be greeted."""
        self._speak(MODERN_VERSIONS[0])
        question = self._message("server/discover", {})
        try:
            asked = self._transport.begin(question, {})
        except ConnectorError as exc:
            raise Ended(str(exc)) from None
        try:
            if self._wait([asked], min(deadline, time.monotonic() + PROBE_SECONDS), cancel) is not None:
                if asked.answer is None:
                    raise Ended(asked.problem)
                return self._discovered(asked)
            # Silent. It may be an old one that ignores the question, or one that only starts slowly. So it is greeted
            # as well, and the first useful answer decides.
            self._speak(None)
            greeting = self._message("initialize", self._greeting())
            greeted = self._transport.begin(greeting, {})
            try:
                waiting = [asked, greeted]
                while waiting and (done := self._wait(waiting, deadline, cancel)) is not None:
                    if done is asked and self._discovered(asked):
                        return True
                    if done is greeted and (greeted.answer or {}).get("result") is not None:
                        break
                    waiting.remove(done)
                if not greeted.done.is_set():
                    raise Stopped("The connector did not answer in time.")
                if greeted.answer is None:
                    raise Ended(greeted.problem)  # perhaps at the question, which it read late because it started slowly
                self._greet(greeted)
                return True
            finally:
                self._transport.forget(greeting, greeted)
        finally:
            self._transport.forget(question, asked)

    def _probe_address(self, deadline: float, cancel: threading.Event | None) -> bool:
        """True when the connector is modern, False when it has to be greeted."""
        self._speak(MODERN_VERSIONS[0])
        try:
            waiter = self._exchange("server/discover", {}, min(deadline, time.monotonic() + PROBE_ADDRESS_SECONDS), cancel)
        except Stopped:
            if cancel is not None and cancel.is_set():
                raise
            return False
        if waiter.answer is None and (waiter.status < 200 or 300 <= waiter.status < 400 or waiter.status in (401, 403, 407, 429)):
            self._result(waiter)  # it cannot be reached, or refuses this user: another greeting does not help
        if self._discovered(waiter):
            return True
        if waiter.code() in (_HEADER_MISMATCH, _MISSING_CAPABILITY):
            self._result(waiter)
        return waiter.status == 404 and waiter.code() == _METHOD_NOT_FOUND  # modern, but without this one method

    # Tools

    def list_tools(self, seconds: float | None = None, cancel: threading.Event | None = None) -> list[dict[str, Any]]:
        self.tools_changed.clear()
        try:
            return self._list_tools(time.monotonic() + (LIST_SECONDS if seconds is None else seconds), cancel)
        except ConnectorError:
            self.tools_changed.set()  # so that the next call does not trust the old list
            raise

    def _list_tools(self, deadline: float, cancel: threading.Event | None) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        params: dict[str, Any] = {}
        for _ in range(MAX_PAGES):
            result = self._result(self._exchange("tools/list", params, deadline, cancel))
            tools = result.get("tools")
            if not isinstance(tools, list) or result.get("resultType", "complete") != "complete":
                raise ConnectorError("The connector sent a list of tools that Buddy does not understand.")
            found += [tool for tool in tools if isinstance(tool, dict) and isinstance(tool.get("name"), str) and tool["name"]]
            if len(found) > MAX_LISTED:
                raise ConnectorError(f"The connector has more than {MAX_LISTED} tools.")
            following = result.get("nextCursor")
            if not isinstance(following, str):  # an empty text leads to a page like any other
                return found
            params = {"cursor": following}
        raise ConnectorError("The list of tools does not end.")

    def call(self, tool: str, arguments: dict[str, Any], seconds: float, cancel: threading.Event | None = None,
             marks: Sequence[Sequence[Any]] = ()) -> dict[str, Any]:
        """Call a tool once. Only a connector that asks for it gets the call again, with the state that it named."""
        deadline = time.monotonic() + seconds
        headers = {"Mcp-Name": header_value(tool), **argument_headers(marks, arguments)} if self.wants_headers else {}
        params: dict[str, Any] = {"name": tool, "arguments": arguments}
        for _ in range(MAX_ROUNDS + 1):
            waiter = self._exchange("tools/call", params, deadline, cancel, headers)
            if waiter.code() == _HEADER_MISMATCH:
                self.tools_changed.set()  # what Buddy knows is out of date; the next call looks first
            result = self._result(waiter)
            kind = result.get("resultType", "complete")
            if kind == "complete":
                try:
                    if _text_size(result) > MAX_MESSAGE:
                        raise ConnectorError(f"The answer of the connector was not read: it holds more than {MAX_MESSAGE // 1_000_000} MB of text.",
                                             uncertain=True)
                    return repaired(result)
                except RecursionError:
                    raise ConnectorError("The connector sent an answer that Buddy does not understand.", uncertain=True) from None
            if kind != "input_required":
                raise ConnectorError("The connector sent an answer that Buddy does not understand.", uncertain=True)
            if result.get("inputRequests") or "requestState" not in result or not is_strict(result["requestState"]):
                raise ConnectorError("The tool wants to ask you something in the middle of its work. Buddy does not support that, so "
                                     "the call was not finished.", uncertain=True)
            params = {**params, "requestState": result["requestState"]}
        raise ConnectorError(f"The connector wanted this call to be continued more than {MAX_ROUNDS} times.", uncertain=True)
