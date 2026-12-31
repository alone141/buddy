"""What a page shows at one moment, in all its frames."""

from __future__ import annotations

import asyncio
import base64
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from .errors import BrowserError
from .private import card_field, one_time_code, only_named_code, private_field
from .engine import Binding, Element, quietly, Tab
from .text import clean, plain


async def ask_page(target: Any, **request: Any) -> Any:
    """Put a question to the reader in a frame, or about an element handle."""
    body = base64.b64encode(json.dumps(request).encode()).decode()
    holder = await target.query_selector(f"buddy={body}")
    if holder is None:
        raise BrowserError("The page was replaced.")
    try:
        answer = json.loads(await holder.text_content() or "{}")
    finally:
        await quietly(holder.dispose())
    if isinstance(answer, dict) and "error" in answer:
        raise BrowserError("The page could not be read.")
    return answer


async def handle_of(place: Element | Binding) -> Any:
    """Playwright's handle of an element, for scrolling, focus and the like."""
    if not place.node:
        return None
    body = base64.b64encode(json.dumps({"op": "nodes", "token": place.token, "ids": [place.node]}).encode()).decode()
    return await place.frame.query_selector(f"buddy={body}")


def with_privacy(info: dict[str, Any]) -> dict[str, Any]:
    """Decide which fields are private, and forget what they hold."""
    hints = info.pop("hints", None) or {}
    info["secret"], info["auto"] = private_field(hints), str(hints.get("auto") or "").lower()
    info["bare code"] = only_named_code(hints)
    info["code"], info["card"], info["names"] = one_time_code(hints), card_field(hints), [str(text) for text in hints.get("texts") or ()]
    if info["secret"] and info.get("value"):
        info["value"] = "(filled in)"
    if info.get("form"):
        for item in info["form"]["fields"]:
            if private_field(item.pop("hints", None) or {}) and item["value"]:
                item["value"] = "(filled in)"
    return info


@dataclass
class FrameLook:
    """What one frame shows at one moment."""

    frame: Any
    place: str
    url: str
    token: str = ""
    segments: list[Any] = field(default_factory=list)
    elements: list[dict[str, Any]] = field(default_factory=list)
    parts: list[list[Any]] = field(default_factory=list)
    blocks: list[list[Any]] = field(default_factory=list)
    frames_at: list[int] = field(default_factory=list)  # before which part each inner frame stands
    inner: dict[int, "FrameLook | None"] = field(default_factory=dict)  # None: could not be read

    def words(self, index: int) -> str:
        value = self.parts[index][1]
        return value if isinstance(value, str) else f" {element_words(self.elements[value])} " if isinstance(value, int) else ""

    def around(self, index: int) -> str:
        """The line or box that a part stands in."""
        block = self.blocks[self.parts[index][2]]
        return self._join(block[1], block[2]) if block[2] - block[1] <= 60 else self._join(max(block[1], index - 20), min(block[2], index + 20))

    def _join(self, first: int, end: int) -> str:
        text, block = "", -1
        for index in range(first, end):
            if self.parts[index][2] != block and text:
                text += " "
            block = self.parts[index][2]
            text += self.words(index)
        return text


@dataclass
class Group:
    """A real list or a table body, with the places of its entries or rows."""

    place: str
    table: bool
    entries: list[str]


def is_inside(key: str, zones: Sequence[str]) -> bool:
    """Whether a place lies in one of the zones, or is one."""
    return any(key == zone or key.startswith((f"{zone}.", f"{zone}:", f"{zone}|")) for zone in zones)


@dataclass
class Look:
    """Everything a tab shows at one moment, in all its frames."""

    at: float
    frames: list[FrameLook]
    cut: bool = False
    broken: bool = False
    unread: list[str] = field(default_factory=list)  # addresses of frames that did not answer
    parts: dict[str, str] = field(default_factory=dict)  # place -> text, for comparing
    order: list[str] = field(default_factory=list)  # the places in reading order, through all frames
    lists: list[str] = field(default_factory=list)
    titles: list[str] = field(default_factory=list)  # of tables
    heads: list[str] = field(default_factory=list)  # headings
    groups: dict[str, Group] = field(default_factory=dict)  # real lists and tables
    blind: list[str] = field(default_factory=list)  # what shows something that Buddy cannot read
    _index: dict[str, tuple[FrameLook, int]] = field(default_factory=dict)
    _rows: dict[str, list[list[tuple[str, str]]]] = field(default_factory=dict)

    def around(self, key: str) -> str:
        """The line or box that a part stands in. For a cell that is its row."""
        row = self.row_of(key)
        if row is not None:
            return self.row_text(row)
        found = self._index.get(key)
        return found[0].around(found[1]) if found else self.words(key)

    def row_of(self, key: str) -> str | None:
        """The table row of a part."""
        for group in self.groups.values():
            if group.table and key.startswith(f"{group.place}."):
                return next((row for row in group.entries if is_inside(key, [row])), None)
        return None

    def rows_of(self, place: str) -> list[list[tuple[str, str]]]:
        """The rows of a table, each with its parts: the place in the row, and the compared text."""
        if place not in self._rows:
            group = self.groups.get(place)
            rows: dict[str, list[tuple[str, str]]] = {row: [] for row in group.entries} if group else {}
            for key, text in self.parts.items():
                if key.startswith(f"{place}."):
                    row = f"{place}." + re.split(r"[.:|]", key[len(place) + 1:], maxsplit=1)[0]
                    if row in rows:
                        rows[row].append((key[len(row):], text))
            self._rows[place] = list(rows.values())
        return self._rows[place]

    def row_text(self, row: str, sign: Callable[[str], str] = lambda _key: "") -> str:
        """A row as people read it: cells side by side. ``sign`` can add something to a part."""
        cells: dict[str, str] = {}
        for key in self.order:
            if is_inside(key, [row]) and self.words(key).strip():
                cell = re.split(r"[.:|]", key[len(row) + 1:])[0]
                text = f"{self.words(key).strip()}{sign(key)}"
                cells[cell] = f"{cells[cell]} {text}" if cell in cells else text
        return " | ".join(cells.values())

    def box_of(self, key: str) -> list[int] | None:
        """Where a part stands on the screen, in its frame: left, top, right, bottom."""
        found = self._index.get(key)
        return None if found is None else found[0].parts[found[1]][3]

    def element_at(self, key: str) -> dict[str, Any] | None:
        found = self._index.get(key)
        value = None if found is None else found[0].parts[found[1]][1]
        return found[0].elements[value] if found is not None and isinstance(value, int) else None

    def is_text(self, key: str) -> bool:
        found = self._index.get(key)
        return found is not None and isinstance(found[0].parts[found[1]][1], str)

    def words(self, key: str) -> str:
        """What a place says, in words."""
        text = self.parts.get(key)
        return "" if text is None else text if self.is_text(key) or key.endswith("|") else words_of_part(text)

    def block_of(self, key: str) -> str | None:
        """The place of the line or box that a part stands in."""
        found = self._index.get(key)
        return None if found is None else f"{found[0].place}|{found[0].blocks[found[0].parts[found[1]][2]][4]}"


