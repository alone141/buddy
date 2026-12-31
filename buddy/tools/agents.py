"""Tools that involve somebody else: child tasks, a question to the user, and progress messages.

A child has the same tools, folders and rules as its parent, and its own approvals. It can never do
more than the parent, because permission comes from the config and the user, not from a task.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ..types import ApprovalKind, ApprovalStatus, Risk, Suspend, Task, TaskStatus, Tool, ToolContext, ToolResult
from . import always, card_line, card_text, clean_line, hidden_warning, parameters, quoted, visible, visible_line

if TYPE_CHECKING:
    from ..config import Config

MAX_PROGRESS = 500


# --- Child tasks -------------------------------------------------------------


def _forbid_subtasks(args: dict[str, Any], ctx: ToolContext) -> str | None:
    limits = ctx.config.limits
    if ctx.store.children_of_call(ctx.call_id):
        return None  # these children exist already: the call goes on after a restart
    if not args["tasks"]:
        return "At least one task is needed."
    if any(not item["prompt"].strip() for item in args["tasks"]):
        return "Every task needs a prompt."
    if ctx.depth + 1 > limits.max_depth:
        return f"This task is at the deepest level allowed ({limits.max_depth}). Do the work yourself."
    before = len(ctx.store.list_tasks(parent_id=ctx.task_id, limit=limits.max_children + 1))
    if before + len(args["tasks"]) > limits.max_children:
        return (f"A task may have at most {limits.max_children} child tasks in all, and this one already has {before}. "
                "Do the rest yourself.")
    return None


def _run_subtasks(args: dict[str, Any], ctx: ToolContext) -> ToolResult | Suspend:
    children = ctx.store.children_of_call(ctx.call_id)
    if children and all(child.status.terminal for child in children):
        return _collected(children, ctx)
    if not children:
        refusal = _forbid_subtasks(args, ctx)
        if refusal:
            return ToolResult(refusal, is_error=True)
        # One transaction creates all children and parks this call, so a crash cannot leave a half.
        ctx.store.create_children(ctx.task_id, ctx.call_id, [
            {"title": item.get("title"), "prompt": item["prompt"], "workspace": str(ctx.workspace)}
            for item in args["tasks"]])
    return Suspend(TaskStatus.WAITING_CHILDREN)


def _collect(_args: dict[str, Any], ctx: ToolContext) -> ToolResult | Suspend:
    children = ctx.store.children_of_call(ctx.call_id)
    if not children:
        return ToolResult("The child tasks are gone, so their results are unknown.", is_error=True)
    if not all(child.status.terminal for child in children):  # the user wrote to one of them meanwhile
        return Suspend(TaskStatus.WAITING_CHILDREN)
    return _collected(children, ctx)


def _collected(children: list[Task], ctx: ToolContext) -> ToolResult:
    room = max(500, (ctx.config.limits.tool_output_chars - 200) // len(children) - 200)
    parts = []
    for number, child in enumerate(children, start=1):
        text = ctx.audit.redact((child.result if child.status is TaskStatus.DONE else child.error) or "(no text)")
        parts.append(f"## Task {number}: {clean_line(ctx, child.title)}\nStatus: {child.status.value}\n{quoted(text, room)}")
    done = sum(child.status is TaskStatus.DONE for child in children)
    return ToolResult(f"{done} of {len(children)} child tasks are done.\n\n" + "\n\n".join(parts), is_error=done == 0,
                      data={"children": [child.id for child in children]})


def _subtasks_detail(args: dict[str, Any], ctx: ToolContext) -> str:
    prompts = [item["prompt"] for item in args["tasks"]] + [item.get("title") or "" for item in args["tasks"]]
    parts = [f"--- Task {number}: {card_line(ctx, item.get('title') or 'no title', 300)}\n{visible(item['prompt'])}"
             for number, item in enumerate(args["tasks"], start=1)]
    return ("Start these child tasks. Each has the same limits as this task and asks for its own approvals.\n"
            f"Workspace: {visible(str(ctx.workspace))}\n{hidden_warning(*prompts)}\n" + "\n\n".join(parts))


# --- The user ----------------------------------------------------------------


def _question_detail(args: dict[str, Any]) -> str:
    choices = args.get("choices") or []
    text = visible(args["question"])
    if choices:
        text += "\n\nSuggested answers:\n" + "\n".join(f"- {visible_line(choice, 300)}" for choice in choices)
    return text


def _ask_user(args: dict[str, Any], ctx: ToolContext) -> ToolResult | Suspend:
    # ask_user is a READ tool, so the loop runs it again after a crash. The question must not appear twice.
    approval = ctx.store.approval_for_call(ctx.call_id)
    if approval is None or approval.status is ApprovalStatus.CANCELLED:
        ctx.store.create_approval(ctx.task_id, ctx.call_id, ApprovalKind.QUESTION,
                                  card_line(ctx, args["question"], 300), card_text(ctx, _question_detail(args)), (),
                                  TaskStatus.WAITING_INPUT)
    elif approval.status is not ApprovalStatus.PENDING:
        return _answer(args, ctx)
    return Suspend(TaskStatus.WAITING_INPUT)


def _answer(_args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    approval = ctx.store.approval_for_call(ctx.call_id)
    if approval is not None and approval.status is ApprovalStatus.ANSWERED:
        return ToolResult(f"The user answered:\n{approval.answer}")
    return ToolResult("The user did not answer this question. Go on without the answer if you can do so safely, "
                      "or finish and say what is missing.", is_error=True)


def _report_progress(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    ctx.store.add_event(ctx.task_id, "progress", {"text": visible(args["text"])})
    return ToolResult("Shown to the user.")


def tools(config: Config) -> list[Tool]:
    task = {"type": "object", "additionalProperties": False, "required": ["prompt"], "properties": {
        "title": {"type": "string", "maxLength": 200},
        "prompt": {"type": "string", "minLength": 1,
                   "description": "Complete instructions. The child does not see this conversation."}}}
    return [
        Tool("run_subtasks", "Give independent parts of the work to child tasks that run at the same time, and wait "
             "for all their results. Each line of a result begins with |.",
             parameters(("tasks",), tasks={"type": "array", "items": task, "minItems": 1,
                                           "maxItems": max(1, config.limits.max_children)}),
             _run_subtasks, always(Risk.WRITE),
             lambda args, ctx: f"Start {len(args['tasks'])} child tasks: "
             + ", ".join(card_line(ctx, item.get("title") or item["prompt"], 60) for item in args["tasks"][:8]),
             detail=_subtasks_detail, forbid=_forbid_subtasks, resume=_collect),
        Tool("ask_user", "Ask the user a question and wait for the answer. Use it when you cannot go on without it.",
             parameters(("question",), question={"type": "string", "minLength": 1},
                        choices={"type": "array", "items": {"type": "string"}, "maxItems": 10,
                                 "description": "Suggested answers. The user may answer something else."}),
             _ask_user, always(Risk.READ), lambda args, ctx: f"Ask: {card_line(ctx, args['question'], 300)}",
             detail=lambda args, ctx: _question_detail(args), resume=_answer),
        Tool("report_progress", "Show the user a short message about where the work stands. Does not wait.",
             parameters(("text",), text={"type": "string", "minLength": 1, "maxLength": MAX_PROGRESS}),
             _report_progress, always(Risk.READ), lambda args, ctx: "Report progress"),
    ]
