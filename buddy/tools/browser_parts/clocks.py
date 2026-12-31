"""Telling a clock that moved from a time that was changed."""

from __future__ import annotations

import re
import time
from typing import Sequence


TIME_TEXT = re.compile(
    r"\b(?P<h>\d{1,2}):(?P<m>\d{2})(?::(?P<s>\d{2}))?\b"
    r"|\b(?P<n>\d+)\s*(?P<u>s|sec|secs|seconds?|saniye|sn|m|min|mins|minutes?|dakika|dk|h|hours?|saat|days?|gün)\s+(?:ago|once|önce)\b"
    r"|\b(?P<now>just now|az önce|şimdi)\b", re.IGNORECASE)
_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 60, "g": 86400}


def _unit(name: str) -> int:
    name = name.lower()
    return 3600 if name == "saat" else 86400 if name.startswith("day") else _UNITS[name[0]]


def clock_moved(before: str, after: str, passed: float, trend: int) -> bool:
    """True when only times differ and each moved by about the ``passed`` seconds.

    ``trend`` is 1 or -1 when Buddy watched this text count up or down second by second. Without that, the new
    time must also be one that a clock could show now, or an appointment could pass for a clock.
    """
    if TIME_TEXT.sub("#", before) != TIME_TEXT.sub("#", after):
        return False
    pairs = list(zip(TIME_TEXT.finditer(before), TIME_TEXT.finditer(after)))
    return bool(pairs) and all(old[0] == new[0] or _time_moved(old, new, passed, trend) for old, new in pairs)


def _time_moved(old: re.Match[str], new: re.Match[str], passed: float, trend: int) -> bool:
    if (old["h"] is None) != (new["h"] is None):
        return False
    if old["h"] is None:  # "5 seconds ago"
        (first, unit), (second, new_unit) = ((0, 1) if m["now"] else (int(m["n"]) * _unit(m["u"]), _unit(m["u"])) for m in (old, new))
        return -3 <= second - first <= passed + max(unit, new_unit, 60 if old["now"] else 1) + 3 and second - first >= passed - max(unit, new_unit) - 3
    if (old["s"] is None) != (new["s"] is None):
        return False
    seconds = old["s"] is not None
    if trend:
        moved = _signed_step(old, new)
        return moved * trend >= 0 and abs(abs(moved) - passed) <= 3
    first, second = (int(m["h"]) * 3600 + int(m["m"]) * 60 + int(m["s"] or 0) for m in (old, new))
    moved = (second - first) % 86400
    if int(old["h"]) <= 12 and int(new["h"]) <= 12:
        moved %= 43200  # 12:59 to 1:00
    return abs(moved - passed) <= (3 if seconds else 63) and _is_now(int(new["m"]))


def _signed_step(old: re.Match[str], new: re.Match[str]) -> int:
    """Seconds between two times. Without a third number they are read as minutes and seconds."""
    scale = (3600, 60, 1) if old["s"] is not None else (60, 1, 0)
    first, second = (int(m["h"]) * scale[0] + int(m["m"]) * scale[1] + int(m["s"] or 0) * scale[2] for m in (old, new))
    return (second - first + 43200) % 86400 - 43200


def trend_of(history: Sequence[tuple[float, str | None]]) -> int:
    """1 or -1 when a text counted up or down with the seconds each time it changed, else 0."""
    signs: set[int] = set()
    steps, seconds = 0, False
    since, last = history[0]
    for at, text in history[1:]:
        if text == last:
            continue
        old, new = TIME_TEXT.search(last or ""), TIME_TEXT.search(text or "")
        if not old or not new or old["h"] is None or new["h"] is None or (old["s"] is None) != (new["s"] is None):
            return 0
        moved = _signed_step(old, new)
        if abs(abs(moved) - (at - since)) > 1.6:
            return 0
        signs.add(1 if moved > 0 else -1)
        steps, seconds, since, last = steps + 1, new["s"] is not None, at, text
    return signs.pop() if len(signs) == 1 and steps >= (1 if seconds else 2) else 0


def _is_now(minute: int) -> bool:
    """True when a clock could show this minute now, in any time zone."""
    return min((minute - time.localtime().tm_min) % 15, (time.localtime().tm_min - minute) % 15) <= 1
