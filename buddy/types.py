"""Shared types for every Buddy module.

This file is the contract between modules. It imports nothing from the rest of
the package, so any module can import it without a cycle.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Union

if TYPE_CHECKING:
    from .audit import AuditLog
    from .config import Config
    from .store import Store


class TaskStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    WAITING_INPUT = "waiting_input"
    WAITING_CHILDREN = "waiting_children"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def terminal(self) -> bool:
        return self in (TaskStatus.DONE, TaskStatus.FAILED, TaskStatus.CANCELLED)

    @property
    def waiting(self) -> bool:
        return self in (
            TaskStatus.WAITING_APPROVAL,
            TaskStatus.WAITING_INPUT,
            TaskStatus.WAITING_CHILDREN,
        )


class CallState(str, Enum):
    """Life of one tool call. Persisted before and after every transition."""

    PROPOSED = "proposed"  # the model asked for it, policy has not decided
    WAITING = "waiting"  # an approval is pending
    APPROVED = "approved"  # may run, has not started
    RUNNING = "running"  # started; after a crash its outcome is unknown
    SUSPENDED = "suspended"  # started, waiting for a user answer or child tasks
    DONE = "done"
    ERROR = "error"
    DENIED = "denied"

    @property
    def finished(self) -> bool:
        return self in (CallState.DONE, CallState.ERROR, CallState.DENIED)


class Risk(str, Enum):
    READ = "read"  # no side effect, safe to repeat
    WRITE = "write"  # changes files or Buddy's own state
    EXECUTE = "execute"  # runs a program
    EXTERNAL = "external"  # acts on another system, such as a web page
    CONTROL = "control"  # drives the desktop, or extends the agent itself


class Verdict(str, Enum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


class ApprovalKind(str, Enum):
    ACTION = "action"  # may this tool call run?
    RECOVERY = "recovery"  # this call was running at a crash; run it again?
    QUESTION = "question"  # the agent asked the user something


class ApprovalStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    ANSWERED = "answered"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class RuleOffer:
    """A standing rule the user may accept together with an approval."""

    tool: str
    match: str  # "exact" | "prefix" | "folder" | "host" | "any"
    value: str
    label: str  # shown on the button, for example: Always allow writes in C:\work


@dataclass(frozen=True)
class Decision:
    verdict: Verdict
    reason: str
    offers: tuple[RuleOffer, ...] = ()


@dataclass
class ToolResult:
    text: str
    is_error: bool = False
    images: list[bytes] = field(default_factory=list)  # PNG or JPEG bytes
    data: dict[str, Any] = field(default_factory=dict)  # for the UI, never sent to the model


@dataclass(frozen=True)
class Suspend:
    """Returned by a tool that must wait. The worker thread is released.

    The loop marks the call SUSPENDED and the task ``status``. When the task is
    queued again the loop calls ``Tool.resume`` instead of ``Tool.run``.
    """

    status: TaskStatus


@dataclass(frozen=True)
class AskAgain:
    """Returned by ``Tool.run`` when the target changed since the user approved, and nothing was sent.

    "Nothing" means no click, key or text. If the pointer or the cursor was moved, ``notice`` or the
    new detail says so. The loop asks once more, with ``notice`` above the new detail, and counts it
    against its limit of questions for one call. It asks even when a standing rule covers the call. Never return this
    after any effect, and never from ``Tool.resume``.
    """

    notice: str


@dataclass
class ToolContext:
    task_id: str
    call_id: str
    depth: int
    workspace: Path
    config: "Config"
    store: "Store"
    audit: "AuditLog"
    cancel: threading.Event  # set on stop, cancel, or time limit
    services: dict[str, Any]  # "browser", "processes", "skills", "runner"
    deadline: float  # time.monotonic() value


ToolRun = Callable[[dict[str, Any], ToolContext], Union[ToolResult, Suspend, AskAgain]]


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]  # JSON Schema, type "object"
    run: ToolRun
    # Risk may depend on the arguments. It must be computed from the arguments
    # and local state only, never from text that a page, file or command produced.
    risk: Callable[[dict[str, Any], ToolContext], Risk]
    # One line in plain words for the approval card. It must show the real target.
    summary: Callable[[dict[str, Any], ToolContext], str]
    # Full detail for the approval card: the whole command, or a diff.
    detail: Callable[[dict[str, Any], ToolContext], str] | None = None
    offers: Callable[[dict[str, Any], ToolContext], list[RuleOffer]] | None = None
    # A refusal that no approval can override, or None. For example: outside the allowed folders.
    forbid: Callable[[dict[str, Any], ToolContext], str | None] | None = None
    resume: ToolRun | None = None
    always_ask: bool = False  # standing rules never apply


@dataclass
class ToolCallRequest:
    provider_id: str
    name: str
    arguments: str  # raw JSON text from the model; may be invalid


@dataclass
class LLMReply:
    text: str
    tool_calls: list[ToolCallRequest]
    finish_reason: str
    tokens_in: int
    tokens_out: int
    reasoning: str = ""


class LLMError(Exception):
    """An API failure. ``message`` carries the server's own words, redacted."""

    def __init__(self, message: str, status: int | None = None, retryable: bool = False,
                 context_overflow: bool = False) -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.retryable = retryable
        self.context_overflow = context_overflow


