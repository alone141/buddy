"""The audit log: one JSON object per line, one file per day, each line chained to the last.

The chain shows an edit, a removed line or a removed file. It has no secret, so it
does not stop somebody who can write the folder from rebuilding the whole chain.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import msvcrt
import os
import re
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import IO, Any, Iterator
from urllib.parse import quote

from .config import Config, ConfigError

REDACTED = "[redacted]"
MASK = "\ue000"  # stands for one hidden character, so that positions stay the same
_FIRST = "0" * 64
MIN_SECRET = 12  # a shorter key is likely to be an ordinary word, so hiding it everywhere would damage text
_LOCK_WAIT_SECONDS = 15.0
_OPEN_WAIT_SECONDS = 4.0
_MAX_DEPTH = 20
_DAY_FILE = re.compile(r"\d{4}-\d{2}-\d{2}\.jsonl")
_TAIL = re.compile(rb',"hash":"([0-9a-f]{64})"\}$')

# These patterns guess. They serve the log and the text for the model, never an approval card.
# Linear only: a slow one would freeze every thread, because matching holds the interpreter lock. So repeats
# are possessive (they never give back), look-ahead is short, and a failed match uses up what it read.
# None may cross a line break or take more than one token. A token has "=" only at its end, as padding.
_TOKEN = r"[A-Za-z0-9._~+/\-]"
_PART = r"[A-Za-z0-9_\-]"
_PATTERNS = (
    # A word that the text must contain, and the pattern. The secret is group 1; without it nothing is redacted.
    # Bearer followed by something with a digit, or long: not ordinary prose.
    ("bearer", re.compile(
        rf"(?i)\bbearer(?:[ \t]|%20|\\u0020|\+)++(?={_TOKEN}{{0,64}}\d|{_TOKEN}{{20}})({_TOKEN}{{8,}}+=*+)")),
    ("authorization", re.compile(
        rf"(?i)\bauthorization\\*+[\"']?[ \t]*+[:=][ \t]*+\\*+[\"']?(?:basic|digest|token)[ \t]++"
        rf"({_TOKEN}{{4,}}+=*+)")),
    ("sk-", re.compile(rf"\b(sk-{_PART}{{16,}}+)")),
    # The second choice takes a run of characters that is no token, so that the search does not start again inside it.
    ("eyj", re.compile(rf"\b(?:(eyJ{_PART}{{8,}}+\.{_PART}{{8,}}+\.{_PART}*+)|eyJ{_PART}*+)")),
)
# Address parameters that let their holder in. Only the value goes, up to the next separator. The second form is
# an address inside another one, where the separators are URL-encoded.
_NAMES = (r"(?i:(?:access|id|refresh)_token|(?:asp\.net_)?session(?:[_-]?(?:id|key|token|state))?|(?:php|asp)?sessid"
          r"|(?:connect\.)?sid|sig|(?:x-(?:amz|goog)-)?signature|saml(?:response|request))")
_VALUE = r"((?!\[redacted\])[^&;#\s\"'<>\\]++)"
_INNER_VALUE = r"((?!\[redacted\])(?:[^&;#\s\"'<>\\%]|%(?!26|23|3[Bb]))++)"
_PATTERNS += (
    ("=", re.compile(rf"(?:[?&;#]|\\u0026){_NAMES}={_VALUE}")),
    ("jsessionid", re.compile(r"[;?&](?i:jsessionid)=((?!\[redacted\])[^/?&;#\s\"'<>\\]++)")),
    ("%3d", re.compile(rf"%(?:3[FfBb]|26|23){_NAMES}%3[Dd]{_INNER_VALUE}")),
)
# An authorization code counts only together with a state. Alone, "code" is a country, a product, anything.
_ADDRESS = re.compile(r"[^\s\"'<>]++")
_CODE = re.compile(rf"(?:[?&;#]|\\u0026)(?i:code)={_VALUE}|%(?:3[FfBb]|26|23)(?i:code)%3[Dd]{_INNER_VALUE}")
_STATE = re.compile(r"(?i)(?:[?&;#]|\\u0026)state=|%(?:3[FB]|26|23)state%3D")
_SECRET_FIELDS = frozenset((
    "authorization", "proxy-authorization", "api_key", "apikey", "api-key", "x-api-key", "password",
    "secret", "token", "access_token", "refresh_token", "cookie", "set-cookie", "csrf", "csrf_token",
))


def _secret_pattern(secret: str) -> str:
    """Match a secret in plain, JSON-escaped (also twice) or URL-encoded form, character by character."""
    parts = []
    for char in secret:
        forms = [r"\\{0,8}" + re.escape(char)]
        if ord(char) <= 0xFFFF:
            forms.append(rf"\\{{1,8}}u(?i:{ord(char):04x})")
        encoded = quote(char, safe="") if quote(char, safe="") != char else f"%{ord(char):02X}"
        forms.append("(?i:" + encoded.replace("%", "%(?:25)?") + ")")
        parts.append("(?:" + "|".join(forms) + ")")
    return "".join(parts)


def _header_pattern(secret: str) -> str:
    """Match a short key only where it is certainly the key: behind "bearer", or as the authorization header."""
    return (r"(?i:\b(?:bearer(?:[ \t]|%20|\\u0020|\+)++|authorization\\*+[\"']?[ \t]*+[:=][ \t]*+\\*+[\"']?"
            r"(?:(?:bearer|basic|digest|token)[ \t]++)?+))(" + _secret_pattern(secret) + r")(?![A-Za-z0-9])")


def _exact_pattern(secret: str) -> str:
    """Match only true spellings of a secret: as it is, JSON-escaped (up to three times) or URL-encoded.

    Unlike in ``_secret_pattern``, no stray backslash counts as a part of it. A backslash directly before the
    first character may be an escape or a neighbour, so it is left out.
    """
    parts = []
    for index, char in enumerate(secret):
        forms = []
        if index:
            counts = {'"': (7, 3, 1), "/": (4, 2, 1), "\\": (7, 3, 1)}.get(char, ())
            forms += [rf"\\{{{count}}}" + re.escape(char) for count in counts]
        forms.append(re.escape(char))
        if ord(char) <= 0xFFFF:
            forms.append((r"\\(?:\\{3}|\\)?" if index else r"\\") + rf"u(?i:{ord(char):04x})")
        forms.append("".join(rf"%(?:25)?(?i:{byte:02X})" for byte in char.encode("utf-8", "surrogatepass")))
        parts.append("(?:" + "|".join(forms) + ")")
    return "".join(parts)


def _open(path: Path, mode: str, **options: Any) -> IO[Any]:
    """Open a file of the log. A backup or virus scanner may hold it for a moment, so try for a few seconds."""
    deadline = time.monotonic() + _OPEN_WAIT_SECONDS
    while True:
        try:
            return open(path, mode, **options)
        except PermissionError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.05)


def _read(path: Path) -> bytes:
    with _open(path, "rb") as file:
        return file.read()


def _may_hold(text: str, secrets: list[str]) -> bool:
    """A quick no for most text. Only escapes and URL codes can spell a secret with other characters."""
    if "%" in text or "\\u" in text:
        return True
    plain = text.replace("\\", "")
    return any(secret.replace("\\", "") in plain for secret in secrets)


class AuditLog:
    """Safe to use from many threads and from more than one Buddy process at once."""

    def __init__(self, config: Config) -> None:
        self._config = config
        self.folder: Path = config.data_dir / "audit"
        self._lock = threading.Lock()
        self._secret_lock = threading.Lock()
        self._secrets: set[str] = set()
        self._short_secrets: dict[str, re.Pattern[str]] = {}
        self._secret_regex: re.Pattern[str] | None = None
        self._exact_regex: re.Pattern[str] | None = None
        self._fingerprint: Any = None
        self._cached: tuple[Path, int, str] | None = None  # file, size, last hash

    # --- Redaction ---

    def add_secret(self, secret: str | None) -> None:
        """Redact this value too, for as long as this object lives. A short one only behind "bearer" and the like."""
        secret = (secret or "").strip()
        if not secret:
            return
        with self._secret_lock:
            if len(secret) < MIN_SECRET:
                if secret not in self._short_secrets:
                    self._short_secrets[secret] = re.compile(_header_pattern(secret))
            elif secret not in self._secrets:
                self._secrets.add(secret)
                ordered = sorted(self._secrets, key=len, reverse=True)
                self._exact_regex = re.compile("|".join(_exact_pattern(item) for item in ordered))
                self._secret_regex = re.compile("|".join(_secret_pattern(item) for item in ordered))

    @property
    def key_unprotected(self) -> bool:
        """True when the present API key is too short to be hidden in ordinary text. The user should know."""
        try:
            key = self._config.api_key()
        except ConfigError:
            return False
        return bool(key) and len(key) < MIN_SECRET

    def redact(self, text: str) -> str:
        """Remove the key and anything that looks like a bearer token. For logs and for the model.

        This guesses, so it can hide harmless text. What a person approves goes through ``mask_secrets``.
        Redact before cutting, splitting or searching text: a piece of a key is not recognised any more.
        """
        text = text if isinstance(text, str) else str(text)
        parts, at = [], 0
        for start, end in self._spans(text):
            parts += [text[at:start], REDACTED]
            at = end
        return "".join(parts) + text[at:] if parts else text

    def mask(self, text: str) -> str:
        """Like ``redact``, but every hidden character becomes one MASK, so the length stays the same."""
        parts, at = [], 0
        for start, end in self._spans(text):
            parts += [text[at:start], MASK * (end - start)]
            at = end
        return "".join(parts) + text[at:] if parts else text

    def hidden_parts(self, text: str) -> list[str]:
        """The pieces of ``text`` that ``redact`` would hide, in order."""
        return [text[start:end] for start, end in self._spans(text)]

    def mask_secrets(self, text: str, marker: str = REDACTED) -> str:
        """Put ``marker`` in place of each registered secret (the API key, and what add_secret got).

        Never a guess, and never a neighbouring character: everything else comes back exactly as it was.
        """
        self._load_keys()
        with self._secret_lock:
            regex, secrets = self._exact_regex, list(self._secrets)
        if regex is None or not _may_hold(text, secrets):
            return text
        return regex.sub(lambda _: marker, text)

    def _load_keys(self) -> None:
        fingerprint = self._config.key_fingerprint()
        if fingerprint != self._fingerprint:
            for key in self._config.known_keys():
                self.add_secret(key)
            self._fingerprint = fingerprint

    def _spans(self, text: str) -> list[tuple[int, int]]:
        """Where the secrets are, in order and without overlap."""
        self._load_keys()
        with self._secret_lock:
            regex, secrets, short = self._secret_regex, list(self._secrets), list(self._short_secrets.values())
        found: list[tuple[int, int]] = []
        if regex is not None and _may_hold(text, secrets):
            found += [match.span() for match in regex.finditer(text)]
        lower = text.lower()
        for word, pattern in _PATTERNS:
            if word in lower:
                found += [match.span(1) for match in pattern.finditer(text) if match.group(1)]
        if "code" in lower and "state" in lower:
            for address in _ADDRESS.finditer(text):
                if _STATE.search(text, *address.span()):
                    found += [match.span(match.lastindex or 0) for match in _CODE.finditer(text, *address.span())]
        if short and ("bearer" in lower or "authorization" in lower):
            found += [match.span(1) for pattern in short for match in pattern.finditer(text)]
        merged: list[tuple[int, int]] = []
        for start, end in sorted(found):
            if merged and start < merged[-1][1]:
                merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
            else:
                merged.append((start, end))
        return merged

    def _clean(self, value: Any, depth: int = 0) -> Any:
        if value is None or isinstance(value, (bool, int, float)) and not isinstance(value, Enum):
            return value
        if isinstance(value, Enum):
            return self._clean(value.value, depth)
        if isinstance(value, (bytes, bytearray)):
            return f"<{len(value)} bytes>"
        if depth > _MAX_DEPTH:
            return "<nested too deeply>"
        if dataclasses.is_dataclass(value) and not isinstance(value, type):
            value = {item.name: getattr(value, item.name) for item in dataclasses.fields(value)}
        if isinstance(value, dict):
            return {
                self._clean(str(name)): REDACTED if str(name).lower() in _SECRET_FIELDS and item
                else self._clean(item, depth + 1)
                for name, item in value.items()
            }
        if isinstance(value, (list, tuple, set, frozenset)):
            return [self._clean(item, depth + 1) for item in value]
        return self.redact(str(value)).encode("utf-8", "replace").decode("utf-8")

    # --- Writing ---

    def write(self, kind: str, task_id: str | None, **fields: Any) -> None:
        """Append one line and flush it to disk. Raises OSError when it cannot be written."""
        record = {
            "time": datetime.now().astimezone().isoformat(timespec="milliseconds"),
            "kind": kind,
            "task_id": task_id,
            "fields": self._clean(fields),
        }
        with self._lock, self._folder_lock():
            path, last = self._tail()
            today = datetime.now().strftime("%Y-%m-%d") + ".jsonl"
            # A clock set back must not put new lines in front of old ones.
            if path is None or path.name < today:
                path = self.folder / today
            digest = self._append(path, record, last)
            self._write_head(digest)

    def _append(self, path: Path, record: dict[str, Any], last: str) -> str:
        body = json.dumps({**record, "prev": last}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        digest = hashlib.sha256(body).hexdigest()
        with _open(path, "ab") as file:
            file.write(body[:-1] + b',"hash":"' + digest.encode() + b'"}\n')
            file.flush()
            os.fsync(file.fileno())
            self._cached = (path, file.tell(), digest)
        return digest

    def _write_head(self, digest: str) -> None:
        # Written after the line, so it can lag behind the log but never lead it.
        with _open(self.folder / "head", "w", encoding="ascii") as file:
            file.write(digest)

    @contextmanager
    def _folder_lock(self) -> Iterator[None]:
        self.folder.mkdir(parents=True, exist_ok=True)
        with _open(self.folder / ".lock", "a+b") as file:
            deadline = time.monotonic() + _LOCK_WAIT_SECONDS
            while True:
                try:
                    file.seek(0)
                    msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        raise OSError("The audit log is locked by another program.") from None
                    time.sleep(0.01)
            try:
                yield
            finally:
                file.seek(0)
                msvcrt.locking(file.fileno(), msvcrt.LK_UNLCK, 1)

    def _day_files(self) -> list[Path]:
        if not self.folder.is_dir():
            return []
        return sorted(item for item in self.folder.iterdir() if _DAY_FILE.fullmatch(item.name))

    def _tail(self) -> tuple[Path | None, str]:
        """The newest file and the hash of its last line. Another process may have written since."""
        files = self._day_files()
        if not files:
            return None, _FIRST
        path, size = files[-1], files[-1].stat().st_size
        if self._cached and self._cached[:2] == (path, size):
            return path, self._cached[2]
        data = _read(path)
        end = data.rfind(b"\n") + 1
        lines = data[:end].splitlines()
        # A file that ends in a damaged line still gets a link; verify() reports the damage.
        match = _TAIL.search(lines[-1]) if lines else None
        last = match.group(1).decode() if match else self._last_hash_before(files[:-1])
        if end < len(data):
            # Power was lost in the middle of a line. Remove the piece and say so.
            with _open(path, "r+b") as file:
                file.truncate(end)
            last = self._append(path, {
                "time": datetime.now().astimezone().isoformat(timespec="milliseconds"),
                "kind": "system", "task_id": None,
                "fields": {"event": "removed_unfinished_line", "bytes": len(data) - end},
            }, last)
        return path, last

    @staticmethod
    def _last_hash_before(files: list[Path]) -> str:
        for path in reversed(files):
            lines = _read(path).splitlines()
            match = _TAIL.search(lines[-1]) if lines else None
            if match:
                return match.group(1).decode()
        return _FIRST

    # --- Checking ---

    def verify(self) -> tuple[bool, str]:
        """Check the whole chain. The text says what is wrong and where."""
        if not self.folder.is_dir():
            return True, "The audit log is empty."
        with self._lock, self._folder_lock():
            files = self._day_files()
            head_file = self.folder / "head"
            head = _read(head_file).decode("ascii", "replace").strip() if head_file.exists() else ""
            last, count, head_seen = _FIRST, 0, False
            for path in files:
                with _open(path, "rb") as file:
                    for number, line in enumerate(file, 1):
                        problem = self._line_problem(line, last)
                        if problem:
                            if count == 0 and problem == "prev":
                                return False, f"The log starts at {path.name}, but earlier files are missing."
                            text = {"prev": "does not follow the line before it. A line was changed, "
                                            "removed or added",
                                    "hash": "was changed after it was written",
                                    "format": "is damaged or unfinished"}[problem]
                            return False, f"{path.name}, line {number} {text}."
                        last = _TAIL.search(line.rstrip(b"\n")).group(1).decode()
                        head_seen = head_seen or last == head
                        count += 1
        if head and not head_seen:
            return False, "The newest lines or files of the log are missing."
        if count and not head:
            return False, "The file that marks the end of the log is missing, so removed lines cannot be ruled out."
        if not count:
            return True, "The audit log is empty."
        return True, f"The audit log is intact: {count} lines in {len(files)} files."

    @staticmethod
    def _line_problem(line: bytes, last: str) -> str | None:
        match = _TAIL.search(line[:-1]) if line.endswith(b"\n") else None
        if match is None:
            return "format"
        body = line[:match.start()] + b"}"
        if hashlib.sha256(body).hexdigest() != match.group(1).decode():
            return "hash"
        try:
            record = json.loads(body)
        except ValueError:
            return "format"
        return None if record.get("prev") == last else "prev"
