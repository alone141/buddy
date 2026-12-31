"""Comparing a page with what the user approved.

One principle: nothing passes silently. Buddy acts only when everything that can be read on the page, texts and
states, is the same as when it asked, or is covered by a line on the card. There are three covered cases:

1. A clock, or a time such as "5 minutes ago", moved by the time that passed.
2. A live part changed at least twice before the question. It stands on the card with its value, and may take
   other digits, or a text that stands on the card. The rows of a table that keeps changing its order count as such.
3. A list of at least three entries that got new ones before the question gets another one at its end, and that has
   no number, address or amount.

Any other change beside the element stops the action. Elsewhere it makes Buddy ask again, with the difference.
"""

from __future__ import annotations

import asyncio
import json
import random
import re
from typing import Any, Callable, Sequence

from ...types import AskAgain, ToolContext
from .clocks import clock_moved, TIME_TEXT, trend_of
from .errors import BrowserError
from .engine import Binding, Element, quietly, Session, Tab
from .look import ask_page, COMPARED, handle_of, is_inside, Look, take_look, with_privacy, words_of_part
from .private import fold
from .reading import page_problem
from .text import clean, for_card, shorten

WATCH_STEPS = (0.19, 0.42, 0.67)  # uneven times between looks at a page, so that a steady flicker cannot hide between them
WATCH_LONGEST = 12.0  # when the page changes by itself, Buddy watches this long to learn what keeps changing
WATCH_QUIET = 4.5  # and stops earlier when nothing changed for this long
MAX_LISTED, MAX_LISTED_CHARS = 30, 3000
MAX_CHANGES_ASKED, MAX_NEWS_CHARS = 40, 5000

# A button with such a word means a place, not a thing. Rows must not move under it.
_NAMES_A_PLACE = re.compile(
    r"\b(?:first|top|next|previous|prev|last|latest|newest|oldest|selected|marked|highlighted|current|above|below|bottom|topmost"
    r"|ilk|birinci|en ust|ust|ustteki|sonraki|siradaki|onceki|son|sonuncu|en yeni|en eski|secili|secilen|isaretli|gecerli|yukaridaki|asagidaki|alttaki)\b")
_NUMBER_OR_ADDRESS = re.compile(r"\d|@|https?:|www\.|[$€£¥₺]|\b(?:tl|usd|eur|gbp)\b|\w\.(?:com|net|org|example)\b", re.IGNORECASE)


# --- Changes, and how they are told ------------------------------------------


def unlike(before: Look, after: Look) -> list[str]:
    """Places that differ, in the order of the page. The addresses of frames are not compared, their content is."""
    return [key for key in dict.fromkeys([*before.parts, *after.parts]) if before.parts.get(key) != after.parts.get(key) and not key.endswith("|")]


def _other_digits(text: str | None) -> str | None:
    """The text with every number replaced, so that 999 and 1,000 are alike. A sign stays."""
    return None if text is None else re.sub(r"\d(?:[\d.,\u00a0' ]*\d)?", "#", text)


def _beyond_words(text: str) -> str:
    """What is compared but does not show in the words of a part: the class and colour of an entry, the options of a
    select box, a second label, the address of anything but a link."""
    if text.startswith('{"mark"'):
        return text
    if not text.startswith('["'):
        return ""
    info = dict(zip(COMPARED, json.loads(text)))
    return json.dumps([info.get("kind"), info.get("also"), info.get("options"), None if info.get("kind") == "link" else info.get("href")], ensure_ascii=False)


def _loosely(text: str | None) -> tuple[str | None, str]:
    """A compared text with other digits counting as the same, but only the digits that a reader can see."""
    return (None, "") if text is None else (_other_digits(words_of_part(text)), _beyond_words(text))


_STATE_NAMES = {"checked": "switched on", "disabled": "disabled", "readonly": "read-only", "selected": "selected", "expanded": "open", "pressed": "pressed"}


def _yes(value: Any) -> str:
    return "yes" if value else "no"


