"""Notes that last beyond one task. Reading is free. Saving asks, because a note can mislead a later task."""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any, Callable

from ..store import Conflict, NotFound
from ..types import AskAgain, Note, Risk, RuleOffer, Tool, ToolContext, ToolResult
from . import always, card_line, clean_line, hidden_warning, one_line, parameters, plain_tag, text_diff, visible, visible_line
from .files import approved_state, state_line

if TYPE_CHECKING:
    from ..config import Config

MAX_BODY = 50_000
SNIPPET = 200
TAG = 60  # characters of a tag that the model gets
WHOLE = 10**6  # nothing is cut
_SHOWN = "Its title is also shown to every later task that it seems to fit, without being asked for."
_NOT_LOOKED = ("[Buddy: the user has not looked at this note yet. A task saved it by itself, and what it says may come from a page or "
               "a file that is wrong. Check it before you rely on it.]")


def _as_text(title: str, tags: list[str], body: str) -> str:
    return f"Title: {title}\nTags: {', '.join(tags) or 'none'}\n\n{body}"


def _note_text(note: Note) -> str:
    """For a card. An older note can hold line breaks in its title or a tag; they are shown as a mark."""
    return _as_text(visible_line(note.title, WHOLE), [visible_line(tag, WHOLE) for tag in note.tags], note.body)


def _tags(ctx: ToolContext, note: Note) -> str:
    """For the model: on one line, whatever an older note holds, so that no tag can pass for another note."""
    return ", ".join(clean_line(ctx, tag, TAG) for tag in note.tags)


def _reader(ctx: ToolContext) -> str | None:
    """Whose notes this task may see, beside those for everybody."""
    buddy = ctx.store.groups.of_task(ctx.task_id)
    return buddy.id if buddy else None


def _find(note_id: str, ctx: ToolContext) -> Note | None:
    note = ctx.store.get_note(note_id)
    return note if note is not None and note.buddy_id in (None, _reader(ctx)) else None


