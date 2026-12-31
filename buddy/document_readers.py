"""Turns documents from strangers into plain text. Runs only in the child process that ``documents.py`` starts.

Nothing here writes a file, opens an address, follows a link inside a document, or runs a macro or formula.
Archive members are read by name and never unpacked, so their names cannot lead anywhere. XML is read as a
stream, and a document type definition, which entity bombs need, is refused. The limits on time and memory
come from outside: the parent ends this process when they are reached.

Two kinds of text come out. Marks are Buddy's own: a line that starts with "---", "[hidden: ...]", "[picture]". The
document's own text can never look like one: where it would, a backslash stands before it.
"""

from __future__ import annotations

import base64
import csv
import functools
import hashlib
import io
import json
import logging
import posixpath
import re
import sys
import zipfile
import zlib
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from html.parser import HTMLParser
from typing import Any
from xml.parsers import expat

MAX_TEXT = 3_000_000  # characters of text from one document
MAX_UNPACKED = 300_000_000  # bytes from all members of an archive together
MAX_MEMBERS = 20_000
MAX_PAGES = 5_000
CHUNK = 50_000


class DocumentError(Exception):
    """The document cannot be read. The message is safe to show."""


class _Full(Exception):
    """MAX_TEXT is reached. Holds the text that was not yet sent, if any."""


_MARK_START = re.compile(r"(?m)^([^\S\n]*)(?=---|\[[^\n]*\][^\S\n]*$|#{1,6} |\| )")
_MARK_INSIDE = re.compile(r"\[(?=(?:hidden: |picture\]))")
_HIDDEN_NOTE = "Some text in this document is hidden from a normal reader. It is marked like this: [hidden: ...]"


def plain(text: str) -> str:
    """The document's own text, made different from every mark of Buddy."""
    return _MARK_INSIDE.sub(r"\\[", _MARK_START.sub(r"\1\\", text))


def _marked_hidden(ready: str) -> str:
    """Text that is ready, in Buddy's mark. A bracket in it gets an odd number of backslashes, so it cannot end the mark."""
    return f"[hidden: {re.sub(r'(\\*)\]', r'\1\1\\]', ready)}]"


def quoted(text: str) -> str:
    """Text on one line in quotes, so that it can hold nothing that looks like a part of the line around it."""
    return json.dumps(text, ensure_ascii=False)


class Output:
    """Sends the text to the parent in pieces that end at a line, so that it always has what came so far."""

    def __init__(self, send: Callable[[dict[str, Any]], None]) -> None:
        self._send = send
        self._lines: list[str] = []
        self._waiting = 0
        self.total = 0
        self.kind = "document"
        self.notes: list[str] = []
        self.without_text = 0  # pages of a PDF
        self._blank = True

    def line(self, text: str = "") -> None:
        """Text that is ready: marks stand as they are, and the document's own text went through ``plain``."""
        for part in _storable(text).replace("\r\n", "\n").replace("\r", "\n").split("\n"):
            blank = not part.strip()
            if blank and self._blank:
                continue  # one empty line says as much as a thousand
            self._blank = blank
            room = MAX_TEXT - self.total
            if len(part) > room:
                self._add(part[:room])
                raise _Full
            self._add(part)

    def _add(self, part: str) -> None:
        self._lines.append(part)
        self._waiting += len(part) + 1
        self.total += len(part) + 1
        if self._waiting >= CHUNK:
            self.flush()

    def flush(self) -> None:
        if self._lines:
            self._send({"text": "\n".join(self._lines) + "\n"})
            self._lines, self._waiting = [], 0

    def note(self, text: str) -> None:
        if text not in self.notes:
            self.notes.append(text)

    def hidden(self, text: str) -> str:
        """Mark text that a normal reader does not see. Keeps the blanks around it outside."""
        if not text.strip():
            return text
        self.note(_HIDDEN_NOTE)
        start, end = len(text) - len(text.lstrip()), len(text.rstrip())
        return f"{text[:start]}{_marked_hidden(plain(text[start:end]))}{text[end:]}"


def _storable(text: str) -> str:
    """Join halves of characters where both are there, and take out control characters."""
    if any("\ud800" <= char <= "\udfff" for char in text):
        text = text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    return _CONTROLS.sub(" ", text)


_CONTROLS = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


# --- XML and archives --------------------------------------------------------


Event = tuple[str, str, dict[str, str]]  # "start" name attributes | "end" name | "text" text


def xml_events(stream: Any) -> Iterator[Event]:
    """The elements of an XML stream by local name. Attributes of the relationship namespace are named ``r:x``."""
    parser = expat.ParserCreate(namespace_separator=" ")
    parser.buffer_text = True
    queue: list[Event] = []

    def refuse(*_: object) -> None:
        raise DocumentError("The document contains a document type definition. Ordinary documents do not, and it can "
                            "be used to do harm, so it is not read.")

    def start(name: str, attributes: dict[str, str]) -> None:
        plain = {}
        for key, value in attributes.items():
            space, _, local = key.rpartition(" ")
            plain[("r:" if space.endswith("/relationships") else "") + local] = value
        queue.append(("start", name.rpartition(" ")[2], plain))

    parser.StartDoctypeDeclHandler = refuse
    parser.EntityDeclHandler = refuse
    parser.StartElementHandler = start
    parser.EndElementHandler = lambda name: queue.append(("end", name.rpartition(" ")[2], {}))
    parser.CharacterDataHandler = lambda text: queue.append(("text", text, {}))
    try:
        while data := stream.read(65_536):
            parser.Parse(data, False)
            yield from queue
            queue.clear()
        parser.Parse(b"", True)
        yield from queue
    except expat.ExpatError:
        raise DocumentError("The document is damaged: a part of it is not valid XML.") from None


class Package:
    """An Office file: a zip archive whose members are only ever read by name."""

    def __init__(self, data: bytes) -> None:
        try:
            self._zip = zipfile.ZipFile(io.BytesIO(data))
            members = self._zip.infolist()
        except (zipfile.BadZipFile, ValueError, OSError, EOFError):
            raise DocumentError("The document is damaged: it is not a complete archive.") from None
        if len(members) > MAX_MEMBERS:
            raise DocumentError(f"The document consists of more than {MAX_MEMBERS:,} parts, so it is not read.")
        self._members = {}
        for member in members:
            self._members.setdefault(member.filename.replace("\\", "/").lstrip("/").lower(), member)
        self._left = MAX_UNPACKED

    def __contains__(self, name: str) -> bool:
        return name.lower() in self._members

    def names(self, start: str) -> list[str]:
        return sorted(name for name in self._members if name.startswith(start))

    def open(self, name: str) -> Any:
        member = self._members.get(name.lower())
        if member is None:
            raise DocumentError(f"The document is damaged: the part {name[:100]!r} is missing.")
        if member.flag_bits & 1:
            raise DocumentError("The document is protected with a password, so it cannot be read.")
        try:
            return _Member(self, self._zip.open(member))
        except (zipfile.BadZipFile, NotImplementedError, RuntimeError, ValueError, OSError):
            raise DocumentError("The document is damaged: a part of it cannot be unpacked.") from None

    def take(self, count: int) -> None:
        self._left -= count
        if self._left < 0:
            raise DocumentError(f"The document unpacks to more than {MAX_UNPACKED // 1_000_000} MB. That is far more than "
                                "an ordinary document, so it is not read.")

    def events(self, name: str) -> Iterator[Event]:
        with self.open(name) as stream:
            yield from xml_events(stream)

    def relations(self, part: str) -> dict[str, tuple[str, str, bool]]:
        """Id to (kind, target, external) for the links that a part declares."""
        folder, name = posixpath.split(part)
        found: dict[str, tuple[str, str, bool]] = {}
        path = f"{folder}/_rels/{name}.rels".lstrip("/")
        if path not in self:
            return found
        for event, tag, values in self.events(path):
            if event == "start" and tag == "Relationship":
                target, external = values.get("Target", ""), values.get("TargetMode") == "External"
                if not external:
                    target = target.lstrip("/") if target.startswith("/") else posixpath.normpath(
                        posixpath.join(folder, target))
                found[values.get("Id", "")] = (values.get("Type", "").rpartition("/")[2], target, external)
        return found


class _Member:
    def __init__(self, package: Package, stream: Any) -> None:
        self._package, self._stream = package, stream

    def __enter__(self) -> _Member:
        return self

    def __exit__(self, *_: object) -> None:
        self._stream.close()

    def read(self, count: int) -> bytes:
        try:
            data = self._stream.read(count)
        except (zipfile.BadZipFile, ValueError, OSError, EOFError, RuntimeError):
            raise DocumentError("The document is damaged: a part of it cannot be unpacked.") from None
        except MemoryError:
            raise
        except Exception as exc:  # zlib.error and the like have no common name
            raise DocumentError(f"The document is damaged ({type(exc).__name__}).") from None
        self._package.take(len(data))
        return data


def read_office(data: bytes, out: Output) -> None:
    package = Package(data)
    if any("vbaproject" in name for name in package.names("")):
        out.note("The document contains macros. They were not run.")
    for name, kind, read in (("word/document.xml", "Word document", _read_word),
                             ("xl/workbook.xml", "Excel workbook", _read_workbook),
                             ("ppt/presentation.xml", "PowerPoint presentation", _read_slides)):
        if name in package:
            out.kind = kind
            return read(package, out)
    if "xl/workbook.bin" in package:
        raise DocumentError("This is an XLSB workbook, which Buddy cannot read. Save it as XLSX.")
    raise DocumentError("This is an archive, but not a Word, Excel or PowerPoint document.")


# --- Word --------------------------------------------------------------------


def _is_on(values: dict[str, str]) -> bool:
    return values.get("val", "1") not in ("0", "false", "off")


# Colours are six hexadecimal digits. Several with "/" are all there, as in a gradient. "clear" is no colour at all, and
# "some" is one that Buddy does not know, such as that of a theme or a picture. Text on that counts as seen.
_WHITE = "FFFFFF"
_NAMES = {"white": _WHITE, "black": "000000", "red": "FF0000", "green": "008000", "blue": "0000FF", "yellow": "FFFF00", "cyan": "00FFFF",
          "aqua": "00FFFF", "magenta": "FF00FF", "fuchsia": "FF00FF", "lime": "00FF00", "navy": "000080", "teal": "008080", "maroon": "800000",
          "purple": "800080", "olive": "808000", "gray": "808080", "grey": "808080", "silver": "C0C0C0", "orange": "FFA500", "snow": "FFFAFA",
          "ivory": "FFFFF0", "ghostwhite": "F8F8FF", "floralwhite": "FFFAF0", "whitesmoke": "F5F5F5", "mintcream": "F5FFFA", "azure": "F0FFFF",
          "aliceblue": "F0F8FF", "honeydew": "F0FFF0", "seashell": "FFF5EE", "window": _WHITE, "windowtext": "000000",
          # the names of Word's highlighter, where they differ
          "darkblue": "000080", "darkcyan": "008080", "darkgreen": "008000", "darkmagenta": "800080", "darkred": "800000", "darkyellow": "808000",
          "darkgray": "808080", "lightgray": "C0C0C0"}


def _color(text: str) -> str:
    """A colour as Office writes it, with or without the part for transparency in front."""
    return text[-6:].upper() if re.fullmatch(r"(?:[0-9A-Fa-f]{2})?[0-9A-Fa-f]{6}", text) else "some"


