"""Tools that run programs. A program is not held back by path checks: the Windows account is the limit."""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any

from ..paths import PathError
from ..processes import ProcessError, ProcessInfo, ProcessManager, child_environment, find_program, powershell_argv
from ..types import Risk, RuleOffer, Tool, ToolContext, ToolResult
from . import always, card_line, clean_line, hidden_warning, parameters, visible, visible_line
from .files import guard_for

if TYPE_CHECKING:
    from ..config import Config

MAX_WAIT_SECONDS = 60


def _processes(ctx: ToolContext) -> ProcessManager:
    return ctx.services["processes"]


def _command(args: dict[str, Any]) -> str | list[str]:
    return args["command"] if args.get("command") is not None else args["argv"]


def _timeout(args: dict[str, Any], ctx: ToolContext) -> int:
    return min(args.get("timeout_seconds") or ctx.config.limits.command_timeout,
               ctx.config.limits.max_command_timeout)


def _folder(args: dict[str, Any], ctx: ToolContext) -> str:
    folder = guard_for(ctx).resolve(args.get("cwd") or ".")
    if not folder.is_dir():
        raise PathError(f"The folder {folder} does not exist.")
    return str(folder)


def _forbid(args: dict[str, Any], ctx: ToolContext) -> str | None:
    if (args.get("command") is None) == (args.get("argv") is None):
        return "Give either command or argv, not both and not neither."
    command = _command(args)
    if not command or (isinstance(command, str) and not command.strip()):
        return "The command is empty."
    if any("\0" in part for part in ([command] if isinstance(command, str) else command)):
        return "The command contains a zero character."
    try:
        folder = _folder(args, ctx)
        if not isinstance(command, str):
            find_program(command[0], folder, child_environment(ctx.config))
    except (PathError, ProcessError) as exc:
        return str(exc)
    return None


def _shown(args: dict[str, Any]) -> str:
    """The command in one line."""
    command = _command(args)
    return command if isinstance(command, str) else json.dumps(command, ensure_ascii=False)


def _detail(args: dict[str, Any], ctx: ToolContext, lifetime: str) -> str:
    command, folder = _command(args), _folder(args, ctx)
    head = ("This runs as the Windows account that Buddy uses. It can reach everything that this account can, "
            "not only the allowed folders. Buddy ends it together with everything it starts, but it does not end a "
            "program that is started through a Windows service, such as WMI or the Task Scheduler.\n"
            f"Folder: {visible(folder)}\n{lifetime}\n")
    if isinstance(command, str):
        lines = command.count("\n") + 1
        return (f"{head}Program: {powershell_argv('')[0]} (Windows PowerShell 5.1)\n{hidden_warning(command)}\n"
                f"Whole command ({lines} {'line' if lines == 1 else 'lines'}, {len(command):,} characters):\n"
                f"{visible(command)}")
    program = find_program(command[0], folder, child_environment(ctx.config))
    arguments = "\n".join(f"  {number}: {visible(json.dumps(item, ensure_ascii=False))}"
                          for number, item in enumerate(command[1:], start=1)) or "  none"
    return f"{head}Program: {visible(program)}\n{hidden_warning(*command)}\nAll arguments:\n{arguments}"


def _offers(tool: str, args: dict[str, Any], ctx: ToolContext) -> list[RuleOffer]:
    offers = [RuleOffer(tool, "exact", _shown(args), "Always allow exactly this command in this folder")]
    argv = args.get("argv")
    # Only a program found by name: one inside the workspace could be replaced by the agent.
    if argv and len(argv) > 2 and not argv[1].startswith(("-", "/")) and not any(mark in argv[0] for mark in "\\/:"):
        offers.append(RuleOffer(tool, "prefix", json.dumps(argv[:2], ensure_ascii=False),
                                f"Always allow every command that starts with: {visible_line(' '.join(argv[:2]))} "
                                f"(only in the folder {visible_line(_folder(args, ctx), 300)}, and only for tasks in "
                                "this workspace)"))
    return offers


