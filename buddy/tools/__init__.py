"""The tools an agent can call, and the text helpers that they share."""

from __future__ import annotations

import difflib
import hashlib
import re
import unicodedata
from collections.abc import Iterator
from dataclasses import replace
from importlib import import_module
from typing import TYPE_CHECKING, Any, Callable

from ..types import Risk, RuleOffer, Tool, ToolContext

if TYPE_CHECKING:
    from ..config import Config

_ALWAYS = ("files", "documents", "notes", "agents", "groups", "schedules", "skills", "history")

# Characters that show nothing although Unicode does not class them as invisible.
_BLANK = {0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x2800, 0x3164, 0xFFA0, 0xFFFC}
_HIDDEN_KINDS = {"Cc", "Cf", "Cn", "Co", "Cs", "Zl", "Zp"}


def build_tools(config: Config) -> dict[str, Tool]:
    """Every tool that the config enables, by name."""
    names = list(_ALWAYS)
    names += [name for name in ("shell", "browser", "desktop") if getattr(config, name).enabled]
    if getattr(getattr(config, "self_edit", None), "enabled", True):
        names.append("selfedit")
    found: dict[str, Tool] = {}
    for name in names:
        try:
            module = import_module(f".{name}", __name__)
        except ModuleNotFoundError as exc:
            if name == "selfedit" and exc.name == f"{__name__}.selfedit":
                continue  # this copy of Buddy comes without it
            raise
        for tool in module.tools(config):
            if tool.name in found:
                raise ValueError(f"Two tools are named {tool.name}.")
            found[tool.name] = _with_safe_card(tool)
    return found


# What a person approves is shown exactly as it will run. The one exception is a saved secret, because cards are
# stored. It is replaced by a mark, the card says so in its first line, and no standing rule is offered.


def _with_safe_card(tool: Tool) -> Tool:
    def summary(args: dict[str, Any], ctx: ToolContext) -> str:
        return _hide(ctx, tool.summary(args, ctx))

    def detail(args: dict[str, Any], ctx: ToolContext) -> str:
        assert tool.detail is not None
        return card_text(ctx, tool.detail(args, ctx), summary(args, ctx))

    def offers(args: dict[str, Any], ctx: ToolContext) -> list[RuleOffer]:
        assert tool.offers is not None
        found = tool.offers(args, ctx)
        if not found or ctx.audit is None:
            return found
        shown = [summary(args, ctx), detail(args, ctx) if tool.detail else ""]
        shown += [_hide(ctx, text) for offer in found for text in (offer.value, offer.label)]
        return [] if any(_mark(ctx) in text for text in shown) else found

    def forbid(args: dict[str, Any], ctx: ToolContext) -> str | None:
        if ctx.audit is not None and any(ctx.audit.mask_secrets(text) != text for text in _texts(args)):
            return ("This call contains Buddy's API key, so it does not run. Leave the key out: Buddy adds it to its "
                    "own requests by itself.")
        return tool.forbid(args, ctx) if tool.forbid else None

    return replace(tool, summary=summary, detail=detail if tool.detail else None,
                   offers=offers if tool.offers else None, forbid=forbid)


def _texts(value: Any) -> Iterator[str]:
    """Every text in the arguments, the names of fields included."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for name, item in value.items():
            yield from _texts(name)
            yield from _texts(item)
    elif isinstance(value, list):
        for item in value:
            yield from _texts(item)


MARKS = re.compile(r"\[redacted\]|\[secret [0-9a-f]{8} hidden by Buddy\]")  # what Buddy shows in place of a secret


def _mark(ctx: ToolContext) -> str:
    """Stands for a hidden secret. The call's id did not exist when the model wrote the call, so it cannot know this."""
    return f"[secret {hashlib.sha256(f'card {ctx.call_id}'.encode()).hexdigest()[:8]} hidden by Buddy]"


def _hide(ctx: ToolContext, text: str) -> str:
    return text if ctx.audit is None else ctx.audit.mask_secrets(text, _mark(ctx))


def card_text(ctx: ToolContext, text: str, summary: str = "") -> str:
    """Text for a card, exact except for saved secrets. If one was hidden, the first line says so."""
    text = _hide(ctx, text)
    count = text.count(_mark(ctx))
    if not count and _mark(ctx) not in summary:
        return text
    where = f"{count} time{'' if count == 1 else 's'} below" if count else "in the title"
    return (f"Buddy hid a saved secret, such as the API key, {where}. Only {_mark(ctx)} stands for it. "
            f"Everything else is shown exactly.\n{text}")


def card_line(ctx: ToolContext, text: str, limit: int = 160) -> str:
    """``visible_line`` for a card. Secrets are replaced before the cut, and a mark is never cut in two."""
    text, mark = _hide(ctx, text), _mark(ctx)
    line = visible_line(text, len(visible(text)) * 3 + 1)
    at = line.find(mark, max(0, limit - len(mark) + 1))
    return visible_line(text, at + len(mark) if 0 <= at < limit else limit)


