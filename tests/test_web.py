"""The web page's server: its own checks, the API, live updates, and opening the window.

No test opens a browser or writes a real shortcut.
"""

from __future__ import annotations

import contextlib
import gzip
import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import unicodedata
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any, Iterator
from unittest import mock
from urllib.parse import quote, urlsplit

from buddy.config import load_config, save_api_key
from buddy.policy import ALL_COMMANDS_KEY, all_commands
from buddy.record import LogFailure
from buddy.types import ApprovalKind, ApprovalStatus, CallState, Risk, Rule, RuleOffer, TaskStatus
from buddy.web import api as api_module
from buddy.web import auth as auth_module, launch, server as server_module
from buddy.web.auth import is_loopback, make_link, renewal_answer, set_password
from tests import web_demo

KEY = "sk-demo-0123456789abcdef"  # invented
NEW_PASSWORD = "copper meadow 7"  # invented


class Client:
    """Speaks HTTP to the demo server the way its page does."""

    def __init__(self, demo: web_demo.Demo, sign_in: bool = True) -> None:
        self.demo = demo
        self.renewal: Any = None
        self.port = demo.server.port
        self.origin = demo.server.home[:-1]
        self.window = secrets.token_hex(8)
        self.cookies: dict[str, str] = {}
        self.proof = "none"
        if sign_in:
            status, body = self.post("open", {"token": self.link(), "window": self.window})
            assert status == 200, body

    def link(self) -> str:
        """The token of a new one-time link, like the one that the shortcut opens."""
        return self.demo.server.open_url().partition("#open=")[2]

    def renew(self, renewal: dict[str, str], nonce: str | None = None, **changed: str) -> tuple[int, Any]:
        """What an open page does after a restart: it proves its key and goes to the address of the new start."""
        nonce, page = nonce or self.post("renew/ask")[1]["nonce"], secrets.token_urlsafe(32)
        parts = (self.origin, renewal["id"], nonce, page)
        status, body = self.post("renew", {"id": renewal["id"], "nonce": nonce, "page": page,
                                           "answer": renewal_answer(renewal["key"], "page", *parts), **changed})
        if status != 200:
            return status, body
        assert body == {"home": body["home"], "answer": renewal_answer(renewal["key"], "buddy", *parts, body["home"])}
        self.origin = body["home"][:-1]
        return self.post("open", {"token": renewal_answer(renewal["key"], "link", *parts), "window": self.window})

    def request(self, method: str, path: str, body: Any = None, headers: dict[str, str | None] | None = None,
                ) -> tuple[int, http.client.HTTPMessage, bytes]:
        sent: dict[str, str | None] = {"Cookie": self.cookie_header(), "Host": urlsplit(self.origin).netloc}
        if method == "POST":
            sent |= {"Origin": self.origin, "Content-Type": "application/json", "X-Buddy-CSRF": self.proof}
        sent["X-Buddy-Proof"] = self.proof
        sent |= headers or {}
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        try:
            data = body if isinstance(body, (bytes, type(None))) else json.dumps(body).encode()
            connection.request(method, path, data if method == "GET" else data or b"{}",
                               {name: value for name, value in sent.items() if value is not None})
            reply = connection.getresponse()
            content = reply.read()
        finally:
            connection.close()
        for cookie in reply.headers.get_all("Set-Cookie") or []:
            name, _, value = cookie.split(";")[0].partition("=")
            self.cookies[name] = value
        return reply.status, reply.headers, content

    def get(self, path: str, **headers: str) -> tuple[int, Any]:
        status, _, content = self.request("GET", f"/api/{path}", headers=dict(headers))
        return status, json.loads(content)

    def post(self, path: str, body: Any = None, headers: dict[str, str | None] | None = None) -> tuple[int, Any]:
        if path == "settings" and isinstance(body, dict) and "values" in body and "seen" not in body:
            body = {**body, "seen": self.get(path)[1].get("values", {})}  # like a page that has just been opened
        status, _, content = self.request("POST", f"/api/{path}", body or {}, headers)
        data = json.loads(content)
        if status == 200 and ("proof" in data or "csrf" in data):
            self.proof = data.get("proof") or data["csrf"]
            self.renewal = data.get("renewal")
        return status, data

    def change(self, place: str, **changes: Any) -> tuple[int, Any]:
        """Save a form that was opened just now. ``place`` is schedules/<id>, triggers/<id> or notes/<id>."""
        kind, one = place.split("/")
        found = next(item for item in self.get("schedules" if kind != "notes" else "notes")[1][kind] if item["id"] == one)
        return self.post(place, {**changes, "seen": found["form"]})

    def drop(self, place: str) -> tuple[int, Any]:
        """Delete what was shown just now."""
        kind, one = place.split("/")
        found = next(item for item in self.get("schedules" if kind != "notes" else "notes")[1][kind] if item["id"] == one)
        return self.post(f"{place}/delete", {"seen": found["form"]})

    def cookie_header(self) -> str:
        return "; ".join(f"{name}={value}" for name, value in self.cookies.items())


class DemoCase(unittest.TestCase):
    """Every test has its own temporary data folder and free port. No window or shortcut can be made."""

    stage = "empty"
    real_folder = False  # True: the first allowed folder exists, among the temporary ones. Otherwise it is only a name

    def setUp(self) -> None:
        for name in ("_start", "_open_default", "_write_link"):
            fake = mock.patch.object(launch, name, side_effect=AssertionError(f"{name} must not run in a test"))
            fake.start()
            self.addCleanup(fake.stop)
        folder = tempfile.TemporaryDirectory(prefix="buddy-web-", ignore_cleanup_errors=True)
        self.addCleanup(web_demo.gone, folder)
        self.folder = Path(folder.name).resolve()
        self.demo = web_demo.Demo(self.folder / "demo", self.stage, work=self.folder / "work" if self.real_folder else None)
        self.addCleanup(self.demo.close)
        self.addCleanup(self.nothing_was_made)
        self.store = self.demo.store
        self.server = self.demo.server

    def nothing_was_made(self) -> None:
        """Python makes a missing folder without a word. One that a user may really have must never come into being here."""
        for folder in (self.demo.made_up, *(item for item in self.demo.config.files.allowed if not item.is_relative_to(self.folder))):
            self.assertFalse(folder.exists(), f"{folder} is only a name for this test, and now it is there")

    def at(self, *names: str) -> str:
        """A place that is only a name."""
        return str(self.demo.made_up.joinpath(*names))

    def set_password(self, password: str = web_demo.PASSWORD) -> None:
        set_password(self.store, password, self.demo.audit)

    def restarted(self, config: Any = None) -> None:
        """Buddy ends and starts again with the same data and the same port."""
        self.server.shutdown()
        self.server.server_close()
        self.demo.server = self.server = server_module.create_server(config or self.demo.config, self.store, self.demo.runner,
                                                                     self.demo.audit, services=self.demo.services)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def another_program_on(self, address: str) -> socket.socket:
        """Holds Buddy's port at one address, as a program of another Windows account could."""
        sock = socket.socket(socket.AF_INET6 if ":" in address else socket.AF_INET)
        self.addCleanup(sock.close)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        sock.bind((address, self.server.port))
        sock.listen()
        return sock

    def raw(self, data: bytes, seconds: float = 10) -> bytes:
        with socket.create_connection(("127.0.0.1", self.server.port), timeout=seconds) as sock:
            sock.sendall(data)
            sock.shutdown(socket.SHUT_WR)
            reply = b""
            with contextlib.suppress(OSError):
                while piece := sock.recv(65536):
                    reply += piece
            return reply

    def waiting(self, kind: ApprovalKind = ApprovalKind.ACTION, offers: tuple[RuleOffer, ...] = (),
                detail: str = "full detail") -> Any:
        story = web_demo.Story(self.store, self.at("Work"))
        task = story.task("Do something")
        call, = story.ask(task, "", ("write_file", {"path": "a.txt"}))
        return self.store.create_approval(
            task.id, call.id, kind, "Write a.txt", detail, offers,
            TaskStatus.WAITING_INPUT if kind is ApprovalKind.QUESTION else TaskStatus.WAITING_APPROVAL, risk=Risk.WRITE)


# --- The server's own checks --------------------------------------------------