def _parts(color: str) -> tuple[int, ...]:
    return tuple(int(color[at:at + 2], 16) for at in (0, 2, 4))


def _brightness(color: str) -> float:
    """As the rules for readable web pages count it, from 0 to 1."""
    red, green, blue = (part / 3294.6 if part <= 10 else ((part / 255 + 0.055) / 1.055) ** 2.4 for part in _parts(color))
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


@functools.lru_cache(maxsize=1000)
def _unseen(text: str | None, ground: str) -> bool:
    """Whether text of this colour cannot be told from its ground, all of it."""
    if text is None or text in ("some", "auto"):
        return False
    for part in ground.split("/"):
        if part == "some" or max(abs(one - other) for one, other in zip(_parts(text), _parts(part))) > 0x20:
            return False
        low, high = sorted((_brightness(text), _brightness(part)))
        if (high + 0.05) / (low + 0.05) >= 1.2:
            return False
    return True


def _shade(values: dict[str, str]) -> str:
    """The colour that a w:shd paints, "some" or "clear"."""
    fill, theme, pattern = values.get("fill", "auto"), values.get("themeFill", ""), values.get("val", "clear")
    over = values.get("color", "auto")
    over = "000000" if over == "auto" else _color(over)
    if theme in ("background1", "light1") and not values.get("themeFillShade") and not values.get("themeFillTint"):
        ground = _WHITE
    elif fill == "auto":
        ground = "some" if theme else "clear"
    else:
        ground = _color(fill)
    if pattern == "solid":
        return over
    if pattern in ("clear", "nil"):
        return ground
    share = re.fullmatch(r"pct(\d{1,2})", pattern)
    if share is None or "some" in (over, ground):
        return "some"
    part = int(share[1]) / 100  # so much of the ground is covered with points
    return "".join(f"{round(below + (above - below) * part):02X}" for above, below in zip(_parts(over), _parts(_WHITE if ground == "clear" else ground)))


class _Look:
    """What makes text invisible in Word. None means: as in the style."""

    def __init__(self) -> None:
        self.vanish: bool | None = None
        self.color: str | None = None
        self.tiny: bool | None = None
        self.behind: str | None = None  # the colour behind the letters
        self.ground: str | None = None  # and that of the whole paragraph
        self.cells: str | None = None  # "some" for a style of tables that colours cells; which ones is not followed

    def take(self, tag: str, values: dict[str, str]) -> None:
        if tag == "vanish":
            self.vanish = _is_on(values)
        elif tag == "color":
            theme = values.get("themeColor", "")
            if theme in ("background1", "light1") and not values.get("themeShade") and not values.get("themeTint"):
                self.color = _WHITE
            else:
                self.color = "auto" if values.get("val", "auto") == "auto" else _color(values["val"])
        elif tag == "sz":
            number = _number(values.get("val", ""))
            self.tiny = number is not None and number <= 4  # half points
        elif tag in ("shd", "highlight"):
            name = values.get("val", "none")
            shade = _shade(values) if tag == "shd" else "clear" if name == "none" else _NAMES.get(name.lower(), "some")
            if shade != "clear" or self.behind is None:
                self.behind = shade

    def over(self, *lower: _Look | None) -> _Look:
        """This look, completed by the styles below it."""
        merged = _Look()
        for name in ("vanish", "color", "tiny", "behind", "ground", "cells"):
            for look in (self, *lower):
                if look is not None and getattr(look, name) is not None:
                    setattr(merged, name, getattr(look, name))
                    break
        return merged

    def hides(self, grounds: Iterable[str]) -> bool:
        """``grounds`` are those below the paragraph, the nearest first: of cells and boxes, and of the page."""
        under = next(shade for shade in (self.behind, self.ground, *grounds, _WHITE) if shade not in (None, "clear"))
        return bool(self.vanish or self.tiny or _unseen(self.color, under))


class _Box:
    """A shape with text in it, as far as it takes to know what colour is behind the text."""

    _COLORS = {"srgbClr", "schemeClr", "sysClr", "prstClr", "scrgbClr", "hslClr"}

    def __init__(self, tag: str, values: dict[str, str]) -> None:
        self.path: list[str] = []  # the elements that are open in it
        self.ground = "clear"
        self._own = False  # it says for itself what fills it; else that comes from the theme
        self._color, self._through = "some", False  # what is being read
        if tag != "wsp" and values.get("filled", "t") not in ("f", "false", "0"):
            color = (values.get("fillcolor", "white").split() or ["white"])[0].lower()
            self.ground = _NAMES.get(color) or _color("".join(char * 2 for char in color[1:]) if re.fullmatch("#[0-9a-f]{3}", color) else color.lstrip("#"))

    def _fills(self) -> bool:
        if self.path[:1] == ["spPr"]:
            return len(self.path) > 1 and self.path[1] in ("solidFill", "gradFill", "pattFill")
        return self.path[:2] == ["style", "fillRef"] and not self._own

    def start(self, tag: str, values: dict[str, str]) -> None:
        if self.path == ["spPr"] and tag in ("noFill", "solidFill", "gradFill", "pattFill", "blipFill", "grpFill"):
            self._own, self.ground = True, "some" if tag == "blipFill" else "clear"
        self.path.append("nothing" if tag == "fillRef" and values.get("idx") == "0" else tag)
        value = values.get("val", "")
        if tag in self._COLORS:
            pale = tag == "hslClr" and (_number(values.get("lum", "")) or 0) >= 94_000 or tag == "scrgbClr" and all(
                (_number(values.get(part, "")) or 0) >= 90_000 for part in "rgb")
            self._color = _WHITE if pale else _color(value) if tag == "srgbClr" else _color(values.get("lastClr", "")) if "lastClr" in values \
                else {"bg1": _WHITE, "lt1": _WHITE, "tx1": "000000", "dk1": "000000"}.get(value, "some") if tag == "schemeClr" \
                else _NAMES.get(value.lower(), "some")
            self._through = False
        elif tag in ("lumMod", "shade") and (_number(value) or 0) <= 90_000 or tag in ("lumOff", "tint"):
            self._color = "some"
        elif tag == "alpha" and (_number(value) or 0) < 50_000:
            self._through = True

    def end(self, tag: str) -> None:
        if tag in self._COLORS and self._fills() and not self._through and self.ground.count("/") < 10:
            self.ground = self._color if self.ground == "clear" else f"{self.ground}/{self._color}"
        if self.path:
            self.path.pop()


_DEFAULTS = "\0"  # stands for a style: what holds for the whole document


def _word_styles(package: Package) -> tuple[dict[str, int], dict[str, _Look]]:
    """Style id to heading level, and to its look. The names in the file are English in every language of Word.

    The look under "" is that of paragraphs that name no style.
    """
    levels: dict[str, int] = {}
    looks: dict[str, _Look] = {_DEFAULTS: _Look()}
    based_on: dict[str, str] = {}
    if "word/styles.xml" not in package:
        return levels, looks
    style, usual, inside = _DEFAULTS, "", ""
    for event, tag, values in package.events("word/styles.xml"):
        if event != "start":
            if tag == inside:
                inside = ""
            continue
        if tag == "style":
            style = values.get("styleId", "")
            looks[style] = _Look()
            if values.get("type") == "paragraph" and values.get("default") in ("1", "true", "on"):
                usual = style
        elif tag == "name":
            match = re.fullmatch(r"heading ([1-9])", values.get("val", "").lower())
            if match:
                levels[style] = int(match[1])
            elif values.get("val", "").lower() == "title":
                levels[style] = 1
        elif tag == "outlineLvl" and values.get("val", "") in tuple("012345678"):
            levels.setdefault(style, int(values["val"]) + 1)
        elif tag == "basedOn":
            based_on[style] = values.get("val", "")
        elif tag in ("rPr", "pPr", "tcPr", "tblPr"):
            inside = tag
        elif inside == "rPr":
            looks[style].take(tag, values)
        elif inside == "pPr" and tag == "shd":
            looks[style].ground = _shade(values)
        elif tag == "shd" and _shade(values) != "clear":
            looks[style].cells = "some"
    full = {}
    for name in looks:
        chain, lower = [], based_on.get(name)
        while lower in looks and len(chain) < 20:
            chain.append(looks[lower])
            lower = based_on.get(lower)
        full[name] = looks[name].over(*chain)
    if usual:
        full[""] = full[usual]
    return levels, full


_OWN = "\ue002"  # stands before Buddy's own mark while a paragraph is put together


class _Paragraph:
    """Collects the pieces of one paragraph. Neighbouring pieces with the same look are kept together."""

    def __init__(self) -> None:
        self.pieces: list[tuple[bool, list[str]]] = []  # hidden or not, and the texts
        self.size = 0
        self.prefix = ""
        self.style = ""
        self.ground: str | None = None

    def add(self, text: str, hidden: bool = False) -> None:
        if not self.pieces or self.pieces[-1][0] != hidden:
            self.pieces.append((hidden, []))
        room = MAX_TEXT - self.size
        self.pieces[-1][1].append(text[:max(0, room)].replace(_OWN, " "))
        self.size += len(text)
        if len(text) > room:
            raise _Full

    def ends_with(self, text: str) -> bool:
        return bool(self.pieces) and text in "".join(self.pieces[-1][1][-3:])

    def text(self, out: Output) -> str:
        # Only text that the document wrote itself can pretend to be a mark, so Buddy's own marks get a sign meanwhile.
        whole = "".join(out.hidden("".join(texts)).replace("[hidden: ", _OWN + "[hidden: ", 1) if hidden
                        else _MARK_INSIDE.sub(r"\\[", "".join(texts)) for hidden, texts in self.pieces)
        return self.prefix + _MARK_START.sub(r"\1\\", whole).replace(_OWN, "")


# Shown twice, moved away, or the look before a tracked change.
_LEFT_OUT = {"Fallback", "moveFrom", "rPrChange", "pPrChange", "tcPrChange"}
_BOXES = {"wsp", "shape", "rect", "roundrect", "oval"}  # the last four are the way of old versions
_PICTURE = "\ue001"  # stands for Buddy's own mark while a paragraph is put together


def _read_word(package: Package, out: Output) -> None:
    styles = _word_styles(package)
    _word_part(package, "word/document.xml", styles, out)
    for start, title in (("word/header", "Header"), ("word/footer", "Footer"), ("word/footnotes", "Footnotes"),
                         ("word/endnotes", "Endnotes"), ("word/comments.xml", "Comments")):
        for name in package.names(start):
            if name.endswith(".xml"):
                _word_part(package, name, styles, out, title)


