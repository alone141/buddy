"""Tools with which the agent works on Buddy's own code. The rules are in ``buddy/selfedit.py``."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any

from ..paths import ABSENT, WORKSHOP, PathError
from ..selfedit import BROWSER_LEFT_OUT, BROWSER_UNCHECKED, TIME_LOST, Proposal, SelfEdit, SelfEditError, TestOutcome
from ..types import ApprovalKind, ApprovalStatus, Risk, RuleOffer, Tool, ToolContext, ToolResult
from . import always, card_line, hidden_warning, parameters, visible, visible_line
from .files import guard_for

if TYPE_CHECKING:
    from ..config import Config

RIGHTS = ("The changed code runs with all rights of the Windows account that Buddy uses. It can read and change "
          "everything that Buddy can, not only its own files.")
NOT_PROOF = "Passing tests do not prove that the code is safe. Read the changes before you approve."


def _service(ctx: ToolContext) -> SelfEdit:
    service = ctx.services.get("self_edit")
    if service is None:
        raise SelfEditError("Self-editing is not available.")
    return service


# --- self_checkout -----------------------------------------------------------


def _workshop_of(ctx: ToolContext) -> str:
    return ctx.call_id[:8]


def _checkout(_args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    guard, workshop = guard_for(ctx), _workshop_of(ctx)
    try:
        sha256, files = _service(ctx).base()
        for name, data in files.items():
            if ctx.cancel.is_set():
                return ToolResult("Stopped before the copy was complete.", is_error=True)
            path = guard.resolve(f"{WORKSHOP}\\{workshop}\\{name}")
            old = guard.read(path, len(data) + 1)
            if old is None:
                guard.write(path, data, ABSENT)
            elif old != data:
                return ToolResult(f"{path} already exists with other content.", is_error=True)
    except (SelfEditError, PathError, OSError) as error:
        return ToolResult(str(error), is_error=True)
    return ToolResult(
        f"Copied the running version ({len(files)} files, hash {sha256[:12]}) to {WORKSHOP}\\{workshop}\\. Read "
        f"{WORKSHOP}\\{workshop}\\docs\\DESIGN.md first. Edit the copy with the file tools. Only buddy, tests and docs "
        f"belong to a version. Then call self_test with workshop \"{workshop}\".")


# --- self_test ---------------------------------------------------------------


def _taken(args: dict[str, Any], ctx: ToolContext) -> str:
    return _service(ctx).snapshot_for(ctx.call_id, args["workshop"], guard_for(ctx))


def _forbid_test(args: dict[str, Any], ctx: ToolContext) -> str | None:
    try:
        _taken(args, ctx)
    except (SelfEditError, OSError) as error:
        return str(error)
    return None


def _seconds(ctx: ToolContext) -> int:
    return ctx.config.limits.max_command_timeout


def _warning_lines(items: list[str], notes: list[str]) -> str:
    return "".join(f"{'' if item in notes else 'WARNING: '}{visible(item)}\n" for item in items)


def _test_detail(args: dict[str, Any], ctx: ToolContext) -> str:
    preview = _service(ctx).make_preview(_taken(args, ctx))
    warnings = _warning_lines([*preview.problems, *preview.touches], preview.notes)
    return (f"{warnings}\nRun the tests of a changed copy of Buddy. {RIGHTS}\n"
            f"{preview.risk}\n"
            "The tests work in an empty temporary data folder, and the API key is not handed to them. That keeps honest "
            "code apart from your data. It does not stop harmful code.\n"
            f"Time limit: {_seconds(ctx)} seconds\nSnapshot: {preview.sha256}\n\n"
            f"All changes compared with the running version:\n{preview.diff or '(no change)'}")


def counts(outcome: TestOutcome) -> str:
    return (f"{outcome.passed} passed, {outcome.failed} failed, {outcome.skipped} skipped in {outcome.seconds:.0f} "
            f"seconds{'' if outcome.complete else ', NOT COMPLETE'}")


def old_counts(outcome: TestOutcome) -> str:
    """How the running version's own tests did, or nothing when they are the same tests."""
    if outcome.old_passed is None:
        return ""
    return (f"The running version's own tests with the new code: {outcome.old_passed} passed, {outcome.old_failed} failed"
            f"{'' if outcome.old_complete else ', NOT COMPLETE'}\n")


