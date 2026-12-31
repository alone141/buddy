"""The list of steps that a recording makes: what the user reads, and what the model gets.

A step keeps the words of the page as they were. Only when a line is made are they covered, and then in this order: saved
keys, every word that the user typed, longer numbers and codes, and last the cut. A cut before that could hide a repetition.
The rules are simple on purpose. They cover too much rather than too little, and the user can give things back.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import threading
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Callable, Collection, Mapping
from urllib.parse import unquote

from .errors import BrowserError
from .private import looks_like_card, private_field
from .text import clean, shorten, shown_url

MAX_STEPS, MAX_LABEL, MAX_TYPED, MAX_ADDRESS, MAX_NAME = 200, 100, 500, 300, 60
MAX_RAW = 5000
MAX_PAGES_IN_A_ROW = 3  # a page that goes from address to address by itself must not fill the list
KEY = "Clicks a key"
KEYS_APART = 10  # steps between two keys that have nothing to do with each other
BOXES = "Fills in several boxes for one character each. The text was not recorded, because it may be a code"
_PRIVATE_REASON = "because it may be private"
_ASKED_REASON = "because the page asked for a password at this address"

# So common that they say nothing about what was typed. Everything else is covered. No first name may stand here, so "can" and "will" do not.
_COMMON = frozenset("and the for with from you your are was not this that have ile icin bir cok daha olan olarak".split())
# What can follow a name of three letters in Turkish: "Adanın", "Adaya". Longer words cover everything that holds them anyway.
_ENDING = re.compile(r"n?[iu]n|[ny]?[iu]|[ny]?[ae]|[dt][ae]n?|y?l[ae]|l[ae]r[iu]?n?")
_WORD = re.compile(r"[^\W_]+")
_NUMBER = re.compile(r"\d(?:[\s.,'\-/]?\d){3,}")
_CODE = re.compile(r"\b(?=[\w-]*\d)(?=[\w-]*[A-Za-z])[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*\b")
# Whole expressions: "Veri girişi" is where data is entered, and no sign-in.
SIGN_IN_WORDS = re.compile(r"\b(?:sign|log)[\s-]?(?:in|on)\b(?!\s+(?:times?|reports?|history))|\boturum aç|\bgiriş yap|\b(?:kullanıcı|üye) girişi\b"
                           r"|\banmeld(?:en|ung)\b|\beinloggen\b|\bse connecter\b|\biniciar sesión\b", re.IGNORECASE)


_LETTERS = str.maketrans({"İ": "i", "I": "i", "ı": "i", "Ł": "l", "ł": "l", "Ø": "o", "ø": "o", "Đ": "d", "đ": "d", "Æ": "ae", "æ": "ae", "Œ": "oe", "œ": "oe"})


def fold(text: str) -> str:
    """One spelling for the same word: no capitals and no accents. Both Turkish letters i are one."""
    text = text.translate(_LETTERS).casefold()
    return "".join(char for char in unicodedata.normalize("NFKD", text) if not unicodedata.combining(char))


def _digits(number: str) -> str:
    """1500 for "1,500", "1.500" and "1.500,00"."""
    return re.sub(r"\D", "", re.sub(r"(?<=\d)[.,]\d\d$", "", number) if re.search(r"\d[.,]\d{3}[.,]\d\d$|^\d+[.,]\d\d$", number) else number)


def words_of(text: str) -> set[str]:
    """The words of three or more letters or digits that count when the page repeats them, and numbers without their separators."""
    text = unicodedata.normalize("NFC", text)
    german = text.casefold().replace("ä", "ae").replace("ö", "oe").replace("ü", "ue")  # addresses often have it this way
    found = {fold(word) for word in _WORD.findall(text) + _WORD.findall(german)} | {_digits(number) for number in _NUMBER.findall(text)}
    return {word for word in found if len(word) >= 3 and word not in _COMMON}


@dataclass
class Step:
    """One line. Its parts: "w" Buddy's own words, "p" words of the page, "a" an address, "t" what was typed, "c" what was chosen, "k" a single key."""

    id: int
    kind: str
    parts: list[tuple[str, str]] = field(default_factory=list)
    single: bool = False  # one character was typed: perhaps the first of several boxes for a code

    @property
    def typed(self) -> str | None:
        return next((text for sort, text in self.parts if sort == "t"), None)