def _element_change(before: str, after: str, show: Callable[[str], str]) -> str:
    """What differs in an element, every property in words."""
    was, now = (dict(zip(COMPARED, json.loads(text))) for text in (before, after))
    name = show(str(now.get("label") or was.get("label") or now.get("kind")))
    found = []
    for key in COMPARED:
        if was.get(key) == now.get(key):
            continue
        if key in _STATE_NAMES:
            found.append(f"{_STATE_NAMES[key]} was {_yes(was.get(key))} and is now {_yes(now.get(key))}")
        elif key == "options":
            old, new = was.get(key) or [], now.get(key) or []
            added, gone = [item for item in new if item not in old], [item for item in old if item not in new]
            found.append("its options changed" + "".join(f", {word}: " + ", ".join(f'"{show(item)}"' for item in items[:20])
                                                        for word, items in (("new", added), ("gone", gone)) if items))
        else:
            word = {"label": "text", "also": "label", "href": "address", "kind": "kind"}.get(key, key)
            found.append(f'{word} was "{show(str(was.get(key) or ""))}" and is now "{show(str(now.get(key) or ""))}"')
    return f'"{name}": ' + ", ".join(found)


def _marking_change(before: str, after: str, show: Callable[[str], str]) -> str:
    was, now = json.loads(before), json.loads(after)
    found = [f'{word} was "{show(was[key]) or "none"}" and is now "{show(now[key]) or "none"}"'
             for key, word in (("mark", "class"), ("states", "state"), ("colour", "colour")) if was[key] != now[key]]
    return ", ".join(found)


def _around(line: str, part: str, width: int = 100) -> str:
    """At most ``width`` characters of a line on both sides of a part."""
    at = max(0, line.find(part))
    start, end = max(0, at - width), at + len(part) + width
    return ("…" if start else "") + line[start:end].strip() + ("…" if end < len(line) else "")


def _change_line(before: Look, after: Look, key: str, show: Callable[[str, int], str]) -> str:
    """One change on one line. There is always a line: what has no words is named by its property."""
    quote = lambda text: show(text, 0).replace('"', "'")
    was, now = before.parts.get(key), after.parts.get(key)
    look = after if now is not None else before
    if (now or was or "").startswith('{"mark"'):
        row = quote(_entry_text(look, key.removesuffix(":m")))
        if was is None or now is None:
            return f'the row or entry "{row}" is {"new" if was is None else "gone"}'
        return f'the marking of "{row}" changed: {_marking_change(was, now, quote)}'
    if was is not None and now is not None and was.startswith('["') and now.startswith('["'):
        return _element_change(was, now, quote)
    said = {name: quote(item.words(key)).strip() for name, item in (("was", before), ("now", after)) if key in item.parts}
    told = said.get("now", said.get("was", ""))
    around = show(look.around(key), 0)
    context = f" (in: {_around(around, told)})" if told and clean(around) != clean(told) else ""
    if was is None or now is None:
        element = look.element_at(key)
        return f'{"new" if was is None else "gone"}: ' + (f'"{told}"' if told else f"a {element['kind'] if element else 'part'} without text") + context
    return f'"{said["was"]}" became "{said["now"]}"{context}'


def _entry_text(look: Look, place: str) -> str:
    """The text of a row or an entry."""
    if any(place in group.entries for group in look.groups.values() if group.table):
        return look.row_text(place)
    return clean(" ".join(look.words(key) for key in look.order if is_inside(key, [place])))


def _change_lines(before: Look, after: Look, keys: Sequence[str], show: Callable[[str, int], str]) -> list[str]:
    def said_already(key: str) -> bool:  # a new row is told by its text, not by its marking as well
        place = key.removesuffix(":m")
        return key != place and (key in before.parts) != (key in after.parts) and any(other != key and is_inside(other, [place]) for other in keys)

    return list(dict.fromkeys(_change_line(before, after, key, show) for key in keys if not said_already(key)))


def describe_changes(before: Look, after: Look, keys: Sequence[str], show: Callable[[str, int], str]) -> str:
    lines = _change_lines(before, after, keys, show)
    return "; ".join(shorten(line, 400) for line in lines[:4]) + (f"; and {len(lines) - 4} more" if len(lines) > 4 else "") + "."


# --- What an approval is about -----------------------------------------------


