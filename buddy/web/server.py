"""The HTTP server behind Buddy's page: checks each request, then hands it to ``Api``."""

from __future__ import annotations

import gzip
import hashlib
import html
import json
import re
import secrets
import select
import socket
import ssl
import sys
import threading
import time
from dataclasses import dataclass
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, Callable, Iterator
from urllib.parse import parse_qsl, quote, unquote, urlsplit

from ..record import LogFailure, Record
from .api import RAW_PATHS, Api, ApiError, Reply, Request
from .auth import Auth, AuthError, Session, is_loopback, make_link
from .files import MAX_UPLOAD, WAIT_FOR_PLACE

if TYPE_CHECKING:
    from ..audit import AuditLog
    from ..config import Config
    from ..runner import Runner
    from ..store import Store

STATIC_DIR = Path(__file__).with_name("static")
STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".webmanifest": "application/manifest+json",
}
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; connect-src 'self'; "
        "manifest-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'; "
        "require-trusted-types-for 'script'; trusted-types 'none'"),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), usb=(), serial=(), payment=()",
}
PROOF_HEADER = "X-Buddy-Proof"  # the session's second secret; "none" without a session
ERROR_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Buddy</title><link rel="stylesheet" href="/static/app.css"></head>
<body><div class="gate"><div class="gate-card"><h1>Buddy</h1><p>{message}</p><p><a href="/">Open Buddy</a></p></div></div>
</body></html>
"""

MAX_BODY = 2 * 1024 * 1024  # a long note goes along twice: as it was, and as it is
BIND_ATTEMPTS = 20
NO_ADDRESS = (10047, 10049)  # this PC has no such address, for example because IPv6 is off
NEXT_HOME = "web.next_home"  # the name for the page's address at the next start, when an open page has to know it
HOME_NAME = re.compile(r"[0-9a-f]{32}\.localhost")
MAX_GUEST_BODY = 16 * 1024
# Three kinds of places, so that no number of strangers can block Stop everything. A new connection
# waits until its headers are here; when those places are full, the oldest one goes. A request without
# a session is a guest, and its connection is never kept. Signed-in connections have their own places.
MAX_WAITING = 60
MAX_GUESTS = 40
MAX_SIGNED_IN = 100
MAX_THREADS = 400
MAX_STREAMS_PER_SESSION = 4
FIRST_REQUEST_SECONDS = 10  # to send the request line and headers
GUEST_SOCKET_SECONDS = 5  # one read without any progress, the TLS handshake included
# Idle time of a signed-in connection. Long, because a flood of connections can use up every outgoing
# port of the computer. Then only a connection that is already open can still carry Stop everything.
KEEP_ALIVE_SECONDS = 300
BODY_SECONDS = 20
REPLY_SECONDS = 60
SOCKET_SECONDS = 20  # one read or write without any progress
CHUNK = 256 * 1024
CLEAN_EVERY = 3600.0  # for copies of files that never became part of a message
CLEAN_AFTER = 600.0  # after a start or a long sleep: first, open pages say which copies they still hold
STREAM_WAIT = 1.0  # how soon a stream notices that it must end
STREAM_PING = 15.0
CLOSE_SECONDS = 3.0
STREAM_AUTH_CHECK = 3.0


class WebServer(ThreadingHTTPServer):
    """One thread per connection, with limits on how many there are and how long they may take.

    It has up to three doors. The owner's two, 127.0.0.1 and ::1 on the same port, are always open and need no certificate,
    because nothing leaves the computer. So whoever sits at this PC is never locked out. The third, with a certificate, is
    for other computers and opens only when the settings name an address for it.

    The owner's page has a new random name at every start: http://<32 letters>.localhost:<port>. Browsers lead such
    names to this computer by themselves, without a proxy or a name server. Everything that a browser keeps belongs to an address:
    cached scripts, service workers, stored data. So whatever another program could leave there while it held the port
    never meets a page or a link of a later start. Both loopback addresses must be ours, since a browser may try either.
    """

    daemon_threads = True
    # On Windows SO_REUSEADDR would let another program take over the port.
    allow_reuse_address = False
    # Windows refuses connections when this queue is full, so it is as long as Windows allows.
    request_queue_size = socket.SOMAXCONN

    def __init__(self, config: "Config", store: "Store", runner: "Runner", audit: "AuditLog", *,
                 services: dict[str, Any] | None = None, probe: Callable[..., Any] | None = None,
                 restart: Callable[[], None] | None = None, quit: Callable[[], None] | None = None) -> None:
        self.host = host = config.web.host
        self.tls: ssl.SSLContext | None = None
        near = host == "localhost" or is_loopback(host)
        if config.web.tls_cert:
            self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            self.tls.minimum_version = ssl.TLSVersion.TLSv1_2
            self.tls.load_cert_chain(str(config.web.tls_cert), str(config.web.tls_key), password=lambda: "")
        elif not near:
            raise ValueError("The page can be opened to other computers only with a TLS certificate and key.")
        self.audit = audit = Record.of(audit, store)
        self.store = store
        self.auth = Auth(store, audit, config.web.session_hours)
        self.boot_id = secrets.token_hex(8)
        self.static = load_static(STATIC_DIR)
        self.api = Api(config, store, runner, audit, self.auth, services=services, probe=probe, restart=restart,
                       quit=quit, boot_id=self.boot_id)
        self._conn_lock = threading.Lock()
        self._conns: dict[socket.socket, _Connection] = {}  # oldest first
        self._serving = 0
        self._streams: dict[str, list[threading.Event]] = {}
        self.closing = threading.Event()
        self._clean_at = time.monotonic() + CLEAN_AFTER
        self._doors: list[_Door] = []
        # A certificate for this PC's own loopback address, which is rare, takes the port. The owner then gets another.
        self._far = (host, config.web.port) if self.tls else None
        super().__init__(("127.0.0.1", 0 if self.tls and near else config.web.port), Handler)
        self.port = int(self.server_address[1])
        self.far_hosts = self._allowed_hosts()
        self.auth.begin()
        name = store.get_setting(NEXT_HOME)
        store.set_setting(NEXT_HOME, None)
        self.api.home = self.home = home_url(name if isinstance(name, str) and HOME_NAME.fullmatch(name) else new_home_name(), self.port)

    # addresses

    def server_bind(self) -> None:
        # Right after a restart, connections of the old process can hold the port for a moment.
        # HTTPServer.server_bind looks the name up, which can hang on an offline network.
        for attempt in range(BIND_ATTEMPTS):
            try:
                self._open_doors()
                break
            except OSError:
                for door in self._doors:
                    door.sock.close()
                self._doors = []
                self.socket.close()
                if attempt == BIND_ATTEMPTS - 1:
                    raise
                self.socket = socket.socket(self.address_family, self.socket_type)
                time.sleep(0.25)
        self.server_address = self.socket.getsockname()
        self.server_name = "127.0.0.1"
        self.server_port = int(self.server_address[1])

    def _open_doors(self) -> None:
        _hold(self.socket, self.server_address)
        port = self.socket.getsockname()[1]
        try:
            self._doors.append(_Door(_hold(socket.socket(socket.AF_INET6), ("::1", port)), False))
        except OSError as error:
            if getattr(error, "winerror", None) not in NO_ADDRESS:
                raise  # another program answers there, and a browser could go to it
        if self._far:
            host, wanted = self._far
            family = socket.AF_INET6 if ":" in host else socket.AF_INET
            # "Every address" can stand beside our own loopback doors only when it is not exclusive.
            self._doors.append(_Door(_hold(socket.socket(family), (host, wanted), host not in ("0.0.0.0", "::")), True))

    def server_activate(self) -> None:
        super().server_activate()
        for door in self._doors:
            door.sock.listen(self.request_queue_size)

    @property
    def ports(self) -> set[int]:
        """Every port of the page."""
        return {self.port} | {int(door.sock.getsockname()[1]) for door in self._doors}

    @property
    def far_port(self) -> int:
        return next((int(door.sock.getsockname()[1]) for door in self._doors if door.secure), 0)

    def _allowed_hosts(self) -> frozenset[str]:
        """The names of the door for other computers. Any other name is a DNS rebinding attempt."""
        if self.tls is None:
            return frozenset()
        names = {"127.0.0.1", "localhost", "[::1]"}
        if self.host in ("0.0.0.0", "::"):
            own = socket.gethostname()
            names.add(own.lower())
            try:
                for info in socket.getaddrinfo(own, None):
                    address = str(info[4][0]).split("%")[0]
                    names.add(f"[{address}]" if ":" in address else address)
            except OSError:
                pass
        else:
            names.add(f"[{self.host}]" if ":" in self.host else self.host.lower())
        return frozenset({f"{name}:{self.far_port}" for name in names} | (names if self.far_port == 443 else set()))

    def knows(self, host: str, secure: bool) -> bool:
        """Whether ``host`` is one of our own names. The random names of earlier starts are too, for pages that are still open."""
        if secure:
            return host in self.far_hosts
        name, _, port = host.rpartition(":") if host.rpartition(":")[2].isdigit() else (host, "", "80")
        return port == str(self.port) and (name in ("127.0.0.1", "localhost", "[::1]") or HOME_NAME.fullmatch(name) is not None)

    @property
    def scheme(self) -> str:
        return "https" if self.tls else "http"

    @property
    def url(self) -> str:
        """The page's plain address on this computer. It opens nothing by itself: ``home`` and a link do."""
        return f"http://127.0.0.1:{self.port}/"

    def open_url(self, part: str = "open") -> str:
        """The address with a new one-time link, which signs in. ``part`` "password" leads to that part of Settings."""
        return make_link(self.store, self.home, part)

    def open_route(self, route: str) -> str:
        """The same, and the page then goes to ``route``, for example "/tasks/<id>"."""
        return f"{self.open_url()}&to={quote(route, safe='/')}"

    # connections

    def get_request(self) -> tuple[Any, Any]:
        sock, address = super().get_request()
        sock.settimeout(GUEST_SOCKET_SECONDS)
        return sock, address

    def serve_forever(self, poll_interval: float = 0.5) -> None:
        for door in self._doors:
            threading.Thread(target=self._serve_door, args=(door,), name="web-door", daemon=True).start()
        super().serve_forever(poll_interval)

    def _serve_door(self, door: "_Door") -> None:
        while not self.closing.is_set():
            try:
                if not select.select([door.sock], [], [], 0.5)[0]:
                    continue
                sock, address = door.sock.accept()
            except (OSError, ValueError):
                if self.closing.is_set():
                    return
                time.sleep(0.05)
                continue
            try:
                sock.settimeout(GUEST_SOCKET_SECONDS)
                if door.secure:
                    assert self.tls is not None
                    # The handshake runs in the connection's own thread, so a slow client cannot block others.
                    sock = self.tls.wrap_socket(sock, server_side=True, do_handshake_on_connect=False)
                if self.verify_request(sock, address):
                    self.process_request(sock, address)
                else:
                    self.shutdown_request(sock)
            except Exception:  # noqa: BLE001 - one connection must not close the door
                self.handle_error(sock, address)
                self.shutdown_request(sock)

    def shutdown(self) -> None:
        self.closing.set()
        super().shutdown()

    def verify_request(self, request: Any, client_address: Any) -> bool:
        """Let every new connection in, at the cost of the one that has kept us waiting longest."""
        dropped = None
        with self._conn_lock:
            if self._serving >= MAX_THREADS:
                return False
            waiting = [sock for sock, state in self._conns.items() if state.kind == WAITING]
            if len(waiting) >= MAX_WAITING:
                dropped = _least_useful(waiting)
                del self._conns[dropped]
            self._conns[request] = _Connection(time.monotonic() + FIRST_REQUEST_SECONDS)
        if dropped is not None:
            _hang_up(dropped)
        return True

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        with self._conn_lock:
            self._serving += 1
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self._conn_lock:
                self._serving -= 1

    def set_deadline(self, request: Any, seconds: float | None) -> None:
        with self._conn_lock:
            if request in self._conns:
                self._conns[request].until = None if seconds is None else time.monotonic() + seconds

    def admit(self, request: Any, kind: str) -> bool:
        """Give a connection whose headers are here one of the places of its kind. False when all are taken."""
        limit = MAX_SIGNED_IN if kind == SIGNED_IN else MAX_GUESTS
        with self._conn_lock:
            state = self._conns.get(request)
            if state is None:
                return False
            if state.kind != kind:
                if sum(1 for other in self._conns.values() if other.kind == kind) >= limit:
                    return False
                state.kind = kind
        if kind == SIGNED_IN:
            request.settimeout(SOCKET_SECONDS)
        return True

    def shutdown_request(self, request: Any) -> None:
        with self._conn_lock:
            self._conns.pop(request, None)
        super().shutdown_request(request)

    def service_actions(self) -> None:
        """Called about twice a second by ``serve_forever``: cut off clients that are too slow."""
        now = time.monotonic()
        with self._conn_lock:
            late = [sock for sock, state in self._conns.items() if state.until is not None and state.until < now]
        for sock in late:
            _hang_up(sock)
        if now >= self._clean_at:
            slept = now - self._clean_at > CLEAN_AFTER
            self._clean_at = now + (CLEAN_AFTER if slept else CLEAN_EVERY)
            if slept:
                return
            threading.Thread(target=self.api.files.clean, name="web-clean", daemon=True).start()

    def handle_error(self, request: Any, client_address: Any) -> None:
        error = sys.exc_info()[1]
        if not isinstance(error, (OSError, ssl.SSLError)) and request.fileno() != -1:
            self.audit.note("system", None, action="web_error", error=type(error).__name__)

    def server_close(self) -> None:
        self.closing.set()
        with self._conn_lock:
            open_now = list(self._conns)
        for sock in open_now:
            _hang_up(sock)
        for door in self._doors:
            door.sock.close()
        super().server_close()
        # A stream notices within STREAM_WAIT. Until then its thread may still read the database, which
        # the caller is about to close or copy.
        end = time.monotonic() + CLOSE_SECONDS
        while self._serving and time.monotonic() < end:
            time.sleep(0.02)

    # live updates

    def open_stream(self, session: Session) -> threading.Event:
        """Register a stream. A session's oldest one is told to stop when there are too many.

        Browsers allow about six connections per host, so forgotten tabs could block the page.
        """
        stop = threading.Event()
        with self._conn_lock:
            streams = self._streams.setdefault(session.key, [])
            streams.append(stop)
            while len(streams) > MAX_STREAMS_PER_SESSION:
                streams.pop(0).set()
        return stop

    def close_stream(self, session: Session, stop: threading.Event) -> None:
        with self._conn_lock:
            streams = self._streams.get(session.key, [])
            if stop in streams:
                streams.remove(stop)
            if not streams:
                self._streams.pop(session.key, None)


