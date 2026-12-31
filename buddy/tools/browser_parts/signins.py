"""Lasting sign-ins: what a site keeps in the browser after the user signed in, encrypted, one file for each host.

After a sign-in by hand in the window (window.py) or from the pop-up (login.py), Buddy keeps the cookies and the storage of
that one site. A task gets them in a browser context of its own (engine.py), after its own question.

Name and password from the pop-up are kept only if the user wants that, in a file of their own. They go to that pop-up and
nowhere else: no tool of the model can ask for them.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import threading
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ...config import _dpapi
from .errors import BrowserError
from .sites import canonical_host

MAX_STATE_BYTES = 20 * 2**20
_USUAL_PORTS = {80, 443}


def host_and_ports(host: str) -> tuple[str, set[int]]:
    """The name in a key such as "app.example:8443", and the ports that belong to it."""
    parts = urlsplit(f"//{host}")
    return canonical_host(parts.hostname or ""), {parts.port} if parts.port else _USUAL_PORTS


def covers(cookie: dict[str, Any], name: str) -> bool:
    """Whether the browser would send this cookie to the host."""
    domain = str(cookie.get("domain", "")).lower()
    return domain == name or (domain.startswith(".") and (name == domain[1:] or name.endswith(domain)))


def only_for(state: dict[str, Any], host: str, origin: str, newest_is_wide: bool = False) -> dict[str, Any]:
    """The part of a browser's storage that belongs to one site, changed so that no other site gets any of it.

    A site can set a cookie for a whole company ("Domain=.corp.example"). It is kept for this host alone. A cookie for frames
    in other sites (SameSite=None) is kept as Lax, so that no other site can use the sign-in through a frame. One from an
    https site never goes out unencrypted. ``newest_is_wide`` says which one counts when a cookie is there both ways.
    """
    name, _ports = host_and_ports(host)
    encrypted = origin.startswith("https://")
    found: dict[tuple[str, str], dict[str, Any]] = {}
    fitting = [cookie for cookie in state.get("cookies") or [] if covers(cookie, name) and not cookie.get("partitionKey")]
    for cookie in sorted(fitting, key=lambda item: str(item["domain"]).startswith(".") == newest_is_wide):  # the last one counts
        found[cookie["name"], cookie.get("path", "/")] = {
            "name": cookie["name"], "value": cookie["value"], "domain": name, "path": cookie.get("path", "/"), "expires": cookie.get("expires", -1),
            "httpOnly": bool(cookie.get("httpOnly")), "secure": bool(cookie.get("secure")) or encrypted,
            "sameSite": "Strict" if cookie.get("sameSite") == "Strict" else "Lax"}
    return {"cookies": list(found.values()), "origins": [item for item in state.get("origins") or [] if item.get("origin") == origin]}


def is_empty(state: dict[str, Any]) -> bool:
    return not state["cookies"] and not any(item.get("localStorage") or item.get("indexedDB") for item in state["origins"])


@dataclass
class Kept:
    """One lasting sign-in. ``version`` is new with every change of ``state``."""

    host: str
    origin: str
    state: dict[str, Any] = field(repr=False)  # never in an error text
    version: str
    signed_in_at: float
    saved_at: float
    last_used_at: float | None = None
    run_out: bool = False


@dataclass
class Login:
    """A name and a password that the user saved, for the one origin where he entered them."""

    host: str
    origin: str
    name: str
    password: str = field(repr=False)
    saved_at: float
    refused: bool = False  # the site did not take it, so Buddy never uses it again by itself


def _file_name(host: str) -> str:
    return hashlib.sha256(host.encode()).hexdigest()[:24]


def _write_encrypted(path: Path, data: bytes, what: str) -> None:
    beside = path.with_suffix(f".{secrets.token_hex(4)}.new")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        beside.write_bytes(_dpapi(data, protect=True))
        os.replace(beside, path)
    except OSError as error:
        raise BrowserError(f"The {what} could not be saved ({error.strerror or 'Windows refused'}).") from None
    finally:
        beside.unlink(missing_ok=True)


class Logins:
    """The saved names and passwords, beside the sign-ins. The methods may be called from any thread."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.forgets: Counter[str] = Counter()  # by name of the file: how often the user forgot it. A sign-in that began before that saves nothing.
        self._lock = threading.Lock()

    def _read(self, path: Path) -> Login | None:
        try:
            login = Login(**json.loads(_dpapi(path.read_bytes(), protect=False)))
        except (OSError, ValueError, TypeError):
            return None
        return login if _file_name(login.host) == path.stem else None

    def load(self, host: str) -> Login | None:
        with self._lock:
            return self._read(self.folder / f"{_file_name(host)}.login")

    def add(self, host: str, origin: str, name: str, password: str, since: Counter[str] | None = None) -> bool:
        """Not when the user forgot it after ``since``, a copy of ``forgets`` from the beginning."""
        with self._lock:
            if since is not None and since[_file_name(host)] != self.forgets[_file_name(host)]:
                return False
            self._write(Login(host, origin, name, password, time.time()))
            return True

    def _write(self, login: Login) -> None:
        _write_encrypted(self.folder / f"{_file_name(login.host)}.login", json.dumps(asdict(login), ensure_ascii=False).encode(), "password")

    def refuse(self, host: str, password: str) -> None:
        """The site did not take this password. Only if it is the saved one: the user may also have mistyped a new one."""
        with self._lock:
            login = self._read(self.folder / f"{_file_name(host)}.login")
            if login is not None and login.password == password and not login.refused:
                login.refused = True
                self._write(login)

    def rows(self) -> list[dict[str, Any]]:
        """For the page. Never the password."""
        with self._lock:
            found = [(path.stem, self._read(path)) for path in sorted(self.folder.glob("*.login"))] if self.folder.is_dir() else []
        return [{"id": name, "host": login.host if login else None, "name": login.name if login else "", "saved_at": login.saved_at if login else None}
                for name, login in found]

    def forget(self, host_or_id: str) -> str | None:
        """Like ``SignIns.forget``."""
        with self._lock:
            self.forgets.update((host_or_id, _file_name(host_or_id)))
            for path in self.folder.glob("*.login") if self.folder.is_dir() else ():
                if path.stem in (host_or_id, _file_name(host_or_id)):
                    login = self._read(path)
                    try:
                        path.unlink()
                    except OSError as error:
                        raise BrowserError(f"The saved password could not be deleted ({error.strerror}). Try again.") from None
                    return login.host if login else ""
        return None


