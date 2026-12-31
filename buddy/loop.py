"""Runs one task until it ends or has to wait.

All state is in the store. A first run, a run after an approval and a run after a
crash therefore take the same path: look at the calls that are still open, handle
them in order, and otherwise ask the model.

What keeps a call from running twice: a call is saved as RUNNING before it starts and
gets its result in the same transaction that ends it. A call found RUNNING at the start
of a run was cut off by a crash. Only a READ call may then run again without asking.
"""

from __future__ import annotations

import copy
import ctypes
import hashlib
import json
import sys
import threading
import time
import unicodedata
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from .context import (BUDDY_NOTE, ContextBuilder, disarm, estimate_tokens, frame_output, image_part, is_users_own,
                      picture_type, tool_schemas)
from .paths import PathError, PathGuard
from .policy import ALL_COMMANDS_REASON, Policy, may_use
from .record import LogFailure, Record
from .store import KEY_LEFT_OUT, MAX_NESTING, TOO_DEEP, Conflict, Store, _nested_too_deeply
from .types import (
    AskAgain,
    Approval,
    ApprovalKind,
    ApprovalStatus,
    CallState,
    LLMError,
    Risk,
    Suspend,
    Task,
    TaskStatus,
    Tool,
    ToolCall,
    ToolContext,
    ToolResult,
    Verdict,
)

if TYPE_CHECKING:
    from .audit import AuditLog
    from .config import Config

REPEAT_WARNING = 3
REPEAT_LIMIT = 6
MAX_OVERFLOWS = 4
MAX_EMPTY_REPLIES = 3
MAX_CUT_REPLIES = 3
MAX_REASKS = 3
MAX_UI_DATA = 20_000
IN_GROUPS_ONLY = {"say_to_group", "read_group"}

_NOT_STARTED = "Not run: the user wrote a message first. Read it before you go on."
_NOTHING_SENT = "Nothing was sent, so the action did not run."
_MAY_HAVE_RUN = ("Buddy stopped while this action was running, so it may already have run, fully or partly. Check before "
                 "you decide. Approve runs it again. Deny leaves things as they are and tells the agent that the outcome is "
                 "unknown.")
_SAME_ACTION = ("The same action was cut off earlier in this task, and nobody knows how far it got, so it may already have run, "
                "fully or partly. That is why Buddy asks, also when a rule would allow it. Check before you decide. Approve runs it. "
                "Deny leaves things as they are.")
_STARTED_BEFORE = ("[Buddy] This action was started once before and cut off, and that start may also have had an effect. Check the "
                   "real state if that matters.")
# These two stand before the result, where they stay when an old result is shortened.
_INTERRUPTED = ("[Buddy] The user interrupted this step in order to send a message. What follows may be only a part, and the "
                "action may have partly happened. Check the real state before you rely on it.")

_EMPTY_NOTE = BUDDY_NOTE + "Your last reply was empty. Continue with a tool call, or give the final result."
_KEY_REFUSED = ("The call contained Buddy's API key, so it did not run. Leave the key out. Buddy adds it to its own "
                "requests by itself.")
_CUT_NOTE = BUDDY_NOTE + "Your last reply was cut off because it was too long. Continue in smaller steps."


# ------------------------------------------------------------------ arguments


class ArgumentError(ValueError):
    """The arguments are not usable. The message is for the model."""