def _word_part(package: Package, part: str, styles: tuple[dict[str, int], dict[str, _Look]], out: Output,
               title: str = "") -> None:
    levels, looks = styles
    links = package.relations(part)
    paragraphs: list[_Paragraph] = []
    tables: list[tuple[list[str], list[str]]] = []  # the row, and the paragraphs of the cell
    grounds: list[str] = []  # of the cells and boxes around the text
    boxes: list[_Box] = []
    link_targets: list[str] = []
    skipped = 0  # inside something that is shown twice, or that was moved away
    in_text = in_run = in_cell_style = in_table_style = in_style = in_mark = False
    page = _WHITE
    run, run_style = _Look(), ""
    outer_runs: list[tuple[bool, _Look, str, bool]] = []

    def is_hidden() -> bool:
        paragraph = paragraphs[-1]
        run.ground = paragraph.ground
        named = looks.get(paragraph.style) or looks.get("")
        look = run.over(looks.get(run_style) if run_style else None, named, looks.get(_DEFAULTS))
        # A picture behind the text can have any colour. It is only looked for when it matters.
        return look.hides([*reversed(grounds), page]) and (not _has_pictures_behind(package, part) or look.hides([*reversed(grounds), "some"]))

    def finish(text: str) -> None:
        nonlocal title
        text = text.replace(_PICTURE, "[picture]")
        if tables:
            if text:
                tables[-1][1].append(text.strip().replace("|", "\\|"))
            return
        if title and text:
            out.line(f"--- {title} ---")
            title = ""
        if text or not title:
            out.line(text)

    try:
        for event, tag, values in package.events(part):
            if event == "text":
                if in_text and paragraphs and not skipped:
                    paragraphs[-1].add(tag.replace(_PICTURE, " "), is_hidden())
            elif event == "start":
                if tag in _LEFT_OUT:
                    skipped += 1
                elif skipped:
                    continue
                elif boxes and "txbxContent" not in boxes[-1].path and tag != "txbxContent" and tag not in _BOXES:
                    boxes[-1].start(tag, values)
                elif tag in _BOXES:
                    boxes.append(_Box(tag, values))
                elif tag == "txbxContent":
                    if boxes:
                        boxes[-1].path.append(tag)
                    grounds.append(boxes[-1].ground if boxes else "clear")
                elif tag == "p":
                    paragraphs.append(_Paragraph())
                elif tag == "r":
                    outer_runs.append((in_run, run, run_style, in_style))  # a box stands in a run, and has runs of its own
                    in_run, run, run_style, in_style = True, _Look(), "", False
                elif tag == "t":
                    in_text = True
                elif tag == "background":
                    if _shows_page_colour(package):
                        page = _color(values.get("color", ""))
                elif tag == "tbl":
                    tables.append(([], []))
                    grounds.append("clear")
                elif tag in ("tblPr", "tblPrEx"):
                    in_table_style = True
                elif tag == "tblStyle" and grounds:
                    look = looks.get(values.get("val", ""))
                    grounds[-1] = look.cells or "clear" if look else "clear"
                elif tag == "shd" and in_table_style and grounds:
                    grounds[-1] = "some" if grounds[-1] == "some" else _shade(values)
                elif tag == "tc" and tables:
                    grounds.append("clear")
                elif tag == "tcPr":
                    in_cell_style = True
                elif tag == "shd" and in_cell_style and grounds:
                    grounds[-1] = _shade(values)
                elif tag == "hyperlink":
                    kind, target, external = links.get(values.get("r:id", ""), ("", "", False))
                    link_targets.append(target if external else "")
                elif not paragraphs:
                    continue
                elif tag == "pPr":
                    in_style = True
                elif tag == "rPr" and in_style:
                    in_mark = True  # the look of the invisible mark at the end of the paragraph
                elif tag == "shd" and in_style:
                    if not in_mark:
                        paragraphs[-1].ground = _shade(values)
                elif tag == "rStyle":
                    run_style = values.get("val", "")
                elif tag in ("vanish", "color", "sz", "shd", "highlight"):
                    if in_run:
                        run.take(tag, values)
                elif tag == "tab" and in_run:
                    paragraphs[-1].add("\t")
                elif tag in ("br", "cr"):
                    paragraphs[-1].add("\n")
                elif tag == "noBreakHyphen":
                    paragraphs[-1].add("-")
                elif tag == "pStyle":
                    paragraphs[-1].style = values.get("val", "")
                    if paragraphs[-1].style in levels:
                        paragraphs[-1].prefix = "#" * min(6, levels[paragraphs[-1].style]) + " "
                elif tag == "numPr" and not paragraphs[-1].prefix:
                    paragraphs[-1].prefix = "- "
                elif tag == "drawing":
                    paragraphs[-1].add(_PICTURE)
            elif tag in _LEFT_OUT:
                skipped = max(0, skipped - 1)
            elif skipped:
                continue
            elif boxes and tag in _BOXES:
                boxes.pop()
            elif tag == "txbxContent":
                if boxes and tag in boxes[-1].path:
                    boxes[-1].path.remove(tag)
                if grounds:
                    grounds.pop()
            elif boxes and "txbxContent" not in boxes[-1].path:
                boxes[-1].end(tag)
            elif tag == "pPr":
                in_style = in_mark = False
            elif tag == "rPr":
                in_mark = False
            elif tag == "t":
                in_text = False
            elif tag == "r" and outer_runs:
                in_run, run, run_style, in_style = outer_runs.pop()
            elif tag == "tcPr":
                in_cell_style = False
            elif tag in ("tblPr", "tblPrEx"):
                in_table_style = False
            elif tag == "hyperlink" and link_targets:
                target = link_targets.pop()
                if target and paragraphs and not paragraphs[-1].ends_with(target):
                    paragraphs[-1].add(f" <{target}>")
            elif tag == "p" and paragraphs:
                finish(paragraphs.pop().text(out))
            elif tag == "tc" and tables:
                if grounds:
                    grounds.pop()
                row, cell = tables[-1]
                row.append(" / ".join(cell).replace("\n", " / "))
                cell.clear()
            elif tag == "tr" and tables:
                cells = tables[-1][0][:]
                tables[-1][0].clear()
                if len(tables) > 1:  # a table in a cell becomes a part of that cell
                    tables[-2][1].extend(cell for cell in cells if cell)
                else:
                    out.line("| " + " | ".join(cells).replace(_PICTURE, "[picture]") + " |")
            elif tag == "tbl" and tables:
                tables.pop()
                if grounds:
                    grounds.pop()
    except _Full:
        tables.clear()
        while paragraphs:
            finish(paragraphs.pop(0).text(out))
        raise


_BEHIND = re.compile(rb"""behindDoc\s*=\s*["'](?:1|true|on)["']""")


@functools.lru_cache(maxsize=8)
def _has_pictures_behind(package: Package, part: str) -> bool:
    """Whether something in this part is laid behind the text."""
    with package.open(part) as stream:
        before = b""
        while data := stream.read(65_536):
            if _BEHIND.search(before + data):
                return True
            before = data[-100:]
    return False


@functools.lru_cache(maxsize=2)
def _shows_page_colour(package: Package) -> bool:
    if "word/settings.xml" not in package:
        return False
    return any(event == "start" and tag == "displayBackgroundShape" and _is_on(values) for event, tag, values in package.events("word/settings.xml"))


# --- Excel -------------------------------------------------------------------


_TIME_FORMATS = {18, 19, 20, 21, 32, 33, 45, 47}
_DATE_FORMATS = {14, 15, 16, 17, 22, *range(27, 32), *range(34, 37), *range(50, 59)}
_CURRENCY = re.compile(r"[$\u20ac\xa3\xa5\u20ba\u20bd\u20b9\u20bf\u20a9\u20aa\u20ab\u20b4]")


@dataclass(frozen=True)
class _Format:
    """How a cell shows its number."""

    kind: str = ""  # "", "date", "time", "duration" or "percent"
    units: tuple[str, str, str] = ("", "", "")  # behind numbers above, below and at zero; empty where in doubt
    hidden: bool = False
    fractions: bool = False  # of seconds


def _built_in(number: int | None) -> _Format:
    return _Format("time" if number in _TIME_FORMATS else "duration" if number == 46 else "date" if number in _DATE_FORMATS
                   else "percent" if number in (9, 10) else "", fractions=number == 47)


_FORMAT_PART = re.compile(r'"(?P<text>[^"]*)"?|\\(?P<one>.)|[_*].|\[(?P<box>[^\]]*)\]?|(?P<digit>(?i:general)|[0#?])|(?P<other>.)', re.S)
_UNIT = re.compile(rf"(?:[^\W\d_]|{_CURRENCY.pattern}|[\u00b0%])(?:[\w ./%\u00b0\xa0-]|{_CURRENCY.pattern}){{0,39}}")


def _own_format(code: str) -> _Format:
    """The kind of a format that the document defines, such as [h]:mm or #,##0.00 [$TL-41F]."""
    if re.fullmatch(r"\s*;\s*;\s*(;\s*)?", code):
        return _Format(hidden=True)  # the usual way to make a value invisible
    sections: list[list[re.Match[str]]] = [[]]
    conditions = False
    for part in _FORMAT_PART.finditer(code):
        conditions = conditions or (part["box"] or "")[:1] in ("<", ">", "=")
        if part["other"] == ";":
            sections.append([])
        else:
            sections[-1].append(part)
    if len(sections) > 1 and any(part["other"] == "@" for part in sections[-1]):
        sections.pop()  # that one is for texts
    first = "".join(part[0] for part in sections[0])
    bare = re.sub(r'"[^"]*"|\\.|_.|\*.', "", first)
    fractions = bool(re.search(r"(?i)s\]?\.0", bare))
    if re.search(r"(?i)\[(h+|m+|s+)\]", bare):
        return _Format("duration", fractions=fractions)
    bare = re.sub(r"(?i)am/pm|a/p|general", "", re.sub(r"\[[^\]]*\]", "", bare)).lower()
    if "%" in bare:
        return _Format("percent")
    if re.search(r"[ydg]", bare) or ("m" in bare and not re.search(r"[hs]", bare)):
        return _Format("date", fractions=fractions)
    if re.search(r"[hs]", bare):
        return _Format("time", fractions=fractions)
    if conditions:
        return _Format()
    units = [_unit(section) for section in sections[:3]]
    return _Format(units=(units[0], units[1] if len(units) > 1 else units[0], units[2] if len(units) > 2 else units[0]))


def _unit(section: list[re.Match[str]]) -> str:
    """The currency or the word that a part of a format adds to the number, or "" when the cell may show another number."""
    before = after = bare = ""
    for part in section:
        box = part["box"] or ""
        text = part["text"] or part["one"] or (box[1:].split("-")[0] if box.startswith("$") else "")
        if part["digit"]:
            before, after, bare = before + after, "", bare + "0"
        elif part["other"]:
            bare += part["other"]
            text = part["other"] if part["other"] in "() " or _CURRENCY.match(part["other"]) else ""
        after += text
    if "0" not in bare or re.search(r"0,+(?![0,])", bare):
        return ""  # no number at all, or one in thousands: a comma behind the last digit divides by 1000
    if "(" in before:
        after = after.strip().removesuffix(")")
    before, after = before.replace("(", "").strip(" \xa0+-"), after.strip()
    if not _CURRENCY.search(before):
        if re.search(r"\d", before + after[:1]):
            return ""
        before = ""
    if before and after:
        return ""  # such as $5M
    unit = before or after
    return unit if _UNIT.fullmatch(unit) else ""


