"""SQLite storage. Everything Buddy must remember after a crash lives here.

Rules that every method keeps:

- A change that touches several rows is one ``BEGIN IMMEDIATE`` transaction.
- Every state change appends an ``Event`` in the same transaction.
- A finished task and a finished call never change state again, except that
  ``continue_task`` starts a finished task anew.
- When a task ends, its open calls get a result and its pending approvals are
  cancelled in the same transaction, so the history stays valid.

Errors: ``NotFound`` for an unknown id, ``Conflict`` when the current state does
not allow the change (a second decision, a finished task), ``ValueError`` for bad input.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import stat
import threading
import time
import weakref
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

from .paths import long_form
from .schedule import next_run
from .search import composed, folded
from .tools import one_line, plain_tag
from .types import (
    Approval,
    ApprovalKind,
    ApprovalStatus,
    CallRecord,
    CallState,
    Event,
    GroupMessage,
    Message,
    Note,
    Risk,
    Rule,
    RuleOffer,
    Schedule,
    Suggestion,
    Task,
    TaskFile,
    TaskStatus,
    ToolCall,
    ToolCallRequest,
)

SCHEMA_VERSION = 1
MATCH_KINDS = ("exact", "prefix", "folder", "host", "any", "tool")
MAX_RECOVERIES = 5
MAX_ATTACHMENTS = 20
ALL_NOTES = "*"
KEEP_TASK_KEYS = 86400.0
MAX_TITLE = 200
MAX_FILES_PER_CALL = 1000
_SAME: Any = object()  # an argument that was left out, where None means something
PAUSED_KEY = "runner.paused"
PAUSED_WHY_KEY = "runner.paused_reason"
UNCONFIRMED_KEY = "rules.unconfirmed"
ALL_COMMANDS_KEY = "policy.all_commands"  # read and set it with the functions in policy.py
# What the user may have turned off since an older copy of the database was made. The tray keys belong to web/corner.py.
OFF_AFTER_RESTORE = (ALL_COMMANDS_KEY, "tray.icon", "tray.words", "connectors.on")
MARK_KEY = "context.secret"
COUNTED_KEY = "skills.counted_since"  # before that nobody counted the uses of skills
# {"on", "since"}: what ended before ``since`` is not looked at. It is not in OFF_AFTER_RESTORE, because without it learning is on.
LEARNING_KEY = "learning"
_REVIEWS_KEY = "learning.reviews"  # {"day", "count"}: requests to the model today
# The user denied the card ``a`` and wrote a message instead.
ANSWERED_INSTEAD = ("EXISTS (SELECT 1 FROM user_input i WHERE i.task_id=a.task_id AND i.urgent_at IS NOT NULL AND i.turn=0"
                    " AND i.created_at BETWEEN a.decided_at AND a.decided_at+2)")
MAX_REVIEW_TRIES = 2  # for one state of a task: a review that a new task or a crash cut off is begun once more
MAX_NESTING = 50
TOO_DEEP = "(nested too deeply"  # these two stand for arguments that were not kept, and never run
KEY_LEFT_OUT = "(held the API key"
_TERMINAL_SQL = "('done','failed','cancelled')"

OUTCOME_UNKNOWN = (
    "[Buddy] This action was interrupted and its outcome is unknown. It may have happened fully, "
    "partly or not at all. Check the real state before you continue, and do not assume either way."
)

# Fits the index ``calls_unknown`` word for word. The text above must keep its beginning, also in later versions.
_UNKNOWN_SQL = ("c.result>='[Buddy] This action was interrupted and its outcome is unknown' AND"
                " c.result<'[Buddy] This action was interrupted and its outcome is unknown~'")

# When a call ended, compared with others: the row of its result. Its number only grows, while the clock of the PC can be set back.
_WRITTEN_SQL = ("(SELECT m.rowid FROM messages m WHERE m.task_id=c.task_id AND m.seq>c.message_seq AND m.role='tool'"
                " AND m.tool_call_id=c.provider_id ORDER BY m.seq LIMIT 1)")

# Without FTS5: the words of each note, folded once.
_WORDS_SQL = "WITH w AS MATERIALIZED (SELECT id AS of, note_words(title, body, tags) AS words FROM notes)"

_TERMINAL = ("done", "failed", "cancelled")
_WAITING = ("waiting_approval", "waiting_input", "waiting_children")
_FINISHED_CALL = ("done", "error", "denied")

_SCHEMA = """
CREATE TABLE tasks (
    n INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    prompt TEXT NOT NULL,
    status TEXT NOT NULL,
    workspace TEXT NOT NULL,
    source TEXT NOT NULL,
    parent_id TEXT,
    parent_call_id TEXT,
    schedule_id TEXT,
    depth INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    result TEXT,
    error TEXT,
    steps INTEGER NOT NULL DEFAULT 0,
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    active_seconds REAL NOT NULL DEFAULT 0,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    recoveries INTEGER NOT NULL DEFAULT 0,
    base_seq INTEGER NOT NULL DEFAULT 0,
    base_steps INTEGER NOT NULL DEFAULT 0,
    base_tokens INTEGER NOT NULL DEFAULT 0,
    base_active REAL NOT NULL DEFAULT 0
);
CREATE INDEX tasks_status ON tasks(status, created_at, n);
CREATE INDEX tasks_parent ON tasks(parent_id);
CREATE INDEX tasks_parent_call ON tasks(parent_call_id);
CREATE INDEX tasks_schedule ON tasks(schedule_id, status);

CREATE TABLE messages (
    task_id TEXT NOT NULL REFERENCES tasks(id),
    seq INTEGER NOT NULL,
    place INTEGER NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    tool_calls TEXT,
    tool_call_id TEXT,
    archived INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    PRIMARY KEY (task_id, seq)
);

CREATE TABLE calls (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    message_seq INTEGER NOT NULL,
    position INTEGER NOT NULL,
    provider_id TEXT NOT NULL,
    tool TEXT NOT NULL,
    arguments TEXT NOT NULL,
    state TEXT NOT NULL,
    risk TEXT,
    summary TEXT NOT NULL DEFAULT '',
    result TEXT,
    started_at REAL,
    finished_at REAL
);
CREATE INDEX calls_task ON calls(task_id, message_seq, position);

CREATE TABLE approvals (
    n INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    task_id TEXT NOT NULL REFERENCES tasks(id),
    call_id TEXT NOT NULL REFERENCES calls(id),
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    summary TEXT NOT NULL,
    detail TEXT NOT NULL,
    offers TEXT NOT NULL,
    answer TEXT,
    fingerprint TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    decided_at REAL,
    decided_by TEXT
);
CREATE INDEX approvals_status ON approvals(status, n);
CREATE INDEX approvals_call ON approvals(call_id, n);
CREATE UNIQUE INDEX approvals_one_pending ON approvals(call_id) WHERE status = 'pending';

CREATE TABLE rules (
    id TEXT PRIMARY KEY,
    tool TEXT NOT NULL,
    match TEXT NOT NULL,
    value TEXT NOT NULL,
    created_at REAL NOT NULL,
    created_by TEXT NOT NULL,
    UNIQUE (tool, match, value)
);

CREATE TABLE schedules (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    prompt TEXT NOT NULL,
    workspace TEXT NOT NULL,
    kind TEXT NOT NULL,
    spec TEXT NOT NULL,
    enabled INTEGER NOT NULL,
    next_run_at REAL,
    last_run_at REAL,
    created_at REAL NOT NULL
);

