"""The tools that act on a page: click, type, choose and press keys."""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any, Callable

from ...types import AskAgain, RuleOffer, ToolContext, ToolResult
from .calls import name_of, on_browser, room_for, service_of
from .compare import ask_again, bind_call, ChangedElsewhere, describe_changes, describe_element, focused_place, has_focus, may_change_lines, near_text, news_lines, unlike, verify_page
from .errors import BrowserError, Sent
from .look import ask_page, handle_of, take_look
from .private import looks_like_card
from .reading import open_problem, page_problem, read_page, report_lines
from .engine import Binding, Element, explain, quietly, Session, Tab
from .text import clean, for_card, plain, shorten, shown_url


ASK_SECONDS = 45.0  # to find out what a call is about, on a page that keeps changing
HOVER_SECONDS = 0.25  # for the page to react to the mouse pointer, before it is compared again
_AFTER = {
    "": "Nothing was done. Use browser_read to see the page as it is now.",
    "pointer": "The click was not sent. The mouse pointer is over the element now, and the page may have reacted to that. "
               "Use browser_read before you try again.",
    "focus": "Nothing was typed or pressed. The element was given the keyboard focus, and the page may have reacted to that. "
             "Use browser_read before you try again.",
    "input": "Input was already sent, so the action may have taken effect. Use browser_read to check before you try again.",
}


def _take(session: Session, ctx: ToolContext) -> Binding:
    binding = session.bindings.pop(ctx.call_id, None)
    if binding is None:
        session.current()
        raise BrowserError("Buddy no longer knows which page this was meant for. Nothing was done. Use browser_read and try again.")
    return binding


async def _finish_action(session: Session, binding: Binding, done: str, size: int, tabs_before: list[Tab]) -> str:
    """Let the page react, then say what changed. Nothing here may hide that the action was sent."""
    await asyncio.sleep(0.15)  # a new tab is announced a moment after the click
    tab = session.active
    if tab is None:
        return "\n".join([done, "The page closed its tab, and no other tab is open.", *report_lines(session)])
    quiet = await session.settle(tab)
    extra: list[str] = []
    problem = page_problem(session, tab)
    if problem or tab.page.url.startswith("chrome-error:"):
        reason = open_problem(session, tab.page.url, "") if session.problems else problem or "The next page could not be opened."
        if tab not in tabs_before and len(session.tabs) > 1:
            await quietly(tab.page.close())
            session.active = binding.tab if binding.tab in session.tabs else session.tabs[-1]
            extra.append(f"A new tab was opened and closed again: {reason}")
        else:
            await quietly(tab.page.goto("about:blank"))
            session.forget_page()
            raise Sent(f"{done} The page then tried to open an address that is not available: {reason}")
        tab = session.active
        quiet = True
    if binding.passed:
        shown = "; ".join(shorten(line, 300) for line in binding.passed[:6]) + (f"; and {len(binding.passed) - 6} more" if len(binding.passed) > 6 else "")
        extra.append(f"Before that, the page had changed as the card said: {shown}.")
    if tab not in tabs_before:
        extra.append(f"This opened a new tab ({tab.number}), which is now in front.")
    if tab is not binding.tab or tab.page.url != binding.page_url:
        text = await read_page(session, tab, size, quiet=quiet)
        binding.told = True
        return "\n".join([done, *extra]) + "\n" + text
    try:
        now = await take_look(tab)
        before = binding.last or binding.baseline
        changed = unlike(before, now)
        if changed:
            extra.append(f"The page changed: {describe_changes(before, now, changed, session.tell)} Use browser_read to see it.")
        elif not binding.passed and not session.untold:
            extra.append("The page looks the same as before.")
        session.last_look, session.parts_url, binding.told = now, tab.page.url, True  # what changes from here on is news to the model
    except Exception:
        extra.append("The page was replaced. Use browser_read to see it.")
    if not quiet:
        extra.append("The page is still loading or changing.")
    return "\n".join([done, *extra, *report_lines(session)])