def _cell_styles(package: Package) -> list[_Format]:
    if "xl/styles.xml" not in package:
        return []
    own: dict[str, _Format] = {}
    colors: list[str] = []  # of the fonts
    grounds: list[str] = []
    found: list[_Format] = []
    inside, solid = "", False
    for event, tag, values in package.events("xl/styles.xml"):
        if tag in ("cellXfs", "fonts", "fills", "cellStyleXfs", "dxfs"):
            inside = tag if event == "start" else ""
        elif event != "start":
            continue
        elif tag == "numFmt" and not inside:
            own[values.get("numFmtId", "")] = _own_format(values.get("formatCode", ""))
        elif tag == "font" and inside == "fonts":
            colors.append("auto")
        elif tag == "color" and inside == "fonts" and colors:
            colors[-1] = _cell_color(values)
        elif tag == "patternFill" and inside == "fills":
            grounds.append("clear" if values.get("patternType", "none") == "none" else "some")
            solid = values.get("patternType") == "solid"
        elif tag == "gradientFill" and inside == "fills":
            grounds.append("some")
        elif tag == "fgColor" and inside == "fills" and grounds and solid:
            grounds[-1] = _cell_color(values)
        elif tag == "xf" and inside == "cellXfs":
            number, font, fill = (values.get(name, "0") for name in ("numFmtId", "fontId", "fillId"))
            shown = own.get(number) or _built_in(_number(number))
            ground = _at(grounds, _number(fill))
            unseen = _unseen(_at(colors, _number(font)).replace("clear", "auto"), _WHITE if ground == "clear" else ground)
            found.append(replace(shown, hidden=shown.hidden or unseen))
    return found


def _cell_color(values: dict[str, str]) -> str:
    if values.get("rgb"):
        return _color(values["rgb"])
    if values.get("tint", "0") not in ("0", "0.0"):
        return "some"
    return {"0": _WHITE, "1": "000000"}.get(values.get("theme", ""), "some") if "theme" in values \
        else {"8": "000000", "9": _WHITE}.get(values.get("indexed", ""), "some")


def _at(values: list[str], index: int | None) -> str:
    return values[index] if index is not None and index < len(values) else "clear"


def _plain_number(text: str) -> str:
    """The number without the noise that binary fractions leave: 0.10000000000000001 is 0.1."""
    if re.fullmatch(r"-?\d+", text):
        return text
    try:
        number = float(text)
    except ValueError:
        return text
    if number != number or number in (float("inf"), float("-inf")):
        return text
    if number == int(number) and abs(number) < 1e15:
        return str(int(number))
    short = f"{number:.15g}"  # what Excel itself keeps
    return short if "e" not in short or not 1e-5 <= abs(number) < 1e15 else f"{Decimal(short):f}"


def _clock(milliseconds: int) -> str:
    seconds, rest = divmod(milliseconds, 1000)
    text = f"{seconds // 3600:02}:{seconds % 3600 // 60:02}:{seconds % 60:02}"
    return text + (f".{rest:03}" if rest else "")


def _shown(text: str, look: _Format, since_1904: bool) -> str:
    """A number as the sheet means it. What cannot be a date or a time stays the plain number."""
    number = _plain_number(text)
    if look.kind == "percent":
        try:
            return f"{(Decimal(number) * 100).normalize():f}%"
        except ArithmeticError:
            return number
    if look.kind in ("date", "time", "duration"):
        try:
            value = float(text)
        except ValueError:
            return number
        if not (0 <= value < 2_958_466 or look.kind == "duration" and abs(value) < 2_958_466):
            return number
        exact = round(abs(value) * 86_400_000)
        moment = exact if look.fractions else (exact + 500) // 1000 * 1000
        if look.kind != "duration" and moment // 86_400_000 != exact // 86_400_000:
            moment = exact // 1000 * 1000  # not into the next day
        # 1.5 days are 36 hours, however the cell cuts it. A large number is a date of which only the time is shown.
        if look.kind == "duration" or look.kind == "time" and value < 1_000:
            return ("-" if value < 0 and moment else "") + _clock(moment)
        day, rest = divmod(moment, 86_400_000)
        if since_1904:
            if day > 2_957_003:  # the end of the year 9999
                return number
            shown = str(date(1904, 1, 1) + timedelta(days=day))
        elif day == 60:
            shown = "1900-02-29"  # does not exist, but Excel counts it
        elif day == 0:
            shown = "1900-01-00"
        else:
            shown = str(date(1899, 12, 31) + timedelta(days=day - (day > 60)))
        return f"{shown} {_clock(rest)}" if rest else shown
    unit = look.units[number.startswith("-") or (2 if number == "0" else 0)]
    return f"{number} {unit}" if unit else number


def _decoded(text: str) -> str:
    """Excel writes some characters as _x000D_."""
    return re.sub(r"_x([0-9A-Fa-f]{4})_", lambda match: chr(int(match[1], 16)), text) if "_x" in text else text


def _shared_strings(package: Package) -> list[str]:
    if "xl/sharedstrings.xml" not in package:
        return []
    found: list[str] = []
    parts: list[str] = []
    in_text = phonetic = False
    for event, tag, _ in package.events("xl/sharedStrings.xml"):
        if event == "text":
            if in_text and not phonetic:
                parts.append(tag)
        elif tag == "si":
            if event == "end":
                found.append(_decoded("".join(parts)))
            parts = []
        elif tag == "t":
            in_text = event == "start"
        elif tag == "rPh":
            phonetic = event == "start"
    return found


def _read_workbook(package: Package, out: Output) -> None:
    sheets: list[tuple[str, str, str]] = []
    since_1904 = False
    for event, tag, values in package.events("xl/workbook.xml"):
        if event == "start" and tag == "sheet":
            sheets.append((values.get("name", ""), values.get("r:id", ""), values.get("state", "visible")))
        elif event == "start" and tag == "workbookPr":
            since_1904 = values.get("date1904") in ("1", "true")
    links = package.relations("xl/workbook.xml")
    if package.names("xl/externallinks/"):
        out.note("The workbook takes values from other files. They were not opened, so such values may be old.")
    strings, styles = _shared_strings(package), _cell_styles(package)
    for name, link, state in sheets:
        kind, target, external = links.get(link, ("", "", True))
        out.line(f"--- Sheet {quoted(name)}{'' if state == 'visible' else ', hidden'} ---")
        if state != "visible":
            out.note("Some sheets are hidden. They are marked.")
        if external or kind != "worksheet" or target not in package:
            out.line("--- not a table ---")
            continue
        _read_sheet(package, target, strings, styles, since_1904, out)


def _number(text: str) -> int | None:
    return int(text) if text.isascii() and text.isdigit() and len(text) < 10 else None


def _column_number(letters: str) -> int:
    number = 0
    for letter in letters:
        number = number * 26 + ord(letter) - 64
    return number


def _column_name(number: int) -> str:
    name = ""
    while number:
        number, rest = divmod(number - 1, 26)
        name = chr(65 + rest) + name
    return name


def _read_sheet(package: Package, part: str, strings: list[str], styles: list[_Format], since_1904: bool,
                out: Output) -> None:
    row = column = size = 0
    row_hidden = False
    cells: list[str] = []
    hidden_columns: list[tuple[int, int]] = []
    kind = ""
    look = _Format()
    value: list[str] = []
    formula: list[str] = []
    has_value = has_formula = False
    into: list[str] | None = None

    def finish_row() -> None:
        nonlocal cells, size
        if row_hidden and cells:
            out.note(_HIDDEN_NOTE)
            out.line(f"{row}: {_marked_hidden(' | '.join(cells))}")
        elif cells:
            out.line(f"{row}: " + " | ".join(cells))
        cells, size = [], 0

    for event, tag, values in package.events(part):
        if event == "text":
            if into is not None:
                into.append(tag)
        elif event == "start":
            if tag == "row":
                row = _number(values.get("r", "")) or row + 1
                row_hidden = values.get("hidden") in ("1", "true") or values.get("ht") == "0"
                cells, size, column = [], 0, 0
            elif tag == "col":
                if values.get("hidden") in ("1", "true") or values.get("width") == "0":
                    hidden_columns.append((_number(values.get("min", "")) or 0, _number(values.get("max", "")) or 0))
            elif tag == "c":
                place = re.match(r"[A-Z]{1,3}", values.get("r", ""))
                column = _column_number(place[0]) if place else column + 1
                kind, style = values.get("t", "n"), _number(values.get("s", ""))
                look = styles[style] if style is not None and style < len(styles) else _Format()
                value, formula, has_value, has_formula = [], [], False, False
            elif tag in ("v", "t"):
                into, has_value = value, True
            elif tag == "f":
                into, has_formula = formula, True
        elif tag in ("v", "t", "f"):
            into = None
        elif tag == "c":
            text = "".join(value)
            if kind == "s":
                index = _number(text)
                text = quoted(strings[index]) if index is not None and index < len(strings) else "?"
            elif kind in ("str", "inlineStr"):
                text = quoted(_decoded(text)) if text or has_value else ""
            elif kind == "b":
                text = "TRUE" if text == "1" else "FALSE"
            elif kind == "n" and has_value:
                text = _shown(text, look, since_1904)
            elif kind not in ("n", "e", "d"):
                text = quoted(text)
            if has_formula:
                shown = re.sub(r"_xlfn\.|_xlws\.", "", "".join(formula)).replace("\n", " ")
                text = f"{text if has_value else 'no saved result'} (={shown or '... as in a cell nearby'})"
            if text and text != '""':
                hidden = look.hidden or any(low <= column <= high for low, high in hidden_columns)
                if hidden and not row_hidden:
                    out.note(_HIDDEN_NOTE)
                    text = _marked_hidden(text)
                cells.append(f"{_column_name(column)}={text}")
                size += len(cells[-1])
                if size > MAX_TEXT:
                    finish_row()
                    raise _Full
        elif tag == "row":
            finish_row()


# --- PowerPoint --------------------------------------------------------------


def _read_slides(package: Package, out: Output) -> None:
    order = [values.get("r:id", "") for event, tag, values in package.events("ppt/presentation.xml")
             if event == "start" and tag == "sldId"]
    links = package.relations("ppt/presentation.xml")
    for number, link in enumerate(order, start=1):
        _, target, external = links.get(link, ("", "", True))
        if external or target not in package:
            continue
        shown = next((values.get("show") for event, tag, values in package.events(target) if tag == "sld"), None)
        out.line(f"--- Slide {number}{', hidden' if shown in ('0', 'false') else ''} ---")
        _slide_text(package, target, out)
        for kind, notes, outside in package.relations(target).values():
            if kind == "notesSlide" and not outside and notes in package:
                out.line(f"--- Notes of slide {number} ---")
                _slide_text(package, notes, out)


def _slide_text(package: Package, part: str, out: Output) -> None:
    paragraph = _Paragraph()
    row: list[str] = []
    cell: list[str] = []
    in_text = title = in_cell = unseen = tiny = False
    skipped = 0
    for event, tag, values in package.events(part):
        if tag == "Fallback" and event != "text":
            skipped += 1 if event == "start" else -1
        elif skipped:
            continue
        elif event == "text":
            if in_text:
                try:
                    paragraph.add(tag, unseen or tiny)
                except _Full:
                    out.line(paragraph.text(out))
                    raise
        elif event == "start":
            if tag == "sp":
                title = unseen = False
            elif tag == "cNvPr":
                unseen = values.get("hidden") in ("1", "true")
            elif tag == "ph":
                title = values.get("type") in ("title", "ctrTitle")
            elif tag == "p":
                paragraph = _Paragraph()
            elif tag == "r":
                tiny = False
            elif tag == "rPr":
                size = _number(values.get("sz", ""))
                tiny = size is not None and size <= 200  # hundredths of a point
            elif tag == "t":
                in_text = True
            elif tag == "br":
                paragraph.add("\n")
            elif tag == "tc":
                in_cell, cell = True, []
        elif tag == "t":
            in_text = False
        elif tag == "p":
            text = paragraph.text(out)
            if in_cell:
                cell.append(text)
            elif text.strip():
                out.line(("# " if title else "") + text)
            paragraph = _Paragraph()
        elif tag == "tc":
            in_cell = False
            row.append(" / ".join(part for part in cell if part).replace("\n", " / ").replace("|", "\\|"))
        elif tag == "tr":
            out.line("| " + " | ".join(row) + " |")
            row = []