def _tells_something(part: str) -> bool:
    """Whether a part of an address may be a code, a link to reset something, or about a person."""
    letters, digits = re.search(r"[A-Za-z]", part), re.findall(r"\d", part)
    return (len(digits) >= 4 or bool(digits and letters and len(part) >= 6 and not re.fullmatch(r"[a-z]+-?\d{1,3}(\.[a-z]+)?", part))
            or re.search(r"[A-Za-z0-9]{20,}", part) is not None or "@" in part or ";" in part)


def without_values(address: str) -> str:
    """A form can send what was typed as a part of the address, a code that was left out of the list included."""
    whole, _, query = address.split("#")[0].partition("?")
    host, slash, path = whole.partition("://")[2].partition("/")
    parts = ["(hidden)" if _tells_something(unquote(part)) else part for part in path.split("/")]  # a link to reset something, /verify/482913, a customer's number
    whole = whole.partition("://")[0] + "://" + host.rpartition("@")[2] + slash + "/".join(parts)
    names = ["=".join([part.split("=")[0], "..."]) if "=" in part else "..." for part in query.split("&")] if query else []
    return shown_url(whole) + ("?" + "&".join(names) if names else "")


class Lesson:
    """The steps of one recording. They stay in memory only. Any thread may read them."""

    def __init__(self, redact: Callable[[str], str]) -> None:
        self._redact = redact
        self._lock = threading.Lock()
        self.steps: list[Step] = []
        self.full = False
        self._page = ""
        self._late: Step | None = None
        self._salt = secrets.token_bytes(16)
        self._names: set[bytes] = set()  # marks of the words of a user name from a sign-in page, never the words

    # Recording

    def late(self, step_id: int, told: dict[str, Any]) -> None:
        """The answer that a field is ordinary came after the user had left it. Its step gets its text now, in its old place."""
        self._late = next((step for step in self.steps if step.id == step_id and step.kind == "private" and step.parts[-1][1].endswith(_PRIVATE_REASON)), None)
        try:
            if self._late is not None:
                self.event({**told, "do": "type"})
        finally:
            self._late = None

    def withhold_name(self, text: str) -> None:
        """A user name from a sign-in page is in no line, and stays covered where later pages greet the user with it."""
        self._names |= {self._mark(word) for word in words_of(text[:MAX_RAW])}

    def _mark(self, word: str) -> bytes:
        return hashlib.sha256(self._salt + word.encode()).digest()

    def _add(self, kind: str, *parts: tuple[str, str], single: bool = False) -> None:
        with self._lock:
            step = Step(0, kind, [(sort, clean(text)[:MAX_RAW] if sort in "pac" else text) for sort, text in parts], single)
            if self._late is not None:  # the text of a step that is in the list already
                self._late.kind, self._late.parts, self._late.single = step.kind, step.parts, step.single
                return
            last = self.steps[-1] if self.steps else None
            if last is not None and kind not in ("page", "click") and (last.kind, last.parts) == (step.kind, step.parts):
                return
            if kind == "page" and [item.kind for item in self.steps[-MAX_PAGES_IN_A_ROW:]] == ["page"] * MAX_PAGES_IN_A_ROW:
                self.steps[-1].parts = step.parts
                return
            if len(self.steps) >= MAX_STEPS:
                self.full = True
                return
            step.id = len(self.steps) + 1
            self.steps.append(step)

    def page(self, address: str, title: str) -> None:
        shown = without_values(address)
        if shown != self._page:
            self._page = shown
            self._add("page", *([("w", "Opens "), ("a", shown)] if not self.steps else [("w", 'Now sees the page "'), ("p", title), ("w", '" at '), ("a", shown)]))

    def event(self, told: dict[str, Any], signing_in: str = "") -> None:
        """``signing_in``: "now" when a password field can be seen, "before" when one was seen at this address, else empty."""
        what, label, under, kind = told.get("do"), clean(told.get("label") or ""), clean(told.get("under") or ""), clean(told.get("kind") or "")
        name = [("w", f'{kind} "'), ("p", label), ("w", '"')] if label else [("w", f"{kind} without a label")]
        where = [("w", ' (under "'), ("p", under), ("w", '")')] if under and under != label else []
        if what == "click":
            if self._is_key(label, told):
                near = [step for step in self.steps[-KEYS_APART:] if step.parts[0] == ("w", KEY)]
                with self._lock:
                    for step in near:  # two keys close together may be a code, also with other clicks between them. Then nobody learns which
                        step.parts = [("w", KEY)]
                if not near or near[-1] is not self.steps[-1]:  # several in a row are one line. One alone may be a page of a list or a day, and can be given back
                    self._add("click", ("w", KEY), *([] if near or self._beside(told) or private_field({"texts": [under]}) else [("k", f"{kind} {label}".strip())]))
                return
            self._add("click", ("w", "Clicks "), *name, *where)
        elif what == "switch":
            self._add("switch", ("w", f"Turns {'on' if told.get('on') else 'off'} "), *name, *where)
        elif what == "file":
            self._add("file", ("w", "Chooses a file for "), *name, *where, ("w", ". Its name was not recorded"))
        elif what == "enter":
            self._add("enter", ("w", "Presses Enter in "), *name)
        elif what in ("type", "choose"):
            self._entry(what, told, label, under, name, where, signing_in)

    @staticmethod
    def _is_key(label: str, told: dict[str, Any]) -> bool:
        """A key of a keypad: one letter or digit, on any page, also with the small letters of a telephone below it."""
        bare = re.sub(r"[\W_]", "", label)
        return (len(bare) == 1 or re.fullmatch(r"\d[A-Za-z]{2,4}|(?:digit|number|key|tuş|rakam|sayı|ziffer|taste)\d", bare, re.IGNORECASE) is not None
                or (Lesson._beside(told) and len(label) <= 12 and re.fullmatch(r"\D*\d\D*", label) is not None))

    @staticmethod
    def _beside(told: dict[str, Any]) -> bool:
        """Whether a private field can be seen on the page."""
        return bool(told.get("signing")) or any(private_field(hints or {}) for hints in told.get("fields") or [])

    def _entry(self, what: str, told: dict[str, Any], label: str, under: str, name: list[tuple[str, str]], where: list[tuple[str, str]], signing_in: str) -> None:
        text = None if told.get("text") is None else str(told["text"])
        length = len((text or "").strip())
        if signing_in == "now" or (what == "type" and SIGN_IN_WORDS.search(under)):  # the first of two pages often asks only for the name
            self._add("private", ("w", "Signs in: fills in "), *name, ("w", ". The text was not recorded"))
        elif self._late is not None and length <= 1:
            return  # its neighbours may be the other digits of a code, so it stays left out
        elif what == "type" and length == 1 and self.steps and self.steps[-1].single:
            with self._lock:
                self.steps[-1].kind, self.steps[-1].parts = "private", [("w", BOXES)]
        elif signing_in or text is None or private_field(told.get("hints") or {}) or told.get("boxed") or self._doubtful(text, label):
            self._add("private", ("w", "Fills in "), *name, *where, ("w", f". The text was not recorded, {_ASKED_REASON if signing_in else _PRIVATE_REASON}"))
        elif not length:
            self._add("type", ("w", "Empties "), *name, *where)
        else:
            self._add(what, ("w", "Types " if what == "type" else "Chooses "), ("t" if what == "type" else "c", shorten(clean(text), MAX_TYPED)), ("w", " in "), *name, *where,
                      single=what == "type" and length == 1)

    def _doubtful(self, text: str, label: str) -> bool:
        plain = clean(text)
        return looks_like_card(plain) or self._redact(plain) != plain or (not label and re.fullmatch(r"\s*(?:\d[\s-]?){4,8}", text) is not None)

    # Making lines

    def _numbers(self) -> dict[str, int]:
        """The same text has the same number, so that the model sees where something comes again."""
        numbers: dict[str, int] = {}
        for step in self.steps:
            if step.typed is not None:
                numbers.setdefault(step.typed, len(numbers) + 1)
        return numbers

    def _cover(self, text: str, typed: Mapping[str, str]) -> str:
        """``typed``: a word that the user typed -> what stands for it."""
        long_ones = sorted((word for word in typed if len(word) >= 4), key=len, reverse=True)

        def instead(found: re.Match[str]) -> str:
            word = fold(found[0])
            if word in typed:
                return typed[word]
            if len(word) >= 3 and self._names and self._mark(word) in self._names:
                return "(name)"
            inside = next((other for other in long_ones if other in word or (len(word) >= 4 and word in other)), None)  # "adalovelace"
            if inside is None and len(word) > 3 and word[:3] in typed and word[:3].isalpha() and _ENDING.fullmatch(word[3:]):
                inside = word[:3]
            return typed[inside] if inside else found[0]

        text = _NUMBER.sub(lambda found: typed.get(_digits(found[0]), found[0]), unicodedata.normalize("NFC", text))
        text = _WORD.sub(instead, text)
        return re.sub(r"(\([^()]+\))(?:[^\w()]{0,3}\1)+", r"\1", text)

    def _page_words(self, text: str, typed: Mapping[str, str], numbers: bool) -> str:
        text = self._cover(self._redact(text), typed)
        if not numbers:
            text = _CODE.sub(lambda found: "(code)" if len(found[0]) >= 8 else found[0], _NUMBER.sub("(number)", text))
        return shorten(text, MAX_LABEL).replace('"', "'")

    def _part(self, sort: str, text: str, typed: Mapping[str, str], numbers: bool) -> str:
        """``numbers``: the user gives this line back as the page showed it."""
        if sort == "k":
            return f": {self._page_words(text, typed, True)}" if numbers else ""
        if sort == "a":  # the host stays as it is, or nobody would know where to go
            scheme, host, path = re.fullmatch(r"(\w+://)?([^/?]*)(.*)", self._redact(text), re.DOTALL).groups("")
            return shorten(scheme + host + self._cover(clean(unquote(path).replace("+", " ")), typed), MAX_ADDRESS)
        return self._page_words(text, typed, numbers) if sort in "pc" else text

    def _covers(self, use: Collection[int] = (), names: Mapping[int, str] | None = None) -> dict[str, str]:
        numbers, open_texts = self._numbers(), {step.typed for step in self.steps if step.id in use}
        named = {step.typed: names[step.id] for step in self.steps if names and step.id in names}
        covers: dict[str, str] = {}
        for text, number in numbers.items():
            if text not in open_texts:
                for word in words_of(text):
                    covers.setdefault(word, f"({named.get(text) or f'text {number}'})")
        for text in open_texts - {None}:  # what the user gives back is open everywhere
            for word in words_of(str(text)):
                covers.pop(word, None)
        return covers

    def rows(self) -> list[dict[str, Any]]:
        """For the user. ``typed`` is what he entered or chose. ``original`` is what the model gets when he gives this line back, if that is something else:
        with the words of the page that repeat what he typed, with longer numbers, or with the one key."""
        with self._lock:
            numbers, covers, rows = self._numbers(), self._covers(), []
            for step in self.steps:
                at = next((index for index, (sort, _text) in enumerate(step.parts) if sort in "tc"), len(step.parts))
                given_back = covers if step.typed is not None else {}
                line = lambda parts, open_ones=False: "".join(self._part(*part, given_back if open_ones else covers, open_ones) for part in parts)
                before, after = line(step.parts[:at]), line(step.parts[at + 1:])
                typed = step.parts[at][1].replace('"', "'") if at < len(step.parts) else None
                original = "".join((f'"{typed}"' if index == at else line([part], True)) for index, part in enumerate(step.parts))
                text = before + (f'"{typed}"' if typed is not None else "") + after
                rows.append({"id": step.id, "kind": step.kind, "before": before, "typed": typed, "after": after, "text": text, "original": original if original != text else None,
                             "placeholder": f"<text {numbers[step.typed]}>" if step.typed is not None else None})
            return rows

    def text(self, drop: Collection[int] = (), use: Collection[int] = (), names: Mapping[int, str] | None = None) -> str:
        """Exactly what the model gets. What the user typed is only in it where he said so in ``use``. For a step without typed text ``use`` means
        the words of this one line, as the page showed them."""
        named = {}
        for number, words in (names or {}).items():
            words = re.sub(r'[<>"()]', "", clean(words)).strip()
            if not 1 <= len(words) <= MAX_NAME:
                raise BrowserError(f"The name of a placeholder must have 1 to {MAX_NAME} characters.")
            named[int(number)] = words
        dropped, open_ones = set(map(int, drop)), set(map(int, use))
        with self._lock:
            known = {step.id: step for step in self.steps}
            if (dropped | open_ones | set(named)) - set(known) or open_ones & set(named) or any(known[number].typed is None for number in named):
                raise BrowserError("There is no such step, nothing was typed in it, or it has both its text and a name.")
            left = [step for step in self.steps if step.id not in dropped]
            if not left:
                raise BrowserError("No step is left.")
            numbers, covers = self._numbers(), self._covers(open_ones, named)
            called = {known[number].typed: words for number, words in named.items()}  # a name counts for the same text everywhere

            def shown(step: Step, sort: str, text: str) -> str:
                if sort == "t":
                    return f'''"{text.replace('"', "'")}"''' if step.id in open_ones else f"<{called.get(text) or f'text {numbers[text]}'}>"
                words = self._part(sort, text, {} if step.id in open_ones and step.typed is None else covers, step.id in open_ones)
                return f'"{words}"' if sort == "c" else words
            return "\n".join(f"{index}. " + "".join(shown(step, *part) for part in step.parts) for index, step in enumerate(left, 1))
