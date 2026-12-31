"""Who may use the web page.

``buddy start`` opens it with a one-time link, so nobody types anything. A page that is open signs in again by
itself with its renewal key. A password is an option, for other computers and other Windows accounts.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import re
import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Callable, Iterable
from urllib.parse import urlsplit

from ..record import Record

if TYPE_CHECKING:
    from ..audit import AuditLog
    from ..store import Store

MIN_PASSWORD = 10
MAX_PASSWORD = 1024
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2**15, 8, 1
SCRYPT_MAXMEM = 128 * 1024 * 1024
LINK_SECONDS = 5 * 60
MAX_LINKS = 8
RENEWAL_SECONDS = 7 * 24 * 3600
MAX_RENEWALS = 20
MAX_ENDED = 100  # used and ended keys that are kept, so that Buddy can prove to a page that its key has ended
KEYS_PER_WINDOW = 2  # a window that was duplicated shares its name with the first one
KEYS_PER_SESSION = 10  # so that nobody who is signed in can push out everybody else's
NONCE_SECONDS = 60
REPEAT_SECONDS = 60  # a page whose answer got lost can ask again with the same key
MAX_NONCES = 256

PASSWORD_KEY = "web.password"  # absent or empty: there is none. Empty after one was removed.
SESSION_KEY = "web.session_key"
DEVICE_KEY = "web.device_key"
SETUP_KEY = "web.setup_open"  # True from the first start until setup is finished
LINKS_KEY = "web.links"  # one-time links: hash of the token, the address it is for, and its end
RENEWAL_KEY = "web.renewal"  # one key for each open page. It works once.


class AuthError(Exception):
    """A refusal the page can show. ``code`` picks the text, ``message`` is the fallback."""

    def __init__(self, code: str, message: str, status: int = 401, retry_after: int = 0, **extra: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.retry_after = retry_after
        self.extra = extra


# --- password hash -----------------------------------------------------------


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(password.encode("utf-8", "surrogatepass"), salt=salt, n=n, r=r, p=p,
                          maxmem=SCRYPT_MAXMEM, dklen=32)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = _scrypt(password, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P)
    parts = [base64.b64encode(salt).decode(), base64.b64encode(digest).decode()]
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${parts[0]}${parts[1]}"


def verify_password(password: str, stored: str | None) -> bool:
    try:
        scheme, n, r, p, salt, digest = (stored or "").split("$")
        if scheme != "scrypt":
            return False
        expected = base64.b64decode(digest, validate=True)
        actual = _scrypt(password, base64.b64decode(salt, validate=True), int(n), int(r), int(p))
    except (ValueError, TypeError, MemoryError):
        return False
    return hmac.compare_digest(actual, expected)


def check_new_password(password: object) -> str:
    if not isinstance(password, str) or len(password) < MIN_PASSWORD:
        raise AuthError("password_short", f"Use at least {MIN_PASSWORD} characters.", 400)
    if len(password) > MAX_PASSWORD:
        raise AuthError("password_long", "That password is too long.", 400)
    if len(set(password)) < 4:
        raise AuthError("password_simple", "That password is too easy to guess.", 400)
    return password


def set_password(store: "Store", password: str, audit: "AuditLog | None" = None, by: str = "command line") -> str:
    """Save a new password and sign everybody out, in one step. Returns the new hash.

    Used by the page and by ``buddy set-password``.
    """
    hashed = hash_password(check_new_password(password))
    if audit is not None:
        audit.write("auth", None, action="password_change", by=by)
    _sign_everybody_out(store, {PASSWORD_KEY: hashed})
    return hashed


def remove_password(store: "Store", audit: "AuditLog", by: str) -> None:
    """From now on only the shortcut opens the page. An empty value stays, so that a restored database copy
    cannot bring the old password back, and first-time setup does not open again."""
    audit.write("auth", None, action="password_removed", by=by)
    _sign_everybody_out(store, {PASSWORD_KEY: ""})


def _sign_everybody_out(store: "Store", values: dict[str, Any]) -> None:
    """In one step that cannot fail because others are busy.

    Stored session hashes are keyed with SESSION_KEY, so a new one also makes the old ones unusable. Whatever is saved for
    a session is saved only while SESSION_KEY is the one that the session was checked with. So nothing is added after
    this, and a key that was added while the list was read is overwritten here.
    """
    ended = [{**item, "ended": True, "link": None} for item in _items(store.get_setting(RENEWAL_KEY))]
    store.set_settings({**values, SESSION_KEY: secrets.token_hex(32), LINKS_KEY: None, RENEWAL_KEY: ended or None},
                       end_sessions=True)


# --- one-time links ----------------------------------------------------------


def origin_of(url: str) -> str:
    """The part of an address that a browser sends as Origin."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}".lower()