async def bind_call(session: Session, call_id: str, args: dict[str, Any], focused: bool = False) -> Binding:
    """Record what this call acts on, and the state of the page, the first time it is asked about."""
    known = session.bindings.get(call_id)
    if known is not None:
        return known
    tab = session.current()
    problem = page_problem(session, tab)
    if problem:
        raise BrowserError(problem)
    binding = Binding(args, tab, tab.page.url, clean(await tab.page.title()))
    if args.get("element") is not None:
        element = session.element(args["element"])
        binding.frame, binding.token, binding.node = element.frame, element.token, element.node
        gone = f"Element {args['element']} is no longer on the page. Use browser_read again."
        handle = await quietly(handle_of(binding))
        if handle is None:
            raise BrowserError(gone)
        # Scrolling can load more of the page, so it happens before the user is asked and not after.
        await quietly(bring_into_view(binding))
        info = await describe_element(binding)
        if info is None:
            raise BrowserError(gone)
        if any(info.get(name) != element.info.get(name) for name in ("kind", "label", "href", "secret")):
            raise BrowserError(f"Element {args['element']} changed since the page was read. Use browser_read again.")
        binding.info = info
    elif focused:
        binding.frame, binding.token, binding.node = await focused_place(tab)
        binding.info = (await describe_element(binding) or {}) if binding.node else {}
    binding.frame_url = binding.frame.url if binding.frame is not None else ""
    first = [await take_look(tab)]
    if session.touched:  # an action failed half-way, and nobody knows what the page showed after it
        raise BrowserError("Input was sent to the page since it was last read. Use browser_read first.")
    if session.last_look is not None:
        if session.parts_url != tab.page.url:
            raise BrowserError("The page moved to another address since it was read. Use browser_read again.")
        binding.read = session.last_look
        first.insert(0, session.last_look)
    await _watch_page(session, binding, first)
    _find_news(session, binding)
    if len(session.bindings) > 50:
        session.bindings.pop(next(iter(session.bindings)))
    session.bindings[call_id] = binding
    return binding


async def bring_into_view(place: Element | Binding) -> None:
    """Scroll the element into view, and every frame around it. Does nothing when it is visible already."""
    frame, handle = place.frame, await handle_of(place)
    while handle is not None:
        await ask_page(handle, op="show")
        if frame.parent_frame is None:
            return
        frame, handle = frame.parent_frame, await frame.frame_element()


async def _watch_page(session: Session, binding: Binding, looks: list[Look], restless: bool = False) -> None:
    """Look several times without any input, and learn what changes by itself. ``looks`` holds those taken before.

    A page that rests is asked about at once. One that changes is watched longer, so that a banner has shown all
    its texts and a table has moved, and the card can name them. ``restless`` means that the page
    changed a moment ago, so a short rest proves nothing.
    """
    tab, begun = binding.tab, looks[-1].at
    for seconds in WATCH_STEPS:
        await asyncio.sleep(seconds * random.uniform(0.85, 1.15))
        looks.append(await take_look(tab))
    while looks[-1].at - begun < WATCH_LONGEST and not _settled(looks, restless):
        await asyncio.sleep(random.uniform(0.3, 0.6))
        looks.append(await take_look(tab))
    binding.baseline = looks[-1]
    await _find_near(binding)
    for before, after in zip(looks, looks[1:]):
        near = [key for key in unlike(before, after) if is_inside(key, binding.near) and not _clock(before, after, key, _history_trend(looks, key))]
        if near:
            raise BrowserError("What stands beside the element changed since the page was read, or keeps changing: "
                               f"{describe_changes(before, after, near, session.tell)} Use browser_read again.")
    _learn(binding, looks)


def _find_news(session: Session, binding: Binding) -> None:
    """What changed since the model last saw the page, unless the card covers it as something that keeps changing.

    It goes to the top of the card and, with the next answer, to the model. A change must never become the new
    normal without a word.
    """
    if binding.read is None:
        return
    near, elsewhere, _clocks = _difference_from(binding.read, binding)
    binding.news = [key for key in near + elsewhere if not _stands_on_card(binding, binding.read, key)]
    lines = _change_lines(binding.read, binding.baseline, binding.news, session.tell)
    if len(lines) > MAX_CHANGES_ASKED or sum(map(len, lines)) > MAX_NEWS_CHARS:
        raise BrowserError(f"Much of the page changed since it was read, too much to show to the user ({len(lines)} changes). Use browser_read again.")
    session.untold = lines


def _stands_on_card(binding: Binding, before: Look, key: str) -> bool:
    """Whether the list of what keeps changing shows this place with its present value."""
    return binding.listed and (key in binding.live or is_inside(key, binding.moving) or _came_with_its_text(binding, before, binding.baseline, key))