def _test(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    try:
        sha256 = _taken(args, ctx)
        left = ctx.deadline - time.monotonic()
        seconds = max(1.0, min(_seconds(ctx), left))
        outcome = _service(ctx).test(sha256, ctx.services["processes"], seconds, ctx.cancel, ctx.task_id,
                                     max(0.0, left - seconds))
    except (SelfEditError, OSError) as error:
        return ToolResult(str(error), is_error=True)
    if outcome.good:
        advice = "All tests that were run passed. To propose exactly this snapshot, call self_propose_update with its hash."
    elif outcome.state == "attention":
        advice = ("Nothing failed, but tests that pass in the running version did not run or did not pass, or the result does "
                  "not fit the source. Correct this. If it is meant to be so, or if this PC "
                  "cannot run the browser tests, explain it in the reason of your proposal.")
    else:
        advice = "Fix the problems in the workshop and run self_test again."
    if outcome.time_lost:
        advice = f"{TIME_LOST} {advice if outcome.failed else 'Run self_test again.'}"
    browser = {"left_out": BROWSER_LEFT_OUT, **BROWSER_UNCHECKED}.get(outcome.browser, "")
    browser += "\n" if browser else ""
    return ToolResult(f"Tests: {counts(outcome)}.\n{old_counts(outcome)}{browser}Snapshot: {sha256}\n{advice}\n"
                      f"{outcome.text}".rstrip(),
                      is_error=not outcome.ok, data={"snapshot": sha256, "tests": counts(outcome)})


# --- self_propose_update -----------------------------------------------------


def _proposal(args: dict[str, Any], ctx: ToolContext) -> Proposal:
    return _service(ctx).make_proposal(args["snapshot"], args["reason"])


def _forbid_proposal(args: dict[str, Any], ctx: ToolContext) -> str | None:
    if ctx.depth > 0:
        return "Only the main task can propose an update, not a child task. Report to the parent task instead."
    if not args["reason"].strip():
        return "Give the reason for the change."
    try:
        _proposal(args, ctx)
    except (SelfEditError, OSError) as error:
        return str(error)
    return None


def _facts(proposal: Proposal) -> str:
    """The lines that tie an approval to one snapshot, one test run and one running version."""
    return (f"Snapshot: {proposal.sha256}\n"
            f"Test run {proposal.tests.id}: {counts(proposal.tests)}\n{old_counts(proposal.tests)}"
            f"{proposal.tests.baseline_note + chr(10) if proposal.tests.baseline else ''}{proposal.result_note}\n"
            f"Compared with the running version: {proposal.base_id or 'plain source folder'} {proposal.base_sha256}\n"
            f"Waiting update that this replaces: {proposal.replaces or 'none'}\n")


def _propose_detail(args: dict[str, Any], ctx: ToolContext) -> str:
    proposal = _proposal(args, ctx)
    # Each line of foreign text is marked, so that it cannot pass for one of Buddy's own lines.
    reason = "\n".join(f"  | {line}" for line in visible(proposal.reason).split("\n"))
    problems = "\n".join(f"  | {line}" for line in visible(proposal.tests.text).split("\n")) if proposal.tests.text else ""
    after = ("The new version is used after the next restart, which comes once no task and no program started by Buddy is "
             "running. If it does not start, or keeps crashing in its first days, Buddy goes back to the present version by "
             "itself. If it starts but its page does not work, use \"Go back to the previous Buddy\" in the Start Menu."
             if _service(ctx).can_activate else
             "Buddy runs from a plain source folder, so the new version is only stored. It does not become active.")
    return "".join([
        _warning_lines(proposal.warnings, proposal.notes), "\n" if proposal.warnings else "",
        f"{RIGHTS}\n{NOT_PROOF}\n{after}\n\n", _facts(proposal), hidden_warning(proposal.reason),
        f"\nReason, in the agent's words:\n{reason}\n",
        f"\nWhat went wrong in the tests:\n{problems}\n" if problems else "",
        f"\nAll changes:\n{proposal.diff}"])


def _propose_summary(args: dict[str, Any], ctx: ToolContext) -> str:
    proposal = _proposal(args, ctx)
    failed = {"good": "", "attention": "TESTS NEED ATTENTION. "}.get(proposal.tests.state, "TESTS DID NOT PASS. ")
    return f"{failed}Change Buddy's own code: {card_line(ctx, args['reason'], 120)}"


def _propose(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    approval = ctx.store.approval_for_call(ctx.call_id)
    if approval is None or approval.status is not ApprovalStatus.APPROVED or approval.kind is ApprovalKind.QUESTION:
        return ToolResult("An update is installed only after the user approved it.", is_error=True)
    try:
        service = _service(ctx)
        proposal = _proposal(args, ctx)
        if _facts(proposal) not in approval.detail:
            return ToolResult("Something changed after the user approved this: the running version, the test run or the "
                              "waiting update. Nothing was installed. Propose it again.", is_error=True)
        info = service.install(proposal, ctx.task_id, ctx.call_id, approval.decided_at or time.time())
    except (SelfEditError, OSError) as error:
        return ToolResult(str(error), is_error=True)
    if service.can_activate:
        text = (f"Version {info.id} is installed and selected. Buddy restarts into it once no task and no program "
                "started by Buddy is running. It "
                "is not active yet. Finish this task now.")
    else:
        text = (f"The approved version is stored as {info.id} in {service.versions / info.id}, but it is NOT active: Buddy "
                "runs from a plain source folder, without its launcher.")
    return ToolResult(text, data={"version": info.id})


def _read_failure(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    try:
        return ToolResult(_service(ctx).failure_of(args["version"]))
    except (SelfEditError, OSError) as error:
        return ToolResult(str(error), is_error=True)


def tools(config: Config) -> list[Tool]:
    return [
        Tool("self_read_failure", "Read why a version of Buddy did not work, with the end of its error output.",
             parameters(("version",), version={"type": "string", "description": "The version's id."}), _read_failure,
             always(Risk.READ), lambda args, _ctx: f"Read what went wrong with version {visible_line(args['version'])}"),
        Tool("self_checkout", "Copy the source of the running Buddy into the workspace, to change or extend Buddy "
             "itself. The running code is not touched.", parameters(), _checkout, always(Risk.WRITE),
             lambda _args, ctx: f"Copy Buddy's own source to {WORKSHOP}\\{_workshop_of(ctx)} in the workspace",
             detail=lambda _args, ctx: f"New folder: {visible(str(ctx.workspace))}\\{WORKSHOP}\\{_workshop_of(ctx)}\n"
                                       "It is a copy to work on. The running code stays as it is.",
             offers=lambda _args, _ctx: [RuleOffer("self_checkout", "any", "",
                                                   "Always allow copying Buddy's source into the workspace")]),
        Tool("self_test", "Run Buddy's test suite on a snapshot of your workshop. Always do this before "
             "self_propose_update. The result gives the hash of the snapshot.",
             parameters(("workshop",), workshop={"type": "string", "pattern": "^[0-9a-f]{8}$",
                                                 "description": "The id from self_checkout."}),
             _test, always(Risk.EXECUTE), lambda _args, _ctx: "Test a change to Buddy's own code",
             detail=_test_detail, forbid=_forbid_test, always_ask=True),
        Tool("self_propose_update", "Ask the user to install a tested snapshot as the new version of Buddy. The user "
             "sees your reason and every change.",
             parameters(("snapshot", "reason"),
                        snapshot={"type": "string", "description": "The hash that self_test gave.",
                                  "minLength": 64, "maxLength": 64},
                        reason={"type": "string", "minLength": 1, "maxLength": 4000,
                                "description": "What changes for the user, why, and any risk."}),
             _propose, always(Risk.CONTROL), _propose_summary, detail=_propose_detail, forbid=_forbid_proposal,
             always_ask=True),
    ]