_KEY_NAMES = {name.lower(): name for name in (
    "Enter", "Tab", "Escape", "Backspace", "Delete", "Space", "Home", "End", "PageUp", "PageDown", "ArrowUp", "ArrowDown",
    "ArrowLeft", "ArrowRight", *(f"F{n}" for n in range(1, 13)))}
_KEY_NAMES |= {"esc": "Escape", "up": "ArrowUp", "down": "ArrowDown", "left": "ArrowLeft", "right": "ArrowRight", "return": "Enter"}
_MODIFIERS = {"ctrl": "Control", "control": "Control", "shift": "Shift", "alt": "Alt"}


def parse_key(text: str) -> tuple[str, bool]:
    """Playwright's name for a key, and whether it puts text into a field. Raises BrowserError."""
    *held, key = [piece.strip() for piece in text.split("+")] if text != "+" else ["+"]
    modifiers = []
    for name in held:
        if name.lower() not in _MODIFIERS:
            raise BrowserError(f"{name!r} is not a key to hold. Use Ctrl, Shift or Alt.")
        modifiers.append(_MODIFIERS[name.lower()])
    name = _KEY_NAMES.get(key.lower())
    if name is None and len(key) == 1 and key.isprintable() and key != " ":
        name = key
    if name is None:
        raise BrowserError(f"{key!r} is not a known key. Use one character or: {', '.join(sorted(set(_KEY_NAMES.values())))}.")
    single = len(name) == 1
    if "Control" in modifiers and single and name.lower() not in "abiuyz":
        raise BrowserError(f"Ctrl+{name.upper()} is not available. The clipboard and the browser's own commands belong to the user.")
    if name in ("Insert",) or (name == "Delete" and "Shift" in modifiers):
        raise BrowserError("The clipboard belongs to the user.")
    writes = (single and "Control" not in modifiers) or name in ("Space", "Backspace", "Delete")
    return "+".join([*dict.fromkeys(modifiers), name]), writes


_SECRET_REFUSAL = ("This is a field for a password, a one-time code, a key or a payment card. Buddy never fills these in. "
                   "For a sign-in use browser_sign_in with the address of this page: Buddy then asks the user. "
                   "Otherwise ask the user with ask_user to take over the page and fill it in.")