def _search(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    notes = ctx.store.search_notes(args.get("query") or "", args.get("limit") or 20, _reader(ctx))
    lines = [f"{note.id}  {'' if note.looked else '(not looked at) '}{clean_line(ctx, note.title)}" + (f"  [{_tags(ctx, note)}]" if note.tags else "")
             + f"\n    {clean_line(ctx, note.body, SNIPPET)}" for note in notes]
    if not all(note.looked for note in notes):
        lines.append('[Buddy: the user has not looked at the notes with "(not looked at)". Check what they say before you rely on it.]')
    return ToolResult("\n".join(lines) or "No note matches.")


def _read(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    note = _find(args["note_id"], ctx)
    if note is None:
        return ToolResult(f"There is no note {args['note_id']!r}.", is_error=True)
    text = f"Title: {clean_line(ctx, note.title, 1000)}\nTags: {_tags(ctx, note) or 'none'}\n\n{note.body}"
    return ToolResult(text if note.looked else f"{_NOT_LOOKED}\n{text}")


def _risk(args: dict[str, Any], ctx: ToolContext) -> Risk:
    """No rule covers what the user wrote, changed or kept. The store checks it once more when the tool runs."""
    note = _find(args["note_id"], ctx) if args.get("note_id") is not None else None
    return Risk.CONTROL if note is not None and note.own else Risk.WRITE


def _state(note: Note) -> str:
    """Identifies what a card shows of a note."""
    return "sha256:" + hashlib.sha256(json.dumps([note.title, note.tags, note.body, note.buddy_id]).encode()).hexdigest()


def _whose(note: Note) -> str:
    """For the card: whose text this is, and what the yes is good for."""
    whose = ("This is your text: you wrote, changed or kept this note. That is why Buddy asks, whatever you have allowed." if note.own else
             "A task saved this note, and you have seen it." if note.looked else "A task saved this note by itself. You have not looked at it yet.")
    return f"{whose}\n{state_line(_state(note))}"


def _seen(note: Note, ctx: ToolContext) -> dict[str, Any] | None:
    """What the user saw on the card, for the store to compare. None without a card. Raises Conflict if it is different by now."""
    state = approved_state(ctx)
    if state is not None and state != _state(note):
        raise Conflict("The note was changed after you approved this.")
    return None if state is None else {name: getattr(note, name) for name in ("title", "tags", "body", "buddy_id")}


def _forbid_missing(args: dict[str, Any], ctx: ToolContext) -> str | None:
    note_id = args.get("note_id")
    if note_id is not None and _find(note_id, ctx) is None:
        return f"There is no note {note_id!r}."
    if "title" in args and not one_line(args["title"]).strip():
        return "The title is empty."
    return None


def _new_text(args: dict[str, Any], old: Note | None) -> str:
    tags = args.get("tags")
    return _as_text(one_line(args["title"]), [visible_line(tag, WHOLE) for tag in old.tags] if old and tags is None else
                    [tag for tag in map(plain_tag, tags or ()) if tag], args["body"])  # as the store keeps them


def _save_detail(args: dict[str, Any], ctx: ToolContext) -> str:
    old = _find(args["note_id"], ctx) if args.get("note_id") is not None else None
    buddy = ctx.store.groups.of_task(ctx.task_id)
    own = buddy is not None and (old.buddy_id is not None if old else not args.get("for_everybody"))
    shown = f"Only {buddy.name} can read it. Its title is shown to {buddy.name} in every later task that it seems to fit." if own else (
        f"Every later task can read it. {_SHOWN}")
    new = _new_text(args, old)
    if old is None:
        return f"Save a new note. {shown}\n{hidden_warning(new)}\n{visible(new)}"
    return (f"Change the note {old.id}. {shown}\n{_whose(old)}\n{hidden_warning(new)}\n"
            + text_diff(_note_text(old), new))


def _touch(args: dict[str, Any], ctx: ToolContext, action: Callable[[Note], ToolResult]) -> ToolResult | AskAgain:
    """Change or delete a note, unless the user was there first. Then he sees the note as it is now, and decides."""
    try:
        note = _find(args["note_id"], ctx)
        if note is None:
            raise NotFound
        return action(note)
    except NotFound:
        return ToolResult(f"There is no note {args['note_id']!r}.", is_error=True)
    except Conflict as reason:
        return AskAgain(str(reason))


def _save(args: dict[str, Any], ctx: ToolContext) -> ToolResult | AskAgain:
    def change(old: Note) -> ToolResult:
        note = ctx.store.update_note(old.id, args["title"], args["body"], args.get("tags"), task_id=ctx.task_id, call_id=ctx.call_id,
                                     expect=_seen(old, ctx))
        return ToolResult(f"Changed note {note.id}.")

    if args.get("note_id") is not None:
        return _touch(args, ctx, change)
    note = ctx.store.add_note(args["title"], args["body"], args.get("tags") or [], task_id=ctx.task_id,
                              buddy_id=None if args.get("for_everybody") else _reader(ctx), call_id=ctx.call_id)
    return ToolResult(f"Saved note {note.id}.")


def _delete(args: dict[str, Any], ctx: ToolContext) -> ToolResult | AskAgain:
    def delete(note: Note) -> ToolResult:
        if not ctx.store.delete_note(note.id, task_id=ctx.task_id, call_id=ctx.call_id, expect=_seen(note, ctx)):
            raise NotFound
        return ToolResult(f"Deleted note {note.id}.")

    return _touch(args, ctx, delete)


def _delete_detail(args: dict[str, Any], ctx: ToolContext) -> str:
    note = _find(args["note_id"], ctx)
    return f"Delete this note for good. {_whose(note)}\n\n{visible(_note_text(note))}" if note else "Delete this note for good:\n\n(it no longer exists)"


def _delete_summary(args: dict[str, Any], ctx: ToolContext) -> str:
    note = _find(args["note_id"], ctx)
    return f"Delete the note {card_line(ctx, note.title if note else args['note_id'])}"


def tools(config: Config) -> list[Tool]:
    note_id = {"type": "string", "description": "The id that search_notes shows."}
    return [
        Tool("search_notes", "Find notes from earlier tasks. Without a query, the newest notes. \"(not looked at)\" marks what "
             "a task saved without the user having seen it.",
             parameters(query={"type": "string", "maxLength": 500},
                        limit={"type": "integer", "minimum": 1, "maximum": 50}),
             _search, always(Risk.READ),
             lambda args, ctx: f"Search the notes for {card_line(ctx, args.get('query') or 'all')}"),
        Tool("read_note", "Read a whole note.", parameters(("note_id",), note_id=note_id), _read, always(Risk.READ),
             lambda args, ctx: f"Read the note {card_line(ctx, args['note_id'])}"),
        Tool("save_note", "Save a note for later tasks, or change one when note_id is given.",
             parameters(("title", "body"), title={"type": "string", "minLength": 1, "maxLength": 200},
                        body={"type": "string", "maxLength": MAX_BODY},
                        tags={"type": "array", "maxItems": 20, "items": {"type": "string", "maxLength": 50}},
                        note_id=note_id,
                        for_everybody={"type": "boolean", "description": "For a new note of a Buddy: true if all tasks and Buddies "
                                       "should see it, not only this Buddy."}),
             _save, _risk,
             lambda args, ctx: ("Change" if args.get("note_id") is not None else "Save")
             + f" the note {card_line(ctx, args['title'])}",
             detail=_save_detail, forbid=_forbid_missing,
             offers=lambda args, ctx: [RuleOffer("save_note", "any", "", "Always allow saving and changing notes, but not yours")]),
        Tool("delete_note", "Delete a note for good.", parameters(("note_id",), note_id=note_id), _delete,
             _risk, _delete_summary, detail=_delete_detail, forbid=_forbid_missing),
    ]