def parse_arguments(text: str) -> dict[str, Any]:
    """Parse strictly, so that what is shown, checked and run is one and the same."""
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        made = dict(pairs)
        if len(made) != len(pairs):
            raise ArgumentError("The arguments name the same field twice.")
        return made

    def refuse(name: str) -> Any:
        raise ArgumentError(f"{name} is not valid JSON.")

    if not text.strip():
        return {}
    if text.startswith(TOO_DEEP):
        raise ArgumentError(f"The arguments are nested too deeply. At most {MAX_NESTING} levels are possible.")
    if text.startswith(KEY_LEFT_OUT):
        raise ArgumentError(_KEY_REFUSED)
    try:
        parsed = json.loads(text, object_pairs_hook=unique, parse_constant=refuse)
    except ArgumentError:
        raise
    except (ValueError, RecursionError) as error:
        raise ArgumentError(f"The arguments are not valid JSON: {error}") from None
    if not isinstance(parsed, dict):
        raise ArgumentError("The arguments must be one JSON object.")
    if _nested_too_deeply(parsed):
        raise ArgumentError(f"The arguments are nested too deeply. At most {MAX_NESTING} levels are possible.")
    try:
        json.dumps(parsed, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:
        raise ArgumentError("The arguments hold a broken character (half of a surrogate pair).") from None
    return parsed


_TYPES: dict[str, Callable[[Any], bool]] = {
    "object": lambda value: isinstance(value, dict),
    "array": lambda value: isinstance(value, list),
    "string": lambda value: isinstance(value, str),
    "boolean": lambda value: isinstance(value, bool),
    "integer": lambda value: isinstance(value, int) and not isinstance(value, bool),
    "number": lambda value: isinstance(value, (int, float)) and not isinstance(value, bool),
    "null": lambda value: value is None,
}


def schema_problem(schema: dict[str, Any], value: Any, where: str = "") -> str | None:
    """The first way ``value`` breaks a JSON Schema (the subset that tools use), or None."""
    name = where or "The arguments"
    for key in ("anyOf", "oneOf"):
        if key in schema:
            problems = [schema_problem(option, value, where or "value") for option in schema[key]]
            if all(problems):
                return f"{name} matches none of the accepted forms ({problems[0]})"
    kinds = schema.get("type")
    if kinds is not None:
        kinds = [kinds] if isinstance(kinds, str) else kinds
        if not any(_TYPES[kind](value) for kind in kinds):
            return f"{name} must be {' or '.join(kinds)}"
    if "enum" in schema and value not in schema["enum"]:
        return f"{name} must be one of {json.dumps(schema['enum'])}"
    if "const" in schema and value != schema["const"]:
        return f"{name} must be {json.dumps(schema['const'])}"
    if isinstance(value, dict):
        return _object_problem(schema, value, where)
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            return f"{name} needs at least {schema['minItems']} items"
        if len(value) > schema.get("maxItems", len(value)):
            return f"{name} takes at most {schema['maxItems']} items"
        if isinstance(schema.get("items"), dict):
            for index, item in enumerate(value):
                problem = schema_problem(schema["items"], item, f"{where}[{index}]")
                if problem:
                    return problem
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            return f"{name} is too short"
        if len(value) > schema.get("maxLength", len(value)):
            return f"{name} is longer than {schema['maxLength']} characters"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if value < schema.get("minimum", value):
            return f"{name} must be at least {schema['minimum']}"
        if value > schema.get("maximum", value):
            return f"{name} must be at most {schema['maximum']}"
    return None


def _object_problem(schema: dict[str, Any], value: dict[str, Any], where: str) -> str | None:
    name = where or "The arguments"
    known = schema.get("properties", {})
    for field in schema.get("required", []):
        if field not in value:
            return f"{name} must have the field {field!r}"
    # At the top level, an unknown field means that the model mistook the tool for another one.
    extra = schema.get("additionalProperties", bool(where))
    for field, item in value.items():
        rule = known.get(field, extra)
        if rule is False:
            return f"{name} has an unknown field {field!r}. Known fields: {', '.join(known) or 'none'}"
        if isinstance(rule, dict):
            problem = schema_problem(rule, item, f"{where}.{field}" if where else field)
            if problem:
                return problem
    return None


# --------------------------------------------------------------------- helpers


def visible(text: str, one_line: bool = False) -> str:
    """Show control and direction characters as escapes, so text cannot disguise itself on an approval card."""
    out = []
    for char in str(text).replace("\r\n", "\n"):
        if char == "\n" and not one_line or char == "\t":
            out.append(char)
        elif unicodedata.category(char) in ("Cc", "Cf", "Co", "Cs", "Zl", "Zp"):
            out.append(f"\\u{ord(char):04x}" if ord(char) > 0xFF else f"\\x{ord(char):02x}")
        else:
            out.append(char)
    return "".join(out)


def _awake_clock() -> Callable[[], float]:
    """Seconds that do not advance while the PC sleeps. ``time.monotonic`` does advance on Windows."""
    if sys.platform != "win32":
        return time.monotonic
    query = ctypes.WinDLL("kernel32").QueryUnbiasedInterruptTime
    query.argtypes, query.restype = [ctypes.POINTER(ctypes.c_ulonglong)], ctypes.c_int

    def read() -> float:
        ticks = ctypes.c_ulonglong()
        query(ctypes.byref(ticks))
        return ticks.value / 1e7

    return read


awake_seconds = _awake_clock()


def _sha(*parts: str) -> str:
    digest = hashlib.sha256()
    for part in parts:
        data = part.encode("utf-8", "replace")
        digest.update(len(data).to_bytes(8, "big") + data)
    return digest.hexdigest()


def _canonical(arguments: str) -> str:
    try:
        return json.dumps(json.loads(arguments), sort_keys=True)
    except (ValueError, RecursionError):
        return arguments


def _same_action(one: str, two: str) -> bool:
    """Whether two calls of one tool ask for the same effect. How long a command may take makes no difference to that."""
    found = []
    for text in (one, two):
        try:
            value = json.loads(text)
        except (ValueError, RecursionError):
            value = None
        found.append(_canonical(json.dumps({name: item for name, item in value.items() if name != "timeout_seconds"})
                                if isinstance(value, dict) else text))
    return found[0] == found[1]


class _Step(threading.Event):
    """Set when its one step must stop, or when the whole run must. Tools and the model client get this event."""

    def __init__(self, run: threading.Event) -> None:
        super().__init__()
        self._run = run

    @property
    def interrupted(self) -> bool:
        """The user wants only this step to stop."""
        return super().is_set() and not self._run.is_set()

    def is_set(self) -> bool:
        return super().is_set() or self._run.is_set()

    def wait(self, timeout: float | None = None) -> bool:
        end = None if timeout is None else time.monotonic() + timeout
        while not self.is_set():
            left = 0.05 if end is None else min(0.05, end - time.monotonic())
            if left <= 0:
                return False
            self._run.wait(left)
        return True


class _Run:
    """State of one run of one task. Nothing here is needed after a crash."""

    def __init__(self, task: Task, cancel: threading.Event, seconds_left: float) -> None:
        self.task = task
        self.cancel = cancel
        self.seconds_left = max(0.0, seconds_left)
        self.started = awake_seconds()
        self.saved = 0.0
        self.timed_out = False
        self.parked = False  # once True, another worker may own the task
        self.context: ToolContext | None = None
        self.done = threading.Event()
        self.scale = 1.0
        self.step = _Step(cancel)

    def next_step(self) -> None:
        """Call this before looking whether the user wants a message read now. A wish after that look stops this step."""
        self.step = _Step(self.cancel)

    @property
    def used(self) -> float:
        return awake_seconds() - self.started

    def unsaved(self) -> float:
        used = self.used
        fresh, self.saved = used - self.saved, used
        return fresh


class AgentLoop:
    def __init__(self, config: "Config", store: Store, audit: "AuditLog", llm: Any, tools: dict[str, Tool],
                 policy: Policy, services: dict[str, Any]) -> None:
        self.config = config
        self.store = store
        self.audit = Record.of(audit, store)
        self.llm = llm
        self.tools = tools
        self.policy = policy
        self.services = services
        self.context = ContextBuilder(config, store, llm, services)
        self._runs: dict[str, list[_Run]] = {}
        self._runs_lock = threading.Lock()

    def interrupt(self, task_id: str) -> bool:
        """Stop what this task does right now, so that it reads the waiting messages. Mark them as urgent first.

        False when nothing runs, or when the message has been read already: then nothing is stopped.
        """
        with self._runs_lock:
            steps = [run.step for run in self._runs.get(task_id, ()) if not run.parked]
        if not steps or self.store.urgent_since(task_id) is None:
            return False
        for step in steps:
            step.set()
        return True

    # ------------------------------------------------------------------ one run

    def run(self, task: Task, cancel: threading.Event) -> None:
        """Work on a RUNNING task until it ends, waits, or ``cancel`` is set.

        ``cancel`` without a cancel request in the store means that Buddy is stopping: the task goes back
        to the queue. The loop may set ``cancel`` itself, so each run needs its own event.
        """
        left = self.config.limits.max_active_seconds - self.store.usage_since_prompt(task.id)["active_seconds"]
        run = _Run(task, cancel, left)
        watcher = threading.Thread(target=self._watch, args=(run,), name=f"watch-{task.id}", daemon=True)
        watcher.start()
        with self._runs_lock:
            self._runs.setdefault(task.id, []).append(run)
        try:
            self._work(run)
        except Exception as error:
            if run.parked:
                # The task's state is saved already, and another worker may have it. Only the log can still be told.
                self.audit.note("system", task.id, action="error", where="after parking",
                                 error=f"{type(error).__name__}: {error}")
            else:
                self._crashed(run, error)
        finally:
            with self._runs_lock:
                self._runs[task.id].remove(run)
                if not self._runs[task.id]:
                    del self._runs[task.id]
            run.done.set()
            watcher.join(5)
            self.store.add_usage(task.id, active_seconds=run.unsaved())

    def _watch(self, run: _Run) -> None:
        """Set ``cancel`` when time is up, or when a cancel request arrived through another process."""
        while not run.done.wait(0.5):
            left = run.seconds_left - run.used
            if run.cancel.is_set():
                return
            if left <= 0:
                run.timed_out = True
                run.cancel.set()
                return
            context = run.context
            if context is not None:
                context.deadline = time.monotonic() + left  # stays right after the PC slept
            try:
                current = self.store.get_task(run.task.id)
            except Exception:
                continue
            if current is not None and current.cancel_requested and not run.done.is_set():
                run.cancel.set()
                return

    def _crashed(self, run: _Run, error: Exception) -> None:
        current = self.store.get_task(run.task.id)
        if isinstance(error, (Conflict, LLMError, LogFailure)) and (
                run.cancel.is_set() or current is not None and current.cancel_requested):
            self._stop(run)
            return
        if isinstance(error, LogFailure):
            # Nothing ran since the last saved step. The task waits in the queue, approvals included, and the
            # runner takes no task while the log does not work.
            run.parked = True
            self.store.recover_task(run.task.id, error=str(error))
            return
        text = (error.message if isinstance(error, LLMError)
                else f"Buddy hit an internal error: {type(error).__name__}: {error}")
        self._end(run, TaskStatus.FAILED, error=self.audit.redact(text))

    def _work(self, run: _Run) -> None:
        overflows = empty = cut = 0
        after_overflow: float | None = None
        problem = self._folder_problem(run.task)
        if problem:
            self._end(run, TaskStatus.FAILED, error=problem)
            return
        while True:
            if run.cancel.is_set():
                self._stop(run)
                return
            if run.used >= run.seconds_left:
                self._end(run, TaskStatus.FAILED, error=self._time_problem())
                return
            run.next_step()
            open_calls = self.store.open_calls(run.task.id)
            if open_calls:
                for call in open_calls:
                    run.next_step()
                    if run.cancel.is_set():
                        break
                    if self._must_read_first(call):
                        self._refuse(run, call, CallState.DENIED, _NOT_STARTED,
                                     "The user wrote a message first. Read it before you go on.")
                    elif not self._handle(run, call):
                        return
                continue
            if self._read_messages(run):
                overflows = empty = cut = 0
                after_overflow = None

            messages = self.store.messages(run.task.id)
            last = messages[-1] if messages else None
            if last is not None and last.role == "assistant" and str(last.content).strip():
                # A final reply ends the task as it is saved, so this one was cut off and then Buddy stopped.
                self.store.append_message(run.task.id, "user", _CUT_NOTE)
                continue
            problem = self._limit_reached(run) or self._repeating(run, last)
            if problem:
                self._end(run, TaskStatus.FAILED, error=problem)
                return

            limit = self.context.limit() / run.scale
            if after_overflow is not None:
                limit = min(limit, after_overflow)
            view: list[dict[str, Any]] = []
            tools = self._offered(run.task)
            schemas = tool_schemas(tools)
            try:
                view = self.context.prepare(run.task, tools, run.step, limit)
                reply = self.llm.complete(view, schemas, run.step, run.task.id)
            except LLMError as error:
                if run.step.is_set():
                    continue
                if error.context_overflow and view and overflows < MAX_OVERFLOWS:
                    overflows += 1
                    after_overflow = 0.6 * min(limit, estimate_tokens(view, schemas))
                    continue
                if error.context_overflow:
                    error.message = self._too_long(run.task, error.message)
                raise
            if reply.tokens_in > 0:
                run.scale = min(3.0, max(0.5, reply.tokens_in / max(1, estimate_tokens(view, schemas))))

            usage = {"tokens_in": reply.tokens_in, "tokens_out": reply.tokens_out, "active_seconds": run.unsaved()}
            is_empty = not reply.text.strip() and not reply.tool_calls
            is_cut = reply.finish_reason == "length" and not reply.tool_calls
            final = not reply.tool_calls and not is_empty and (not is_cut or cut >= MAX_CUT_REPLIES)
            self.store.append_assistant(run.task.id, reply.text, reply.tool_calls, usage, final=final)
            if final:
                current = self.store.get_task(run.task.id)
                if current is not None and current.status is TaskStatus.DONE:
                    run.parked = True
                    self.audit.note("task", run.task.id, status="done")
                    return
                if current is None or current.cancel_requested:
                    run.cancel.set()  # a cancel request came first
                # Otherwise the user wrote something meanwhile. It is read next.
            elif is_empty:
                empty += 1
                if empty >= MAX_EMPTY_REPLIES:
                    self._end(run, TaskStatus.FAILED, error=f"The model gave {empty} empty replies in a row.")
                    return
                self.store.append_message(run.task.id, "user", _CUT_NOTE if is_cut else _EMPTY_NOTE)
            elif is_cut:
                cut += 1
                self.store.append_message(run.task.id, "user", _CUT_NOTE)
            else:
                empty = cut = 0

    def _all_tools(self, task: Task) -> dict[str, Tool]:
        """Every tool that this task could have, looked up anew for each step: connectors come and go."""
        connectors, found = self.services.get("connectors"), {}
        if connectors is not None:
            try:
                found = {name: tool for name, tool in connectors.tools(task.id).items() if "__" in name}
            except Exception as error:
                self.audit.note("system", task.id, action="error", where="connectors", error=f"{type(error).__name__}: {error}")
        found.update(self.tools)  # a built-in tool can never be replaced
        if self.store.groups.of_lasting_task(task.id) is None:
            found = {name: tool for name, tool in found.items() if name not in IN_GROUPS_ONLY}
        return found

    def _offered(self, task: Task) -> dict[str, Tool]:
        """Those that the model is told of. What the task's Buddy may not use is left out, and refused if it asks anyway."""
        can = self.store.groups.can(task.id)
        return {name: tool for name, tool in self._all_tools(task).items() if may_use(name, can)}

    def _folder_problem(self, task: Task) -> str | None:
        """The user may have taken the group's folder out of the allowed ones since the group was made."""
        if task.group_id is None:
            return None
        try:
            if PathGuard(self.config, Path(task.workspace)).resolve(".").is_dir():
                return None
        except (PathError, OSError):
            pass
        return f"The folder of this group, {task.workspace}, does not exist or is not one of the allowed folders."

    def _too_long(self, task: Task, said: str) -> str:
        """The model refused even the shortest version of the history. Only the user can do something about it."""
        own = [message for message in self.store.messages(task.id) if is_users_own(message)]
        length = len(str(own[-1].content)) if own else 0
        return (f"This is too long for the model, although Buddy shortened what it could. Your newest message has {length:,} "
                "characters. Send a shorter message, or put the long text into a file in the workspace and ask Buddy to read it in "
                "parts. If your message is short, the setting api.context_tokens is larger than what this model can read. "
                f"The server said: {said}")

    def _must_read_first(self, call: ToolCall) -> bool:
        """The user wants a message read now, so nothing new of this step starts.

        What the user approved after that wish still runs. A call that a crash cut off keeps its question, a card
        keeps waiting, and a call that waits for others is collected as usual.
        """
        if call.state not in (CallState.PROPOSED, CallState.APPROVED):
            return False
        since = self.store.urgent_since(call.task_id)
        if since is None or call.state is CallState.PROPOSED:
            return since is not None
        approval = self.store.approval_for_call(call.id)
        return approval is None or approval.decided_at is None or approval.decided_at < since

    def _read_messages(self, run: _Run) -> bool:
        """Take what the user wrote into the history. The limits start again, as they do for a finished task."""
        if not self.store.has_unread(run.task.id):
            return False
        self.store.add_usage(run.task.id, active_seconds=run.unsaved())
        messages = self.store.read_user_messages(run.task.id)
        if messages:
            run.seconds_left = run.used + self.config.limits.max_active_seconds
            if any(item.turn and item.turn["starts"] for item in messages):
                try:
                    self.context.fold(run.task)
                except Exception as error:  # it only saves room, so it never ends a turn
                    self.audit.note("system", run.task.id, action="error", where="fold", error=f"{type(error).__name__}: {error}")
            self.audit.note("message", run.task.id, action="read", messages=[item.id for item in messages])
        return bool(messages)

    def _stop(self, run: _Run) -> None:
        current = self.store.get_task(run.task.id)
        if current is None or current.status is not TaskStatus.RUNNING:
            return
        if current.cancel_requested:
            self._end(run, TaskStatus.CANCELLED, error="Cancelled.")
        elif run.timed_out and not self._has_time(run):
            self._end(run, TaskStatus.FAILED, error=self._time_problem())
        else:
            run.parked = True
            self.store.set_task_status(run.task.id, TaskStatus.QUEUED, expect=TaskStatus.RUNNING)
            current = self.store.get_task(run.task.id)
            self.audit.note("task", run.task.id, status=current.status.value if current else None,
                             reason="Its time starts again" if run.timed_out else "Buddy is stopping")

    def _has_time(self, run: _Run) -> bool:
        """The time may have run out in the very moment in which a message gave the task new time."""
        self.store.add_usage(run.task.id, active_seconds=run.unsaved())
        return self.store.usage_since_prompt(run.task.id)["active_seconds"] < self.config.limits.max_active_seconds

    def _end(self, run: _Run, status: TaskStatus, error: str) -> None:
        run.parked = True
        self.store.add_usage(run.task.id, active_seconds=run.unsaved())  # not part of the time that a message may give
        if self.store.set_task_status(run.task.id, status, error=error, expect=TaskStatus.RUNNING):
            current = self.store.get_task(run.task.id)
            goes_on = current is not None and not current.status.terminal
            self.audit.note("task", run.task.id, status=status.value, error=error,
                             **({"goes_on": "a message of the user waited"} if goes_on else {}))

    # ------------------------------------------------------------------- limits

    def _time_problem(self) -> str:
        return f"The task reached its limit of {self.config.limits.max_active_seconds} seconds of active time."

    def _limit_reached(self, run: _Run) -> str | None:
        used, limits = self.store.usage_since_prompt(run.task.id), self.config.limits
        if used["steps"] >= limits.max_steps:
            return f"The task reached its limit of {limits.max_steps} steps."
        if used["tokens"] >= limits.max_tokens:
            return f"The task reached its limit of {limits.max_tokens} tokens."
        most = None if run.task.group_id is None else self.store.groups.out_of_tokens(run.task.group_id)
        return None if most is None else f"The group reached its limit of {most:,} tokens for one message of the user."

    def _repeating(self, run: _Run, last: Any) -> str | None:
        """Warn about identical calls with identical results, and give the reason to stop after too many."""
        since = self.store.usage_since_prompt(run.task.id)["seq"]
        calls = [call for call in self.store.calls(run.task.id) if call.message_seq > since]
        count, first = 0, None
        for call in reversed(calls):
            key = (call.tool, _canonical(call.arguments), call.state, call.result)
            first = first or key
            if key != first:
                break
            count += 1
        if count >= REPEAT_LIMIT:
            return f"The model made the same {calls[-1].tool} call {count} times in a row with the same result."
        if count >= REPEAT_WARNING and last is not None and last.role == "tool":
            self.store.append_message(
                run.task.id, "user",
                f"{BUDDY_NOTE}You made the same {calls[-1].tool} call {count} times in a row and got the same result. "
                f"Try something else, or finish and say what blocks you. The task ends after {REPEAT_LIMIT}.")
        return None

    # -------------------------------------------------------------------- calls

    def _tool_context(self, run: _Run, call: ToolCall) -> ToolContext:
        left = max(0.0, run.seconds_left - run.used)
        run.context = ToolContext(
            task_id=run.task.id, call_id=call.id, depth=run.task.depth, workspace=Path(run.task.workspace),
            config=self.config, store=self.store, audit=self.audit, cancel=run.step, services=self.services,
            deadline=time.monotonic() + left)
        return run.context

    def _handle(self, run: _Run, call: ToolCall) -> bool:
        """Take one open call as far as it can go. False when this run must stop now."""
        ctx = self._tool_context(run, call)
        tool = self._all_tools(run.task).get(call.tool)
        if call.state is CallState.SUSPENDED:
            return self._resume(run, call, tool, ctx)
        if call.state is CallState.WAITING:
            approval = self.store.approval_for_call(call.id)
            if approval is not None and approval.status is ApprovalStatus.PENDING:
                run.parked = True
                self.store.set_task_status(run.task.id, TaskStatus.WAITING_APPROVAL, expect=TaskStatus.RUNNING)
                return False
            self.store.set_call_state(call.id, CallState.PROPOSED)
        interrupted = call.state is CallState.RUNNING

        if tool is None:
            if interrupted:
                return self._ask_recovery(run, call, None, {}, ctx)
            self.audit.write("tool_proposed", run.task.id, call_id=call.id, tool=call.tool, arguments=call.arguments)
            return self._refuse(run, call, CallState.ERROR,
                                f"There is no tool named {call.tool!r}. Tools: {', '.join(sorted(self._offered(run.task)))}.")
        try:
            if self.audit.mask_secrets(call.arguments) != call.arguments:  # saved before Buddy knew the key
                raise ArgumentError(_KEY_REFUSED)
            args = parse_arguments(call.arguments)
            problem = schema_problem(tool.parameters, args)
            if problem:
                raise ArgumentError(problem + ".")
        except ArgumentError as error:
            if interrupted:
                return self._ask_recovery(run, call, tool, {}, ctx)
            self.audit.write("tool_proposed", run.task.id, call_id=call.id, tool=call.tool, arguments=call.arguments)
            return self._refuse(run, call, CallState.ERROR, str(error),
                                "The call contained Buddy's API key. Leave the key out." if str(error) == _KEY_REFUSED else None)

        if interrupted:
            still_read = self.policy.risk_of(tool, args, ctx) is Risk.READ and not tool.always_ask
            if call.risk is not Risk.READ or not still_read:
                return self._ask_recovery(run, call, tool, args, ctx)
        if call.state is CallState.APPROVED:
            approval = self.store.approval_for_call(call.id)
            if approval is not None and approval.status is ApprovalStatus.APPROVED:
                return self._run_approved(run, call, tool, args, ctx, approval)
        if self.store.may_have_run(call.id):  # no rule and no switch decides about it, however it came here
            return self._ask_recovery(run, call, tool, args, ctx)

        self.audit.write("tool_proposed", run.task.id, call_id=call.id, tool=call.tool, arguments=args)
        decision, risk = self.policy.assess(tool, args, ctx)
        if decision.verdict is not Verdict.DENY and (risk is not Risk.READ or tool.always_ask) and self.store.action_in_doubt(
                run.task.id, call.tool, lambda text: _same_action(text, call.arguments), call.id):
            self.audit.write("tool_decision", run.task.id, call_id=call.id, tool=call.tool, verdict=Verdict.ASK.value,
                             reason="The same action was cut off before.", risk=None if risk is None else risk.value)
            return self._ask(run, call, tool, args, ctx, risk, ApprovalKind.RECOVERY, notice=_SAME_ACTION)
        self.audit.write("tool_decision", run.task.id, call_id=call.id, tool=call.tool, verdict=decision.verdict.value,
                         reason=decision.reason, risk=None if risk is None else risk.value)
        if decision.verdict is Verdict.ALLOW and risk is not None:
            return self._execute(run, call, tool, args, ctx, risk, decision.reason)
        if decision.verdict is Verdict.ASK:
            return self._ask(run, call, tool, args, ctx, risk, ApprovalKind.ACTION, decision.offers)
        return self._refuse(run, call, CallState.DENIED, f"Not permitted: {decision.reason}")

    def _refuse(self, run: _Run, call: ToolCall, state: CallState, reason: str, again: str | None = None) -> bool:
        """End a call that does not run now. ``again`` is the reason without "did not run", for a call that may have run
        before a crash. It is the same as ``reason`` when that says nothing of the kind."""
        text = disarm(self.audit.redact(f"[Buddy] {reason}"))
        said = self.store.refuse_call(call.id, state, text, disarm(self.audit.redact(reason if again is None else again)))
        self.audit.note("tool_end", run.task.id, call_id=call.id, tool=call.tool,
                        state=state.value if said == text else CallState.ERROR.value, reason=reason if said == text else said)
        return True

    # ---------------------------------------------------------------- approvals

    def _card(self, tool: Tool | None, call: ToolCall, args: dict[str, Any], ctx: ToolContext) -> tuple[str, str]:
        """Summary and detail for the user. A tool function that breaks never hides the raw arguments."""
        shown_args = json.dumps(args, indent=2, ensure_ascii=False) if args else call.arguments
        raw = f"Tool: {call.tool}\nArguments:\n{shown_args}"
        summary, detail = f"Use {call.tool}", raw
        if tool is not None:
            try:
                summary = str(tool.summary(copy.deepcopy(args), ctx)) or summary
            except Exception as error:
                summary = f"Use {call.tool} (Buddy could not describe it: {type(error).__name__})"
            if tool.detail is not None:
                try:
                    detail = str(tool.detail(copy.deepcopy(args), ctx)) or raw
                except Exception as error:
                    detail = f"(Buddy could not prepare the detail: {type(error).__name__}: {error})\n\n{raw}"
        # Only the real key is hidden, never a guess: the card must show what will run.
        mask = self.audit.mask_secrets
        return visible(mask(summary), one_line=True), visible(mask(detail))

    @staticmethod
    def _fingerprint(call: ToolCall, risk: Risk | None, summary: str, detail: str) -> str:
        """What was approved: the exact arguments, then what the card showed.

        Browser and desktop tools check their own target when they run, because looking at the approval
        card can itself change which window is in front. For them only the arguments and the risk count.
        """
        shown = _sha(summary, detail) if risk in (Risk.WRITE, Risk.EXECUTE) else ""
        return f"{_sha(call.id, call.tool, call.arguments)}:{_sha(risk.value if risk else 'unknown', shown)}"

    def _ask(self, run: _Run, call: ToolCall, tool: Tool | None, args: dict[str, Any], ctx: ToolContext,
             risk: Risk | None, kind: ApprovalKind, offers: Any = (), notice: str = "") -> bool:
        summary, detail = self._card(tool, call, args, ctx)
        fingerprint = self._fingerprint(call, risk, summary, detail)
        if kind is ApprovalKind.ACTION and self.store.may_have_run(call.id):
            kind, offers, notice = ApprovalKind.RECOVERY, (), f"{_MAY_HAVE_RUN}\n\n{notice}".rstrip()
        if kind is ApprovalKind.RECOVERY:
            summary = f"May already have run: {summary}"
        if notice:
            detail = f"{notice}\n\n{detail}"
        approval = self.store.create_approval(run.task.id, call.id, kind, summary, detail, list(offers),
                                              TaskStatus.WAITING_APPROVAL, fingerprint=fingerprint, risk=risk)
        run.parked = True
        self.audit.note("approval", run.task.id, approval_id=approval.id, call_id=call.id,
                         approval_kind=kind.value, status="pending", summary=summary)
        return False

    def _ask_recovery(self, run: _Run, call: ToolCall, tool: Tool | None, args: dict[str, Any],
                      ctx: ToolContext) -> bool:
        risk = None if tool is None else self.policy.risk_of(tool, args, ctx)
        return self._ask(run, call, tool, args, ctx, risk, ApprovalKind.RECOVERY, notice=_MAY_HAVE_RUN)

    def _run_approved(self, run: _Run, call: ToolCall, tool: Tool, args: dict[str, Any], ctx: ToolContext,
                      approval: Approval) -> bool:
        refusal = self.policy.forbidden(tool, args, ctx)
        if refusal is not None:
            return self._refuse(run, call, CallState.DENIED, f"Not permitted: {refusal}")
        risk = self.policy.risk_of(tool, args, ctx)
        summary, detail = self._card(tool, call, args, ctx)
        shown = self.store.approval_fingerprints(call.id)
        now = self._fingerprint(call, risk, summary, detail)
        if not shown or shown[-1].split(":")[0] != now.split(":")[0]:
            return self._refuse(run, call, CallState.ERROR,
                                "The arguments are not the ones that were approved, so the action did not run.",
                                "The arguments are not the ones that were approved.")
        if shown[-1] != now:
            if len(shown) >= MAX_REASKS:
                return self._refuse(run, call, CallState.ERROR,
                                    "The target of this action kept changing between approval and run, so it did not run.",
                                    "The target of this action kept changing between approval and run.")
            since = "" if self.store.may_have_run(call.id) else "It has not run since then. "
            return self._ask(run, call, tool, args, ctx, risk, ApprovalKind.ACTION, notice=(
                f"Something changed after you approved this, so what you saw is no longer what would happen. {since}"
                "Please look again."))
        return self._execute(run, call, tool, args, ctx, risk, "Approved by the user.", approval.id, summary)

    # ------------------------------------------------------------------ running

    def _execute(self, run: _Run, call: ToolCall, tool: Tool, args: dict[str, Any], ctx: ToolContext,
                 risk: Risk | None, reason: str, approval_id: str | None = None, summary: str | None = None) -> bool:
        if summary is None:
            summary = self._card(tool, call, args, ctx)[0]
        # Logged first: if that fails, this raises, and the action does not run.
        self.audit.write("tool_start", run.task.id, call_id=call.id, tool=tool.name, summary=summary,
                         risk=None if risk is None else risk.value, approval_id=approval_id, reason=reason)
        try:
            self.store.set_call_state(call.id, CallState.RUNNING, risk=risk, summary=summary,
                                      allowed_by="all_commands" if reason == ALL_COMMANDS_REASON else None)
        except Conflict:
            self.audit.note("tool_end", run.task.id, call_id=call.id, tool=tool.name, state="not run")
            raise
        return self._finish(run, call, tool, args, ctx, tool.run, risk, CallState.RUNNING)

    def _finish(self, run: _Run, call: ToolCall, tool: Tool, args: dict[str, Any], ctx: ToolContext, action: Any,
                risk: Risk | None, state: CallState) -> bool:
        """Call ``action`` and save what it gives. ``state`` is the call's state while it runs."""
        outcome: Any
        try:
            outcome = action(copy.deepcopy(args), ctx)
            for turn in range(MAX_REASKS):
                if not isinstance(outcome, AskAgain) or state is not CallState.RUNNING or run.step.interrupted or run.cancel.is_set() \
                        or not self.policy.goes_on(tool, risk):
                    break
                refusal = self.policy.forbidden(tool, args, ctx)  # the button may lead to another place now
                if refusal is not None or turn == MAX_REASKS - 1:
                    reason = "The page kept changing. Read it again." if refusal is None else f"Not permitted: {refusal}"
                    outcome = ToolResult(f"{reason} {_NOTHING_SENT}", is_error=True)
                else:
                    outcome = action(copy.deepcopy(args), ctx)  # the tool compares with the page as it is now
            if isinstance(outcome, AskAgain) and state is not CallState.RUNNING:
                raise TypeError("a tool may ask again only before it has done anything, not after waiting")
            if not isinstance(outcome, (ToolResult, Suspend, AskAgain)):
                raise TypeError(f"the tool returned {type(outcome).__name__}")
        except Exception as error:
            outcome = ToolResult(f"The tool failed: {type(error).__name__}: {error}", is_error=True)

        current = self.store.get_call(call.id)
        if current is None or current.state is not state:
            run.parked = True  # the tool parked the call itself, for example with a question
            self.audit.note("tool_end", run.task.id, call_id=call.id, tool=tool.name, state="suspended")
            return False
        if run.step.interrupted and isinstance(outcome, ToolResult):
            outcome.text = f"{_INTERRUPTED}\n{outcome.text}"
        if isinstance(outcome, Suspend):
            return self._suspend(run, call, tool, args, ctx, outcome, state)
        if isinstance(outcome, AskAgain):
            return self._ask_again(run, call, tool, args, ctx, outcome.notice)
        if risk is Risk.READ and state is CallState.RUNNING and run.cancel.is_set() and self._only_stopping(run):
            return True  # not saved: the call stays RUNNING and is read again after the restart
        self._save_result(run, call, tool, outcome)
        return True

    def _ask_again(self, run: _Run, call: ToolCall, tool: Tool, args: dict[str, Any], ctx: ToolContext,
                   notice: str) -> bool:
        """The tool found that its target changed, and has sent nothing. Put the call back to the user.

        The call goes from RUNNING to WAITING together with the new approval. After a crash before that it is
        still RUNNING, and the recovery question comes instead.
        """
        self.audit.note("tool_end", run.task.id, call_id=call.id, tool=tool.name, state="asked again")
        def refuse(state: CallState, reason: str) -> bool:
            return self._refuse(run, call, state, f"{reason} {_NOTHING_SENT}", f"{reason} This time nothing was sent.")

        if run.cancel.is_set() and not self._only_stopping(run):
            return refuse(CallState.ERROR, "The task was stopped.")
        if run.step.interrupted:
            return refuse(CallState.ERROR, "The user wrote a message first.")
        refusal = self.policy.forbidden(tool, args, ctx)
        if refusal is not None:
            return refuse(CallState.DENIED, f"Not permitted: {refusal}")
        if len(self.store.approval_fingerprints(call.id)) >= MAX_REASKS:
            return refuse(CallState.ERROR, "The target of this action kept changing between approval and run.")
        risk = self.policy.risk_of(tool, args, ctx)
        self.audit.note("tool_decision", run.task.id, call_id=call.id, tool=tool.name, verdict=Verdict.ASK.value,
                        reason="The target changed just before the action, so the user is asked again.",
                        risk=None if risk is None else risk.value)
        # The notice may hold text from a page. The marks keep it from passing for Buddy's own words.
        lines = visible(self.audit.mask_secrets(notice)).split("\n")
        sent = "This time nothing was sent." if self.store.may_have_run(call.id) else "Nothing was sent yet."
        reason = "\n".join([f"Buddy asks because something changed just before this action. {sent} What changed:", *(f"  | {line}" for line in lines)])
        try:
            return self._ask(run, call, tool, args, ctx, risk, ApprovalKind.ACTION,
                             self.policy.offers_for(tool, risk, args, ctx), reason)
        except Conflict:
            run.cancel.set()  # a cancel request came in between; the next check ends the task
            return refuse(CallState.ERROR, "The task was stopped.")

    def _only_stopping(self, run: _Run) -> bool:
        current = self.store.get_task(run.task.id)
        return not run.timed_out and current is not None and not current.cancel_requested

    def _suspend(self, run: _Run, call: ToolCall, tool: Tool, args: dict[str, Any], ctx: ToolContext,
                 outcome: Suspend, state: CallState) -> bool:
        try:
            if state is CallState.SUSPENDED and not (
                    outcome.status is TaskStatus.WAITING_CHILDREN and self.store.children_of_call(call.id)):
                raise ValueError("a resumed tool cannot wait again")  # except for a child that got more to do
            if outcome.status is TaskStatus.WAITING_INPUT:
                # The tool did not ask by itself, so its question becomes the card.
                question = str(args.get("question") or self._card(tool, call, args, ctx)[0])
                self.store.create_approval(run.task.id, call.id, ApprovalKind.QUESTION, visible(question), "", (),
                                           TaskStatus.WAITING_INPUT)
            else:
                self.store.suspend_call(call.id, outcome.status)
        except ValueError as error:
            self._save_result(run, call, tool, ToolResult(f"The tool failed: {error}", is_error=True))
            return True
        run.parked = True
        self.audit.note("tool_end", run.task.id, call_id=call.id, tool=tool.name, state="suspended",
                         waits_for=outcome.status.value)
        return False

    def _resume(self, run: _Run, call: ToolCall, tool: Tool | None, ctx: ToolContext) -> bool:
        """Collect what the call waited for. The state stays SUSPENDED, so a crash here repeats only this."""
        approval = self.store.approval_for_call(call.id)
        if approval is not None and approval.status is ApprovalStatus.PENDING:
            run.parked = True
            self.store.set_task_status(run.task.id, TaskStatus.WAITING_INPUT, expect=TaskStatus.RUNNING)
            return False
        if tool is None:
            return self._refuse(run, call, CallState.ERROR, f"The tool {call.tool!r} is no longer available.")
        if tool.resume is None:
            if approval is not None and approval.status is ApprovalStatus.ANSWERED:
                text = f"[Buddy] The user answered: {approval.answer}"
                self.store.finish_call(call.id, CallState.DONE, text, disarm(text))
                return True
            return self._refuse(run, call, CallState.ERROR, f"The tool {call.tool!r} cannot continue after waiting.")
        try:
            args = parse_arguments(call.arguments)
        except ArgumentError as error:
            return self._refuse(run, call, CallState.ERROR, str(error))
        return self._finish(run, call, tool, args, ctx, tool.resume, call.risk, CallState.SUSPENDED)

    def _save_result(self, run: _Run, call: ToolCall, tool: Tool, result: ToolResult) -> None:
        text, data = self.audit.redact(result.text), dict(result.data)
        if self.store.may_have_run(call.id):
            text = f"{_STARTED_BEFORE}\n{text}"
        limit = max(200, self.config.limits.tool_output_chars)
        folder, output = self.config.data_dir / "outputs" / run.task.id, None
        if len(text) > limit:
            path = self._keep(folder / f"{call.id}.txt", text.encode("utf-8", "replace"))
            left_out, tail = len(text) - limit, limit // 4
            text = (f"{text[: limit - tail]}\n[Buddy left out {left_out} characters here. Ask for a smaller part "
                    f"if you need it.]\n{text[-tail:]}")
            if path:
                data["full_output"], output = path, Path(path).name
        images = [self._keep(folder / f"{call.id}-{index}.png", png) for index, png in enumerate(result.images)]
        if any(images):
            data["images"] = [path for path in images if path]
        framed: Any = frame_output(call.id, tool.name, text, result.is_error, self.store.mark_for(run.task.id))
        if result.images and self.config.api.images:
            framed = [{"type": "text", "text": framed}, *[image_part(data, picture_type(data) or "image/png") for data in result.images]]
        elif result.images:
            framed += "\n[Buddy left out an image: images are turned off in the settings.]"
        state = CallState.ERROR if result.is_error else CallState.DONE
        self.store.finish_call(call.id, state, text, framed, self._ui_data(data), files=result.data.get("files", ()),
                               output=output, images=[Path(path).name for path in images if path])
        self.audit.note("tool_end", run.task.id, call_id=call.id, tool=tool.name, state=state.value,
                         characters=len(result.text), sha256=_sha(result.text))

    def _ui_data(self, data: dict[str, Any]) -> dict[str, Any]:
        try:
            shaped = json.dumps(data, default=str)
            if len(shaped) <= MAX_UI_DATA:
                return json.loads(self.audit.redact(shaped))
        except (TypeError, ValueError):
            pass
        return {key: data[key] for key in ("full_output", "images") if key in data}

    @staticmethod
    def _keep(path: Path, content: bytes) -> str | None:
        """Save output for the user. A full disk must not lose the result itself."""
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        except OSError:
            return None
        return str(path)
