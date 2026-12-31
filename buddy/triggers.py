"""Work that starts when something happens: a file comes or changes in a folder, or a part of a web page changes.

``Triggers`` (as ``store.triggers``) holds them, and starts the work in one transaction with what was seen, so a crash
neither loses an event nor starts it twice. ``Watcher`` looks: it needs the settings and the browser, and the runner
calls it.

What limits them: one run at a time, 20 an hour, and then the trigger is off until the user turns it on. What the file
tools of its own run wrote does not start it again; if its runs seem to start each other in another way, it is off after
three. The event reaches the task as data. After a restore every trigger is off.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import stat
import threading
import time
from collections.abc import Iterable, Mapping
from fnmatch import fnmatchcase
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from .paths import PathError, PathGuard, long_form
from .record import Record
from .store import MAX_TITLE, PAUSED_KEY, Conflict, NotFound, _new_id, _title, as_seen, file_state
from .types import Trigger

if TYPE_CHECKING:
    from .config import Config
    from .store import Store

RUNS_AN_HOUR = 20
MAX_TRIGGERS, MAX_PAGES = 30, 5
PAGE_MINUTES = (15, 1440)
PAGE_PROBLEMS, RESTLESS = 4, 5  # in a row, then the trigger is off
AWAY_SECONDS, AWAY_POLL = 900.0, 60.0  # a folder that cannot be read for so long is looked at less often, until it is back
SELF_STARTS, AFTER_RUN = 3, 10.0  # so many runs in a row, by files that came during the last run or this long after it
STILL_SECONDS = 5.0  # a file counts once it has not changed for this long
BATCH_SECONDS = 60.0  # wait at most this long for the other files of a copy
MAX_FILES, SCAN_SECONDS = 20_000, 5.0
LOOK_SHARE = 20  # looking at a folder takes at most one part in 20 of the time
SHOWN_FILES, SHOWN_CHARS = 50, 8000
_UNFINISHED = "NOT IN ('done','failed','cancelled')"
_PARTS_OF_A_COPY = ("~$*", "*.tmp", "*.part", "*.partial", "*.crdownload")

_WAITS = ("often", "loop")  # turned off by Buddy itself for this: what came meanwhile is not lost
# Tools that change something, but never a file in a folder of the user.
_NO_FILES = ("add_schedule", "add_trigger", "ask_user", "browser_back", "browser_click", "browser_key", "browser_open", "browser_scroll",
             "browser_select", "browser_sign_in", "browser_tabs", "browser_type", "browser_wait", "change_skill", "delete_note", "remove_schedule",
             "report_progress", "run_subtasks", "save_note", "save_skill", "say_to_group", "stop_process", "suggest_buddy", "use_skill")

# Every version writes an event when it takes the rules back after a restore. This is the number of the last one that counted here.
_RESTORES_KEY = "triggers.restores"

State = tuple[int, int]  # size and time of the last change


class TriggerProblem(Exception):
    """The trigger cannot look now. The message is for the user."""


def checked_spec(kind: str, spec: Mapping[str, Any]) -> dict[str, Any]:
    """The settings of a trigger in their one form. Raises ValueError."""
    if kind == "files":
        folder, pattern = spec.get("folder"), str(spec.get("pattern") or "*")
        patterns = [part.strip() for part in re.split(r"[;,]", pattern) if part.strip()]
        if not isinstance(folder, str) or not folder.strip():
            raise ValueError("Choose a folder.")
        if not 1 <= len(patterns) <= 10 or any(len(part) > 100 or re.search(r'[\\/:"<>|\x00-\x1f]', part) for part in patterns):
            raise ValueError("Write the names as *.pdf or report*.docx, at most 10, with a semicolon between them.")
        return {"folder": folder.strip(), "pattern": "; ".join(patterns), "subfolders": spec.get("subfolders") is True,
                "changes": spec.get("changes") is True}
    if kind == "page":
        url, part, minutes = spec.get("url"), spec.get("part"), spec.get("minutes", 60)
        if not isinstance(url, str) or not re.match(r"https?://", url) or len(url) > 2000:
            raise ValueError("The address of the page is missing.")
        if not isinstance(part, str) or not part or len(part) > 300:
            raise ValueError("Choose the part of the page.")
        if not isinstance(minutes, int) or isinstance(minutes, bool) or not PAGE_MINUTES[0] <= minutes <= PAGE_MINUTES[1]:
            raise ValueError(f"Choose from {PAGE_MINUTES[0]} to {PAGE_MINUTES[1]} minutes.")
        return {"url": url, "part": part, "part_title": str(spec.get("part_title") or "")[:200], "minutes": minutes}
    raise ValueError("A trigger watches files or a page.")


def _today() -> str:
    return time.strftime("%Y-%m-%d")


class Triggers:
    """The stored triggers. Works inside the store's transactions."""

    def __init__(self, store: "Store") -> None:
        self.store = store

    def _trigger(self, row: sqlite3.Row) -> Trigger:
        now = time.time()
        return Trigger(id=row["id"], title=row["title"], prompt=row["prompt"], workspace=row["workspace"], kind=row["kind"],
                       spec=json.loads(row["spec"]), buddy_id=row["buddy_id"], group_id=row["group_id"], enabled=bool(row["enabled"]),
                       why=row["why"], problem=row["problem"], last_checked_at=row["last_checked_at"],
                       last_fired_at=row["last_fired_at"], last_task_id=row["last_task_id"], ignore_loops=bool(row["ignore_loops"]),
                       runs_last_hour=sum(at > now - 3600 for at in json.loads(row["fired"])),
                       runs_today=row["day_runs"] if row["day"] == _today() else 0, created_at=row["created_at"])

    @staticmethod
    def _row(con: sqlite3.Connection, id: str) -> sqlite3.Row:
        row = con.execute("SELECT * FROM triggers WHERE id=?", (id,)).fetchone()
        if row is None:
            raise NotFound(f"No trigger {id}.")
        return row

    def get(self, id: str) -> Trigger | None:
        row = self.store._con().execute("SELECT * FROM triggers WHERE id=?", (id,)).fetchone()
        return None if row is None else self._trigger(row)

    def list(self) -> list[Trigger]:
        return [self._trigger(row) for row in self.store._con().execute("SELECT * FROM triggers ORDER BY created_at").fetchall()]

    def _values(self, con: sqlite3.Connection, id: str | None, title: str, prompt: str, workspace: str, kind: str, spec: Mapping[str, Any],
                buddy_id: str | None, group_id: str | None) -> dict[str, Any]:
        prompt = self.store._text(prompt)
        if not prompt.strip():
            raise ValueError("Say what Buddy should do then.")
        if buddy_id is not None and group_id is not None:
            raise ValueError("A trigger is for one Buddy or for one group, not for both.")
        if buddy_id is not None:
            self.store.groups._live_buddy(con, buddy_id)
        if group_id is not None:
            self.store.groups._group_row(con, group_id)
        for most, same in ((MAX_TRIGGERS, ("files", "page")), (MAX_PAGES, ("page",))):
            count = con.execute(f"SELECT COUNT(*) FROM triggers WHERE id IS NOT ? AND kind IN ({','.join('?' * len(same))})",
                                (id, *same)).fetchone()[0]
            if kind in same and count >= most:
                raise ValueError(f"There can be at most {most} {'triggers' if len(same) > 1 else 'triggers for web pages'}.")
        title = " ".join(self.store._text(title or "").split())[:MAX_TITLE] or _title(prompt)
        return {"title": title, "prompt": prompt, "workspace": str(workspace), "kind": kind,
                "spec": json.dumps(checked_spec(kind, spec)), "buddy_id": buddy_id, "group_id": group_id}

    def add(self, audit: Any, by: str, *, title: str, prompt: str, workspace: str | Path, kind: str, spec: Mapping[str, Any],
            buddy_id: str | None = None, group_id: str | None = None, files: Mapping[str, State] = {}, key: str | None = None) -> Trigger:
        """``files`` is what is there now: that does not count as new. Use ``Watcher.add``, which looks for it."""
        with Record.of(audit, self.store).together() as write, self.store._tx() as con:
            id = _new_id() if key is None else f"key-{key}"[:80]
            old = con.execute("SELECT * FROM triggers WHERE id=?", (id,)).fetchone()
            if old is not None:
                return self._trigger(old)
            values = self._values(con, id, title, prompt, str(workspace), kind, spec, buddy_id, group_id)
            con.execute("INSERT INTO triggers(id, title, prompt, workspace, kind, spec, buddy_id, group_id, enabled, known, fired, problems,"
                        " created_at) VALUES (?,?,?,?,?,?,?,?,1,'','[]',0,?)", (id, *values.values(), time.time()))
            self._keep_files(con, id, files)
            return self._changed(con, write, by, id, "created")

    def update(self, audit: Any, by: str, id: str, files: Mapping[str, State] | None = None, expect: Mapping[str, Any] | None = None,
               **changes: Any) -> Trigger:
        """Change title, prompt, workspace, spec, buddy_id, group_id, enabled or ignore_loops. ``files``: what counts as known
        from now on. ``expect`` holds fields as the user saw them: if one is different by now, ``Conflict``."""
        with Record.of(audit, self.store).together() as write, self.store._tx() as con:
            row = self._row(con, id)
            as_seen(self._trigger(row), expect)
            now = {name: row[name] for name in ("title", "prompt", "workspace", "buddy_id", "group_id")} | {"spec": json.loads(row["spec"])}
            unknown = set(changes) - {*now, "enabled", "ignore_loops"}
            if unknown:
                raise ValueError(f"Unknown field: {', '.join(sorted(unknown))}.")
            enabled, ignore = bool(changes.pop("enabled", row["enabled"])), changes.pop("ignore_loops", None)
            values = self._values(con, id, kind=row["kind"], **{**now, **changes})
            elsewhere = (values["spec"], values["workspace"]) != (row["spec"], row["workspace"])
            con.execute(f"UPDATE triggers SET {', '.join(f'{name}=?' for name in values)} WHERE id=?", (*values.values(), id))
            if enabled or row["enabled"] or elsewhere:  # else it stays off, for the reason that it has
                con.execute("UPDATE triggers SET enabled=?, why=?, problem=NULL, problems=0, problem_since=NULL, restless=0 WHERE id=?",
                            (int(enabled), None if enabled else "user", id))
            if enabled and not row["enabled"]:  # the user looked at it, so its hour starts again
                con.execute("UPDATE triggers SET fired='[]', loops=0 WHERE id=?", (id,))
            if ignore is not None or elsewhere:  # true only for this folder
                con.execute("UPDATE triggers SET ignore_loops=? WHERE id=?", (int(bool(ignore)), id))
            if values["spec"] != row["spec"]:
                con.execute("UPDATE triggers SET known='', last_checked_at=NULL WHERE id=?", (id,))
            if files is not None:  # turned on, or it looks somewhere else: what the last run did before means nothing now
                con.execute("UPDATE triggers SET on_since=? WHERE id=?", (time.time(), id))
                con.execute("DELETE FROM trigger_files WHERE trigger_id=?", (id,))
                self._keep_files(con, id, files)
            return self._changed(con, write, by, id, "changed" if enabled or not row["enabled"] else "turned off")

    def delete(self, audit: Any, by: str, id: str) -> None:
        with Record.of(audit, self.store).together() as write, self.store._tx() as con:
            self._changed(con, write, by, id, "deleted")
            con.execute("DELETE FROM trigger_files WHERE trigger_id=?", (id,))
            con.execute("DELETE FROM triggers WHERE id=?", (id,))

    def _changed(self, con: sqlite3.Connection, write: Any, by: str, id: str, action: str) -> Trigger:
        trigger = self._trigger(self._row(con, id))
        self._tell(con, id, action)
        write("trigger", None, action=action, by=by, trigger_id=id, title=trigger.title, watches=trigger.kind, spec=trigger.spec,
              buddy_id=trigger.buddy_id, group_id=trigger.group_id, enabled=trigger.enabled)
        return trigger

    def _tell(self, con: sqlite3.Connection, id: str, action: str, **facts: Any) -> None:
        self.store._event(con, None, "trigger", {"trigger_id": id, "action": action, **facts})

    # ------------------------------------------------------------ what was seen

    @staticmethod
    def _keep_files(con: sqlite3.Connection, id: str, files: Mapping[str, State]) -> None:
        con.executemany("INSERT INTO trigger_files(trigger_id, path, size, changed) VALUES (?,?,?,?) ON CONFLICT(trigger_id, path)"
                        " DO UPDATE SET size=excluded.size, changed=excluded.changed",
                        [(id, path, size, changed) for path, (size, changed) in files.items()])

    def files(self, id: str) -> dict[str, State]:
        return {row["path"]: (row["size"], row["changed"]) for row in self.store._con().execute(
            "SELECT * FROM trigger_files WHERE trigger_id=?", (id,))}

    # What a look found counts only if the user has not changed meanwhile what the trigger looks at.

    def _as_seen(self, con: sqlite3.Connection, seen: Trigger) -> sqlite3.Row | None:
        row = self._row(con, seen.id)
        return row if (row["spec"], row["workspace"]) == (json.dumps(seen.spec), seen.workspace) else None

    def remember(self, seen: Trigger, files: Mapping[str, State] = {}, gone: Iterable[str] = ()) -> None:
        """Take note of files without starting anything."""
        gone = list(gone)
        if not files and not gone:
            return
        with self.store._tx() as con:
            if self._as_seen(con, seen) is not None:
                self._keep_files(con, seen.id, files)
                con.executemany("DELETE FROM trigger_files WHERE trigger_id=? AND path=?", [(seen.id, path) for path in gone])

    def looked(self, seen: Trigger, known: str | None = None, restless: bool = False) -> bool:
        """A look without a result worth a run, and without a problem. ``restless``: it differs at every reading, so nobody can
        say whether it changed. Returns whether the trigger is off now for that reason."""
        with self.store._tx() as con:
            row = self._as_seen(con, seen)
            if row is None:
                return False
            if not row["enabled"]:  # by hand; why it is off stays
                con.execute("UPDATE triggers SET last_checked_at=?, known=COALESCE(?, known) WHERE id=?", (time.time(), known, seen.id))
                return False
            count = row["restless"] + 1 if restless else 0
            off = count >= RESTLESS
            con.execute("UPDATE triggers SET last_checked_at=?, problems=0, problem_since=NULL, problem=?, why=?, enabled=?, restless=?,"
                        " known=COALESCE(?, known) WHERE id=?",
                        (time.time(), "This part of the page never stands still, so nobody can say when it changes. Choose another part."
                         if off else None, "restless" if off else None, int(not off), count, known, seen.id))
            if off or row["problem"] is not None:
                self._tell(con, seen.id, "turned off" if off else "changed", why="restless" if off else None)
            return off

    def failed(self, seen: Trigger, problem: str) -> bool:
        """A look that failed. One changes nothing. A page is off after ``PAGE_PROBLEMS`` in a row; returns whether it is now.

        A folder that cannot be read for ``AWAY_SECONDS`` is "away". The trigger stays on, and goes on when it is back.
        """
        now = time.time()
        with self.store._tx() as con:
            row = self._as_seen(con, seen)
            if row is None or not row["enabled"]:
                return False
            count, problem, since = row["problems"] + 1, self.store._text(problem)[:1000], row["problem_since"] or now
            off = row["kind"] == "page" and count >= PAGE_PROBLEMS
            why = "problem" if off else "away" if row["kind"] == "files" and now - since >= AWAY_SECONDS else None
            con.execute("UPDATE triggers SET last_checked_at=?, problems=?, problem_since=?, problem=?, why=?, enabled=? WHERE id=?",
                        (now, count, since, problem, why, int(not off), seen.id))
            if (problem, why) != (row["problem"], row["why"]):
                self._tell(con, seen.id, "turned off" if off else "problem", why=why, problem=problem)
            return off

    # ---------------------------------------------------------------------- runs

    def busy(self, id: str) -> bool:
        """Whether the work of the last event goes on, or the group that would get the next one does not take it now."""
        con = self.store._con()
        row = self._row(con, id)
        if row["group_id"] is not None:
            group = con.execute("SELECT state FROM buddy_groups WHERE id=?", (row["group_id"],)).fetchone()
            return group is None or group["state"] != "active" or con.execute(
                "SELECT 1 FROM group_turns WHERE group_id=? AND state<>'done'", (row["group_id"],)).fetchone() is not None
        return any(con.execute(f"SELECT 1 FROM tasks WHERE id=? AND status {_UNFINISHED}", (task,)).fetchone()
                   for task in self._family(con, row))

    def _family(self, con: sqlite3.Connection, row: sqlite3.Row) -> list[str]:
        """The tasks of the last run."""
        if row["group_id"] is not None:
            return [item["id"] for item in con.execute("SELECT id FROM tasks WHERE group_id=?", (row["group_id"],))]
        return [row["last_task_id"], *self.store.descendants(row["last_task_id"])] if row["last_task_id"] else []

    def own_work(self, id: str, files: Mapping[str, State]) -> set[str]:
        """Which of these files stand there exactly as a tool of the last run left them. Only the file tools report that."""
        left: dict[str, set[str]] = {}
        for item in self._reported(id):
            state = item["state"] or ""
            inside = json.loads(state) if state.startswith("{") else {"": state}  # a folder: each file in it
            for name, one in inside.items():
                left.setdefault((f"{item['path']}\\{name}" if name else item["path"]).casefold(), set()).add(one)
        return {path for path in files if path.casefold() in left and file_state(path) in left[path.casefold()]}

    def taken_away(self, id: str) -> set[str]:
        """The paths, folded, that the last run moved or deleted. A file that is there now is another one, even if no look came
        in between."""
        last = {item["path"].casefold(): item["change"] for item in self._reported(id)}
        return {path for path, change in last.items() if change == "deleted"}

    def _reported(self, id: str) -> list[sqlite3.Row]:
        con = self.store._con()
        row = self._row(con, id)
        family, since = self._family(con, row), max(row["last_fired_at"] or 0.0, row["on_since"])
        return con.execute(f"SELECT path, change, state FROM call_files WHERE task_id IN ({','.join('?' * len(family))}) AND created_at>=?"
                           " ORDER BY n", (*family, since)).fetchall() if family else []

    def self_started(self, id: str, came: Iterable[tuple[float, float]]) -> bool:
        """Whether files that came between these times, two looks, may all be the work of the last run: it did something that it did not report,
        such as a command, and they came during that run or shortly after it."""
        con = self.store._con()
        row = self._row(con, id)
        family, times = self._family(con, row), list(came)
        if not family or not times or row["last_fired_at"] is None:
            return False
        marks = ",".join("?" * len(family))
        if con.execute(f"SELECT 1 FROM calls c WHERE task_id IN ({marks}) AND started_at>=? AND COALESCE(risk, '')<>'read'"
                       f" AND tool NOT IN {_NO_FILES} AND (NOT EXISTS (SELECT 1 FROM call_files f WHERE f.call_id=c.id)"
                       " OR EXISTS (SELECT 1 FROM call_files f WHERE f.call_id=c.id AND f.folder=1))", (*family, row["last_fired_at"])).fetchone() is None:
            return False
        end = con.execute(f"SELECT MAX(updated_at) FROM tasks WHERE id IN ({marks})", family).fetchone()[0]
        return all(row["last_fired_at"] <= seen and before <= end + AFTER_RUN for before, seen in times)

    def settle(self) -> None:
        """At the start: an older Buddy, which knows no triggers, may have deleted who does the work, or brought back an older
        copy of the database. Then the triggers are off, as after every restore."""
        with self.store._tx() as con:
            for field, table, problem in (("group_id", "buddy_groups", "Its group was deleted."),
                                          ("buddy_id", "buddies WHERE deleted=0", "Its Buddy was deleted.")):
                for row in con.execute(f"SELECT DISTINCT {field} AS id FROM triggers WHERE enabled=1 AND {field} IS NOT NULL"
                                       f" AND {field} NOT IN (SELECT id FROM {table})").fetchall():
                    self.store.groups._end_triggers(con, field, row["id"], problem)
            if self.count_restores(con):
                self.distrust(con)
                self.store.stop_learning(con)

    @staticmethod
    def count_restores(con: sqlite3.Connection) -> bool:
        """Take note of the last restore. Returns whether it is a new one, which an older Buddy has seen to."""
        found = con.execute("SELECT value FROM settings WHERE key=?", (_RESTORES_KEY,)).fetchone()
        last = con.execute("SELECT MAX(seq) FROM events WHERE kind='rule' AND payload LIKE '%\"action\": \"set aside\"%'").fetchone()[0] or 0
        new = last > (json.loads(found["value"]) if found else 0)
        if new:
            con.execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?,?)", (_RESTORES_KEY, json.dumps(last)))
        return new

    def fire(self, id: str, event: str, *, files: Mapping[str, State] = {}, known: str | None = None, by_hand: bool = False,
             seen: Trigger | None = None, itself: bool = False) -> str | None:
        """Start the work for an event, and remember what it was about, together.

        Returns the id of the task or of the group's message. None when it does not start now: Buddy is paused, the trigger
        is off, the user changed what ``seen`` looked at, or its last work goes on. After too many runs, or when its runs seem
        to start each other (``itself``), it is turned off instead. What waits then does not count once the user turns it on.
        """
        self.store.mark_for(id)  # makes the secret if there is none yet, which must not happen inside the transaction
        with self.store._tx() as con:
            row, now = self._row(con, id), time.time()
            if not (row["enabled"] or by_hand) or self.busy(id) or seen is not None and self._as_seen(con, seen) is None or con.execute(
                    "SELECT 1 FROM settings WHERE key=? AND value='true'", (PAUSED_KEY,)).fetchone():
                return None
            fired = [at for at in json.loads(row["fired"]) if now - 3600 < at <= now]
            if len(fired) >= RUNS_AN_HOUR and not by_hand:
                con.execute("UPDATE triggers SET enabled=0, why='often' WHERE id=?", (id,))
                self._tell(con, id, "turned off", why="often")
                return None
            if itself and row["loops"] >= SELF_STARTS and not by_hand and not row["ignore_loops"]:
                con.execute("UPDATE triggers SET enabled=0, why='loop', problem='This task seems to start itself.' WHERE id=?", (id,))
                self._tell(con, id, "turned off", why="loop")
                return None
            if row["group_id"] is not None:
                message = self.store.groups.from_schedule(con, row["group_id"], row["title"], row["prompt"], event)
                if message is None:
                    return None
                task_id, started = None, message.id
            else:
                task = self.store._insert_task(con, row["prompt"], row["workspace"], row["title"], "trigger", None, None, None, 0,
                                               buddy_id=row["buddy_id"])
                self.store._add_event_message(con, task.id, event)
                task_id = started = task.id
            self._keep_files(con, id, files)
            con.execute("UPDATE triggers SET day_runs=CASE WHEN day=? THEN day_runs+1 ELSE 1 END, day=? WHERE id=?", (_today(), _today(), id))
            con.execute("UPDATE triggers SET fired=?, last_fired_at=?, last_checked_at=?, last_task_id=?, problems=0,"
                        " problem=CASE WHEN enabled=1 THEN NULL ELSE problem END, problem_since=NULL, why=CASE WHEN enabled=1 THEN NULL ELSE why END, restless=0, loops=?, known=COALESCE(?, known) WHERE id=?",
                        (json.dumps([*fired, now]), now, now, task_id, row["loops"] + 1 if itself and not by_hand else 0, known, id))
            self._tell(con, id, "fired", task_id=task_id, group_id=row["group_id"])
            return started

    def distrust(self, con: sqlite3.Connection) -> None:
        """An older copy of the database came back. The user may have turned them off since."""
        for row in con.execute("SELECT id FROM triggers WHERE enabled=1").fetchall():
            con.execute("UPDATE triggers SET enabled=0, why='restored' WHERE id=?", (row["id"],))
            self._tell(con, row["id"], "turned off", why="restored")


