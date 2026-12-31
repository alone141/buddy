"""Tools for tasks that start by themselves later."""

from __future__ import annotations

import re
import time
from datetime import datetime
from typing import TYPE_CHECKING, Any

from ..schedule import ScheduleError, next_run
from ..paths import PathError
from ..store import StoreError
from ..triggers import RUNS_AN_HOUR, checked_spec
from ..types import Risk, Schedule, Tool, ToolContext, ToolResult, Trigger
from . import always, card_line, clean_line, hidden_warning, parameters, visible, visible_line
from .files import guard_for

if TYPE_CHECKING:
    from ..config import Config


def _timing(kind: str, spec: str) -> str:
    """The timing in words. It must not depend on the present time: the loop compares it with the approved text."""
    if kind == "once":
        return f"once, at {visible_line(spec)} (time of this PC)"
    if kind == "interval" and re.fullmatch(r"[0-9]+", spec.strip()):
        seconds = int(spec)
        for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute"), (1, "second")):
            if seconds >= size and seconds % size == 0:
                count = seconds // size
                return f"every {unit}" if count == 1 else f"every {count:,} {unit}s"
    if kind == "cron":
        return f"cron {visible_line(spec)} (minute, hour, day of month, month, day of week)"
    return f"{kind} {visible_line(spec)}"


def _when(moment: float | None) -> str:
    return f"{datetime.fromtimestamp(moment):%Y-%m-%d %H:%M}" if moment else "never"