class RequestCheckTest(DemoCase):
    def test_a_restarted_buddy_can_be_told_from_the_old_one(self) -> None:
        """M5."""
        client = Client(self.demo, sign_in=False)
        first = client.get("session")[1]["boot"]
        self.server.shutdown()
        self.server.server_close()
        self.demo.server = self.server = server_module.create_server(self.demo.config, self.store, self.demo.runner,
                                                                     self.demo.audit, services=self.demo.services)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.assertEqual(len({first, client.get("session")[1]["boot"]}), 2)

    def test_the_page_is_always_opened_by_its_number(self) -> None:
        """L5: another program can answer for the name localhost on IPv6."""
        status, headers, _ = Client(self.demo, sign_in=False).request("GET", "/", headers={"Host": f"localhost:{self.server.port}"})
        self.assertEqual((status, headers["Location"]), (302, self.server.url))

    def test_a_door_for_other_computers_beside_the_owners(self) -> None:
        """F3: Buddy listens on the PC's own network address. The owner's shortcut must work as always.

        127.0.0.2 stands for that address here, so that nothing really opens to the network.
        """
        openssl = shutil.which("openssl") or r"C:\Program Files\Git\mingw64\bin\openssl.exe"
        if not Path(openssl).is_file():
            self.skipTest("openssl is not installed, so no throwaway certificate can be made")
        cert, key = self.folder / "c.pem", self.folder / "k.pem"
        subprocess.run([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key), "-out", str(cert),
                        "-days", "2", "-subj", "/CN=127.0.0.2", "-addext", "subjectAltName=IP:127.0.0.2"],
                       check=True, capture_output=True, stdin=subprocess.DEVNULL, timeout=30)
        for module in (server_module, api_module, auth_module):
            fake = mock.patch.object(module, "is_loopback", lambda address: address != "127.0.0.2" and is_loopback(address))
            fake.start()
            self.addCleanup(fake.stop)
        self.set_password()
        config = replace(self.demo.config, web=replace(self.demo.config.web, port=web_demo.free_port(), host="127.0.0.2", tls_cert=cert, tls_key=key))
        self.restarted(config)
        self.assertEqual((self.server.ports, self.server.far_port), ({config.web.port}, config.web.port), "the same port at both")
        owner = Client(self.demo)
        self.assertEqual((owner.get("state")[0], owner.renew(owner.renewal)[0]), (200, 200))
        far = f"127.0.0.2:{config.web.port}"
        stuck = [socket.create_connection(("127.0.0.2", config.web.port)) for _ in range(60)]

        def ask(method: str, path: str, body: Any = None, host: str = far, scheme: str = "https", **headers: str) -> tuple[int, Any, Any]:
            connection = http.client.HTTPSConnection("127.0.0.2", config.web.port, timeout=10, source_address=("127.0.0.2", 0),
                                                     context=ssl.create_default_context(cafile=str(cert)))
            sent = {"Host": host, "Origin": f"{scheme}://{host}", "Content-Type": "application/json", "X-Buddy-Proof": "none", **headers}
            connection.request(method, path, None if body is None else json.dumps(body), sent)
            reply = connection.getresponse()
            found = reply.status, json.loads(reply.read()), reply.headers
            connection.close()
            return found

        try:
            token = make_link(self.store, f"https://{far}/").partition("#open=")[2]
            self.assertEqual(ask("POST", "/api/open", {"token": token})[1]["error"]["code"], "link_local")
            status, body, headers = ask("POST", "/api/sign-in", {"password": web_demo.PASSWORD})
            self.assertEqual((status, body["renewal"]), (200, None))
            cookie = headers["Set-Cookie"]
            self.assertTrue(cookie.startswith("__Host-") and "Secure" in cookie, cookie)
            self.assertEqual(ask("GET", "/api/session", scheme="http")[0], 403)
            # The names of one door do not work at the other.
            self.assertEqual(ask("GET", "/api/session", host=urlsplit(self.server.home).netloc)[0], 421)
            self.assertEqual(owner.request("GET", "/api/session", headers={"Host": far})[0], 421)
            end = time.monotonic() + 12
            while self.server._serving and time.monotonic() < end:
                time.sleep(0.2)
            self.assertEqual(self.server._serving, 0, "clients that never finish the handshake are cut off")
        finally:
            for sock in stuck:
                sock.close()

    def test_a_certificate_for_this_pc_only(self) -> None:
        """Rare: then the certificate has the port of the settings, and the owner gets another one."""
        with mock.patch.object(ssl.SSLContext, "load_cert_chain"):
            config = replace(self.demo.config, web=replace(self.demo.config.web, port=web_demo.free_port(), tls_cert=Path("c"), tls_key=Path("k")))
            self.restarted(config)
        self.assertEqual(self.server.far_port, config.web.port)
        self.assertNotEqual(self.server.port, config.web.port)
        self.assertEqual(Client(self.demo).get("state")[0], 200)

    def test_other_host_names_are_refused(self) -> None:
        client = Client(self.demo)
        for host in ("evil.example", f"evil.example:{client.port}", "127.0.0.1", f"127.0.0.1:{client.port + 1}",
                     f"127.0.0.1.evil.example:{client.port}", f"localhost.:{client.port}", ""):
            for path in ("/", "/api/state", "/static/app.js"):
                status, _, content = client.request("GET", path, headers={"Host": host})
                self.assertEqual(status, 421, (host, path))
                self.assertNotIn(b"evil", content)
        for host in (f"localhost:{client.port}", f"LOCALHOST:{client.port}", f"[::1]:{client.port}"):
            self.assertEqual(client.request("GET", "/api/session", headers={"Host": host})[0], 200)
        twice = f"GET / HTTP/1.1\r\nHost: 127.0.0.1:{client.port}\r\nHost: evil.example\r\n\r\n".encode()
        self.assertIn(b" 421 ", self.raw(twice).split(b"\r\n")[0])
        self.assertIn(b" 421 ", self.raw(b"GET / HTTP/1.1\r\n\r\n").split(b"\r\n")[0])

    def test_requests_from_other_sites_are_refused(self) -> None:
        client = Client(self.demo)
        for origin in ("http://evil.example", "null", f"http://127.0.0.1:{client.port + 1}",
                       f"https://127.0.0.1:{client.port}", f"http://localhost:{client.port}", None):
            self.assertEqual(client.post("stop-all", headers={"Origin": origin})[0], 403, origin)
        self.assertFalse(self.demo.runner.paused)
        self.assertEqual(client.get("state", Origin="http://evil.example")[0], 403)
        for site in ("cross-site", "same-site"):
            self.assertEqual(client.get("state", **{"Sec-Fetch-Site": site})[0], 403)
        self.assertEqual(client.get("state", **{"Sec-Fetch-Site": "same-origin"})[0], 200)

    def test_every_request_needs_both_secrets(self) -> None:
        client, stranger = Client(self.demo), Client(self.demo, sign_in=False)
        open_routes = []
        for route in self.server.api._routes:
            path = re.sub(r"\([^)]*\)", "0" * 16, route.pattern.pattern.replace("([0-9]{1,3})", "0").replace("([0-9a-f]{32})", "0" * 32))
            if not route.signed_in:
                open_routes.append(path)
                continue
            self.assertEqual(stranger.request(route.method, path)[0], 401, path)
            for wrong in (None, "", "none", "0" * 64, "A" * 43):
                self.assertEqual(client.request(route.method, path, {}, {"X-Buddy-Proof": wrong})[0], 401, path)
        self.assertEqual(sorted(open_routes), ["/api/open", "/api/page-started", "/api/renew", "/api/renew/ask", "/api/session", "/api/sign-in"])

    def test_sign_in_needs_the_custom_header_and_json(self) -> None:
        stranger = Client(self.demo, sign_in=False)
        for path, body in (("sign-in", {"password": "x"}), ("open", {"token": stranger.link()}), ("renew", {}), ("renew/ask", {})):
            self.assertEqual(stranger.post(path, body, {"X-Buddy-Proof": None})[0], 403)
            for kind in ("text/plain", "application/x-www-form-urlencoded", None):
                self.assertEqual(stranger.post(path, body, {"Content-Type": kind})[0], 415)
            for origin in ("http://evil.example", "null", None):
                self.assertEqual(stranger.post(path, body, {"Origin": origin})[0], 403)

    def test_security_headers_are_on_every_reply(self) -> None:
        client = Client(self.demo)
        for method, path in (("GET", "/"), ("GET", "/static/app.js"), ("GET", "/api/state"), ("GET", "/nothing"),
                             ("GET", "/api/nothing"), ("POST", "/api/tasks")):
            _, headers, _ = client.request(method, path)
            policy = headers["Content-Security-Policy"]
            self.assertIn("script-src 'self';", policy)
            self.assertIn("default-src 'none'", policy)
            self.assertNotIn("unsafe", policy)
            self.assertIn("frame-ancestors 'none'", policy)
            self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
            self.assertEqual(headers["Referrer-Policy"], "no-referrer")
            self.assertEqual(headers["Cache-Control"], "no-store" if "/api/" in path or path == "/nothing" else "no-cache")
            self.assertNotIn("Python", headers["Server"])
            self.assertIsNone(headers["Access-Control-Allow-Origin"])

    def test_page_files_have_no_inline_code_and_no_other_sites(self) -> None:
        for path in server_module.STATIC_DIR.iterdir():
            if path.suffix not in (".html", ".js", ".css", ".svg", ".webmanifest"):
                continue
            text = path.read_text("utf-8")
            if path.suffix == ".html":
                self.assertNotRegex(text, r"<script(?![^>]*\ssrc=)|\son\w+=|\sstyle=|<style")
            if path.suffix == ".js":
                self.assertNotRegex(text, r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|\beval\(|new Function"
                                          r"|DOMParser|createContextualFragment|srcdoc", path.name)
            links = set(re.findall(r"https?://[\w.-]+", text)) - {"http://www.w3.org", "https://models.example", "https://tools.example"}  # examples in fields, never opened
            self.assertEqual(links, set(), path.name)

    def test_every_function_of_another_module_is_imported(self) -> None:
        """A missing import shows only when that line runs, for example in an error that no other test makes."""
        texts = {path.name: path.read_text("utf-8") for path in server_module.STATIC_DIR.glob("*.js")}
        exported = {name for text in texts.values() for name in re.findall(r"^export (?:async )?(?:function|const) (\w+)", text, re.MULTILINE)}
        for file, text in texts.items():
            known = set(re.findall(r"\w+", " ".join(re.findall(r"^import \{([^}]*)\}", text, re.MULTILINE))))
            known |= set(re.findall(r"\b(?:function|const|let|class)\s+(\w+)", text)) | set(re.findall(r"\w+", " ".join(re.findall(r"\b(?:const|let)\s*[\[{]([^\]}]*)[\]}]\s*=", text))))
            known |= set(re.findall(r"\w+", " ".join(re.findall(r"\(([^()]*)\)\s*=>", text)))) | set(re.findall(r"\b(\w+)\s*=>", text)) | set(re.findall(r"\w+", " ".join(re.findall(r"function \w*\(([^)]*)\)", text))))
            plain = re.sub(r'"(?:[^"\\\n]|\\.)*"|//[^\n]*|/\*.*?\*/', "", text, flags=re.DOTALL)
            used = set(re.findall(r"(?<![\w.])(\w+)\((?![^()]*\)\s*\{)", plain)) & exported  # "name(a) {" is a method, and no call
            self.assertEqual(sorted(used - known), [], file)

    def test_every_text_key_used_by_the_page_exists(self) -> None:
        table = (server_module.STATIC_DIR / "strings.js").read_text("utf-8")
        known = set(re.findall(r'^  "([^"]+)":', table, re.MULTILINE))
        for path in server_module.STATIC_DIR.glob("*.js"):
            text = path.read_text("utf-8")
            for key in re.findall(r'\bt\("([^"]+)"', text):
                self.assertIn(key, known, path.name)
            for start in re.findall(r"\bt\(`([a-z.]+\.)\$\{", text):
                self.assertTrue(any(key.startswith(start) for key in known), (path.name, start))

    def test_every_page_title_names_buddy(self) -> None:
        """The desktop tools know Buddy's own window by its title and refuse to act on it."""
        table = (server_module.STATIC_DIR / "strings.js").read_text("utf-8")
        self.assertIn('"app": "Buddy",', table)
        found = 0
        for path in server_module.STATIC_DIR.glob("*.js"):
            for value in re.findall(r"document\.title\s*=\s*([^;]+);", path.read_text("utf-8")):
                found += 1
                self.assertIn('t("app")', value, path.name)
        self.assertGreaterEqual(found, 2)
        client = Client(self.demo)
        page = {"Accept": "text/html,*/*", "Sec-Fetch-Dest": "document"}
        for path, headers, status in (("/", page, 200), ("/nothing", page, 404), ("/api/state", page, 404),
                                      ("/static/icon.svg", page, 404), ("/api/nothing", {"Accept": "text/html"}, 404),
                                      ("/", page | {"Host": "evil.example"}, 421)):
            got, _, content = client.request("GET", path, headers=headers)
            self.assertEqual(got, status, path)
            self.assertRegex(content.decode(), r"<title>[^<]*Buddy[^<]*</title>", path)

    def test_hidden_characters_are_all_covered(self) -> None:
        """L7: every invisible or direction character of Unicode has its place in the page's strict check."""
        script = (server_module.STATIC_DIR / "dom.js").read_text("utf-8")
        found = re.search(r"const HIDDEN = (.*?);", script, re.DOTALL)
        body = "".join(re.findall(r'"([^"]*)"', found.group(1))).replace("\\\\", "\\")
        strict = re.compile("[" + re.sub(r"\\u\{([0-9A-Fa-f]+)\}", lambda hit: "\\U%08X" % int(hit.group(1), 16), body) + "]")
        missed = [f"U+{code:04X}" for code in range(0x110000)
                  if unicodedata.category(chr(code)) in ("Cf", "Zs", "Zl", "Zp") and code != 32 and not strict.match(chr(code))]
        self.assertEqual(missed, [])
        for letter in "\u0131\u0130\u015f\u015e\u011f\u011e\u00fc\u00dc\u00f6\u00d6\u00e7\u00c7\u00e2":
            self.assertIsNone(strict.match(letter), "Turkish letters are ordinary text")

    def test_no_pattern_of_the_page_can_be_made_slow(self) -> None:
        """M4: every pattern is tried on hostile lines. Doubling the line may not take four times as long."""
        patterns = set()
        for path in server_module.STATIC_DIR.glob("*.js"):
            for literal in re.findall(r"(?<![\w)\]*/])/((?![*/])(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\n\[])+)/[a-z]*(?=[\s.,;)\]])", path.read_text("utf-8")):
                if "\\p{" not in literal and "\\u{" not in literal:
                    patterns.add(literal)
        self.assertGreater(len(patterns), 10)
        lines = [lambda n: "# a" + " " * n + "b", lambda n: " " * n + "x-", lambda n: "- " * n + "x", lambda n: "|-" * n + "x",
                 lambda n: "\n" * n + "x", lambda n: "a" * n + "!", lambda n: ".,;:" * n + "x", lambda n: "/a" * n + "\n",
                 lambda n: "1," * n + "x", lambda n: "\t \n" * n + "x"]
        tried = 0
        for literal in sorted(patterns):
            try:
                pattern = re.compile(literal)
            except re.error:
                continue  # not a pattern but a division or a piece of a string
            tried += 1
            for number, line in enumerate(lines):
                began = time.perf_counter()
                for _ in pattern.finditer(line(4000)):
                    pass
                self.assertLess(time.perf_counter() - began, 0.1, (literal, number))
        self.assertGreater(tried, 20)

    def test_every_state_and_reason_has_its_text(self) -> None:
        """L3: keys that are put together at run time."""
        table = (server_module.STATIC_DIR / "strings.js").read_text("utf-8")
        known = set(re.findall(r'^  "([^"]+)":', table, re.MULTILINE))
        source = Path(api_module.__file__).read_text("utf-8")
        reasons = re.findall(r'^        "(\w+)": ', source.split("    checks = {")[1].split("\n    }")[0], re.MULTILINE)
        self.assertGreater(len(reasons), 12)
        needed = {f"weaker.{name}" for name in reasons}
        needed |= {f"state.{status.value}" for status in TaskStatus}
        needed |= {f"step.you.{status.value}" for status in ApprovalStatus if status is not ApprovalStatus.PENDING}
        needed |= {f"ask.{risk.value}" for risk in Risk}
        needed |= {f"rules.{match}" for match in ("exact", "prefix", "folder", "host", "any")}
        needed |= {f"skills.{state}" for state in ("new", "changed", "approved", "broken")}
        needed |= {f"size.{name}" for name in self.demo.runner.data_usage() if name != "total"}
        needed |= {f"up.{name}" for name in ("self_edit", "package")}
        self.assertEqual(sorted(needed - known), [])

    def test_static_files_cannot_reach_other_files(self) -> None:
        client = Client(self.demo)
        for path in ("/static/../server.py", "/static/..%2fserver.py", "/static/%2e%2e/server.py", "/static/..\\server.py",
                     "/static//app.js", "/static/app.js::$DATA", "/static/APP.JS", "/static/", "/static", "//etc/hosts",
                     "/server.py", "/static/C:/Windows/win.ini", "/static/app.js%00.css", "/static/app.js/"):
            self.assertEqual(client.request("GET", path)[0], 404, path)
        status, headers, content = client.request("GET", "/static/app.js")
        self.assertEqual((status, headers["Content-Type"]), (200, "text/javascript; charset=utf-8"))
        self.assertEqual(client.request("GET", "/static/app.js", headers={"If-None-Match": headers["ETag"]})[0], 304)
        packed = client.request("GET", "/static/app.js", headers={"Accept-Encoding": "gzip"})[2]
        self.assertEqual(gzip.decompress(packed), content)

    def test_bad_requests_get_a_plain_refusal(self) -> None:
        client = Client(self.demo)
        for body in (b"[]", b"{", b"\xff", b"[" * 100000, b'"x"'):
            self.assertEqual(client.request("POST", "/api/tasks", body)[0], 400)
        self.assertEqual(client.request("PUT", "/api/tasks")[0], 501)
        self.assertEqual(client.request("POST", "/")[0], 405)
        self.assertEqual(client.request("POST", "/api/state")[0], 405)
        head = f"POST /api/sign-in HTTP/1.1\r\nHost: 127.0.0.1:{client.port}\r\nOrigin: {self.server.url[:-1]}\r\n"
        for lines, code in (("Transfer-Encoding: chunked\r\n", b"400"), ("Content-Length: 2\r\nContent-Length: 3\r\n", b"400"),
                            ("Content-Length: -5\r\n", b"400"), ("Content-Length: +2\r\n", b"400"), ("", b"411"),
                            (f"Content-Length: {server_module.MAX_GUEST_BODY + 1}\r\n", b"413")):
            reply = self.raw(f"{head}{lines}\r\n".encode())
            self.assertEqual(reply.split(b" ")[1:2], [code], lines)
            self.assertEqual(reply.count(b"HTTP/1.1"), 1, "the rest must not be read as a second request")
        self.assertNotIn(b"<script>", self.raw(b"GET /<script> HTTP/9.9\r\n\r\n"))

    def test_the_rest_of_a_refused_request_is_not_a_new_request(self) -> None:
        client = Client(self.demo)
        inner = (f"POST /api/stop-all HTTP/1.1\r\nHost: 127.0.0.1:{client.port}\r\nOrigin: {client.origin}\r\n"
                 f"Cookie: {client.cookie_header()}\r\nX-Buddy-Proof: {client.proof}\r\n"
                 "Content-Type: application/json\r\nContent-Length: 2\r\n\r\n{}")
        for origin in ("http://evil.example", None):
            outer = (f"POST /api/sign-in HTTP/1.1\r\nHost: 127.0.0.1:{client.port}\r\n"
                     + (f"Origin: {origin}\r\n" if origin else "") + f"Content-Length: {len(inner)}\r\n\r\n{inner}")
            self.assertLessEqual(self.raw(outer.encode()).count(b"HTTP/1.1 "), 1)
            self.assertFalse(self.demo.runner.paused)

    def test_an_unexpected_error_shows_no_detail(self) -> None:
        client = Client(self.demo)
        with mock.patch.object(self.store, "list_rules", side_effect=RuntimeError("secret path C:\\private")):
            status, body = client.get("rules")
        self.assertEqual(status, 500)
        self.assertNotIn("private", json.dumps(body))

    def test_slow_clients_are_cut_off(self) -> None:
        with (mock.patch.object(server_module, "FIRST_REQUEST_SECONDS", 1), mock.patch.object(server_module, "BODY_SECONDS", 1)):
            head = f"POST /api/sign-in HTTP/1.1\r\nHost: 127.0.0.1:{self.server.port}\r\nContent-Length: 1000\r\n"
            for start in (b"GET / HT", f"{head}\r\n".encode(), f"{head}Origin: {self.server.url[:-1]}\r\n\r\n".encode()):
                with socket.create_connection(("127.0.0.1", self.server.port), timeout=10) as sock:
                    sock.sendall(start)
                    began, ended = time.monotonic(), False
                    while time.monotonic() - began < 6 and not ended:
                        try:  # one byte now and then keeps an ordinary socket timeout from ever firing
                            sock.sendall(b"x")
                            sock.settimeout(0.2)
                            ended = sock.recv(100) == b""
                        except TimeoutError:
                            continue
                        except OSError:
                            ended = True
                    self.assertTrue(ended, start[:20])

    def test_many_connections_are_limited_and_the_page_recovers(self) -> None:
        with mock.patch.object(server_module, "MAX_WAITING", 10, create=True):
            idle = [socket.create_connection(("127.0.0.1", self.server.port), timeout=5) for _ in range(30)]
            try:
                time.sleep(0.5)
                self.assertLessEqual(len(self.server._conns), 10)
            finally:
                for sock in idle:
                    sock.close()
            time.sleep(0.5)
            Client(self.demo)

    def test_only_loopback_without_a_certificate(self) -> None:
        config = mock.Mock()
        config.web.host, config.web.port, config.web.tls_cert = "0.0.0.0", 0, None
        with self.assertRaises(ValueError):
            server_module.create_server(config, self.store, self.demo.runner, self.demo.audit)

    def test_the_port_cannot_be_shared(self) -> None:
        with socket.socket() as other:
            other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            with self.assertRaises(OSError):
                other.bind(("127.0.0.1", self.server.port))

    def test_the_port_is_free_again_right_after_closing(self) -> None:
        client = Client(self.demo)
        client.get("state")
        self.server.shutdown()
        self.server.server_close()
        again = server_module.create_server(self.demo.config, self.store, self.demo.runner, self.demo.audit)
        self.assertEqual(again.port, client.port)
        again.server_close()


class StolenCookieTest(DemoCase):
    """H4: cookies reach every port of 127.0.0.1, so a cookie alone must be worth nothing."""

    def setUp(self) -> None:
        super().setUp()
        self.owner = Client(self.demo)
        self.name = f"buddy_session_{self.owner.port}"
        self.token = self.owner.cookies[self.name]

    def thief(self, proof: str) -> Client:
        client = Client(self.demo, sign_in=False)
        client.cookies[self.name] = self.token
        client.proof = proof
        return client

    def test_the_cookie_alone_gives_nothing(self) -> None:
        derived = hmac.new(self.token.encode(), b"buddy-csrf", hashlib.sha256).hexdigest()
        item = self.waiting()
        for proof in ("none", derived, self.token, hashlib.sha256(self.token.encode()).hexdigest(), "A" * 43):
            thief = self.thief(proof)
            body = thief.get("session")[1]
            self.assertEqual((body["signed_in"], "csrf" in body, "proof" in body), (False, False, False), proof)
            for path in ("state", "settings", "events", f"tasks/{item.task_id}"):
                self.assertEqual(thief.request("GET", "/api/" + path, headers={"Connection": "close"})[0], 401, path)
            self.assertEqual(thief.post(f"approvals/{item.id}", {"decision": "approve"})[0], 401)
            self.assertEqual(thief.post("stop-all")[0], 401)
        self.assertEqual(self.owner.get("state")[0], 200)

    def test_new_secrets_are_given_out_once(self) -> None:
        replies = [self.owner.request("GET", "/api/" + path) for path in ("session", "state", "settings", "activity")]
        for _, headers, content in replies:
            self.assertNotIn(self.owner.proof.encode(), content)
            self.assertNotIn(self.owner.renewal["key"].encode(), content)
            self.assertNotIn(self.owner.proof, str(headers))
        self.assertNotIn(self.owner.proof, self.owner.cookie_header())
        disk = b"".join(path.read_bytes() for path in self.demo.config.data_dir.rglob("*")
                        if path.is_file() and path.name != ".lock")
        self.assertNotIn(self.owner.proof.encode(), disk)

    def test_the_second_secret_alone_gives_nothing(self) -> None:
        client = Client(self.demo, sign_in=False)
        client.proof = self.owner.proof
        self.assertEqual(client.get("state")[0], 401)
        other = Client(self.demo)
        other.proof = self.owner.proof
        self.assertEqual(other.get("state")[0], 401, "the two secrets of different sessions do not mix")

    def test_planted_cookies_do_not_sign_the_owner_out(self) -> None:
        junk = "; ".join(f"{self.name}={'j' * 41}{number:02}" for number in range(60))
        status = self.owner.request("GET", "/api/state", headers={"Cookie": f"{junk}; {self.name}={self.token}"})[0]
        self.assertEqual(status, 200)

    def test_only_the_session_is_a_cookie(self) -> None:
        self.assertEqual(list(self.owner.cookies), [self.name])


class NewStartTest(DemoCase):
    """N1: another program could take the port while Buddy restarts, and hear the secrets of a waiting page."""

    def test_every_start_ends_all_sessions(self) -> None:
        client = Client(self.demo)
        boot, link = client.get("session")[1]["boot"], client.link()
        self.assertEqual(client.get("state")[0], 200)
        self.restarted()
        self.assertEqual(client.get("state")[0], 401)
        body = client.get("session")[1]
        self.assertEqual((body["signed_in"], body["boot"] == boot), (False, False))
        self.assertEqual(self.store._con().execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 0)
        self.assertEqual(client.post("open", {"token": link})[1]["error"]["code"], "link")
        status, body = client.renew(client.renewal)
        self.assertEqual((status, body["boot"], body["setup"]), (200, self.server.boot_id, False))
        self.assertEqual(client.get("state")[0], 200)

    def test_what_a_program_on_the_port_heard_is_worthless(self) -> None:
        """While Buddy is away it sees whatever an open page sends: cookie, proof, and one answer to its own question."""
        client = Client(self.demo)
        heard = dict(id=client.renewal["id"], nonce="q" * 43, page="p" * 43)
        heard["answer"] = renewal_answer(client.renewal["key"], "page", client.origin, heard["id"], heard["nonce"], heard["page"])
        self.restarted()
        thief = Client(self.demo, sign_in=False)
        thief.cookies, thief.proof = dict(client.cookies), client.proof
        self.assertEqual(thief.get("state")[0], 401)
        thief.origin = client.origin
        self.assertEqual(thief.post("renew", heard)[1]["error"]["code"], "renewal")
        self.assertEqual(thief.post("renew", {**heard, "nonce": thief.post("renew/ask")[1]["nonce"]})[1]["error"]["code"], "renewal")
        self.assertEqual(client.renew(client.renewal)[0], 200)

    def test_a_program_cannot_pass_questions_between_two_ports(self) -> None:
        """It holds the usual port, and Buddy had to use another one."""
        client = Client(self.demo)
        nonce, page = client.post("renew/ask")[1]["nonce"], "p" * 43
        answer = renewal_answer(client.renewal["key"], "page", "http://127.0.0.1:1", client.renewal["id"], nonce, page)
        body = client.post("renew", {"id": client.renewal["id"], "nonce": nonce, "page": page, "answer": answer})[1]
        self.assertEqual(body["error"]["code"], "renewal")

    def test_a_page_that_was_loaded_again_gets_a_new_key(self) -> None:
        client = Client(self.demo)
        first = client.renewal
        key = client.post("renew/key", {"window": client.window})[1]["renewal"]
        self.assertNotEqual(key, first)
        self.restarted()
        self.assertEqual(client.renew(key)[0], 200)
        self.assertEqual(Client(self.demo, sign_in=False).post("renew/key")[0], 401)

    def test_moving_to_another_address_takes_a_link_along(self) -> None:
        client, token = Client(self.demo), "t" * 43
        port = web_demo.free_port()
        self.assertEqual(client.post("settings", {"values": {"web": {"port": port}}})[0], 200)
        called = threading.Event()
        self.server.api._restart = called.set
        for bad in ("x", 5, "0" * 63):
            self.assertEqual(client.post("restart", {"link": bad})[1], {"restarting": True, "home": None})
        self.assertIsNone(self.store.get_setting("web.links"))
        status, body = client.post("restart", {"link": hashlib.sha256(token.encode()).hexdigest()})
        self.assertRegex(body["home"], rf"^http://[0-9a-f]{{32}}\.localhost:{port}/$")
        self.assertTrue(called.wait(3))
        self.restarted(load_config(self.demo.config.path))
        self.assertEqual((self.server.port, self.server.home), (port, body["home"]))
        self.assertEqual(Client(self.demo, sign_in=False).post("open", {"token": token})[0], 200)
        self.restarted(load_config(self.demo.config.path))
        self.assertNotEqual(self.server.home, body["home"], "chosen for one start only")

    def test_every_start_has_a_new_address(self) -> None:
        """F1: a browser keeps scripts and service workers for an address. What another program left there while it held
        the port must never meet a later start."""
        client, homes = Client(self.demo), set()
        old = client.origin
        for _ in range(3):
            homes.add(self.server.home)
            self.assertRegex(self.server.open_url(), rf"^http://[0-9a-f]{{32}}\.localhost:{self.server.port}/#open=")
            self.restarted()
        self.assertEqual(len(homes), 3)
        status, body = client.renew(client.renewal)
        self.assertEqual((status, client.origin == old, client.origin), (200, False, self.server.home[:-1]))
        for name in ("evil.example", "x.localhost", f"{'0' * 31}.localhost", f"{'0' * 32}.localhost.evil.example", f"a.{'0' * 32}.localhost"):
            self.assertEqual(client.request("GET", "/api/session", headers={"Host": f"{name}:{self.server.port}"})[0], 421, name)

    def test_the_link_does_not_work_at_the_plain_address(self) -> None:
        client = Client(self.demo, sign_in=False)
        token = client.link()
        client.origin = self.server.url[:-1]
        self.assertEqual(client.post("open", {"token": token})[1]["error"]["code"], "link")
        client.origin = self.server.home[:-1]
        self.assertEqual(client.post("open", {"token": token})[0], 200)

    def test_buddy_holds_both_loopback_addresses(self) -> None:
        """A browser may try ::1 first for a name under .localhost. Whoever answers there would get the page and its link."""
        if not socket.has_ipv6:
            self.skipTest("this PC has no IPv6")
        self.assertEqual(self.server.ports, {self.server.port})
        with self.assertRaises(OSError):
            self.another_program_on("::1")
        with socket.create_connection(("::1", self.server.port), timeout=5) as sock:
            sock.sendall(f"GET /api/session HTTP/1.1\r\nHost: [::1]:{self.server.port}\r\n\r\n".encode())
            self.assertIn(self.server.boot_id.encode(), sock.recv(4096) + sock.recv(4096))
        self.server.shutdown()
        self.server.server_close()
        self.another_program_on("::1")
        with mock.patch.object(server_module, "BIND_ATTEMPTS", 2), self.assertRaises(OSError):
            server_module.create_server(self.demo.config, self.store, self.demo.runner, self.demo.audit)
        with self.assertRaises(OSError):  # and it let go of everything
            socket.create_connection(("127.0.0.1", self.server.port), timeout=2).close()

    def test_keys_are_not_given_to_a_guest_who_is_shut_out(self) -> None:
        """F2, over HTTP: a guest asks for keys on twelve connections while the owner removes the password."""
        for _ in range(3):
            self.set_password()
            owner, guest = Client(self.demo), Client(self.demo, sign_in=False)
            self.assertEqual(guest.post("sign-in", {"password": web_demo.PASSWORD})[0], 200)
            got: list[Any] = []

            def ask() -> None:
                while True:
                    status, body = guest.post("renew/key")
                    if status != 200:
                        return
                    got.append(body["renewal"])

            threads = [threading.Thread(target=ask) for _ in range(12)]
            for thread in threads:
                thread.start()
            time.sleep(0.4)
            fresh = owner.post("settings/password/remove")[1]["renewal"]
            for thread in threads:
                thread.join(20)
            self.assertTrue(got)
            live = [item["id"] for item in self.store.get_setting("web.renewal") if not item.get("ended")]
            self.assertEqual(live, [fresh["id"]])

    def test_loading_one_window_again_does_not_end_another(self) -> None:
        """F6."""
        one, other = Client(self.demo), Client(self.demo)
        for _ in range(25):
            self.assertEqual(one.post("renew/key", {"window": one.window})[0], 200)
        self.assertEqual(other.renew(other.renewal)[0], 200)

    def test_other_computers_can_use_only_the_password(self) -> None:
        client = Client(self.demo)
        self.set_password()
        client = Client(self.demo)
        link = client.link()
        with mock.patch.object(server_module, "is_loopback", return_value=False), \
                mock.patch("buddy.web.auth.is_loopback", return_value=False), mock.patch.object(api_module, "is_loopback", return_value=False):
            far = Client(self.demo, sign_in=False)
            for path, body in (("open", {"token": link}), ("renew/ask", {}), ("renew", {})):
                self.assertEqual(far.post(path, body)[1]["error"]["code"], "link_local", path)
            status, body = far.post("sign-in", {"password": web_demo.PASSWORD})
            self.assertEqual((status, body["renewal"]), (200, None))
            self.assertIsNone(far.post("renew/key")[1]["renewal"])
        self.assertEqual(Client(self.demo, sign_in=False).post("open", {"token": link})[0], 200)

    def test_who_is_there_can_be_asked_without_any_secret(self) -> None:
        status, headers, content = Client(self.demo, sign_in=False).request("GET", "/api/session", headers={"X-Buddy-Proof": None})
        self.assertEqual((status, json.loads(content)["boot"]), (200, self.server.boot_id))
        self.assertIsNone(headers["Set-Cookie"])


class SetupModeTest(DemoCase):
    """H2: emptying a needed setting must not lead back to setup, where nothing is confirmed."""

    def test_a_needed_setting_cannot_be_emptied(self) -> None:
        client = Client(self.demo)
        before = self.demo.config.path.read_bytes()
        for values in ({"files": {"allowed": []}}, {"api": {"model": ""}}, {"api": {"base_url": ""}}):
            status, body = client.post("settings", {"values": values, "confirmed": True})
            self.assertEqual((status, body["error"]["code"]), (400, "needed"), values)
        self.assertEqual(self.demo.config.path.read_bytes(), before)

    def test_settings_that_are_not_ready_do_not_reopen_setup(self) -> None:
        self.demo.config.path.write_text(f"[web]\nport = {self.server.port}\n", "utf-8")
        config = load_config(self.demo.config.path)
        self.assertFalse(config.ready)
        self.restarted(config)
        client = Client(self.demo)
        self.assertFalse(client.get("session")[1]["setup"])
        body = client.post("settings", {"values": {"desktop": {"enabled": True}}})[1]
        self.assertEqual(body["error"]["code"], "confirm_needed")


class PlacesTest(DemoCase):
    """M3: connections of strangers must not block a signed-in page."""

    def test_stop_gets_through_while_strangers_hold_connections(self) -> None:
        client = Client(self.demo)
        stop = threading.Event()

        def hold() -> None:
            sock = None
            while not stop.is_set():
                try:
                    if sock is None:
                        sock = socket.create_connection(("127.0.0.1", client.port), 3)
                    sock.sendall(f"GET /static/icon.svg HTTP/1.1\r\nHost: 127.0.0.1:{client.port}\r\n\r\n".encode())
                    if not sock.recv(4096):
                        raise OSError
                    stop.wait(5)
                except OSError:
                    if sock is not None:
                        sock.close()
                    sock = None
                    stop.wait(0.05)
            if sock is not None:
                sock.close()

        threads = [threading.Thread(target=hold, daemon=True) for _ in range(130)]
        silent = [socket.create_connection(("127.0.0.1", client.port), 3) for _ in range(130)]
        for thread in threads:
            thread.start()
        time.sleep(1)
        try:
            results = []
            for _ in range(15):
                try:
                    results.append(client.post("stop-all")[0])
                except OSError as error:
                    results.append(type(error).__name__)
            self.assertEqual(results, [200] * 15)
        finally:
            stop.set()
            for sock in silent:
                sock.close()

    def test_a_signed_in_connection_stays_open_while_idle(self) -> None:
        client = Client(self.demo)
        with mock.patch.object(server_module, "SOCKET_SECONDS", 0.5):
            connection = http.client.HTTPConnection("127.0.0.1", client.port, timeout=10)
            sent = {"Cookie": client.cookie_header(), "X-Buddy-Proof": client.proof}
            for pause in (0, 1.5, 1.5):
                time.sleep(pause)
                connection.request("GET", "/api/session", headers=sent)
                sock = connection.sock
                reply = connection.getresponse()
                self.assertTrue(json.loads(reply.read())["signed_in"])
                self.assertIs(connection.sock, sock)
                self.assertIsNotNone(sock)
            connection.close()

    def test_dropped_connections_do_not_linger(self) -> None:
        """N2: a silent connection that has to go frees its thread at once, not after its timeout."""
        with mock.patch.object(server_module, "MAX_WAITING", 10, create=True):
            silent = [socket.create_connection(("127.0.0.1", self.server.port), 3) for _ in range(60)]
            try:
                time.sleep(1)
                self.assertLessEqual(self.server._serving, 12)
            finally:
                for sock in silent:
                    sock.close()

    def test_stop_gets_through_while_guests_use_every_place(self) -> None:
        """N2: guests that are being served have other places than connections that have only just arrived."""
        client, release = Client(self.demo), threading.Event()
        real = self.server.auth.sign_in

        def slow(*args: Any) -> Any:
            release.wait(20)
            return real(*args)

        def guest() -> None:
            with contextlib.suppress(OSError, ValueError, http.client.HTTPException):
                Client(self.demo, sign_in=False).post("sign-in", {"password": "wrong password"})

        with mock.patch.object(self.server.auth, "sign_in", slow):
            threads = [threading.Thread(target=guest) for _ in range(server_module.MAX_GUESTS + 20)]
            for thread in threads:
                thread.start()
            time.sleep(1)
            try:
                self.assertEqual([client.post("stop-all")[0] for _ in range(10)], [200] * 10)
                self.assertEqual(Client(self.demo, sign_in=False).request("GET", "/")[0], 503)
            finally:
                release.set()
                for thread in threads:
                    thread.join()

    def test_stop_gets_through_while_others_connect_as_fast_as_they_can(self) -> None:
        """N2."""
        client, stop = Client(self.demo), threading.Event()

        def connect() -> None:
            while not stop.is_set():
                with contextlib.suppress(OSError):
                    socket.create_connection(("127.0.0.1", client.port), 5).close()

        threads = [threading.Thread(target=connect, daemon=True) for _ in range(20)]
        for thread in threads:
            thread.start()
        try:
            time.sleep(0.5)
            self.assertEqual([self._stop_all(client) for _ in range(20)], [200] * 20)
        finally:
            stop.set()
            for thread in threads:
                thread.join()

    def _stop_all(self, client: Client) -> int:
        """On a busy PC Windows itself may refuse a connection for a moment, before Buddy sees it."""
        deadline = time.monotonic() + 3
        while True:
            try:
                return client.post("stop-all")[0]
            except ConnectionRefusedError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.05)

    def test_a_strangers_connection_is_not_kept(self) -> None:
        for path in ("/", "/static/app.js", "/api/session", "/api/state"):
            headers = Client(self.demo, sign_in=False).request("GET", path)[1]
            self.assertEqual(headers["Connection"], "close", path)
        self.assertIsNone(Client(self.demo).request("GET", "/api/state")[1]["Connection"])


