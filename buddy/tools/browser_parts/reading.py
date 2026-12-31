"""Opening pages and turning them into text for the model."""

from __future__ import annotations

import asyncio
import re
from collections import Counter
from typing import Any, Sequence
from urllib.parse import urlsplit

from .errors import BrowserError
from .look import blind_name, FrameLook, take_look
from .engine import Element, explain, MAX_TABS, quietly, Session, Tab
from .sites import canonical_host
from .text import INVISIBLE


OPEN_SECONDS = 30
_NO_ANSWER = "The site did not answer within {} seconds."
LEAVE_SECONDS = 4  # to get away from a page that did not answer

#
# Everything here is redacted as a whole before it is searched or cut. Lines that come from the page start with
# "> ", and a number in square brackets is always Buddy's, so page text cannot pass for a note or an element.

_NUMBER_IN_BRACKETS = re.compile(r"[\[［【〔]\s*(\d+)\s*[\]］】〕]")


def _element_text(session: Session, number: int, info: dict[str, Any]) -> str:
    say = lambda text, limit=300: _NUMBER_IN_BRACKETS.sub(r"(\1)", session.tell(text, limit)).replace('"', "'")
    line = f"[{number}] {info['kind']}"
    if info["label"]:
        line += f' "{say(info["label"])}"'
    if info.get("also"):
        line += f' (labelled "{say(info["also"])}")'
    if info["secret"]:
        line += " (private, Buddy never fills this in" + ("; filled in)" if info.get("value") else ")")
    elif "value" in info:
        line += f' = "{say(info["value"], 1000)}"'
    if info.get("options") and not info["secret"]:
        line += " options: " + ", ".join(f'"{say(option, 100)}"' for option in info["options"][:40])
        line += f", and {len(info['options']) - 40} more" if len(info["options"]) > 40 else ""
    if info.get("checked") is not None:
        line += " (on)" if info["checked"] else " (off)"
    line += "".join(f" ({state})" for state in ("selected", "expanded", "pressed", "disabled", "readonly") if info.get(state))
    href = info.get("href", "")
    if info["kind"] == "link" and href and not href.lower().startswith("javascript:"):
        shown = session.tell_address(href, 0)
        line += " -> " + (shown if len(shown) <= 500 else "(very long address, use browser_click)")
    return line


def page_lines(session: Session, tab: Tab, view: FrameLook) -> list[str]:
    """The text of a frame, line by line, with its elements numbered."""
    numbers: list[int] = []
    for info in view.elements:
        number = session.next_number
        session.next_number += 1
        numbers.append(number)
        session.elements[number] = Element(number, tab, view.frame, view.token, info["id"], info)
    lines: list[str] = []
    line, fixed = "", False

    def end() -> None:
        nonlocal line, fixed
        text = INVISIBLE.sub("", line)
        text = text.rstrip() if fixed else re.sub(r" {2,}", " ", text).strip()
        text = _NUMBER_IN_BRACKETS.sub(r"(\1)", text)
        text = re.sub("\x01(\\d+)\x02", lambda found: _element_text(session, numbers[int(found[1])], view.elements[int(found[1])]), text)
        if text.strip(" -#|"):
            lines.append("> " + text)
        line, fixed = "", False

    def page_text(text: str) -> str:
        return re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", " ", text)

    for segment in view.segments:
        if isinstance(segment, str):
            line += page_text(segment)
        elif isinstance(segment, int):
            line += ("" if not line or line.endswith(" ") else " ") + f"\x01{segment}\x02 "
        elif segment[0] == "m":
            line += segment[1]
        elif segment[0] == "c":
            line += " | " if line.strip(" >") else ""
        elif segment[0] == "s":
            line += " "
        elif segment[0] == "p":
            for number, piece in enumerate(segment[1].split("\n")):
                if number:
                    end()
                line, fixed = line + page_text(piece.replace("\t", "    ")), True
        else:
            end()
            if segment[0] == "d":
                lines.append("--- dialog")
            elif segment[0] == "x":
                lines.append(f"--- {blind_name(segment[1])} that Buddy cannot read")
            elif segment[0] == "f":
                child = view.inner.get(segment[1])
                if child is not None:
                    lines += [f"--- frame {session.tell_address(child.url)}", *page_lines(session, tab, child), "--- end of frame"]
                else:
                    lines.append("--- a frame that Buddy could not read")
    end()
    return lines


async def read_page(session: Session, tab: Tab, size: int, find: str = "", quiet: bool = True) -> str:
    """Take a new reading of the page: text with numbered elements. Older numbers stop working."""
    for attempt in range(3):
        session.forget_page()
        try:
            look = await take_look(tab)
            break
        except Exception:
            if attempt == 2 or tab.crashed or tab.page.is_closed():
                raise
            await session.settle(tab, 3)  # it moved to another address while it was being read
    session.last_look, session.touched = look, False
    session.parts_url = tab.page.url
    lines = session.redact("\n".join(page_lines(session, tab, look.frames[0]))).split("\n")
    if look.cut:
        lines.append("[The page is longer than Buddy reads at once.]")
    if look.broken:
        lines.append("[Parts of the page could not be read.]")
    if find:
        lines = _matching_lines(lines, find) or ["The text does not appear on this page."]
    session.parts = _split_parts([line for line in lines if line] or ["(The page shows no text.)"], size)
    return await page_header(session, tab, quiet) + part_text(session, 1)