def news_lines(binding: Binding, show: Callable[[str, int], str]) -> list[str]:
    """The first lines of the card: what is not as the model saw it."""
    return _change_lines(binding.read, binding.baseline, binding.news, show) if binding.read is not None and binding.news else []


def _history_trend(looks: Sequence[Look], key: str) -> int:
    return trend_of([(look.at, look.words(key) if key in look.parts else None) for look in looks])


def _clock(before: Look, after: Look, key: str, trend: int) -> bool:
    """The first covered case."""
    if key not in before.parts or key not in after.parts or not before.is_text(key) or not after.is_text(key):
        return False
    return clock_moved(before.words(key), after.words(key), after.at - before.at, trend)


def _settled(looks: Sequence[Look], restless: bool = False) -> bool:
    """Whether watching longer would hardly teach more."""
    events: list[float] = []  # when something changed, clocks aside
    fresh = looks[0].at  # when a text appeared for the last time that was not there before
    times: dict[str, int] = {}
    said: dict[str, set[str | None]] = {}
    for before, after in zip(looks, looks[1:]):
        keys = [key for key in unlike(before, after) if not TIME_TEXT.search(before.words(key) or after.words(key))]
        for key in keys:
            times[key] = times.get(key, 0) + 1
            known = said.setdefault(key, {_loosely(before.parts.get(key))})
            if _loosely(after.parts.get(key)) not in known:
                known.add(_loosely(after.parts.get(key)))
                fresh = after.at
        if keys:
            events.append(after.at)
    now = looks[-1].at
    if not events:
        return not restless or now - looks[0].at > WATCH_QUIET
    if now - events[-1] > WATCH_QUIET:
        return True
    longest = max([second - first for first, second in zip([looks[0].at, *events], events)])
    return min(times.values()) >= 2 and now - fresh > max(1.0, 1.25 * longest)


def _learn(binding: Binding, looks: Sequence[Look]) -> None:
    """Find the live parts, the tables that keep changing their order, and the lists that grow."""
    base = binding.baseline = looks[-1]
    times: dict[str, int] = {}
    for before, after in zip(looks, looks[1:]):
        for key in unlike(before, after):
            binding.trends[key] = binding.trends.get(key, 0) or _history_trend(looks, key)
            if not is_inside(key, binding.near) and not _clock(before, after, key, binding.trends[key]):
                times[key] = times.get(key, 0) + 1
    live = {key for key, count in times.items() if count >= 2}
    names_a_place = _NAMES_A_PLACE.search(fold(f"{binding.info.get('label', '')} {binding.info.get('also', '')}")) is not None
    unsteady = []  # tables whose rows moved: a cell of one row must not take the text of another by itself
    for place, group in base.groups.items():
        moves = sum(_rows_moved(before, after, place) for before, after in zip(looks, looks[1:])) if group.table and len(group.entries) > 1 else 0
        if moves:
            unsteady.append(place)
        if moves >= 2 and not names_a_place and place not in binding.moving and not is_inside(place, binding.near):
            binding.moving.append(place)
    for place, group in base.groups.items():
        first = looks[0].groups.get(place)
        if not group.table and place not in binding.growing and len(group.entries) >= 3 and first is not None \
                and len(group.entries) > len(first.entries) and not is_inside(place, binding.near):
            binding.growing.append(place)
    for key in live:
        texts = {look.parts.get(key) for look in looks}
        shown = [text for text in texts if text is not None]
        if key.endswith(":m"):
            binding.markings.setdefault(key, set()).update(shown)
            continue  # a class or a colour has no words, so the card could not show what it may become
        if len({_beyond_words(text) for text in shown}) != 1 or not all(words_of_part(text).strip() for text in shown):
            continue  # something changes that the card would not show
        if not is_inside(key, unsteady) or len({_loosely(text) for text in texts}) == 1:
            binding.live.setdefault(key, set()).update(texts)
    lines = may_change_lines(binding, lambda text, _limit: clean(text))
    binding.listed = len(lines) <= MAX_LISTED and sum(map(len, lines)) <= MAX_LISTED_CHARS


# --- Tables ------------------------------------------------------------------


def _column_of(look: Look, key: str) -> str | None:
    """Which cell of its row a part belongs to, the same for every row."""
    row = look.row_of(key)
    return None if row is None else key[len(row):]