# --- RTF ---------------------------------------------------------------------


_RTF = re.compile(rb"\\([a-zA-Z]{1,32})(-?\d{1,10})? ?|\\'([0-9a-fA-F]{2})|\\([^a-zA-Z'])|([{}])|[\r\n]+|([^\\{}\r\n]+)|\\")
_RTF_HIDDEN = {b"fonttbl", b"colortbl", b"stylesheet", b"info", b"pict", b"object", b"objdata", b"themedata", b"datastore",
               b"colorschememapping", b"latentstyles", b"listtable", b"listoverridetable", b"rsidtbl", b"generator",
               b"xmlnstbl", b"fldinst", b"filetbl", b"revtbl", b"nonshppict", b"template", b"private"}
_RTF_BREAKS = {b"par": "\n", b"line": "\n", b"sect": "\n", b"page": "\n", b"row": "\n", b"tab": "\t", b"cell": " | ",
               b"emdash": "\u2014", b"endash": "\u2013", b"bullet": "\u2022", b"lquote": "\u2018", b"rquote": "\u2019",
               b"ldblquote": "\u201c", b"rdblquote": "\u201d"}
_RTF_TABLES = {b"fonttbl", b"colortbl", b"stylesheet"}
_RTF_CHARSETS = {128: "cp932", 129: "cp949", 134: "gbk", 136: "cp950", 161: "cp1253", 162: "cp1254", 163: "cp1258",
                 177: "cp1255", 178: "cp1256", 186: "cp1257", 204: "cp1251", 222: "cp874", 238: "cp1250"}


@dataclass(frozen=True)
class _RtfGroup:
    """What holds inside one pair of braces."""

    left_out: bool = False  # not text at all, such as a picture
    encoding: str = ""
    stand_ins: int = 1  # how many characters follow a Unicode character for older programs
    hidden: bool = False
    tiny: bool = False
    color: int = 0
    behind: int = 0  # the colour behind the letters
    ground: int = 0  # and behind the paragraph


def read_rtf(data: bytes, out: Output) -> None:
    out.kind = "RTF document"
    page = "cp1252"
    fonts: dict[int, str] = {}
    colors: dict[int, str] = {}
    in_colored_cell = False
    group = _RtfGroup()
    stack: list[_RtfGroup] = []
    table, table_depth = b"", 0
    font = skip = 0
    color: list[int] = []
    color_number = 0
    raw = bytearray()
    line = _Paragraph()

    def emit(text: str) -> None:
        nonlocal line
        under = colors.get(group.behind or group.ground, "some" if group.behind or group.ground or in_colored_cell else _WHITE)
        unseen = group.hidden or group.tiny or _unseen(colors.get(group.color), under)
        for index, part in enumerate(text.split("\n")):
            if index:
                out.line(line.text(out))
                line = _Paragraph()
            if part:
                try:
                    line.add(part, unseen)
                except _Full:
                    out.line(line.text(out))
                    raise

    def settle() -> None:
        if raw:
            text = bytes(raw).decode(group.encoding or page, "replace")
            raw.clear()
            if not group.left_out:
                emit(text)

    at = 0
    while at < len(data):
        match = _RTF.match(data, at)
        if match is None:
            at += 1
            continue
        at = match.end()
        word, number, code, symbol, brace, letters = match.groups()
        if code is not None:
            if skip:
                skip -= 1
            else:
                raw.append(int(code, 16))
            continue
        if letters is not None:
            if table == b"colortbl":
                for _ in range(letters.count(b";")):
                    if len(color) == 3 and len(colors) < 10_000:
                        colors[color_number] = "".join(f"{min(max(part, 0), 255):02X}" for part in color)
                    color, color_number = [], color_number + 1
            used = min(skip, len(letters))
            skip -= used
            raw += letters[used:]
            continue
        settle()
        if brace == b"{":
            stack.append(group)
            skip = 0
        elif brace == b"}":
            skip = 0
            if table and len(stack) <= table_depth:
                table = b""
            if not stack:
                break
            group = stack.pop()
            if not stack:
                break  # the end of the document; what follows does not belong to it
        elif symbol == b"*":
            group = replace(group, left_out=True)
        elif symbol in (b"~", b"_"):
            if not group.left_out:
                emit(" " if symbol == b"~" else "-")
        elif symbol in (b"\\", b"{", b"}"):
            if skip:
                skip -= 1
            else:
                raw += symbol
        elif word is not None:
            value = int(number) if number else None
            if word in _RTF_TABLES:
                table, table_depth = word, len(stack)
            if word in _RTF_HIDDEN:
                group = replace(group, left_out=True)
            elif word == b"bin":
                at += max(0, value or 0)
            elif word == b"ansicpg" and value:
                page = _known_encoding(f"cp{value}", page)
            elif word == b"uc" and value is not None:
                group = replace(group, stand_ins=min(max(value, 0), 100))
            elif word == b"v":
                group = replace(group, hidden=value != 0)
            elif word == b"plain":
                group = replace(group, hidden=False, tiny=False, color=0, behind=0)
            elif word in (b"highlight", b"cb", b"chcbpat"):
                group = replace(group, behind=value or 0)
            elif word == b"cbpat":
                group = replace(group, ground=value or 0)
            elif word == b"pard":
                group = replace(group, ground=0)
            elif word == b"clcbpat":
                in_colored_cell = in_colored_cell or bool(value)
            elif word == b"trowd":
                in_colored_cell = False  # a row says its colours before its text; which cell has which is not followed
            elif word == b"fs" and value is not None:
                group = replace(group, tiny=value <= 4)  # half points
            elif word == b"cf" and value is not None:
                group = replace(group, color=value)
            elif word in (b"red", b"green", b"blue") and table == b"colortbl":
                color = [*color, value or 0][-3:]
            elif word == b"f" and value is not None:
                font = value
                if table != b"fonttbl":
                    group = replace(group, encoding=fonts.get(value, ""))
            elif word == b"fcharset" and table == b"fonttbl" and value is not None:
                if len(fonts) < 10_000:
                    fonts[font] = _RTF_CHARSETS.get(value, "")
            elif word == b"u" and value is not None:
                skip = group.stand_ins
                if not group.left_out:
                    emit(chr(value % 65_536))
            elif word in _RTF_BREAKS and not group.left_out:
                emit(_RTF_BREAKS[word])
                in_colored_cell = in_colored_cell and word != b"row"
    settle()
    if line.pieces:
        out.line(line.text(out))


def _known_encoding(name: str, otherwise: str) -> str:
    try:
        b"a".decode(name)
    except (LookupError, UnicodeError):
        return otherwise
    return name


# --- Tables as text, mail ----------------------------------------------------


def _decode(data: bytes) -> str:
    from .tools.files import decode_text

    file = decode_text(data)
    if file is None:
        raise DocumentError("The file is not text.")
    return file.text


def read_csv(data: bytes, out: Output) -> None:
    out.kind = "CSV table"
    text = _decode(data)
    csv.field_size_limit(MAX_TEXT)
    sample = text[:20_000].split("\n")[:20]

    def quality(mark: str) -> tuple[int, int]:
        try:
            widths = [len(row) for row in csv.reader(sample, delimiter=mark) if row]
        except csv.Error:
            return (0, 0)
        usual = max(set(widths), key=widths.count, default=1)
        return (widths.count(usual) if usual > 1 else 0, usual)

    mark = max(",;\t|", key=quality)
    try:
        for number, row in enumerate(csv.reader(io.StringIO(text, newline=""), delimiter=mark), start=1):
            if row:
                out.line(f"{number}: " + " | ".join(map(_csv_cell, row)))
    except csv.Error as exc:
        raise DocumentError(f"The table cannot be read: {exc}.") from None


def _csv_cell(text: str) -> str:
    """As it is where nobody can misread it, else in quotes."""
    return quoted(text) if re.search(r'[|"\r\n]|^\s|\s$|^\[', text) else text


_HIDDEN, _UNLESS_STYLED = 1, 2  # the second: hidden, unless the mail has style sheets, which are not read