def _matching_lines(lines: list[str], find: str) -> list[str]:
    hits = [number for number, line in enumerate(lines) if find.casefold() in line.casefold()]
    keep = sorted({near for hit in hits for near in range(max(0, hit - 2), min(len(lines), hit + 3))})
    found: list[str] = []
    for index, number in enumerate(keep):
        if index and keep[index - 1] != number - 1:
            found.append("...")
        found.append(lines[number])
    return found


def _split_parts(lines: Sequence[str], size: int) -> list[str]:
    parts: list[str] = []
    current: list[str] = []
    length = 0
    for line in lines:
        start = "> " if line.startswith("> ") else ""
        while line:
            piece, line = line[:size], line[size:]
            line = start + line if line else ""  # what goes on is still page text
            if current and length + len(piece) + 1 > size:
                parts.append("\n".join(current))
                current, length = [], 0
            current.append(piece)
            length += len(piece) + 1
    if current or not parts:
        parts.append("\n".join(current))
    return parts


def part_text(session: Session, part: int) -> str:
    if not 1 <= part <= len(session.parts):
        raise BrowserError(f"This reading has {len(session.parts)} parts.")
    more = f"\n[Part {part} of {len(session.parts)}. Use browser_read with part={part + 1} for more.]" if part < len(session.parts) else ""
    return session.parts[part - 1] + more


async def page_header(session: Session, tab: Tab, quiet: bool = True) -> str:
    lines = [f"Page: {session.tell(await quietly(tab.page.title()) or '', 200)}", f"Address: {session.tell_address(tab.page.url, 1000)}"]
    if tab.space.host:
        lines.append(f"This page uses the user's sign-in for {tab.space.host}." if session.service.rules.host_of(tab.page.url) == tab.space.host else
                     f"The user's sign-in for {tab.space.host} does not count on this page, because it belongs to another site.")
    if len(session.tabs) > 1:
        lines.append(f"Tab {tab.number}; {len(session.tabs)} tabs are open (browser_tabs lists them)")
    if not quiet:
        lines.append("Note: the page is still loading or keeps changing. Use browser_wait if something is missing.")
    return "\n".join(lines + report_lines(session)) + "\n\n"


def report_lines(session: Session) -> list[str]:
    """What happened on the page since the last answer."""
    lines = [f"Note: {text}" for text in session.take_notices()]
    if session.untold:
        lines.append("Note: this changed on the page after you last saw it, and the user's approval card said so: " + "; ".join(session.untold))
        session.untold = []
    blocked = Counter(problem.host for problem in session.problems if problem.blocked)
    failed = Counter(problem.host for problem in session.problems if not problem.blocked)
    session.problems = []
    for title, hosts in (("Blocked, not an allowed site", blocked), ("Could not be reached", failed)):
        if hosts:
            shown = ", ".join(session.tell(host, 80) for host, _count in hosts.most_common(8))
            lines.append(f"Note: {title}: {shown}" + (f" and {len(hosts) - 8} more" if len(hosts) > 8 else ""))
    return lines


def page_problem(session: Session, tab: Tab) -> str | None:
    """Why the page that is shown is not a page of an allowed site, or None."""
    url = tab.page.url
    if url in ("", "about:blank") or url.startswith("blob:"):
        return None
    return session.service.rules.check_url(url)


async def go_to(page: Any, url: str) -> Any:
    """Open an address. Tried again when the browser did not even reach Buddy's proxy, because nothing was sent then."""
    for attempt in range(3):
        try:
            return await page.goto(url, wait_until="commit", timeout=OPEN_SECONDS * 1000)
        except Exception as error:
            if attempt == 2 or "ERR_PROXY_CONNECTION_FAILED" not in str(error):
                raise
            await asyncio.sleep(0.5)


def timed_out(error: Exception) -> bool:
    """Whether Playwright gave up because its time was over."""
    return re.search(r"Timeout \d+(\.\d+)?ms exceeded", str(error)) is not None


async def leave_page(page: Any) -> None:
    """Leave a page that did not answer. The browser goes on waiting for it, and its late answer would push away what is
    opened next. ``window.stop()`` does not end that, but once an empty page is there, nothing older can arrive."""
    async def leave() -> None:
        while not page.is_closed():
            try:
                await page.goto("about:blank", wait_until="commit")
                return
            except Exception:  # the late answer came at this very moment
                await asyncio.sleep(0.1)

    await quietly(asyncio.wait_for(leave(), LEAVE_SECONDS))