def parameters(required: tuple[str, ...] = (), **properties: dict[str, Any]) -> dict[str, Any]:
    """A JSON Schema for tool arguments that refuses unknown names."""
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


def always(risk: Risk) -> Callable[[dict[str, Any], ToolContext], Risk]:
    return lambda _args, _ctx: risk


# --- Text for the approval card ----------------------------------------------


def visible(text: str) -> str:
    """Show characters that a reader could not see, or that reorder the text around them, as [U+202E].

    Line breaks and tabs stay. A carriage return stays only as a part of a line break.
    """
    text = str(text).replace("\r\n", "\n")
    if text.isascii() and text.replace("\n", "").replace("\t", "").isprintable():
        return text
    return "".join(f"[U+{ord(char):04X}]" if _is_hidden(char) else char for char in text)


def _is_hidden(char: str) -> bool:
    if " " <= char <= "~" or char in "\n\t":
        return False
    code, kind = ord(char), unicodedata.category(char)
    return (kind in _HIDDEN_KINDS or kind == "Zs" or code in _BLANK
            or 0xFE00 <= code <= 0xFE0F or 0xE0100 <= code <= 0xE01EF or 0x180B <= code <= 0x180F)


_BREAKS = re.compile(r"[\r\n\v\f\x1c-\x1e\x85\u2028\u2029]+")


def one_line(text: str) -> str:
    """A title as it is saved: every line break is a space."""
    return _BREAKS.sub(" ", text)


def quoted(text: str, room: int) -> str:
    """Words of another Buddy or of a subtask for the model, cut to ``room``. Each line gets a mark, so that nothing in them can pass for
    a head that the tool wrote, such as that of the next message or task."""
    text = "\n".join(f"| {line}" for line in text.splitlines())
    return text if len(text) <= room else f"{text[:room]}\n[... {len(text) - room:,} more characters]"


def plain_tag(text: str) -> str:
    """A tag as it is saved: one line, and nothing in it that nobody can see."""
    return " ".join("".join(" " if char.isspace() else "" if _is_hidden(char) else char for char in text).split())


def visible_line(text: str, limit: int = 160) -> str:
    """The same for a one-line summary: line breaks become a mark, and a long text says that it goes on."""
    line = visible(text).replace("\n", " ⏎ ").replace("\t", " ").strip()
    return line if len(line) <= limit else line[:limit] + f"... ({len(line) - limit} more characters)"


def clean_line(ctx: ToolContext, text: str, limit: int = 160) -> str:
    """``visible_line`` for the model, not for cards. Redacted before the cut, which could hide a key's shape."""
    return visible_line(ctx.audit.redact(text), limit)


def hidden_warning(*texts: str) -> str:
    """A line for the approval card when any text holds hidden characters, else nothing."""
    if all(visible(text) == text.replace("\r\n", "\n") for text in texts):
        return ""
    return "Warning: the text contains invisible or direction-changing characters. They are shown as [U+....].\n"


_DIFF_WORK = 4_000_000  # lines times lines; above this a plain listing replaces the diff search
_REMOVED_SHOWN = 1000


def _lines(text: str) -> list[str]:
    parts = text.split("\n")
    lines = [part + "\n" for part in parts[:-1]]
    return lines + [parts[-1]] if parts[-1] else lines


def text_diff(old: str, new: str) -> str:
    """A unified diff. Every added line is always there. Hidden characters are made visible."""
    before, after = _lines(old), _lines(new)
    if before == after:
        return "(no change)"
    start = 0
    while start < min(len(before), len(after)) and before[start] == after[start]:
        start += 1
    end = 0
    while end < min(len(before), len(after)) - start and before[-1 - end] == after[-1 - end]:
        end += 1
    if (len(before) - start - end) * (len(after) - start - end) <= _DIFF_WORK:
        low, high = max(0, start - 3), max(0, end - 3)
        body = list(difflib.unified_diff(before[low:len(before) - high], after[low:len(after) - high], n=3))[2:]
        body = [_moved_hunk(line, low) for line in body]
    else:
        removed = [f"-{line}" for line in before[start:len(before) - end]]
        if len(removed) > 2 * _REMOVED_SHOWN:
            dropped = len(removed) - 2 * _REMOVED_SHOWN
            removed[_REMOVED_SHOWN:-_REMOVED_SHOWN] = [f"[... {dropped:,} more removed lines are not shown ...]\n"]
        added = [f"+{line}" for line in after[start:len(after) - end]]
        body = [f"@@ -{start + 1},{len(before) - start - end} +{start + 1},{len(added)} @@\n", *removed, *added]
    text = "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in body)
    return "--- current\n+++ new\n" + visible(text)


def _moved_hunk(line: str, offset: int) -> str:
    """Hunk headers count from the part that was compared. Shift them to real line numbers."""
    if not line.startswith("@@") or not offset:
        return line
    _, first, second, _ = line.split(" ", 3)

    def shift(part: str) -> str:
        number, comma, count = part[1:].partition(",")
        return f"{part[0]}{int(number) + offset}{comma}{count}"

    return f"@@ {shift(first)} {shift(second)} @@\n"