class _PageText(HTMLParser):
    """The text of an HTML mail. Scripts, styles and addresses of pictures are left out, and nothing is loaded."""

    _BLOCKS = {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6", "table", "blockquote", "hr"}
    _SINGLE = {"br", "hr", "img", "input", "meta", "link", "col", "base", "area", "wbr", "source", "track", "embed"}
    _LEFT_OUT = {"script", "style", "head", "title", "template"}
    # As a browser reads it: these end an open paragraph, and an end tag does not reach out of a cell. Neither does the
    # end tag of something small, such as </b>, end the block around it.
    _ENDS_P = {"address", "article", "aside", "blockquote", "center", "dd", "details", "dialog", "dir", "div", "dl", "dt", "fieldset",
               "figcaption", "figure", "footer", "form", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "li", "main", "menu", "nav",
               "ol", "p", "pre", "section", "summary", "ul"}
    _CELLS = {"td", "th", "caption", "table", "button", "object", "template"}
    _ENDED_BY = {"li": ({"li"}, {"ul", "ol", "menu"}), "dt": ({"dt", "dd"}, {"dl"}), "dd": ({"dt", "dd"}, {"dl"}),
                 "td": ({"td", "th"}, {"table"}), "th": ({"td", "th"}, {"table"}), "tr": ({"tr"}, {"table"})}
    _GONE = re.compile(
        r"display:none|visibility:(?:hidden|collapse)|mso-hide:all|opacity:0(?:\.0+)?(?![.\d])|"
        r"font-size:(?:0(?:\.0+)?(?![.\d])|[12](?:\.\d+)?(?:px|pt)|0?\.[01]\d*r?em)|"
        r"(?<![-\w])(?:max-)?(?:height|width):0(?:px)?(?![.\d])|text-indent:-\d{3,}|(?<![-\w])(?:left|top):-\d{3,}")
    _COLOR = re.compile(r"(?<![-\w])color:([^;]+)")
    _GROUND = re.compile(r"(?<![-\w])background(?:-color|-image)?:([^;]+)")
    _RGB = re.compile(r"rgba?\((\d{1,3}(?:\.\d+)?%?),(\d{1,3}(?:\.\d+)?%?),(\d{1,3}(?:\.\d+)?%?)(?:,([\d.]+)(%?))?\)")
    _TOKEN = re.compile(r"rgba?\([^)]*\)|#[0-9a-f]+|[a-z]+")

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.pieces: list[tuple[int, str]] = []  # the text, and 0 for seen, _HIDDEN, or _UNLESS_STYLED
        self.classes = False
        # Tag, left out, gone, colour of the text and behind it, and whether a style sheet may have set that.
        self._open: list[tuple[str, bool, bool, str, str, bool]] = []

    def _css_color(self, text: str, otherwise: str) -> str:
        """The colour in a part of a style, "clear" for none, or "some"."""
        text = text.removesuffix("!important")
        if not text or text in ("inherit", "none"):
            return otherwise
        if "url(" in text or "gradient(" in text:
            return "some"
        token = self._TOKEN.match(text)
        if token is None:
            return "some"
        value = token[0]
        if value == "transparent":
            return "clear"
        if re.fullmatch(r"#(?:[0-9a-f]{3,4}|[0-9a-f]{6}|[0-9a-f]{8})", value):
            digits = value[1:] if len(value) > 5 else "".join(char * 2 for char in value[1:])
            alpha = int(digits[6:] or "ff", 16) / 255
            color = digits[:6].upper()
        elif rgb := self._RGB.fullmatch(value):
            parts = [float(part[:-1]) * 2.55 if part.endswith("%") else float(part) for part in rgb.groups()[:3]]
            alpha = (float(rgb[4]) if re.fullmatch(r"\d*\.?\d+|\d+\.", rgb[4]) else 1.0) / (100 if rgb[5] else 1) if rgb[4] else 1.0
            color = "".join(f"{min(255, round(part)):02X}" for part in parts)
        else:  # without blanks, words run together: "blacknone"
            name = next((name for name in sorted(_NAMES, key=len, reverse=True) if value.startswith(name)), "") if value not in _NAMES else value
            return _NAMES.get(name, "some")
        return "clear" if alpha < 0.05 else color if alpha > 0.5 else "some"

    @staticmethod
    def _css(style: str) -> str:
        """Without comments, and with letters that are written as numbers: \\6e is n."""
        def letter(match: re.Match[str]) -> str:
            code = int(match[1], 16) if match[1] else 0
            return match[2] or (chr(code) if 0 < code < 0xD800 else " ")

        return re.sub(r"\\(?:([0-9a-fA-F]{1,6})\s?|(.))", letter, re.sub(r"/\*.*?(?:\*/|$)", "", style, flags=re.S))

    def _end(self, tags: set[str], limits: set[str]) -> None:
        """End the nearest open element of these, unless one of the limits is nearer."""
        for index in range(len(self._open) - 1, max(-1, len(self._open) - 200), -1):
            if self._open[index][0] in tags:
                del self._open[index:]
                break
            if self._open[index][0] in limits:
                break

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._ENDS_P:
            self._end({"p"}, self._CELLS)
        if tag in self._ENDED_BY:
            self._end(*self._ENDED_BY[tag])
        _, left_out, gone, color, ground, styled = self._open[-1] if self._open else ("", False, False, "auto", _WHITE, False)
        if tag in self._BLOCKS:
            self.pieces.append((0, "\n"))
        elif tag in ("td", "th"):
            self.pieces.append((0, " "))
        if tag == "style":
            self.classes = True
        if tag in self._SINGLE or len(self._open) >= 10_000:
            return
        values = {name: re.sub(r"\s+", "", self._css(value or "") if name == "style" else value or "").lower()
                  for name, value in reversed(attrs)}  # of two with the same name, the first one counts
        style = values.get("style", "")
        gone = gone or "hidden" in values or bool(self._GONE.search(style))
        said = self._COLOR.findall(style) or [values.get("color", "") if tag == "font" else values.get("text", "") if tag == "body" else ""]
        color = self._css_color(said[-1], color)  # of two, the last one counts
        if color == "clear":
            color, gone = "auto", True
        behind = [self._css_color(text, "clear") for text in self._GROUND.findall(style) or [values.get("bgcolor", "")]]
        if values.get("background"):
            behind.append("some")
        styled = styled or "class" in values or "id" in values
        if known := [value for value in behind if value != "clear"]:
            ground, styled = known[-1], False  # what stands here counts more than a style sheet
        self._open.append((tag, left_out or tag in self._LEFT_OUT, gone, color, ground, styled))

    def handle_endtag(self, tag: str) -> None:
        if tag in ("table", "tr", "tbody", "thead", "tfoot"):
            self._end({tag}, {"table"} - {tag})
        else:
            small = tag not in self._ENDS_P and tag not in self._CELLS
            self._end({tag}, (self._CELLS | self._ENDS_P if small else self._CELLS) - {tag})
        if tag in self._BLOCKS:
            self.pieces.append((0, "\n"))

    def handle_data(self, data: str) -> None:
        _, left_out, gone, color, ground, styled = self._open[-1] if self._open else ("", False, False, "auto", _WHITE, False)
        if not left_out:
            how = _HIDDEN if gone else 0 if not _unseen(color, ground) else _UNLESS_STYLED if styled else _HIDDEN
            self.pieces.append((how, re.sub(r"\s+", " ", data)))

    def write(self, out: Output) -> None:
        line = _Paragraph()
        for how, text in [*self.pieces, (0, "\n")]:
            unseen = how == _HIDDEN or how == _UNLESS_STYLED and not self.classes
            for index, part in enumerate(text.split("\n")):
                if index:
                    out.line(line.text(out).strip())
                    line = _Paragraph()
                if part:
                    line.add(part, unseen)


def read_mail(data: bytes, out: Output) -> None:
    out.kind = "mail"
    message = BytesParser(_class=EmailMessage, policy=policy.default).parsebytes(data)
    if not any(message.get(name) for name in ("From", "To", "Subject", "Date", "Received")):
        raise DocumentError("This does not look like a saved mail.")
    for name in ("From", "To", "Cc", "Date", "Subject"):
        value = message.get(name)
        if value:
            out.line(f"{name}: {' '.join(str(value).split())}")
    out.line("--- Text ---")
    text_body, page_body = message.get_body(preferencelist=("plain",)), message.get_body(preferencelist=("html",))
    body = text_body or page_body
    if text_body is not None and page_body is not None:
        out.note("The mail has two versions of its text. This is the plain one. A mail program shows the other one, which may "
                 "differ.")
    if body is not None:
        try:
            text = str(body.get_content())
        except (LookupError, ValueError, KeyError):
            text = (body.get_payload(decode=True) or b"").decode("utf-8", "replace")
        if body is page_body and text_body is None:
            page = _PageText()
            page.feed(text)
            page.close()
            page.write(out)
            if page.classes:
                out.note("The mail has its own styles. They can hide text in ways that Buddy does not see.")
        else:
            out.line(plain(text.rstrip()))
    attachments = []
    for part in message.iter_attachments():
        content = part.get_payload(decode=True)
        size = f"{len(content):,} bytes" if isinstance(content, bytes) else "a mail"
        name = quoted(str(part.get_filename() or "")) if part.get_filename() else "without a name"
        attachments.append(f"- {name} ({part.get_content_type()}, {size})")
    if attachments:
        out.line("--- Attachments (not opened) ---")
        for text in attachments:
            out.line(text)


# --- PDF ---------------------------------------------------------------------


# One printed sign for several letters. A search for "first" would not find it.
_LIGATURES = str.maketrans({"\ufb00": "ff", "\ufb01": "fi", "\ufb02": "fl", "\ufb03": "ffi", "\ufb04": "ffl",
                            "\ufb05": "st", "\ufb06": "st"})


_PROTECTED = "The PDF is protected, and Buddy cannot open this kind of protection. Save it without a password first."


def _open_pdf(data: bytes) -> tuple[Any, int]:
    """The reader of pypdf, and the number of pages. Raises DocumentError."""
    try:
        from pypdf import PdfReader
    except ImportError:
        raise DocumentError("This Buddy cannot read PDF files, because the part for it (pypdf) is not installed.") from None
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted and not reader.decrypt(""):
            raise DocumentError("The PDF is protected with a password, so it cannot be read.")
        count = len(reader.pages)
    except (DocumentError, MemoryError):
        raise
    except Exception as exc:  # a damaged file can fail in any way
        if type(exc).__name__ == "DependencyError":
            raise DocumentError(_PROTECTED) from None
        raise DocumentError(f"The PDF is damaged and cannot be read ({type(exc).__name__}).") from None
    return reader, count


def read_pdf(data: bytes, out: Output) -> None:
    logging.disable(logging.CRITICAL)
    reader, count = _open_pdf(data)
    out.kind = f"PDF, {count} {'page' if count == 1 else 'pages'}"
    empty = failed = invisible = 0
    for number in range(min(count, MAX_PAGES)):
        try:
            text = reader.pages[number].extract_text().translate(_LIGATURES)
        except MemoryError:
            raise
        except Exception as exc:
            if type(exc).__name__ == "DependencyError":
                raise DocumentError(_PROTECTED) from None
            text = ""
            failed += 1
        else:
            empty += not text.strip()
            invisible += bool(text.strip()) and _has_invisible_text(reader.pages[number])
        out.line(f"--- Page {number + 1} of {count} ---")
        if text.strip():
            out.line(plain("".join(char if char.isprintable() or char in "\n\t" else " " for char in text).rstrip()))
        out.flush()
    if not count:
        out.note("The PDF has no pages.")
    elif empty == min(count, MAX_PAGES):
        out.note("There is no text in this PDF. It is probably a scan or consists of pictures.")
    elif empty:
        out.note(f"{empty} of {count} pages have no text. They are empty or pictures.")
    out.without_text = empty
    if failed:
        out.note(f"{failed} of {count} pages could not be read. They are damaged, or too large for Buddy.")
    if invisible:
        out.note(f"{invisible} of {count} pages contain text that is not visible on the page. That is usual for scans with "
                 "recognised text. Elsewhere it can be a way to hide something from you.")
    if count > MAX_PAGES:
        out.note(f"Only the first {MAX_PAGES:,} pages were read.")


def _has_invisible_text(page: Any) -> bool:
    """Whether the page sets the way of drawing letters that draws nothing."""
    try:
        contents = page.get_contents()
        return contents is not None and re.search(rb"(?<![\d.])[37]\s+Tr\b", contents.get_data()) is not None
    except MemoryError:
        raise
    except Exception:
        return False


# --- Pages of a scan as pictures ---------------------------------------------


class _NoPicture(Exception):
    """Why a page cannot be shown. The message is safe to show."""


MAX_PICTURE = 4_500_000  # bytes; services that run models take little more
MAX_SIDE = 8_000  # pixels
MAX_RAW = 120_000_000
_OTHER_WAYS = {"/CCITTFaxDecode": "a fax (CCITT)", "/CCF": "a fax (CCITT)", "/JBIG2Decode": "JBIG2", "/JPXDecode": "JPEG 2000"}


def read_pictures(data: bytes, first: int, count: int, send: Callable[[dict[str, Any]], None]) -> int:
    """Send the pictures that pages of a scan consist of.

    Nothing is drawn here, so a page counts only when it is certain that a person sees exactly this one picture.
    """
    if b"%PDF-" not in data[:1024]:
        raise DocumentError("Only the pages of a PDF can be shown as pictures.")
    with _Doubts() as doubts:
        reader, total = _open_pdf(data)
        doubts.opening = False
        if first > total:
            raise DocumentError(f"The PDF has only {total:,} {'page' if total == 1 else 'pages'}.")
        for number in range(first, min(first + count, total + 1)):
            try:
                picture, turn, note = _page_picture(reader.pages[number - 1])
                if doubts.found:  # objects are only read when they are needed, so this comes last
                    _refuse("this PDF is written in a way that programs understand differently")
            except MemoryError:
                raise
            except _NoPicture as exc:
                send({"page": number, "problem": str(exc)})
            except Exception as exc:
                if type(exc).__name__ == "DependencyError":
                    raise DocumentError(_PROTECTED) from None
                large = type(exc).__name__ == "LimitReachedError"
                send({"page": number, "problem": "it is too large" if large else f"it is damaged ({type(exc).__name__})"})
            else:
                for start in range(0, len(picture), 48_000):
                    send({"page": number, "part": base64.b64encode(picture[start:start + 48_000]).decode()})
                send({"page": number, "sha256": hashlib.sha256(picture).hexdigest(), "turn": turn, "note": note})
        return total


class _Doubts(logging.Handler):
    """Notices what pypdf only warns of: it takes the first of two entries with one name, and 0 for a number that is none.

    Other programs may decide otherwise, and then the page looks different there. What was read once does not warn
    again, so a doubt stays for all later pages. While the file is opened, much is warned of that does not matter.
    """

    _WHILE_OPENING = re.compile(r"(?i)multiple definitions|invalid")

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.found = False
        self.opening = True

    def emit(self, record: logging.LogRecord) -> None:
        if not self.opening or self._WHILE_OPENING.search(record.getMessage()):
            self.found = True

    def __enter__(self) -> _Doubts:
        logger = logging.getLogger("pypdf")
        self._before = logging.root.manager.disable, logger.level, logger.propagate
        logging.disable(logging.NOTSET)
        logger.setLevel(logging.WARNING)
        logger.propagate = False
        logger.addHandler(self)
        return self

    def __exit__(self, *_: object) -> None:
        logger = logging.getLogger("pypdf")
        logger.removeHandler(self)
        disabled, logger.level, logger.propagate = self._before
        logging.disable(disabled)


def _refuse(reason: str) -> Any:
    raise _NoPicture(reason)


def _page_picture(page: Any) -> tuple[bytes, int, str]:
    """The picture, how far to turn it to the right, and a note. Raises _NoPicture for every page that is more than a scan."""
    if _whole(page.get("/Annots")):
        _refuse("it has comments, links or fields on it, which would be missing")
    name, matrix, unseen = _only_drawing(page)
    item = _resource(page, "/XObject", name)
    if _whole(item.get("/Subtype")) != "/Image":
        _refuse("it is put together in a way that Buddy does not follow")
    if any(_whole(item.get(key)) is not None for key in ("/SMask", "/Mask", "/OC", "/Alternates")) or _whole(item.get("/ImageMask")) \
            or _whole(item.get("/SMaskInData")):
        _refuse("its picture has a mask, so a person may see less of it")
    ways = _whole(item.get("/Filter")) or []
    ways = [str(_whole(way)) for way in (ways if isinstance(ways, list) else [ways])]
    other = next((_OTHER_WAYS[way] for way in ways if way in _OTHER_WAYS), None)
    if other:
        _refuse(f"it is saved as {other}, which Buddy cannot turn into a picture for a model")
    turn = _turn_of(page, matrix)
    data = item.get_data()
    picture = _from_jpeg(item, data) if ways[-1:] in (["/DCTDecode"], ["/DCT"]) else _as_png(item, data)
    if len(picture) > MAX_PICTURE:
        _refuse(f"its picture is larger than {MAX_PICTURE / 1_000_000:.1f} MB")
    return picture, turn, "it also has text that nobody sees, such as recognised text" if unseen else ""


def _whole(thing: Any) -> Any:
    """What a reference leads to. Yes, no and nothing become Python's own, since pypdf's "no" counts as true."""
    found = thing.get_object() if hasattr(thing, "get_object") else thing
    kind = type(found).__name__
    return None if kind == "NullObject" else bool(found.value) if kind == "BooleanObject" else found


def _resource(page: Any, kind: str, name: Any) -> Any:
    """Something that the page uses by its name."""
    found = _whole(page.get("/Resources"))
    for step in (kind, name):
        found = _whole(found.get(step)) if hasattr(found, "get") else None
    if not hasattr(found, "get"):
        _refuse("it is damaged")
    return found


Matrix = tuple[float, float, float, float, float, float]
_NO_EFFECT = {b"w", b"J", b"j", b"M", b"d", b"ri", b"i",  # how lines are drawn
              b"g", b"G", b"rg", b"RG", b"k", b"K", b"cs", b"CS", b"sc", b"SC", b"scn", b"SCN",  # colours of what else is drawn
              b"BT", b"ET", b"Td", b"TD", b"Tm", b"T*", b"Tc", b"Tw", b"Tz", b"TL", b"Ts",  # where text would stand
              b"MP", b"DP", b"BMC", b"EMC"}
_PATHS = {b"re", b"m", b"l", b"c", b"v", b"y", b"h", b"W", b"W*", b"n"}
_OPERANDS = {b"q": 0, b"Q": 0, b"cm": 6, b"re": 4, b"n": 0, b"W": 0, b"W*": 0, b"gs": 1, b"BMC": 1, b"BDC": 2, b"EMC": 0, b"Tr": 1, b"Tf": 2,
             b"Tj": 1, b"TJ": 1, b"'": 1, b'"': 3, b"Do": 1}
_FONTS = {"/Type0", "/Type1", "/TrueType", "/MMType1"}  # not Type3: its letters are drawn in every mode
_PAINTS = {b"S", b"s", b"f", b"F", b"f*", b"B", b"B*", b"b", b"b*", b"sh", b"INLINE IMAGE"}
_HARMLESS_STATE = {"/Type", "/LW", "/LC", "/LJ", "/ML", "/D", "/RI", "/FL", "/SM", "/SA", "/OP", "/op", "/OPM"}
MAX_COMMANDS = 5_000_000  # bytes


def _only_drawing(page: Any) -> tuple[Any, Matrix, bool]:
    """The name and the place of the one picture on a page, and whether there is invisible text. Everything else is refused."""
    contents = page.get_contents()
    if contents is None:
        _refuse("it is empty")
    if len(contents.get_data()) > MAX_COMMANDS:
        _refuse("it is too large to be looked through")
    matrix: Matrix = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    mode, font = 0, None  # how letters are drawn
    saved: list[tuple[Matrix, int, Any]] = []
    path: list[tuple[float, ...]] | None = []  # the corners of rectangles; None for any other form
    clip = False
    found: list[tuple[Any, Matrix]] = []
    unseen = False
    for operands, command in contents.operations:
        if len(operands) != _OPERANDS.get(command, len(operands)):
            _refuse("it is damaged")
        if (path != [] or clip) and command not in _PATHS and command not in _PAINTS:
            _refuse("it is damaged")  # nothing else may stand inside a form
        if command == b"q":
            saved.append((matrix, mode, font))
        elif command == b"Q":
            if not saved:
                _refuse("it is damaged")
            matrix, mode, font = saved.pop()
        elif command == b"cm":
            matrix = _times(_numbers(operands, 6), matrix)
        elif command == b"re":
            x, y, width, height = _numbers(operands, 4)
            if path is not None:
                path.append((x, y, x + width, y + height))
        elif command in (b"m", b"l", b"c", b"v", b"y", b"h"):
            path = None
        elif command in (b"W", b"W*"):
            clip = True
        elif command == b"n":
            if clip and (path is None or len(path) != 1 or not _covers(page, path[0], matrix)):
                _refuse("a part of it is cut off")
            path, clip = [], False
        elif command == b"gs":
            _check_state(_resource(page, "/ExtGState", operands[0]))
        elif command == b"BDC":
            if str(operands[0]) == "/OC":
                _refuse("it has layers that can be hidden")
        elif command == b"Tr":
            mode = _numbers(operands, 1)[0]
            if mode not in range(8):
                _refuse("it is damaged")
        elif command == b"Tf":
            font = operands[0]
        elif command in (b"Tj", b"TJ", b"'", b'"'):
            if mode != 3 or font is None or _whole(_resource(page, "/Font", font).get("/Subtype")) not in _FONTS:
                _refuse("it has text or drawings beside the picture. Read its text instead")
            unseen = True
        elif command == b"Do":
            found.append((operands[0], matrix))
            if len(found) > 1:
                _refuse("it is put together from several pictures")
        elif command in _PAINTS:
            _refuse("it has text or drawings beside the picture. Read its text instead")
        elif command not in _NO_EFFECT:
            _refuse("it is put together in a way that Buddy does not follow")
    if not found:
        _refuse("it holds no picture of its own that Buddy could take out")
    return *found[0], unseen


def _numbers(operands: Any, count: int) -> tuple[float, ...]:
    numbers = tuple(float(value) for value in operands)
    if len(numbers) != count or not all(abs(number) < 1e7 for number in numbers):
        _refuse("it is damaged")
    return numbers


def _times(first: tuple[float, ...], second: tuple[float, ...]) -> Matrix:
    a, b, c, d, e, f = first
    g, h, i, j, k, m = second
    return a * g + b * i, a * h + b * j, c * g + d * i, c * h + d * j, e * g + f * i + k, e * h + f * j + m


def _check_state(state: Any) -> None:
    for key, value in state.items():
        value = _whole(value)
        if key in _HARMLESS_STATE or key in ("/ca", "/CA") and float(value) == 1 or key == "/SMask" and value == "/None" \
                or key == "/BM" and value in ("/Normal", "/Compatible") or key == "/AIS" and not value:
            continue
        _refuse("its picture is partly transparent, or mixed with something else")


def _box_of(page: Any) -> tuple[float, float, float, float]:
    """What a person sees of the page."""
    crop, media = ([float(value) for value in box] for box in (page.cropbox, page.mediabox))
    sides = [sorted((box[0], box[2])) + sorted((box[1], box[3])) for box in (crop, media)]
    left, right, low, high = (max(sides[0][0], sides[1][0]), min(sides[0][1], sides[1][1]), max(sides[0][2], sides[1][2]), min(sides[0][3], sides[1][3]))
    if not (right - left > 1 and high - low > 1):
        _refuse("it is damaged")
    return left, low, right, high


def _covers(page: Any, corners: tuple[float, ...], matrix: Matrix) -> bool:
    """Whether a rectangle holds everything that a person sees of the page."""
    a, b, c, d, e, f = matrix
    if not (b == c == 0 or a == d == 0):
        return False
    points = [(a * x + c * y + e, b * x + d * y + f) for x, y in ((corners[0], corners[1]), (corners[2], corners[3]))]
    left, low, right, high = _box_of(page)
    room_x, room_y = 0.02 * (right - left), 0.02 * (high - low)
    return min(point[0] for point in points) <= left + room_x and max(point[0] for point in points) >= right - room_x \
        and min(point[1] for point in points) <= low + room_y and max(point[1] for point in points) >= high - room_y


def _turn_of(page: Any, matrix: Matrix) -> int:
    """Quarter turns to the right that make the picture stand as on the page. Refuses pictures that do not fill it."""
    a, b, c, d, e, f = matrix
    size = max(map(abs, (a, b, c, d)))
    if max(abs(b), abs(c)) < 0.005 * size:
        turn = 0 if a > 0 and d > 0 else 180 if a < 0 and d < 0 else None
    elif max(abs(a), abs(d)) < 0.005 * size:
        turn = 90 if b < 0 < c else 270 if c < 0 < b else None
    else:
        turn = _refuse("its picture stands at an angle")
    if turn is None:
        _refuse("its picture is mirrored")
    xs, ys = (e, e + a, e + c, e + a + c), (f, f + b, f + d, f + b + d)
    left, low, right, high = _box_of(page)
    wide, tall = right - left, high - low
    inside = max(min(xs) - left, right - max(xs)) / wide, max(min(ys) - low, high - max(ys)) / tall
    outside = max(left - min(xs), max(xs) - right) / wide, max(low - min(ys), max(ys) - high) / tall
    if max(inside) > 0.05:
        _refuse("its picture does not fill the page")
    if max(outside) > 0.02:
        _refuse("a part of it is cut off")
    whole = _whole(page.get("/Rotate"))
    whole = 0 if whole is None else int(whole)
    if whole % 90:
        _refuse("it is damaged")
    return (turn + whole) % 360


def _from_jpeg(item: Any, data: bytes) -> bytes:
    """A JPEG that is shown as it is. The PDF could say that its colours mean something else."""
    made, width, height, parts = _clean_jpeg(data)
    space, palette = _color_space(item.get("/ColorSpace"))
    settings = _whole(item.get("/DecodeParms"))
    if palette or settings is not None or int(_whole(item.get("/BitsPerComponent", 8))) != 8 or not _usual_order(item, 3 if space == "/DeviceRGB" else 1):
        _unusual()
    if parts != (3 if space == "/DeviceRGB" else 1) or (width, height) != (int(item["/Width"]), int(item["/Height"])):
        _refuse("its picture is damaged")
    return made


def _usual_order(item: Any, parts: int) -> bool:
    order = _whole(item.get("/Decode"))
    return order is None or [float(value) for value in order] == [0.0, 1.0] * parts


_ENTROPY_END = re.compile(rb"\xff[^\x00\xd0-\xd7\xff]")


def _clean_jpeg(data: bytes) -> tuple[bytes, int, int, int]:
    """Only what is needed to draw the picture, with its width, height and number of colours.

    What a camera or a program adds goes, wherever it stands: the place, thumbnails, comments, and a second picture behind.
    """
    def damaged() -> Any:
        return _refuse("its picture is damaged")

    if data[:2] != b"\xff\xd8":
        damaged()
    kept: list[bytes] = [b"\xff\xd8"]
    at, frame, scans = 2, None, 0
    jfif, transform = False, None
    while True:
        while data[at:at + 2] == b"\xff\xff":
            at += 1
        kind = data[at + 1] if data[at:at + 1] == b"\xff" and at + 1 < len(data) else damaged()
        if kind == 0xD9:
            break
        length = int.from_bytes(data[at + 2:at + 4], "big")
        part = data[at + 4:at + 2 + length]
        if length < 2 or len(part) != length - 2 or kind in range(0xD0, 0xD9) or kind in (0x00, 0x01, 0xDC, 0xDE, 0xDF):
            damaged()
        at += 2 + length
        if kind in (0xC0, 0xC1, 0xC2):
            if frame is not None or len(part) < 6 or len(part) != 6 + 3 * part[5]:
                damaged()
            if part[0] != 8 or part[5] not in (1, 3):
                _unusual()
            frame = int.from_bytes(part[3:5], "big"), int.from_bytes(part[1:3], "big"), part[5]
            _check_size(frame[0], frame[1])
        elif kind in range(0xC3, 0xD0) and kind != 0xC4:
            _refuse("its picture is a kind of JPEG that few programs read")
        elif kind == 0xE0 and part[:5] == b"JFIF\0":
            jfif = True
            continue
        elif kind == 0xEE and part[:5] == b"Adobe" and len(part) >= 12:
            transform = part[11]
            if transform > 1:
                _unusual()
            continue
        elif kind in (0xC4, 0xDB):
            _check_tables(kind, part) or damaged()
        elif kind == 0xDD:
            len(part) == 2 or damaged()
        elif kind != 0xDA:
            continue  # names of cameras, places, thumbnails, comments
        kept.append(bytes((0xFF, kind)) + (len(part) + 2).to_bytes(2, "big") + part)
        if kind == 0xDA:
            if frame is None or not part or len(part) != 4 + 2 * part[0]:
                damaged()
            scans += 1
            end = _ENTROPY_END.search(data, at) or damaged()
            kept.append(data[at:end.start()].rstrip(b"\xff"))
            at = end.start()
    if frame is None or not scans:
        damaged()
    if jfif:  # these two say how the colours are saved
        kept.insert(1, b"\xff\xe0\0\x10JFIF\0\1\1\0\0\1\0\1\0\0")
    if transform is not None:
        kept.insert(1 + jfif, b"\xff\xee\0\x0eAdobe\0\x64\0\0\0\0" + bytes((transform,)))
    return b"".join(kept) + b"\xff\xd9", *frame


def _check_tables(kind: int, part: bytes) -> bool:
    """Whether a part holds whole tables and nothing else."""
    at = 0
    while at < len(part):
        if kind == 0xDB:
            at += 129 if part[at] >> 4 else 65
        else:
            at += 17 + sum(part[at + 1:at + 17])
    return at == len(part) and at > 0


def _check_size(width: int, height: int) -> None:
    if not (0 < width <= MAX_SIDE and 0 < height <= MAX_SIDE):
        raise _NoPicture(f"its picture has {width:,} by {height:,} points, which is more than models take")


def _as_png(item: Any, data: bytes) -> bytes:
    """A picture that the PDF holds point by point."""
    width, height = int(item.get("/Width", 0)), int(item.get("/Height", 0))
    if width <= 0 or height <= 0:
        raise _NoPicture("its picture is damaged")
    depth = int(_whole(item.get("/BitsPerComponent", 8)))
    space, palette = _color_space(item.get("/ColorSpace"))
    parts = 3 if space == "/DeviceRGB" else 1
    if depth not in (1, 2, 4, 8) or parts == 3 and depth != 8:
        _refuse("its picture uses an unusual number of colours")
    row = (width * depth * parts + 7) // 8
    if len(data) < row * height or row * height > MAX_RAW:
        raise _NoPicture("its picture is damaged" if len(data) < row * height else "its picture is too large")
    data = data[:row * height]
    if palette:
        if len(palette) // 3 > 2 ** depth or depth == 8 and max(data) >= len(palette) // 3 or item.get("/Decode") is not None:
            _unusual()
    elif not _usual_order(item, parts):
        if parts != 1 or [float(value) for value in _whole(item["/Decode"])] != [1.0, 0.0]:
            _unusual()
        data = data.translate(bytes(range(255, -1, -1)))
    rows = [data[start:start + row] for start in range(0, row * height, row)]
    while True:
        png = _png(width, height, depth, 3 if palette else 2 if parts == 3 else 0, palette, rows)
        if len(png) <= MAX_PICTURE and max(width, height) <= MAX_SIDE:
            return png
        if depth != 8 or palette or min(width, height) < 200:
            _check_size(width, height)
            return png
        width, height, rows = width // 2, height // 2, rows[:height // 2 * 2:2]  # every second point is enough to read by
        rows = [_half(line, parts, width) for line in rows]


def _half(line: bytes, parts: int, width: int) -> bytes:
    made = bytearray(width * parts)
    for part in range(parts):
        made[part::parts] = line[part::2 * parts][:width]
    return bytes(made)


def _color_space(space: Any) -> tuple[str, bytes]:
    """Grey or red, green and blue, and the colours of a palette, if there is one."""
    space = _whole(space)
    if isinstance(space, list) and space:
        name = str(_whole(space[0]))
        if name == "/ICCBased":
            return {1: "/DeviceGray", 3: "/DeviceRGB"}.get(_whole(_whole(space[1]).get("/N")), "") or _unusual(), b""
        if name in ("/CalGray", "/CalRGB"):
            return "/DeviceGray" if name == "/CalGray" else "/DeviceRGB", b""
        if name in ("/Indexed", "/I"):
            table, last, base = _whole(space[3]), int(_whole(space[2])), _whole(space[1])
            if isinstance(base, list) and base and str(_whole(base[0])) in ("/Indexed", "/I"):
                _unusual()
            table = table.get_data() if hasattr(table, "get_data") else getattr(table, "original_bytes", b"")
            grey = _color_space(base)[0] == "/DeviceGray"
            if not 0 <= last <= 255 or len(table) != (last + 1) * (1 if grey else 3):
                _refuse("its picture is damaged")
            return "/DeviceGray", bytes(value for value in table for _ in range(3)) if grey else table
        _unusual()
    known = {"/DeviceGray": "/DeviceGray", "/G": "/DeviceGray", "/DeviceRGB": "/DeviceRGB", "/RGB": "/DeviceRGB"}.get(str(space))
    return known or _unusual(), b""


def _unusual() -> Any:
    raise _NoPicture("its picture uses the colours of printing presses (CMYK) or another unusual form")


def _png(width: int, height: int, depth: int, kind: int, palette: bytes, rows: list[bytes]) -> bytes:
    def part(name: bytes, content: bytes) -> bytes:
        return len(content).to_bytes(4, "big") + name + content + zlib.crc32(name + content).to_bytes(4, "big")

    head = width.to_bytes(4, "big") + height.to_bytes(4, "big") + bytes((depth, kind, 0, 0, 0))
    packer = zlib.compressobj(6)
    points = b"".join([*(packer.compress(b"\0" + row) for row in rows), packer.flush()])
    return b"\x89PNG\r\n\x1a\n" + part(b"IHDR", head) + (part(b"PLTE", palette) if palette else b"") + part(b"IDAT", points) + part(b"IEND", b"")


# --- The child process -------------------------------------------------------


def read(data: bytes, name: str, out: Output) -> None:
    """Choose the reader by the content, and by the name only where the content does not say."""
    ending = name.rpartition(".")[2].lower()
    if data.startswith((b"PK\x03\x04", b"PK\x05\x06")):
        return read_office(data, out)
    if b"%PDF-" in data[:1024]:
        return read_pdf(data, out)
    if data.lstrip()[:5] == b"{\\rtf":
        return read_rtf(data, out)
    if data.startswith(b"\xd0\xcf\x11\xe0"):
        raise DocumentError("This is an older Office file (such as .doc, .xls or .msg), or one with a password. Buddy "
                            "cannot read it. Save it in the present format, without a password.")
    if ending in ("csv", "tsv"):
        return read_csv(data, out)
    if ending == "eml":
        return read_mail(data, out)
    if not data:
        raise DocumentError("The file is empty.")
    raise DocumentError("Buddy cannot read this kind of document. It reads PDF, DOCX, XLSX, PPTX, RTF, CSV and EML. For "
                        "plain text, use read_file.")


def child() -> None:
    """Standard input: what to do in one line of JSON, then the document. Standard output: JSON, one value per line."""
    def send(value: dict[str, Any]) -> None:
        # Not escaped to ASCII: that makes twelve characters of one emoji, and long documents would not fit.
        sys.stdout.buffer.write(json.dumps(value, ensure_ascii=False).encode("utf-8", "replace") + b"\n")
        sys.stdout.buffer.flush()

    task = json.loads(sys.stdin.buffer.readline())
    out = Output(send)
    try:
        data = sys.stdin.buffer.read()
        if "pictures" in task:
            return send({"done": True, "pages": read_pictures(data, *task["pictures"], send)})
        try:
            read(data, task["name"], out)
        except _Full:
            out.note(f"The document is longer. Only the first {MAX_TEXT:,} characters were read.")
        out.flush()
        send({"done": True, "kind": out.kind, "notes": out.notes, "without_text": out.without_text})
    except DocumentError as exc:
        out.flush()
        send({"error": str(exc)})
    except MemoryError:
        out = None  # type: ignore[assignment]
        send({"error": "The document needs more memory than Buddy allows for one document, so it was not read."})
    except RecursionError:
        send({"error": "The document is nested too deeply, so it was not read."})
    except Exception as exc:
        send({"error": f"The document is damaged and cannot be read ({type(exc).__name__})."})