class Action:
    """The parts that every tool acting on a page shares: binding, card, rule offer and refusal."""

    focused = False

    def __init__(self, tool: str, verb: str, offer: str) -> None:
        self.tool, self.verb, self.offer_text = tool, verb, offer

    def refuse(self, args: dict[str, Any], ctx: ToolContext, binding: Binding) -> str | None:
        return None

    def phrase(self, args: dict[str, Any], binding: Binding, show: Callable[[str, int], str]) -> str:
        return f"{self.verb} {name_of(binding.info, show)}"

    def lines(self, args: dict[str, Any], binding: Binding, show: Callable[[str, int], str]) -> list[str]:
        return []

    def asks_always(self, args: dict[str, Any], binding: Binding) -> bool:
        return False

    def sends_form(self, args: dict[str, Any], binding: Binding) -> bool:
        """Whether this action is expected to send the form of the element."""
        return bool((binding.info.get("form") or {}).get("submits"))

    async def act(self, session: Session, binding: Binding, args: dict[str, Any], ctx: ToolContext) -> str:
        raise NotImplementedError

    # Used by Tool

    def binding(self, args: dict[str, Any], ctx: ToolContext) -> Binding:
        return on_browser(ctx, lambda session: bind_call(session, ctx.call_id, args, self.focused), ASK_SECONDS)

    def forbid(self, args: dict[str, Any], ctx: ToolContext) -> str | None:
        async def look(session: Session) -> Binding:
            known = session.bindings.get(ctx.call_id)
            if known is None:
                return await bind_call(session, ctx.call_id, args, self.focused)
            try:
                await verify_page(session, known, args, self.focused)
            except ChangedElsewhere:
                pass  # ``run`` asks again, with the difference
            except BrowserError as error:
                session.bindings.pop(ctx.call_id, None)
                raise BrowserError(f"{error} {_AFTER['']}") from None
            return known
        try:
            binding = on_browser(ctx, look, ASK_SECONDS)
        except BrowserError as error:
            return str(error)
        for address in self._targets(args, binding):
            problem = service_of(ctx).rules.check_url(address) if address.startswith(("http:", "https:")) else None
            if problem:
                return f"This leads to {shorten(ctx.audit.redact(shown_url(address)), 300)}. {problem}"
        return self.refuse(args, ctx, binding)

    def _targets(self, args: dict[str, Any], binding: Binding) -> list[str]:
        """Where the action leads, as far as the page says."""
        form = binding.info.get("form") or {}
        found = [binding.info.get("href", "")] if self.tool in ("browser_click", "browser_download", "browser_key") else []
        if self.sends_form(args, binding):
            found.append(form["action"])
        return [address for address in found if address]

    def summary(self, args: dict[str, Any], ctx: ToolContext) -> str:
        binding = self.binding(args, ctx)
        show = lambda text, limit=0: for_card(ctx, text, limit)
        return f"{self.phrase(args, binding, show)} on {show(binding.page_url, 300)}"

    def detail(self, args: dict[str, Any], ctx: ToolContext) -> str:
        binding = self.binding(args, ctx)
        show = lambda text, limit=0: for_card(ctx, text, limit)
        info = binding.info
        news = news_lines(binding, show)
        lines = ["Since Buddy read the page, this changed:", *[f"  {line}" for line in news], ""] if news else []
        lines += [*self._may_change(binding, show), f"Page address: {show(binding.page_url)}", f"Page title: {show(binding.title, 300)}"]
        if binding.frame_url and binding.frame_url != binding.page_url:
            lines.append(f"Inside a frame from: {show(binding.frame_url)}")
        lines.append(f"Element: {name_of(info, lambda text, _limit: show(text, 2000))}")
        if "checked" in info:
            lines.append(f"It is now: {'on' if info['checked'] else 'off'}")
        if info.get("href"):
            lines.append(f"Leads to: {show(info['href'])}")
        lines += self.lines(args, binding, show)
        if self.sends_form(args, binding):
            lines += _form_lines(info["form"], show)
        return "\n".join([*lines, *self._comparison(binding, show)])

    @staticmethod
    def _may_change(binding: Binding, show: Callable[[str, int], str]) -> list[str]:
        """First on the card: what can be different when the action runs, without another question."""
        lines = may_change_lines(binding, show)
        if not lines:
            return []
        if not binding.listed:
            return [f"{len(lines)} parts of the page keep changing, too many to list here in full. If any of them changes, Buddy asks you again.", ""]
        return ["These may still change after you approve:", *lines, ""]

    def _comparison(self, binding: Binding, show: Callable[[str, int], str]) -> list[str]:
        """What Buddy checks after the approval, exactly as ``verify_page`` does it."""
        look = binding.baseline
        near = shorten(near_text(binding, show), 1500)
        lines = ["What Buddy checks before it acts:"]
        if near:
            lines.append(f"- This part must stay exactly as it is now, or Buddy does nothing: {near}")
        listed = ", and what is listed at the top" if binding.listed and (binding.live or binding.moving or binding.growing) else ""
        lines.append("- Everything else that can be read on the page and in its frames (texts, links, fields, switches, options) must be the same too, apart from "
                     f"clocks and times such as \"5 minutes ago\", which may move by the time that passed{listed}. Otherwise Buddy asks you again and shows what changed.")
        lines += [f"- {text}" for text in self.first_lines()]
        lines.append("- Pictures are not compared, and neither are the addresses of frames. Of colours and markings only those of table rows, options and list entries are.")
        if binding.has_cursor:
            lines.append("- Buddy already put the cursor into the field. Nothing was typed or pressed.")
        if look.blind:
            lines += ["- Buddy cannot read these, so they are not checked:", *[f"    {show(text, 200)}" for text in dict.fromkeys(look.blind[:20])]]
        if look.unread:
            lines += ["- Buddy could not read these frames, so they are not checked:", *[f"    {show(url, 300)}" for url in look.unread[:10]]]
        if look.cut or look.broken:
            lines.append("- The page is too long or partly unreadable, so only the part that Buddy could read is checked.")
        return lines

    def first_lines(self) -> list[str]:
        return []

    def offers(self, args: dict[str, Any], ctx: ToolContext) -> list[RuleOffer]:
        """A rule covers one site. An action that may reach into another site always asks."""
        binding = self.binding(args, ctx)
        if binding.asked_again:
            return []  # the page keeps changing, so a rule would only lead to more questions
        host_of = service_of(ctx).rules.host_of
        host = host_of(binding.page_url)
        form = binding.info.get("form")
        others = [binding.frame_url or binding.page_url]
        if form:
            others.append(form["action"])  # empty when it is not an address, and then no rule fits
        if binding.info.get("href", "").startswith(("http:", "https:")):
            others.append(binding.info["href"])
        if not host or self.asks_always(args, binding) or any(host_of(url) != host for url in others):
            return []
        return [RuleOffer(self.tool, "host", host, f"{self.offer_text} {host} (still asks when a link, form or frame belongs to another site)")]

    def run(self, args: dict[str, Any], ctx: ToolContext) -> ToolResult | AskAgain:
        async def work(session: Session) -> str | AskAgain:
            binding = _take(session, ctx)
            session.acting = True
            try:
                await verify_page(session, binding, args, self.focused)
                refusal = self.refuse(args, ctx, binding)
                if refusal:
                    raise BrowserError(refusal)
                session.take_notices()
                session.problems = []
                return await self.act(session, binding, args, ctx)
            except Sent:
                raise
            except BrowserError as error:
                # The cursor in a field is the one thing that may have been sent: leaving another field makes a form check it.
                if isinstance(error, ChangedElsewhere) and (not binding.stage or (binding.stage == "focus" and error.only_form)):
                    try:
                        binding.has_cursor, binding.stage = binding.has_cursor or bool(binding.stage), ""
                        return await ask_again(session, ctx.call_id, binding, ctx)
                    except BrowserError as problem:
                        raise BrowserError(f"{problem} {_AFTER['']}") from None
                raise BrowserError(f"{error} {_AFTER[binding.stage]}") from None
            except Exception as error:
                if session.lost:
                    raise
                raise BrowserError(f"{explain(error, session.redact)} {_AFTER[binding.stage]}") from None
            finally:
                session.touched = not binding.told and (session.touched or bool(binding.stage))
                session.acting = False
                session.accept_dialog = None
        async def told(session: Session) -> str | AskAgain:
            try:
                return await work(session)
            except BrowserError as error:
                news, session.untold = session.untold, []
                if not news:
                    raise
                raise BrowserError(f"{error} After you last saw the page, this had changed as well: {'; '.join(news)}.") from None

        try:
            result = on_browser(ctx, told, self.seconds())
            return result if isinstance(result, AskAgain) else ToolResult(result)
        except BrowserError as error:
            return ToolResult(str(error), is_error=True)

    def seconds(self) -> float:
        return 60.0