def make_link(store: "Store", url: str, part: str = "open") -> str:
    """The page's address with a new one-time token. Any process that can write into the store may make one.

    That gives nobody more than they have: whoever runs programs as this Windows account can also set a password
    with ``buddy set-password``. The token is in the fragment, so the browser never puts it in a request line.
    """
    token = secrets.token_urlsafe(32)
    save_link(store, _digest(token), url)
    return f"{url}#{part}={token}"


def save_link(store: "Store", sha256: str, url: str, *, next_start: bool = False) -> None:
    """Remember a link by the hash of its token. ``next_start``: it is meant for Buddy after the restart that follows."""
    link = _link(sha256, url, next_start)
    change_list(store, LINKS_KEY, lambda links: ([*links, link][-MAX_LINKS:], None))


def _link(sha256: str, url: str, next_start: bool = False) -> dict[str, Any]:
    return {"sha256": sha256, "origin": origin_of(url), "until": time.time() + LINK_SECONDS, "next": next_start}


def _items(saved: object) -> list[dict[str, Any]]:
    return [item for item in saved if isinstance(item, dict)] if isinstance(saved, list) else []


def change_list(store: "Store", name: str, change: Callable[[list[dict[str, Any]]], tuple[Any, Any]],
                 secret: bytes | None = None) -> Any:
    """Change a saved list in one step, also while another process does the same.

    ``change`` gets the list and returns the new one, or None to leave it, and a result. That result counts only
    when the change was saved, so of two callers who take the same item only one gets it. With ``secret``, nothing is
    saved unless that is still SESSION_KEY, which means that nobody was signed out in the meantime.
    """
    same = {} if secret is None else {SESSION_KEY: secret.decode()}
    for _ in range(100):
        if same and store.get_setting(SESSION_KEY) != same[SESSION_KEY]:
            raise AuthError("signed_out", "Open Buddy with its shortcut.", 401)
        old = store.get_setting(name)
        new, result = change(_items(old))
        if new is None or store.set_settings({name: new or None}, expect={name: old, **same}):
            return result
    raise AuthError("busy", "Buddy is busy. Try again in a moment.", 503, 2)


# --- rate limit --------------------------------------------------------------


