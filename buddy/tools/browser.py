"""Browser tools, and the service that runs the browser.

Every request a page makes goes through a small proxy inside Buddy, one per task, which refuses
every host that is not allowed. The check sits there and not in a Playwright route handler because
Playwright calls a route handler only for the first address of a redirect chain, and because
turning routes on makes it answer CORS preflights itself, for any site.

Playwright's asyncio interface runs on one dedicated thread, so a slow page in one task does not
hold up the others. Nothing outside this file sees asyncio.

Text from a page takes two ways. To the model it goes redacted, as a whole, before anything is cut or
searched. To the approval card it goes as it is, because the user must see what will really happen.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from dataclasses import replace
from typing import Any, Sequence, TYPE_CHECKING
from urllib.parse import urlsplit

from ..types import Risk, RuleOffer, Tool, ToolContext, ToolResult
from .browser_parts.acting import Action, Click, Key, Select, Type, typed_refusal
from .browser_parts.calls import on_browser, reading_tool, room_for, service_of
from .browser_parts.compare import bring_into_view
from .browser_parts.downloads import Download
from .browser_parts.errors import BrowserError
from .browser_parts import login
from .browser_parts.look import handle_of, Look, take_look
from .browser_parts.page_script import PAGE_HEIGHT_JS, SCROLL_JS
from .browser_parts.reading import leave_page, open_page, page_header, page_problem, part_text, read_page, timed_out
from .browser_parts.engine import BrowserService, quietly, Session, Tab, VIEWPORT
from .browser_parts.text import clean, for_card, plain

if TYPE_CHECKING:
    from ..config import Config

__all__ = ["BrowserError", "BrowserService", "tools"]  # what the rest of Buddy uses


BACK_SECONDS = 15


# Tools that only read

def _open_run(args: dict[str, Any], ctx: ToolContext) -> str:
    refusal = _open_forbid(args, ctx)
    if refusal:
        raise BrowserError(refusal)
    return on_browser(ctx, lambda session: open_page(session, args["url"], bool(args.get("new_tab")), room_for(ctx)), 90)


def _open_forbid(args: dict[str, Any], ctx: ToolContext) -> str | None:
    try:
        return service_of(ctx).rules.check_url(args["url"]) or typed_refusal(args["url"], ctx)
    except BrowserError as error:
        return str(error)


def _open_risk(args: dict[str, Any], ctx: ToolContext) -> Risk:
    """Any address can carry data out, in its host name too. Only a site that the user named is free to open."""
    rules = service_of(ctx).rules
    parts = urlsplit(args["url"])
    port = parts.port or (443 if parts.scheme == "https" else 80)
    return Risk.READ if rules.listed(parts.hostname or "", port) else Risk.EXTERNAL


def _open_offers(args: dict[str, Any], ctx: ToolContext) -> list[RuleOffer]:
    host = service_of(ctx).rules.host_of(args["url"])
    return [RuleOffer("browser_open", "host", host, f"Always open addresses on {host}")] if host else []


def _sign_in_host(args: dict[str, Any], ctx: ToolContext) -> str:
    return service_of(ctx).rules.host_of(args["url"])


def _sign_in_given(args: dict[str, Any], ctx: ToolContext) -> bool:
    session = service_of(ctx).session_of(ctx.task_id)
    return session is not None and _sign_in_host(args, ctx) in session.spaces


def _sign_in_forbid(args: dict[str, Any], ctx: ToolContext) -> str | None:
    return _open_forbid(args, ctx)


def _sign_in_risk(args: dict[str, Any], ctx: ToolContext) -> Risk:
    """Using a lasting sign-in asks. Without one the address is only opened, and the pop-up is the question."""
    kept = service_of(ctx).sign_ins.has(_sign_in_host(args, ctx))
    cards = service_of(ctx).sign_in_cards
    kept = cards.setdefault(ctx.call_id, kept) and kept  # what the first card said counts
    while len(cards) > 500:  # calls that were denied never run
        cards.pop(next(iter(cards)), None)
    return Risk.EXTERNAL if kept and not _sign_in_given(args, ctx) else _open_risk(args, ctx)


def _sign_in_summary(args: dict[str, Any], ctx: ToolContext) -> str:
    host = for_card(ctx, _sign_in_host(args, ctx), 200)
    return f"Use your sign-in for {host}" if service_of(ctx).sign_ins.has(_sign_in_host(args, ctx)) else f"Open the page to sign in to {host}"


def _sign_in_offers(args: dict[str, Any], ctx: ToolContext) -> list[RuleOffer]:
    host = _sign_in_host(args, ctx)
    if not service_of(ctx).sign_ins.has(host):
        return []
    return [RuleOffer("browser_sign_in", "host", host, f"Always let tasks use my sign-in for {host} (the site may change something when an address is opened)")]


def _sign_in_run(args: dict[str, Any], ctx: ToolContext) -> str:
    service, host = service_of(ctx), _sign_in_host(args, ctx)
    on_card = service.sign_in_cards.pop(ctx.call_id, False)
    if not service.sign_ins.has(host):
        return _open_run(args, ctx)
    if not on_card and not _sign_in_given(args, ctx):  # another task has saved it since then
        raise BrowserError(f"There is a lasting sign-in for {host} since a moment ago. Nothing was done. Use browser_sign_in again, so that the user is asked.")

    async def work(session: Session) -> str:
        if host not in session.spaces:
            kept = service.sign_ins.load(host)
            if kept is None:
                raise BrowserError(f"The sign-in for {host} is gone or cannot be read on this PC. Use browser_open. Buddy then asks the user to sign in.")
            await session.open_space(kept)
            service.sign_ins.note(host, kept.version, used=True)
            service.audit_later("system", session.task_id, event="signin_used", host=host)
        return await open_page(session, args["url"], False, room_for(ctx))
    return on_browser(ctx, work, 90)


def _sign_in_detail(args: dict[str, Any], ctx: ToolContext) -> str:
    host = _sign_in_host(args, ctx)
    if not service_of(ctx).sign_ins.has(host):
        return f"First address: {for_card(ctx, args['url'])}\nIf the page asks for a sign-in, Buddy asks you in a pop-up."
    kept = service_of(ctx).sign_ins.load(host)
    since = time.strftime("%Y-%m-%d %H:%M", time.localtime(kept.signed_in_at)) if kept else "unknown"
    return "\n".join([
        f"Site: {host}", f"You signed in there on: {since}", *(["The site asked for a new sign-in the last time, so this one has probably run out."] if kept and kept.run_out else []),
        f"First address: {for_card(ctx, args['url'])}", "",
        f"Until this task ends, it opens and reads pages on {host} as you, without asking each time.",
        "Some sites change something just because an address is opened. Buddy cannot see that beforehand.",
        "Every click, entry and download still asks, unless you allowed it with a rule.",
        "Buddy does not give this sign-in to other sites, other subdomains or other tasks.",
        "But a command that you approve runs as you, and could read all sign-ins that Buddy keeps."])


def _read_run(args: dict[str, Any], ctx: ToolContext) -> str:
    part, find = args.get("part", 1), args.get("find") or ""

    async def work(session: Session) -> str:
        tab = session.current()
        if part > 1:
            if not session.parts or session.parts_url != tab.page.url:
                raise BrowserError("The page changed since it was read. Use browser_read without part first.")
            return part_text(session, part)
        quiet = await session.settle(tab, 4)
        return await read_page(session, tab, room_for(ctx), find, quiet)
    return on_browser(ctx, work)


def _screenshot_run(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    async def work(session: Session) -> ToolResult:
        tab = session.current()
        page = tab.page
        hidden = []
        for view in (await take_look(tab)).frames:
            private = [info["id"] for info in view.elements if info["secret"]]
            body = base64.b64encode(json.dumps({"op": "nodes", "token": view.token, "ids": private}).encode()).decode()
            hidden.append(view.frame.locator(f"buddy={body}"))
        options: dict[str, Any] = {"mask": hidden, "timeout": 15000}
        if args.get("full_page"):
            height = await page.evaluate(PAGE_HEIGHT_JS)
            options |= {"full_page": True, "clip": {"x": 0, "y": 0, "width": VIEWPORT["width"], "height": min(int(height), 5000)}}
        png = await page.screenshot(type="png", **options)
        return ToolResult((await page_header(session, tab)).rstrip() + "\nPicture of the page.", images=[png])
    return on_browser(ctx, work)


def _back_run(args: dict[str, Any], ctx: ToolContext) -> str:
    async def work(session: Session) -> str:
        tab = session.current()
        before = tab.page.url
        session.forget_page()
        try:
            response = await tab.page.go_back(wait_until="commit", timeout=BACK_SECONDS * 1000)
        except Exception as error:
            if not timed_out(error):
                raise
            await leave_page(tab.page)
            raise BrowserError(f"The earlier page did not answer within {BACK_SECONDS} seconds. This tab is empty now. Use browser_open.") from None
        if response is None and tab.page.url == before:
            raise BrowserError("There is no earlier page in this tab.")
        quiet = await session.settle(tab)
        problem = page_problem(session, tab)
        if problem:
            await quietly(tab.page.goto("about:blank"))
            raise BrowserError("The earlier page cannot be shown again. Use browser_open.")
        return await read_page(session, tab, room_for(ctx), quiet=quiet)
    return on_browser(ctx, work)


async def _scroll(tab: Tab, direction: str, pages: int) -> tuple[int, int]:
    found = await tab.page.evaluate(SCROLL_JS, [direction, pages])
    try:
        return int(found[0]), int(found[1])
    except (TypeError, ValueError, IndexError):  # the page changed what its own functions return
        return 0, 0


def _scroll_run(args: dict[str, Any], ctx: ToolContext) -> str:
    async def work(session: Session) -> str:
        tab = session.current()
        if args.get("element") is not None:
            element = session.element(args["element"])
            if await handle_of(element) is None:
                raise BrowserError("The element is no longer on the page. Use browser_read again.")
            await bring_into_view(element)
            await session.settle(tab, 3)
            return "The element is in view."
        position, room = await _scroll(tab, args.get("direction", "down"), args.get("pages", 1))
        await session.settle(tab, 4)
        _same, now = await _scroll(tab, "down", 0)
        where = "at the end" if position >= now - 2 else "at the top" if position <= 0 else f"{100 * position // max(1, now)}% down"
        grew = " The page loaded more content. Use browser_read to see it." if now > room + 50 else ""
        return f"Scrolled. The view is {where}.{grew}"
    return on_browser(ctx, work)


def _tabs_run(args: dict[str, Any], ctx: ToolContext) -> str:
    action, number = args.get("action", "list"), args.get("tab")

    async def work(session: Session) -> str:
        if session.lost:
            raise BrowserError(session.lost)
        if action != "list":
            tab = next((tab for tab in session.tabs if tab.number == number), None)
            if tab is None:
                raise BrowserError(f"There is no tab {number}.")
            if action == "close":
                await tab.page.close()
            else:
                session.active = tab
            session.forget_page()
        lines = [f"{'* ' if tab is session.active else '  '}Tab {tab.number}: "
                 f"{session.tell(await quietly(tab.page.title()) or '', 100)} {session.tell_address(tab.page.url)}" for tab in session.tabs]
        return "\n".join(["Open tabs (* is in front):", *lines] if lines else ["No tab is open."])
    return on_browser(ctx, work)


def _visible_text(look: Look) -> list[str]:
    """The text of every line or box, with that of the elements in it."""
    lines: list[str] = []
    for view in look.frames:
        block, line = -1, ""
        for index, part in enumerate(view.parts):
            if part[2] != block:
                lines.append(clean(line))
                block, line = part[2], ""
            line += view.words(index)
        lines.append(clean(line))
    return lines


def _wait_run(args: dict[str, Any], ctx: ToolContext) -> str:
    wanted, gone, seconds = args["text"].casefold(), bool(args.get("gone")), args.get("seconds", 15)

    async def work(session: Session) -> str:
        tab, end = session.current(), time.monotonic() + seconds
        while True:
            look = await quietly(take_look(tab))
            # Searched after redaction, so an answer cannot confirm a guess of a key.
            text = session.redact("\n".join(_visible_text(look))) if look is not None else ""
            shown = wanted in text.casefold()
            if look is not None and shown != gone:
                return f'The text is {"gone" if gone else "on the page"}. Use browser_read to see the page.'  # not repeated: hidden words in it would confirm a guess
            if time.monotonic() >= end:
                state = "is still on the page" if gone else "did not appear"
                raise BrowserError(f"The text {state} within {seconds} seconds.")
            await asyncio.sleep(0.4)
            tab = session.current()
    return on_browser(ctx, work, seconds + 20)


def _schema(required: Sequence[str] = (), **properties: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


def _only_for_its_page(tool: Tool) -> Tool:
    """No call counts any more once the user took over the page after it was proposed, whatever tool it is for."""
    def outdated(ctx: ToolContext) -> str | None:
        service = ctx.services.get("browser")
        return service.outdated(ctx.task_id, ctx.call_id) if service is not None else None

    def forbid(args: dict[str, Any], ctx: ToolContext) -> str | None:
        return outdated(ctx) or (tool.forbid(args, ctx) if tool.forbid else None)

    def run(args: dict[str, Any], ctx: ToolContext) -> Any:
        problem = outdated(ctx)
        return ToolResult(problem, is_error=True) if problem else tool.run(args, ctx)
    return replace(tool, forbid=forbid, run=run)


_SHOWS_A_PAGE = {"browser_open": True, "browser_sign_in": True, "browser_read": True, "browser_back": True,  # True: it only reads
                 "browser_click": False, "browser_type": False, "browser_select": False, "browser_key": False}


def _stops_at_a_sign_in(tool: Tool) -> Tool:
    """When the step has led to a page to sign in, the task waits for the user (login.py)."""
    if tool.name not in _SHOWS_A_PAGE:
        return tool

    def run(args: dict[str, Any], ctx: ToolContext) -> Any:
        result = tool.run(args, ctx)
        if not isinstance(result, ToolResult) or result.is_error:
            return result
        return login.pause(ctx, result, tool.name == "browser_sign_in", _SHOWS_A_PAGE[tool.name]) or result
    return replace(tool, run=run, resume=login.resume(_SHOWS_A_PAGE[tool.name]))


def tools(config: Config) -> list[Tool]:
    """The browser tools. The service is found in ``ctx.services["browser"]``."""
    return [_only_for_its_page(_stops_at_a_sign_in(tool)) for tool in _tools()]


def _tools() -> list[Tool]:
    text = lambda note, **more: {"type": "string", "description": note, **more}
    flag = lambda note: {"type": "boolean", "description": note}
    number = lambda note, **more: {"type": "integer", "description": note, **more}
    element = number("Number of the element from the last browser_read", minimum=1)
    read = lambda _args, _ctx: Risk.READ
    external = lambda _args, _ctx: Risk.EXTERNAL

    def acting(action: Action, description: str, parameters: dict[str, Any]) -> Tool:
        return Tool(action.tool, description, parameters, action.run, external, action.summary, detail=action.detail,
                    offers=action.offers, forbid=action.forbid)

    return [
        Tool("browser_open", "Open a web address and return the page. Lines that start with > are page text, with numbered elements such as [12]. "
             "Only sites the user allowed can be opened. Prefer this to clicking a link: it needs no approval.",
             _schema(["url"], url=text("Full address, starting with http:// or https://"), new_tab=flag("Open in a new tab")),
             reading_tool(_open_run), _open_risk, lambda args, ctx: f"Open {for_card(ctx, args['url'], 300)}",
             detail=lambda args, ctx: f"Address: {for_card(ctx, args['url'])}", offers=_open_offers, forbid=_open_forbid),
        Tool("browser_sign_in", "Open an address where the user has to be signed in. Uses the user's lasting sign-in for that site. If there is none, Buddy asks "
             "the user for name and password in a pop-up when the page has a form for them; you never see them. After that, browser_open uses it on this site until the task ends.",
             _schema(["url"], url=text("Full address on the site, starting with http:// or https://")), reading_tool(_sign_in_run),
             _sign_in_risk, _sign_in_summary, detail=_sign_in_detail, offers=_sign_in_offers, forbid=_sign_in_forbid),
        Tool("browser_read", "Read the open page again: text with numbered elements. Numbers from earlier readings stop "
             "working. A long page comes in parts. Use find to get only the lines that contain a word.",
             _schema(part=number("Which part of the last reading to return", minimum=1), find=text("Show only lines with this text")),
             reading_tool(_read_run), read, lambda _args, _ctx: "Read the open page"),
        Tool("browser_wait", "Wait until a text appears on the open page, or until it is gone.",
             _schema(["text"], text=text("Text to wait for", minLength=1), gone=flag("Wait until it is gone"),
                     seconds=number("At most this long, 15 if not given", minimum=1, maximum=60)),
             reading_tool(_wait_run), read, lambda args, _ctx: f"Wait for \"{plain(args['text'], 80)}\" on the page"),
        Tool("browser_screenshot", "Take a picture of the open page. Use browser_read for text.",
             _schema(full_page=flag("The whole page, not only the visible part")),
             reading_tool(_screenshot_run), read, lambda _args, _ctx: "Take a picture of the open page"),
        Tool("browser_back", "Go back to the previous page in this tab and read it.", _schema(), reading_tool(_back_run), read,
             lambda _args, _ctx: "Go back one page"),
        Tool("browser_scroll", "Scroll the open page, for example to load more of a long list. Reading does not need "
             "scrolling.", _schema(direction=text("Where to scroll, down if not given", enum=["down", "up", "top", "bottom"]),
                                   pages=number("How many screens, 1 if not given", minimum=1, maximum=20),
                                   element=number("Scroll this element into view instead", minimum=1)),
             reading_tool(_scroll_run), read, lambda _args, _ctx: "Scroll the open page"),
        Tool("browser_tabs", "List the open tabs, bring one to the front, or close one.",
             _schema(action=text("What to do, list if not given", enum=["list", "select", "close"]), tab=number("Tab number", minimum=1)),
             reading_tool(_tabs_run), read, lambda args, _ctx: f"Browser tabs: {args.get('action', 'list')}"),
        acting(Click("browser_click", "Click", "Always allow clicks on"),
               "Click an element. If the page asks for confirmation, Buddy answers Cancel and tells you the question.",
               _schema(["element"], element=element, double=flag("Double-click"),
                       accept_dialog=text("The exact question of the page to answer with OK"),
                       dialog_answer=text("Text to enter when the page's question asks for one"))),
        acting(Type("browser_type", "Type", "Always allow typing on"),
               "Put text into a field, replacing what is there. Never for passwords, one-time codes or payment cards.",
               _schema(["element", "text"], element=element, text=text("The text", maxLength=100000),
                       append=flag("Keep the present text and add to it"), submit=flag("Press Enter afterwards"))),
        acting(Select("browser_select", "Choose", "Always allow choosing options on"),
               "Choose options in a select box, by the text of the option.",
               _schema(["element", "options"], element=element,
                       options={"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 50})),
        acting(Key("browser_key", "Press", "Always allow keys on"),
               "Press a key such as Enter, Tab, Escape, ArrowDown or Ctrl+A, in an element or where the focus is.",
               _schema(["key"], key=text("One key, with Ctrl+, Shift+ or Alt+ before it if needed", minLength=1, maxLength=40),
                       element=element, times=number("How often, 1 if not given", minimum=1, maximum=20))),
        acting(Download("browser_download", "Download", "Always allow downloads from"),
               "Save the file behind an element or an address in the task's folder. It is not opened.",
               _schema(element=element, url=text("Address of the file"), save_as=text("File name, or a path in the allowed folders"))),
    ]