def _live_columns(binding: Binding, place: str) -> set[str]:
    """Columns of a table in which only numbers keep changing."""
    found = set()
    for key, texts in binding.live.items():
        if is_inside(key, [place]) and len({_loosely(text) for text in texts}) == 1:
            column = _column_of(binding.baseline, key)
            if column is not None:
                found.add(column)
    return found


def _rows(look: Look, place: str, loose: set[str] | None = None) -> list[tuple[Any, ...]]:
    """The rows of a table, each as one thing with all its cells. In ``loose`` columns every number is alike."""
    rows = []
    for cells in look.rows_of(place):
        row = []
        for column, text in cells:
            if text.startswith('{"mark"'):
                text = json.dumps({**json.loads(text), "colour": ""})  # stripes stay in place when rows move
            row.append((column, json.dumps(_loosely(text)) if loose is None or column in loose else text))
        rows.append(tuple(row))
    return rows


def _rows_moved(before: Look, after: Look, place: str) -> bool:
    """Whether the same rows stand in another order. Numbers may differ here, this only looks for the habit."""
    was, now = _rows(before, place), _rows(after, place)
    return was != now and sorted(was) == sorted(now)


def _moved_as_wholes(binding: Binding, now: Look, place: str) -> bool:
    """Whether a table still has the rows of the card, each unbroken, apart from the numbers of live columns."""
    loose = _live_columns(binding, place)
    return sorted(_rows(binding.baseline, place, loose)) == sorted(_rows(now, place, loose)) and _colours(binding.baseline, place) == _colours(now, place)


def _colours(look: Look, place: str) -> list[str]:
    return [json.loads(text)["colour"] for cells in look.rows_of(place) for _column, text in cells if text.startswith('{"mark"')]


# --- What stands beside the element ------------------------------------------


async def _find_near(binding: Binding) -> None:
    look = binding.baseline
    if not binding.node:
        return
    view = next((view for view in look.frames if view.frame is binding.frame), None)
    if view is None:
        raise BrowserError("The frame of this element is no longer on the page. Use browser_read again.")
    zone = await ask_page(binding.frame, op="zone", token=binding.token, id=binding.node)
    if zone.get("gone"):
        raise BrowserError("The element is no longer on the page. Use browser_read again.")
    binding.own = [f"{view.place}|{place}" for place in zone["own"]]
    binding.near = binding.own + [f"{view.place}|{place}" for place in zone["boxes"]]
    binding.near += _context(look, binding.own, zone["alone"])


def _context(look: Look, own: Sequence[str], alone: bool) -> list[str]:
    """The nearest heading and the nearest text before the element, and the text after it when it stands alone.

    Near is what looks near on the screen. A table or list that does not contain the element is not its context,
    but the title of a table is. Other buttons and lone links say nothing about the element.
    """
    here = look.box_of(f"{own[0]}:e")
    order = {key: number for number, key in enumerate(look.order)}
    place = order.get(f"{own[0]}:e", 0)
    frame = own[0].rpartition("|")[0]

    def speaks(key: str) -> bool:
        info = look.element_at(key)
        if is_inside(key, own) or not look.words(key).strip() or (info is not None and info["kind"] in ("link", "button")):
            return False
        boxes = [box for box in look.lists if is_inside(key, [box]) and not is_inside(own[0], [box])]
        return not boxes or is_inside(key, look.titles)

    keys = [key for key in look.order if speaks(key)]
    same = [key for key in keys if key.rpartition("|")[0] == frame]
    if here is None or not same:  # nothing in this frame: the text around the frame, in the order of the code
        before = max((key for key in keys if order[key] < place), key=order.__getitem__, default=None)
        after = min((key for key in keys if order[key] > place), key=order.__getitem__, default=None)
        heading = max((key for key in keys if order[key] < place and is_inside(key, look.heads)), key=order.__getitem__, default=None)
    else:
        before = _nearest(look, here, same, True)
        after = _nearest(look, here, same, False)
        heading = _nearest(look, here, [key for key in same if is_inside(key, look.heads)], True)
    found: list[str] = []
    for key in (heading, before, after if alone else None):
        if key is None:
            continue
        block = look.block_of(key)
        # A text that stands directly in a box around the element is taken alone, not with that whole box.
        found.append(block if block is not None and not is_inside(own[0], [block]) else key)
    return found