def _list(_args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    lines = [f"{item.id}  {clean_line(ctx, item.title)}: {_timing(item.kind, item.spec)}, "
             + (f"next run {_when(item.next_run_at)}" if item.enabled else "switched off")
             + f"\n    {clean_line(ctx, item.prompt, 200)}" for item in ctx.store.list_schedules()]
    lines += [f"{item.id}  {clean_line(ctx, item.title)}: {_watches(item.kind, item.spec)}, "
              + (f"last run {_when(item.last_fired_at)}" if item.enabled else "switched off")
              + f"\n    {clean_line(ctx, item.prompt, 200)}" for item in ctx.store.triggers.list()]
    return ToolResult("\n".join(lines) or "There are no schedules.")


def _forbid_add(args: dict[str, Any], _ctx: ToolContext) -> str | None:
    if not args["prompt"].strip():
        return "The prompt is empty."
    try:
        run_at = next_run(args["kind"], args["spec"], time.time())
    except ScheduleError as exc:
        return str(exc)
    return None if run_at is not None else "That time is in the past, so the schedule would never run."


def _add(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    try:
        buddy = ctx.store.groups.of_task(ctx.task_id)
        made = ctx.store.add_schedule(args["title"], args["prompt"], str(ctx.workspace), args["kind"], args["spec"],
                                      buddy_id=buddy.id if buddy else None)
    except ValueError as exc:
        return ToolResult(str(exc), is_error=True)
    return ToolResult(f"Added schedule {made.id}. It runs next at {_when(made.next_run_at)}.")


def _add_detail(args: dict[str, Any], ctx: ToolContext) -> str:
    buddy = ctx.store.groups.of_task(ctx.task_id)
    who = f"{buddy.name} does it, with the same rights as here.\n" if buddy else ""
    return (f"Start a new task by itself, also when you are away. Its actions still need your approval or a rule.\n{who}"
            f"Title: {card_line(ctx, args['title'], 300)}\nWhen: {_timing(args['kind'], args['spec'])}\n"
            f"Workspace: {visible(str(ctx.workspace))}\n{hidden_warning(args['prompt'], args['title'])}\n"
            f"Whole prompt:\n{visible(args['prompt'])}")


def _watches(kind: str, spec: dict[str, Any]) -> str:
    if kind == "page":
        return f"when a part of {visible_line(spec['url'], 200)} changes, looked at every {spec['minutes']} minutes"
    what = "new or changed files" if spec["changes"] else "new files"
    return f"for {what} like {visible_line(spec['pattern'])} in {visible_line(spec['folder'], 300)}{' and its folders' if spec['subfolders'] else ''}"


def _spec(args: dict[str, Any]) -> dict[str, Any]:
    return {name: args.get(name) for name in ("folder", "pattern", "subfolders", "changes")}


def _forbid_trigger(args: dict[str, Any], ctx: ToolContext) -> str | None:
    if not args["prompt"].strip():
        return "The prompt is empty."
    try:
        checked_spec("files", _spec(args))
        guard_for(ctx).resolve(args["folder"])
    except (ValueError, PathError) as error:
        return str(error)
    return None


def _trigger_detail(args: dict[str, Any], ctx: ToolContext) -> str:
    buddy = ctx.store.groups.of_task(ctx.task_id)
    who = f"{buddy.name} does it, with the same rights as here.\n" if buddy else ""
    folder = guard_for(ctx).resolve(args["folder"])
    return ("Start a new task by itself each time, also when you are away. Its actions still need your approval or a rule. The names of "
            f"the files go to the model. At most {RUNS_AN_HOUR} runs an hour, then it turns itself off.\n{who}"
            f"Title: {card_line(ctx, args['title'], 300)}\nWhen: {_watches('files', checked_spec('files', {**_spec(args), 'folder': str(folder)}))}\n"
            f"Workspace: {visible(str(ctx.workspace))}\n{hidden_warning(args['prompt'], args['title'], str(folder))}\n"
            f"Whole prompt:\n{visible(args['prompt'])}")


def _add_trigger(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    buddy = ctx.store.groups.of_task(ctx.task_id)
    try:
        spec = {**_spec(args), "folder": str(guard_for(ctx).resolve(args["folder"]))}
        made = ctx.services["runner"].triggers.add("approved card", title=args["title"], prompt=args["prompt"], workspace=str(ctx.workspace),
                                                   kind="files", spec=spec, buddy_id=buddy.id if buddy else None, key=ctx.call_id)
    except (ValueError, PathError, StoreError) as error:
        return ToolResult(str(error), is_error=True)
    return ToolResult(f"Added {made.id}. It watches {_watches(made.kind, made.spec)}. What is there now does not count.")


def _find(args: dict[str, Any], ctx: ToolContext) -> Schedule | Trigger | None:
    return ctx.store.get_schedule(args["schedule_id"]) or ctx.store.triggers.get(args["schedule_id"])


def _when_of(item: Schedule | Trigger) -> str:
    return _watches(item.kind, item.spec) if isinstance(item, Trigger) else _timing(item.kind, item.spec)


def _forbid_remove(args: dict[str, Any], ctx: ToolContext) -> str | None:
    return None if _find(args, ctx) else f"There is no schedule {args['schedule_id']!r}."


def _remove(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if isinstance(_find(args, ctx), Trigger):
        ctx.store.triggers.delete(ctx.audit, "approved card", args["schedule_id"])
    elif not ctx.store.delete_schedule(args["schedule_id"]):
        return ToolResult(f"There is no schedule {args['schedule_id']!r}.", is_error=True)
    return ToolResult(f"Removed schedule {args['schedule_id']}.")


def _remove_summary(args: dict[str, Any], ctx: ToolContext) -> str:
    found = _find(args, ctx)
    return f"Remove the schedule {card_line(ctx, found.title if found else args['schedule_id'])}"


def _remove_detail(args: dict[str, Any], ctx: ToolContext) -> str:
    found = _find(args, ctx)
    if found is None:
        return "The schedule no longer exists."
    return (f"Remove this schedule for good:\nTitle: {card_line(ctx, found.title, 300)}\n"
            f"When: {_when_of(found)}\n\nPrompt:\n{visible(found.prompt)}")


def tools(config: Config) -> list[Tool]:
    schedule_id = {"type": "string", "description": "The id that list_schedules shows."}
    return [
        Tool("list_schedules", "List the tasks that start by themselves, at a time or when files come.", parameters(), _list, always(Risk.READ),
             lambda args, ctx: "List the schedules"),
        Tool("add_schedule", "Start a task by itself later, once or repeatedly, in this workspace.",
             parameters(("title", "prompt", "kind", "spec"),
                        title={"type": "string", "minLength": 1, "maxLength": 200},
                        prompt={"type": "string", "minLength": 1,
                                "description": "Complete instructions. The new task knows nothing of this one."},
                        kind={"type": "string", "enum": ["once", "interval", "cron"]},
                        spec={"type": "string", "maxLength": 200,
                              "description": "once: local time such as 2031-05-20T14:30. interval: "
                              "seconds, at least 60. cron: minute hour day-of-month month day-of-week."}),
             _add, always(Risk.WRITE),
             lambda args, ctx: f"Schedule {card_line(ctx, args['title'])}, {_timing(args['kind'], args['spec'])}",
             detail=_add_detail, forbid=_forbid_add),
        Tool("add_trigger", "Start a task by itself each time that files come into a folder.",
             parameters(("title", "prompt", "folder"),
                        title={"type": "string", "minLength": 1, "maxLength": 200},
                        prompt={"type": "string", "minLength": 1,
                                "description": "Complete instructions. The new task knows nothing of this one. It gets the list of files."},
                        folder={"type": "string", "description": "The folder to watch."},
                        pattern={"type": "string", "maxLength": 300, "description": "Names such as *.pdf; *.docx. All files if left out."},
                        subfolders={"type": "boolean", "description": "Also watch the folders in it."},
                        changes={"type": "boolean", "description": "Also when a file there changes, not only for new ones."}),
             _add_trigger, always(Risk.WRITE),
             lambda args, ctx: f"Watch {card_line(ctx, args['folder'], 120)}: {card_line(ctx, args['title'])}",
             detail=_trigger_detail, forbid=_forbid_trigger),
        Tool("remove_schedule", "Remove a schedule or a watched folder for good.", parameters(("schedule_id",), schedule_id=schedule_id),
             _remove, always(Risk.WRITE), _remove_summary, detail=_remove_detail, forbid=_forbid_remove),
    ]