async def open_page(session: Session, url: str, new_tab: bool, size: int) -> str:
    lost, rules = session.lost, session.service.rules
    space = session.spaces.get(rules.host_of(url)) or await session.open_space()
    if not new_tab and (session.active is None or session.active.space is not space):  # the task's page of that kind, if it has one
        session.active = next((tab for tab in reversed(session.tabs) if tab.space is space and not tab.crashed), None)
    if session.active is None or new_tab or session.active.crashed:
        if len(session.tabs) >= MAX_TABS:
            raise BrowserError(f"{MAX_TABS} tabs are open. Close one with browser_tabs first.")
        page = await space.context.new_page()
        session.active = next(tab for tab in session.tabs if tab.page is page)
    tab = session.current()
    session.problems = []
    session.forget_page()
    status, tab.status = "", 0
    try:
        response = await go_to(tab.page, url)
        tab.status = response.status if response is not None else 0
        if response is not None and response.headers.get("x-buddy-proxy"):
            raise BrowserError(open_problem(session, url, ""))
        if response is not None and response.status >= 400:
            status = f"The site answered with status {response.status}.\n"
    except BrowserError:
        await quietly(tab.page.goto("about:blank"))
        raise
    except Exception as error:
        text = str(error)
        if "Download is starting" in text or "ERR_ABORTED" in text:
            session.take_notices()
            hint = "Use browser_download with this address to save it." if session.service.config.browser.downloads \
                else session.service.downloads_off
            raise BrowserError(f"This address is a file to download, not a page. {hint}") from None
        if tab.crashed or tab.page.is_closed() or session.lost:
            raise
        if timed_out(error):
            await leave_page(tab.page)
            raise BrowserError(f"{_NO_ANSWER.format(OPEN_SECONDS)} This tab is empty now.") from None
        await quietly(asyncio.wait_for(tab.page.evaluate("window.stop()"), 2))
        problem = open_problem(session, url, text)
        if tab.page.url.startswith("chrome-error:") or page_problem(session, tab):
            await quietly(tab.page.goto("about:blank"))
        raise BrowserError(problem) from None
    quiet = await session.settle(tab, 8)
    problem = page_problem(session, tab)
    if problem:
        problem = open_problem(session, url, "") if session.problems else problem
        await quietly(tab.page.goto("about:blank"))
        raise BrowserError(problem)
    note = "Note: the browser had stopped, so earlier pages and entries are gone.\n" if lost else ""
    text = await read_page(session, tab, size, quiet=quiet)
    host = rules.host_of(tab.page.url)
    if tab.space.host:
        note += _asks_again(session, tab, url, response)
    elif session.service.sign_ins.has(host):
        note += f"Note: the user has a lasting sign-in for {host}. browser_sign_in asks whether this task may use it.\n"
    return note + status + text


# Whole parts of an address only: /accessories, /lessons and /authors are no pages to sign in.
SIGN_IN_PATH = re.compile(r"(?:^|/)(?:(?:user|do|kullanici|uye|account)[-_]?)?(?:log[-_]?[io]n|sign[-_]?[io]n|sso|o?auth2?|oturum[-_]?ac|giris(?:[-_]?yap)?|anmeld(?:en|ung)|saml2?)"
                          r"\d*(?:\.\w+)?(?:/|$)", re.IGNORECASE)


def _asks_again(session: Session, tab: Tab, url: str, response: Any) -> str:
    """Whether a signed-in site wants a new sign-in: it leads to another host, or to a page with a form to sign in.

    A page to change a password has a password field too, but neither a field for a name nor such an address.
    """
    space, look = tab.space, session.last_look
    moved = tab.page.url.split("#")[0] != url.split("#")[0]
    kinds = {info.get("type") for view in look.frames for info in view.elements} if look is not None else set()
    form = "password" in kinds and (bool(kinds & {"text", "email", "tel"}) or SIGN_IN_PATH.search(urlsplit(tab.page.url).path) is not None)
    asks = session.service.rules.host_of(tab.page.url) != space.host or (response is not None and response.status == 401) or (moved and form)
    if space.version:
        session.service.sign_ins.note(space.host, space.version, run_out=asks)
    return (f"Note: the user's sign-in for {space.host} has probably run out, because the site asks for a sign-in again. If the page shows a form to "
            "sign in, Buddy asks the user by itself. Otherwise ask with ask_user to take over this page and sign in there.\n") if asks else ""


def open_problem(session: Session, url: str, text: str) -> str:
    problems, session.problems = session.problems, []
    code = re.search(r"net::(ERR_\w+)", text)
    if code and "CERT" in code[1]:
        return f"The site's certificate is not trusted on this PC ({code[1]}), so the page was not opened."
    if problems:
        last = problems[-1]
        wanted = canonical_host(urlsplit(url).hostname or "")
        via = f"The page led to another address ({last.host}). " if last.blocked and last.host != wanted else ""
        return f"{via}{last.reason}" if last.blocked else f"{last.host} could not be reached. {last.reason}"
    if "Timeout" in text:
        return _NO_ANSWER.format(OPEN_SECONDS)
    return f"The page could not be opened ({code[1] if code else explain(Exception(text))})."