def _nearest(look: Look, here: Sequence[int], keys: Sequence[str], before: bool) -> str | None:
    """The closest part before or after a box, as people read: first on the same line, then above or below."""
    best: tuple[tuple[float, ...], str] | None = None
    for key in keys:
        box = look.box_of(key)
        if box is None:
            continue
        overlap = min(here[3], box[3]) - max(here[1], box[1])
        aside = max(0, box[0] - here[2], here[0] - box[2])
        if overlap * 2 > min(here[3] - here[1], box[3] - box[1]):
            gap = here[0] - box[2] if before else box[0] - here[2]
            rank = (0.0, float(gap)) if gap >= -2 else None
        else:
            gap = here[1] - box[3] if before else box[1] - here[3]
            rank = (1.0, float(max(gap, 0)), float(aside)) if (gap >= 0 or (box[1] < here[1] if before else box[1] > here[1])) else None
        if rank is not None and (best is None or rank < best[0]):
            best = (rank, key)
    return best[1] if best else None


def near_text(binding: Binding, show: Callable[[str, int], str]) -> str:
    """The near part for the card, in the order of the screen."""
    look = binding.baseline
    other = lambda key: (look.element_at(key) or {}).get("kind") in ("link", "button") and not is_inside(key, binding.own)  # says nothing about the element
    keys = [key for key in look.order if is_inside(key, binding.near) and look.words(key).strip() and not other(key)]
    lines: list[list[tuple[list[int], str]]] = []
    for key in sorted(keys, key=lambda key: (look.box_of(key) or [0, 0, 0, 0])[1]):
        box = look.box_of(key) or [0, 0, 0, 0]
        line = next((line for line in lines[-3:] if (min(line[0][0][3], box[3]) - max(line[0][0][1], box[1])) * 2 > min(line[0][0][3] - line[0][0][1], box[3] - box[1])), None)
        lines.append([(box, key)]) if line is None else line.append((box, key))
    texts = [show(look.words(key), 300).strip() for line in lines for _box, key in sorted(line, key=lambda item: item[0][0])]
    return " / ".join(dict.fromkeys(texts))


# --- The top of the card -----------------------------------------------------


def may_change_lines(binding: Binding, show: Callable[[str, int], str]) -> list[str]:
    """Everything that may be different when Buddy acts, with what it says now. Clocks aside."""
    look = binding.baseline
    live = [key for key in binding.live if not is_inside(key, binding.moving)]
    lines: list[str] = []
    if live:
        order = {key: number for number, key in enumerate(look.order)}
        lines.append("- These keep changing, and may show another value when Buddy clicks: other digits, or a text that stands here:")
        shown = {look.parts.get(key) for key in live}
        for key in sorted(live, key=lambda key: order.get(key, len(order))):
            text = look.parts.get(key)
            now = show(look.words(key), 0).strip() if text is not None else ""
            around = show(look.around(key), 0) if text is not None else ""
            line = now or "(nothing at the moment)"
            if now and clean(around) != clean(now):
                line += f" (in: {_around(around, now)})"
            others = [item for item in binding.live[key] if item is not None and (text is None or item not in shown) and _loosely(item) != _loosely(text)]
            lines.append(f"  {line}" + (" (or: " + ", ".join(f'"{show(words_of_part(item), 0).strip()}"' for item in sorted(others)) + ")" if others else ""))
    for place in binding.moving:
        loose = _live_columns(binding, place)
        lines.append("- The rows of this table keep changing places, and may stand in another order when Buddy clicks."
                     + (" Numbers with ~ keep changing too." if loose else "") + " Now:")
        sign = lambda key: "~" if _column_of(look, key) in loose else ""
        lines += [f"  {show(look.row_text(row, sign), 0)}" for row in look.groups[place].entries]
    for place in binding.growing:
        last = _entry_text(look, look.groups[place].entries[-1])
        lines.append(f"- New entries may be added at the end of the list that now ends with \"{show(last, 200)}\", if they hold no number, address or amount.")
    return lines


# --- The comparison ----------------------------------------------------------