# --- looking -----------------------------------------------------------------


def scan(guard: PathGuard, folder: str, patterns: str, subfolders: bool) -> dict[str, State]:
    """The files that fit, by full path. Links are not followed, and places that are off limits are not looked into.

    Raises TriggerProblem when the folder cannot be read as a whole: a part of it would look like deleted files.
    """
    try:
        root = guard.resolve(folder)
    except PathError as error:
        raise TriggerProblem(str(error)) from None
    wanted = [part.strip().casefold() for part in patterns.split(";")]
    found, todo, seen, end = {}, [root], 0, time.monotonic() + SCAN_SECONDS
    while todo:
        place = todo.pop()
        try:
            with os.scandir(long_form(place)) as entries:
                for entry in entries:
                    seen += 1
                    if seen > MAX_FILES:
                        raise TriggerProblem(f"{folder} holds more than {MAX_FILES:,} files and folders. That is too much to look at all the time.")
                    if time.monotonic() > end:
                        raise TriggerProblem(f"Looking through {folder} took longer than {SCAN_SECONDS:.0f} seconds.")
                    info, path = entry.stat(follow_symlinks=False), place / entry.name
                    if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        if subfolders and guard.permits(path):
                            todo.append(path)
                        continue
                    name = entry.name.casefold()
                    if not any(fnmatchcase(name, part) for part in wanted):
                        continue
                    if any(fnmatchcase(name, part) for part in _PARTS_OF_A_COPY) and not any(part in wanted for part in _PARTS_OF_A_COPY):
                        continue
                    if guard.permits(path):
                        found[str(path)] = (info.st_size, info.st_mtime_ns)
        except FileNotFoundError:
            if place != root:
                continue  # deleted a moment ago; so are its files
            raise TriggerProblem(f"The folder {folder} does not exist now.") from None
        except OSError as error:
            raise TriggerProblem(f"{place} cannot be read now: {error.strerror or type(error).__name__}.") from None
    return found