def _form_lines(form: dict[str, Any], show: Callable[[str, int], str]) -> list[str]:
    action = show(form["action"], 0) or f"\"{show(form['raw'], 300)}\", which is not a valid address"
    lines = [f"Form is sent to: {action} ({form['method'].upper()})"]
    button = form.get("button")
    if button:
        lines.append(f"With the button: \"{show(button['label'], 300) or '(no label)'}\"" + (" (disabled)" if button["disabled"] else ""))
        if button["name"]:
            lines.append(f"  {show(button['name'], 100)} = {show(button['value'], 300)}")
    lines += [f"  {'hidden: ' if item['hidden'] else ''}{show(item['label'], 100)}: {show(item['value'], 500) or '(empty)'}" for item in form["fields"][:60]]
    if form["count"] > 60:
        lines.append(f"  {form['count'] - 60} more fields are not shown.")
    return lines


async def _place_of_click(binding: Binding) -> tuple[float, float]:
    """A point of the element that nothing covers, on the whole page. Waits until the element stands still."""
    last: tuple[float, float] | None = None
    end = time.monotonic() + 3
    while True:
        found = await ask_page(binding.frame, op="point", token=binding.token, id=binding.node)
        if found.get("gone"):
            raise BrowserError("The element is gone.")
        if "x" in found:
            now = (found["x"], found["y"])
            if last is not None and abs(now[0] - last[0]) < 1 and abs(now[1] - last[1]) < 1:
                box = await (await handle_of(binding)).bounding_box()
                if box is not None:
                    return now[0] + box["x"] - found["left"], now[1] + box["y"] - found["top"]
            last = now
        elif time.monotonic() > end:
            if found.get("hidden"):
                raise BrowserError("The element is not visible.")
            raise _Covered(found.get("over", ""), found.get("text", ""))
        if time.monotonic() > end + 2:
            raise BrowserError("The element keeps moving.")
        await asyncio.sleep(0.1)