def _new_entry(binding: Binding, now: Look, key: str) -> bool:
    """The third covered case."""
    for place in binding.growing:
        was, group = binding.baseline.groups.get(place), now.groups.get(place)
        if was is None or group is None or group.entries[:len(was.entries)] != was.entries:
            continue
        entry = next((entry for entry in group.entries[len(was.entries):] if is_inside(key, [entry])), None)
        if entry is not None:
            text = _entry_text(now, entry)
            return bool(text) and not _NUMBER_OR_ADDRESS.search(text) and not any(now.element_at(part) for part in now.parts if is_inside(part, [entry]))
    return False


def _came_with_its_text(binding: Binding, before: Look, after: Look, key: str) -> bool:
    """Whether a marking only came or went together with its entry, whose text is live. It must be the only marking
    that this entry ever had: the marking itself is never live."""
    was, now = before.parts.get(key), after.parts.get(key)
    if not key.endswith(":m") or (was is None) == (now is None):
        return False
    return binding.markings.get(key) == {was if now is None else now} and any(is_inside(other, [key.removesuffix(":m")]) for other in binding.live)


def _covered(binding: Binding, now: Look, key: str) -> bool:
    if _clock(binding.baseline, now, key, binding.trends.get(key, 0)):
        return True
    if not binding.listed or is_inside(key, binding.near):
        return False
    if key in binding.live and not is_inside(key, binding.moving):
        text, known = now.parts.get(key), binding.live[key]
        if text in known or _loosely(text) in {_loosely(item) for item in known}:
            return True
    if _came_with_its_text(binding, binding.baseline, now, key):
        return True
    return any(is_inside(key, [place]) and _moved_as_wholes(binding, now, place) for place in binding.moving) or _new_entry(binding, now, key)


def _difference(binding: Binding, now: Look) -> tuple[list[str], list[str], list[str]]:
    """What changed: beside the element, elsewhere, and covered by the card."""
    near, far, covered = [], [], []
    for key in unlike(binding.baseline, now):
        (covered if _covered(binding, now, key) else near if is_inside(key, binding.near) else far).append(key)
    return near, far, covered


def _news_in_the_form(binding: Binding, now: Look, near: Sequence[str]) -> bool:
    """Whether all that is new beside the element is text without a number, away from the element itself: a form
    that says "Looks good" beside a field that was filled in before."""
    parent = binding.own[0].rpartition(".")[0]
    return bool(binding.info.get("form")) and all(
        key not in binding.baseline.parts and now.is_text(key) and not re.search(r"\d", now.words(key)) and not is_inside(key, [parent])
        for key in near)


async def describe_element(place: Element | Binding) -> dict[str, Any] | None:
    try:
        info = await ask_page(place.frame, op="describe", token=place.token, id=place.node)
    except Exception:
        return None
    return None if info.get("gone") else with_privacy(info)


async def focused_place(tab: Tab) -> tuple[Any, str, int]:
    """The frame, reader and node that would receive a key. Node 0 stands for the page itself."""
    frame = tab.page.main_frame
    while True:
        found = await ask_page(frame, op="focus")
        if not found["frame"]:
            return frame, found["token"], found["id"]
        holder = await handle_of(Element(0, tab, frame, found["token"], found["id"], {}))
        inner = await holder.content_frame() if holder is not None else None
        if inner is None:
            return frame, found["token"], found["id"]
        frame = inner


async def has_focus(binding: Binding) -> bool:
    return await focused_place(binding.tab) == (binding.frame, binding.token, binding.node)


class ChangedElsewhere(BrowserError):
    """Something changed that the card does not cover, but not beside the element. Buddy asks again.

    ``only_form`` means that the form of the element has news beside another field, and nothing else changed.
    """

    only_form = False