class Watcher:
    """Looks at what the triggers watch. The runner owns the threads and the clock."""

    def __init__(self, config: "Config", store: "Store", audit: Any, services: dict[str, Any]) -> None:
        self.config, self.store, self.services = config, store, services
        self.audit = Record.of(audit, store)
        # The files that wait: how they look, since when they look like that (on the steady clock), and when they came.
        self._still: dict[str, dict[str, tuple[State, float, tuple[float, float]]]] = {}
        self._looked: dict[str, float] = {}  # when the last look at a folder was
        self._rests: dict[str, float] = {}  # until when a large folder is left alone
        self.paused: Callable[[], bool] = lambda: False  # set by the runner
        self._begun: dict[str, float] = {}  # since when changes of a trigger wait
        self._lock = threading.Lock()

    def _guard(self, workspace: str) -> PathGuard:
        return PathGuard(self.config, Path(workspace))

    def _present(self, workspace: str, spec: Mapping[str, Any]) -> dict[str, State]:
        return scan(self._guard(workspace), spec["folder"], spec["pattern"], spec["subfolders"])

    # The user's changes. What is in the folder at that moment does not count as new.

    def add(self, by: str, *, workspace: str | Path, kind: str, spec: Mapping[str, Any], **options: Any) -> Trigger:
        """Raises ValueError with words for the user, also when the folder is not allowed or cannot be read."""
        spec = checked_spec(kind, spec)
        try:
            files = self._present(str(workspace), spec) if kind == "files" else {}
        except TriggerProblem as problem:
            raise ValueError(str(problem)) from None
        return self.store.triggers.add(self.audit, by, workspace=workspace, kind=kind, spec=spec, files=files, **options)

    def update(self, by: str, id: str, **changes: Any) -> Trigger:
        """Turning it on again, or another folder, starts from what is there now. But after Buddy itself turned it off for its
        many runs, the files that waited start one run together."""
        old = self.store.triggers.get(id)
        if old is None:
            raise NotFound(f"No trigger {id}.")
        files = None
        spec = checked_spec(old.kind, changes.get("spec", old.spec))
        elsewhere = spec != old.spec or str(changes.get("workspace", old.workspace)) != old.workspace
        if old.kind == "files" and changes.get("enabled", old.enabled) and (elsewhere or not old.enabled and old.why not in _WAITS):
            try:
                files = self._present(str(changes.get("workspace", old.workspace)), spec)
            except TriggerProblem as problem:
                raise ValueError(str(problem)) from None
        with self._lock:
            self._still.pop(id, None)
            self._begun.pop(id, None)
        return self.store.triggers.update(self.audit, by, id, files, **{**changes, **({"spec": spec} if "spec" in changes else {})})

    def waiting(self, id: str) -> int:
        """How many files will start a run when the user turns it on again. Raises Conflict when the folder cannot be read now."""
        trigger = self.store.triggers.get(id)
        if trigger is None:
            raise NotFound(f"No trigger {id}.")
        if trigger.kind != "files" or trigger.why not in _WAITS:
            return 0
        known = self.store.triggers.files(id)
        try:
            now = self._present(trigger.workspace, trigger.spec)
        except TriggerProblem as problem:
            raise Conflict(str(problem)) from None
        fresh = {path: state for path, state in now.items() if (known.get(path) != state if trigger.spec["changes"] else path not in known)}
        return len(fresh.keys() - self.store.triggers.own_work(id, fresh))

    # Files

    def look_at_files(self) -> int:
        """One look at every folder. Returns how many runs it started."""
        started = 0
        for trigger in self.store.triggers.list():
            if self.paused():
                break
            begun = time.monotonic()
            rests = begun < self._rests.get(trigger.id, 0.0) or (
                trigger.why == "away" and 0 <= time.time() - (trigger.last_checked_at or 0.0) < AWAY_POLL)
            if trigger.kind == "files" and trigger.enabled and not rests:
                try:
                    started += self._files(trigger)
                except TriggerProblem as problem:  # a drive may be away, or the PC be busy
                    self.store.triggers.failed(trigger, str(problem))
                except NotFound:
                    pass  # deleted a moment ago
                self._rests[trigger.id] = begun + LOOK_SHARE * (time.monotonic() - begun)
        return started

    def _files(self, trigger: Trigger, by_hand: bool = False) -> bool:
        triggers, now = self.store.triggers, self._present(trigger.workspace, trigger.spec)
        known, steady, moved = triggers.files(trigger.id), time.monotonic(), triggers.taken_away(trigger.id)
        gone = {path for path in known if path not in now or path.casefold() in moved}
        known = {path: state for path, state in known.items() if path not in gone}
        triggers.remember(trigger, gone=gone)
        changed = {path: state for path, state in now.items() if known.get(path) != state}
        if not trigger.spec["changes"]:  # only new ones count; the others are just noted
            quiet = {path: state for path, state in changed.items() if path in known}
            triggers.remember(trigger, quiet)
            changed = {path: state for path, state in changed.items() if path not in quiet}
        with self._lock:
            before, at = self._still.get(trigger.id, {}), time.time()
            came = min(self._looked.get(trigger.id, at), at), at
            self._looked[trigger.id] = at
            still = {}
            for path, state in changed.items():
                old = before.get(path)
                still[path] = old if old is not None and old[0] == state else (state, steady, old[2] if old is not None else came)
            self._still[trigger.id] = still
            begun = self._begun.setdefault(trigger.id, steady) if changed else self._begun.pop(trigger.id, steady)
        ready = {path: state for path, (state, since, _) in still.items() if by_hand or steady - since >= STILL_SECONDS}
        if trigger.problem or trigger.last_checked_at is None:
            triggers.looked(trigger)
        waits = not ready or len(ready) < len(changed) and steady - begun < BATCH_SECONDS  # for the rest of a copy
        if waits and not by_hand or triggers.busy(trigger.id):
            return False
        own = triggers.own_work(trigger.id, changed)  # also what has not rested yet: it stands there exactly as the run left it
        triggers.remember(trigger, {path: changed[path] for path in own})
        ready = {path: state for path, state in ready.items() if path not in own}
        if not ready and not by_hand or self.paused():
            return False
        itself = triggers.self_started(trigger.id, (still[path][2] for path in ready))
        started = triggers.fire(trigger.id, self._file_event(ready, known), files=ready, by_hand=by_hand, seen=trigger, itself=itself)
        if started is not None:
            with self._lock:
                self._begun.pop(trigger.id, None)
        self._after(trigger, started, files=len(ready))
        return started is not None

    @staticmethod
    def _file_event(files: Mapping[str, State], known: Mapping[str, State]) -> str:
        if not files:
            return "The user started this by hand. No file is new."
        lines = [f"- {'changed' if path in known else 'new'}: {path} ({size:,} bytes)"
                 for path, (size, _) in sorted(files.items())]
        more = [f"- and {len(lines) - SHOWN_FILES:,} more"] if len(lines) > SHOWN_FILES else []
        return "\n".join([f"{len(lines)} file{'' if len(lines) == 1 else 's'}:", *lines[:SHOWN_FILES], *more])

    # Pages

    def look_at_pages(self, cancel: threading.Event) -> int:
        """Read the pages whose time has come, one after the other. Returns how many runs it started."""
        started = 0
        for trigger in self.store.triggers.list():
            if cancel.is_set():
                break
            due = trigger.last_checked_at is None or not 0 <= time.time() - trigger.last_checked_at < trigger.spec.get("minutes", 0) * 60
            if trigger.kind == "page" and trigger.enabled and due and not self.store.triggers.busy(trigger.id):
                started += self._page(trigger, cancel)
        return started

    def _page(self, trigger: Trigger, cancel: threading.Event, by_hand: bool = False) -> bool:
        triggers, browser = self.store.triggers, self.services.get("browser")
        with contextlib.suppress(NotFound):  # deleted a moment ago
            try:
                if browser is None or not hasattr(browser, "read_page_part"):
                    raise RuntimeError("The browser is turned off in the settings.")
                known = triggers._row(self.store._con(), trigger.id)["known"]
                seen = browser.read_page_part(trigger.spec["url"], trigger.spec["part"], known, cancel)
                text, fingerprint, changed = str(seen["text"]), str(seen["fingerprint"]), seen["changed"] is True
            except NotFound:
                raise
            except Exception as error:
                if cancel.is_set():
                    return False
                if triggers.failed(trigger, str(error) or type(error).__name__):
                    self._note("turned off", trigger, why=str(error))
                return False
            if cancel.is_set() or self.paused():  # "Stop everything" came while the page was read
                return False
            if not (changed or by_hand):
                if triggers.looked(trigger, fingerprint if not known else None, seen.get("restless") is True):
                    self._note("turned off", trigger, why="restless")
                return False
            short = text if len(text) <= SHOWN_CHARS else f"{text[:SHOWN_CHARS]}\n[... {len(text) - SHOWN_CHARS:,} more characters]"
            event = (f"The page {trigger.spec['url']}\nPart: {trigger.spec['part_title'] or trigger.spec['part']}\n"
                     f"{'It changed. ' if changed else ''}Its text now:\n{short}")
            started = triggers.fire(trigger.id, event, known=fingerprint, by_hand=by_hand, seen=trigger)
            self._after(trigger, started)
            return started is not None
        return False

    def run_now(self, id: str, cancel: threading.Event) -> bool:
        """The user wants a run without waiting. False when the last one still works."""
        trigger = self.store.triggers.get(id)
        if trigger is None:
            raise NotFound(f"No trigger {id}.")
        try:
            return self._files(trigger, True) if trigger.kind == "files" else self._page(trigger, cancel, True)
        except TriggerProblem as problem:
            raise Conflict(str(problem)) from None

    def _after(self, trigger: Trigger, started: str | None, **facts: Any) -> None:
        now = self.store.triggers.get(trigger.id)
        if started is not None:
            self._note("fired", trigger, started=started, **facts)
        elif now is not None and not now.enabled and trigger.enabled:
            self._note("turned off", trigger, why=now.problem or f"more than {RUNS_AN_HOUR} runs in an hour")

    def _note(self, action: str, trigger: Trigger, **facts: Any) -> None:
        self.audit.note("trigger", None, action=action, trigger_id=trigger.id, title=trigger.title, **facts)
