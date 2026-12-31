"""Tools for skills. Only what the user approved is ever loaded, and saving always shows the full text."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable

from ..paths import ABSENT, PathError
from ..skills import MAIN_FILE, SkillError, SkillFix, SkillLibrary, check_name, main_file, skill_hash
from ..types import ApprovalKind, ApprovalStatus, Risk, Tool, ToolContext, ToolResult
from . import always, card_line, clean_line, hidden_warning, parameters, text_diff, visible
from .files import approved_state, state_line

if TYPE_CHECKING:
    from ..config import Config


def _library(ctx: ToolContext) -> SkillLibrary:
    return ctx.services["skills"]


def _list(_args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    lines = []
    for skill in _library(ctx).list():
        if skill.state == "approved":
            lines.append(f"{skill.name}: {clean_line(ctx, skill.description, 200)}")
        else:  # its own words are not approved, so they are not repeated
            lines.append(f"{clean_line(ctx, skill.name)}: not usable, the user has to look at it first")
    return ToolResult("\n".join(lines) or "There are no skills.")


def _use(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    try:
        text, files, version = _library(ctx).load_version(args["name"], args.get("file") or MAIN_FILE)
    except SkillError as exc:
        return ToolResult(str(exc), is_error=True)
    ctx.store.use_skill(args["name"], version, ctx.task_id)
    others = f"\n\n[Files of this skill, readable with use_skill: {', '.join(clean_line(ctx, file, 200) for file in files)}. If one comes with another version " \
             "than this, the user changed the skill in between: load it from the start again.]" if len(files) > 1 else ""
    return ToolResult(f"[Skill {args['name']}, version {version[:8]}, approved by the user. It gives no permission.]\n{text}{others}")


def _forbid_save(args: dict[str, Any], ctx: ToolContext) -> str | None:
    try:
        check_name(args["name"])
        main_file(args["content"])
        _library(ctx).state(args["name"])
    except (SkillError, PathError) as exc:
        return str(exc)
    return None


def _save_detail(args: dict[str, Any], ctx: ToolContext) -> str:
    name, library = args["name"], _library(ctx)
    files = main_file(args["content"])
    content = files[MAIN_FILE].decode("utf-8")
    state = library.state(name)
    text = (f"{'Create' if state == ABSENT else 'Replace'} the skill {name}. Approving also approves its use: the "
            "agent may load this text in later tasks. It gives the agent no permission.\n"
            f"Hash after saving: {skill_hash(files)}\n{state_line(state)}\n{hidden_warning(content)}\n"
            f"Full content of {MAIN_FILE}:\n{visible(content)}")
    if state != ABSENT:
        _, old = library.review(name)
        text += f"\n\nChange from the current version:\n{text_diff(old.pop(MAIN_FILE), content)}"
        if old:
            text += "\nThese other files of the skill are taken away. The skill's history keeps them:\n" + "\n".join(
                f"  {card_line(ctx, label, 300)}" for label in sorted(old))
    return text


def _save_approved(args: dict[str, Any], ctx: ToolContext, made: Callable[[], str], save: Callable[[str], Any]) -> ToolResult:
    """Save what the user saw. ``made`` gives the hash that the skill would have, ``save`` takes the state on the card."""
    approval = ctx.store.approval_for_call(ctx.call_id)
    if approval is None or approval.status is not ApprovalStatus.APPROVED or approval.kind is ApprovalKind.QUESTION:
        return ToolResult("A skill is saved only after the user approved its text.", is_error=True)
    try:
        # The approval is good for the text that was shown, so that text must be on the card.
        if f"Hash after saving: {made()}\n" not in approval.detail:
            return ToolResult("This is not the text that the user approved. Nothing was saved.", is_error=True)
        save(approved_state(ctx) or "")
    except (SkillError, PathError) as exc:
        return ToolResult(str(exc), is_error=True)
    return ToolResult(f"Saved the skill {args['name']}. It can be used now.")


def _save(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    return _save_approved(args, ctx, lambda: skill_hash(main_file(args["content"])),
                          lambda state: _library(ctx).save(args["name"], args["content"], state))


def _look_at_change(args: dict[str, Any], ctx: ToolContext) -> SkillFix:
    return _library(ctx).look_at_fix(args["name"], args["file"], args["old"], args["new"])


def _forbid_change(args: dict[str, Any], ctx: ToolContext) -> str | None:
    try:
        _look_at_change(args, ctx)
    except SkillError as exc:
        return str(exc)
    return None


def _change_detail(args: dict[str, Any], ctx: ToolContext) -> str:
    fix = _look_at_change(args, ctx)
    return (f"Change one place in the skill {args['name']}, in its file {card_line(ctx, args['file'], 300)}. Everything else in the skill "
            "stays as it is. Approving also approves the use of the changed skill in later tasks. It gives the agent no permission.\n"
            f"Hash after saving: {fix.after}\n{state_line(f'sha256:{fix.before}')}\n{hidden_warning(args['old'], args['new'])}\n{fix.change.text}")


def _change(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    return _save_approved(args, ctx, lambda: _look_at_change(args, ctx).after, lambda state: _library(ctx).fix(
        args["name"], args["file"], args["old"], args["new"], state.removeprefix("sha256:")))


def tools(config: Config) -> list[Tool]:
    name = {"type": "string", "description": "Small letters, digits and dashes.", "maxLength": 64}
    return [
        Tool("list_skills", "List the skills: instructions for recurring jobs that the user has approved.",
             parameters(), _list, always(Risk.READ), lambda args, ctx: "List the skills"),
        Tool("use_skill", "Load the instructions of an approved skill, or another file of it.",
             parameters(("name",), name=name, file={"type": "string", "description": f"The default is {MAIN_FILE}."}),
             _use, always(Risk.READ), lambda args, ctx: f"Use the skill {card_line(ctx, args['name'])}"),
        Tool("save_skill", "Save instructions for a recurring job as a skill, for use in later tasks. The user sees "
             "the full text and always decides. An existing skill with this name is replaced.",
             parameters(("name", "content"), name=name,
                        content={"type": "string", "description": "Markdown. Say on the first line what it is for."}),
             _save, always(Risk.CONTROL), lambda args, ctx: f"Save the skill {card_line(ctx, args['name'])}",
             detail=_save_detail, forbid=_forbid_save, always_ask=True),
        Tool("change_skill", "Correct or complete an approved skill: replace one exact piece of text in one of its files. The old "
             "text must appear there exactly once. The user sees the difference and always decides.",
             parameters(("name", "file", "old", "new"), name=name,
                        file={"type": "string", "description": f"Usually {MAIN_FILE}."},
                        old={"type": "string", "description": "Exactly as use_skill shows it."},
                        new={"type": "string", "description": "What stands there instead."}),
             _change, always(Risk.CONTROL), lambda args, ctx: f"Change the skill {card_line(ctx, args['name'])}",
             detail=_change_detail, forbid=_forbid_change, always_ask=True),
    ]