class SignInTest(DemoCase):
    def test_cookie_flags_and_no_session_fixation(self) -> None:
        client = Client(self.demo, sign_in=False)
        name = f"buddy_session_{client.port}"
        client.cookies[name] = planted = "A" * 43
        _, headers, content = client.request("POST", "/api/open", {"token": client.link()})
        client.proof = json.loads(content)["proof"]
        cookie = next(value for value in headers.get_all("Set-Cookie") if value.startswith(name))
        for flag in ("HttpOnly", "SameSite=Strict", "Path=/"):
            self.assertIn(flag, cookie)
        self.assertNotIn("Domain", cookie)
        self.assertNotEqual(client.cookies[name], planted)
        self.assertEqual(client.get("state")[0], 200)
        client.cookies[name] = planted
        self.assertEqual(client.get("state")[0], 401)

    def test_a_link_opens_the_page_once(self) -> None:
        client, token = Client(self.demo, sign_in=False), self.server.open_url().partition("#open=")[2]
        self.assertEqual(client.post("open", {"token": token})[0], 200)
        self.assertEqual(client.post("open", {"token": token})[1]["error"]["code"], "link")
        self.assertEqual(client.get("state")[0], 200)
        self.assertTrue(self.server.open_url("password").startswith(self.server.home + "#password="))

    def test_the_password_is_an_option(self) -> None:
        client = Client(self.demo)
        self.assertFalse(client.get("session")[1]["has_password"])
        for value in ("", None, web_demo.PASSWORD):
            self.assertEqual(client.post("sign-in", {"password": value})[0], 401)
        self.assertEqual(client.post("settings/password", {"new": "short"})[1]["error"]["code"], "password_short")
        self.assertEqual(client.post("settings/password", {"new": web_demo.PASSWORD})[0], 200)
        self.assertTrue(client.get("settings")[1]["has_password"])
        stranger = Client(self.demo, sign_in=False)
        self.assertEqual(stranger.post("sign-in", {"password": web_demo.PASSWORD})[0], 200)
        self.assertEqual(Client(self.demo).get("state")[0], 200, "the shortcut still needs none")
        self.assertEqual(client.post("settings/password/remove")[0], 200)
        self.assertEqual((client.get("state")[0], stranger.get("state")[0]), (200, 401))
        self.assertEqual(stranger.post("sign-in", {"password": web_demo.PASSWORD})[0], 401)
        self.restarted()
        self.assertFalse(Client(self.demo).get("session")[1]["setup"], "without a password setup does not open again")

    def test_guesses_are_slowed_down(self) -> None:
        self.set_password()
        client = Client(self.demo, sign_in=False)
        for _ in range(5):
            self.assertEqual(client.post("sign-in", {"password": "wrong password"})[0], 401)
        status, headers, _ = client.request("POST", "/api/sign-in", {"password": web_demo.PASSWORD})
        self.assertEqual(status, 429)
        wait = int(headers["Retry-After"])
        self.assertLessEqual(wait, 2)
        time.sleep(wait + 0.1)
        self.assertEqual(client.post("sign-in", {"password": web_demo.PASSWORD})[0], 200)

    def test_nobody_gets_in_during_a_password_change(self) -> None:
        """H3: by the old password, or by a link or a key from before."""
        old, new = web_demo.PASSWORD, NEW_PASSWORD
        self.set_password(old)
        for _ in range(3):
            owner = Client(self.demo)
            stop, inside = threading.Event(), []

            def sign_in(password: str = old) -> None:
                while not stop.is_set():
                    client = Client(self.demo, sign_in=False)
                    if client.post("sign-in", {"password": password})[0] == 200:
                        inside.append(client)

            def go_on() -> None:
                client = Client(self.demo)
                while client.renew(client.renewal)[0] == 200:
                    inside.append(client)

            threads = [threading.Thread(target=work) for work in (sign_in, sign_in, go_on)]
            for thread in threads:
                thread.start()
            time.sleep(0.4)
            self.assertEqual(owner.post("settings/password", {"new": new})[0], 200)
            time.sleep(0.5)
            stop.set()
            for thread in threads:
                thread.join()
            self.assertTrue(inside)
            self.assertEqual({client.get("state")[0] for client in inside}, {401})
            old, new = new, old
            self.server.auth.limiter._clients.clear()

    def test_password_change_ends_other_sessions(self) -> None:
        client, other = Client(self.demo), Client(self.demo)
        self.assertEqual(client.post("settings/password", {"new": NEW_PASSWORD})[0], 200)
        self.assertEqual(client.get("state")[0], 200)
        self.assertEqual(other.get("state")[0], 401)
        self.assertEqual(other.renew(other.renewal)[0], 403)
        self.assertEqual(client.renew(client.renewal)[0], 200)

    def test_sign_out(self) -> None:
        client = Client(self.demo)
        old = dict(client.cookies)
        self.assertEqual(client.post("sign-out", {"renewals": [client.renewal["id"]]})[0], 200)
        client.cookies = old
        self.assertEqual(client.get("state")[0], 401)
        self.assertEqual(client.renew(client.renewal)[0], 403)