def element_words(info: dict[str, Any]) -> str:
    value = f" = {info['value']}" if info.get("value") else ""
    state = "" if info.get("checked") is None else " (on)" if info["checked"] else " (off)"
    for name, yes, no in (("pressed", "pressed", "not pressed"), ("selected", "selected", "not selected"), ("expanded", "open", "closed")):
        if info.get(name) is not None:
            state += f" ({yes if info[name] else no})"
    state += "".join(f" ({word})" for name, word in (("disabled", "disabled"), ("readonly", "read-only")) if info.get(name))
    return f"{info['label']}{value}{state}"


def words_of_part(text: str) -> str:
    """The words of a compared text. An element is compared as a list of its properties, a marking has no words."""
    if text.startswith('{"mark"'):
        return ""
    if not text.startswith('["'):
        return text
    try:
        info = dict(zip(COMPARED, json.loads(text)))
        link = f" -> {info['href']}" if info.get("kind") == "link" and info.get("href") else ""
        return f"{element_words(info)}{link}"
    except (ValueError, TypeError, KeyError):
        return text


COMPARED = ("kind", "label", "also", "href", "value", "checked", "options", "disabled", "readonly", "selected", "expanded", "pressed")


async def take_look(tab: Tab) -> Look:
    look = Look(time.monotonic(), [])
    await _look_at_frame(look, tab.page.main_frame, "", 0)
    return look


async def _look_at_frame(look: Look, frame: Any, place: str, depth: int) -> FrameLook:
    data = await ask_page(frame, op="read")
    view = FrameLook(frame, place, frame.url, data["token"], data["segs"], [with_privacy(info) for info in data["metas"]], data["parts"], data["blocks"],
                     [item["at"] for item in data["frames"]])
    look.frames.append(view)
    look.cut, look.broken = look.cut or data["cut"], look.broken or data["broken"] > 0
    look.parts[f"{place}|"] = f"(frame {frame.url})"
    compared = lambda info: json.dumps([info.get(name) for name in COMPARED], ensure_ascii=False)
    for index, (where, value, _block, _box) in enumerate(view.parts):
        key = f"{place}|{where}"
        look.parts[key] = clean(value) if isinstance(value, str) else compared(view.elements[value]) if isinstance(value, int) \
            else json.dumps({name: clean(value[name]) for name in ("mark", "colour", "states")}, ensure_ascii=False)
        look._index[key] = (view, index)
    for name in ("lists", "titles", "heads"):
        getattr(look, name).extend(f"{place}|{where}" for where in data[name])
    for where, kind, entries in data["groups"]:
        look.groups[f"{place}|{where}"] = Group(f"{place}|{where}", kind == "table", [f"{place}|{entry}" for entry in entries])
    look.blind += [f"{blind_name(tag)}, {width} by {height}" for tag, _where, width, height in data["blind"]]
    places = [f"{place}|{part[0]}" for part in view.parts]
    done = 0
    for index, item in enumerate(data["frames"]):
        look.order += places[done:item["at"]]
        done = item["at"]
        here = f"{place}|{item['place']}"
        holder = await handle_of(Element(0, None, frame, view.token, item["id"], {}))
        child = await holder.content_frame() if holder is not None else None
        view.inner[index] = None
        if child is None or depth >= 4 or len(look.frames) >= 40:
            look.unread.append(child.url if child is not None else "a frame without an address")
            continue
        try:
            view.inner[index] = await asyncio.wait_for(_look_at_frame(look, child, here, depth + 1), 5)
        except Exception:
            look.unread.append(child.url)
    look.order += places[done:]
    return view


def blind_name(tag: str) -> str:
    return {"canvas": "a drawing (canvas)", "object": "an embedded object", "embed": "an embedded object"}.get(tag, f"a page element ({plain(tag, 60)})")
