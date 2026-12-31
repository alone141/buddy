"""Reading one part of a web page again and again, for a trigger: has it changed?

Every reading is a new visit without cookies or sign-ins. What cannot be read for sure is a problem and never a change,
so an error page or a sign-in page does not start a task.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any, Sequence, TYPE_CHECKING
from urllib.parse import urlsplit

from .clocks import TIME_TEXT
from .errors import BrowserError
from .reading import open_page, page_lines, SIGN_IN_PATH
from .text import clean, shorten

if TYPE_CHECKING:
    from .engine import BrowserService, Session

SETTLE_SECONDS = 5.0  # between the two readings that must agree before something counts as changed
VISIT_SECONDS = 45.0
WAIT_SECONDS = 120.0  # for the readings of other triggers
MAX_CHARS, MAX_PARTS, MAX_ID, MAX_LINES = 20_000, 100, 300, 400
_one_at_a_time = threading.Lock()


@dataclass(frozen=True)
class Part:
    id: str
    kind: str  # "page" | "section" | "table" | "list"
    title: str
    lines: tuple[str, ...]


def _heading(line: str) -> tuple[int, str]:
    """Level and text, or 0 for a line that is no heading."""
    found = re.match(r"(#{1,6}) (.*)", line)
    return (len(found[1]), found[2].strip()) if found else (0, "")


def parts_of(lines: Sequence[str]) -> list[Part]:
    """The whole page, each heading with what stands below it, and each table and list.

    A part is found again by its kind, the heading above it, and which one of that kind it is there. So a new paragraph
    elsewhere on the page does not matter, and a part that is gone is missed instead of mixed up with another.
    """
    found = [("page", "", (0, len(lines)))]
    under, start = "", 0
    for index, line in enumerate(lines):
        level, title = _heading(line)
        if level:
            end = next((later for later in range(index + 1, len(lines)) if 0 < _heading(lines[later])[0] <= level), len(lines))
            found.append(("section", title, (index, end)))
    shape = lambda line: "table" if " | " in line else "list" if line.startswith("- ") else ""
    while start < len(lines):
        level, title = _heading(lines[start])
        under = title if level else under
        kind, end = shape(lines[start]) if not level else "", start + 1
        while kind and end < len(lines) and shape(lines[end]) == kind:
            end += 1
        if kind:
            found.append((kind, under, (start, end)))
        start = end
    counts: dict[tuple[str, str], int] = {}
    parts = []
    for kind, title, (first, last) in found:
        name = shorten(title.casefold(), MAX_ID - 30)
        counts[kind, name] = counts.get((kind, name), 0) + 1
        parts.append(Part(f"{kind}|{counts[kind, name]}|{name}", kind, title, tuple(lines[first:last])))
    return parts


def fingerprint(lines: Sequence[str], now: float | None = None) -> str:
    """Two short marks for each line: as it is, and without its clocks. Only ``differs`` can compare them."""
    here = time.localtime(now)

    def without_clock(found: re.Match[str]) -> str:
        if found["h"] is None:  # "5 minutes ago", "just now"
            return "[time ago]"
        away = (int(found["h"]) * 60 + int(found["m"]) - here.tm_hour * 60 - here.tm_min) % 720
        return "[now]" if min(away, 720 - away) <= 2 else found[0]

    mark = lambda text: hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:8]
    shown = list(lines[:MAX_LINES]) + (["\n".join(lines[MAX_LINES:])] if len(lines) > MAX_LINES else [])
    return " ".join(mark(line) + mark(TIME_TEXT.sub(without_clock, line)) for line in shown)


def differs(first: str, second: str) -> bool:
    """Whether more than clocks changed. Opening hours look like a clock once a day, but then the line itself is the same."""
    lines, others = first.split(" "), second.split(" ")
    return len(lines) != len(others) or any(line[:8] != other[:8] and line[8:] != other[8:] for line, other in zip(lines, others))


async def _visit(session: Session, url: str) -> list[str]:
    """The lines of a page as the model would see them, without the numbers of elements."""
    host_of = session.service.rules.host_of
    await open_page(session, url, False, 1000)
    tab, look = session.current(), session.last_look
    if tab.status >= 400:
        raise BrowserError(f"The site answered with status {tab.status}.")
    if host_of(tab.page.url) != host_of(url):
        raise BrowserError(f"The address leads to another site ({session.tell(host_of(tab.page.url), 100)}).")
    if look is None or look.broken or look.cut or look.unread:
        raise BrowserError("The page could not be read completely.")
    if tab.bad_frames:
        raise BrowserError("A frame of the page answered with an error.")
    if any(info.get("type") == "password" for view in look.frames for info in view.elements) or SIGN_IN_PATH.search(urlsplit(tab.page.url).path) and not SIGN_IN_PATH.search(urlsplit(url).path):
        raise BrowserError("The page asks for a sign-in. A trigger can only read pages that need none.")
    text = session.redact("\n".join(page_lines(session, tab, look.frames[0])))
    return [line for line in (re.sub(r"\[\d+\] ", "", re.sub(r"^> ", "", line)).strip() for line in text.split("\n")) if line]


def _visit_alone(service: BrowserService, url: str, cancel: threading.Event | None) -> list[str]:
    problem = service.rules.check_url(url)
    if problem:
        raise BrowserError(problem)
    end = time.monotonic() + WAIT_SECONDS
    while not _one_at_a_time.acquire(timeout=0.2):
        if cancel is not None and cancel.is_set():
            raise BrowserError("Cancelled.")
        if time.monotonic() > end:
            raise BrowserError("Other pages are being read for triggers and take too long.")
    name = f"watch-{secrets.token_hex(4)}"
    try:
        return service.call(name, lambda session: _visit(session, url), VISIT_SECONDS, cancel)
    finally:
        service.close_task(name)
        _one_at_a_time.release()


def page_parts(service: BrowserService, url: str) -> list[dict[str, Any]]:
    """For the user, who picks one. The page is read twice, to say which parts never stand still and so cannot be watched."""
    parts = [part for part in parts_of(_visit_alone(service, url, None)) if part.kind in ("page", "section") or len(part.lines) > 1][:MAX_PARTS]
    time.sleep(SETTLE_SECONDS)
    again = {part.id: fingerprint(part.lines) for part in parts_of(_visit_alone(service, url, None))}
    return [{"id": part.id, "kind": part.kind, "title": shorten(part.title, 200), "sample": shorten(clean(" / ".join(part.lines[:6])), 300),
             "steady": part.id in again and not differs(fingerprint(part.lines), again[part.id])} for part in parts]


def read_page_part(service: BrowserService, url: str, part_id: str, known: str, cancel: threading.Event | None) -> dict[str, Any]:
    def read() -> tuple[str, str]:
        part = next((part for part in parts_of(_visit_alone(service, url, cancel)) if part.id == part_id), None)
        if part is None:
            raise BrowserError("The chosen part is not on the page any more.")
        return shorten("\n".join(part.lines), MAX_CHARS), fingerprint(part.lines)

    text, mark = read()
    if not known or not differs(known, mark):
        return {"text": text, "fingerprint": mark, "changed": False, "restless": False}
    if (cancel or threading.Event()).wait(SETTLE_SECONDS):
        raise BrowserError("Cancelled.")
    text, again = read()
    if differs(mark, again):  # it is changing right now. If this comes again and again, the user should know
        return {"text": text, "fingerprint": known, "changed": False, "restless": True}
    return {"text": text, "fingerprint": again, "changed": True, "restless": False}