class RateLimiter:
    """Slows down password guessing without ever locking a client out for good.

    The first few misses are free. After that each miss makes the client wait, up to
    ``max_wait`` seconds. An attempt made while waiting is refused and does not extend
    the wait. Each client has its own counter, so a stranger cannot use up the owner's.
    """

    def __init__(self, free: int = 5, max_wait: int = 60, forget: int = 900, max_clients: int = 1024,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.free = free
        self.max_wait = max_wait
        self.forget = forget
        self.max_clients = max_clients
        self._clock = clock
        self._lock = threading.Lock()
        self._clients: OrderedDict[str, tuple[int, float, float]] = OrderedDict()

    def begin(self, client: str) -> int:
        """Count an attempt. Return 0 when it may go ahead, else the seconds to wait.

        The attempt is counted as a miss before the password is checked, so parallel
        attempts cannot slip through. ``success`` clears it.
        """
        now = self._clock()
        with self._lock:
            misses, until, seen = self._clients.get(client, (0, 0.0, now))
            if now < until:
                return max(1, int(until - now + 0.999))
            if now - seen > self.forget:
                misses = 0
            misses += 1
            wait = 0 if misses < self.free else min(self.max_wait, 2 ** min(misses - self.free + 1, 16))
            self._clients[client] = (misses, now + wait, now)
            self._clients.move_to_end(client)
            while len(self._clients) > self.max_clients:
                self._clients.popitem(last=False)
            return 0

    def success(self, client: str) -> None:
        with self._lock:
            self._clients.pop(client, None)


def client_name(address: str) -> str:
    """One name per client: the IPv4 address, or the /64 network for IPv6."""
    try:
        ip = ipaddress.ip_address(address.split("%")[0])
    except ValueError:
        return address
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            return str(ip.ipv4_mapped)
        if not ip.is_loopback:
            return str(ipaddress.ip_network((ip, 64), strict=False))
    return str(ip)


def is_loopback(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%")[0])
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    return (mapped or ip).is_loopback


# --- sessions ----------------------------------------------------------------


@dataclass(frozen=True)
class Session:
    """A signed-in browser.

    ``token`` is the cookie. Cookies reach every port of this computer, so the cookie alone is worth
    nothing: each request also carries ``proof``, a second secret that the page keeps in its own
    storage. The store holds hashes of both. ``proof`` is known only when the session is made.
    """

    token: str
    key: str  # what the store holds, never the token
    expires_at: float
    proof: str = ""
    renewal: dict[str, str] | None = None  # the page's renewal key, also known only now
    secret: bytes = b""  # SESSION_KEY when this session was checked


_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


def _number(value: object) -> float:
    return float(value) if isinstance(value, (int, float)) else 0.0


def _keyed(secret: bytes, value: str) -> str:
    return hmac.new(secret, value.encode("utf-8", "replace"), hashlib.sha256).hexdigest()


def _digest(value: object) -> str:
    return hashlib.sha256(value.encode("utf-8", "replace") if isinstance(value, str) else b"").hexdigest()


def renewal_answer(key: str, side: str, *parts: str) -> str:
    """What the page ("page") or Buddy ("here", "buddy", "ended") says to prove that it knows a renewal key, without showing it.

    ``parts`` are the page's address, the key's id, Buddy's nonce and the page's own random value. The address is
    in it because another program that holds Buddy's usual port could otherwise pass the question of a Buddy on another
    port to the page, and use the answer itself. With "link" it is the token of the page's next one-time link. Both sides
    work it out, so it is never sent, and nobody in between learns it, not even a script in the same browser.
    """
    return _keyed(key.encode(), "\n".join(("buddy renewal", side, *parts)))


def _with_room(items: list[dict[str, Any]], now: float) -> list[dict[str, Any]]:
    """Few keys that work: the newest, and few for each window and session. The others are marked as ended."""
    count, windows, sessions, kept = 0, {}, {}, []
    for item in reversed(items):
        name, session = str(item.get("window")), str(item.get("session"))
        good = not item.get("ended") and now < _number(item.get("until")) and count < MAX_RENEWALS \
            and windows.get(name, 0) < KEYS_PER_WINDOW and sessions.get(session, 0) < KEYS_PER_SESSION
        if good:
            count += 1
            windows[name] = windows.get(name, 0) + 1
            sessions[session] = sessions.get(session, 0) + 1
        kept.append(item if good or item.get("ended") else {**item, "ended": True})
    ended = 0
    left = []
    for item in kept:
        ended += bool(item.get("ended"))
        if not item.get("ended") or ended <= MAX_ENDED:
            left.append(item)
    return left[::-1]


class Auth:
    """One-time links, sessions, renewal of an open page, and the optional password."""

    def __init__(self, store: "Store", audit: "AuditLog", session_hours: float = 12,
                 limiter: RateLimiter | None = None, clock: Callable[[], float] = time.time) -> None:
        self.store = store
        self.audit = Record.of(audit, store)
        self.session_seconds = max(300.0, float(session_hours) * 3600)
        self.limiter = limiter or RateLimiter()
        self._clock = clock
        self._lock = threading.Lock()
        # Each check needs about 32 MB, so only a few may run at once.
        self._checks = threading.BoundedSemaphore(3)
        self._nonces: OrderedDict[str, float] = OrderedDict()
        self._turn = threading.Lock()  # changes to the keys wait for each other, so that nobody is always too late

    # password

    def has_password(self) -> bool:
        return bool(self.store.get_setting(PASSWORD_KEY))

    def sign_in(self, password: object, address: str, device: str | None = None, window: str = "") -> Session:
        client = self._device_client(device) or client_name(address)
        wait = self.limiter.begin(client)
        if wait:
            raise AuthError("too_many", f"Too many attempts. Try again in {wait} seconds.", 429, wait)
        text = password if isinstance(password, str) and len(password) <= MAX_PASSWORD else ""
        if not self._checks.acquire(timeout=10):
            raise AuthError("busy", "Buddy is busy. Try again in a moment.", 503, 2)
        try:
            secret = self._secret(SESSION_KEY)
            ok = verify_password(text, self.store.get_setting(PASSWORD_KEY))
        finally:
            self._checks.release()
        if not ok:
            self.audit.write("auth", None, action="sign_in", ok=False, reason="wrong password", client=client)
            raise AuthError("wrong_password", "That password is not right.")
        self.limiter.success(client)
        self.audit.write("auth", None, action="sign_in", ok=True, client=client_name(address))
        return self._new_session(secret, address, window)

    def change_password(self, new: object, address: str, window: str = "") -> Session:
        """Set or replace the password. The page that does it stays signed in, everybody else is signed out."""
        set_password(self.store, check_new_password(new), self.audit, by="page")
        return self._new_session(self._secret(SESSION_KEY), address, window)

    def remove_password(self, address: str, window: str = "") -> Session:
        remove_password(self.store, self.audit, by="page")
        return self._new_session(self._secret(SESSION_KEY), address, window)

    # one-time links, only from this computer

    def _only_here(self, address: str) -> None:
        if not is_loopback(address):
            raise AuthError("link_local", "This works only on the computer that runs Buddy.", 403)

    def _miss(self, action: str, address: str, refusal: AuthError) -> AuthError:
        """For a wrong token or answer. It is logged only as often as a wrong password may be, and what is
        right always works, however many wrong ones came before."""
        wait = self.limiter.begin(f"{action}:{client_name(address)}")
        if wait:
            return AuthError("too_many", f"Too many attempts. Try again in {wait} seconds.", 429, wait)
        self.audit.write("auth", None, action=action, ok=False, client=client_name(address))
        return refusal

    def open_link(self, token: object, address: str, origin: str, window: str = "") -> Session:
        """Use up a one-time link. Of many callers with the same token, one gets a session.

        ``window`` is a name that the page made up for its window. A window that is loaded again and again takes the
        place of its own keys and not of others.
        """
        self._only_here(address)
        secret, digest = self._secret(SESSION_KEY), _digest(token)

        def take(links: list[dict[str, Any]]) -> tuple[Any, Any]:
            now = self._clock()
            for link in links:
                if (hmac.compare_digest(str(link.get("sha256")).encode("utf-8", "replace"), digest.encode())
                        and link.get("origin") == origin and now < _number(link.get("until"))):
                    return [other for other in links if other is not link], link
            return None, None

        link = change_list(self.store, LINKS_KEY, take)
        if link is None:
            raise self._miss("open_link", address, AuthError(
                "link", "This link was already used or is too old. Open Buddy again with its shortcut.", 403))
        try:
            self.audit.write("auth", None, action="open_link", ok=True, client=client_name(address))
        except Exception:  # nobody got in, for example because the disk is full, so the link still counts
            change_list(self.store, LINKS_KEY, lambda links: ([*links, link][-MAX_LINKS:], None))
            raise
        return self._new_session(secret, address, window)

    # Renewal. After a restart or an ended session, whoever answers on this port may be another program. So an open
    # page never shows its key. It answers a question that is new each time, and each key works once.

    def new_renewal(self, session: Session, address: str, window: str = "") -> dict[str, str] | None:
        """A key for an open page, None for one on another computer. It is saved only while the session is good."""
        if not is_loopback(address):
            return None
        fresh = {"id": secrets.token_hex(8), "key": secrets.token_urlsafe(32)}
        item = {**fresh, "until": self._clock() + RENEWAL_SECONDS, "session": session.key, "window": window or session.key}
        with self._turn:
            change_list(self.store, RENEWAL_KEY, lambda items: (_with_room([*items, item], self._clock()), None), session.secret)
        if not self.still_valid(session):  # signed out just now. Signing out ends the keys that it finds, so none is left.
            self._end_keys(lambda one: one.get("id") == fresh["id"])
            raise AuthError("signed_out", "Open Buddy with its shortcut.", 401)
        return fresh

    def _end_keys(self, which: Callable[[dict[str, Any]], bool]) -> None:
        with self._turn:
            change_list(self.store, RENEWAL_KEY, lambda items: (
                [{**item, "ended": True, "link": None} if which(item) else item for item in items], None))

    def prove(self, key_id: object, page: object, address: str, origin: str, boot: str) -> str | None:
        """Buddy's proof that it knows a page's key, for a random value of the page's choice. It uses nothing up.

        A page asks for it after every break, before it sends anything. ``boot`` is public, so another program can
        name the right one, but not prove it.
        """
        self._only_here(address)
        if not isinstance(key_id, str) or not isinstance(page, str) or not _TOKEN.fullmatch(page):
            return None
        item = next((item for item in _items(self.store.get_setting(RENEWAL_KEY)) if item.get("id") == key_id), None)
        return None if item is None else renewal_answer(str(item.get("key")), "here", origin, key_id, page, boot)

    def ask_renewal(self, address: str) -> str:
        """A question that can be answered once, for a short time."""
        self._only_here(address)
        nonce, now = secrets.token_urlsafe(32), time.monotonic()
        with self._lock:
            while self._nonces and (len(self._nonces) >= MAX_NONCES or next(iter(self._nonces.values())) < now):
                self._nonces.popitem(last=False)
            self._nonces[nonce] = now + NONCE_SECONDS
        return nonce

    def renew(self, given: dict[str, Any], address: str, origin: str, home: str) -> dict[str, str]:
        """Let a page that proves its key go on at ``home``, the address of this start.

        Nothing in the reply is a secret: the page works out the token of its one-time link from the key. When the key has
        ended, Buddy proves that too, so that a page need not believe it from just anybody.
        """
        self._only_here(address)
        key_id, nonce, page, answer = (value if isinstance(value, str) else "" for value in (
            given.get(name) for name in ("id", "nonce", "page", "answer")))
        with self._lock:
            until = self._nonces.pop(nonce, 0.0)
        parts = (origin, key_id, nonce, page)

        def look(links: object) -> tuple[object, dict[str, Any], str]:
            saved = self.store.get_setting(RENEWAL_KEY)
            item = next((item for item in _items(saved) if item.get("id") == key_id), {})
            key = str(item.get("key"))
            if (not item or time.monotonic() >= until or not _TOKEN.fullmatch(page) or not hmac.compare_digest(
                    renewal_answer(key, "page", *parts).encode(), answer.encode("utf-8", "replace"))):
                raise self._miss("renew", address, AuthError("renewal", "Open Buddy with its shortcut.", 403))
            now = self._clock()
            # The answer may have got lost on its way. Until its link was used, the same key gives another one.
            again = item.get("link") is not None and now < _number(item.get("spent")) + REPEAT_SECONDS \
                and any(link.get("sha256") == item["link"] for link in _items(links))
            if (item.get("ended") and not again) or now >= _number(item.get("until")):
                raise AuthError("ended", "Open Buddy with its shortcut.", 403, answer=renewal_answer(key, "ended", *parts))
            return saved, item, key

        look(self.store.get_setting(LINKS_KEY))
        self.audit.write("auth", None, action="renew", ok=True, client=client_name(address))
        for _ in range(100):
            with self._turn:
                secret, links = self._secret(SESSION_KEY), self.store.get_setting(LINKS_KEY)
                saved, item, key = look(links)
                link = _link(_digest(renewal_answer(key, "link", *parts)), home)
                spent = {**item, "ended": True, "link": link["sha256"], "spent": self._clock()}
                others = [one for one in _items(links) if item.get("link") is None or one.get("sha256") != item["link"]]
                if self.store.set_settings({
                        RENEWAL_KEY: [spent if one is item else one for one in _items(saved)],
                        LINKS_KEY: [*others, link][-MAX_LINKS:]},
                        expect={RENEWAL_KEY: saved, LINKS_KEY: links, SESSION_KEY: secret.decode()}):
                    return {"home": home, "answer": renewal_answer(key, "buddy", *parts, home)}
        raise AuthError("busy", "Buddy is busy. Try again in a moment.", 503, 2)

    # sessions

    def _secret(self, name: str) -> bytes:
        value = self.store.get_setting(name)
        if not value:
            self.store.set_settings({name: secrets.token_hex(32)}, expect={name: None})
            value = self.store.get_setting(name)
        return str(value).encode()

    def begin(self) -> None:
        """Called at every start. While Buddy was away, another program could hold its port and hear what waiting
        pages send. Whatever it heard, a session or a link, is worthless from now on."""
        def keep(links: list[dict[str, Any]]) -> tuple[Any, Any]:
            return [{**link, "next": False} for link in links if link.get("next") is True], None

        # Those links end here. A key whose link nobody had used yet counts again, for its page.
        unused = {link.get("sha256") for link in _items(self.store.get_setting(LINKS_KEY))}
        change_list(self.store, RENEWAL_KEY, lambda items: ([
            {**item, "ended": False, "link": None} if item.get("link") in unused else item for item in items], None))
        change_list(self.store, LINKS_KEY, keep)
        self.store.set_settings({SESSION_KEY: secrets.token_hex(32)}, end_sessions=True)
        # A database without a password and without this mark is new. Older ones have a password.
        self.store.set_settings({SETUP_KEY: True}, expect={SETUP_KEY: None, PASSWORD_KEY: None})

    def _new_session(self, secret: bytes, address: str, window: str = "") -> Session:
        """Always new random values. ``secret`` is SESSION_KEY from before the caller was checked.

        The store adds the session only if it is still the same, so a sign-in that overlaps with a password
        change or a restart cannot survive it.
        """
        token, proof = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        key, until = _keyed(secret, token), self._clock() + self.session_seconds
        self.store.purge_sessions()
        if not self.store.add_session(key, until, {"proof": _keyed(secret, proof)}, expect={SESSION_KEY: secret.decode()}):
            raise AuthError("password_changed", "The password was changed a moment ago. Open Buddy again.", 409)
        session = Session(token, key, until, proof, None, secret)
        return replace(session, renewal=self.new_renewal(session, address, window))

    def find_session(self, tokens: Iterable[str], proof: str | None) -> Session | None:
        """The session that one of the cookies and the proof belong to together.

        Any program on this computer can plant cookies with our name, so all of them are tried.
        """
        if not proof or not _TOKEN.fullmatch(proof):
            return None
        secret = self._secret(SESSION_KEY)
        wanted = _keyed(secret, proof)
        for token in dict.fromkeys(tokens):
            if not _TOKEN.fullmatch(token):
                continue
            key = _keyed(secret, token)
            row = self.store.get_session(key)
            if row is None or row["expires_at"] <= self._clock():
                continue
            if hmac.compare_digest(str(row["data"].get("proof", "")), wanted):
                return Session(token, key, row["expires_at"], secret=secret)
        return None

    def still_valid(self, session: Session) -> bool:
        """For a long stream: has this session ended since?"""
        row = self.store.get_session(session.key)
        return row is not None and row["expires_at"] > self._clock()

    def sign_out(self, session: Session, renewals: object = None) -> None:
        """Ends the session, and the renewal keys that were given to it. ``renewals`` are ids of keys that the page has."""
        self.store.delete_session(session.key)
        ids = renewals if isinstance(renewals, list) else []
        self._end_keys(lambda item: item.get("session") == session.key or item.get("id") in ids)
        self.audit.note("auth", None, action="sign_out", ok=True)

    # A browser that has signed in before has its own attempt counter, so guesses made
    # by somebody else on the same address do not slow the owner down. The page keeps the
    # name in its own storage and sends it with a sign-in.

    def new_device(self) -> str:
        name = secrets.token_hex(16)
        return f"{name}.{self._sign_device(name)}"

    def _sign_device(self, name: str) -> str:
        return hmac.new(self._secret(DEVICE_KEY), name.encode("utf-8", "replace"), hashlib.sha256).hexdigest()

    def _device_client(self, device: str | None) -> str | None:
        name, _, signature = (device or "").partition(".")
        if name and hmac.compare_digest(self._sign_device(name).encode(), signature.encode("utf-8", "replace")):
            return "device:" + name
        return None