@dataclass
class Task:
    id: str
    title: str
    prompt: str
    status: TaskStatus
    workspace: str
    source: str  # "user" | "schedule" | "trigger" | "agent" | "group"
    parent_id: str | None
    parent_call_id: str | None
    schedule_id: str | None
    depth: int
    created_at: float  # time.time()
    updated_at: float
    started_at: float | None
    finished_at: float | None
    result: str | None
    error: str | None
    steps: int
    tokens_in: int
    tokens_out: int
    active_seconds: float
    cancel_requested: bool
    pinned: bool = False
    buddy_id: str | None = None  # the Buddy that does it; None for an ordinary task
    group_id: str | None = None  # this is a Buddy's lasting task in a group, or below one
    repeated: bool = False  # create_task found it by its key and made nothing new


@dataclass
class Message:
    task_id: str
    seq: int
    role: str  # "system" | "user" | "assistant" | "tool"
    content: Any  # str, or a list of OpenAI content parts
    tool_calls: list[dict[str, Any]] | None  # OpenAI shape, assistant only
    tool_call_id: str | None  # provider id, tool only
    archived: bool  # replaced by a summary; kept for the record, not sent
    # The user's files: {"path", "name", "size", and perhaps "sha256", "picture"}. The text does not name them.
    attachments: list[dict[str, Any]] = field(default_factory=list)
    id: str | None = None  # of a message that the user added later; it stays the same when the message is read
    pending: bool = False  # the user wrote it while the task worked, and it is not read yet: seq is 0
    turn: dict[str, Any] | None = None  # it stands for messages of a group: see Groups.read_turn
    note: bool = False  # Buddy the program wrote it, in the role "user": a note, a summary, or what started the task


@dataclass
class ToolCall:
    id: str
    task_id: str
    message_seq: int  # the assistant message that asked for it
    position: int
    provider_id: str
    tool: str
    arguments: str
    state: CallState
    risk: Risk | None
    summary: str
    result: str | None
    started_at: float | None
    finished_at: float | None


@dataclass
class TaskFile:
    """What the steps of a task did to one file, taken together. Commands do not report theirs."""

    n: int  # its number in this task; it does not change when more happens
    call_id: str  # the latest step
    path: str
    change: str  # "created" | "changed" | "deleted"
    folder: bool
    kept: str | None  # the content from before the first change, in Buddy's trash
    sha256: str | None  # after the latest change, if the tool said so
    at: float


@dataclass
class SearchPlace:
    """One message of a task or group, or the text of a note, in which words were found."""

    n: int  # Message.seq of a task, GroupMessage.n of a group; 1 for a note
    who: str  # "user" | "assistant" | "note" | "schedule" | "system" | a Buddy's name
    buddy: bool  # ``who`` is a Buddy's name
    text: str  # a part of it, in one line
    spots: list[list[int]]  # [begin, end] of each word in ``text``
    at: float


@dataclass
class SearchHit:
    kind: str  # "task" | "note" | "group"
    id: str
    title: str
    spots: list[list[int]]  # in the title
    places: list[SearchPlace]  # empty when only the title fits
    at: float  # the last change
    parent_id: str | None = None  # of a subtask


@dataclass
class Trigger:
    """Starts work when something happens. See ``triggers.py``."""

    id: str
    title: str
    prompt: str
    workspace: str
    kind: str  # "files" | "page"
    spec: dict[str, Any]  # see triggers.checked_spec
    buddy_id: str | None
    group_id: str | None
    enabled: bool
    # It is off because: "user" | "often" (too many runs) | "loop" (it seems to start itself) | "restless" (the part of the page
    # never stands still) | "problem" | "restored". Or "away" while it is on: its folder cannot be read for a while, and it goes on
    # by itself.
    why: str | None
    problem: str | None  # why the last look failed, or the reason in words
    last_checked_at: float | None
    last_fired_at: float | None
    last_task_id: str | None
    ignore_loops: bool  # the user says that the files are not Buddy's, so only the hourly limit counts
    runs_last_hour: int
    runs_today: int  # since midnight on this PC, those that the user started by hand included
    created_at: float