WAITING, GUEST, SIGNED_IN = "waiting", "guest", "signed in"


@dataclass
class _Door:
    sock: socket.socket
    secure: bool


def _hold(sock: socket.socket, address: tuple[Any, ...], exclusive: bool = True) -> socket.socket:
    """Take a port so that no other program can share it."""
    try:
        if exclusive:
            sock.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_EXCLUSIVEADDRUSE", socket.SO_REUSEADDR), 1)
        sock.bind(address)
    except OSError:
        sock.close()
        raise
    return sock


def new_home_name() -> str:
    return f"{secrets.token_hex(16)}.localhost"


def home_url(name: str, port: int) -> str:
    return f"http://{name}:{port}/"


@dataclass
class _Connection:
    until: float | None  # when to hang up; None while Buddy itself works on the reply
    kind: str = WAITING


def _least_useful(waiting: list[Any]) -> Any:
    """The oldest connection whose client has hung up or sent nothing, or else the oldest one."""
    try:
        with_data, _, _ = select.select(waiting, [], [], 0)
        useful = {sock for sock in with_data if socket.socket.recv(sock, 1, socket.MSG_PEEK)}
    except (OSError, ValueError):
        return waiting[0]
    return next((sock for sock in waiting if sock not in useful), waiting[0])


def _hang_up(sock: Any) -> None:
    """End a connection now, also one that another thread is waiting on.

    On Windows a waiting thread does not notice ``shutdown``, only that the handle is gone. The socket
    object lets go of the handle first, so that thread can never touch a later connection by mistake.
    """
    try:
        handle = sock.detach()
        if handle != -1:
            socket.close(handle)
    except (OSError, ValueError):
        pass