class _Covered(BrowserError):
    def __init__(self, kind: str, text: str) -> None:
        super().__init__(f"Something covers the element ({plain(kind, 40)}). Close it or scroll.")
        self.text = text


async def _lands_on(binding: Binding, x: float, y: float) -> bool:
    """Whether a click at this point of the page reaches the element, through every frame around it."""
    frame, handle = binding.frame, await handle_of(binding)
    first = True
    while handle is not None:
        place, box = await ask_page(handle, op="box"), await handle.bounding_box()
        if box is None or place.get("gone"):
            return False
        found = await ask_page(handle, op="lands", x=x - box["x"] + place["left"], y=y - box["y"] + place["top"])
        if not found.get("ok") or (first and not found.get("hover")):
            return False
        first = False
        if frame.parent_frame is None:
            return True
        frame, handle = frame.parent_frame, await frame.frame_element()
    return False


async def press_mouse(session: Session, binding: Binding, args: dict[str, Any], count: int = 1) -> None:
    """Move the pointer over the element, compare the page once more, and only then press the button once."""
    x, y = await _place_of_click(binding)
    mouse = binding.tab.page.mouse
    binding.stage = "pointer"
    await mouse.move(x, y)
    await asyncio.sleep(HOVER_SECONDS)
    await verify_page(session, binding, args)
    if not await _lands_on(binding, x, y):
        raise BrowserError("Something covers the element, or it moved away from the pointer.")
    binding.stage = "input"
    for turn in range(1, count + 1):
        await mouse.down(click_count=turn)
        await mouse.up(click_count=turn)


async def _give_focus(session: Session, binding: Binding) -> None:
    """Give the element the keyboard focus, and make sure that it really has it."""
    if await has_focus(binding):
        return
    handle = await handle_of(binding)
    if handle is None:
        raise BrowserError("The element is gone.")
    binding.stage = "focus"
    await handle.focus()
    await asyncio.sleep(0.05)
    if not await has_focus(binding):
        raise BrowserError("The page did not let the element keep the keyboard focus.")