# What a Buddy may use. It can only take away: rules and cards stay the same.
CAPABILITIES = ("files", "change_files", "commands", "browser", "desktop", "connectors")


@dataclass
class Buddy:
    id: str
    name: str
    colour: str
    job: str  # its standing instructions, written or approved by the user
    skills: list[str]  # it looks at these first
    can: list[str]  # of CAPABILITIES
    created_at: float
    updated_at: float
    deleted: bool = False
    version: int = 1  # another one after each change


@dataclass
class Group:
    id: str
    title: str
    folder: str
    lead: str  # the id of the Buddy that answers when nobody is named
    members: list[str]  # ids
    state: str  # "active" | "limit" (it waits for the user) | "stopped"
    why: str | None  # which limit: "messages" | "tokens"
    handover: bool  # whether Buddies may give each other work
    message_limit: int  # for each message of the user
    token_limit: int
    used: int  # messages of Buddies since the user last wrote
    created_at: float
    updated_at: float
    version: int = 1  # another one after each change of its settings or members, not after messages


@dataclass
class GroupMessage:
    n: int  # counts from 1 in each group
    id: str
    group_id: str
    sender: str  # "user" | "schedule" (one that the user made; ``name`` is its title) | "buddy" | "system" (Buddy the program, about the one in buddy_id)
    buddy_id: str | None
    name: str  # the sender's name at that time; empty for the user
    text: str
    attachments: list[dict[str, Any]]  # of the user
    to: list[str]  # ids
    kind: str  # "request" | "answer" (to the ones in ``to``) | "note"
    task_id: str | None  # the lasting task that wrote it
    from_seq: int | None  # with a reply: the messages of that task that belong to the turn
    to_seq: int | None
    at: float
    event: str | None = None  # what started it, with "schedule": data, not the user's words


@dataclass
class CallRecord:
    """What a step left in ``data_dir/outputs/<task id>``: names of files, without a folder."""

    call_id: str
    output: str | None  # the full output, when the model got only a part
    images: list[str]


@dataclass
class Approval:
    id: str
    task_id: str
    call_id: str
    kind: ApprovalKind
    status: ApprovalStatus
    summary: str
    detail: str
    offers: list[RuleOffer]
    answer: str | None
    created_at: float
    decided_at: float | None
    decided_by: str | None


@dataclass
class Rule:
    id: str
    tool: str
    match: str
    value: str
    created_at: float
    created_by: str


@dataclass
class Schedule:
    id: str
    title: str
    prompt: str
    workspace: str
    kind: str  # "once" | "interval" | "cron"
    spec: str  # ISO local time | seconds | five-field cron
    enabled: bool
    next_run_at: float | None
    last_run_at: float | None
    created_at: float
    buddy_id: str | None = None  # this Buddy does the task
    group_id: str | None = None  # it writes to this group instead of starting a task


@dataclass
class Note:
    id: str
    title: str
    body: str
    tags: list[str]
    created_at: float
    updated_at: float
    task_id: str | None = None  # the task that made it; None for the user, or when nobody noted it
    changed_by: str | None = None  # the task that changed it last; None for the user
    buddy_id: str | None = None  # only this Buddy sees it; None for everybody
    looked: bool = True  # the user has seen this text: he wrote it, or it was on a card, or he kept it
    own: bool = True  # the user wrote, changed or kept it, so no rule lets a task change it


@dataclass
class Suggestion:
    """What Buddy would like to remember from finished work. It counts for nothing until the user saves it. See ``learning.py``."""

    id: str
    task_id: str  # it goes with this task
    kind: str  # "skill" (a new one) | "fix" (of a skill) | "note"
    target: str  # the name of the skill, or the title of the note
    file: str  # the file of the skill that a fix changes; else empty
    old: str  # what a fix replaces; else empty
    text: str  # the skill, the new text of a fix, or the note
    reason: str
    evidence: str  # the user's own words, checked against his messages. Empty when it comes from Buddy's own work
    created_at: float


@dataclass
class Event:
    seq: int
    task_id: str | None
    kind: str
    payload: dict[str, Any]
    created_at: float