def load_static(folder: Path) -> dict[str, tuple[bytes, str, str]]:
    """Read every page file once. Requests are looked up here by exact name and never touch the disk."""
    files: dict[str, tuple[bytes, str, str]] = {}
    for path in sorted(folder.iterdir()):
        if path.is_file() and path.suffix in STATIC_TYPES:
            body = path.read_bytes()
            files[f"/static/{path.name}"] = (body, STATIC_TYPES[path.suffix],
                                             '"' + hashlib.sha256(body).hexdigest()[:32] + '"')
    if "/static/index.html" in files:
        files["/"] = files["/static/index.html"]
    return files


class Handler(BaseHTTPRequestHandler):
    server: WebServer
    protocol_version = "HTTP/1.1"
    server_version = "Buddy"
    sys_version = ""
    timeout = None  # the server sets it for each connection, by who is on the other side

    # connection

    @property
    def secure(self) -> bool:
        """True at the door for other computers."""
        return isinstance(self.request, ssl.SSLSocket)

    def setup(self) -> None:
        if isinstance(self.request, ssl.SSLSocket):
            self.request.do_handshake()
        super().setup()

    def handle(self) -> None:
        self.close_connection = True
        try:
            self.handle_one_request()
            while not self.close_connection:
                self.server.set_deadline(self.connection, KEEP_ALIVE_SECONDS)
                self.connection.settimeout(KEEP_ALIVE_SECONDS)  # admit() sets the short one again
                self.handle_one_request()
        except (OSError, ssl.SSLError, ValueError):
            self.close_connection = True

    def log_message(self, format: str, *args: Any) -> None:
        """Requests are not logged. Changes are recorded in the audit log by the code that makes them."""

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        # The default page repeats parts of the request.
        self.close_connection = True
        self._fail(code, "bad_request", "Buddy could not read that request.")

    # methods

    def do_GET(self) -> None:
        self._serve()

    def do_POST(self) -> None:
        self._serve()

    def _serve(self) -> None:
        self.server.set_deadline(self.connection, BODY_SECONDS)
        # Kept only after a signed-in request was read to its end: a refused one may leave its body
        # behind, which must never be taken for the next request.
        wants_to_stay, self.close_connection = not self.close_connection, True
        try:
            length = self._body_length()
            self._check_site()
            path = urlsplit(self.path).path
            session = self._session() if path.startswith("/api/") else None
            keep = session is not None and self.server.admit(self.connection, SIGNED_IN)
            # A signed-in request is served in any case. Without a place it only cannot keep the connection.
            if session is None and not self.server.admit(self.connection, GUEST):
                raise ApiError(503, "busy", "Buddy is busy. Try again in a moment.", retry_after=2)
            keep = keep and wants_to_stay
            if session is not None and self.command == "POST" and path in RAW_PATHS:
                self._take_file(path, length, session)
                return
            if length > (MAX_BODY if session else MAX_GUEST_BODY):
                raise ApiError(413, "too_large", "That is too long to send at once.")
            body = self._read_body(length)
            self.close_connection = not keep
            if path != "/" and self.headers.get("Sec-Fetch-Dest") == "document":
                raise ApiError(404, "not_found", "There is no page at this address.")
            if path.startswith("/api/"):
                self._serve_api(path, body, session)
            elif self.command == "GET":
                self._serve_static(path)
            else:
                self._fail(405, "bad_method", "That is not possible here.")
        except (ApiError, AuthError) as error:
            self._fail(error.status, error.code, error.message, getattr(error, "retry_after", 0),
                       getattr(error, "extra", None))
        except LogFailure as error:
            self._fail(503, "log_failed", self.server.audit.redact(str(error)))
        except (OSError, ssl.SSLError):
            raise
        except Exception as error:  # noqa: BLE001 - one bad request must not end the page
            reference = secrets.token_hex(4)
            self.server.audit.note("system", None, action="web_error", reference=reference,
                                   path=urlsplit(self.path).path[:200],
                                   error=self.server.audit.redact(f"{type(error).__name__}: {error}")[:500])
            self._fail(500, "internal", f"Something went wrong in Buddy. The activity log has it as {reference}.")

    def _body_length(self) -> int:
        lengths = self.headers.get_all("Content-Length") or []
        text = lengths[0].strip() if len(lengths) == 1 else ""
        plain = text.isascii() and text.isdigit() and len(text) <= 12
        if self.headers.get("Transfer-Encoding") or (lengths and not plain):
            raise ApiError(400, "bad_request", "Buddy could not read that request.")
        if not lengths and self.command == "POST":
            raise ApiError(411, "bad_request", "Buddy could not read that request.")
        return int(text or 0)

    def _read_body(self, length: int) -> bytes:
        body = self.rfile.read(length) if length else b""
        if len(body) != length:
            raise ConnectionError("the client closed early")
        return body

    def _take_file(self, path: str, length: int, session: Session) -> None:
        """One file, as it arrives. A large one never is in memory as a whole. The connection ends after it."""
        if length > RAW_PATHS[path]:
            left = length if length <= max(RAW_PATHS.values()) else 0
            while left and (chunk := self.rfile.read(min(CHUNK, left))):  # so that the browser gets to read the reason
                left -= len(chunk)
            raise ApiError(413, "file_too_big", f"This file can be at most {50 if RAW_PATHS[path] == MAX_UPLOAD else RAW_PATHS[path] // 1_000_000} MB.")
        if (self.headers.get_content_type() or "") != "application/octet-stream":
            raise ApiError(415, "bad_request", "Buddy could not read that request.")
        data = {name: unquote(self.headers.get(f"X-Buddy-{name}") or "", errors="replace") for name in ("name", "folder")}

        def chunks() -> Iterator[bytes]:
            left = length
            while left:
                self.server.set_deadline(self.connection, BODY_SECONDS)  # for each part, so a slow disk may take its time
                chunk = self.rfile.read(min(CHUNK, left))
                if not chunk:
                    raise ConnectionError("the client closed early")
                left -= len(chunk)
                yield chunk

        self.server.set_deadline(self.connection, BODY_SECONDS + WAIT_FOR_PLACE)
        api, arriving = self.server.api, chunks()
        route, args = api.match("POST", path)
        try:
            reply = api.call(route, args, Request({}, data, session, str(self.client_address[0]), "", arriving, length))
        except ApiError:
            for _ in arriving:  # a browser that is still sending would otherwise see a broken connection, and not the reason
                pass
            raise
        self._send_reply(reply)

    def _check_site(self) -> None:
        """Refuse other names for this server (DNS rebinding) and requests made by other sites."""
        hosts = self.headers.get_all("Host") or []
        host = hosts[0].strip().lower() if len(hosts) == 1 else ""
        if not self.server.knows(host, self.secure):
            raise ApiError(421, "wrong_host", "Open Buddy by its own address.")
        origins = self.headers.get_all("Origin") or []
        if origins:
            if len(origins) != 1 or origins[0].strip().lower() != f"{'https' if self.secure else 'http'}://{host}":
                raise ApiError(403, "wrong_origin", "Another site tried to use Buddy.")
        elif self.command != "GET":
            raise ApiError(403, "wrong_origin", "Another site tried to use Buddy.")
        site = self.headers.get("Sec-Fetch-Site")
        if site not in (None, "same-origin", "none") and urlsplit(self.path).path.startswith("/api/"):
            raise ApiError(403, "wrong_origin", "Another site tried to use Buddy.")

    # cookies

    def _cookie_name(self, kind: str) -> str:
        # The port is part of the name because cookies are shared by every port of a host.
        return f"__Host-buddy_{kind}_{self.server.far_port}" if self.secure else f"buddy_{kind}_{self.server.port}"

    def _cookies(self, kind: str) -> list[str]:
        name = self._cookie_name(kind)
        found = []
        for header in self.headers.get_all("Cookie") or []:
            for part in header.split(";"):
                key, _, value = part.strip().partition("=")
                if key == name and value:
                    found.append(value)
        return found

    def _set_cookie(self, kind: str, value: str, max_age: int) -> str:
        cookie: SimpleCookie = SimpleCookie()
        name = self._cookie_name(kind)
        cookie[name] = value
        cookie[name]["path"] = "/"
        cookie[name]["httponly"] = True
        cookie[name]["samesite"] = "Strict"
        cookie[name]["max-age"] = max_age
        if self.secure:
            cookie[name]["secure"] = True
        return cookie[name].OutputString()

    def _session(self) -> Session | None:
        """Both secrets are needed. With the cookie alone, a request is that of a stranger."""
        return self.server.auth.find_session(self._cookies("session"), self.headers.get(PROOF_HEADER))

    # API

    def _serve_api(self, path: str, body: bytes, session: Session | None) -> None:
        api = self.server.api
        route, args = api.match(self.command, path)
        if route.signed_in and session is None:
            raise ApiError(401, "signed_out", "Open Buddy with its shortcut.")
        data: dict[str, Any] = {}
        if self.command == "POST":
            # A page of another site cannot send this header without asking first, which is refused.
            if not self.headers.get(PROOF_HEADER):
                raise ApiError(403, "csrf", "This page is out of date. Reload it and try again.")
            if (self.headers.get_content_type() or "") != "application/json":
                raise ApiError(415, "bad_request", "Buddy could not read that request.")
            data = _parse_json(body)
        query = dict(parse_qsl(urlsplit(self.path).query, keep_blank_values=True, max_num_fields=20))
        self.server.set_deadline(self.connection, None)
        if path == "/api/events":
            assert session is not None
            self._stream(session, query)
            return
        self._send_reply(api.call(route, args, Request(
            query, data, session, str(self.client_address[0]), (self.headers.get("Origin") or "").strip().lower())))

    def _send_file(self, stream: BinaryIO, size: int, name: str) -> None:
        """Bytes to save. Whatever is in them, the browser gets no reason to show them as a page."""
        with stream:
            self.send_response(200)
            for header, value in {
                    **SECURITY_HEADERS, "Content-Type": "application/octet-stream", "Content-Length": str(size),
                    "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name, safe='')}", "Cache-Control": "no-store"}.items():
                self.send_header(header, value)
            if self.close_connection:
                self.send_header("Connection", "close")
            self.end_headers()
            left = size
            while left:
                self.server.set_deadline(self.connection, REPLY_SECONDS)
                chunk = stream.read(min(CHUNK, left))
                if not chunk:  # the file became shorter while it was read
                    self.close_connection = True
                    return
                self.wfile.write(chunk)
                left -= len(chunk)

    def _send_reply(self, reply: Reply) -> None:
        if reply.file is not None:
            self._send_file(*reply.file)
            return
        cookies = []
        if reply.session is not None:
            cookies.append(self._set_cookie("session", reply.session.token, int(self.server.auth.session_seconds)))
        elif reply.end_session:
            cookies.append(self._set_cookie("session", "", 0))
        self._send(reply.status, json.dumps(reply.body, ensure_ascii=False).encode("utf-8", "replace"),
                   "application/json; charset=utf-8", {"Cache-Control": "no-store"}, cookies)

    def _fail(self, status: int, code: str, message: str, retry_after: int = 0,
              extra: dict[str, Any] | None = None) -> None:
        sent = getattr(self, "headers", None)
        if sent is not None and "text/html" in (sent.get("Accept") or ""):
            # Somebody opened this address as a page. Its title must name Buddy like every other page's.
            page = ERROR_PAGE.format(message=html.escape(message)).encode("utf-8", "replace")
            self._send(status, page, STATIC_TYPES[".html"], {"Cache-Control": "no-store"})
            return
        body = json.dumps({"error": {"code": code, "message": message, **(extra or {}),
                                     **({"retry_after": retry_after} if retry_after else {})}}, ensure_ascii=False)
        headers = {"Cache-Control": "no-store"}
        if retry_after:
            headers["Retry-After"] = str(retry_after)
        self._send(status, body.encode("utf-8", "replace"), "application/json; charset=utf-8", headers)

    # replies

    def _serve_static(self, path: str) -> None:
        if path in ("/", "/static/index.html") and not self.secure and (
                self.headers.get("Host") or "").lower().startswith("localhost:"):
            # Another program can answer for the name "localhost" on IPv6. The browser keeps the part after #.
            self._send(302, b"", STATIC_TYPES[".html"], {"Location": self.server.url, "Cache-Control": "no-store"})
            return
        found = self.server.static.get(path)
        if found is None:
            raise ApiError(404, "not_found", "There is nothing at this address.")
        body, kind, tag = found
        headers = {"Cache-Control": "no-cache", "ETag": tag}
        if self.headers.get("If-None-Match") == tag:
            self._send(304, b"", kind, headers)
        else:
            self._send(200, body, kind, headers)

    def _send(self, status: int, body: bytes, kind: str, headers: dict[str, str], cookies: list[str] | None = None,
              ) -> None:
        self.server.set_deadline(self.connection, REPLY_SECONDS)
        # Never compressed together with a secret: only large replies, and the proof is in a small one.
        if len(body) > 4096 and status == 200 and "gzip" in (self.headers.get("Accept-Encoding") or ""):
            body = gzip.compress(body, 5)
            headers = {**headers, "Content-Encoding": "gzip", "Vary": "Accept-Encoding"}
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        for name, value in {**SECURITY_HEADERS, **headers}.items():
            self.send_header(name, value)
        for cookie in cookies or []:
            self.send_header("Set-Cookie", cookie)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if status != 304 and self.command != "HEAD":
            self.wfile.write(body)

    # live updates

    def _stream(self, session: Session, query: dict[str, str]) -> None:
        """Send events newer than the last one the page has, then keep sending new ones.

        Each event carries its number as the SSE id. A browser that reconnects sends the last
        id it saw, so nothing is skipped and nothing is sent twice.
        """
        after = _number(self.headers.get("Last-Event-ID")) or _number(query.get("after")) or 0
        api = self.server.api
        latest = self.server.store.last_event_seq()
        if after > latest:
            after = latest  # the data folder was replaced; "hello" makes the page load again
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        self.end_headers()
        stop = self.server.open_stream(session)
        page = query.get("page", "") if is_loopback(str(self.client_address[0])) else ""
        self.server.api.page_opened(page)
        try:
            self._event("hello", {"boot": self.server.boot_id, "seq": latest}, retry=2000)
            last_sent = last_check = time.monotonic()
            while not self.server.closing.is_set():
                if stop.is_set():
                    self._event("bye", {})
                    return
                now = time.monotonic()
                if now - last_check > STREAM_AUTH_CHECK:
                    last_check = now
                    if not self.server.auth.still_valid(session):
                        self._event("signed_out", {})
                        return
                events = self.server.store.events_after(after, limit=200)
                for event in events:
                    self._event(None, api.event(event), seq=event.seq)
                    after = event.seq
                if events:
                    last_sent = now
                    continue
                if now - last_sent > STREAM_PING:
                    self.wfile.write(b": still here\n\n")
                    last_sent = now
                self.server.store.wait_for_event(after, STREAM_WAIT)
        finally:
            self.server.api.page_closed(page)
            self.server.close_stream(session, stop)

    def _event(self, name: str | None, data: dict[str, Any], seq: int | None = None, retry: int | None = None) -> None:
        lines = []
        if retry is not None:
            lines.append(f"retry: {retry}")
        if name:
            lines.append(f"event: {name}")
        if seq is not None:
            lines.append(f"id: {seq}")
        # json.dumps escapes line breaks, so text from a task cannot start a new event.
        lines.append("data: " + json.dumps(data))
        self.wfile.write(("\n".join(lines) + "\n\n").encode())


def _number(text: str | None) -> int | None:
    if text and text.isascii() and text.isdigit() and len(text) < 18:
        return int(text)
    return None


def _parse_json(body: bytes) -> dict[str, Any]:
    try:
        data = json.loads(body or b"{}")
    except (ValueError, RecursionError):
        raise ApiError(400, "bad_request", "Buddy could not read that request.") from None
    if not isinstance(data, dict):
        raise ApiError(400, "bad_request", "Buddy could not read that request.")
    return data


def create_server(config: "Config", store: "Store", runner: "Runner", audit: "AuditLog", *,
                  services: dict[str, Any] | None = None, probe: Callable[..., Any] | None = None,
                  restart: Callable[[], None] | None = None, quit: Callable[[], None] | None = None) -> WebServer:
    """Make the server and take the port. The caller runs ``serve_forever``.

    ``services`` holds "processes" and "skills"; it defaults to ``runner.services``.
    ``probe`` runs the connection check. ``restart`` starts Buddy again with new settings.
    ``quit`` closes Buddy. Both return at once.
    """
    return WebServer(config, store, runner, audit, services=services, probe=probe, restart=restart, quit=quit)