CREATE TABLE notes (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    tags TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX events_task ON events(task_id, seq);

CREATE TABLE skills (name TEXT PRIMARY KEY, sha256 TEXT NOT NULL, approved_at REAL NOT NULL);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE sessions (
    token_hash TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    data TEXT NOT NULL
);
"""

# What came after the first release. The schema version stays, because an older Buddy can go on with the file: it names
# the columns when it writes into tasks, messages and calls. It does not do so for the other tables, so those never
# get a column. It also does not know the tables here, so nothing in them may refer to a table of its own with a
# foreign key, or it could not delete there. What it leaves behind goes at the next start.
# Every INSERT here names its columns, so that a later Buddy can add some to any table and still go back to this one.
_ADDED_COLUMNS = (
    ("calls", "allowed_by", "TEXT"),
    ("tasks", "pinned", "INTEGER NOT NULL DEFAULT 0"),
    ("messages", "attachments", "TEXT"),
    ("messages", "input_id", "TEXT"),
    # 0.3.0
    ("tasks", "buddy_id", "TEXT"),
    ("tasks", "group_id", "TEXT"),
    ("messages", "turn", "TEXT"),
    ("user_input", "turn", "INTEGER NOT NULL DEFAULT 0"),
    ("buddies", "version", "INTEGER NOT NULL DEFAULT 1"),
    ("buddy_groups", "version", "INTEGER NOT NULL DEFAULT 1"),
    ("buddy_groups", "stopped_n", "INTEGER NOT NULL DEFAULT 0"),  # the last message when work was stopped
    ("group_members", "stop_told", "INTEGER NOT NULL DEFAULT 0"),  # up to which stop this Buddy knows of it
    # 0.4.0
    ("group_messages", "event", "TEXT"),
    ("call_files", "state", "TEXT"),  # what stood there when the tool was done: size, time and number of the file
)
_ADDED_TABLES = """
CREATE TABLE IF NOT EXISTS user_input (
    n INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    task_id TEXT NOT NULL,
    key TEXT,
    digest TEXT NOT NULL,
    text TEXT NOT NULL,
    attachments TEXT NOT NULL,
    created_at REAL NOT NULL,
    urgent_at REAL,
    after_cancel INTEGER NOT NULL,
    seq INTEGER,
    UNIQUE (task_id, key)
);
CREATE INDEX IF NOT EXISTS user_input_unread ON user_input(task_id) WHERE seq IS NULL;
CREATE TABLE IF NOT EXISTS call_files (
    n INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    call_id TEXT NOT NULL,
    path TEXT NOT NULL,
    change TEXT NOT NULL,
    folder INTEGER NOT NULL,
    kept TEXT,
    sha256 TEXT,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS call_files_task ON call_files(task_id, n);
CREATE TABLE IF NOT EXISTS call_records (
    call_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    output TEXT,
    images TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS call_records_task ON call_records(task_id);
CREATE TABLE IF NOT EXISTS task_keys (key TEXT PRIMARY KEY, digest TEXT NOT NULL, task_id TEXT NOT NULL, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS note_tasks (note_id TEXT PRIMARY KEY, task_id TEXT, changed_by TEXT);
CREATE TABLE IF NOT EXISTS note_owners (note_id TEXT PRIMARY KEY, buddy_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS schedule_groups (schedule_id TEXT PRIMARY KEY, group_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS schedule_buddies (schedule_id TEXT PRIMARY KEY, buddy_id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS buddies (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    name_key TEXT NOT NULL,
    colour TEXT NOT NULL,
    job TEXT NOT NULL,
    skills TEXT NOT NULL,
    can TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    deleted INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS buddy_groups (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    folder TEXT NOT NULL,
    lead TEXT NOT NULL,
    handover INTEGER NOT NULL,
    message_limit INTEGER NOT NULL,
    token_limit INTEGER NOT NULL,
    state TEXT NOT NULL,
    why TEXT,
    used INTEGER NOT NULL,
    tokens_base INTEGER NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS group_members (
    group_id TEXT NOT NULL,
    buddy_id TEXT NOT NULL,
    task_id TEXT,
    seen_n INTEGER NOT NULL,
    place INTEGER NOT NULL,
    PRIMARY KEY (group_id, buddy_id)
);
CREATE TABLE IF NOT EXISTS group_messages (
    group_id TEXT NOT NULL,
    n INTEGER NOT NULL,
    id TEXT NOT NULL UNIQUE,
    key TEXT,
    digest TEXT NOT NULL,
    sender TEXT NOT NULL,
    buddy_id TEXT,
    name TEXT NOT NULL,
    text TEXT NOT NULL,
    attachments TEXT NOT NULL,
    recipients TEXT NOT NULL,
    kind TEXT NOT NULL,
    event TEXT,
    task_id TEXT,
    from_seq INTEGER,
    to_seq INTEGER,
    created_at REAL NOT NULL,
    PRIMARY KEY (group_id, n),
    UNIQUE (group_id, key)
);
CREATE TABLE IF NOT EXISTS group_turns (
    t INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id TEXT NOT NULL,
    buddy_id TEXT NOT NULL,
    state TEXT NOT NULL,
    cause TEXT NOT NULL,
    message_n INTEGER NOT NULL,
    task_id TEXT,
    first_seq INTEGER,
    created_at REAL NOT NULL,
    started_at REAL,
    ended_at REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS group_turns_open ON group_turns(group_id, buddy_id, state) WHERE state<>'done';
CREATE INDEX IF NOT EXISTS group_turns_task ON group_turns(task_id) WHERE state='running';
CREATE TABLE IF NOT EXISTS group_requests (
    r INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id TEXT NOT NULL,
    message_n INTEGER NOT NULL,
    asker TEXT NOT NULL,
    asked TEXT NOT NULL,
    state TEXT NOT NULL,
    answer_n INTEGER
);
CREATE INDEX IF NOT EXISTS group_requests_open ON group_requests(group_id) WHERE state='open';
CREATE TABLE IF NOT EXISTS triggers (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    prompt TEXT NOT NULL,
    workspace TEXT NOT NULL,
    kind TEXT NOT NULL,
    spec TEXT NOT NULL,
    buddy_id TEXT,
    group_id TEXT,
    enabled INTEGER NOT NULL,
    why TEXT,
    problem TEXT,
    problems INTEGER NOT NULL,
    known TEXT NOT NULL,
    fired TEXT NOT NULL,
    day TEXT NOT NULL DEFAULT '',
    day_runs INTEGER NOT NULL DEFAULT 0,
    loops INTEGER NOT NULL DEFAULT 0,
    restless INTEGER NOT NULL DEFAULT 0,
    problem_since REAL,
    on_since REAL NOT NULL DEFAULT 0,
    ignore_loops INTEGER NOT NULL DEFAULT 0,
    last_checked_at REAL,
    last_fired_at REAL,
    last_task_id TEXT,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS trigger_files (
    trigger_id TEXT NOT NULL,
    path TEXT NOT NULL,
    size INTEGER NOT NULL,
    changed INTEGER NOT NULL,
    PRIMARY KEY (trigger_id, path)
);
-- 0.5.0: notes and skills. ``looked``: the user has seen this text. ``own``: the user wrote, changed or kept it.
CREATE TABLE IF NOT EXISTS note_checks (note_id TEXT PRIMARY KEY, looked INTEGER NOT NULL, own INTEGER NOT NULL, stamp REAL NOT NULL);
CREATE TABLE IF NOT EXISTS skill_uses (
    skill TEXT NOT NULL,
    task_id TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    used_at REAL NOT NULL,
    failed INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (skill, task_id)
);
-- 0.5.0, what Buddy learned (learning.py)
CREATE TABLE IF NOT EXISTS suggestions (
    n INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    task_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    target TEXT NOT NULL,
    file TEXT NOT NULL,
    old TEXT NOT NULL,
    text TEXT NOT NULL,
    reason TEXT NOT NULL,
    evidence TEXT NOT NULL,
    keys TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS suggestions_task ON suggestions(task_id);
CREATE TABLE IF NOT EXISTS task_reviews (
    task_id TEXT PRIMARY KEY,
    seq INTEGER NOT NULL,
    begun INTEGER NOT NULL,
    tries INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS suggestion_keys (key TEXT PRIMARY KEY, created_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS refused_suggestions (n INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL, created_at REAL NOT NULL);
"""
_TASK_TABLES = ("user_input", "call_files", "call_records", "suggestions", "task_reviews", "refused_suggestions")


class StoreError(Exception):
    """Base class for refusals by the store."""


class NotFound(StoreError):
    """No row has this id."""


class Conflict(StoreError):
    """The current state does not allow this change."""


class _Connection:
    """Closes its SQLite connection when the owning thread ends."""

    def __init__(self, path: str) -> None:
        self.raw = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
        self.raw.row_factory = sqlite3.Row
        self.raw.execute("PRAGMA busy_timeout=30000")
        self.raw.execute("PRAGMA synchronous=FULL")
        self.raw.execute("PRAGMA foreign_keys=ON")
        self.raw.execute("PRAGMA secure_delete=ON")  # what the user deletes is overwritten, not only given up
        self.raw.create_function("note_words", 3, lambda title, body, tags: fold(f"{title} {body} {' '.join(json.loads(tags))}"))

    def close(self) -> None:
        self.raw.close()

    def __del__(self) -> None:
        try:
            self.raw.close()
        except Exception:
            pass


def _new_id() -> str:
    return secrets.token_hex(8)


def _clean(text: str) -> str:
    # A lone surrogate from broken input cannot be stored as UTF-8. "?" would be a wildcard, so not that.
    return text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


def _nested_too_deeply(value: Any) -> bool:
    level = [value]
    for _ in range(MAX_NESTING + 1):
        level = [item for outer in level if isinstance(outer, (dict, list))
                 for item in (outer.values() if isinstance(outer, dict) else outer)]
        if not level:
            return False
    return True


def _without(value: Any, hide: Callable[[str], str]) -> Any:
    if isinstance(value, str):
        return hide(value)
    if isinstance(value, dict):
        return {hide(name): _without(item, hide) for name, item in value.items()}
    return [_without(item, hide) for item in value] if isinstance(value, list) else value


def fold(text: str) -> str:
    return folded(composed(text))


# Words that say nothing about what a task is about, English and Turkish.
_COMMON_WORDS = frozenset(fold("""
the and for that this with you are from have has had not but was were will would can could should into onto your our
their there then than them they what when where which who how why all any some each every also just only please make
use get let its it's out about after before over under more most other such very been being does did done one two new
bir ve ile bu şu için ama veya gibi daha çok her olan olarak ben sen biz siz var yok mı mi mu mü da de ki ne nasıl
neden lütfen sonra önce kadar bana beni sana onu bunu şunu yap yaz bak hem ise tüm
""").split())


def telling_words(text: str, most: int = 40) -> list[str]:
    """Words to find notes with. Of long ones only the beginning counts, so that endings make no difference."""
    found: dict[str, None] = {}
    for word in re.findall(r"\w+", fold(text)):
        if len(word) >= 3 and word not in _COMMON_WORDS and "_" not in word:
            found.setdefault(word[:max(5, len(word) // 2)] if len(word) > 6 else word)
        if len(found) >= most:
            break
    return list(found)


def _with_folded(text: str) -> str:
    """For the index of the notes: the text, and its words once more as ``telling_words`` has them, where that can matter.

    SQLite folds letters as well, but not all, such as the i without a dot. The text itself stays for an older Buddy.
    """
    more = dict.fromkeys(fold(word) for word in re.findall(r"\w+", composed(text)) if not word.isascii())
    return f"{text}\n{' '.join(more)}" if more else text


def as_seen(now: Any, expect: Mapping[str, Any] | None) -> None:
    """Refuse a change from a form that was opened on an older state."""
    for name, value in (expect or {}).items():
        if not hasattr(now, name):
            raise ValueError(f"Unknown field: {name}.")
        if getattr(now, name) != value:
            raise Conflict("It was changed meanwhile. Look at it again.")


def file_state(path: str | Path) -> str | None:
    """Size, time and number of a file: the same as long as nobody writes, replaces or removes it."""
    try:
        info = os.stat(long_form(Path(path)), follow_symlinks=False)
    except (OSError, ValueError):
        return None
    return f"{info.st_size} {info.st_mtime_ns} {info.st_ino}"


def _states_of(files: Any) -> dict[str, str]:
    """What a tool left at the places that it reported."""
    paths = [item.get("path") for item in files[:MAX_FILES_PER_CALL] if isinstance(item, dict) and item.get("change") != "deleted"
             ] if isinstance(files, (list, tuple)) else []
    found = {path: _folder_state(path) or file_state(path) for path in paths if isinstance(path, str) and path}
    return {path: state for path, state in found.items() if state is not None}


def _folder_state(path: str) -> str | None:
    """For a folder: its files, at most ``MAX_FILES_PER_CALL``, each with its state. Links are not followed."""
    top, found = long_form(Path(path)), {}
    todo = [top]
    try:
        while todo:
            with os.scandir(todo.pop()) as entries:
                for entry in entries:
                    if entry.stat(follow_symlinks=False).st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        todo.append(entry.path)
                    elif (state := file_state(entry.path)) is not None:
                        found[os.path.relpath(entry.path, top)] = state
                    if len(found) >= MAX_FILES_PER_CALL:
                        return json.dumps(found)
    except NotADirectoryError:
        return None
    except OSError:
        pass  # what was seen so far
    return json.dumps(found)


def _title(prompt: str) -> str:
    line = " ".join(prompt.split())
    return line if len(line) <= 80 else line[:77] + "..."


class Store:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._open: weakref.WeakSet[_Connection] = weakref.WeakSet()
        self._open_lock = threading.Lock()
        self._closed = False
        # SQLite serialises writers too. This lock makes threads here wait in line instead of polling.
        self._write_lock = threading.Lock()
        self._changed = threading.Condition()
        self._hide: Callable[[str], str] = str
        self._migrate()
        from .groups import Groups  # it builds on this module

        self.groups = Groups(self)
        from .search import Search
        from .triggers import Triggers

        self.triggers = Triggers(self)
        with self._tx() as con:
            Search.make(con)
        self.finder = Search(self)
        self.finder.tidy()

    # ------------------------------------------------------------------ plumbing

    def _con(self) -> sqlite3.Connection:
        held: _Connection | None = getattr(self._local, "con", None)
        if held is None:
            with self._open_lock:
                if self._closed:
                    raise StoreError("The store is closed.")
                held = _Connection(str(self.path))
                self._open.add(held)
            self._local.con = held
        return held.raw

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        con = self._con()
        with self._write_lock:
            con.execute("BEGIN IMMEDIATE")
            try:
                yield con
                con.execute("COMMIT")
            except BaseException:
                if con.in_transaction:
                    con.execute("ROLLBACK")
                raise
        with self._changed:
            self._changed.notify_all()

    def _migrate(self) -> None:
        con = self._con()
        con.execute("PRAGMA journal_mode=WAL")
        with self._tx() as con:
            version = con.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise StoreError(
                    f"{self.path} was written by a newer Buddy (schema {version}, this one knows {SCHEMA_VERSION})."
                )
            if version == 0:
                for statement in _SCHEMA.split(";\n"):
                    if statement.strip():
                        con.execute(statement)
                try:
                    con.execute("CREATE VIRTUAL TABLE notes_fts USING fts5(id UNINDEXED, title, body, tags)")
                except sqlite3.OperationalError:
                    pass  # this SQLite has no FTS5; search falls back to LIKE
                con.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            checked = con.execute("SELECT 1 FROM sqlite_master WHERE name='note_checks'").fetchone() is not None
            for statement in _ADDED_TABLES.split(";\n"):
                if statement.strip():
                    con.execute(statement)
            for table, column, kind in _ADDED_COLUMNS:
                if column not in {row["name"] for row in con.execute(f"PRAGMA table_info({table})")}:
                    con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
            con.execute("CREATE INDEX IF NOT EXISTS calls_open ON calls(tool) WHERE finished_at IS NULL")
            con.execute(f"CREATE INDEX IF NOT EXISTS calls_unknown ON calls(tool) WHERE {_UNKNOWN_SQL.replace('c.', '')}")
            con.execute("CREATE INDEX IF NOT EXISTS tasks_group ON tasks(group_id) WHERE group_id IS NOT NULL")
            for table in _TASK_TABLES:
                con.execute(f"DELETE FROM {table} WHERE task_id NOT IN (SELECT id FROM tasks)")
            for table, column, of in (("note_tasks", "note_id", "notes"), ("note_owners", "note_id", "notes"),
                                      ("note_checks", "note_id", "notes"), ("schedule_buddies", "schedule_id", "schedules"),
                                      ("schedule_groups", "schedule_id", "schedules")):
                con.execute(f"DELETE FROM {table} WHERE {column} NOT IN (SELECT id FROM {of})")
            self._check_notes(con, first=not checked)
            con.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?,?)", (COUNTED_KEY, json.dumps(time.time())))
        self._fts = con.execute("SELECT 1 FROM sqlite_master WHERE name='notes_fts'").fetchone() is not None

    @staticmethod
    def _check_notes(con: sqlite3.Connection, first: bool) -> None:
        """Notes that an older Buddy wrote. It says who did, but not whether there was a card.

        The ones from before the first start with this table count as looked at. Later ones, from a time when the user went
        back to the older Buddy, do so only if the user wrote them. Their words in the index are completed here, each note once.
        """
        new = set()
        for row in con.execute("SELECT n.id, n.created_at, n.updated_at, t.task_id, t.changed_by, c.own FROM notes n"
                               " LEFT JOIN note_tasks t ON t.note_id=n.id LEFT JOIN note_checks c ON c.note_id=n.id"
                               " WHERE c.stamp IS NULL OR c.stamp<>n.updated_at").fetchall():
            new.add(row["id"])
            by_user = row["changed_by"] is None and (row["task_id"] is None or row["updated_at"] > row["created_at"])
            con.execute("INSERT OR REPLACE INTO note_checks(note_id, looked, own, stamp) VALUES (?,?,?,?)",
                        (row["id"], first or by_user, bool(by_user or row["own"] or row["task_id"] is None), row["updated_at"]))
        if not new or con.execute("SELECT 1 FROM sqlite_master WHERE name='notes_fts'").fetchone() is None:
            return
        for at, id in con.execute("SELECT rowid, id FROM notes_fts").fetchall():
            if id in new:
                note = con.execute("SELECT title, body, tags FROM notes WHERE id=?", (id,)).fetchone()
                now = map(_with_folded, (note["title"], note["body"], " ".join(json.loads(note["tags"]))))
                con.execute("UPDATE notes_fts SET title=?, body=?, tags=? WHERE rowid=?", (*now, at))

    def close(self) -> None:
        with self._open_lock:
            self._closed = True
            held = list(self._open)
        with self._write_lock:
            for connection in held:
                connection.close()
        self._local = threading.local()

    def hide_secrets(self, mask: Callable[[str], str]) -> None:
        """From now on, pass all text through ``mask`` before it is saved: ``AuditLog.mask_secrets``.

        It must react to nothing but the real key. Tool arguments that hold it are not kept at all.
        """
        self._hide = mask

    def clean_text(self, text: str) -> str:
        """Text as the store would keep it, for what goes into a setting."""
        return self._text(text)

    def _text(self, text: str) -> str:
        return _clean(self._hide(text))

    def _tags(self, tags: Iterable[str]) -> list[str]:
        """Flattened first and masked then: without its hidden characters, a text can turn out to be the key."""
        return [self._text(tag) for tag in map(plain_tag, tags) if tag]

    def _content(self, content: Any) -> Any:
        """Message content: text, or a list of parts in which only the text can hold a secret."""
        if isinstance(content, str):
            return self._text(content)
        if not isinstance(content, list):
            return content
        return [{**part, "text": self._text(str(part["text"]))} if isinstance(part, dict) and "text" in part else part
                for part in content]

    def _arguments(self, text: str) -> str:
        """Tool arguments as they are stored, shown, checked and run. What cannot be kept exactly becomes invalid."""
        text = text.encode("utf-8", "backslashreplace").decode("utf-8")  # refused later, never quietly changed

        def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            if len(dict(pairs)) != len(pairs):
                raise ValueError("a field twice")
            return dict(pairs)

        try:
            value = json.loads(text, object_pairs_hook=unique)
        except RecursionError:
            return f"{TOO_DEEP}: {len(text):,} characters were left out)"
        except ValueError:
            value = text
        if _nested_too_deeply(value):
            return f"{TOO_DEEP}: {len(text):,} characters were left out)"
        if self._hide(text) != text or _without(value, self._hide) != value:
            return f"{KEY_LEFT_OUT}: {len(text)} characters were left out)"
        return text

    def _event(self, con: sqlite3.Connection, task_id: str | None, kind: str, payload: Mapping[str, Any]) -> int:
        if task_id is not None and kind in ("task", "call", "approval", "message"):  # so that the page of a group need not ask
            row = con.execute("SELECT group_id, buddy_id FROM tasks WHERE id=?", (task_id,)).fetchone()
            if row is not None and row["group_id"] is not None:
                payload = {**payload, "group_id": row["group_id"], "buddy_id": row["buddy_id"]}
        cursor = con.execute(
            "INSERT INTO events(task_id, kind, payload, created_at) VALUES (?,?,?,?)",
            (task_id, kind, json.dumps(payload, default=str), time.time()),
        )
        return int(cursor.lastrowid or 0)

    def _task_event(self, con: sqlite3.Connection, task_id: str) -> None:
        row = self._task_row(con, task_id)
        self._event(con, task_id, "task", {
            "status": row["status"], "title": row["title"], "steps": row["steps"],
            "tokens_in": row["tokens_in"], "tokens_out": row["tokens_out"],
            "parent_id": row["parent_id"], "cancel_requested": bool(row["cancel_requested"]),
            "pinned": bool(row["pinned"]), "buddy_id": row["buddy_id"],
        })

    # --------------------------------------------------------------------- tasks

    @staticmethod
    def _task(row: sqlite3.Row) -> Task:
        return Task(
            id=row["id"], title=row["title"], prompt=row["prompt"], status=TaskStatus(row["status"]),
            workspace=row["workspace"], source=row["source"], parent_id=row["parent_id"],
            parent_call_id=row["parent_call_id"], schedule_id=row["schedule_id"], depth=row["depth"],
            created_at=row["created_at"], updated_at=row["updated_at"], started_at=row["started_at"],
            finished_at=row["finished_at"], result=row["result"], error=row["error"], steps=row["steps"],
            tokens_in=row["tokens_in"], tokens_out=row["tokens_out"], active_seconds=row["active_seconds"],
            cancel_requested=bool(row["cancel_requested"]), pinned=bool(row["pinned"]),
            buddy_id=row["buddy_id"], group_id=row["group_id"],
        )

    @staticmethod
    def _task_row(con: sqlite3.Connection, task_id: str) -> sqlite3.Row:
        row = con.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise NotFound(f"No task {task_id}.")
        return row

    def _insert_task(self, con: sqlite3.Connection, prompt: str, workspace: str, title: str | None, source: str,
                     parent_id: str | None, parent_call_id: str | None, schedule_id: str | None,
                     depth: int, attachments: Iterable[Mapping[str, Any]] = (), buddy_id: str | None = None,
                     group_id: str | None = None) -> Task:
        prompt = self._text(prompt)
        if not prompt.strip():
            raise ValueError("A task needs a prompt.")
        if parent_id is not None:
            parent = self._task_row(con, parent_id)
            if parent["status"] in _TERMINAL or parent["cancel_requested"]:
                raise Conflict("The parent task has ended or is being cancelled.")
            # A part of a Buddy's work is this Buddy's work, with the same limits.
            depth, buddy_id, group_id = parent["depth"] + 1, parent["buddy_id"], parent["group_id"]
        task_id, now = _new_id(), time.time()
        con.execute(
            "INSERT INTO tasks(id, title, prompt, status, workspace, source, parent_id, parent_call_id, schedule_id,"
            " depth, created_at, updated_at, buddy_id, group_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, self._text(title or "").strip() or _title(prompt), prompt, TaskStatus.QUEUED.value, str(workspace),
             source, parent_id, parent_call_id, schedule_id, depth, now, now, buddy_id, group_id),
        )
        self._insert_message(con, task_id, "user", prompt, attachments=self._attachments(attachments))
        self._task_event(con, task_id)
        return self._task(self._task_row(con, task_id))

    def create_task(self, prompt: str, workspace: str | Path, title: str | None = None, source: str = "user",
                    parent_id: str | None = None, parent_call_id: str | None = None,
                    schedule_id: str | None = None, depth: int = 0,
                    attachments: Iterable[Mapping[str, Any]] = (), key: str | None = None,
                    buddy_id: str | None = None, event: str | None = None) -> Task:
        """Queue a task, for the user or for one Buddy. Its prompt becomes the first message.

        A child's depth and Buddy come from its parent. ``event`` is what the prompt is about, such as a recording from a
        web page. The model gets it after the user's words, framed as data.

        ``key`` names this one wish for a day: a repeat with the same key and content returns the first task
        (``repeated``), and ``Conflict`` means that it had other content or that the first task was deleted.
        """
        attachments = self._attachments(attachments)
        if event is not None:
            self.mark_for("")  # makes the secret if there is none yet, which must not happen inside the transaction
        with self._tx() as con:
            content = [self._text(prompt), str(workspace), title, attachments, buddy_id, *([] if event is None else [event])]
            digest = hashlib.sha256(json.dumps(content).encode()).hexdigest()
            if key is not None:
                con.execute("DELETE FROM task_keys WHERE created_at<?", (time.time() - KEEP_TASK_KEYS,))
                old = con.execute("SELECT * FROM task_keys WHERE key=?", (key,)).fetchone()
                if old is not None:
                    row = con.execute("SELECT * FROM tasks WHERE id=?", (old["task_id"],)).fetchone()
                    if old["digest"] != digest or row is None:
                        raise Conflict("Another task has the same key." if row is not None else "This task was deleted.")
                    task = self._task(row)
                    task.repeated = True
                    return task
            if buddy_id is not None:
                self.groups._live_buddy(con, buddy_id)
            task = self._insert_task(con, prompt, str(workspace), title, source, parent_id, parent_call_id,
                                     schedule_id, depth, attachments, buddy_id)
            if event is not None:
                self._add_event_message(con, task.id, event)
            if key is not None:
                con.execute("INSERT INTO task_keys(key, digest, task_id, created_at) VALUES (?,?,?,?)",
                            (key, digest, task.id, time.time()))
            return task

    def create_children(self, parent_id: str, parent_call_id: str, items: Sequence[Mapping[str, Any]]) -> list[Task]:
        """Create all child tasks and suspend the parent call and task, in one transaction.

        Each item has ``prompt`` and optionally ``title`` and ``workspace``. Calling it again for the
        same call returns the children that already exist, so a repeat after a crash creates nothing twice.
        """
        with self._tx() as con:
            query = "SELECT * FROM tasks WHERE parent_call_id=? ORDER BY n"
            call, parent = self._call_row(con, parent_call_id), self._task_row(con, parent_id)
            if call["task_id"] != parent_id:
                raise ValueError("The call belongs to another task.")
            if parent["cancel_requested"]:
                raise Conflict("The task is being cancelled.")
            if con.execute(query, (parent_call_id,)).fetchone() is None:
                if not items:
                    raise ValueError("At least one child task is needed.")
                for item in items:
                    self._insert_task(con, item["prompt"], str(item.get("workspace") or parent["workspace"]),
                                      item.get("title"), "agent", parent_id, parent_call_id, None, 0)
            if call["state"] == CallState.RUNNING.value:
                self._suspend(con, call, TaskStatus.WAITING_CHILDREN)
                if self._open_children(con, parent_call_id) == 0:
                    self._queue(con, parent_id)
            rows = con.execute(query, (parent_call_id,)).fetchall()
            return [self._task(row) for row in rows]

    def get_task(self, id: str) -> Task | None:
        row = self._con().execute("SELECT * FROM tasks WHERE id=?", (id,)).fetchone()
        return None if row is None else self._task(row)

    def list_tasks(self, status: TaskStatus | Iterable[TaskStatus] | None = None, parent_id: str | None = None,
                   limit: int = 200, pinned: bool | None = None, in_group: bool | None = None) -> list[Task]:
        """Newest first. With ``parent_id``: that task's children, in the order they were created.

        ``in_group``: only the work of Buddies in groups, or only the rest.
        """
        where, values = ["1=1"], []
        if status is not None:
            wanted = [status] if isinstance(status, str) else list(status)
            where.append(f"status IN ({','.join('?' * len(wanted))})")
            values += [TaskStatus(item).value for item in wanted]
        if parent_id is not None:
            where.append("parent_id=?")
            values.append(parent_id)
        if pinned is not None:
            where.append("pinned=?")
            values.append(int(pinned))
        if in_group is not None:
            where.append(f"group_id IS {'NOT ' if in_group else ''}NULL")
        order = "n DESC" if parent_id is None else "n"
        rows = self._con().execute(
            f"SELECT * FROM tasks WHERE {' AND '.join(where)} ORDER BY {order} LIMIT ?", (*values, limit)).fetchall()
        return [self._task(row) for row in rows]

    def rename_task(self, id: str, title: str) -> Task:
        title = " ".join(self._text(title).split())[:MAX_TITLE]
        if not title:
            raise ValueError("A task needs a name.")
        with self._tx() as con:
            self._task_row(con, id)
            con.execute("UPDATE tasks SET title=? WHERE id=?", (title, id))
            self._task_event(con, id)
            return self._task(self._task_row(con, id))

    def pin_task(self, id: str, on: bool) -> Task:
        """Keep a task at the top, and out of every clean-up."""
        with self._tx() as con:
            self._task_row(con, id)
            con.execute("UPDATE tasks SET pinned=? WHERE id=?", (int(bool(on)), id))
            self._task_event(con, id)
            return self._task(self._task_row(con, id))

    def children_of_call(self, call_id: str) -> list[Task]:
        rows = self._con().execute("SELECT * FROM tasks WHERE parent_call_id=? ORDER BY n", (call_id,)).fetchall()
        return [self._task(row) for row in rows]

    def count_tasks(self) -> dict[str, int]:
        rows = self._con().execute("SELECT status, COUNT(*) AS total FROM tasks GROUP BY status").fetchall()
        return {row["status"]: row["total"] for row in rows}

    def claim_next_task(self, workers: int | None = None) -> Task | None:
        """Move the task that waits longest to RUNNING. Two workers can never get the same task.

        A Buddy's turn in a group only becomes a task here, when a worker is free for it. While an ordinary task waits,
        groups use at most all ``workers`` but one, and always at least one.
        """
        if self._con().execute("SELECT EXISTS (SELECT 1 FROM tasks WHERE status='queued') OR"
                               " EXISTS (SELECT 1 FROM group_turns WHERE state='waiting')").fetchone()[0] == 0:
            return None
        with self._tx() as con:
            waiting: list[tuple[float, str | sqlite3.Row]] = []
            ordinary = con.execute("SELECT id, created_at FROM tasks WHERE status='queued' AND group_id IS NULL"
                                   " ORDER BY created_at, n LIMIT 1").fetchone()
            if ordinary is not None:
                waiting.append((ordinary["created_at"], ordinary["id"]))
            busy = con.execute("SELECT COUNT(*) FROM tasks WHERE status='running' AND group_id IS NOT NULL").fetchone()[0]
            if ordinary is None or workers is None or busy < max(1, workers - 1):
                # A lasting task is old, so what counts is since when it waits.
                queued = con.execute("SELECT id, updated_at FROM tasks WHERE status='queued' AND group_id IS NOT NULL"
                                     " ORDER BY updated_at, n LIMIT 1").fetchone()
                if queued is not None:
                    waiting.append((queued["updated_at"], queued["id"]))
                turn = self.groups.next_turn(con)
                if turn is not None:
                    waiting.append((turn["created_at"], turn))
            if not waiting:
                return None
            chosen = min(waiting, key=lambda item: item[0])[1]
            task_id = chosen if isinstance(chosen, str) else self.groups.begin(con, chosen)
            now = time.time()
            con.execute(
                "UPDATE tasks SET status='running', updated_at=?, started_at=COALESCE(started_at, ?) WHERE id=?",
                (now, now, task_id))
            self._task_event(con, task_id)
            return self._task(self._task_row(con, task_id))

    def set_task_status(self, id: str, status: TaskStatus, *, result: str | None = None, error: str | None = None,
                        expect: TaskStatus | None = None) -> bool:
        """Change a task's status. Returns False when nothing changed.

        A finished task is left alone. With ``expect``, the change happens only from that status. A task
        with a cancel request cannot go back to the queue or wait: it becomes CANCELLED instead. A task that would
        end while a message of the user waits goes on with that message: see ``_finish_task``.
        """
        status = TaskStatus(status)
        with self._tx() as con:
            row = self._task_row(con, id)
            if row["status"] in _TERMINAL or (expect is not None and row["status"] != TaskStatus(expect).value):
                return False
            if status.terminal:
                self._finish_task(con, id, status, result, error)
                return True
            if row["cancel_requested"]:
                self._finish_task(con, id, TaskStatus.CANCELLED, None, "Cancelled.")
                return True
            con.execute("UPDATE tasks SET status=?, updated_at=? WHERE id=?", (status.value, time.time(), id))
            self._task_event(con, id)
            return True

    def _finish_task(self, con: sqlite3.Connection, task_id: str, status: TaskStatus, result: str | None,
                     error: str | None) -> None:
        """End a task, unless the user wrote something that it has not read.

        A moment later the same message would have continued the finished task, so it does the same here. After a
        cancel, only a message that came after the cancel does so. An earlier one just joins the history.
        """
        now = time.time()
        con.execute(
            "UPDATE tasks SET status=?, result=?, error=?, updated_at=?, finished_at=? WHERE id=?",
            (status.value, None if result is None else self._text(result), None if error is None else self._text(error),
             now, now, task_id))
        for approval in con.execute(
                "SELECT id, call_id FROM approvals WHERE task_id=? AND status='pending'", (task_id,)).fetchall():
            con.execute("UPDATE approvals SET status='cancelled', decided_at=?, decided_by='system' WHERE id=?",
                        (now, approval["id"]))
            self._event(con, task_id, "approval", {
                "approval_id": approval["id"], "call_id": approval["call_id"], "status": "cancelled"})
        for call in con.execute(
                "SELECT * FROM calls WHERE task_id=? AND state NOT IN ('done','error','denied')"
                " ORDER BY message_seq, position", (task_id,)).fetchall():
            if call["state"] == CallState.RUNNING.value:
                self._close_call(con, call, CallState.ERROR, OUTCOME_UNKNOWN)
            elif con.execute("SELECT 1 FROM tasks WHERE parent_call_id=?", (call["id"],)).fetchone() is not None:
                self._close_call(con, call, CallState.ERROR, f"{OUTCOME_UNKNOWN} Its child tasks may have done a part of the work.")
            elif call["state"] == CallState.SUSPENDED.value:
                self._close_call(con, call, CallState.ERROR, f"[Buddy] No answer came: the task was {status.value}.")
            else:
                self._close_unrun(con, call, CallState.DENIED, f"[Buddy] Not run: the task was {status.value}.")
        waiting = con.execute("SELECT MAX(after_cancel) FROM user_input WHERE task_id=? AND seq IS NULL",
                              (task_id,)).fetchone()[0]
        if waiting is not None:
            self._read_inputs(con, task_id)
            if status is not TaskStatus.CANCELLED or waiting:
                self._start_again(con, task_id)
                return
        self.groups.ended(con, task_id, status, result, error)
        self._task_event(con, task_id)
        self._wake_parent(con, task_id)

    def _wake_parent(self, con: sqlite3.Connection, task_id: str) -> None:
        child = self._task_row(con, task_id)
        if child["parent_id"] is None or child["parent_call_id"] is None:
            return
        parent = con.execute("SELECT status FROM tasks WHERE id=?", (child["parent_id"],)).fetchone()
        call = con.execute("SELECT state FROM calls WHERE id=?", (child["parent_call_id"],)).fetchone()
        if parent is None or parent["status"] != TaskStatus.WAITING_CHILDREN.value:
            return
        if call is None or call["state"] != CallState.SUSPENDED.value:
            return
        if self._open_children(con, child["parent_call_id"]) == 0:
            self._queue(con, child["parent_id"])

    @staticmethod
    def _open_children(con: sqlite3.Connection, call_id: str) -> int:
        return con.execute(
            "SELECT COUNT(*) FROM tasks WHERE parent_call_id=? AND status NOT IN ('done','failed','cancelled')",
            (call_id,)).fetchone()[0]

    def _queue(self, con: sqlite3.Connection, task_id: str) -> None:
        con.execute("UPDATE tasks SET status='queued', updated_at=? WHERE id=?", (time.time(), task_id))
        self._task_event(con, task_id)

    def add_usage(self, id: str, steps: int = 0, tokens_in: int = 0, tokens_out: int = 0,
                  active_seconds: float = 0.0) -> None:
        with self._tx() as con:
            self._add_usage(con, id, steps, tokens_in, tokens_out, active_seconds)
            if steps or tokens_in or tokens_out:
                self._task_event(con, id)

    def _add_usage(self, con: sqlite3.Connection, id: str, steps: int, tokens_in: int, tokens_out: int,
                   active_seconds: float) -> None:
        con.execute(
            "UPDATE tasks SET steps=steps+?, tokens_in=tokens_in+?, tokens_out=tokens_out+?,"
            " active_seconds=active_seconds+?, updated_at=? WHERE id=?",
            (steps, tokens_in, tokens_out, max(0.0, active_seconds), time.time(), id))

    def usage_since_prompt(self, id: str) -> dict[str, Any]:
        """Usage since the user last gave this task work: seq, steps, tokens, active_seconds.

        Limits use this, so a user who continues a task that hit a limit gives it a fresh allowance.
        """
        row = self._task_row(self._con(), id)
        return {
            "seq": row["base_seq"],
            "steps": row["steps"] - row["base_steps"],
            "tokens": row["tokens_in"] + row["tokens_out"] - row["base_tokens"],
            "active_seconds": row["active_seconds"] - row["base_active"],
        }

    def request_cancel(self, id: str) -> list[str]:
        """Cancel a task and its descendants. Returns the ids of the tasks this affected.

        A queued or waiting task ends now. A running one is flagged, and its worker ends it.
        """
        with self._tx() as con:
            return self._cancel(con, id)

    def _cancel(self, con: sqlite3.Connection, id: str) -> list[str]:
        affected: list[str] = []
        self._task_row(con, id)
        # Parents come first, so a child that ends here cannot queue its parent again.
        pending = [id]
        while pending:
            current = self._task_row(con, pending.pop(0))
            pending += [row["id"] for row in con.execute(
                "SELECT id FROM tasks WHERE parent_id=? ORDER BY n", (current["id"],)).fetchall()]
            if current["status"] in _TERMINAL:
                continue
            affected.append(current["id"])
            con.execute("UPDATE tasks SET cancel_requested=1, updated_at=? WHERE id=?", (time.time(), current["id"]))
            # What the user wrote after an earlier stop does not start the task again: the last wish was to stop.
            con.execute("UPDATE user_input SET after_cancel=0 WHERE task_id=? AND seq IS NULL AND turn=0", (current["id"],))
            if current["status"] == TaskStatus.RUNNING.value:
                self._task_event(con, current["id"])
            else:
                self._finish_task(con, current["id"], TaskStatus.CANCELLED, None, "Cancelled.")
        return affected

    def continue_task(self, id: str, text: str) -> Task:
        """Add a user message to a finished task and queue it again. ``add_user_message`` does it in any state."""
        with self._tx() as con:
            if self._task_row(con, id)["status"] not in _TERMINAL:
                raise Conflict("The task has not finished.")
            self._add_input(con, id, text, (), None, False)
            return self._task(self._task_row(con, id))

    def _note_cancel(self, con: sqlite3.Connection, task_id: str) -> None:
        """Before the user's next words: without it, what was cancelled would look like a wish that is still open."""
        from .context import CANCEL_NOTE

        self._insert_message(con, task_id, "user", f"{CANCEL_NOTE}here. What was asked before is not finished. "
                             "Go on with it only if the user's next message asks for it.")

    def _start_again(self, con: sqlite3.Connection, task_id: str) -> None:
        con.execute("UPDATE tasks SET cancel_requested=0, result=NULL, error=NULL, finished_at=NULL WHERE id=?", (task_id,))
        self._queue(con, task_id)

    # -------------------------------------------------- messages while a task works

    def add_user_message(self, task_id: str, text: str, attachments: Iterable[Mapping[str, Any]] = (), *,
                         key: str | None = None, urgent: bool = False) -> Message:
        """Take a message from the user for a task in any state.

        A finished task starts again with it. Otherwise it waits (``pending``) until the loop is between two steps
        and calls ``read_user_messages``. ``key`` names this one message: a repeat with the same key returns the first
        and adds nothing. With ``urgent``, the rest of the present step does not start.
        """
        with self._tx() as con:
            return self._add_input(con, task_id, text, attachments, key, urgent)

    def _add_input(self, con: sqlite3.Connection, task_id: str, text: str, attachments: Iterable[Mapping[str, Any]],
                   key: str | None, urgent: bool) -> Message:
        task, text, files = self._task_row(con, task_id), self._text(text), self._attachments(attachments)
        if not text.strip() and not files:
            raise ValueError("The message is empty.")
        digest, now = hashlib.sha256(json.dumps([text, files]).encode()).hexdigest(), time.time()
        if key is not None:
            old = con.execute("SELECT * FROM user_input WHERE task_id=? AND key=?", (task_id, key)).fetchone()
            if old is not None:
                if old["digest"] != digest:
                    raise Conflict("Another message has the same key.")
                return self._input(con, old)
        ended, input_id = task["status"] in _TERMINAL, _new_id()
        if ended and task["group_id"] is not None and task["parent_id"] is None:
            raise Conflict("This Buddy's turn has ended. Write in the group.")
        con.execute("INSERT INTO user_input(id, task_id, key, digest, text, attachments, created_at, urgent_at, after_cancel)"
                    " VALUES (?,?,?,?,?,?,?,?,?)", (input_id, task_id, key, digest, text, json.dumps(files), now,
                                                    now if urgent else None, int(bool(task["cancel_requested"]) and not ended)))
        if ended:
            if task["status"] == TaskStatus.CANCELLED.value:
                self._note_cancel(con, task_id)
            self._read_inputs(con, task_id)
            self._start_again(con, task_id)
        else:
            self._event(con, task_id, "input", {"id": input_id, "state": "waiting", "seq": None, "interrupt": urgent})
        return self._input(con, con.execute("SELECT * FROM user_input WHERE id=?", (input_id,)).fetchone())

    def _input(self, con: sqlite3.Connection, row: sqlite3.Row) -> Message:
        if row["seq"] is not None:
            return self._message(con.execute("SELECT * FROM messages WHERE task_id=? AND seq=?",
                                             (row["task_id"], row["seq"])).fetchone())
        return Message(row["task_id"], 0, "user", row["text"], None, None, False, json.loads(row["attachments"]), row["id"],
                       True)

    def _read_inputs(self, con: sqlite3.Connection, task_id: str) -> list[Message]:
        """Put the waiting messages at the end of the history. The limits of the task start again with them."""
        read, noted = [], False
        for row in con.execute("SELECT * FROM user_input WHERE task_id=? AND seq IS NULL ORDER BY n", (task_id,)).fetchall():
            text, turn = row["text"], None
            if row["after_cancel"] and not noted:
                self._note_cancel(con, task_id)
                noted = True
            if row["turn"]:
                top = con.execute("SELECT COALESCE(MAX(seq), 0) FROM messages WHERE task_id=?", (task_id,)).fetchone()[0]
                turn = self.groups.read_turn(con, task_id, top + 1)
                if turn is None:  # it has read all of it already
                    con.execute("UPDATE user_input SET seq=? WHERE id=?", (top, row["id"]))
                    continue
                text = f"[Messages {turn['from']} to {turn['to']} of the group]"
            seq = self._insert_message(con, task_id, "user", text, attachments=json.loads(row["attachments"]),
                                       input_id=row["id"], turn=turn)
            # The text lives in the history from here on. Its digest still recognises a repeat.
            con.execute("UPDATE user_input SET seq=?, text='', attachments='[]' WHERE id=?", (seq, row["id"]))
            self._event(con, task_id, "input", {"id": row["id"], "state": "read", "seq": seq,
                                                "interrupt": row["urgent_at"] is not None})
            self._fresh_limits(con, task_id, seq)
            read.append(self._message(con.execute("SELECT * FROM messages WHERE task_id=? AND seq=?",
                                                  (task_id, seq)).fetchone()))
        return read

    def _add_event_message(self, con: sqlite3.Connection, task_id: str, event: str) -> None:
        """What started a task, right after the user's words: framed as data, like the output of a tool."""
        from .context import EVENT_NOTE, frame_output

        text = (f"{EVENT_NOTE}\n"
                + frame_output("event", "event", self._text(event), False, self.mark_for(task_id)))
        self._insert_message(con, task_id, "user", [{"type": "text", "text": text}])  # a list is sent as it is

    def _add_turn_input(self, con: sqlite3.Connection, task_id: str) -> None:
        """Have a Buddy's lasting task read what is new in its group. Once is enough until it has read."""
        if con.execute("SELECT 1 FROM user_input WHERE task_id=? AND seq IS NULL AND turn=1", (task_id,)).fetchone() is None:
            con.execute("INSERT INTO user_input(id, task_id, digest, text, attachments, created_at, after_cancel, turn)"
                        " VALUES (?,?,'','','[]',?,0,1)", (_new_id(), task_id, time.time()))

    def read_user_messages(self, task_id: str) -> list[Message]:
        """For the loop, between two steps: move what the user wrote into the history. Never between a call and its result."""
        with self._tx() as con:
            if self._task_row(con, task_id)["status"] != TaskStatus.RUNNING.value or con.execute(
                    "SELECT 1 FROM calls WHERE task_id=? AND state NOT IN ('done','error','denied')", (task_id,)).fetchone():
                return []
            return self._read_inputs(con, task_id)

    def pending_messages(self, task_id: str) -> list[Message]:
        """What the user wrote and the task has not read yet, oldest first. News from its group are not in it."""
        con = self._con()
        return [self._input(con, row) for row in con.execute(
            "SELECT * FROM user_input WHERE task_id=? AND seq IS NULL AND turn=0 ORDER BY n", (task_id,)).fetchall()]

    def has_unread(self, task_id: str) -> bool:
        return self._con().execute("SELECT 1 FROM user_input WHERE task_id=? AND seq IS NULL", (task_id,)).fetchone() is not None

    def mark_urgent(self, task_id: str) -> bool:
        """The user wants the waiting messages read now. False when none waits."""
        with self._tx() as con:
            return con.execute("UPDATE user_input SET urgent_at=? WHERE task_id=? AND seq IS NULL",
                               (time.time(), task_id)).rowcount > 0

    def urgent_since(self, task_id: str) -> float | None:
        """When the user last asked to have a waiting message read at once. None when no such message waits."""
        return self._con().execute("SELECT MAX(urgent_at) FROM user_input WHERE task_id=? AND seq IS NULL",
                                   (task_id,)).fetchone()[0]

    def settle_messages(self) -> int:
        """At the start: an older Buddy may have ended a task without knowing of a waiting message. It joins the history."""
        with self._tx() as con:
            found = [row[0] for row in con.execute(
                "SELECT DISTINCT i.task_id FROM user_input i JOIN tasks t ON t.id=i.task_id"
                f" WHERE i.seq IS NULL AND t.status IN {_TERMINAL_SQL}").fetchall()]
            for task_id in found:
                self._read_inputs(con, task_id)
            return len(found)

    def unanswered_tasks(self) -> list[str]:
        """Finished tasks whose newest message is one that the user added and nobody answered, newest task first.

        It came just before a cancel, or an older Buddy ended the task without seeing it.
        """
        from .context import CANCEL_NOTE

        note = json.dumps(f"{CANCEL_NOTE}before")[:-1]  # the user asked for an answer, and cancelled again
        return [row["id"] for row in self._con().execute(
            f"SELECT id FROM tasks t WHERE status IN {_TERMINAL_SQL} AND group_id IS NULL AND EXISTS (SELECT 1 FROM user_input WHERE task_id=t.id)"
            " AND (SELECT input_id FROM messages WHERE task_id=t.id AND substr(content, 1, ?)<>? ORDER BY place DESC, seq DESC LIMIT 1) IS NOT NULL"
            " ORDER BY n DESC", (len(note), note)).fetchall()]

    def answer_task(self, id: str) -> Task:
        """Start such a task again, so that it answers. The user need not write the message a second time."""
        from .context import CANCEL_NOTE

        with self._tx() as con:
            row, waiting = self._task_row(con, id), []
            for item in con.execute("SELECT seq, input_id, content FROM messages WHERE task_id=? ORDER BY place DESC, seq DESC", (id,)):
                content = str(json.loads(item["content"]))
                if item["input_id"] is not None:
                    waiting.append(item["seq"])
                elif not content.startswith(CANCEL_NOTE) or content.startswith(CANCEL_NOTE + "here"):  # what is older was given up
                    break
            if row["status"] not in _TERMINAL or not waiting:
                raise Conflict("No message waits for an answer here.")
            if row["status"] == TaskStatus.CANCELLED.value:
                last = "the last message only, not what was asked before it" if len(waiting) == 1 else (
                    f"the last {len(waiting)} messages only, not what was asked before them")
                self._insert_message(con, id, "user", f"{CANCEL_NOTE}before this was answered. Now the user wants an answer to {last}.")
            self._fresh_limits(con, id, waiting[0])
            self._start_again(con, id)
            return self._task(self._task_row(con, id))

    @staticmethod
    def _fresh_limits(con: sqlite3.Connection, task_id: str, seq: int) -> None:
        con.execute("UPDATE tasks SET recoveries=0, base_seq=?, base_steps=steps, base_tokens=tokens_in+tokens_out,"
                    " base_active=active_seconds WHERE id=?", (seq, task_id))

    def _attachments(self, items: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        found = []
        for item in items:
            path, name, size, digest = (item.get(field) for field in ("path", "name", "size", "sha256"))
            if not isinstance(path, str) or not path or not isinstance(name, str) or not name:
                raise ValueError("An attachment needs a path and a name.")
            if not isinstance(size, int) or isinstance(size, bool) or size < 0:
                raise ValueError("An attachment needs its size.")
            if self._text(path) != path:
                raise ValueError("The path of an attachment holds something that cannot be saved.")
            found.append({"path": path, "name": self._text(name)[:300], "size": size,
                          **({"sha256": digest} if isinstance(digest, str) else {}),
                          **({"picture": bool(item["picture"])} if "picture" in item else {})})
        if len(found) > MAX_ATTACHMENTS:
            raise ValueError(f"A message can have at most {MAX_ATTACHMENTS} files.")
        return found

    def descendants(self, id: str) -> list[str]:
        """Ids of all tasks below a task, finished ones included, in the order they were created."""
        rows = self._con().execute(
            "WITH RECURSIVE family(id) AS (SELECT id FROM tasks WHERE parent_id=? UNION"
            " SELECT t.id FROM tasks t JOIN family f ON t.parent_id=f.id)"
            " SELECT t.id FROM tasks t JOIN family USING (id) ORDER BY t.n", (id,)).fetchall()
        return [row["id"] for row in rows]

    def delete_finished_tasks(self, before: float, most: int = 200) -> list[str]:
        """Remove tasks that ended before a moment, with everything that belongs to them. Returns their ids.

        A task goes only together with its parents and children, once the last of them is old enough. One pinned task
        keeps them all. The lasting tasks of a group go only with the group.
        """
        with self._tx() as con:
            roots = con.execute(
                "WITH RECURSIVE family(root, id) AS ("
                " SELECT id, id FROM tasks WHERE parent_id IS NULL OR parent_id NOT IN (SELECT id FROM tasks) UNION ALL"
                " SELECT f.root, t.id FROM tasks t JOIN family f ON t.parent_id=f.id)"
                " SELECT root FROM family JOIN tasks USING (id) GROUP BY root"
                f" HAVING MIN(status IN {_TERMINAL_SQL}) AND MAX(COALESCE(finished_at, updated_at))<?"
                " AND MAX(pinned)=0 AND MAX(group_id IS NOT NULL)=0 LIMIT ?",
                (before, most)).fetchall()
            gone = [task_id for row in roots for task_id in (row["root"], *self.descendants(row["root"]))]
            self._delete_tasks(con, gone)
            return gone

    def delete_task(self, id: str) -> list[str]:
        """Remove one finished task with its subtasks and everything that belongs to them. Returns their ids."""
        with self._tx() as con:
            row = self._task_row(con, id)
            if row["parent_id"] and con.execute("SELECT 1 FROM tasks WHERE id=?", (row["parent_id"],)).fetchone():
                raise Conflict("This is a subtask. It is deleted together with its main task.")
            if row["group_id"] is not None:
                raise Conflict("This belongs to a group. It is deleted together with the group.")
            gone = [id, *self.descendants(id)]
            if any(self._task_row(con, task_id)["status"] not in _TERMINAL for task_id in gone):
                raise Conflict("The task has not finished. Cancel it first.")
            self._delete_tasks(con, gone)
            return gone

    def _delete_tasks(self, con: sqlite3.Connection, gone: list[str]) -> None:
        for task_id in gone:
            con.execute("UPDATE skill_uses SET failed=1 WHERE task_id=? AND EXISTS (SELECT 1 FROM tasks t WHERE t.id=skill_uses.task_id"
                        " AND t.status='failed')", (task_id,))
            for table in ("approvals", "calls", "messages", "events", *_TASK_TABLES):
                con.execute(f"DELETE FROM {table} WHERE task_id=?", (task_id,))
            self.finder.forget(con, "task", task_id)
        # Children first is not needed: no foreign key joins tasks to each other.
        con.executemany("DELETE FROM tasks WHERE id=?", [(task_id,) for task_id in gone])
        if gone:
            self._event(con, None, "system", {"action": "old_tasks_removed", "count": len(gone)})

    def compact(self) -> None:
        """Give free space back to the disk when it is a large part of the file."""
        con = self._con()
        free, pages = (con.execute(f"PRAGMA {name}").fetchone()[0] for name in ("freelist_count", "page_count"))
        if free > 1000 and free * 4 > pages:
            with self._write_lock:
                try:
                    con.execute("VACUUM")
                except sqlite3.OperationalError:
                    pass  # another process reads just now, or the disk is too full; the next clean-up tries again

    def mark_for(self, task_id: str) -> str:
        """A code that only this task's prompt and Buddy's own frames hold. No page or file can know it."""
        secret = self.get_setting(MARK_KEY)
        if secret is None:
            with self._tx() as con:
                con.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?,?)",
                            (MARK_KEY, json.dumps(secrets.token_hex(32))))
            secret = self.get_setting(MARK_KEY)
        return hmac.new(secret.encode(), task_id.encode(), hashlib.sha256).hexdigest()[:16]

    def recoverable_tasks(self) -> list[Task]:
        """Tasks that were running when Buddy last stopped without finishing them."""
        rows = self._con().execute("SELECT * FROM tasks WHERE status='running' ORDER BY created_at, n").fetchall()
        return [self._task(row) for row in rows]

    def recover_task(self, id: str, error: str | None = None) -> TaskStatus:
        """Put a RUNNING task that was cut off back in the queue, or end it when that is right.

        After too many times at the same point it fails, with ``error`` when that is given.
        """
        with self._tx() as con:
            row = self._task_row(con, id)
            if row["status"] != TaskStatus.RUNNING.value:
                return TaskStatus(row["status"])
            if row["cancel_requested"]:
                self._finish_task(con, id, TaskStatus.CANCELLED, None, "Cancelled.")
            elif row["recoveries"] >= MAX_RECOVERIES:
                self._finish_task(con, id, TaskStatus.FAILED, None, error or
                                  f"Buddy stopped {row['recoveries'] + 1} times at the same point of this task.")
            else:
                con.execute("UPDATE tasks SET recoveries=recoveries+1 WHERE id=?", (id,))
                self._queue(con, id)
            return TaskStatus(self._task_row(con, id)["status"])

    def distrust_restored_work(self) -> bool:
        """After an older copy of the database came back: assume that its open work may already have been done.

        Buddy stays paused until the user resumes it. A call that could have run in the meantime asks first, also
        when its card was still open in the copy. Times that have passed are not made up for. Rules and approved
        skills may have been withdrawn since, so they are not in force until the user confirms them. What
        ``OFF_AFTER_RESTORE`` names is off. Returns whether all commands were allowed.
        """
        now = time.time()
        with self._tx() as con:
            for row in con.execute("SELECT id, task_id, call_id FROM approvals WHERE status='pending' AND kind<>'question'"
                                   " AND call_id IN (SELECT id FROM calls WHERE state='waiting')").fetchall():
                con.execute("UPDATE approvals SET status='cancelled', decided_at=?, decided_by='system' WHERE id=?",
                            (now, row["id"]))
                self._event(con, row["task_id"], "approval", {
                    "approval_id": row["id"], "call_id": row["call_id"], "status": "cancelled"})
                self._queue(con, row["task_id"])
            con.execute("UPDATE calls SET state='running' WHERE state IN ('proposed','approved','waiting')")
            self.triggers.distrust(con)
            self.groups.distrust(con)  # after that, so that what a card may have allowed since is not called "not run"
            for row in con.execute("SELECT * FROM schedules WHERE enabled=1 AND next_run_at<=?", (now,)).fetchall():
                try:
                    upcoming = next_run(row["kind"], row["spec"], now, anchor=row["next_run_at"])
                except ValueError:
                    upcoming = None
                con.execute("UPDATE schedules SET next_run_at=?, enabled=? WHERE id=?",
                            (upcoming, int(upcoming is not None), row["id"]))
                self._event(con, None, "schedule", {"schedule_id": row["id"], "action": "changed"})
            found = con.execute("SELECT value FROM settings WHERE key=?", (UNCONFIRMED_KEY,)).fetchone()
            aside = json.loads(found["value"]) if found else []
            aside += [dict(row) for row in con.execute(
                "SELECT id, tool, match, value, created_at, created_by FROM rules ORDER BY created_at, rowid")]
            con.execute("DELETE FROM rules")
            con.execute("DELETE FROM skills")
            for key, value in ((UNCONFIRMED_KEY, aside), (PAUSED_KEY, True), (PAUSED_WHY_KEY, "restored")):
                con.execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?,?)", (key, json.dumps(value)))
                self._event(con, None, "setting", {"key": key})
            self._event(con, None, "rule", {"action": "set aside", "count": len(aside)})
            self.triggers.count_restores(con)
            own = con.execute("SELECT value FROM settings WHERE key='context.instructions'").fetchone()
            if own is not None and isinstance(json.loads(own["value"]), dict):
                # The user's own words, which grant nothing, so they stay. The page says that they are older ones.
                con.execute("UPDATE settings SET value=? WHERE key='context.instructions'",
                            (json.dumps({**json.loads(own["value"]), "from_copy": True}),))
                self._event(con, None, "setting", {"key": "context.instructions"})
            self.stop_learning(con)
            gone = [key for key in OFF_AFTER_RESTORE
                    if con.execute("DELETE FROM settings WHERE key=?", (key,)).rowcount]
            for key in gone:
                self._event(con, None, "setting", {"key": key})
            return ALL_COMMANDS_KEY in gone

    def unconfirmed_rules(self) -> list[Rule]:
        """Rules from a restored copy of the database. They are not in force until the user confirms them."""
        return [Rule(**item) for item in self.get_setting(UNCONFIRMED_KEY) or []]

    def confirm_rule(self, id: str) -> Rule:
        """Put a rule that was set aside in force again."""
        with self._tx() as con:
            item = self._take_unconfirmed(con, id)
            if item is None:
                raise NotFound(f"No rule {id} waits to be confirmed.")
            return self._insert_rule(con, item["tool"], item["match"], item["value"], item["created_by"])

    def drop_unconfirmed_rule(self, id: str) -> bool:
        with self._tx() as con:
            return self._take_unconfirmed(con, id) is not None

    def _take_unconfirmed(self, con: sqlite3.Connection, id: str) -> dict[str, Any] | None:
        found = con.execute("SELECT value FROM settings WHERE key=?", (UNCONFIRMED_KEY,)).fetchone()
        items = json.loads(found["value"]) if found else []
        chosen = next((item for item in items if item["id"] == id), None)
        if chosen is not None:
            con.execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?,?)",
                        (UNCONFIRMED_KEY, json.dumps([item for item in items if item is not chosen])))
            self._event(con, None, "rule", {"rule_id": id, "action": "no longer set aside"})
        return chosen

    def schema_version(self) -> int:
        """The schema of the open database, which a newer version may have changed."""
        return self._con().execute("PRAGMA user_version").fetchone()[0]

    # ------------------------------------------------------------------ messages

    def _insert_message(self, con: sqlite3.Connection, task_id: str, role: str, content: Any,
                        tool_calls: list[dict[str, Any]] | None = None, tool_call_id: str | None = None,
                        place: int | None = None, attachments: list[dict[str, Any]] | None = None,
                        input_id: str | None = None, turn: dict[str, Any] | None = None) -> int:
        seq = con.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM messages WHERE task_id=?", (task_id,)).fetchone()[0]
        con.execute(
            "INSERT INTO messages(task_id, seq, place, role, content, tool_calls, tool_call_id, created_at, attachments,"
            " input_id, turn) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, seq, seq if place is None else place, role, json.dumps(self._content(content)),
             json.dumps(tool_calls) if tool_calls else None, tool_call_id, time.time(),
             json.dumps(attachments) if attachments else None, input_id, json.dumps(turn) if turn else None))
        self._event(con, task_id, "message", {"seq": seq, "role": role})
        return seq

    def append_message(self, task_id: str, role: str, content: Any, tool_calls: list[dict[str, Any]] | None = None,
                       tool_call_id: str | None = None) -> int:
        with self._tx() as con:
            self._task_row(con, task_id)
            return self._insert_message(con, task_id, role, content, tool_calls, tool_call_id)

    def append_assistant(self, task_id: str, content: str, calls: list[ToolCallRequest],
                         usage: Mapping[str, Any] | None = None, *, final: bool = False) -> list[ToolCall]:
        """Save a model reply, its calls and its usage in one transaction.

        ``usage`` may hold ``steps`` (default 1), ``tokens_in``, ``tokens_out`` and ``active_seconds``.
        With ``final`` and no calls, the task also becomes DONE with ``content`` as its result, unless a
        cancel was requested or a message of the user waits.
        """
        usage = usage or {}
        with self._tx() as con:
            task = self._task_row(con, task_id)
            if task["status"] != TaskStatus.RUNNING.value:
                raise Conflict("The task is not running.")
            taken = {row[0] for row in con.execute("SELECT provider_id FROM calls WHERE task_id=?", (task_id,))}
            shaped, rows = [], []
            for position, call in enumerate(calls):
                provider_id = self._text(call.provider_id or "")
                if not provider_id or provider_id in taken:
                    provider_id = "call_" + _new_id()
                taken.add(provider_id)
                name, arguments = self._text(call.name), self._arguments(call.arguments)
                shaped.append({"id": provider_id, "type": "function",
                               "function": {"name": name, "arguments": arguments}})
                rows.append((_new_id(), position, provider_id, name, arguments))
            seq = self._insert_message(con, task_id, "assistant", self._text(content or ""), shaped)
            for call_id, position, provider_id, name, arguments in rows:
                con.execute(
                    "INSERT INTO calls(id, task_id, message_seq, position, provider_id, tool, arguments, state)"
                    " VALUES (?,?,?,?,?,?,?,?)",
                    (call_id, task_id, seq, position, provider_id, name, arguments, CallState.PROPOSED.value))
                self._event(con, task_id, "call", {"call_id": call_id, "tool": name, "state": "proposed"})
            self._add_usage(con, task_id, int(usage.get("steps", 1)), int(usage.get("tokens_in", 0)),
                            int(usage.get("tokens_out", 0)), float(usage.get("active_seconds", 0.0)))
            con.execute("UPDATE tasks SET recoveries=0 WHERE id=?", (task_id,))
            unread = con.execute("SELECT 1 FROM user_input WHERE task_id=? AND seq IS NULL", (task_id,)).fetchone()
            if final and not calls and not task["cancel_requested"] and unread is None:
                self._finish_task(con, task_id, TaskStatus.DONE, content, None)
            else:
                self._task_event(con, task_id)
            return [self._call(row) for row in con.execute(
                "SELECT * FROM calls WHERE task_id=? AND message_seq=? ORDER BY position", (task_id, seq))]

    def messages(self, task_id: str, include_archived: bool = False) -> list[Message]:
        rows = self._con().execute(
            "SELECT * FROM messages WHERE task_id=? AND archived<=? ORDER BY place, seq",
            (task_id, 1 if include_archived else 0)).fetchall()
        return [self._message(row) for row in rows]

    def _is_note(self, row: sqlite3.Row, content: Any) -> bool:
        """Whether Buddy the program wrote a message in the role "user". Text alone does not tell: the user may write the same,
        or approve a schedule whose prompt begins like that."""
        from .context import BUDDY_NOTE, SUMMARY_LABEL

        text = content if isinstance(content, str) else str(content[0].get("text", "")) if content else ""
        if row["role"] != "user" or row["turn"] or row["input_id"] is not None or not text.startswith((BUDDY_NOTE, SUMMARY_LABEL)):
            return False
        # The first message is the prompt, except in a Buddy's lasting task of a group.
        return row["seq"] != 1 or self._con().execute(
            "SELECT 1 FROM tasks WHERE id=? AND group_id IS NOT NULL AND parent_id IS NULL", (row["task_id"],)).fetchone() is not None

    def _message(self, row: sqlite3.Row) -> Message:
        content = json.loads(row["content"])
        return Message(
            task_id=row["task_id"], seq=row["seq"], role=row["role"], content=content, note=self._is_note(row, content),
            tool_calls=json.loads(row["tool_calls"]) if row["tool_calls"] else None,
            tool_call_id=row["tool_call_id"], archived=bool(row["archived"]),
            attachments=json.loads(row["attachments"]) if row["attachments"] else [], id=row["input_id"],
            turn=json.loads(row["turn"]) if row["turn"] else None)

    def replace_history(self, task_id: str, archive_seqs: Iterable[int], summary: str) -> int:
        """Archive messages and put ``summary`` where the last of them stood. Returns the summary's seq.

        Refuses to separate a call from its result, or to archive a call that has not finished.
        """
        wanted = sorted(set(archive_seqs))
        if not wanted:
            raise ValueError("Nothing to archive.")
        with self._tx() as con:
            rows = {row["seq"]: row for row in con.execute(
                "SELECT * FROM messages WHERE task_id=? AND archived=0", (task_id,)).fetchall()}
            if any(seq not in rows for seq in wanted):
                raise Conflict("A message to archive is missing or already archived.")
            chosen = set(wanted)
            for row in rows.values():
                if not row["tool_calls"]:
                    continue
                ids = {call["id"] for call in json.loads(row["tool_calls"])}
                results = {seq for seq, other in rows.items() if other["tool_call_id"] in ids}
                group = {row["seq"]} | results
                if group & chosen and (not group <= chosen or len(results) != len(ids)):
                    raise ValueError("A tool call cannot be separated from its result.")
            place = max(rows[seq]["place"] for seq in wanted)
            con.executemany("UPDATE messages SET archived=1 WHERE task_id=? AND seq=?",
                            [(task_id, seq) for seq in wanted])
            return self._insert_message(con, task_id, "user", self._text(summary), place=place)

    # --------------------------------------------------------------------- calls

    @staticmethod
    def _call(row: sqlite3.Row) -> ToolCall:
        return ToolCall(
            id=row["id"], task_id=row["task_id"], message_seq=row["message_seq"], position=row["position"],
            provider_id=row["provider_id"], tool=row["tool"], arguments=row["arguments"],
            state=CallState(row["state"]), risk=Risk(row["risk"]) if row["risk"] else None, summary=row["summary"],
            result=row["result"], started_at=row["started_at"], finished_at=row["finished_at"])

    @staticmethod
    def _call_row(con: sqlite3.Connection, call_id: str) -> sqlite3.Row:
        row = con.execute("SELECT * FROM calls WHERE id=?", (call_id,)).fetchone()
        if row is None:
            raise NotFound(f"No tool call {call_id}.")
        return row

    def calls(self, task_id: str, message_seq: int | None = None) -> list[ToolCall]:
        query, values = "SELECT * FROM calls WHERE task_id=?", [task_id]
        if message_seq is not None:
            query, values = query + " AND message_seq=?", [task_id, message_seq]
        rows = self._con().execute(query + " ORDER BY message_seq, position", values).fetchall()
        return [self._call(row) for row in rows]

    def get_call(self, call_id: str) -> ToolCall | None:
        row = self._con().execute("SELECT * FROM calls WHERE id=?", (call_id,)).fetchone()
        return None if row is None else self._call(row)

    def open_calls(self, task_id: str) -> list[ToolCall]:
        """Calls that have not finished, in the order the model gave them."""
        rows = self._con().execute(
            "SELECT * FROM calls WHERE task_id=? AND state NOT IN ('done','error','denied')"
            " ORDER BY message_seq, position", (task_id,)).fetchall()
        return [self._call(row) for row in rows]

    def allowed_by(self, task_id: str) -> dict[str, str]:
        """Which calls of a task ran without a question because of a general setting: call id -> "all_commands"."""
        rows = self._con().execute("SELECT id, allowed_by FROM calls WHERE task_id=? AND allowed_by IS NOT NULL", (task_id,))
        return {row["id"]: row["allowed_by"] for row in rows}

    def set_call_state(self, call_id: str, state: CallState, *, risk: Risk | None = None,
                       summary: str | None = None, allowed_by: str | None = None) -> None:
        """Move an open call to another open state. ``finish_call`` ends a call.

        RUNNING is allowed only from PROPOSED, APPROVED or RUNNING, while the task runs and nobody has
        asked to cancel it. So no call starts after a cancel was accepted. ``allowed_by`` counts with RUNNING only.
        """
        state = CallState(state)
        if state.finished:
            raise ValueError("Use finish_call to end a call.")
        with self._tx() as con:
            row = self._call_row(con, call_id)
            if row["state"] in _FINISHED_CALL:
                raise Conflict("The call has already finished.")
            now = time.time()
            started = row["started_at"]
            if state is CallState.RUNNING:
                task = self._task_row(con, row["task_id"])
                if task["status"] != TaskStatus.RUNNING.value or task["cancel_requested"]:
                    raise Conflict("The task is not running or is being cancelled.")
                if row["state"] not in ("proposed", "approved", "running"):
                    raise Conflict(f"A call that is {row['state']} cannot start.")
                started = now
                con.execute("UPDATE calls SET allowed_by=? WHERE id=?", (allowed_by, call_id))
            self._set_call(con, row, state, risk=risk, summary=summary, started=started)

    def _set_call(self, con: sqlite3.Connection, row: sqlite3.Row, state: CallState, *, risk: Risk | None = None,
                  summary: str | None = None, started: float | None = None) -> None:
        con.execute(
            "UPDATE calls SET state=?, risk=COALESCE(?, risk), summary=COALESCE(?, summary),"
            " started_at=COALESCE(?, started_at) WHERE id=?",
            (state.value, None if risk is None else Risk(risk).value, None if summary is None else self._text(summary),
             started, row["id"]))
        self._event(con, row["task_id"], "call", {
            "call_id": row["id"], "tool": row["tool"], "state": state.value,
            "summary": row["summary"] if summary is None else self._text(summary)})

    def may_have_run(self, call_id: str) -> bool:
        """Whether a crash ever cut this call off, so that Buddy had to ask. Its effect may have happened then.

        That stays so whatever comes later: only a result of the call itself can say more.
        """
        return self._may_have_run(self._con(), call_id)

    @staticmethod
    def _may_have_run(con: sqlite3.Connection, call_id: str) -> bool:
        return con.execute("SELECT 1 FROM approvals WHERE call_id=? AND kind='recovery'", (call_id,)).fetchone() is not None

    def action_in_doubt(self, task_id: str, tool: str, same: Callable[[str], bool], except_id: str) -> bool:
        """Whether nobody knows if this very action has happened already: in this task, its subtasks, the task above or its group.

        ``same`` tells which arguments mean the same action. It is in doubt from the first such call that a crash cut off
        until the user approved one that then ran and gave a result. The folder must be the same too.
        """
        con, task = self._con(), self._task_row(self._con(), task_id)
        given = (tool, except_id, task["workspace"])
        # A Buddy can have tens of thousands of old tasks, so only the few calls that count are looked for, by their indexes.
        for row in con.execute(
                "SELECT c.*, t.status AS status FROM calls c JOIN tasks t ON t.id=c.task_id WHERE c.finished_at IS NULL AND c.tool=?"
                " AND c.id<>? AND t.workspace=? COLLATE NOCASE", given).fetchall():
            # Still open: cut off and not asked yet, or with the crash question.
            cut = row["state"] == CallState.RUNNING.value and row["status"] != TaskStatus.RUNNING.value
            if (cut or self._may_have_run(con, row["id"])) and same(row["arguments"]) and self._works_with(con, task, row["task_id"]):
                return True
        last = max((row["written"] for row in con.execute(
            f"SELECT c.*, COALESCE({_WRITTEN_SQL}, 0) AS written FROM calls c JOIN tasks t ON t.id=c.task_id WHERE {_UNKNOWN_SQL} AND c.tool=? AND c.id<>?"
            " AND t.workspace=? COLLATE NOCASE", given).fetchall()
            if same(row["arguments"]) and self._works_with(con, task, row["task_id"])), default=None)
        return last is not None and not any(
            same(row["arguments"]) and self._works_with(con, task, row["task_id"]) for row in con.execute(
                "SELECT c.* FROM approvals a JOIN calls c ON c.id=a.call_id JOIN tasks t ON t.id=c.task_id WHERE a.status='approved'"
                " AND c.started_at IS NOT NULL AND c.state IN ('done','error') AND c.tool=? AND c.id<>? AND t.workspace=? COLLATE NOCASE"
                f" AND {_WRITTEN_SQL}>?", (*given, last)).fetchall())

    def _works_with(self, con: sqlite3.Connection, task: sqlite3.Row, other_id: str) -> bool:
        """Whether two tasks are part of the same work: one tree of subtasks, one Buddy, or Buddies who share a group."""
        other = con.execute("SELECT * FROM tasks WHERE id=?", (other_id,)).fetchone()

        def top(row: sqlite3.Row) -> str:
            while row["parent_id"] is not None:
                above = con.execute("SELECT * FROM tasks WHERE id=?", (row["parent_id"],)).fetchone()
                if above is None:
                    break
                row = above
            return row["id"]

        if task["buddy_id"] is not None and other["buddy_id"] is not None:
            if task["buddy_id"] == other["buddy_id"] or task["group_id"] is not None and task["group_id"] == other["group_id"]:
                return True
            if con.execute("SELECT 1 FROM group_members m JOIN group_members o ON o.group_id=m.group_id WHERE m.buddy_id=?"
                           " AND o.buddy_id=?", (task["buddy_id"], other["buddy_id"])).fetchone() is not None:
                return True
        return top(task) == top(other)

    def wake_parents(self) -> list[str]:
        """Queue every task that waits for child tasks although all have ended. None should ever do; this is the repair."""
        if self._con().execute("SELECT 1 FROM tasks WHERE status='waiting_children' LIMIT 1").fetchone() is None:
            return []
        with self._tx() as con:
            found = [row["id"] for row in con.execute(
                "SELECT t.id FROM tasks t WHERE t.status='waiting_children' AND NOT EXISTS (SELECT 1 FROM calls c JOIN tasks k"
                " ON k.parent_call_id=c.id WHERE c.task_id=t.id AND c.state='suspended'"
                " AND k.status NOT IN ('done','failed','cancelled'))").fetchall()]
            for task_id in found:
                self._queue(con, task_id)
            return found

    def refuse_call(self, call_id: str, state: CallState, text: str, again: str | None = None) -> str:
        """End a call without running it. Returns what its result says: see ``_close_unrun``. ``again`` is for the case
        that it may have run before."""
        with self._tx() as con:
            row = self._call_row(con, call_id)
            if row["state"] in _FINISHED_CALL:
                raise Conflict("The call has already finished.")
            if self._task_row(con, row["task_id"])["status"] in _TERMINAL:
                raise Conflict("The task has already ended.")
            con.execute("UPDATE tasks SET recoveries=0 WHERE id=?", (row["task_id"],))
            return self._close_unrun(con, row, state, text, again)

    def _close_unrun(self, con: sqlite3.Connection, row: sqlite3.Row, state: CallState, text: str,
                     again: str | None = None) -> str:
        """The one way to end a call that does not run now.

        It never says "not run" of a call that may have run before a crash: the model would simply repeat it.
        """
        if self._may_have_run(con, row["id"]):
            state, text = CallState.ERROR, f"{OUTCOME_UNKNOWN} It was not started again. {again or ''}".rstrip()
        else:  # a tool may have been called and found that it must ask again, before it did anything
            con.execute("UPDATE calls SET started_at=NULL WHERE id=?", (row["id"],))
        self._close_call(con, row, state, text)
        return text

    def finish_call(self, call_id: str, state: CallState, result_text: str, message_content: Any,
                    data: Mapping[str, Any] | None = None, *, files: Any = (), output: str | None = None,
                    images: Iterable[str] = ()) -> None:
        """Save a call's result and its tool message together. ``data`` goes only into the event, for the page.

        ``files`` is what the tool reported about files, and ``output`` and ``images`` are names in the task's folder for
        outputs. They can be read later with ``task_files`` and ``call_records``.
        """
        state = CallState(state)
        if not state.finished:
            raise ValueError("finish_call needs a finished state.")
        left = _states_of(files)
        with self._tx() as con:
            row = self._call_row(con, call_id)
            if row["state"] in _FINISHED_CALL:
                raise Conflict("The call has already finished.")
            if self._task_row(con, row["task_id"])["status"] in _TERMINAL:
                raise Conflict("The task has already ended.")
            self._close_call(con, row, state, result_text, message_content, data)
            self._record(con, row, files, output, list(images), left)
            con.execute("UPDATE tasks SET recoveries=0 WHERE id=?", (row["task_id"],))

    def _record(self, con: sqlite3.Connection, call: sqlite3.Row, files: Any, output: str | None,
                images: list[str], left: Mapping[str, str]) -> None:
        if output or images:
            con.execute("INSERT OR REPLACE INTO call_records(call_id, task_id, output, images) VALUES (?,?,?,?)",
                        (call["id"], call["task_id"], output, json.dumps(images)))
        for item in list(files)[:MAX_FILES_PER_CALL] if isinstance(files, (list, tuple)) else ():
            path, change = (item.get("path"), item.get("change")) if isinstance(item, dict) else (None, None)
            if not isinstance(path, str) or not path or change not in ("created", "changed", "deleted"):
                continue  # a tool's mistake here must not lose its result
            kept, sha256 = (item.get(name) if isinstance(item.get(name), str) else None for name in ("kept", "sha256"))
            con.execute("INSERT INTO call_files(task_id, call_id, path, change, folder, kept, sha256, created_at, state)"
                        " VALUES (?,?,?,?,?,?,?,?,?)", (call["task_id"], call["id"], self._text(path), change,
                                                        int(item.get("folder") is True), kept, sha256, time.time(), left.get(path)))

    def task_files(self, task_id: str) -> list[TaskFile]:
        """The files that a task's steps reported, each path once with its net change, in the order they first came."""
        found: dict[str, TaskFile] = {}
        for row in self._con().execute("SELECT * FROM call_files WHERE task_id=? ORDER BY n", (task_id,)).fetchall():
            old = found.get(row["path"].casefold())
            if old is None:
                found[row["path"].casefold()] = TaskFile(row["n"], row["call_id"], row["path"], row["change"],
                                                         bool(row["folder"]), row["kept"], row["sha256"], row["created_at"])
                continue
            if row["change"] == "deleted":
                old.change = "deleted"
            elif not (old.change == "created" and row["change"] == "changed"):
                old.change = "changed"  # it was there before, or it was deleted and came back
            old.call_id, old.path, old.folder = row["call_id"], row["path"], bool(row["folder"])
            old.kept, old.sha256, old.at = old.kept or row["kept"], row["sha256"], row["created_at"]
        return list(found.values())

    def task_file(self, task_id: str, n: int) -> TaskFile | None:
        return next((item for item in self.task_files(task_id) if item.n == n), None)

    def call_records(self, task_id: str) -> dict[str, CallRecord]:
        """Saved outputs and pictures of a task's steps, in the order of the history. Other steps are not in it."""
        rows = self._con().execute(
            "SELECT r.* FROM call_records r JOIN calls c ON c.id=r.call_id WHERE r.task_id=?"
            " ORDER BY c.message_seq, c.position", (task_id,)).fetchall()
        return {row["call_id"]: CallRecord(row["call_id"], row["output"], json.loads(row["images"])) for row in rows}

    def _close_call(self, con: sqlite3.Connection, row: sqlite3.Row, state: CallState, result_text: str,
                    message_content: Any = None, data: Mapping[str, Any] | None = None) -> None:
        text = self._text(result_text)
        con.execute("UPDATE calls SET state=?, result=?, finished_at=? WHERE id=?",
                    (state.value, text, time.time(), row["id"]))
        payload: dict[str, Any] = {"call_id": row["id"], "tool": row["tool"], "state": state.value,
                                   "summary": row["summary"]}
        if data:
            payload["data"] = dict(data)
        self._event(con, row["task_id"], "call", payload)
        content = text if message_content is None else message_content
        self._insert_message(con, row["task_id"], "tool", content, tool_call_id=row["provider_id"])

    def _suspend(self, con: sqlite3.Connection, call: sqlite3.Row, status: TaskStatus) -> TaskStatus:
        self._set_call(con, call, CallState.SUSPENDED)
        con.execute("UPDATE tasks SET status=?, updated_at=? WHERE id=?",
                    (status.value, time.time(), call["task_id"]))
        self._task_event(con, call["task_id"])
        return status

    def suspend_call(self, call_id: str, status: TaskStatus) -> TaskStatus:
        """Park a running call and its task after a tool returned ``Suspend``. Returns the task's status now.

        If the thing it waits for has already happened, the task is queued again at once. A call that is
        no longer RUNNING was parked by the tool itself, and may already be in other hands: nothing changes.
        A SUSPENDED call may only wait again for its children: the user gave one of them more to do. Whether that one
        still works is decided here, in the same transaction, so its end cannot be missed.
        """
        status = TaskStatus(status)
        if status not in (TaskStatus.WAITING_INPUT, TaskStatus.WAITING_CHILDREN):
            raise ValueError("A tool may wait only for input or for child tasks.")
        with self._tx() as con:
            call = self._call_row(con, call_id)
            task = self._task_row(con, call["task_id"])
            again = call["state"] == CallState.SUSPENDED.value and status is TaskStatus.WAITING_CHILDREN and con.execute(
                "SELECT 1 FROM tasks WHERE parent_call_id=?", (call_id,)).fetchone() is not None
            if not (again or call["state"] == CallState.RUNNING.value) or task["status"] != TaskStatus.RUNNING.value:
                return TaskStatus(task["status"])
            if task["cancel_requested"]:
                raise Conflict("The task is being cancelled.")
            if status is TaskStatus.WAITING_INPUT:
                pending = con.execute("SELECT 1 FROM approvals WHERE call_id=? AND status='pending'",
                                      (call_id,)).fetchone()
                if pending is None:
                    raise Conflict("The call waits for an answer, but there is no question.")
            self._suspend(con, call, status)
            if status is TaskStatus.WAITING_CHILDREN and self._open_children(con, call_id) == 0:
                self._queue(con, call["task_id"])
                return TaskStatus.QUEUED
            return status

    # ----------------------------------------------------------------- approvals

    @staticmethod
    def _approval(row: sqlite3.Row) -> Approval:
        return Approval(
            id=row["id"], task_id=row["task_id"], call_id=row["call_id"], kind=ApprovalKind(row["kind"]),
            status=ApprovalStatus(row["status"]), summary=row["summary"], detail=row["detail"],
            offers=[RuleOffer(**offer) for offer in json.loads(row["offers"])], answer=row["answer"],
            created_at=row["created_at"], decided_at=row["decided_at"], decided_by=row["decided_by"])

    def create_approval(self, task_id: str, call_id: str, kind: ApprovalKind, summary: str, detail: str,
                        offers: Iterable[RuleOffer] = (), task_status: TaskStatus = TaskStatus.WAITING_APPROVAL, *,
                        fingerprint: str = "", risk: Risk | None = None) -> Approval:
        """Ask the user, and park the call and the task, in one transaction.

        A QUESTION leaves the call SUSPENDED, so ``Tool.resume`` gets the answer. The other kinds leave it
        WAITING. ``fingerprint`` identifies exactly what the user was shown. The loop compares it before running.
        """
        kind, task_status = ApprovalKind(kind), TaskStatus(task_status)
        if task_status not in (TaskStatus.WAITING_APPROVAL, TaskStatus.WAITING_INPUT):
            raise ValueError("An approval parks the task as waiting for approval or for input.")
        with self._tx() as con:
            call = self._call_row(con, call_id)
            task = self._task_row(con, task_id)
            if call["task_id"] != task_id:
                raise ValueError("The call belongs to another task.")
            if task["status"] != TaskStatus.RUNNING.value or task["cancel_requested"]:
                raise Conflict("The task is not running or is being cancelled.")
            if call["state"] in _FINISHED_CALL:
                raise Conflict("The call has already finished.")
            if con.execute("SELECT 1 FROM approvals WHERE call_id=? AND status='pending'", (call_id,)).fetchone():
                raise Conflict("The call already waits for the user.")
            approval_id = _new_id()
            stored = [{"tool": offer.tool, "match": offer.match, "value": offer.value, "label": offer.label}
                      for offer in offers]
            con.execute(
                "INSERT INTO approvals(id, task_id, call_id, kind, status, summary, detail, offers, fingerprint,"
                " created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (approval_id, task_id, call_id, kind.value, "pending", self._text(summary), self._text(detail),
                 json.dumps(stored), fingerprint, time.time()))
            state = CallState.SUSPENDED if kind is ApprovalKind.QUESTION else CallState.WAITING
            self._set_call(con, call, state, risk=risk, summary=summary)
            con.execute("UPDATE tasks SET status=?, updated_at=? WHERE id=?",
                        (task_status.value, time.time(), task_id))
            self._event(con, task_id, "approval", {
                "approval_id": approval_id, "call_id": call_id, "status": "pending", "kind": kind.value,
                "summary": self._text(summary)})
            self._task_event(con, task_id)
            return self._approval(con.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone())

    def decide_approval(self, id: str, status: ApprovalStatus, by: str, answer: str | None = None,
                        rule: RuleOffer | None = None) -> Approval:
        """Record the user's decision and queue the task again. Works once, from PENDING only.

        ACTION and RECOVERY take APPROVED or DENIED. QUESTION takes ANSWERED (with ``answer``) or DENIED.
        ``rule`` must be one of the approval's own offers. A second decision raises ``Conflict``.
        """
        with self._tx() as con:
            return self._decide(con, id, ApprovalStatus(status), by, answer, rule)

    def deny_and_send(self, approval_id: str, text: str, attachments: Iterable[Mapping[str, Any]] = (), *,
                      key: str | None = None, by: str = "user") -> Message:
        """Deny a card and have the task read a message instead, together. The rest of that step does not start.

        A repeat with the same ``key`` returns the first message, and denies the card if it still waits. ``Conflict`` means
        that the card was not denied by this.
        """
        with self._tx() as con:
            row = con.execute("SELECT * FROM approvals WHERE id=?", (approval_id,)).fetchone()
            if row is None:
                raise NotFound(f"No approval {approval_id}.")
            repeat = key is not None and con.execute("SELECT 1 FROM user_input WHERE task_id=? AND key=?",
                                                     (row["task_id"], key)).fetchone()
            if not repeat or row["status"] != ApprovalStatus.DENIED.value:
                self._decide(con, approval_id, ApprovalStatus.DENIED, by, None, None)
                con.execute("UPDATE user_input SET urgent_at=? WHERE task_id=? AND seq IS NULL", (time.time(), row["task_id"]))
            return self._add_input(con, row["task_id"], text, attachments, key, True)

    def _decide(self, con: sqlite3.Connection, id: str, status: ApprovalStatus, by: str, answer: str | None,
                rule: RuleOffer | None) -> Approval:
        row = con.execute("SELECT * FROM approvals WHERE id=?", (id,)).fetchone()
        if row is None:
            raise NotFound(f"No approval {id}.")
        kind = ApprovalKind(row["kind"])
        if row["status"] != "pending":
            raise Conflict(f"This was already decided: {row['status']}.")
        allowed = (ApprovalStatus.ANSWERED if kind is ApprovalKind.QUESTION else ApprovalStatus.APPROVED,
                   ApprovalStatus.DENIED)
        if status not in allowed:
            raise ValueError(f"A {kind.value} cannot be {status.value}.")
        if status is ApprovalStatus.ANSWERED and answer is None:
            raise ValueError("An answer is needed.")
        if rule is not None:
            if status is not ApprovalStatus.APPROVED or kind is not ApprovalKind.ACTION:
                raise ValueError("A rule can only come with an approved action.")
            if rule not in self._approval(row).offers:
                raise ValueError("This rule was not offered.")
        task, call = self._task_row(con, row["task_id"]), self._call_row(con, row["call_id"])
        expected = CallState.SUSPENDED if kind is ApprovalKind.QUESTION else CallState.WAITING
        if task["status"] not in _WAITING or task["cancel_requested"] or call["state"] != expected.value:
            raise Conflict("The task no longer waits for this decision.")
        answer = None if answer is None else self._text(answer)
        con.execute("UPDATE approvals SET status=?, answer=?, decided_at=?, decided_by=? WHERE id=?",
                    (status.value, answer, time.time(), by, id))
        if rule is not None:
            self._insert_rule(con, rule.tool, rule.match, rule.value, by)
        if status is ApprovalStatus.APPROVED:
            self._set_call(con, call, CallState.APPROVED)
        elif status is ApprovalStatus.DENIED:
            self._close_denied(con, call, kind, answer)
        self._event(con, row["task_id"], "approval", {
            "approval_id": id, "call_id": row["call_id"], "status": status.value, "kind": kind.value})
        self._queue(con, row["task_id"])
        return self._approval(con.execute("SELECT * FROM approvals WHERE id=?", (id,)).fetchone())

    def _close_denied(self, con: sqlite3.Connection, call: sqlite3.Row, kind: ApprovalKind,
                      answer: str | None) -> None:
        comment = f" The user's comment: {answer}" if answer and answer.strip() else ""
        if kind is ApprovalKind.RECOVERY:
            self._close_call(con, call, CallState.ERROR,
                             OUTCOME_UNKNOWN + " The user chose not to run it again." + comment)
        elif kind is ApprovalKind.QUESTION:
            what = "The page asks for a sign-in, and the user chose not to sign in." if str(call["tool"]).startswith("browser_") else "The user chose not to answer."
            self._close_call(con, call, CallState.DENIED, f"[Buddy] {what}" + comment)
        else:
            self._close_unrun(con, call, CallState.DENIED,
                              "[Buddy] The user denied this action, and it did not run. Do not look for another way "
                              "to do the same thing." + comment, "The user denied it." + comment)

    def list_approvals(self, status: ApprovalStatus | None = ApprovalStatus.PENDING,
                       limit: int = 500) -> list[Approval]:
        """Oldest first while pending, otherwise newest first. ``None`` lists every status."""
        if status is None:
            rows = self._con().execute("SELECT * FROM approvals ORDER BY n DESC LIMIT ?", (limit,)).fetchall()
        else:
            status = ApprovalStatus(status)
            order = "n" if status is ApprovalStatus.PENDING else "n DESC"
            rows = self._con().execute(f"SELECT * FROM approvals WHERE status=? ORDER BY {order} LIMIT ?",
                                       (status.value, limit)).fetchall()
        return [self._approval(row) for row in rows]

    def get_approval(self, id: str) -> Approval | None:
        row = self._con().execute("SELECT * FROM approvals WHERE id=?", (id,)).fetchone()
        return None if row is None else self._approval(row)

    def approval_for_call(self, call_id: str) -> Approval | None:
        """The newest approval for a call."""
        row = self._con().execute("SELECT * FROM approvals WHERE call_id=? ORDER BY n DESC LIMIT 1",
                                  (call_id,)).fetchone()
        return None if row is None else self._approval(row)

    def approval_fingerprints(self, call_id: str) -> list[str]:
        """Fingerprints of all approvals for a call, oldest first."""
        rows = self._con().execute("SELECT fingerprint FROM approvals WHERE call_id=? ORDER BY n", (call_id,))
        return [row[0] for row in rows.fetchall()]

    # --------------------------------------------------------------------- rules

    @staticmethod
    def _rule(row: sqlite3.Row) -> Rule:
        return Rule(id=row["id"], tool=row["tool"], match=row["match"], value=row["value"],
                    created_at=row["created_at"], created_by=row["created_by"])

    def _insert_rule(self, con: sqlite3.Connection, tool: str, match: str, value: str, by: str) -> Rule:
        if match not in MATCH_KINDS:
            raise ValueError(f"Unknown rule match {match!r}. Use one of: {', '.join(MATCH_KINDS)}.")
        if not tool or tool == "*":
            raise ValueError("A rule names one tool.")
        if self._text(value) != value:
            raise ValueError("The rule holds a character or a key that cannot be saved, so it was not added.")
        found = con.execute("SELECT * FROM rules WHERE tool=? AND match=? AND value=?",
                            (tool, match, value)).fetchone()
        if found is None:
            rule_id = _new_id()
            con.execute("INSERT INTO rules(id, tool, match, value, created_at, created_by) VALUES (?,?,?,?,?,?)",
                        (rule_id, tool, match, value, time.time(), by))
            self._event(con, None, "rule", {"rule_id": rule_id, "action": "added", "tool": tool, "match": match,
                                            "value": value})
            found = con.execute("SELECT * FROM rules WHERE id=?", (rule_id,)).fetchone()
        return self._rule(found)

    def add_rule(self, tool: str, match: str, value: str, by: str = "user") -> Rule:
        with self._tx() as con:
            return self._insert_rule(con, tool, match, value, by)

    def list_rules(self) -> list[Rule]:
        rows = self._con().execute("SELECT * FROM rules ORDER BY created_at, rowid").fetchall()
        return [self._rule(row) for row in rows]

    def drop_connector_rules(self, connector: str) -> int:
        """Tidy up after a deleted connector. Its rules would match nothing any more: their value holds its identity."""
        with self._tx() as con:
            gone = [row["id"] for row in con.execute("SELECT id, value FROM rules WHERE match='tool'")
                    if row["value"].startswith(f"{connector}:")]
            for id in gone:
                con.execute("DELETE FROM rules WHERE id=?", (id,))
                self._event(con, None, "rule", {"rule_id": id, "action": "deleted"})
            return len(gone)

    def delete_rule(self, id: str) -> bool:
        with self._tx() as con:
            gone = con.execute("DELETE FROM rules WHERE id=?", (id,)).rowcount > 0
            if gone:
                self._event(con, None, "rule", {"rule_id": id, "action": "deleted"})
            return gone

    # ----------------------------------------------------------------- schedules

    @staticmethod
    def _bare_schedule(row: sqlite3.Row) -> Schedule:
        return Schedule(
            id=row["id"], title=row["title"], prompt=row["prompt"], workspace=row["workspace"], kind=row["kind"],
            spec=row["spec"], enabled=bool(row["enabled"]), next_run_at=row["next_run_at"],
            last_run_at=row["last_run_at"], created_at=row["created_at"])

    def _schedule(self, row: sqlite3.Row) -> Schedule:
        found = self._bare_schedule(row)
        for table, field in (("schedule_buddies", "buddy_id"), ("schedule_groups", "group_id")):
            owner = self._con().execute(f"SELECT {field} FROM {table} WHERE schedule_id=?", (found.id,)).fetchone()
            setattr(found, field, owner[0] if owner else None)
        return found

    @staticmethod
    def _schedule_row(con: sqlite3.Connection, schedule_id: str) -> sqlite3.Row:
        row = con.execute("SELECT * FROM schedules WHERE id=?", (schedule_id,)).fetchone()
        if row is None:
            raise NotFound(f"No schedule {schedule_id}.")
        return row

    @staticmethod
    def _first_run(kind: str, spec: str, enabled: bool) -> float | None:
        run_at = next_run(kind, spec, time.time())
        if not enabled:
            return None
        if run_at is None:
            raise ValueError("This time is in the past, so the schedule would never run.")
        return run_at

    def add_schedule(self, title: str, prompt: str, workspace: str | Path, kind: str, spec: str,
                     next_run_at: float | None = None, enabled: bool = True, buddy_id: str | None = None,
                     group_id: str | None = None) -> Schedule:
        """Add a schedule. ``next_run_at`` is worked out from ``spec`` when it is None. Bad specs raise ValueError.

        Its task is for ``buddy_id``, if given. With ``group_id`` it writes its prompt to that group instead.
        """
        prompt, spec = self._text(prompt), str(spec).strip()
        if not prompt.strip():
            raise ValueError("A schedule needs a prompt.")
        first = self._first_run(kind, spec, enabled) if next_run_at is None else next_run_at
        with self._tx() as con:
            schedule_id = _new_id()
            con.execute(
                "INSERT INTO schedules(id, title, prompt, workspace, kind, spec, enabled, next_run_at, last_run_at, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,NULL,?)",
                (schedule_id, self._text(title or "").strip() or _title(prompt), prompt, str(workspace), kind, spec,
                 int(enabled), first, time.time()))
            self._set_who(con, schedule_id, buddy_id, group_id)
            self._event(con, None, "schedule", {"schedule_id": schedule_id, "action": "added"})
            return self._schedule(self._schedule_row(con, schedule_id))

    def _set_who(self, con: sqlite3.Connection, schedule_id: str, buddy_id: str | None, group_id: str | None) -> None:
        """Who does a schedule's work: one Buddy with its own limits, a group, or neither."""
        if buddy_id is not None and group_id is not None:
            raise ValueError("A schedule is for one Buddy or for one group, not for both.")
        for table in ("schedule_buddies", "schedule_groups"):
            con.execute(f"DELETE FROM {table} WHERE schedule_id=?", (schedule_id,))
        if buddy_id is not None:
            self.groups._live_buddy(con, buddy_id)
            con.execute("INSERT INTO schedule_buddies(schedule_id, buddy_id) VALUES (?,?)", (schedule_id, buddy_id))
        if group_id is not None:
            self.groups._group_row(con, group_id)
            con.execute("INSERT INTO schedule_groups(schedule_id, group_id) VALUES (?,?)", (schedule_id, group_id))

    def update_schedule(self, id: str, *, expect: Mapping[str, Any] | None = None, **changes: Any) -> Schedule:
        """Change any of title, prompt, workspace, kind, spec, enabled, next_run_at, buddy_id, group_id.

        The next run is worked out again when kind, spec or enabled change, unless it is given too. ``expect`` holds fields as
        the user saw them: if one is different by now, ``Conflict``, and nothing changes.
        """
        known = ("title", "prompt", "workspace", "kind", "spec", "enabled", "next_run_at")
        unknown = set(changes) - {*known, "buddy_id", "group_id"}
        if unknown:
            raise ValueError(f"Unknown schedule field: {', '.join(sorted(unknown))}.")
        with self._tx() as con:
            row = self._schedule_row(con, id)
            as_seen(self._schedule(row), expect)
            if {"buddy_id", "group_id"} & set(changes) or changes.get("enabled"):  # who does it must still be there
                old = self._schedule(row)
                self._set_who(con, id, changes.get("buddy_id", old.buddy_id), changes.get("group_id", old.group_id))
            merged = {name: changes.get(name, row[name]) for name in known}
            merged["enabled"] = bool(merged["enabled"])
            merged["workspace"] = str(merged["workspace"])
            merged["spec"] = str(merged["spec"]).strip()
            merged["title"], merged["prompt"] = self._text(merged["title"]), self._text(merged["prompt"])
            if not merged["prompt"].strip():
                raise ValueError("A schedule needs a prompt.")
            timing_changed = any(merged[name] != (bool(row[name]) if name == "enabled" else row[name])
                                 for name in ("kind", "spec", "enabled"))
            if "next_run_at" not in changes and timing_changed:
                merged["next_run_at"] = self._first_run(merged["kind"], merged["spec"], merged["enabled"])
            con.execute(
                "UPDATE schedules SET title=?, prompt=?, workspace=?, kind=?, spec=?, enabled=?, next_run_at=?"
                " WHERE id=?", (*[merged[name] for name in known], id))
            self._event(con, None, "schedule", {"schedule_id": id, "action": "changed"})
            return self._schedule(self._schedule_row(con, id))

    def delete_schedule(self, id: str) -> bool:
        with self._tx() as con:
            gone = con.execute("DELETE FROM schedules WHERE id=?", (id,)).rowcount > 0
            for table in ("schedule_buddies", "schedule_groups"):
                con.execute(f"DELETE FROM {table} WHERE schedule_id=?", (id,))
            if gone:
                self._event(con, None, "schedule", {"schedule_id": id, "action": "deleted"})
            return gone

    def get_schedule(self, id: str) -> Schedule | None:
        row = self._con().execute("SELECT * FROM schedules WHERE id=?", (id,)).fetchone()
        return None if row is None else self._schedule(row)

    def list_schedules(self) -> list[Schedule]:
        rows = self._con().execute("SELECT * FROM schedules ORDER BY created_at, rowid").fetchall()
        return [self._schedule(row) for row in rows]

    def due_schedules(self, now: float) -> list[Schedule]:
        """Enabled schedules whose time has come and whose previous task has ended."""
        rows = self._con().execute(
            "SELECT * FROM schedules s WHERE enabled=1 AND next_run_at IS NOT NULL AND next_run_at<=? AND NOT EXISTS"
            " (SELECT 1 FROM tasks t WHERE t.schedule_id=s.id AND t.status NOT IN ('done','failed','cancelled'))"
            " ORDER BY next_run_at", (now,)).fetchall()
        return [self._schedule(row) for row in rows]

    def fire_schedule(self, schedule_id: str, next_run_at: float | None) -> Task | GroupMessage | None:
        """Create the schedule's task, or its message to a group, and advance its time together.

        Returns None, with nothing changed, when it is no longer due: disabled, already fired, or its
        previous task is unfinished. ``next_run_at`` None turns the schedule off.
        """
        with self._tx() as con:
            row = self._schedule_row(con, schedule_id)
            now = time.time()
            if not row["enabled"] or row["next_run_at"] is None or row["next_run_at"] > now:
                return None
            if con.execute("SELECT 1 FROM tasks WHERE schedule_id=? AND status NOT IN ('done','failed','cancelled')",
                           (schedule_id,)).fetchone():
                return None
            group = con.execute("SELECT group_id FROM schedule_groups WHERE schedule_id=?", (schedule_id,)).fetchone()
            if group is not None:
                message = self.groups.from_schedule(con, group["group_id"], row["title"], row["prompt"])
                if message is None:
                    return None  # the group still works on the last one
                con.execute("UPDATE schedules SET next_run_at=?, last_run_at=?, enabled=? WHERE id=?",
                            (next_run_at, now, int(next_run_at is not None), schedule_id))
                self._event(con, None, "schedule", {"schedule_id": schedule_id, "action": "fired"})
                return message
            owner = con.execute("SELECT buddy_id FROM schedule_buddies WHERE schedule_id=?", (schedule_id,)).fetchone()
            task = self._insert_task(con, row["prompt"], row["workspace"], row["title"], "schedule", None, None,
                                     schedule_id, 0, buddy_id=owner["buddy_id"] if owner else None)
            con.execute("UPDATE schedules SET next_run_at=?, last_run_at=?, enabled=? WHERE id=?",
                        (next_run_at, now, int(next_run_at is not None), schedule_id))
            self._event(con, task.id, "schedule", {"schedule_id": schedule_id, "action": "fired"})
            return task

    # --------------------------------------------------------------------- notes

    @staticmethod
    def _note(row: sqlite3.Row) -> Note:
        return Note(id=row["id"], title=row["title"], body=row["body"], tags=json.loads(row["tags"]),
                    created_at=row["created_at"], updated_at=row["updated_at"])

    def _notes(self, rows: Iterable[sqlite3.Row]) -> list[Note]:
        """Notes with the tasks that made and changed them."""
        notes = [self._note(row) for row in rows]
        for note in notes:
            found = self._con().execute("SELECT * FROM note_tasks WHERE note_id=?", (note.id,)).fetchone()
            if found is not None:
                note.task_id, note.changed_by = found["task_id"], found["changed_by"]
            owner = self._con().execute("SELECT buddy_id FROM note_owners WHERE note_id=?", (note.id,)).fetchone()
            note.buddy_id = owner["buddy_id"] if owner else None
            check = self._con().execute("SELECT looked, own FROM note_checks WHERE note_id=?", (note.id,)).fetchone()
            note.looked, note.own = (bool(check["looked"]), bool(check["own"])) if check else (False, True)
        return notes

    def _on_a_card(self, con: sqlite3.Connection, task_id: str | None, call_id: str | None) -> bool:
        """Whether the user approved this very call of the task on a card, which showed the text. A rule leaves no card."""
        row = con.execute("SELECT kind, status FROM approvals WHERE call_id=? AND task_id=? ORDER BY n DESC LIMIT 1", (call_id, task_id)).fetchone()
        return row is not None and row["status"] == ApprovalStatus.APPROVED.value and row["kind"] != ApprovalKind.QUESTION.value

    def _may_touch(self, con: sqlite3.Connection, note: Note, task_id: str | None, call_id: str | None) -> bool:
        """Returns whether the user looks at this change. Refuses a task that touches a text of the user without a card."""
        looked = task_id is None or self._on_a_card(con, task_id, call_id)
        if note.own and not looked:
            raise Conflict("The user wrote, changed or kept this note, so only a yes on a card can change it.")
        return looked

    @staticmethod
    def _checked(con: sqlite3.Connection, note: Note) -> None:
        con.execute("INSERT OR REPLACE INTO note_checks(note_id, looked, own, stamp) VALUES (?,?,?,?)", (note.id, note.looked, note.own, note.updated_at))

    def count_notes_to_look_at(self) -> int:
        return self._con().execute("SELECT COUNT(*) FROM note_checks WHERE NOT looked").fetchone()[0]

    def notes_to_look_at(self) -> list[Note]:
        """Notes that a task saved or changed by a rule since the user last looked at them. The newest first."""
        rows = self._con().execute("SELECT * FROM notes WHERE id IN (SELECT note_id FROM note_checks WHERE NOT looked) ORDER BY updated_at DESC").fetchall()
        return self._notes(rows)

    def keep_note(self, id: str, *, expect: Mapping[str, Any]) -> Note:
        """The user looked at a note as ``expect`` has it, and it stays. From now on it counts as the user's own."""
        with self._tx() as con:
            row = con.execute("SELECT * FROM notes WHERE id=?", (id,)).fetchone()
            if row is None:
                raise NotFound(f"No note {id}.")
            (note,) = self._notes([row])
            as_seen(note, expect)
            note.looked = note.own = True
            self._checked(con, note)
            self._event(con, None, "note", {"note_id": id, "action": "kept"})
            return note

    def _index_note(self, con: sqlite3.Connection, note: Note | None, note_id: str) -> None:
        if not self._fts:
            return
        if con.execute("DELETE FROM notes_fts WHERE id=?", (note_id,)).rowcount:
            self.finder.words_went(con)
        if note is not None:
            con.execute("INSERT INTO notes_fts(id, title, body, tags) VALUES (?,?,?,?)",
                        (note.id, *map(_with_folded, (note.title, note.body, " ".join(note.tags)))))

    def add_note(self, title: str, body: str, tags: Iterable[str] = (), task_id: str | None = None,
                 buddy_id: str | None = None, *, call_id: str | None = None, suggestion: str | None = None) -> Note:
        """``task_id`` is the task that saves it, None for the user. ``buddy_id``: only for this Buddy, None for everybody.

        ``call_id``: the task's call. Only if the user approved that one on a card does the note count as looked at.
        ``suggestion`` is the one that the user saves with this. It ends in the same step, so no crash can make two notes of it.
        """
        now = time.time()
        note = Note(_new_id(), self._text(one_line(title)), self._text(body), self._tags(tags), now, now, task_id,
                    None, buddy_id)
        with self._tx() as con:
            if suggestion is not None and not self._close_suggestion(con, suggestion):
                raise Conflict("This suggestion was already decided.")
            if buddy_id is not None:
                self.groups._live_buddy(con, buddy_id)
            con.execute("INSERT INTO notes(id, title, body, tags, created_at, updated_at) VALUES (?,?,?,?,?,?)",
                        (note.id, note.title, note.body, json.dumps(note.tags), now, now))
            if buddy_id is not None:
                con.execute("INSERT INTO note_owners(note_id, buddy_id) VALUES (?,?)", (note.id, buddy_id))
            if task_id is not None:
                con.execute("INSERT INTO note_tasks(note_id, task_id, changed_by) VALUES (?,?,NULL)", (note.id, task_id))
            note.own, note.looked = task_id is None, task_id is None or self._on_a_card(con, task_id, call_id)
            self._checked(con, note)
            self._index_note(con, note, note.id)
            self._event(con, None, "note", {"note_id": note.id, "action": "added"})
        return note

    def update_note(self, id: str, title: str | None = None, body: str | None = None,
                    tags: Iterable[str] | None = None, task_id: str | None = None, *, buddy_id: str | None = _SAME,
                    expect: Mapping[str, Any] | None = None, call_id: str | None = None) -> Note:
        """``task_id`` is the task that changes it, None for the user. ``buddy_id`` is as in ``give_note``; left out, it stays.
        ``call_id`` is as in ``add_note``. Without a card, a task gets ``Conflict`` for a note that is the user's own.

        ``expect`` holds fields as the user saw them: if one is different by now, ``Conflict``, and nothing changes.
        """
        with self._tx() as con:
            row = con.execute("SELECT * FROM notes WHERE id=?", (id,)).fetchone()
            if row is None:
                raise NotFound(f"No note {id}.")
            (old,) = self._notes([row])
            as_seen(old, expect)
            looked = self._may_touch(con, old, task_id, call_id)
            owner = old.buddy_id if buddy_id is _SAME else buddy_id
            if owner != old.buddy_id:
                self._give(con, id, owner)
            note = Note(id, old.title if title is None else self._text(one_line(title)), old.body if body is None else self._text(body),
                        old.tags if tags is None else self._tags(tags), old.created_at, time.time(),
                        old.task_id, task_id, owner, looked, old.own or task_id is None)
            con.execute("INSERT OR REPLACE INTO note_tasks(note_id, task_id, changed_by) VALUES (?,?,?)",
                        (id, note.task_id, task_id))
            con.execute("UPDATE notes SET title=?, body=?, tags=?, updated_at=? WHERE id=?",
                        (note.title, note.body, json.dumps(note.tags), note.updated_at, id))
            self._checked(con, note)
            self._index_note(con, note, id)
            self._event(con, None, "note", {"note_id": id, "action": "changed"})
            return note

    def delete_note(self, id: str, *, expect: Mapping[str, Any] | None = None, task_id: str | None = None, call_id: str | None = None) -> bool:
        """``expect``, ``task_id`` and ``call_id`` are as in ``update_note``. Returns whether there was such a note."""
        with self._tx() as con:
            row = con.execute("SELECT * FROM notes WHERE id=?", (id,)).fetchone()
            if row is not None:
                (note,) = self._notes([row])
                as_seen(note, expect)
                self._may_touch(con, note, task_id, call_id)
            gone = con.execute("DELETE FROM notes WHERE id=?", (id,)).rowcount > 0
            if gone:
                for table in ("note_tasks", "note_owners", "note_checks"):
                    con.execute(f"DELETE FROM {table} WHERE note_id=?", (id,))
                self.finder.forget(con, "note", id)
                self._index_note(con, None, id)
                self._event(con, None, "note", {"note_id": id, "action": "deleted"})
            return gone

    def get_note(self, id: str) -> Note | None:
        row = self._con().execute("SELECT * FROM notes WHERE id=?", (id,)).fetchone()
        return None if row is None else self._notes([row])[0]

    def give_note(self, id: str, buddy_id: str | None) -> Note:
        """The user decides who sees a note: one Buddy, or everybody (None)."""
        with self._tx() as con:
            if con.execute("SELECT 1 FROM notes WHERE id=?", (id,)).fetchone() is None:
                raise NotFound(f"No note {id}.")
            self._give(con, id, buddy_id)
            self._event(con, None, "note", {"note_id": id, "action": "changed"})
            return self._notes([con.execute("SELECT * FROM notes WHERE id=?", (id,)).fetchone()])[0]

    def _give(self, con: sqlite3.Connection, id: str, buddy_id: str | None) -> None:
        con.execute("DELETE FROM note_owners WHERE note_id=?", (id,))
        if buddy_id is not None:
            self.groups._live_buddy(con, buddy_id)
            con.execute("INSERT INTO note_owners(note_id, buddy_id) VALUES (?,?)", (id, buddy_id))

    @staticmethod
    def _seen_by(reader: str | None) -> tuple[str, tuple[str, ...]]:
        """A condition on ``n.id``. ``ALL_NOTES`` is the user's page; None an ordinary task, which sees no Buddy's own notes."""
        if reader == ALL_NOTES:
            return "1", ()
        return "n.id NOT IN (SELECT note_id FROM note_owners WHERE buddy_id IS NOT ?)", (reader,)

    def fitting_notes(self, text: str, limit: int = 20, reader: str | None = ALL_NOTES) -> tuple[list[Note], int]:
        """The notes that share the most telling words with a text, best first, and how many notes there are.

        This is for the prompt, so notes that the user has not looked at are only counted.
        """
        con, (seen, who) = self._con(), self._seen_by(reader)
        total = con.execute(f"SELECT COUNT(*) FROM notes n WHERE {seen}", who).fetchone()[0]
        seen += " AND n.id IN (SELECT note_id FROM note_checks WHERE looked)"
        words = telling_words(self._text(text))
        if not total or not words:
            return [], total
        if self._fts:
            rows = con.execute(f"SELECT n.* FROM notes_fts f JOIN notes n ON n.id=f.id WHERE notes_fts MATCH ? AND {seen}"
                               " ORDER BY bm25(notes_fts, 0, 5, 1, 5), n.updated_at DESC LIMIT ?",
                               (" OR ".join(f'"{word}"*' for word in words), *who, limit)).fetchall()
        else:
            count = "+".join(["(words LIKE ?)"] * len(words))
            rows = con.execute(f"{_WORDS_SQL} SELECT n.*, {count} AS hits FROM notes n JOIN w ON w.of=n.id WHERE hits>0 AND {seen}"
                               " ORDER BY hits DESC, updated_at DESC LIMIT ?", (*(f"%{word}%" for word in words), *who, limit)).fetchall()
        return self._notes(rows), total

    def search_notes(self, query: str = "", limit: int = 20, reader: str | None = ALL_NOTES) -> list[Note]:
        """Notes that hold every word (as a prefix), best first. If none do, notes that hold any of them."""
        con, (seen, who) = self._con(), self._seen_by(reader)
        words = re.findall(r"\w+", fold(self._text(query or "")))[:20]
        if not (query or "").strip():
            rows = con.execute(f"SELECT * FROM notes n WHERE {seen} ORDER BY updated_at DESC LIMIT ?", (*who, limit)).fetchall()
            return self._notes(rows)
        if self._fts and words:
            for joiner in (" AND ", " OR "):
                match = joiner.join(f'"{word}"*' for word in words)
                rows = con.execute(
                    f"SELECT n.* FROM notes_fts f JOIN notes n ON n.id=f.id WHERE notes_fts MATCH ? AND {seen}"
                    " ORDER BY f.rank LIMIT ?", (match, *who, limit)).fetchall()
                if rows:
                    return self._notes(rows)
            return []
        for joiner in (" AND ", " OR "):
            terms = words or [query.strip()]
            clause = joiner.join("words LIKE ? ESCAPE '\\'" for _ in terms)
            values = ["%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%" for term in terms]
            rows = con.execute(f"{_WORDS_SQL} SELECT n.* FROM notes n JOIN w ON w.of=n.id WHERE ({clause}) AND {seen} ORDER BY updated_at DESC LIMIT ?",
                               (*values, *who, limit)).fetchall()
            if rows:
                return self._notes(rows)
        return []

    # -------------------------------------------------------------------- events

    def add_event(self, task_id: str | None, kind: str, payload: Mapping[str, Any]) -> int:
        with self._tx() as con:
            return self._event(con, task_id, kind, payload)

    def events_after(self, seq: int, limit: int = 500, task_id: str | None = None) -> list[Event]:
        query, values = "SELECT * FROM events WHERE seq>?", [seq]
        if task_id is not None:
            query += " AND task_id=?"
            values.append(task_id)
        rows = self._con().execute(query + " ORDER BY seq LIMIT ?", (*values, limit)).fetchall()
        return [Event(seq=row["seq"], task_id=row["task_id"], kind=row["kind"], payload=json.loads(row["payload"]),
                      created_at=row["created_at"]) for row in rows]

    def last_event_seq(self) -> int:
        return self._con().execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0]

    def wait_for_event(self, seq: int, timeout: float) -> bool:
        """Block until an event newer than ``seq`` exists, or the timeout. Also sees other processes' events."""
        end = time.monotonic() + timeout
        while True:
            with self._changed:
                if self.last_event_seq() > seq:
                    return True
                left = end - time.monotonic()
                if left <= 0:
                    return False
                self._changed.wait(min(left, 1.0))

    def purge_events(self, before: float) -> int:
        with self._tx() as con:
            # The newest event stays, so readers that hold its number remain valid.
            return con.execute("DELETE FROM events WHERE created_at<? AND seq<(SELECT MAX(seq) FROM events)",
                               (before,)).rowcount

    # ------------------------------------------- what Buddy learned: see learning.py

    def learning(self) -> dict[str, Any]:
        """Whether Buddy may look at finished work, and since when. On until the user turns it off."""
        value = self.get_setting(LEARNING_KEY)
        if value is None:  # what ended before the update is left alone
            with self._tx() as con:
                con.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?,?)", (LEARNING_KEY, json.dumps({"on": True, "since": time.time()})))
            value = self.get_setting(LEARNING_KEY)
        return value

    def set_learning(self, on: bool) -> None:
        if self.learning()["on"] is not on:
            self.set_setting(LEARNING_KEY, {"on": on, "since": time.time()})

    def stop_learning(self, con: sqlite3.Connection) -> None:
        """An older copy of the database came back, and the user may have turned this off since."""
        con.execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?,?)", (LEARNING_KEY, json.dumps({"on": False, "since": time.time()})))
        self._event(con, None, "setting", {"key": LEARNING_KEY})

    def something_open(self) -> bool:
        """Whether any task runs or is about to, or a Buddy has a turn to take. One that waits for the user may do so for days, so it does not count."""
        return bool(self._con().execute(
            "SELECT EXISTS (SELECT 1 FROM tasks WHERE status IN ('queued','running')) OR EXISTS (SELECT 1 FROM group_turns t"
            " JOIN buddy_groups g ON g.id=t.group_id WHERE t.state='waiting' AND g.state='active')").fetchone()[0])

    def tasks_to_review(self, since: float, before: float, limit: int = 20) -> list[tuple[Task, int, int]]:
        """Main tasks that ended in this time and were not looked at yet, or got a new message since. Not while a suggestion of theirs is open.

        First those in which the user denied something with words, also in a subtask, then the newest. With each the last message
        that a review has covered, and the last one there is. Not the lasting tasks of groups: they never end.
        """
        con = self._con()
        rows = con.execute(
            "WITH RECURSIVE told(id) AS (SELECT a.task_id FROM approvals a WHERE a.status='denied' AND (TRIM(COALESCE(a.answer, ''))<>''"
            f" OR {ANSWERED_INSTEAD}) UNION SELECT c.parent_id FROM tasks c JOIN told ON told.id=c.id WHERE c.parent_id IS NOT NULL)"
            " SELECT t.*, COALESCE(r.seq, 0) AS covered FROM tasks t LEFT JOIN task_reviews r ON r.task_id=t.id"
            f" WHERE t.finished_at>? AND t.finished_at<? AND t.status IN {_TERMINAL_SQL} AND t.parent_id IS NULL AND t.group_id IS NULL"
            " AND (r.task_id IS NULL OR r.tries BETWEEN 1 AND ? OR r.begun<(SELECT MAX(seq) FROM user_input WHERE task_id=t.id))"
            " AND t.id NOT IN (SELECT task_id FROM suggestions) ORDER BY t.id IN (SELECT id FROM told) DESC, t.finished_at DESC, t.n DESC LIMIT ?",
            (since, before, MAX_REVIEW_TRIES - 1, limit)).fetchall()
        return [(self._task(row), row["covered"], con.execute("SELECT MAX(seq) FROM messages WHERE task_id=?", (row["id"],)).fetchone()[0]) for row in rows]

    def reviews_today(self) -> int:
        """Requests to the model today. A clock that is set back does not begin a new day."""
        now, today = self.get_setting(_REVIEWS_KEY), time.strftime("%Y-%m-%d")
        if now is None or now["day"] < today:
            return 0
        if date.fromisoformat(now["day"]) - date.fromisoformat(today) > timedelta(days=7):  # the clock was wrong when it was noted
            self.set_setting(_REVIEWS_KEY, {**now, "day": today})
        return now["count"]

    def begin_review(self, task_id: str, top: int, most: int) -> bool:
        """Count a request to the model before it is made, so that a crash in the middle cannot repeat it for ever.

        False when there were ``most`` of them today, or when the task went on or was deleted.
        """
        count, today = self.reviews_today(), time.strftime("%Y-%m-%d")  # only the one thread of the runner counts
        if count >= most:
            return False
        with self._tx() as con:
            if not self._still_ended(con, task_id, top):
                return False
            day = max(today, (self.get_setting(_REVIEWS_KEY) or {"day": today})["day"])
            con.execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?,?)", (_REVIEWS_KEY, json.dumps({"day": day, "count": count + 1})))
            con.execute("INSERT INTO task_reviews(task_id, seq, begun, tries) VALUES (?,0,?,1) ON CONFLICT(task_id) DO UPDATE SET"
                        " tries=CASE WHEN begun=excluded.begun THEN tries+1 ELSE 1 END, begun=excluded.begun", (task_id, top))
            return True

    def end_review(self, task_id: str, top: int, found: Iterable[Mapping[str, Any]] = (), most: int = 2) -> int:
        """The task was looked at up to message ``top``. Keeps the first ``most`` that are new, and returns how many. Nothing if the task went on.

        ``keys`` of a suggestion say what it is about. One with a key that the user has decided about, or that is still open, is left out.
        """
        with self._tx() as con:
            if not self._still_ended(con, task_id, top):
                return 0
            con.execute("INSERT INTO task_reviews(task_id, seq, begun, tries) VALUES (?,?,?,0) ON CONFLICT(task_id) DO UPDATE SET"
                        " seq=excluded.seq, begun=excluded.begun, tries=0", (task_id, top, top))
            known = {row["key"] for row in con.execute("SELECT key FROM suggestion_keys")}
            known |= {key for row in con.execute("SELECT keys FROM suggestions") for key in json.loads(row["keys"])}
            kept = 0
            for item in found:
                if kept == most or known.intersection(item["keys"]):
                    continue
                known.update(item["keys"])
                con.execute("INSERT INTO suggestions(id, task_id, kind, target, file, old, text, reason, evidence, keys, created_at)"
                            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                            (_new_id(), task_id, item["kind"], *(self._text(item[name]) for name in ("target", "file", "old", "text", "reason", "evidence")),
                             json.dumps(item["keys"]), time.time()))
                kept += 1
            if kept:
                self._event(con, task_id, "suggestion", {"action": "added", "count": kept})
            return kept

    @staticmethod
    def _still_ended(con: sqlite3.Connection, task_id: str, top: int) -> bool:
        return con.execute(f"SELECT 1 FROM tasks t WHERE id=? AND status IN {_TERMINAL_SQL} AND (SELECT MAX(seq) FROM messages WHERE task_id=t.id)=?",
                           (task_id, top)).fetchone() is not None

    def suggestions(self, since: float) -> list[Suggestion]:
        """What the user has not decided yet, the oldest first. Only the page may show them: no tool and no prompt gets them."""
        return [self._suggestion(row) for row in self._con().execute("SELECT * FROM suggestions WHERE created_at>=? ORDER BY n", (since,)).fetchall()]

    def count_suggestions(self, since: float, task_id: str | None = None) -> int:
        return self._con().execute("SELECT COUNT(*) FROM suggestions WHERE created_at>=? AND (? IS NULL OR task_id=?)", (since, task_id, task_id)).fetchone()[0]

    def get_suggestion(self, id: str) -> Suggestion | None:
        row = self._con().execute("SELECT * FROM suggestions WHERE id=?", (id,)).fetchone()
        return None if row is None else self._suggestion(row)

    @staticmethod
    def _suggestion(row: sqlite3.Row) -> Suggestion:
        return Suggestion(**{name: row[name] for name in ("id", "task_id", "kind", "target", "file", "old", "text", "reason", "evidence", "created_at")})

    def close_suggestion(self, id: str, refused: bool = False) -> bool:
        """The user has decided about it. The text goes; what stays are keys by which the same thing is known again.

        Of one that he ``refused`` the title stays as well, until its task goes or for as long as an open one would stay.
        """
        with self._tx() as con:
            return self._close_suggestion(con, id, refused)

    def _close_suggestion(self, con: sqlite3.Connection, id: str, refused: bool = False) -> bool:
        row = con.execute("SELECT * FROM suggestions WHERE id=?", (id,)).fetchone()
        if row is None:
            return False
        con.executemany("INSERT OR IGNORE INTO suggestion_keys(key, created_at) VALUES (?,?)", [(key, time.time()) for key in json.loads(row["keys"])])
        if refused and row["kind"] != "fix":  # of that the title is only the name of the skill, which says nothing
            con.execute("INSERT INTO refused_suggestions(task_id, kind, title, created_at) VALUES (?,?,?,?)", (row["task_id"], row["kind"], row["target"], time.time()))
        con.execute("DELETE FROM suggestions WHERE id=?", (id,))
        self.finder.words_went(con)  # so that the write-ahead log is emptied soon
        self._event(con, row["task_id"], "suggestion", {"action": "closed"})
        return True

    def known_suggestions(self, since: float, buddy_id: str | None, limit: int = 40) -> list[tuple[str, str, bool]]:
        """(kind, title, whether the user refused it) of what was suggested lately and not saved, the newest first. Notes only from the work of this Buddy."""
        return [(row["kind"], row["title"], bool(row["refused"])) for row in self._con().execute(
            "SELECT s.* FROM (SELECT task_id, kind, target AS title, created_at, 0 AS refused FROM suggestions UNION ALL"
            " SELECT task_id, kind, title, created_at, 1 FROM refused_suggestions) s JOIN tasks t ON t.id=s.task_id"
            " WHERE s.created_at>=? AND (s.kind<>'note' OR t.buddy_id IS ?) ORDER BY s.created_at DESC LIMIT ?", (since, buddy_id, limit)).fetchall()]

    def drop_old_suggestions(self, before: float) -> int:
        with self._tx() as con:
            gone = sum(con.execute(f"DELETE FROM {table} WHERE created_at<?", (before,)).rowcount for table in ("suggestions", "refused_suggestions"))
            if gone:
                self.finder.words_went(con)
                self._event(con, None, "suggestion", {"action": "expired", "count": gone})
            return gone

    # ------------------------------------------------- skills, settings, sessions

    def skill_hash(self, name: str) -> str | None:
        row = self._con().execute("SELECT sha256 FROM skills WHERE name=?", (name,)).fetchone()
        return None if row is None else row["sha256"]

    def approved_skills(self) -> dict[str, str]:
        """Every approval: name -> hash. Whether the folder still has that hash is for the library to say."""
        return {row["name"]: row["sha256"] for row in self._con().execute("SELECT name, sha256 FROM skills")}

    def use_skill(self, name: str, sha256: str, task_id: str) -> None:
        """Count a use. However often a task loads a skill or its files, that is one."""
        with self._tx() as con:
            con.execute("INSERT OR REPLACE INTO skill_uses(skill, task_id, sha256, used_at) VALUES (?,?,?,?)", (name, task_id, sha256, time.time()))

    def skill_uses(self) -> dict[str, dict[str, Any]]:
        """For each skill that was used or is approved: ``used`` (tasks), ``failed`` (how many of them), ``last`` use, and
        since when it is ``quiet``: its last use or approval, or the day when Buddy began to count."""
        con, since = self._con(), float(self.get_setting(COUNTED_KEY) or time.time())
        found = {row["skill"]: {"used": row["used"], "failed": row["failed"], "last": row["last"], "quiet": max(since, row["last"])} for row in con.execute(
            "SELECT u.skill, COUNT(*) AS used, SUM(u.failed OR COALESCE(t.status='failed', 0)) AS failed, MAX(u.used_at) AS last"
            " FROM skill_uses u LEFT JOIN tasks t ON t.id=u.task_id GROUP BY u.skill")}
        for row in con.execute("SELECT name, approved_at FROM skills"):
            uses = found.setdefault(row["name"], {"used": 0, "failed": 0, "last": None, "quiet": since})
            uses["quiet"] = max(uses["quiet"], row["approved_at"])
        return found

    def forget_skill_uses(self, name: str) -> None:
        with self._tx() as con:
            con.execute("DELETE FROM skill_uses WHERE skill=?", (name,))

    def approve_skill(self, name: str, sha256: str) -> None:
        with self._tx() as con:
            con.execute("INSERT OR REPLACE INTO skills(name, sha256, approved_at) VALUES (?,?,?)", (name, sha256, time.time()))
            self._event(con, None, "skill", {"name": name, "action": "approved"})

    def rename_skill(self, old: str, new: str, sha256: str) -> None:
        """The user renamed a skill: its approval goes over to the new name, and so do the wishes of the Buddies."""
        with self._tx() as con:
            if con.execute("SELECT 1 FROM skills WHERE name=?", (new,)).fetchone() is not None:
                raise Conflict(f"There is an approved skill named {new} already.")
            if con.execute("DELETE FROM skills WHERE name=?", (old,)).rowcount == 0:
                raise NotFound(f"No approved skill {old}.")
            con.execute("INSERT INTO skills(name, sha256, approved_at) VALUES (?,?,?)", (new, sha256, time.time()))
            con.execute("DELETE FROM skill_uses WHERE skill=?", (new,))
            con.execute("UPDATE skill_uses SET skill=? WHERE skill=?", (new, old))
            for row in con.execute("SELECT id, skills FROM buddies").fetchall():
                names = [new if name == old else name for name in json.loads(row["skills"])]
                con.execute("UPDATE buddies SET skills=? WHERE id=?", (json.dumps(list(dict.fromkeys(names))), row["id"]))
            self._event(con, None, "skill", {"name": old, "action": "renamed", "to": new})

    def revoke_skill(self, name: str) -> bool:
        with self._tx() as con:
            gone = con.execute("DELETE FROM skills WHERE name=?", (name,)).rowcount > 0
            if gone:
                self._event(con, None, "skill", {"name": name, "action": "revoked"})
            return gone

    def get_setting(self, key: str, default: Any = None) -> Any:
        row = self._con().execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return default if row is None else json.loads(row["value"])

    def set_setting(self, key: str, value: Any) -> None:
        """Store any JSON value. None removes the key. The event names the key only, never the value."""
        with self._tx() as con:
            if value is None:
                con.execute("DELETE FROM settings WHERE key=?", (key,))
            else:
                con.execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?,?)", (key, json.dumps(value)))
            self._event(con, None, "setting", {"key": key})

    @staticmethod
    def _settings_are(con: sqlite3.Connection, expect: Mapping[str, Any] | None) -> bool:
        for key, value in (expect or {}).items():
            row = con.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            if (None if row is None else json.loads(row["value"])) != value:
                return False
        return True

    def set_settings(self, values: Mapping[str, Any], *, expect: Mapping[str, Any] | None = None,
                     end_sessions: bool = False) -> bool:
        """Change several settings together. False, with nothing changed, when a key in ``expect`` has another value.

        None removes a key, and in ``expect`` means that the key is absent.
        """
        with self._tx() as con:
            if not self._settings_are(con, expect):
                return False
            for key, value in values.items():
                if value is None:
                    con.execute("DELETE FROM settings WHERE key=?", (key,))
                else:
                    con.execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?,?)", (key, json.dumps(value)))
                self._event(con, None, "setting", {"key": key})
            if end_sessions:
                con.execute("DELETE FROM sessions")
            return True

    def add_session(self, token_hash: str, expires_at: float, data: Mapping[str, Any] | None = None, *,
                    expect: Mapping[str, Any] | None = None) -> bool:
        """Remember a signed-in browser. Pass a hash of the token, never the token.

        False, with nothing saved, when a setting in ``expect`` has another value now.
        """
        with self._tx() as con:
            if not self._settings_are(con, expect):
                return False
            con.execute("INSERT OR REPLACE INTO sessions(token_hash, created_at, expires_at, data) VALUES (?,?,?,?)",
                        (token_hash, time.time(), expires_at, json.dumps(dict(data or {}))))
            return True

    def get_session(self, token_hash: str) -> dict[str, Any] | None:
        """``{token_hash, created_at, expires_at, data}``, or None when unknown or expired."""
        row = self._con().execute("SELECT * FROM sessions WHERE token_hash=? AND expires_at>?",
                                  (token_hash, time.time())).fetchone()
        if row is None:
            return None
        return {"token_hash": row["token_hash"], "created_at": row["created_at"], "expires_at": row["expires_at"],
                "data": json.loads(row["data"])}

    def delete_session(self, token_hash: str) -> bool:
        with self._tx() as con:
            return con.execute("DELETE FROM sessions WHERE token_hash=?", (token_hash,)).rowcount > 0

    def purge_sessions(self, everyone: bool = False) -> int:
        """Remove expired sessions, or all of them, for example after a password change."""
        with self._tx() as con:
            return con.execute("DELETE FROM sessions WHERE expires_at<=? OR ?", (time.time(), int(everyone))).rowcount