class SignIns:
    """The folder with the sign-ins. The methods may be called from any thread."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.forgets: Counter[str] = Counter()  # as in Logins
        self._lock = threading.Lock()

    def _path(self, host: str) -> Path:
        return self.folder / f"{_file_name(host)}.signin"

    def _read(self, path: Path) -> Kept | None:
        """None when it is not there, or when this Windows account cannot read it."""
        try:
            kept = Kept(**json.loads(_dpapi(path.read_bytes(), protect=False)))
        except (OSError, ValueError, TypeError):
            return None
        return kept if self._path(kept.host) == path else None  # a file under another name is not for that host

    def _write(self, kept: Kept) -> None:
        data = json.dumps(asdict(kept), ensure_ascii=False).encode()
        if len(data) > MAX_STATE_BYTES:
            raise BrowserError(f"The site keeps more than {MAX_STATE_BYTES // 2**20} MB in the browser, so Buddy does not keep this sign-in.")
        _write_encrypted(self._path(kept.host), data, "sign-in")

    def load(self, host: str) -> Kept | None:
        with self._lock:
            return self._read(self._path(host))

    def is_the_same(self, kept: Kept) -> bool:
        """Whether this is still the user's sign-in: not forgotten, and no other one in its place."""
        now = self.load(kept.host)
        return now is not None and now.signed_in_at == kept.signed_in_at

    def has(self, host: str) -> bool:
        return bool(host) and self._path(host).is_file()

    def add(self, host: str, origin: str, state: dict[str, Any], since: Counter[str] | None = None) -> str:
        """Keep what the user just signed in to, in place of an older sign-in. Returns its version, or "" when he forgot one ``since`` then."""
        now, version = time.time(), secrets.token_hex(8)
        with self._lock:
            if since is not None and since[_file_name(host)] != self.forgets[_file_name(host)]:
                return ""
            self._write(Kept(host, origin, state, version, now, now))
        return version

    def renew(self, host: str, version: str, state: dict[str, Any]) -> str | None:
        """Keep what a site changed while a task used the sign-in, and return the new version.

        Only if nobody else changed it since ``version``: not after "Forget", not over a newer sign-in, and not over what
        another task kept in the meantime.
        """
        with self._lock:
            kept = self._read(self._path(host))
            if kept is None or kept.version != version or kept.run_out:
                return None
            kept.state, kept.version, kept.saved_at = state, secrets.token_hex(8), time.time()
            self._write(kept)
            return kept.version

    def note(self, host: str, version: str, used: bool = False, run_out: bool | None = None) -> None:
        with self._lock:
            kept = self._read(self._path(host))
            if kept is None or kept.version != version or (not used and run_out in (None, kept.run_out)):
                return
            kept.last_used_at = time.time() if used else kept.last_used_at
            kept.run_out = kept.run_out if run_out is None else run_out
            self._write(kept)

    def rows(self) -> list[dict[str, Any]]:
        """For the page. Nothing that a site stored."""
        with self._lock:
            files = sorted(self.folder.glob("*.signin")) if self.folder.is_dir() else []
            found = [(path.stem, self._read(path)) for path in files]
        rows = [{"id": name, "host": kept.host if kept else None, "saved_at": kept.signed_in_at if kept else None,
                 "last_used_at": kept.last_used_at if kept else None, "run_out": bool(kept and kept.run_out), "readable": kept is not None}
                for name, kept in found]
        return sorted(rows, key=lambda row: row["host"] or "~")

    def forget(self, host_or_id: str) -> str | None:
        """Delete a sign-in. Returns its host, or "" when the file could not be read, or None when there is none."""
        with self._lock:
            self.forgets.update((host_or_id, _file_name(host_or_id)))
            for path in self.folder.glob("*.signin") if self.folder.is_dir() else ():
                if path.stem == host_or_id or path == self._path(host_or_id):
                    kept = self._read(path)
                    try:
                        path.unlink()
                    except OSError as error:
                        raise BrowserError(f"The sign-in could not be deleted ({error.strerror}). Try again.") from None
                    return kept.host if kept else ""
        return None
