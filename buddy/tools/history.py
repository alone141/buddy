"""A look into earlier work. Short pieces of what was said there, never the output of a tool.

What a Buddy finds is its own: a named Buddy sees only its tasks, a group only its messages, and an ordinary task neither.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from ..types import Risk, Tool, ToolContext, ToolResult
from . import always, card_line, clean_line, parameters

if TYPE_CHECKING:
    from ..config import Config
    from ..types import SearchHit, SearchPlace, Task

MOST = 8


def _present(task: Task, ctx: ToolContext) -> list[str]:
    """This task with everything above and below it."""
    while task.parent_id is not None and (above := ctx.store.get_task(task.parent_id)) is not None:
        task = above
    return [task.id, *ctx.store.descendants(task.id)]


def _search(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    task = ctx.store.get_task(ctx.task_id)
    if task is None:
        return ToolResult("This task no longer exists.", is_error=True)
    if task.group_id is not None:
        kinds, among = ("group",), ("SELECT ?", (task.group_id,))
    else:
        present = _present(task, ctx)
        kinds, among = ("task",), ("SELECT id FROM tasks WHERE group_id IS NULL AND buddy_id IS ? AND id NOT IN "
                                   f"({','.join('?' * len(present))})", (task.buddy_id, *present))
    hits = ctx.store.finder.find(args["query"], MOST, kinds, among)
    if not hits:
        return ToolResult("Nothing in earlier work matches.")
    return ToolResult("Pieces of earlier work, perhaps out of date. Check what still matters.\n\n" + "\n\n".join(_shown(hit, ctx) for hit in hits))


def _shown(hit: SearchHit, ctx: ToolContext) -> str:
    return "\n".join([f"{_day(hit.at)}  {clean_line(ctx, hit.title)}",
                      *(f"  - {_who(hit, place)}: {clean_line(ctx, place.text, 300)}" for place in hit.places)])


def _who(hit: SearchHit, place: SearchPlace) -> str:
    if hit.kind == "group":
        return f"Message {place.n}, {place.who}"
    return "What was asked" if place.n == 1 else "The user" if place.who == "user" else "The answer"


def _day(at: float) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(at))


def tools(config: Config) -> list[Tool]:
    return [Tool("search_tasks", "Look for words in earlier tasks: what was asked and what was answered, with dates. Use it when the user "
                 "refers to earlier work, or when knowing how it went before would help. It gives short pieces, not the output of tools.",
                 parameters(("query",), query={"type": "string", "minLength": 1, "maxLength": 200, "description": "A few telling words."}),
                 _search, always(Risk.READ), lambda args, ctx: f"Look in earlier tasks for {card_line(ctx, args['query'])}")]