class Click(Action):
    def first_lines(self) -> list[str]:
        return ["Buddy first moves the mouse pointer over the element, and compares the page once more right before the one click. If the page changed under "
                "the pointer, Buddy does not click."]



    def phrase(self, args: dict[str, Any], binding: Binding, show: Callable[[str, int], str]) -> str:
        verb = "Double-click" if args.get("double") else "Click"
        dialog = f" and accept \"{show(args['accept_dialog'], 200)}\"" if args.get("accept_dialog") else ""
        return f"{verb} {name_of(binding.info, show)}{dialog}"

    def lines(self, args: dict[str, Any], binding: Binding, show: Callable[[str, int], str]) -> list[str]:
        if not args.get("accept_dialog"):
            return []
        answer = f" and answer \"{args['dialog_answer']}\"" if args.get("dialog_answer") else ""
        return [f"If the page then asks exactly \"{show(args['accept_dialog'], 0)}\", Buddy will accept{answer}."]

    def asks_always(self, args: dict[str, Any], binding: Binding) -> bool:
        return bool(args.get("accept_dialog"))

    def refuse(self, args: dict[str, Any], ctx: ToolContext, binding: Binding) -> str | None:
        if binding.info.get("disabled"):
            return "The element is disabled, so it cannot be clicked."
        if binding.info.get("kind") == "file":
            return "Buddy cannot upload files to a page."
        if binding.info.get("area"):
            return "This is one area of a picture, and Buddy cannot click a part of a picture. Use browser_key with Enter on this element instead."
        return typed_refusal(args.get("dialog_answer") or "", ctx)

    async def act(self, session: Session, binding: Binding, args: dict[str, Any], ctx: ToolContext) -> str:
        before = list(session.tabs)
        session.accept_dialog = args.get("accept_dialog") or None
        session.dialog_answer = args.get("dialog_answer") or ""
        await press_mouse(session, binding, args, 2 if args.get("double") else 1)
        return await _finish_action(session, binding, f"Clicked {name_of(binding.info, session.tell)}.", room_for(ctx), before)


def typed_refusal(text: str, ctx: ToolContext) -> str | None:
    if looks_like_card(text):
        return "The text contains a payment card number. Buddy never types these."
    if any(len(key) >= 8 and key in text for key in ctx.config.known_keys()):
        return "The text contains Buddy's API key. It never leaves this PC through a page."
    return None


_FIELD_KINDS = {"text field", "text area", "editable text", "textbox", "searchbox", "combobox", "spinbutton", "range", "color"}

