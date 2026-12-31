"""Tools of a Buddy in a group, and the suggestion of a new Buddy. The rules are in ``buddy/groups.py``.

What is written here goes to other Buddies as data. It starts a turn, and it grants nothing.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ..groups import MAX_JOB, name_key
from ..store import StoreError
from ..types import CAPABILITIES, ApprovalStatus, Risk, Tool, ToolContext, ToolResult
from . import always, card_line, clean_line, hidden_warning, parameters, quoted, visible

if TYPE_CHECKING:
    from ..config import Config

MOST_READ = 20
MESSAGE_CHARS = 8000
_CAN = {"files": "read files", "change_files": "change files", "commands": "run commands (and so also change files)",
        "browser": "use the browser", "desktop": "control the desktop", "connectors": "use connectors"}


def _say(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    try:
        # The id of the call is the key: a call that runs again after a crash finds its first message.
        message = ctx.store.groups.say(ctx.task_id, f"call {ctx.call_id}", args["text"], args.get("to") or ())
    except (StoreError, ValueError) as error:
        return ToolResult(str(error), is_error=True)
    runner = ctx.services.get("runner")
    if runner is not None and message.to:
        runner.wake()
    after = " Now end your turn. The answers come to you in a new turn." if message.to else ""
    return ToolResult(f"This is message {message.n} of the group.{after}")


def _read(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    found = ctx.store.groups.of_lasting_task(ctx.task_id)
    if found is None:
        return ToolResult("This task is not in a group.", is_error=True)
    group, me, others = found
    names = {buddy.id: buddy.name for buddy in (me, *others)}
    count, before = args.get("count") or 10, args.get("before")
    messages = ctx.store.groups.messages(group.id, 0, before if before is not None else 2**62, min(count, MOST_READ))
    room = max(500, (ctx.config.limits.tool_output_chars - 500) // max(1, len(messages)) - 100)
    parts = []
    for message in messages:
        who = {"user": "the user", "schedule": f"the user's schedule {clean_line(ctx, message.name)}"}.get(message.sender, message.name)
        to = f" to {', '.join(names.get(id, 'another Buddy') for id in message.to)}" if message.to else ""
        text = quoted(message.text, room)
        event = f"\nWhat started it:\n{quoted(message.event, room)}" if message.event else ""
        parts.append(f"## Message {message.n} from {who}{to}\n{text}{event}")
    return ToolResult("\n\n".join(parts) or "There are no such messages.")


def _forbid_suggestion(args: dict[str, Any], ctx: ToolContext) -> str | None:
    groups = ctx.store.groups
    try:
        groups._checked(args["name"], "blue", args["job"], (), args["can"])
    except ValueError as error:
        return str(error)
    if any(name_key(buddy.name) == name_key(args["name"]) for buddy in groups.list_buddies()):
        return "There is a Buddy with this name already."
    mine = groups.can(ctx.task_id)
    if mine is not None and not set(args["can"]) <= mine:
        return "A Buddy cannot suggest one that may do more than itself."
    return None


def _suggestion(args: dict[str, Any], ctx: ToolContext) -> str:
    can = [words for name, words in _CAN.items() if name in args["can"]]
    return (f"Make a new Buddy. You can change or delete it at any time.\nName: {card_line(ctx, args['name'], 100)}\n"
            f"It may: {', '.join(can) or 'only talk, and use notes and skills'}. Rules and approvals stay the same for it.\n"
            f"{hidden_warning(args['job'])}\nIts job, which it follows in all its work:\n{visible(args['job'])}")


def _suggest(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    approval = ctx.store.approval_for_call(ctx.call_id)
    if approval is None or approval.status is not ApprovalStatus.APPROVED:
        return ToolResult("A Buddy is made only after the user approved it.", is_error=True)
    try:
        buddy = ctx.store.groups.create_buddy(ctx.audit, "approved suggestion", name=args["name"], job=args["job"], can=args["can"],
                                              key=ctx.call_id)
    except (StoreError, ValueError) as error:
        return ToolResult(str(error), is_error=True)
    return ToolResult(f"The user approved {buddy.name}. The user decides which groups and tasks it gets.", data={"buddy": buddy.id})


def tools(config: Config) -> list[Tool]:
    return [
        Tool("say_to_group", "Write to your group during your turn. With names in `to`, these Buddies get it as work for them, and "
             "answer you in a new turn. Without `to` it is only shown to everybody. Your last reply is sent by itself, so do not "
             "repeat it here.",
             parameters(("text",), text={"type": "string", "minLength": 1, "maxLength": MESSAGE_CHARS,
                                         "description": "Complete: say what is needed and what for."},
                        to={"type": "array", "items": {"type": "string", "maxLength": 30}, "maxItems": 5,
                            "description": "Names of Buddies in this group."}),
             _say, always(Risk.READ),
             lambda args, ctx: (f"Ask {', '.join(card_line(ctx, name, 30) for name in args['to'])}: " if args.get("to")
                                else "Tell the group: ") + card_line(ctx, args["text"])),
        Tool("read_group", "Read earlier messages of your group, the newest ones first asked for. Each line of a message begins with |.",
             parameters(before={"type": "integer", "minimum": 1, "description": "Only messages with a smaller number."},
                        count={"type": "integer", "minimum": 1, "maximum": MOST_READ}),
             _read, always(Risk.READ), lambda args, ctx: "Read the group's messages"),
        Tool("suggest_buddy", "Suggest a new Buddy, a colleague with its own name and job. The user sees all of it and decides. Only "
             "do this when the user wants one, or when the same kind of work comes again and again.",
             parameters(("name", "job", "can"), name={"type": "string", "minLength": 1, "maxLength": 30},
                        job={"type": "string", "minLength": 1, "maxLength": MAX_JOB},
                        can={"type": "array", "items": {"type": "string", "enum": list(CAPABILITIES)}, "maxItems": len(CAPABILITIES),
                             "description": "What it may use. As little as its job needs."}),
             _suggest, always(Risk.CONTROL), lambda args, ctx: f"Make a new Buddy: {card_line(ctx, args['name'], 30)}",
             detail=_suggestion, forbid=_forbid_suggestion, always_ask=True),
    ]