async def verify_page(session: Session, binding: Binding, args: dict[str, Any], focused: bool = False, far: bool = True) -> None:
    """Fail unless the page and the element are what the approval was about. The caller says what was done so far.

    ``far`` compares the rest of the page as well.
    """
    tab = binding.tab
    if binding.args != args:
        raise BrowserError("The arguments are not the ones that were approved.")
    if session.active is not tab or tab not in session.tabs:
        raise BrowserError("Another tab is in front now.")
    if tab.crashed:
        raise BrowserError("The page crashed.")
    if tab.page.url != binding.page_url or (binding.frame is not None and binding.frame.url != binding.frame_url):
        raise BrowserError("The page moved to another address since this was proposed.")
    for attempt in range(2):
        try:
            if focused and args.get("element") is None and not await has_focus(binding):
                raise BrowserError("Another element has the keyboard focus now.")
            now = await take_look(tab)
            info = await describe_element(binding) if binding.node else {}
        except BrowserError as error:
            if "replaced" not in str(error):
                raise
            raise BrowserError("The page was replaced since this was proposed.") from None
        except Exception:
            raise BrowserError("The page was replaced since this was proposed.") from None
        if info is None:
            raise BrowserError("The page was replaced since this was proposed, or the element is gone.")
        near, elsewhere, covered = _difference(binding, now)
        if attempt == 0 and (near or elsewhere):
            await asyncio.sleep(0.35)  # it may be in the middle of a change, such as a frame that loads. The second look decides.
            continue
        break
    binding.last = now
    binding.passed = _change_lines(binding.baseline, now, covered, session.tell)
    if info != binding.info:
        raise BrowserError(f"The element or its form changed since this was proposed: {_describe_element_change(binding.info, info, session.tell)}")
    elsewhere = elsewhere if far else []
    if near and not _news_in_the_form(binding, now, near):
        raise BrowserError(f"The page changed beside the element since this was proposed: {describe_changes(binding.baseline, now, near, session.tell)}")
    if near or elsewhere:
        change = ChangedElsewhere(f"The page changed since this was proposed: {describe_changes(binding.baseline, now, near + elsewhere, session.tell)}")
        change.only_form = not elsewhere
        raise change


async def ask_again(session: Session, call_id: str, binding: Binding, ctx: ToolContext) -> AskAgain:
    """Bind the call to the page as it is now, and tell the user what is different.

    The page is watched anew. What led to this question counts for nothing: one change makes no habit.
    """
    before, binding.asked_again = binding.baseline, True
    await _watch_page(session, binding, [await take_look(binding.tab)], restless=True)
    info = await describe_element(binding) if binding.node else {}
    if info is None or info != binding.info:
        raise BrowserError("The element or its form changed since this was proposed.")
    near, elsewhere, _covered_keys = _difference_from(before, binding)
    if near and not _news_in_the_form_since(before, binding, near):
        raise BrowserError(f"The page changed beside the element since this was proposed: {describe_changes(before, binding.baseline, near, session.tell)}")
    lines = _change_lines(before, binding.baseline, near + elsewhere, lambda text, limit: for_card(ctx, text, limit))
    if len(lines) > MAX_CHANGES_ASKED:
        raise BrowserError("Much of the page changed since this was proposed.")
    _find_news(session, binding)
    session.bindings[call_id] = binding
    return AskAgain("\n".join(lines) or "The page changed and changed back.")


def _difference_from(before: Look, binding: Binding) -> tuple[list[str], list[str], list[str]]:
    """Every difference between an earlier look and the new state, clocks aside."""
    near, far, clocks = [], [], []
    for key in unlike(before, binding.baseline):
        (clocks if _clock(before, binding.baseline, key, binding.trends.get(key, 0)) else near if is_inside(key, binding.near) else far).append(key)
    return near, far, clocks


def _news_in_the_form_since(before: Look, binding: Binding, near: Sequence[str]) -> bool:
    now, binding.baseline = binding.baseline, before
    try:
        return _news_in_the_form(binding, now, near)
    finally:
        binding.baseline = now


def _describe_element_change(before: dict[str, Any], after: dict[str, Any], show: Callable[[str, int], str]) -> str:
    """What differs in the element or its form, hidden fields included. The rest of the page is compared by its text."""
    def facts(info: dict[str, Any]) -> list[tuple[str, str]]:
        form = info.get("form") or {}
        button = form.get("button") or {}
        found = [(name, str(info.get(name))) for name in COMPARED]
        found += [("form address", f"{form.get('action')} ({form.get('method')})"),
                  ("form button", f"{button.get('label')} {button.get('name')}={button.get('value')}")]
        return found + [(f"field {item['label']}", item["value"]) for item in form.get("fields", [])]

    was, now = facts(before), facts(after)
    if [name for name, _value in was] != [name for name, _value in now]:
        return "the form has other fields now."
    changes = [f'{show(name, 80)} was "{show(old, 120)}" and is now "{show(new, 120)}".' for (name, old), (_same, new) in zip(was, now) if old != new]
    return " ".join(changes[:3]) or "a detail that is not shown."