# Fields whose value is set as a whole, and how it must be written.
_FORMATS = {
    "date": (r"\d{4}-\d{2}-\d{2}", "a date as YYYY-MM-DD, such as 2026-12-31"),
    "time": (r"\d{2}:\d{2}(:\d{2})?", "a time as HH:MM, such as 16:30"),
    "datetime-local": (r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?", "a date and time as YYYY-MM-DDTHH:MM"),
    "month": (r"\d{4}-\d{2}", "a month as YYYY-MM"),
    "week": (r"\d{4}-W\d{2}", "a week as YYYY-Www, such as 2026-W53"),
    "color": (r"#[0-9a-fA-F]{6}", "a colour as #rrggbb"),
    "range": (r"-?\d+(\.\d+)?", "a number, such as 1.5"),
    "number": (r"-?\d+(\.\d+)?([eE][+-]?\d+)?", "a number with a point and no spaces, such as 1.5"),
}


class Type(Action):
    def phrase(self, args: dict[str, Any], binding: Binding, show: Callable[[str, int], str]) -> str:
        how = "Add" if args.get("append") else "Type"
        enter = " and press Enter" if args.get("submit") else ""
        text = args["text"]  # exactly what will be typed; the loop makes hidden characters visible
        shown = text if len(text) <= 80 else f"{text[:80]}… ({len(text)} characters)"
        return f"{how} \"{shown}\" into {name_of(binding.info, show)}{enter}"

    def lines(self, args: dict[str, Any], binding: Binding, show: Callable[[str, int], str]) -> list[str]:
        lines = [f"Text now in the field: {show(binding.info.get('value') or '', 1000) or '(empty)'}",
                 f"Text to {'add' if args.get('append') else 'enter instead'}:", args["text"] or "(nothing, the field is cleared)"]
        return lines + (["Then press Enter, which may send the form."] if args.get("submit") else [])

    def first_lines(self) -> list[str]:
        return ["Buddy then puts the cursor into the field. Many pages open a list at that moment, so after that only the part named above is compared "
                "again. If Enter is to be pressed, the rest of the page is compared again as well."]

    def sends_form(self, args: dict[str, Any], binding: Binding) -> bool:
        return bool(args.get("submit") and binding.info.get("form"))

    def refuse(self, args: dict[str, Any], ctx: ToolContext, binding: Binding) -> str | None:
        info = binding.info
        if info.get("secret"):
            return _SECRET_REFUSAL
        if info.get("disabled") or info.get("readonly"):
            return "The field cannot be changed: it is disabled or read-only."
        if info["kind"] not in _FIELD_KINDS and not info["kind"].endswith(" field"):
            return f"Text cannot be typed into this element ({info['kind']})."
        text = self._whole(args, info)
        pattern, wanted = _FORMATS.get(info.get("type", ""), ("", ""))
        if wanted and text and not re.fullmatch(pattern, text):
            return f"This field takes {wanted}."
        return typed_refusal(text, ctx) or typed_refusal(args["text"], ctx)

    @staticmethod
    def _whole(args: dict[str, Any], info: dict[str, Any]) -> str:
        return ((info.get("value") or "") if args.get("append") else "") + args["text"]

    async def act(self, session: Session, binding: Binding, args: dict[str, Any], ctx: ToolContext) -> str:
        before, info = list(session.tabs), binding.info
        await _give_focus(session, binding)
        if binding.stage:
            await verify_page(session, binding, args, far=bool(args.get("submit")))
        adds_at_end = bool(args.get("append")) and info["kind"] == "editable text"
        text = args["text"] if adds_at_end else self._whole(args, info)
        earlier, binding.stage = binding.stage or "focus", "input"
        if info.get("type") in _FORMATS and info["type"] != "number":
            await (await handle_of(binding)).fill(text)  # sets the value of this element, whatever has the focus
        else:
            answer = await ask_page(binding.frame, op="insert", token=binding.token, id=binding.node, value=text, end=adds_at_end)
            if answer.get("moved") or answer.get("gone"):
                binding.stage = earlier
                raise BrowserError("The page moved the keyboard focus to another element.")
        await asyncio.sleep(0.05)
        now = await describe_element(binding)
        done = f"Typed into {name_of(info, session.tell)}."
        if now is not None and not adds_at_end and re.sub(r"\s+", "", now.get("value") or "") != re.sub(r"\s+", "", clean(text)):
            done += f' The page changed the entry. It is now "{session.tell(now.get("value") or "", 1000)}".'
        if args.get("submit"):
            problem = await self._enter_problem(binding, now)
            if problem:
                raise Sent(f"{done} {problem} Enter was not pressed. Use browser_read before you go on.")
            await binding.tab.page.keyboard.press("Enter")
            done += " Pressed Enter."
        return await _finish_action(session, binding, done, room_for(ctx), before)

    @staticmethod
    async def _enter_problem(binding: Binding, now: dict[str, Any] | None) -> str | None:
        """Enter sends the form, so everything about the form except the typed text must be as approved."""
        if now is None or now["secret"] or binding.tab.page.url != binding.page_url or not await has_focus(binding):
            return "The page then changed or moved the focus."

        def rest(info: dict[str, Any]) -> Any:
            form = info.get("form")
            return form and {**form, "fields": [item for item in form["fields"] if not item["own"]]}

        return None if rest(now) == rest(binding.info) else "The page then changed the form."


class Select(Action):
    def phrase(self, args: dict[str, Any], binding: Binding, show: Callable[[str, int], str]) -> str:
        return f"Choose {', '.join(show(option, 80) for option in args['options'])} in {name_of(binding.info, show)}"

    def lines(self, args: dict[str, Any], binding: Binding, show: Callable[[str, int], str]) -> list[str]:
        return [f"Chosen now: {show(binding.info.get('value') or '', 1000) or '(nothing)'}",
                f"To choose: {', '.join(show(option, 0) for option in args['options'])}"]

    def refuse(self, args: dict[str, Any], ctx: ToolContext, binding: Binding) -> str | None:
        info = binding.info
        if info["kind"] != "select":
            return "This is not a select box. Click it to open it, read the page, and click an option."
        if info.get("secret"):
            return _SECRET_REFUSAL
        if info.get("disabled"):
            return "The select box is disabled."
        if len(args["options"]) != 1 and not info.get("multiple"):
            return "Only one option can be chosen here."
        known = self._known(info, ctx.audit.redact)
        missing = [option for option in args["options"] if option_key(option) not in known]
        if missing:
            shown = ", ".join(shorten(ctx.audit.redact(option), 100) for option in info["options"][:60])
            return f"There is no option {shorten(ctx.audit.redact(clean(missing[0])), 100)!r}. Options: {shown}."
        return None

    @staticmethod
    def _known(info: dict[str, Any], redact: Callable[[str], str]) -> dict[str, int]:
        """Options by what the model saw of them. One that holds a key cannot be chosen, or guesses would be confirmed."""
        found: dict[str, int] = {}
        for index, option in enumerate(info["options"]):
            if redact(option) == option:
                found.setdefault(option_key(option), index)
        return found

    async def act(self, session: Session, binding: Binding, args: dict[str, Any], ctx: ToolContext) -> str:
        before = list(session.tabs)
        known = self._known(binding.info, session.redact)
        handle = await handle_of(binding)
        binding.stage = "input"
        await handle.select_option(index=[known[option_key(option)] for option in args["options"]])
        return await _finish_action(session, binding, f"Chose {', '.join(args['options'])}.", room_for(ctx), before)


def option_key(text: str) -> str:
    return shorten(clean(text), 100)


# After these keys another element may rightly have the focus.
_MOVES_FOCUS = {"Tab", "ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Home", "End", "PageUp", "PageDown"}


class Key(Action):
    focused = True

    def first_lines(self) -> list[str]:
        return ["Buddy gives the element the keyboard focus and then compares the page once more. A change at that point stops the key."]

    def phrase(self, args: dict[str, Any], binding: Binding, show: Callable[[str, int], str]) -> str:
        times = f" {args['times']} times" if args.get("times", 1) > 1 else ""
        return f"Press {show(args['key'], 40)}{times} in {name_of(binding.info, show)}"

    def sends_form(self, args: dict[str, Any], binding: Binding) -> bool:
        form = binding.info.get("form")
        if not form:
            return False
        key = args["key"].split("+")[-1].strip().lower()
        return key in ("enter", "return") or (key == "space" and form["submits"])

    def refuse(self, args: dict[str, Any], ctx: ToolContext, binding: Binding) -> str | None:
        try:
            _key, writes = parse_key(args["key"])
        except BrowserError as error:
            return str(error)
        if args.get("element") is not None and not binding.info.get("focusable"):
            return "This element cannot take the keyboard focus, so the key would go somewhere else. Use browser_click."
        return _SECRET_REFUSAL if writes and binding.info.get("secret") else None

    async def act(self, session: Session, binding: Binding, args: dict[str, Any], ctx: ToolContext) -> str:
        before = list(session.tabs)
        key, writes = parse_key(args["key"])
        if args.get("element") is not None:
            await _give_focus(session, binding)
            if binding.stage:
                await verify_page(session, binding, args)
        page, pressed = binding.tab.page, 0
        for _turn in range(args.get("times", 1)):
            if session.active is not binding.tab or page.is_closed() or page.url != binding.page_url:
                break
            frame, token, node = await focused_place(binding.tab)
            if (frame, token, node) != (binding.frame, binding.token, binding.node):
                if not pressed:
                    raise BrowserError("Another element has the keyboard focus now.")
                focus = await describe_element(Element(0, binding.tab, frame, token, node, {})) if node else {}
                if key.split("+")[-1] not in _MOVES_FOCUS or focus is None or (writes and focus.get("secret")):
                    break
            binding.stage = "input"
            await page.keyboard.press(key)
            pressed += 1
        return await _finish_action(session, binding, f"Pressed {args['key']}" + (f" {pressed} times." if pressed != 1 else "."),
                                    room_for(ctx), before)