def _run_command(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    timeout = _timeout(args, ctx)
    left = ctx.deadline - time.monotonic()
    try:
        result = _processes(ctx).run(_command(args), _folder(args, ctx), timeout=max(1.0, min(timeout, left)),
                                     cancel=ctx.cancel, task_id=ctx.task_id)
    except (PathError, ProcessError) as exc:
        return ToolResult(str(exc), is_error=True)
    if result.timed_out:
        why = f"the time limit of {timeout} seconds" if timeout <= left else "the time limit of the task"
        outcome = f"Stopped after {result.seconds:.0f} seconds because of {why}. It may have done part of its work."
    elif result.cancelled or result.killed:
        outcome = "Stopped before it finished. It may have done part of its work."
    else:
        outcome = f"Exit code: {result.exit_code}"
    return ToolResult(f"{outcome}\nOutput:\n{result.output}" if result.output else f"{outcome}\nThere was no output.",
                      is_error=result.exit_code != 0,
                      data={"exit_code": result.exit_code, "seconds": round(result.seconds, 2),
                            "timed_out": result.timed_out})


def _start_process(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    try:
        info = _processes(ctx).start(_command(args), _folder(args, ctx), task_id=ctx.task_id)
    except (PathError, ProcessError) as exc:
        return ToolResult(str(exc), is_error=True)
    return ToolResult(f"Started process {info.id}. Use read_process to see its output.", data={"process_id": info.id})


def _status(info: ProcessInfo) -> str:
    if info.running:
        return f"running for {time.time() - info.started_at:.0f} seconds"
    return "stopped by Buddy" if info.exit_code is None else f"ended with exit code {info.exit_code}"


def _list_processes(_args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    lines = [f"{info.id}  {_status(info)}  {clean_line(ctx, info.command)}"
             for info in _processes(ctx).list() if info.background]
    return ToolResult("\n".join(lines) or "Buddy has no background processes.")


def _read_process(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    manager, process_id = _processes(ctx), args["process_id"]
    offset = args.get("offset") or 0
    limit = time.monotonic() + min(args.get("wait_seconds") or 0, MAX_WAIT_SECONDS)
    while True:
        info = manager.get(process_id)
        if info is None or not info.background:
            return ToolResult(f"Buddy has no process {process_id!r}.", is_error=True)
        text, following = manager.read(process_id, offset, max(1000, ctx.config.limits.tool_output_chars - 300))
        if text or not info.running or time.monotonic() >= limit or ctx.cancel.wait(0.1):
            return ToolResult(f"Process {process_id}: {_status(info)}. Continue with offset {following}.\n"
                              + (text or "There is no new output."))


def _forbid_stop(args: dict[str, Any], ctx: ToolContext) -> str | None:
    info = _processes(ctx).get(args["process_id"])
    if info is None or not info.background:
        return f"Buddy has no process {args['process_id']!r}. Only processes from start_process can be stopped."
    return None


def _stop_process(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    if _processes(ctx).kill(args["process_id"]):
        return ToolResult(f"Stopped process {args['process_id']} and everything it started.")
    return ToolResult("The process had already ended.")


def _stopped_command(args: dict[str, Any], ctx: ToolContext) -> str:
    info = _processes(ctx).get(args["process_id"])
    return info.command if info else "unknown"


def tools(config: Config) -> list[Tool]:
    command = {"type": "string", "description": "A Windows PowerShell 5.1 command or script."}
    argv = {"type": "array", "items": {"type": "string"}, "minItems": 1,
            "description": "A program and its arguments, run without a shell. Use this or command."}
    cwd = {"type": "string", "description": "The folder to run in. The default is the workspace."}
    process_id = {"type": "string"}
    background = "Time limit: none. It runs until it ends, is stopped, or Buddy ends."
    return [
        Tool("run_command", "Run a command to its end and return its output and exit code. Programs that it leaves "
             "behind are ended, but not one that is started through a Windows service (WMI, Task Scheduler). Nothing "
             "can be typed into it.",
             parameters(command=command, argv=argv, cwd=cwd,
                        timeout_seconds={"type": "integer", "minimum": 1,
                                         "maximum": config.limits.max_command_timeout}),
             _run_command, always(Risk.EXECUTE),
             lambda args, ctx: f"Run {card_line(ctx, _shown(args))}",
             detail=lambda args, ctx: _detail(args, ctx, f"Time limit: {_timeout(args, ctx)} seconds"),
             offers=lambda args, ctx: _offers("run_command", args, ctx), forbid=_forbid),
        Tool("start_process", "Start a program that keeps running in the background, such as a server. Buddy can stop "
             "it and what it starts, but not a program that is started through a Windows service (WMI, Task "
             "Scheduler).",
             parameters(command=command, argv=argv, cwd=cwd), _start_process, always(Risk.EXECUTE),
             lambda args, ctx: f"Start in the background {card_line(ctx, _shown(args))}",
             detail=lambda args, ctx: _detail(args, ctx, background),
             offers=lambda args, ctx: _offers("start_process", args, ctx), forbid=_forbid),
        Tool("list_processes", "List the background processes that Buddy started.", parameters(), _list_processes,
             always(Risk.READ), lambda args, ctx: "List background processes"),
        Tool("read_process", "Read the output of a background process, from an offset on. The last word of an "
             "unfinished line is shown once it is complete.",
             parameters(("process_id",), process_id=process_id, offset={"type": "integer", "minimum": 0},
                        wait_seconds={"type": "integer", "minimum": 0, "maximum": MAX_WAIT_SECONDS,
                                      "description": "Wait this long for new output."}),
             _read_process, always(Risk.READ),
             lambda args, ctx: f"Read process {visible_line(args['process_id'])}"),
        Tool("stop_process", "Stop a background process that Buddy started, and everything it started.",
             parameters(("process_id",), process_id=process_id), _stop_process, always(Risk.WRITE),
             lambda args, ctx: f"Stop process {visible_line(args['process_id'])}: "
                               f"{card_line(ctx, _stopped_command(args, ctx))}",
             detail=lambda args, ctx: f"Stop this process of Buddy:\n{visible(_stopped_command(args, ctx))}",
             offers=lambda args, ctx: [RuleOffer("stop_process", "any", "",
                                                 "Always allow stopping processes that Buddy started")],
             forbid=_forbid_stop),
    ]