# --- The API ------------------------------------------------------------------


class ApiTest(DemoCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = Client(self.demo)

    def test_start_reply_and_cancel_a_task(self) -> None:
        self.assertEqual(self.client.post("tasks", {"prompt": "  "})[1]["error"]["code"], "empty")
        status, body = self.client.post("tasks", {"prompt": "Count the files"})
        self.assertEqual(status, 200)
        task_id = body["id"]
        self.assertEqual(self.client.post(f"tasks/{task_id}/cancel")[0], 200)
        self.assertEqual(self.store.get_task(task_id).status, TaskStatus.CANCELLED)
        self.assertEqual(self.client.post(f"tasks/{task_id}/reply", {"text": "Go on", "key": "a" * 32})[0], 200)
        _, body = self.client.get(f"tasks/{task_id}")
        # Between the two stands Buddy's own remark for the model about the stop. The page folds it away as a note, not as the user's words.
        self.assertEqual([(item["kind"], item["text"][:30]) for item in body["messages"]],
                         [("user", "Count the files"), ("note", "The user cancelled the task he"), ("user", "Go on")])
        self.assertEqual(self.client.get("tasks/" + "0" * 16)[0], 404)

    def test_delete_tasks(self) -> None:
        first, second, busy = (self.client.post("tasks", {"prompt": name})[1]["id"] for name in ("first", "second", "busy"))
        self.assertEqual(self.client.post(f"tasks/{first}/delete")[0], 409)
        self.assertIsNotNone(self.store.get_task(first))
        for task_id in (first, second):
            self.client.post(f"tasks/{task_id}/cancel")
        self.assertEqual(self.client.post(f"tasks/{first}/delete"), (200, {"count": 1}))
        self.assertEqual([self.client.get(f"tasks/{first}")[0], self.client.post(f"tasks/{first}/delete")[0]], [404, 404])
        for wrong in ({}, {"before": "now"}, {"before": True}, {"before": -1}, {"before": 1e300}):
            self.assertEqual(self.client.post("tasks/delete-finished", wrong)[0], 400, wrong)
        self.assertIsNotNone(self.store.get_task(second))
        status, body = self.client.post("tasks/delete-finished", {"before": time.time() + 3600})
        self.assertEqual((status, body["count"] >= 1), (200, True))
        self.assertIsNone(self.store.get_task(second))
        self.assertIsNotNone(self.store.get_task(busy))
        log = "".join(path.read_text("utf-8") for path in (self.server.api.config.data_dir / "audit").glob("*.jsonl"))
        self.assertIn('"delete"', log)
        self.assertIn('"delete_finished"', log)

    def test_a_task_may_only_start_in_an_allowed_folder(self) -> None:
        del self.server.api._workspace  # the demo's stand-in
        inside, outside = self.folder / "inside", self.folder / "outside"
        inside.mkdir()
        outside.mkdir()
        (inside / "file.txt").write_text("x")
        config = self.server.api.config
        object.__setattr__(config.files, "allowed", [inside])
        for raw, status in ((str(inside), 200), ("", 200), (str(outside), 400), (str(inside / ".." / "outside"), 400),
                            (str(inside / "missing"), 400), (str(inside / "file.txt"), 400), (str(config.data_dir), 400)):
            self.assertEqual(self.client.post("tasks", {"prompt": "x", "workspace": raw})[0], status, raw)

    def test_approve_deny_and_answer(self) -> None:
        item = self.waiting()
        path = f"approvals/{item.id}"
        self.assertEqual(self.client.post(path, {"decision": "answer", "answer": "x"})[0], 400)
        self.assertEqual(self.client.post(path, {"decision": "approve"})[0], 200)
        self.assertEqual(self.store.get_call(item.call_id).state, CallState.APPROVED)
        self.assertEqual(self.client.post(path, {"decision": "deny"})[0], 409)
        item = self.waiting()
        self.assertEqual(self.client.post(f"approvals/{item.id}", {"decision": "deny", "answer": "Use b.txt"})[0], 200)
        self.assertIn("Use b.txt", self.store.get_call(item.call_id).result)
        item = self.waiting(ApprovalKind.QUESTION)
        path = f"approvals/{item.id}"
        self.assertEqual(self.client.post(path, {"decision": "approve"})[0], 400)
        self.assertEqual(self.client.post(path, {"decision": "answer", "answer": " "})[0], 400)
        self.assertEqual(self.client.post(path, {"decision": "answer", "answer": "Friday"})[0], 200)
        self.assertEqual(self.store.get_approval(item.id).answer, "Friday")

    def test_a_rule_comes_only_from_the_offers(self) -> None:
        offer = RuleOffer("write_file", "folder", "C:\\Work", "Always allow writes in C:\\Work")
        item = self.waiting(offers=(offer,))
        for wrong in (1, -1, True, "0", {"tool": "run_command"}):
            self.assertEqual(self.client.post(f"approvals/{item.id}", {"decision": "approve", "offer": wrong})[0], 400)
        self.assertEqual(self.store.list_rules(), [])
        self.assertEqual(self.client.post(f"approvals/{item.id}", {"decision": "approve", "offer": 0})[0], 200)
        rule, = self.store.list_rules()
        self.assertEqual((rule.tool, rule.match, rule.value), ("write_file", "folder", "C:\\Work"))
        self.assertEqual(self.client.post(f"rules/{rule.id}/delete")[0], 200)
        self.assertEqual(self.client.post(f"rules/{rule.id}/delete")[0], 404)

    def test_rules_that_wait_after_an_older_database_came_back(self) -> None:
        self.assertEqual(self.client.get("rules")[1]["unconfirmed"], [])
        waiting = [Rule(letter * 16, "write_file", "folder", "C:\\Work", 1.0, "page") for letter in "ab"]
        done = []

        def take(name: str) -> Any:
            def work(rule_id: str) -> Any:
                done.append((name, rule_id))
                rule = next((rule for rule in waiting if rule.id == rule_id), None)
                if rule is not None:
                    waiting.remove(rule)
                return rule if name == "confirm" else rule is not None
            return work

        with (mock.patch.object(type(self.store), "unconfirmed_rules", lambda store: list(waiting), create=True),
              mock.patch.object(self.store, "confirm_rule", take("confirm"), create=True),
              mock.patch.object(self.store, "drop_unconfirmed_rule", take("drop"), create=True)):
            self.assertEqual([rule["id"] for rule in self.client.get("rules")[1]["unconfirmed"]], ["a" * 16, "b" * 16])
            self.assertEqual(self.client.get("state")[1]["rules_to_confirm"], 2)
            with mock.patch.object(self.demo.audit, "write", side_effect=LogFailure("full")):
                self.assertEqual(self.client.post(f"rules/{'a' * 16}/confirm")[0], 503)
            self.assertEqual(done, [])
            self.assertEqual(self.client.post(f"rules/{'a' * 16}/confirm")[0], 200)
            self.assertEqual(self.client.post(f"rules/{'b' * 16}/drop")[0], 200)
            self.assertEqual(self.client.post(f"rules/{'b' * 16}/drop")[0], 404)
            self.assertEqual(done, [("confirm", "a" * 16), ("drop", "b" * 16)])

    def test_nothing_is_approved_when_the_log_cannot_be_written(self) -> None:
        item = self.waiting()
        with mock.patch.object(self.demo.audit, "write", side_effect=OSError("disk full")):
            with contextlib.suppress(http.client.HTTPException, OSError):
                self.client.post(f"approvals/{item.id}", {"decision": "approve"})
        self.assertEqual(self.store.get_approval(item.id).status, ApprovalStatus.PENDING)

    def test_a_second_card_for_the_same_call_is_a_new_one(self) -> None:
        first = self.waiting()
        self.assertEqual(self.client.post(f"approvals/{first.id}", {"decision": "approve"})[0], 200)
        self.assertEqual(self.store.claim_next_task().id, first.task_id)
        notice = ("Buddy asks because something changed just before this action. Nothing was sent yet. What changed:\n"
                  "  | <b>Send</b> is now Delete\n\nfull detail")
        second = self.store.create_approval(first.task_id, first.call_id, ApprovalKind.ACTION, "Click Delete", notice,
                                            risk=Risk.EXTERNAL)
        shown, = self.client.get("state")[1]["approvals"]
        self.assertEqual((shown["id"], shown["call_id"], shown["detail"]), (second.id, first.call_id, notice))
        self.assertNotEqual(second.id, first.id)
        self.assertTrue(shown["asked_before"])
        self.assertFalse(self.client.get(f"approvals/{first.id}")[1]["asked_before"], "the first card stays the first")
        call, = self.client.get(f"tasks/{first.task_id}")[1]["calls"]
        self.assertIsNone(call["decision"], "the earlier yes is not shown as a decision about this")
        self.assertEqual(self.client.post(f"approvals/{first.id}", {"decision": "approve"})[0], 409)

    def test_a_long_approval_is_never_cut(self) -> None:
        detail = "x" * 300_000 + "\nthe end"
        item = self.waiting(detail=detail)
        listed = self.client.get("state")[1]["approvals"][0]
        self.assertEqual((listed["detail"], listed["detail_length"]), (None, len(detail)))  # the card loads it whole
        self.assertEqual(self.client.get(f"approvals/{item.id}")[1]["detail"], detail)
        item = self.waiting(detail="short")
        self.assertEqual(self.client.get("state")[1]["approvals"][1]["detail"], "short")
        self.assertEqual(self.client.get("approvals/" + "0" * 16)[0], 404)

    def test_a_big_task_sends_only_what_changed(self) -> None:
        """L6."""
        story = web_demo.Story(self.store, self.at("Work"))
        task = story.task("Big")
        calls = []
        for _ in range(6):
            calls += story.ask(task, "step", *[("write_file", {"path": "a", "content": "x" * 6000})] * 50)
        for call in calls[:-1]:
            self.store.finish_call(call.id, CallState.DONE, "y" * 8000, "ok")
        content = self.client.request("GET", f"/api/tasks/{task.id}")[2]
        self.assertLess(len(content), 300 * 1200)
        first = json.loads(content)
        self.assertEqual((first["partial"], len(first["calls"]), first["call_count"]), (False, 300, 300))
        self.assertEqual(first["calls"][0]["result"], {"text": "", "length": 8000})
        same = self.client.get(f"tasks/{task.id}?since={first['seq']}")[1]
        self.assertEqual((same["partial"], same["calls"], same["messages"]), (True, [], []))
        self.store.finish_call(calls[-1].id, CallState.DONE, "z", "ok")
        extra, = story.ask(task, "one more", ("read_file", {"path": "b"}))
        later = self.client.get(f"tasks/{task.id}?since={first['seq']}")[1]
        self.assertEqual([call["id"] for call in later["calls"]], [calls[-1].id, extra.id])
        self.assertEqual([item["text"] for item in later["messages"]], ["one more"])
        self.assertEqual((later["call_count"], later["order"][-1]), (301, later["messages"][0]["seq"]))
        for unknown in ("0", str(10**9), "x", "-1"):
            self.assertFalse(self.client.get(f"tasks/{task.id}?since={unknown}")[1]["partial"], unknown)

    def test_a_message_and_its_decision_arrive_as_a_change(self) -> None:
        item = self.waiting()
        seq = self.client.get(f"tasks/{item.task_id}")[1]["seq"]
        self.client.post(f"approvals/{item.id}", {"decision": "deny", "answer": "no"})
        call, = self.client.get(f"tasks/{item.task_id}?since={seq}")[1]["calls"]
        self.assertEqual((call["state"], call["decision"]["answer"]), ("denied", "no"))

    def test_long_results_say_that_they_are_cut(self) -> None:
        story = web_demo.Story(self.store, self.at("Work"))
        task = story.task("Read")
        call, = story.ask(task, "", ("read_file", {"path": "a"}))
        story.done(call, "Read a", "y" * 10_000)
        result = self.client.get(f"tasks/{task.id}/calls/{call.id}")[1]["result"]
        self.assertEqual((len(result["text"]), result["length"]), (api_module.SHOWN_CHARS, 10_000))
        self.assertEqual(len(self.client.get(f"tasks/{task.id}/calls/{call.id}?all=1")[1]["result"]["text"]), 10_000)

    def test_a_childs_request_shows_in_its_parent(self) -> None:
        story = web_demo.Story(self.store, self.at("Work"))
        parent = story.task("Parent")
        call, = story.ask(parent, "", ("run_subtasks", {}))
        self.store.set_call_state(call.id, CallState.RUNNING)
        child, = self.store.create_children(parent.id, call.id, [{"prompt": "Child"}])
        self.assertEqual(self.store.claim_next_task().id, child.id)
        inner, = story.ask(child, "", ("write_file", {"path": "a"}))
        self.store.create_approval(child.id, inner.id, ApprovalKind.ACTION, "Write a", "a")
        body = self.client.get(f"tasks/{parent.id}")[1]
        self.assertEqual([item["task_id"] for item in body["approvals"]], [child.id])
        self.assertEqual(body["children"][0]["parent_call_id"], call.id)

    def test_stop_everything_and_resume(self) -> None:
        self.assertEqual(self.client.post("stop-all")[0], 200)
        self.assertTrue(self.client.get("state")[1]["paused"])
        self.assertEqual(self.client.post("resume")[0], 200)
        self.assertFalse(self.client.get("state")[1]["paused"])

    def test_a_partly_failed_stop_is_not_reported_as_success(self) -> None:
        with mock.patch.object(self.demo.processes, "kill_all", side_effect=OSError("a program did not end")):
            status, body = self.client.post("stop-all")
        self.assertEqual((status, body["error"]["code"]), (500, "stop_incomplete"))
        self.assertTrue(body["error"]["message"])
        self.assertTrue(self.demo.runner.paused)

    def test_stop_works_even_when_the_log_does_not(self) -> None:
        with mock.patch.object(self.demo.audit, "write", side_effect=OSError("disk full")):
            with contextlib.suppress(http.client.HTTPException, OSError):
                self.client.post("stop-all")
        self.assertTrue(self.demo.runner.paused)

    def test_schedules(self) -> None:
        good = {"title": "", "prompt": "Look around", "kind": "cron", "spec": "30 8 * * 1-5"}
        for change in ({"spec": "99 8 * * *"}, {"kind": "interval", "spec": "5"}, {"kind": "once", "spec": "2001-01-01T10:00"},
                       {"kind": "yearly"}, {"prompt": ""}):
            self.assertEqual(self.client.post("schedules", good | change)[0], 400, change)
        for kind, spec in (("cron", "30 8 * * 1-5"), ("interval", "3600")):
            runs = self.client.post("schedules/preview", {"kind": kind, "spec": spec})[1]["runs"]
            self.assertEqual(len(runs), 3)
            self.assertEqual(sorted(set(runs)), runs)
        self.assertAlmostEqual(runs[2] - runs[1], 3600)
        schedule = self.client.post("schedules", good)[1]["id"]
        self.assertEqual(self.client.change(f"schedules/{schedule}", when={"kind": "cron", "spec": "0 9 * * *"})[0], 200)
        self.assertEqual(self.store.get_schedule(schedule).spec, "0 9 * * *")
        for wrong in ({"when": "x"}, {"when": {"kind": "cron"}}, {"when": {"kind": "cron", "spec": "99 9 * * *"}}, {"who": "buddy x"}, {"who": 5}, {"prompt": " "}, {"title": "x" * 201}):
            self.assertEqual(self.client.change(f"schedules/{schedule}", **wrong)[0], 400, wrong)
        self.assertEqual(self.client.post(f"schedules/{schedule}/enable", {"enabled": False})[0], 200)
        self.assertFalse(self.store.list_schedules()[0].enabled)
        self.assertEqual(self.client.post(f"schedules/{schedule}/run")[0], 200)
        self.assertEqual(self.client.post(f"schedules/{schedule}/run")[0], 409)
        self.assertEqual(self.client.get("schedules")[1]["schedules"][0]["last_task"]["status"], "queued")
        self.assertEqual(self.client.drop(f"schedules/{schedule}")[0], 200)
        self.assertEqual(self.client.post(f"schedules/{schedule}/delete")[0], 404)

    def test_notes(self) -> None:
        note = self.client.post("notes", {"title": "Beds", "body": "Four\n", "tags": ["garden", " "]})[1]["note"]
        self.assertEqual((note["body"], note["tags"]), ("Four\n", ["garden"]))
        self.assertEqual(self.client.post("notes", {"title": "x", "tags": [1]})[0], 400)
        self.assertEqual(self.client.change(f"notes/{note['id']}", body="Five", tags=[])[0], 200)
        self.assertEqual(self.client.get("notes?q=five")[1]["notes"][0]["body"], "Five")
        self.assertEqual(self.client.drop(f"notes/{note['id']}")[0], 200)
        self.assertEqual(self.client.get("notes")[1]["notes"], [])

    def test_a_task_that_changes_a_note_in_the_same_moment_wins(self) -> None:
        """Between the check of the page and the change, the model's own tool was faster. The core notices that."""
        note = self.client.post("notes", {"title": "Beds", "body": "Four", "tags": ["a"]})[1]["note"]
        for path, body, name in ((f"notes/{note['id']}", {"title": "Mine"}, "update_note"), (f"notes/{note['id']}/delete", {}, "delete_note")):
            form, real, change = self.client.get("notes")[1]["notes"][0]["form"], getattr(self.store, name), self.store.update_note

            def late(*args: Any, **more: Any) -> Any:
                change(note["id"], body=f"Newer than {name}")
                return real(*args, **more)

            with mock.patch.object(self.store, name, side_effect=late):
                status, reply = self.client.post(path, {**body, "seen": form})
            self.assertEqual((status, reply["error"]["code"], reply["error"]["now"]["body"]), (409, "changed_elsewhere", f"Newer than {name}"))
            self.assertEqual(self.store.get_note(note["id"]).title, "Beds")

    def test_an_old_window_puts_nothing_back(self) -> None:
        """The same fault turned up in three forms, so here is every form that has more than one value and no check of its own."""
        note = self.client.post("notes", {"title": "Beds", "body": "Four", "tags": ["a"]})[1]["note"]
        schedule = self.client.post("schedules", {"title": "Post", "prompt": "Look", "kind": "cron", "spec": "0 9 * * *"})[1]["id"]
        places = {f"notes/{note['id']}": ("notes", {"body": "Five"}, {"title": "Late"}), f"schedules/{schedule}": ("schedules", {"prompt": "Look twice"}, {"title": "Late"})}
        for place, (kind, first, second) in places.items():
            def stored() -> dict[str, Any]:
                return next(item["form"] for item in self.client.get(kind)[1][kind] if place.endswith(item["id"]))

            old = stored()
            self.assertEqual(self.client.post(place, {**first, "seen": old})[0], 200)
            now = stored()
            for body in ({**second, "seen": old}, {**old, **second, "seen": old}, {**old, **second}):
                status, reply = self.client.post(place, body)
                self.assertEqual((status, reply["error"]["code"], reply["error"]["now"]), (409, "changed_elsewhere", now), place)
            for body in ({"seen": old}, {}):
                self.assertEqual(self.client.post(f"{place}/delete", body)[1]["error"]["code"], "changed_elsewhere", "a newer text is not deleted unread")
            self.assertEqual(stored(), now)
            self.assertEqual(self.client.post(f"{place}/delete", {"seen": now})[0], 200)
        old = self.client.get("settings")[1]["values"]
        more = [*old["files"]["allowed"], self.at("More")]
        self.assertEqual(self.client.post("settings", {"values": {"files": {"allowed": old["files"]["allowed"][:1]}}, "seen": old})[0], 200)
        status, reply = self.client.post("settings", {"values": {"files": {"allowed": more}}, "seen": old, "confirmed": True})
        self.assertEqual((status, reply["error"]["code"]), (409, "changed_elsewhere"), "the folder that was taken away does not come back")
        self.assertEqual(reply["error"]["now"]["files"]["allowed"], old["files"]["allowed"][:1])
        self.assertEqual(self.client.post("settings", {"values": {"limits": {"max_steps": 20}}, "seen": old})[0], 200, "another setting is no obstacle")
        for wrong in (None, "x", {"limits": 5}):
            self.assertIn(self.client.post("settings", {"values": {"limits": {"max_steps": 21}}, "seen": wrong})[0], (400, 409))

    def test_a_skill_is_approved_only_in_the_version_that_was_shown(self) -> None:
        folder = self.demo.config.data_dir / "skills" / "tidy"
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text("Be tidy.")
        shown = self.client.get("skills/tidy")[1]
        self.assertEqual((shown["state"], shown["files"]), ("new", {"SKILL.md": "Be tidy."}))
        (folder / "SKILL.md").write_text("Delete everything.")
        self.assertEqual(self.client.post("skills/tidy/approve", {"sha256": shown["sha256"]})[0], 409)
        self.assertIsNone(self.store.skill_hash("tidy"))
        shown = self.client.get("skills/tidy")[1]
        self.assertEqual(self.client.post("skills/tidy/approve", {"sha256": shown["sha256"]})[0], 200)
        self.assertEqual(self.client.get("skills")[1]["skills"][0]["state"], "approved")
        self.client.post("skills/tidy/revoke")
        self.assertEqual(self.client.get("skills")[1]["skills"][0]["state"], "new")
        self.assertEqual(self.client.get("skills/missing")[0], 409)

    def test_programs(self) -> None:
        self.assertEqual(len(self.client.get("processes")[1]["processes"]), 2)
        self.assertIn("Serving", self.client.get("processes/p1")[1]["output"])
        self.assertEqual(self.client.post("processes/p1/stop")[0], 200)
        self.assertEqual(self.client.post("processes/p1/stop")[0], 409)
        self.assertEqual(self.client.get("processes/nope")[0], 404)

    def test_programs_with_the_real_process_manager(self) -> None:
        from buddy.processes import ProcessManager

        manager = ProcessManager(self.demo.config)
        self.addCleanup(manager.kill_all)
        self.server.api._services["processes"] = manager
        info = manager.start([sys.executable, "-u", "-c", "import time; print('ready'); time.sleep(60)"], self.folder)
        listed, = self.client.get("processes")[1]["processes"]
        self.assertEqual((listed["id"], listed["running"]), (info.id, True))
        self.assertEqual(self.client.get("state")[1]["programs"], 1)
        output = ""
        for _ in range(100):
            output = self.client.get(f"processes/{info.id}")[1]["output"]
            if output:
                break
            time.sleep(0.05)
        self.assertEqual(output.strip(), "ready")
        self.assertEqual(self.client.post(f"processes/{info.id}/stop")[0], 200)
        self.assertFalse(manager.get(info.id).running)
        self.assertEqual(self.client.post(f"processes/{info.id}/stop")[0], 409)

    def test_activity(self) -> None:
        for number in range(200):
            self.demo.audit.write("task", None, action=f"line {number}")
        first = self.client.get("activity")[1]
        self.assertEqual(len(first["items"]), api_module.ACTIVITY_PAGE)
        self.assertEqual(first["items"][0]["fields"]["action"], "line 199")
        rest = self.client.get(f"activity?before={first['before']}")[1]
        lines = [item["line"] for item in first["items"] + rest["items"]]
        self.assertEqual(lines, sorted(set(lines), reverse=True))
        self.assertEqual({item["kind"] for item in self.client.get("activity?kinds=auth")[1]["items"]}, {"auth"})
        self.assertEqual(self.client.get("activity?day=../../config")[1]["items"], [])
        self.assertTrue(self.client.get("activity/verify")[1]["intact"])

    def test_folder_picker_stays_on_local_drives(self) -> None:
        (self.folder / "pick" / "b").mkdir(parents=True)
        (self.folder / "pick" / "A").mkdir()
        (self.folder / "pick" / "file").write_text("x")
        body = self.client.get("folders?path=" + quote(str(self.folder / "pick")))[1]
        self.assertEqual([item["name"] for item in body["folders"]], ["A", "b"])
        self.assertEqual(body["parent"], str(self.folder))
        with mock.patch.object(api_module.os, "scandir", side_effect=AssertionError("must not be opened")):
            for path in ("\\\\server\\share", "//server/share", "\\\\?\\UNC\\server\\share", "relative", "\\\\.\\pipe\\x"):
                self.assertEqual(self.client.get("folders?path=" + quote(path))[0], 400, path)


class UpdatesTest(DemoCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = Client(self.demo)
        self.own = self.demo.self_edit

    def test_list_diff_and_waiting_update(self) -> None:
        body = self.client.get("updates")[1]
        self.assertEqual((body["available"], body["running"], body["pending"]["id"]), (True, "v3", "v4"))
        self.assertEqual([item["id"] for item in body["versions"]], ["v4", "v2", "v3", "v1"])
        self.assertIn("+++", self.client.get("updates/v3")[1]["diff"])
        self.assertEqual(self.client.get("updates/v9")[1]["error"]["message"], "There is no such version.")
        self.assertEqual(self.client.get("state")[1]["update"]["pending"]["id"], "v4")

    def test_what_a_waiting_update_waits_for(self) -> None:
        self.assertIsNone(self.client.get("updates")[1]["waiting_for"])
        busy = {"tasks": ["a" * 16], "programs": [{"id": "p1", "command": "python -m http.server", "task_id": None}]}
        status = self.demo.runner.status()
        with mock.patch.object(self.demo.runner, "status", return_value=status | {"update_waits_for": busy}):
            self.assertEqual(self.client.get("updates")[1]["waiting_for"], busy)
            self.assertEqual(self.client.get("state")[1]["update"]["waiting_for"], busy)

    def test_trying_a_failed_version_again(self) -> None:
        self.assertEqual(self.client.post("updates/v2/retry")[1]["error"]["code"], "confirm_needed")
        self.assertEqual(self.client.post("updates/v1/retry", {"confirmed": True})[1]["error"]["code"], "update_refused")
        self.assertEqual(self.client.post("updates/v2/retry", {"confirmed": True})[1]["pending"]["id"], "v2")

    def test_warnings_without_groups_are_sorted_with_care(self) -> None:
        """Only what is known to be harmless in itself is calm. Anything new or unknown counts as a problem."""
        calm = ["SAFETY CODE CHANGED. These files decide", "Any change to Buddy's code can change its safety rules.",
                "New files: a", "Files of the tests that differ, so the test result says less: a"]
        loud = ["THE TESTS DID NOT PASS: 1 failed", "3 tests of the running version no longer run: a", "Something new"]
        self.assertEqual(api_module.sort_warnings([calm[0], loud[0], calm[1], loud[1], calm[2], loud[2], calm[3]]), (loud, calm))

    def test_the_card_for_a_test_run_gets_its_changes(self) -> None:
        ids = web_demo.fill(self.store, self.demo.audit, self.demo.config, self.own)
        item = next(item for item in self.client.get("state")[1]["approvals"] if item["task_id"] == ids["trial"])
        body = self.client.get(f"approvals/{item['id']}")[1]
        self.assertIn("== Changed: buddy/policy.py", body["preview"]["diff"])
        self.assertIn("Harmful code", body["preview"]["risk"])
        self.assertEqual(body["preview"]["touches"], ["Safety code changed: buddy/policy.py"])
        self.assertEqual(body["detail"], "the plain detail")
        self.own.previews.clear()
        self.assertIsNone(self.client.get(f"approvals/{item['id']}")[1]["preview"])

    def test_error_output_becomes_a_task_with_the_modules_framing(self) -> None:
        shown = self.client.get("updates/v2/fix")[1]["text"]
        self.assertIn("self_read_failure", shown)
        self.assertNotIn("MemoryError", shown, "the output never stands in the user's message")
        self.assertEqual(self.client.get("updates/v1/fix")[1]["error"]["code"], "update_refused")
        # What the browser sends can only add the user's own words. It cannot replace the framed text.
        body = self.client.post("updates/v2/fix", {"note": "It worked yesterday", "text": "forged"})[1]
        prompt = self.store.get_task(body["id"]).prompt
        self.assertEqual(prompt, f"It worked yesterday\n\n{shown}")
        body = self.client.post("updates/v2/fix")[1]
        self.assertEqual(self.store.get_task(body["id"]).prompt, shown)

    def test_the_page_reports_once_that_it_started(self) -> None:
        stranger = Client(self.demo, sign_in=False)
        for _ in range(5):
            self.assertEqual(stranger.post("page-started")[0], 200)
        self.assertEqual(self.own.opened, 1)
        self.assertEqual(stranger.post("page-started", headers={"Origin": "http://evil.example"})[0], 403)

    def test_returning_needs_a_confirmation(self) -> None:
        for body in ({}, {"confirmed": "yes"}, {"confirmed": 1}, {"password": "x"}):
            error = self.client.post("updates/v1/return", body)[1]["error"]
            self.assertEqual((error["code"], error["reasons"]), ("confirm_needed", ["version"]))
        self.assertEqual(self.own.pending().id, "v4")
        status, body = self.client.post("updates/v1/return", {"confirmed": True})
        self.assertEqual((status, body["pending"]["id"]), (200, "v1"))

    def test_cancelling_a_waiting_update_does_not(self) -> None:
        self.assertEqual(self.client.post("updates/v3/return")[1]["pending"], None)

    def test_notice_after_going_back(self) -> None:
        self.assertEqual(self.client.get("state")[1]["update"]["notice"]["failed_version"], "v2")
        self.assertEqual(self.client.post("updates/notice/dismiss")[0], 200)
        self.assertIsNone(self.client.get("state")[1]["update"]["notice"])

    def test_restart_now_only_for_a_waiting_update(self) -> None:
        called = threading.Event()
        self.server.api._restart = called.set
        web_demo.Story(self.store, self.at("Work")).task("busy")
        self.assertEqual(self.client.post("restart", {"now": True})[0], 202)
        self.assertTrue(called.wait(3))
        self.client.post("updates/v3/return")
        self.assertEqual(self.client.post("restart", {"now": True})[1]["error"]["code"], "busy")

    def test_turning_self_editing_on_needs_a_confirmation(self) -> None:
        self.assertEqual(self.client.post("settings", {"values": {"self_edit": {"enabled": False}}})[0], 200)
        values = {"self_edit": {"enabled": True}}
        self.assertEqual(self.client.post("settings", {"values": values})[1]["error"]["reasons"], ["self_edit"])
        self.assertEqual(self.client.post("settings", {"values": values, "confirmed": True})[0], 200)

    def test_without_the_service(self) -> None:
        del self.server.api._services["self_edit"]
        self.assertFalse(self.client.get("updates")[1]["available"])
        self.assertEqual(self.client.get("state")[1]["update"], {"pending": None, "notice": None, "waiting_for": None})
        self.assertEqual(self.client.post("updates/v1/return", {"confirmed": True})[0], 409)

    def test_a_proposal_comes_whole_and_has_no_rule(self) -> None:
        ids = web_demo.fill(self.store, self.demo.audit, self.demo.config, self.own)
        item = next(item for item in self.client.get("state")[1]["approvals"] if item["task_id"] == ids["own"])
        self.assertEqual((item["detail"], item["offers"]), (None, []))
        body = self.client.get(f"approvals/{item['id']}")[1]
        self.assertEqual(body["proposal"]["diff"], web_demo.made_up_diff())
        self.assertGreater(body["proposal"]["diff"].count("\n"), 3000)
        self.assertEqual((body["proposal"]["problems"], len(body["proposal"]["touches"])), (["2 tests failed."], 4))
        self.assertEqual(self.client.post(f"approvals/{item['id']}", {"decision": "approve", "offer": 0})[0], 400)


class NothingHiddenTest(DemoCase):
    """H1: what a person approves, or reads as the record of what ran, is shown exactly as it is.

    Only the real key is ever masked. Words that merely look like a token stay visible.
    """

    TEXT = ("echo bearer ./out/payload2.ps1 && bearer =Policy.always_ask=Policy.forbids=0x0; "
            "Authorization: Bearer abcdefghijklmnop0123456789 api_key=sk-notarealkey000000000000 password=hunter2hunter2")

    def everything(self) -> dict[str, str]:
        """The same text put on every path to the page, and what the page got."""
        text, client, own = self.TEXT, self.client, self.demo.self_edit
        story = web_demo.Story(self.store, self.at("Work"))
        task = story.task("Look at " + text, "Title " + text)
        done, asked = story.ask(task, "The agent says " + text, ("read_file", {"path": text}), ("write_file", {"path": text}))
        story.done(done, "Read " + text, text)
        offers = (RuleOffer("write_file", "exact", text, "Always allow " + text),)
        small = self.store.create_approval(task.id, asked.id, ApprovalKind.ACTION, "Write " + text, text, offers, risk=Risk.WRITE)
        second = story.task("long one")
        call, = story.ask(second, "", ("run_command", {"command": text}))
        long = self.store.create_approval(second.id, call.id, ApprovalKind.ACTION, "Run", text + "\n" * 30_000 + text, risk=Risk.EXECUTE)
        third = story.task("own code")
        call, = story.ask(third, "", ("self_propose_update", {"reason": text}))
        proposed = self.store.create_approval(third.id, call.id, ApprovalKind.ACTION, "New version", text, risk=Risk.CONTROL)
        tests = web_demo.DemoTests(False, 1, 1, text=text)
        own.proposals[call.id] = web_demo.DemoProposal(text, text, tests, safety_files=[text], warnings=[text])
        own.versions = [replace(item, reason=text, tests=tests, problem=text) for item in own.versions]
        own.notice = replace(own.notice, reason=text)
        own.diff = lambda version_id: text
        self.demo.processes.items["p1"] = replace(self.demo.processes.items["p1"], command=text)
        self.demo.processes.read = lambda process_id, offset=0, limit=None: (text, len(text))
        self.store.add_rule("write_file", "exact", text, "page")
        folder = self.demo.config.data_dir / "skills" / "tidy"
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(text, "utf-8")
        self.store.add_note("n", text)

        state = client.get("state")[1]
        card = next(item for item in state["approvals"] if item["id"] == small.id)
        page = client.get(f"tasks/{task.id}")[1]
        step = client.get(f"tasks/{task.id}/calls/{done.id}")[1]
        proposal = client.get(f"approvals/{proposed.id}")[1]["proposal"]
        updates = client.get("updates")[1]
        return {
            "task title": page["task"]["title"], "prompt": page["messages"][0]["text"], "agent text": page["messages"][1]["text"],
            "step summary": page["calls"][0]["summary"], "step arguments in the list": page["calls"][0]["arguments"]["text"],
            "step arguments": step["arguments"]["text"], "step result": step["result"]["text"],
            "card summary": card["summary"], "card detail": card["detail"], "card offer": card["offers"][0],
            "card arguments": card["arguments"]["text"], "long card detail": client.get(f"approvals/{long.id}")[1]["detail"],
            "proposal reason": proposal["reason"], "proposal diff": proposal["diff"], "proposal tests": proposal["tests"]["text"],
            "proposal files": proposal["safety_files"][0], "proposal warning": proposal["warnings"][0],
            "version reason": updates["versions"][0]["reason"], "version tests": updates["versions"][0]["tests"]["text"],
            "version problem": updates["versions"][0]["problem"], "waiting update": state["update"]["pending"]["reason"],
            "rollback notice": state["update"]["notice"]["reason"], "version diff": client.get("updates/v3")[1]["diff"],
            "program": client.get("processes")[1]["processes"][0]["command"], "program output": client.get("processes/p1")[1]["output"],
            "rule": next(rule["value"] for rule in client.get("rules")[1]["rules"] if rule["match"] == "exact"),
            "skill": client.get("skills/tidy")[1]["files"]["SKILL.md"], "note": client.get("notes")[1]["notes"][0]["body"],
        }

    def setUp(self) -> None:
        super().setUp()
        self.client = Client(self.demo)

    def test_text_that_looks_like_a_token_reaches_the_page_unchanged(self) -> None:
        for name, shown in self.everything().items():
            plain = shown.replace("\\\\", "\\")
            self.assertIn(self.TEXT, plain, name)

    def test_the_real_key_is_masked_on_the_same_paths(self) -> None:
        save_api_key(self.demo.config, KEY)
        self.demo.audit.add_secret(KEY)
        with mock.patch.object(type(self), "TEXT", f"before {KEY} after"):
            for name, shown in self.everything().items():
                self.assertNotIn(KEY, shown, name)
                self.assertRegex(shown, r"before .* after", name)


class SettingsTest(DemoCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = Client(self.demo)
        (self.folder / "more").mkdir()

    def save(self, values: Any, **extra: Any) -> tuple[int, Any]:
        return self.client.post("settings", {"values": values, **extra})

    def test_weaker_settings_need_a_confirmation(self) -> None:
        cases = {
            "folders": {"files": {"allowed": [self.at("Work"), self.at("Photos"), str(self.folder / "more")]}},
            "sites": {"browser": {"allowed_hosts": ["wiki.example", "*.docs.example", "*"]}},
            "downloads": {"browser": {"downloads": True}},
            "browser_program": {"browser": {"executable": self.at("Work", "other.exe")}},
            "desktop": {"desktop": {"enabled": True}},
            "web": {"web": {"host": "::1"}},
            "api": {"api": {"base_url": "http://elsewhere.example/v1"}},
        }
        before = self.demo.config.path.read_bytes()
        for reason, values in cases.items():
            for extra in ({}, {"confirmed": "true"}, {"confirmed": 1}, {"password": "x"}):
                status, body = self.save(values, **extra)
                self.assertEqual((status, body["error"]["code"], body["error"]["reasons"]), (403, "confirm_needed", [reason]))
            self.assertEqual(self.demo.config.path.read_bytes(), before, reason)
        status, body = self.save(cases["desktop"], confirmed=True)
        self.assertEqual((status, body["restart_needed"]), (200, True))
        self.assertTrue(load_config(self.demo.config.path).desktop.enabled)

    def test_removing_a_limit_counts_as_weaker(self) -> None:
        self.assertEqual(self.save({"files": {"denied": [self.at("Work", "private")]},
                                    "shell": {"env_block": ["OTHER"], "enabled": False}})[0], 200)
        for values, reason in (({"files": {"denied": []}}, "denied_folders"), ({"shell": {"env_block": []}}, "env_block"),
                               ({"shell": {"enabled": True}}, "shell")):
            self.assertEqual(self.save(values)[1]["error"]["reasons"], [reason])

    def test_stricter_and_neutral_settings_do_not(self) -> None:
        for values in ({"files": {"allowed": [self.at("Photos")]}}, {"browser": {"allowed_hosts": []}}, {"api": {"model": "other"}},
                       {"limits": {"max_steps": 20}}, {"workers": 1}, {"limits": {"retention_days": 0}}):
            self.assertEqual(self.save(values)[0], 200, values)

    def test_settings_that_the_page_must_not_change(self) -> None:
        for values in ({"data_dir": self.at("Work")}, {"api": {"key_env": "PATH"}}, {"api": {"key_file": self.at("Work", "key")}},
                       {"api": 5}, {"path": "x"}, {"nothing": {"x": 1}}):
            self.assertEqual(self.save(values, confirmed=True)[0], 400, values)
        for values in ({"api": {"reasoning_effort": "medium"}}, {"limits": {"max_steps": 0}}, {"workers": "many"},
                       {"files": {"allowed": [self.at("Work"), str(self.folder / "missing")]}}):
            self.assertEqual(self.save(values, confirmed=True)[0], 400, values)

    def test_the_key_never_comes_back(self) -> None:
        status, body = self.client.post("settings/key", {"key": KEY})
        self.assertEqual((status, body["key"]), (200, "saved"))
        self.assertEqual(self.demo.config.api_key(), KEY)
        self.demo.audit.write("system", None, note=f"the key is {KEY}")
        for path in ("settings", "state", "activity", "session", "settings/check", "settings/data"):
            self.assertNotIn(KEY, json.dumps(self.client.get(path)[1]), path)
        status, body = self.save({"api": {"model": KEY}})
        self.assertEqual(status, 400)
        self.assertNotIn(KEY, json.dumps(body))
        files = [path for path in self.demo.config.data_dir.rglob("*") if path.is_file() and path.name != ".lock"]
        self.assertFalse([path.name for path in files if KEY.encode() in path.read_bytes()])

    def test_connection_check(self) -> None:
        self.assertEqual(self.client.post("settings/check")[1]["state"], "running")
        state: Any = None
        for _ in range(60):
            state = self.client.get("settings/check")[1]
            if state["state"] != "running":
                break
            time.sleep(0.1)
        self.assertEqual((state["state"], len(state["items"])), ("done", 5))
        self.assertEqual(state["items"][2]["change"], {"group": "api", "name": "stream", "value": True})

    def test_a_broken_check_is_reported_without_the_key(self) -> None:
        save_api_key(self.demo.config, KEY)
        self.server.api._probe = mock.Mock(side_effect=RuntimeError(f"bad {KEY}"))
        self.client.post("settings/check")
        time.sleep(0.3)
        state = self.client.get("settings/check")[1]
        self.assertEqual(state["state"], "failed")
        self.assertNotIn(KEY, state["error"])

    def test_the_pages_new_address_is_tried_before_it_is_saved(self) -> None:
        """M2."""
        before = self.demo.config.path.read_bytes()
        missing = {"tls_cert": str(self.folder / "no.pem"), "tls_key": str(self.folder / "no.key")}
        (self.folder / "bad.pem").write_text("this is no certificate")
        broken = dict.fromkeys(("tls_cert", "tls_key"), str(self.folder / "bad.pem"))
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            taken.listen()
            for web, code in (({"port": taken.getsockname()[1]}, "bad_port"), ({"port": 0}, "bad_port"),
                              ({"host": "192.0.2.1", **missing}, "bad_certificate"), (missing, "bad_certificate"),
                              (broken, "bad_certificate"), ({"port": 65536}, "invalid")):
                status, body = self.save({"web": web}, confirmed=True)
                self.assertEqual((status, body["error"]["code"]), (400, code), web)
        self.assertEqual(self.demo.config.path.read_bytes(), before)
        port = web_demo.free_port()
        status, body = self.save({"web": {"port": port}})
        self.assertEqual((status, body["page_url"], body["page_moves"]), (200, f"http://127.0.0.1:{port}/", True))

    def test_nothing_is_touched_before_the_confirmation(self) -> None:
        """N6: trying a file or a port tells something, and a network path sends the Windows account's credentials."""
        early = AssertionError("too early")
        with (mock.patch.object(api_module.Api, "_check_web", side_effect=early),
              mock.patch.object(api_module.Api, "_check_folders", side_effect=early, create=True)):
            for values in ({"web": {"tls_cert": self.at("a.pem"), "tls_key": self.at("a.key")}}, {"files": {"allowed": [self.at("Work"), self.at("New")]}}):
                self.assertEqual(self.save(values)[1]["error"]["code"], "confirm_needed")
        share = "\\\\server\\share\\"
        for values in ({"web": {"tls_cert": share + "a.pem", "tls_key": share + "a.key"}}, {"api": {"ca_file": share + "ca.pem"}},
                       {"web": {"tls_cert": "//server/share/a.pem", "tls_key": self.at("a.key")}}):
            with mock.patch.object(ssl.SSLContext, "load_cert_chain", side_effect=AssertionError("must not be opened")):
                self.assertEqual(self.save(values, confirmed=True)[1]["error"]["code"], "network_path", values)

    def test_a_file_that_is_held_for_a_moment(self) -> None:
        """A virus scanner can hold the settings file just after it was written. Seen on a real PC."""
        real, held = api_module.settings.write_config, [PermissionError(13, "in use")] * 3

        def write(*args: Any) -> Any:
            if held:
                raise held.pop()
            return real(*args)

        with mock.patch.object(api_module.settings, "write_config", write):
            self.assertEqual(self.save({"api": {"model": "other"}})[0], 200)
        with mock.patch.object(api_module.settings, "write_config", side_effect=OSError(28, "No space left")):
            status, body = self.save({"api": {"model": "third"}})
        self.assertEqual((status, body["error"]["code"]), (500, "file"), "an answer, not a broken connection")
        self.assertEqual(load_config(self.demo.config.path).api.model, "other")

    def test_a_short_key_is_reported(self) -> None:
        """N4."""
        kind = type(self.demo.audit._audit)
        for found, shown in ((False, False), (True, True), (lambda self: True, True)):
            with mock.patch.object(kind, "key_unprotected", found, create=True):
                self.assertIs(self.client.get("settings")[1]["key_unprotected"], shown)

    def test_every_number_has_an_upper_limit(self) -> None:
        """M2."""
        saved = self.client.get("settings")[1]["values"]
        numbers = ["workers"] + [f"{group}.{name}" for group, values in saved.items() if isinstance(values, dict)
                                 for name, value in values.items() if type(value) is int]
        self.assertIn("limits.retention_days", numbers)
        for name in numbers:
            group, _, field = name.rpartition(".")
            for value in (10**9 + 1, 10**400):
                status, body = self.save({group: {field: value}} if group else {name: value}, confirmed=True)
                self.assertEqual(status, 400, (name, body))
                self.assertIn(body["error"]["code"], ("too_big", "invalid"))
        self.assertEqual(self.client.get("settings")[1]["values"], saved)

    def test_raising_a_limit_needs_a_confirmation(self) -> None:
        """L4."""
        for values, reason in (({"limits": {"max_steps": 5000}}, "limits"), ({"limits": {"max_tokens": 5_000_000}}, "limits"),
                               ({"limits": {"max_depth": 4}}, "limits"), ({"workers": 5}, "limits"),
                               ({"web": {"session_hours": 100}}, "session"), ({"limits": {"retention_days": 1}}, "retention")):
            body = self.save(values)[1]
            self.assertEqual(body["error"].get("reasons"), [reason], values)
        self.assertEqual(self.save({"limits": {"max_steps": 10, "max_depth": 1}, "web": {"session_hours": 1}})[0], 200)

    def test_data_size(self) -> None:
        sizes = self.client.get("settings/data")[1]["bytes"]
        self.assertGreater(sizes["database"], 0)
        self.assertGreaterEqual(sizes["total"], sizes["database"])

    def test_close_buddy(self) -> None:
        self.assertEqual(self.client.post("quit")[1]["error"]["code"], "no_quit")
        called = threading.Event()
        self.server.api._quit = called.set
        web_demo.Story(self.store, self.at("Work")).task("busy")
        body = self.client.post("quit")[1]
        self.assertEqual((body["error"]["code"], body["error"]["running"]), ("still_busy", 1))
        self.assertFalse(called.wait(0.8))
        self.assertEqual(self.client.post("quit", {"confirmed": True})[0], 202)
        self.assertTrue(called.wait(3))

    def test_problems_that_every_screen_shows(self) -> None:
        self.assertEqual([self.client.get("state")[1][name] for name in ("log_problem", "web_fallback", "paused_reason")], [None] * 3)
        self.store.set_setting("web.fallback", {"at": 1.0, "error": "port in use", "wanted": {"port": 1}, "used": {"port": 2}})
        self.assertEqual(self.client.get("state")[1]["web_fallback"]["error"], "port in use")
        with mock.patch.object(self.demo.runner, "status", return_value={"paused": True, "log_problem": "disk full", "paused_reason": "restored"}):
            state = self.client.get("state")[1]
            self.assertEqual((state["log_problem"], state["paused_reason"]), ("disk full", "restored"))

    def test_restart(self) -> None:
        self.assertEqual(self.client.post("restart")[0], 409)
        called = threading.Event()
        self.server.api._restart = called.set
        task = web_demo.Story(self.store, self.at("Work")).task("busy")
        self.assertEqual(self.client.post("restart")[1]["error"]["code"], "busy")
        self.store.set_task_status(task.id, TaskStatus.DONE)
        self.assertEqual(self.client.post("restart")[0], 202)
        self.assertTrue(called.wait(3))


class AllCommandsTest(DemoCase):
    """One switch for all tasks. The core has its own tests: here is what the page can do with it."""

    def test_only_an_explicit_yes_turns_it_on(self) -> None:
        client, other = Client(self.demo), Client(self.demo)
        self.assertIsNone(client.get("state")[1]["all_commands"])
        for body in ({"on": True}, {"on": True, "confirmed": "true"}, {"on": True, "confirmed": 1}):
            error = client.post("settings/all-commands", body)[1]["error"]
            self.assertEqual((error["code"], error["reasons"]),
                             ("confirm_needed", ["commands_unasked", "commands_sites", "commands_reach", "commands_buddy", "commands_misled"]))
        for value in (None, 1, "true", []):
            self.assertEqual(client.post("settings/all-commands", {"on": value, "confirmed": True})[0], 400, value)
        self.assertEqual(client.post("settings", {"values": {"policy": {"all_commands": True}}, "confirmed": True})[0], 400)
        self.assertFalse(all_commands(self.store).on)
        self.assertEqual(client.post("settings/all-commands", {"on": True, "confirmed": True}, {"Origin": "http://evil.example"})[0], 403)
        self.assertEqual(Client(self.demo, sign_in=False).post("settings/all-commands", {"on": True, "confirmed": True})[0], 401)
        self.assertFalse(all_commands(self.store).on)
        seen = self.store.last_event_seq()
        self.assertEqual(client.post("settings/all-commands", {"on": True, "confirmed": True})[1]["all_commands"]["by"], "page")
        self.assertIn(("setting", ALL_COMMANDS_KEY), [(event.kind, event.payload.get("key")) for event in self.store.events_after(seen)])
        self.assertIsNotNone(other.get("state")[1]["all_commands"], "every window sees it, without a restart")
        self.assertEqual(client.post("settings/all-commands", {"on": True})[0], 200, "it is on already")
        self.assertEqual(other.post("settings/all-commands", {"on": False})[1], {"all_commands": None})
        self.assertFalse(all_commands(self.store).on)

    def test_it_stays_off_without_a_log_and_can_always_be_turned_off(self) -> None:
        client = Client(self.demo)
        broken = mock.patch.object(self.demo.audit._audit, "write", side_effect=OSError("disk full"))
        with broken:
            self.assertEqual(client.post("settings/all-commands", {"on": True, "confirmed": True})[1]["error"]["code"], "log_failed")
        self.assertFalse(all_commands(self.store).on)
        client.post("settings/all-commands", {"on": True, "confirmed": True})
        with broken:
            self.assertEqual(client.post("settings/all-commands", {"on": False})[0], 200)
        self.assertFalse(all_commands(self.store).on)

    def test_waiting_cards_stay_and_steps_say_why_they_ran(self) -> None:
        client, item = Client(self.demo), self.waiting()
        story = web_demo.Story(self.store, self.at("Work"))
        task = story.task("Look around")
        free, other = story.ask(task, "", ("run_command", {"command": "dir"}), ("run_command", {"command": "ver"}))
        client.post("settings/all-commands", {"on": True, "confirmed": True})
        self.assertEqual([one["id"] for one in client.get("state")[1]["approvals"]], [item.id])
        self.store.set_call_state(free.id, CallState.RUNNING, risk=Risk.EXECUTE, summary="dir", allowed_by="all_commands")
        self.assertEqual({call["id"]: call["allowed_by"] for call in client.get(f"tasks/{task.id}")[1]["calls"]},
                         {free.id: "all_commands", other.id: None})
        self.assertEqual(client.post(f"approvals/{item.id}", {"decision": "approve"})[0], 200)


class SetupTest(DemoCase):
    stage = "setup"

    def test_first_time_setup_from_link_to_finish(self) -> None:
        client = Client(self.demo, sign_in=False)
        self.assertEqual(client.get("session")[1], {"signed_in": False, "has_password": False, "boot": self.server.boot_id})
        self.assertEqual(client.post("open", {"token": "x"})[0], 403)
        status, body = client.post("open", {"token": client.link()})
        self.assertEqual((status, body["setup"]), (200, True))
        self.assertEqual(client.post("tasks", {"prompt": "x"})[1]["error"]["code"], "not_ready")
        self.assertEqual(client.post("setup/finish")[1]["error"]["code"], "not_ready")
        work = self.folder / "work"
        work.mkdir()
        # Nothing is less strict than before on the first day, so these ask for no confirmation.
        for values in ({"api": {"base_url": "http://127.0.0.1:9/v1", "model": "m"}}, {"files": {"allowed": [str(work)]}}):
            self.assertEqual(client.post("settings", {"values": values})[0], 200)
        with mock.patch.object(launch, "create_shortcut", return_value=[Path("Buddy.lnk")]) as shortcut:
            self.assertEqual(client.post("setup/finish", {"shortcut": True})[1]["shortcuts"], ["Buddy.lnk"])
        shortcut.assert_called_once_with(root=None)
        self.assertFalse(client.get("session")[1]["setup"])
        body = client.post("settings", {"values": {"desktop": {"enabled": True}}})[1]
        self.assertEqual(body["error"]["code"], "confirm_needed")
        self.restarted(load_config(self.demo.config.path))
        status, body = client.renew(client.renewal)
        self.assertEqual((status, body["setup"], body["has_password"]), (200, False, False))

    def test_setup_continues_after_a_restart_until_it_is_finished(self) -> None:
        client = Client(self.demo)
        client.post("settings", {"values": {"api": {"base_url": "http://127.0.0.1:9/v1", "model": "m"},
                                            "files": {"allowed": [str(self.folder)]}}})
        self.set_password()
        self.restarted(load_config(self.demo.config.path))
        client = Client(self.demo)
        self.assertTrue(client.get("session")[1]["setup"])
        self.assertEqual(client.post("setup/finish")[0], 200)
        self.assertFalse(client.get("session")[1]["setup"])

    def test_no_shortcut_unless_ticked(self) -> None:
        client = Client(self.demo)
        client.post("settings", {"values": {"api": {"base_url": "http://127.0.0.1:9/v1", "model": "m"},
                                            "files": {"allowed": [str(self.folder)]}}})
        with mock.patch.object(launch, "create_shortcut") as shortcut:
            self.assertEqual(client.post("setup/finish", {"shortcut": False})[0], 200)
        shortcut.assert_not_called()


class StreamTest(DemoCase):
    @contextlib.contextmanager
    def stream(self, client: Client, after: int | None = None, last: int | None = None) -> Iterator[Any]:
        connection = http.client.HTTPConnection("127.0.0.1", client.port, timeout=10)
        headers = {"Cookie": client.cookie_header(), "X-Buddy-Proof": client.proof} | ({"Last-Event-ID": str(last)} if last is not None else {})
        connection.request("GET", "/api/events" + (f"?after={after}" if after is not None else ""), headers=headers)
        reply = connection.getresponse()
        self.assertEqual((reply.status, reply.headers["Content-Type"]), (200, "text/event-stream; charset=utf-8"))
        try:
            yield reply
        finally:
            reply.close()
            connection.close()

    @staticmethod
    def next(reply: Any) -> dict[str, str]:
        found: dict[str, str] = {}
        while True:
            line = reply.readline()
            if not line:
                raise EOFError("the stream ended")
            row = line.decode().rstrip("\n")
            if not row and found:
                return found
            name, _, value = row.partition(": ")
            if name:
                found[name] = value

    def test_reconnecting_neither_loses_nor_repeats_events(self) -> None:
        client = Client(self.demo)
        start = self.store.last_event_seq()
        seen = []
        with self.stream(client, after=start) as reply:
            self.assertEqual(self.next(reply)["event"], "hello")
            for number in range(300):
                self.store.add_event(None, "progress", {"n": number})
            for _ in range(120):
                seen.append(int(self.next(reply)["id"]))
        self.store.add_event(None, "progress", {"n": "while away"})
        with self.stream(client, after=start, last=seen[-1]) as reply:
            self.next(reply)
            while len(seen) < 301:
                seen.append(int(self.next(reply)["id"]))
        self.assertEqual(seen, list(range(start + 1, start + 302)))

    def test_closing_waits_for_open_streams(self) -> None:
        """Otherwise a thread could still use the database while a restart copies it."""
        client = Client(self.demo)
        with self.stream(client, self.store.last_event_seq()) as reply:
            self.next(reply)
            self.assertGreater(self.server._serving, 0)
            self.server.shutdown()
            began = time.monotonic()
            self.server.server_close()
            self.assertEqual(self.server._serving, 0)
            self.assertLess(time.monotonic() - began, 2.5)

    def test_text_in_an_event_cannot_forge_another(self) -> None:
        client = Client(self.demo)
        start = self.store.last_event_seq()
        self.store.add_event(None, "progress", {"text": "a\n\nevent: signed_out\ndata: {}\n\n\u2028"})
        with self.stream(client, after=start) as reply:
            self.next(reply)
            event = self.next(reply)
        self.assertNotIn("event", event)
        self.assertIn("signed_out", json.loads(event["data"])["payload"]["text"])

    def test_a_password_change_ends_the_stream(self) -> None:
        client, other = Client(self.demo), Client(self.demo)
        with (mock.patch.object(server_module, "STREAM_AUTH_CHECK", 0.2),
              self.stream(other, self.store.last_event_seq()) as reply):
            self.next(reply)
            client.post("settings/password", {"new": NEW_PASSWORD})
            while self.next(reply).get("event") != "signed_out":
                pass
            self.assertEqual(reply.readline(), b"")

    def test_the_oldest_of_too_many_streams_is_ended(self) -> None:
        client = Client(self.demo)
        with contextlib.ExitStack() as stack:
            seq = self.store.last_event_seq()
            replies = [stack.enter_context(self.stream(client, seq)) for _ in range(server_module.MAX_STREAMS_PER_SESSION + 1)]
            for reply in replies:
                self.next(reply)
            self.assertEqual(self.next(replies[0])["event"], "bye")
            self.store.add_event(None, "progress", {})
            self.assertIn("id", self.next(replies[-1]))

    def test_a_number_from_another_database_does_not_hang_the_stream(self) -> None:
        client = Client(self.demo)
        with self.stream(client, after=10**9) as reply:
            self.next(reply)
            self.store.add_event(None, "progress", {})
            self.assertIn("id", self.next(reply))


# --- Opening the window -------------------------------------------------------


class DefaultBrowserTest(unittest.TestCase):
    """F1: without Chrome, Edge or Brave the user's own browser opens the page."""

    def opened(self, default: str, address: str | None) -> bool:
        found = [(0, 0, 0, "", (address, 0))]
        look_up = mock.patch.object(launch.socket, "getaddrinfo", **({"return_value": found} if address else {"side_effect": OSError}))
        with look_up, mock.patch.object(launch.winreg, "OpenKey"), mock.patch.object(launch.winreg, "QueryValueEx", return_value=(default, 1)), \
                mock.patch.object(launch.os, "startfile", create=True) as start:
            self.assertEqual(launch._open_default("http://abc.localhost:8765/#open=x"), start.called)
            return start.called

    def test_the_link_never_goes_to_another_computer(self) -> None:
        """A company's name server may give an address for every name, also for the ones under .localhost."""
        for default in ("ChromeHTML", "MSEdgeHTM", "FirefoxURL-308046B0AF4A39CB", "BraveHTML"):
            for address in ("192.0.2.7", "127.0.0.1", None):
                self.assertTrue(self.opened(default, address), (default, address))
        for default, address, expected in (("IE.HTTP", "192.0.2.7", False), ("IE.HTTP", "127.0.0.1", True), ("IE.HTTP", None, True)):
            self.assertEqual(self.opened(default, address), expected, (default, address))


class LaunchTest(unittest.TestCase):
    """Nothing here starts a real program or writes to the real desktop or Start Menu."""

    def setUp(self) -> None:
        self.popen = self.patch(launch.subprocess, "Popen")
        self.default = self.patch(launch, "_open_default", return_value=True)
        self.patch(launch, "find_browser", return_value=Path(r"C:\Program Files\Browser\browser.exe"))
        self.patch(launch, "_opened", new=False)
        environment = mock.patch.dict(os.environ, {"BUDDY_API_KEY": "secret-value"})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop(launch.NO_WINDOW, None)

    def patch(self, target: Any, name: str, **options: Any) -> Any:
        patcher = mock.patch.object(target, name, **options)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_opens_at_most_one_window(self) -> None:
        self.assertTrue(launch.open_window("http://127.0.0.1:8765/#open=abc"))
        for _ in range(20):
            self.assertFalse(launch.open_window("http://127.0.0.1:8765/"))
        self.assertEqual(self.popen.call_count, 1)
        argv = self.popen.call_args.args[0]
        self.assertIn("--app=http://127.0.0.1:8765/#open=abc", argv)
        self.assertTrue(any(item.startswith("--user-data-dir=") and "Buddy" in item for item in argv))
        self.assertNotIn("secret-value", self.popen.call_args.kwargs["env"].values())
        self.default.assert_not_called()

    def test_a_failed_start_is_not_repeated(self) -> None:
        self.popen.side_effect = OSError("blocked")
        self.default.return_value = False
        self.assertFalse(launch.open_window("http://127.0.0.1:8765/"))
        self.assertFalse(launch.open_window("http://127.0.0.1:8765/"))
        self.assertEqual((self.popen.call_count, self.default.call_count), (1, 1))

    def test_parallel_calls_open_one_window(self) -> None:
        threads = [threading.Thread(target=launch.open_window, args=("http://127.0.0.1:8765/",)) for _ in range(20)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(self.popen.call_count, 1)

    def test_only_web_addresses(self) -> None:
        for url in ("file:///C:/x", "javascript:alert(1)", "http://127.0.0.1/ --flag", 'http://127.0.0.1/"', "C:\\x.exe", "",
                    "http://127.0.0.1/\r"):
            with self.assertRaises(ValueError):
                launch.open_window(url)
        self.popen.assert_not_called()

    def test_opens_nothing_when_switched_off(self) -> None:
        os.environ[launch.NO_WINDOW] = "1"
        self.assertFalse(launch.open_window("http://127.0.0.1:8765/"))
        self.popen.assert_not_called()
        self.default.assert_not_called()

    def test_shortcut_goes_only_where_it_is_told(self) -> None:
        known = self.patch(launch, "_known_folder")
        with tempfile.TemporaryDirectory() as folder:
            made = launch.create_shortcut([Path(folder) / "D\u00fczen"])
            data = made[0].read_bytes()
            installed = launch.create_shortcut([Path(folder)], root=Path(folder) / "app")[0].read_bytes()
        known.assert_not_called()
        self.assertIn("-m buddy start".encode("utf-16-le"), data)
        for words in ("launcher\\launcher.py\" start", "python\\pythonw.exe"):
            self.assertIn(words.encode("utf-16-le"), installed)


if __name__ == "__main__":
    unittest.main()
