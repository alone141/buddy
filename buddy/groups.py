"""Buddies and their groups: who speaks, whose turn it is, and when it stops.

Each Buddy has one lasting task in a group. A turn is one message into that task, so it is read exactly once, gets
fresh limits, and survives a crash like every message of the user (see ``Store.add_user_message``). The words of the
group are stored here, once. The task only holds "messages 14 to 19".

What starts a turn is decided here, never by reading text: the user's message for the Buddies it names (or the lead),
a request that a Buddy made with ``say_to_group``, or the answers to its own requests. Each step below, with its
counting and the turns that follow from it, is one transaction.

Two things are limited for each message of the user: what Buddies say, and the tokens of all their turns. A turn starts
only if there is room for its last word, so nobody works for a reply that may not be sent.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from collections.abc import Callable, Iterable, Mapping
from typing import TYPE_CHECKING, Any

from .record import Record
from .store import MAX_TITLE, Conflict, NotFound, _new_id
from .types import CAPABILITIES, Buddy, Group, GroupMessage, TaskStatus

if TYPE_CHECKING:
    from .store import Store

NAME = re.compile(r"[A-Za-zÇĞİÖŞÜçğıöşü0-9 _-]{1,30}")
COLOUR = re.compile(r"#[0-9a-f]{6}|[a-z]{1,20}")
# Compared letter by letter without marks, and with the digits that look like letters.
_RESERVED = re.compile(r"(the )?(users?|you|buddy|messages?|system|program|kullanici\w*|sen)\b|(everyone|everybody|all|nobody|herkes)$")
MAX_JOB = 8000
MAX_MEMBERS = 6
MESSAGE_LIMIT, TOKEN_LIMIT = 20, 500_000
MAX_TEXT = 50_000
JOINING_SEES = 10  # a Buddy that joins later gets this many earlier messages
USERS_WORDS = ("user", "schedule")
_ENDED = "('done','failed','cancelled')"


def name_key(name: str) -> str:
    """Two names with the same key would look alike. The four kinds of i count as one letter."""
    return re.sub(r"[ _-]+", " ", name.translate(str.maketrans("İIı", "iii"))).strip().casefold()


def _letters(name: str) -> str:
    return name_key(name).translate(str.maketrans("çğöşü013457", "cgosuoieast"))


def _looks(name: str) -> str:
    """The same for names that a reader could take for each other: AI and Al, O and 0, Işık and isik."""
    return _letters(name).replace("l", "i")


class Groups:
    """One for each store, as ``store.groups``. Works inside the store's transactions."""

    def __init__(self, store: "Store") -> None:
        self.store = store
        self.on_cancel: Callable[[list[str]], None] | None = None  # set by the runner

    # ----------------------------------------------------------------- Buddies

    @staticmethod
    def _buddy(row: sqlite3.Row) -> Buddy:
        return Buddy(id=row["id"], name=row["name"], colour=row["colour"], job=row["job"], skills=json.loads(row["skills"]),
                     can=json.loads(row["can"]), created_at=row["created_at"], updated_at=row["updated_at"],
                     deleted=bool(row["deleted"]), version=row["version"])

    def get_buddy(self, id: str) -> Buddy | None:
        """Also a deleted one, so that its old work still has a name."""
        row = self.store._con().execute("SELECT * FROM buddies WHERE id=?", (id,)).fetchone()
        return None if row is None else self._buddy(row)

    def list_buddies(self) -> list[Buddy]:
        rows = self.store._con().execute("SELECT * FROM buddies WHERE deleted=0").fetchall()
        return sorted((self._buddy(row) for row in rows), key=lambda buddy: name_key(buddy.name))

    def _checked(self, name: str, colour: str, job: str, skills: Iterable[str], can: Iterable[str]) -> dict[str, Any]:
        name, job = " ".join(str(name).split()), self.store._text(str(job).replace("\r\n", "\n")).strip()
        if not NAME.fullmatch(name) or not re.search(r"\w", name.replace("_", "")):
            raise ValueError("A name has 1 to 30 letters, digits, spaces, _ or -.")
        if _RESERVED.match(_letters(name)):
            raise ValueError(f"{name} cannot be the name of a Buddy, because it could be taken for you or for Buddy itself.")
        if not COLOUR.fullmatch(colour):
            raise ValueError("This is not a colour.")
        if len(job) > MAX_JOB:
            raise ValueError(f"The job can have at most {MAX_JOB:,} characters. This has {len(job):,}.")
        skills, can = list(dict.fromkeys(skills)), set(can)
        if len(skills) > 20 or not all(isinstance(item, str) and re.fullmatch(r"[\w.-]{1,100}", item) for item in skills):
            raise ValueError("These are not names of skills.")
        if not can <= set(CAPABILITIES):
            raise ValueError(f"A Buddy can only have these: {', '.join(CAPABILITIES)}.")
        return {"name": name, "name_key": _looks(name), "colour": colour, "job": job, "skills": json.dumps(skills),
                "can": json.dumps([item for item in CAPABILITIES if item in can])}

    def create_buddy(self, audit: Any, by: str, *, name: str, job: str = "", colour: str = "blue", skills: Iterable[str] = (),
                     can: Iterable[str] = CAPABILITIES, key: str | None = None) -> Buddy:
        """For the user, and for a card that the user approved. ``key`` makes a repeat harmless."""
        values = self._checked(name, colour, job, skills, can)
        id = _new_id() if key is None else hashlib.sha256(f"buddy {key}".encode()).hexdigest()[:16]
        with Record.of(audit, self.store).together() as write, self.store._tx() as con:
            old = con.execute("SELECT * FROM buddies WHERE id=?", (id,)).fetchone()
            if old is not None:
                return self._buddy(old)
            self._name_is_free(con, values["name_key"], id)
            now = time.time()
            con.execute("INSERT INTO buddies(id, name, name_key, colour, job, skills, can, created_at, updated_at, deleted)"
                        " VALUES (?,?,?,?,?,?,?,?,?,0)", (id, *values.values(), now, now))
            return self._buddy_changed(con, write, by, id, "created")

    def update_buddy(self, audit: Any, by: str, id: str, *, expect: int | None = None, **changes: Any) -> Buddy:
        """Change name, job, colour, skills or ``can``. It counts from the next step of its tasks on.

        ``expect`` is the ``version`` that the user saw.
        """
        with Record.of(audit, self.store).together() as write, self.store._tx() as con:
            old = self._live_buddy(con, id)
            self._expect(old, expect)
            now = {"name": old.name, "colour": old.colour, "job": old.job, "skills": old.skills, "can": old.can}
            if set(changes) - set(now):
                raise ValueError(f"Unknown field: {', '.join(sorted(set(changes) - set(now)))}.")
            values = self._checked(**{**now, **changes})
            self._name_is_free(con, values["name_key"], id)
            con.execute(f"UPDATE buddies SET {', '.join(f'{field}=?' for field in values)}, updated_at=?, version=version+1"
                        " WHERE id=?", (*values.values(), time.time(), id))
            return self._buddy_changed(con, write, by, id, "changed")

    def delete_buddy(self, audit: Any, by: str, id: str, expect: int | None = None) -> None:
        """Finished tasks and messages keep its name. It leaves its groups, where its turn ends, and its schedules are turned off."""
        ended: list[str] = []
        with Record.of(audit, self.store).together() as write, self.store._tx() as con:
            self._expect(self._live_buddy(con, id), expect)
            if con.execute(f"SELECT 1 FROM tasks WHERE buddy_id=? AND group_id IS NULL AND status NOT IN {_ENDED}", (id,)).fetchone():
                raise Conflict("This Buddy still works on a task. Stop that first.")
            for row in con.execute("SELECT group_id FROM group_members WHERE buddy_id=?", (id,)).fetchall():
                ended += self._remove_member(con, row["group_id"], id)
                con.execute("UPDATE buddy_groups SET version=version+1 WHERE id=?", (row["group_id"],))
            self._end_triggers(con, "buddy_id", id, "Its Buddy was deleted.")
            for row in con.execute("SELECT schedule_id FROM schedule_buddies WHERE buddy_id=?", (id,)).fetchall():
                con.execute("UPDATE schedules SET enabled=0, next_run_at=NULL WHERE id=?", (row["schedule_id"],))
                self.store._event(con, None, "schedule", {"schedule_id": row["schedule_id"], "action": "changed"})
            con.execute("UPDATE buddies SET deleted=1, updated_at=? WHERE id=?", (time.time(), id))
            self._buddy_changed(con, write, by, id, "deleted")
        self._cancelled(ended)

    def _buddy_changed(self, con: sqlite3.Connection, write: Callable[..., None], by: str, id: str, action: str) -> Buddy:
        buddy = self._buddy(con.execute("SELECT * FROM buddies WHERE id=?", (id,)).fetchone())
        self.store._event(con, None, "buddy", {"buddy_id": id, "action": action})
        # Inside the transaction: what the log cannot hold does not happen.
        write("buddy", None, action=action, by=by, buddy_id=id, name=buddy.name, can=buddy.can,
              job_characters=len(buddy.job), job_sha256=hashlib.sha256(buddy.job.encode()).hexdigest())
        return buddy

    def _live_buddy(self, con: sqlite3.Connection, id: str) -> Buddy:
        row = con.execute("SELECT * FROM buddies WHERE id=? AND deleted=0", (id,)).fetchone()
        if row is None:
            raise NotFound(f"No Buddy {id}.")
        return self._buddy(row)

    @staticmethod
    def _name_is_free(con: sqlite3.Connection, key: str, id: str) -> None:
        if con.execute("SELECT 1 FROM buddies WHERE name_key=? AND deleted=0 AND id<>?", (key, id)).fetchone():
            raise Conflict("Another Buddy has this name, or one that looks the same.")

    def of_task(self, task_id: str) -> Buddy | None:
        """The Buddy that works on a task. None for an ordinary task."""
        row = self.store._con().execute("SELECT b.* FROM tasks t JOIN buddies b ON b.id=t.buddy_id WHERE t.id=?",
                                        (task_id,)).fetchone()
        return None if row is None else self._buddy(row)

    def can(self, task_id: str) -> frozenset[str] | None:
        """What the task's Buddy may use. None: no Buddy, so nothing is taken away. A deleted Buddy may use nothing."""
        row = self.store._con().execute("SELECT buddy_id FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None or row["buddy_id"] is None:
            return None
        buddy = self.get_buddy(row["buddy_id"])
        return frozenset() if buddy is None or buddy.deleted else frozenset(buddy.can)

    # ------------------------------------------------------------------ groups

    def _group(self, con: sqlite3.Connection, row: sqlite3.Row) -> Group:
        members = [item["buddy_id"] for item in con.execute(
            "SELECT buddy_id FROM group_members WHERE group_id=? ORDER BY place", (row["id"],))]
        return Group(id=row["id"], title=row["title"], folder=row["folder"], lead=row["lead"], members=members,
                     state=row["state"], why=row["why"], handover=bool(row["handover"]), message_limit=row["message_limit"],
                     token_limit=row["token_limit"], used=row["used"], created_at=row["created_at"], updated_at=row["updated_at"],
                     version=row["version"])

    @staticmethod
    def _expect(found: Buddy | Group, expect: int | None) -> None:
        """An old form must not undo what was changed since, such as a right that was taken away."""
        if expect is not None and found.version != expect:
            raise Conflict("It was changed meanwhile. Look at it again.")

    def _group_row(self, con: sqlite3.Connection, id: str) -> sqlite3.Row:
        row = con.execute("SELECT * FROM buddy_groups WHERE id=?", (id,)).fetchone()
        if row is None:
            raise NotFound(f"No group {id}.")
        return row

    def get(self, id: str) -> Group | None:
        con = self.store._con()
        row = con.execute("SELECT * FROM buddy_groups WHERE id=?", (id,)).fetchone()
        return None if row is None else self._group(con, row)

    def list(self) -> list[Group]:
        """The one with the newest message first."""
        con = self.store._con()
        return [self._group(con, row) for row in con.execute("SELECT * FROM buddy_groups ORDER BY updated_at DESC").fetchall()]

    def _settings(self, con: sqlite3.Connection, title: str, folder: str, members: Iterable[str], lead: str,
                  handover: bool, message_limit: int, token_limit: int) -> tuple[dict[str, Any], list[str]]:
        title, members = " ".join(self.store._text(title).split())[:MAX_TITLE], list(dict.fromkeys(members))
        if not title:
            raise ValueError("A group needs a name.")
        if not str(folder).strip():
            raise ValueError("A group needs a folder.")
        for id in members:
            self._live_buddy(con, id)
        if not 2 <= len(members) <= MAX_MEMBERS:
            raise ValueError(f"A group has 2 to {MAX_MEMBERS} Buddies.")
        if lead not in members:
            raise ValueError("The lead is one of the group's Buddies.")
        for value, most in ((message_limit, 100), (token_limit, 100_000_000)):
            if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= most:
                raise ValueError(f"The limit is a number from 1 to {most:,}.")
        return {"title": title, "folder": str(folder), "lead": lead, "handover": int(bool(handover)),
                "message_limit": message_limit, "token_limit": token_limit}, members

    def create(self, audit: Any, by: str, *, title: str, folder: str, members: Iterable[str], lead: str, handover: bool = True,
               message_limit: int = MESSAGE_LIMIT, token_limit: int = TOKEN_LIMIT, key: str | None = None) -> Group:
        """Add a group. ``key`` makes a repeat harmless. The caller checks that ``folder`` is an allowed one; the loop checks it again at each turn."""
        with Record.of(audit, self.store).together() as write, self.store._tx() as con:
            id = _new_id() if key is None else hashlib.sha256(f"group {key}".encode()).hexdigest()[:16]
            old = con.execute("SELECT * FROM buddy_groups WHERE id=?", (id,)).fetchone()
            if old is not None:
                return self._group(con, old)
            values, members = self._settings(con, title, folder, members, lead, handover, message_limit, token_limit)
            now = time.time()
            con.execute("INSERT INTO buddy_groups(id, title, folder, lead, handover, message_limit, token_limit, state, used,"
                        " tokens_base, created_at, updated_at) VALUES (?,?,?,?,?,?,?,'active',0,0,?,?)", (id, *values.values(), now, now))
            for place, buddy in enumerate(members):
                con.execute("INSERT INTO group_members(group_id, buddy_id, seen_n, place) VALUES (?,?,0,?)", (id, buddy, place))
            return self._changed(con, write, by, id, "created")

    def update(self, audit: Any, by: str, id: str, *, expect: int | None = None, **changes: Any) -> Group:
        """Change title, folder, members, lead, handover, message_limit or token_limit. The turn of a Buddy that leaves ends."""
        ended: list[str] = []
        with Record.of(audit, self.store).together() as write, self.store._tx() as con:
            old = self._group(con, self._group_row(con, id))
            self._expect(old, expect)
            now = {field: getattr(old, field) for field in
                   ("title", "folder", "members", "lead", "handover", "message_limit", "token_limit")}
            if set(changes) - set(now):
                raise ValueError(f"Unknown field: {', '.join(sorted(set(changes) - set(now)))}.")
            values, members = self._settings(con, **{**now, **changes})
            if values["folder"] != old.folder and self._running(con, id):
                raise Conflict("A Buddy works in this group. Stop the group before you change its folder.")
            for buddy in set(old.members) - set(members):
                ended += self._remove_member(con, id, buddy, len(members))
            con.execute(f"UPDATE buddy_groups SET {', '.join(f'{field}=?' for field in values)}, version=version+1 WHERE id=?",
                        (*values.values(), id))
            top = self._last_n(con, id)
            for place, buddy in enumerate(members):
                con.execute("INSERT INTO group_members(group_id, buddy_id, seen_n, place, stop_told) VALUES (?,?,?,?,"
                            " (SELECT stopped_n FROM buddy_groups WHERE id=?)) ON CONFLICT(group_id, buddy_id) DO UPDATE SET place=excluded.place",
                            (id, buddy, max(0, top - JOINING_SEES), place, id))
            con.execute("UPDATE tasks SET workspace=?, title=? WHERE group_id=? AND parent_id IS NULL",
                        (values["folder"], values["title"], id))
            self._look_at_limits(con, id)
            changed = self._changed(con, write, by, id, "changed")
        self._cancelled(ended)
        return changed

    def delete(self, audit: Any, by: str, id: str, expect: int | None = None) -> list[str]:
        """Remove a group with its messages and its Buddies' tasks in it. Returns the ids of these tasks."""
        with Record.of(audit, self.store).together() as write, self.store._tx() as con:
            self._expect(self._group(con, self._group_row(con, id)), expect)
            gone = [row["id"] for row in con.execute("SELECT id FROM tasks WHERE group_id=?", (id,)).fetchall()]
            gone = list(dict.fromkeys([*gone, *(child for task in gone for child in self.store.descendants(task))]))
            if any(self.store._task_row(con, task)["status"] not in ("done", "failed", "cancelled") for task in gone):
                raise Conflict("A Buddy still works in this group. Stop the group first.")
            self._changed(con, write, by, id, "deleted")
            self._end_triggers(con, "group_id", id, "Its group was deleted.")
            for row in con.execute("SELECT schedule_id FROM schedule_groups WHERE group_id=?", (id,)).fetchall():
                con.execute("UPDATE schedules SET enabled=0, next_run_at=NULL WHERE id=?", (row["schedule_id"],))
                self.store._event(con, None, "schedule", {"schedule_id": row["schedule_id"], "action": "changed"})
            for table in ("group_members", "group_messages", "group_turns", "group_requests"):
                con.execute(f"DELETE FROM {table} WHERE group_id=?", (id,))
            con.execute("DELETE FROM buddy_groups WHERE id=?", (id,))
            self.store.finder.forget(con, "group", id)
            self.store._delete_tasks(con, gone)
            return gone

    def _changed(self, con: sqlite3.Connection, write: Callable[..., None], by: str, id: str, action: str) -> Group:
        group = self._group(con, self._group_row(con, id))
        self._tell(con, id, action)
        write(
            "group", None, action=action, by=by, group_id=id, title=group.title, folder=group.folder, members=group.members,
            lead=group.lead, handover=group.handover, message_limit=group.message_limit, token_limit=group.token_limit)
        return group

    def _end_triggers(self, con: sqlite3.Connection, field: str, id: str, problem: str) -> None:
        for row in con.execute(f"SELECT id FROM triggers WHERE {field}=?", (id,)).fetchall():
            con.execute("UPDATE triggers SET enabled=0, why='problem', problem=? WHERE id=?", (problem, row["id"]))
            self.store.triggers._tell(con, row["id"], "turned off", why="problem")

    def _cancelled(self, tasks: list[str]) -> None:
        """After the transaction: have the runner stop at once what the store has cancelled already."""
        if tasks and self.on_cancel is not None:
            self.on_cancel(tasks)

    def _remove_member(self, con: sqlite3.Connection, group_id: str, buddy_id: str, stay: int = 0) -> list[str]:
        """Take a Buddy out, and end its turn there. ``stay``: how many the user leaves in. With less than two the whole group
        stops, and says so. Returns the tasks that were cancelled."""
        row = con.execute("SELECT task_id FROM group_members WHERE group_id=? AND buddy_id=?", (group_id, buddy_id)).fetchone()
        con.execute("DELETE FROM group_turns WHERE group_id=? AND buddy_id=? AND state='waiting'", (group_id, buddy_id))
        con.execute("UPDATE group_turns SET state='done', ended_at=? WHERE group_id=? AND buddy_id=? AND state='running'",
                    (time.time(), group_id, buddy_id))
        ended = self.store._cancel(con, row["task_id"]) if row["task_id"] else []
        waiting = [row["asker"] for row in con.execute(
            "SELECT DISTINCT asker FROM group_requests WHERE group_id=? AND asked=? AND state='open'", (group_id, buddy_id))]
        con.execute("UPDATE group_requests SET state='closed' WHERE group_id=? AND state='open' AND (asked=? OR asker=?)",
                    (group_id, buddy_id, buddy_id))
        con.execute("DELETE FROM group_members WHERE group_id=? AND buddy_id=?", (group_id, buddy_id))
        if waiting:
            name = self._name(con, buddy_id)
            n = self._insert(con, group_id, "system", buddy_id, f"{name} left the group.", waiting, "answer")
            self._answered(con, group_id, waiting, n)
        left = con.execute("SELECT buddy_id FROM group_members WHERE group_id=? ORDER BY place", (group_id,)).fetchall()
        if left:
            con.execute("UPDATE buddy_groups SET lead=? WHERE id=? AND lead=?", (left[0]["buddy_id"], group_id, buddy_id))
        if max(len(left), stay) < 2:  # it stays readable, and needs another Buddy before it goes on
            for task in self._stop(con, group_id):
                ended += self.store._cancel(con, task)
            self._insert(con, group_id, "system", buddy_id, "The group stopped. It needs a second Buddy before it can go on.", [], "note")
        self._tell(con, group_id, "changed")
        return ended

    @staticmethod
    def _name(con: sqlite3.Connection, buddy_id: str | None) -> str:
        row = con.execute("SELECT name FROM buddies WHERE id=?", (buddy_id,)).fetchone()
        return "A Buddy" if row is None else row["name"]

    def _tell(self, con: sqlite3.Connection, group_id: str, action: str, **facts: Any) -> None:
        self.store._event(con, None, "group", {"group_id": group_id, "action": action, **facts})

    # ---------------------------------------------------------------- messages

    @staticmethod
    def _message(row: sqlite3.Row) -> GroupMessage:
        return GroupMessage(
            n=row["n"], id=row["id"], group_id=row["group_id"], sender=row["sender"], buddy_id=row["buddy_id"], name=row["name"],
            text=row["text"], attachments=json.loads(row["attachments"]), to=json.loads(row["recipients"]), kind=row["kind"],
            task_id=row["task_id"], from_seq=row["from_seq"], to_seq=row["to_seq"], at=row["created_at"], event=row["event"])

    def messages(self, group_id: str, after: int = 0, before: int | None = None, limit: int = 200) -> list[GroupMessage]:
        """Oldest first. With ``before``, the ``limit`` messages that come right before that number."""
        order = "DESC" if before is not None else "ASC"
        rows = self.store._con().execute(
            f"SELECT * FROM group_messages WHERE group_id=? AND n>? AND n<? ORDER BY n {order} LIMIT ?",
            (group_id, after, 2**62 if before is None else before, limit)).fetchall()
        return [self._message(row) for row in (reversed(rows) if before is not None else rows)]

    @staticmethod
    def _last_n(con: sqlite3.Connection, group_id: str) -> int:
        return con.execute("SELECT COALESCE(MAX(n), 0) FROM group_messages WHERE group_id=?", (group_id,)).fetchone()[0]

    def _insert(self, con: sqlite3.Connection, group_id: str, sender: str, buddy_id: str | None, text: str, to: list[str],
                kind: str, *, attachments: list[dict[str, Any]] | None = None, key: str | None = None, digest: str = "",
                task_id: str | None = None, seqs: tuple[int | None, int | None] = (None, None), name: str = "", event: str | None = None) -> int:
        n, id, now = self._last_n(con, group_id) + 1, _new_id(), time.time()
        name = name if sender in USERS_WORDS else self._name(con, buddy_id) if sender == "buddy" else "Buddy"
        con.execute(
            "INSERT INTO group_messages(group_id, n, id, key, digest, sender, buddy_id, name, text, attachments, recipients, kind,"
            " task_id, from_seq, to_seq, created_at, event) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (group_id, n, id, key, digest, sender, buddy_id, name, self.store._text(text), json.dumps(attachments or []),
             json.dumps(to), kind, task_id, *seqs, now, None if event is None else self.store._text(event)))
        con.execute("UPDATE buddy_groups SET updated_at=? WHERE id=?", (now, group_id))
        self._tell(con, group_id, "message", n=n)
        return n

    def _repeated(self, con: sqlite3.Connection, group_id: str, key: str | None, digest: str) -> GroupMessage | None:
        row = None if key is None else con.execute("SELECT * FROM group_messages WHERE group_id=? AND key=?",
                                                   (group_id, key)).fetchone()
        if row is not None and row["digest"] != digest:
            raise Conflict("Another message has the same key.")
        return None if row is None else self._message(row)

    def mentioned(self, group: Group, text: str) -> list[str]:
        """The Buddies that the user's text names with ``@name`` or ``@everyone``, in the group's order."""
        folded, found = text.translate(str.maketrans("İIı", "iii")).casefold(), set()
        if re.search(r"(?<!\w)@(everyone|herkes)(?!\w)", folded):
            return list(group.members)
        names = [(buddy.id, buddy.name) for id in group.members if (buddy := self.get_buddy(id)) is not None]
        for id, name in sorted(names, key=lambda item: -len(item[1])):
            pattern = re.compile(r"(?<!\w)@" + r"[ _-]+".join(map(re.escape, name_key(name).split(" "))) + r"(?!\w)")
            if pattern.search(folded):
                found.add(id)
                folded = pattern.sub(" ", folded)  # "@Ada Lovelace" does not name Ada as well
        return [id for id in group.members if id in found]

    def post(self, group_id: str, text: str, to: Iterable[str] | None = None, attachments: Iterable[Mapping[str, Any]] = (), *,
             key: str | None = None) -> GroupMessage:
        """A message from the user. Its Buddies start, or read it between two steps if they work already.

        ``to`` holds ids. Without it the names in the text count, and without any name the lead answers. Both limits
        start again. ``key`` names this message, so that a repeat after a lost reply adds nothing.
        """
        with self.store._tx() as con:
            group = self._group(con, self._group_row(con, group_id))
            if len(group.members) < 2:
                raise Conflict("This group needs a second Buddy before it can go on.")
            text, files = self.store._text(text), self.store._attachments(attachments)
            if not text.strip() and not files:
                raise ValueError("The message is empty.")
            if len(text) > MAX_TEXT:
                raise ValueError(f"A message can have at most {MAX_TEXT:,} characters.")
            chosen = self.mentioned(group, text) if to is None else [id for id in group.members if id in set(to)]
            if to is not None and set(to) - set(group.members):
                raise ValueError("Someone in this list is not in the group.")
            digest = hashlib.sha256(json.dumps([text, files, None if to is None else chosen]).encode()).hexdigest()
            old = self._repeated(con, group_id, key, digest)
            if old is not None:
                return old
            chosen = chosen or [group.lead]
            n = self._insert(con, group_id, "user", None, text, chosen, "request", attachments=files, key=key, digest=digest)
            self._fresh(con, group_id)
            for buddy in chosen:
                self._notify(con, group_id, buddy, n, "user")
            return self._message(self._message_row(con, group_id, n))

    def from_schedule(self, con: sqlite3.Connection, group_id: str, title: str, text: str, event: str | None = None) -> GroupMessage | None:
        """The user's own words, at the time that the user planned. None while the group still works or waits.

        ``event`` is what a trigger saw. It is kept apart from the user's words, because it is data.

        A group that the user stopped, or that waits for the user at a limit, is not started by this: it only gets the message.
        """
        group = self._group(con, self._group_row(con, group_id))
        if con.execute("SELECT 1 FROM group_turns WHERE group_id=? AND state<>'done'", (group_id,)).fetchone() and group.state == "active":
            return None
        last = self._last_n(con, group_id)
        row = self._message_row(con, group_id, last) if last and group.state != "active" else None
        if row is not None and (row["sender"], row["name"], row["text"]) == ("schedule", title, self.store._text(text[:MAX_TEXT])):
            return self._message(row)  # one is enough until the user comes back
        chosen = self.mentioned(group, text) or [group.lead]
        n = self._insert(con, group_id, "schedule", None, text[:MAX_TEXT], chosen, "request", name=title, event=event)
        if group.state == "active" and len(group.members) > 1:
            self._fresh(con, group_id)
            for buddy in chosen:
                self._notify(con, group_id, buddy, n, "schedule")
        return self._message(self._message_row(con, group_id, n))

    @staticmethod
    def _message_row(con: sqlite3.Connection, group_id: str, n: int) -> sqlite3.Row:
        return con.execute("SELECT * FROM group_messages WHERE group_id=? AND n=?", (group_id, n)).fetchone()

    def say(self, task_id: str, key: str, text: str, to: Iterable[str] = ()) -> GroupMessage:
        """A message from a Buddy during its turn. Each Buddy named in ``to`` gets a request, and with it a turn.

        ``key`` is the id of the tool call, so a call that runs again after a crash finds its first message.
        """
        with self.store._tx() as con:
            turn = con.execute("SELECT * FROM group_turns WHERE task_id=? AND state='running'", (task_id,)).fetchone()
            old = con.execute("SELECT * FROM group_messages WHERE key=? AND task_id=?", (key, task_id)).fetchone()
            if old is not None:
                return self._message(old)
            if turn is None:
                raise ValueError("This group was stopped, so nothing was sent.")
            group, me = self._group(con, self._group_row(con, turn["group_id"])), turn["buddy_id"]
            text = self.store._text(text)
            if not text.strip():
                raise ValueError("The message is empty.")
            names = {name_key(self._name(con, id)): id for id in group.members if id != me}
            asked = []
            for name in dict.fromkeys(map(name_key, to)):
                if name not in names:
                    raise ValueError(f"There is no such Buddy to ask. The others here are: "
                                     f"{', '.join(self._name(con, id) for id in names.values())}.")
                asked.append(names[name])
            if asked and not group.handover:
                raise ValueError("The user turned off that Buddies ask each other here. Say in your reply what is still needed.")
            if self._room(con, group) < 1:  # the last word of every running turn is counted already
                raise ValueError("The group has reached its limit until the user writes again. Nothing was sent. Finish with your reply.")
            n = self._insert(con, group.id, "buddy", me, text[:MAX_TEXT], asked, "request" if asked else "note", key=key, task_id=task_id)
            con.execute("UPDATE buddy_groups SET used=used+1 WHERE id=?", (group.id,))
            for buddy in asked:
                con.execute("INSERT INTO group_requests(group_id, message_n, asker, asked, state) VALUES (?,?,?,?,'open')",
                            (group.id, n, me, buddy))
                self._notify(con, group.id, buddy, n, "request")
            return self._message(self._message_row(con, group.id, n))

    # ------------------------------------------------------------------- turns

    def _notify(self, con: sqlite3.Connection, group_id: str, buddy_id: str, n: int, cause: str) -> None:
        """There is something for this Buddy: it reads it between two steps if it works now, else in a new turn."""
        running = con.execute(
            "SELECT t.task_id FROM group_turns t JOIN tasks k ON k.id=t.task_id WHERE t.group_id=? AND t.buddy_id=? AND"
            f" t.state='running' AND k.cancel_requested=0 AND k.status NOT IN {_ENDED}", (group_id, buddy_id)).fetchone()
        if running is not None:
            self.store._add_turn_input(con, running["task_id"])
        elif con.execute("SELECT 1 FROM group_turns WHERE group_id=? AND buddy_id=? AND state='waiting'",
                         (group_id, buddy_id)).fetchone() is None:
            con.execute("INSERT INTO group_turns(group_id, buddy_id, state, cause, message_n, created_at) VALUES (?,?,'waiting',?,?,?)",
                        (group_id, buddy_id, cause, n, time.time()))
            self._tell(con, group_id, "turn", buddy_id=buddy_id, state="waiting")

    @staticmethod
    def _running(con: sqlite3.Connection, group_id: str) -> int:
        return con.execute("SELECT COUNT(*) FROM group_turns WHERE group_id=? AND state='running'", (group_id,)).fetchone()[0]

    def _room(self, con: sqlite3.Connection, group: Group) -> int:
        """How many more messages Buddies may start to write. Each running turn has one kept for its reply."""
        return group.message_limit - group.used - self._running(con, group.id)

    @staticmethod
    def _all_tokens(con: sqlite3.Connection, group_id: str) -> int:
        return con.execute("SELECT COALESCE(SUM(tokens_in+tokens_out), 0) FROM tasks WHERE group_id=?", (group_id,)).fetchone()[0]

    def _tokens(self, con: sqlite3.Connection, group_id: str) -> int:
        """What all turns used since the user last wrote, subtasks included."""
        base = con.execute("SELECT tokens_base FROM buddy_groups WHERE id=?", (group_id,)).fetchone()[0]
        return max(0, self._all_tokens(con, group_id) - base)

    def out_of_tokens(self, group_id: str) -> int | None:
        """The limit, if the group has used it up. For the loop, before each request."""
        con = self.store._con()
        row = con.execute("SELECT token_limit FROM buddy_groups WHERE id=?", (group_id,)).fetchone()
        return row["token_limit"] if row is not None and self._tokens(con, group_id) >= row["token_limit"] else None

    def _full(self, con: sqlite3.Connection, group: Group) -> str | None:
        if self._tokens(con, group.id) >= group.token_limit:
            return "tokens"
        return "messages" if self._room(con, group) < 1 else None

    def _fresh(self, con: sqlite3.Connection, group_id: str) -> None:
        con.execute("UPDATE buddy_groups SET state='active', why=NULL, used=0, tokens_base=? WHERE id=?",
                    (self._all_tokens(con, group_id), group_id))
        self._tell(con, group_id, "state", state="active")

    def _look_at_limits(self, con: sqlite3.Connection, group_id: str) -> None:
        """Stop and ask the user once somebody waits, nobody works, and nobody may start."""
        group = self._group(con, self._group_row(con, group_id))
        waits = con.execute("SELECT 1 FROM group_turns WHERE group_id=? AND state='waiting'", (group_id,)).fetchone()
        why = self._full(con, group) if waits and not self._running(con, group_id) and group.state != "stopped" else None
        state = "limit" if why else "active" if group.state == "limit" else group.state
        if (state, why) != (group.state, group.why):
            con.execute("UPDATE buddy_groups SET state=?, why=? WHERE id=?", (state, why, group_id))
            self._tell(con, group_id, "state", state=state, why=why)

    def next_turn(self, con: sqlite3.Connection) -> sqlite3.Row | None:
        """The oldest turn that may start now."""
        for turn in con.execute(
                "SELECT t.*, m.task_id AS lasting FROM group_turns t JOIN buddy_groups g ON g.id=t.group_id AND g.state='active'"
                " JOIN group_members m ON m.group_id=t.group_id AND m.buddy_id=t.buddy_id"
                " LEFT JOIN tasks k ON k.id=m.task_id"
                f" WHERE t.state='waiting' AND (k.id IS NULL OR k.status IN {_ENDED}) ORDER BY t.t").fetchall():
            if self._full(con, self._group(con, self._group_row(con, turn["group_id"]))) is None:
                return turn
        return None

    def begin(self, con: sqlite3.Connection, turn: sqlite3.Row) -> str:
        """Put a turn into its Buddy's lasting task, which the caller then claims. Returns the task's id."""
        group = self._group(con, self._group_row(con, turn["group_id"]))
        task_id = turn["lasting"]
        if task_id is None or con.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone() is None:
            task_id = self.store._insert_task(
                con, "[Note from Buddy, not from the user] You work in a group with the user and other Buddies. Each of your turns "
                "follows as its own message.", group.folder, group.title, "group", None, None, None, 0,
                buddy_id=turn["buddy_id"], group_id=group.id).id
            con.execute("UPDATE group_members SET task_id=? WHERE group_id=? AND buddy_id=?", (task_id, group.id, turn["buddy_id"]))
        else:
            self.store._start_again(con, task_id)
        con.execute("UPDATE group_turns SET state='running', task_id=?, started_at=? WHERE t=?", (task_id, time.time(), turn["t"]))
        self.store._add_turn_input(con, task_id)
        self._tell(con, group.id, "turn", buddy_id=turn["buddy_id"], state="running", task_id=task_id)
        return task_id

    def read_turn(self, con: sqlite3.Connection, task_id: str, seq: int) -> dict[str, Any] | None:
        """What the lasting task keeps when it reads: which messages, and who else works. None when nothing is new.

        ``seq`` is the place that it gets in the task's history.
        """
        turn = con.execute("SELECT * FROM group_turns WHERE task_id=? AND state='running'", (task_id,)).fetchone()
        if turn is None:
            return None
        group_id, me = turn["group_id"], turn["buddy_id"]
        seen = con.execute("SELECT seen_n FROM group_members WHERE group_id=? AND buddy_id=?", (group_id, me)).fetchone()["seen_n"]
        top = self._last_n(con, group_id)
        if con.execute("SELECT 1 FROM group_messages WHERE group_id=? AND n>? AND (buddy_id IS NOT ? OR sender<>'buddy')",
                       (group_id, seen, me)).fetchone() is None:
            return None
        last = con.execute("SELECT role, tool_calls, content FROM messages WHERE task_id=? ORDER BY place DESC, seq DESC LIMIT 1",
                           (task_id,)).fetchone()
        first = turn["first_seq"] is None
        if first:
            con.execute("UPDATE group_turns SET first_seq=? WHERE t=?", (seq, turn["t"]))
        con.execute("UPDATE group_members SET seen_n=? WHERE group_id=? AND buddy_id=?", (top, group_id, me))
        working = [[self._name(con, row["buddy_id"]), row["message_n"]] for row in con.execute(
            "SELECT buddy_id, message_n FROM group_turns WHERE group_id=? AND state='running' AND buddy_id<>? ORDER BY t", (group_id, me))]
        goal = con.execute("SELECT MAX(n) FROM group_messages WHERE group_id=? AND sender IN ('user','schedule')", (group_id,)).fetchone()[0]
        stopped = con.execute("SELECT g.stopped_n AS n FROM buddy_groups g JOIN group_members m ON m.group_id=g.id AND m.buddy_id=?"
                              " WHERE g.id=? AND g.stopped_n>m.stop_told", (me, group_id)).fetchone()
        if stopped is not None:
            con.execute("UPDATE group_members SET stop_told=? WHERE group_id=? AND buddy_id=?", (stopped["n"], group_id, me))
        return {"group": group_id, "buddy": me, **({"stopped": stopped["n"]} if stopped is not None else {}), "from": seen + 1, "to": top, "starts": first, "goal": goal, "working": working,
                "held": not first and last is not None and last["role"] == "assistant" and not last["tool_calls"]}

    def ended(self, con: sqlite3.Connection, task_id: str, status: TaskStatus, result: str | None, error: str | None,
              words: str | None = None) -> None:
        """A lasting task has ended, and with it a turn: post its last word, and start whoever waited for it.

        ``words`` is what Buddy the program says about it instead.
        """
        turn = con.execute("SELECT * FROM group_turns WHERE task_id=? AND state='running'", (task_id,)).fetchone()
        if turn is None:
            return  # the group was stopped
        group_id, me = turn["group_id"], turn["buddy_id"]
        con.execute("UPDATE group_turns SET state='done', ended_at=? WHERE t=?", (time.time(), turn["t"]))
        done = status is TaskStatus.DONE
        seen = con.execute("SELECT seen_n FROM group_members WHERE group_id=? AND buddy_id=?", (group_id, me)).fetchone()["seen_n"]
        to_me = con.execute("SELECT * FROM group_requests WHERE group_id=? AND asked=? AND state='open' AND message_n<=?",
                            (group_id, me, seen)).fetchall()
        mine = con.execute("SELECT MAX(message_n) FROM group_requests WHERE group_id=? AND asker=? AND state='open'",
                           (group_id, me)).fetchone()[0]
        if done and mine is not None:
            # It waits for others itself, so this is not its answer yet, except to one that it waits for and that asked after
            # that: of two that wait for each other, one must begin.
            now = {row["asker"] for row in to_me if row["message_n"] > mine} & self._waits_for(con, group_id, me)
            to_me = [row for row in to_me if row["asker"] in now]
        askers = list(dict.fromkeys(row["asker"] for row in to_me))
        name = self._name(con, me)
        text = words or (result or "") if done or words else (f"{name} was stopped by the user." if status is TaskStatus.CANCELLED else
                                            f"{name} could not finish. {error or ''}".strip())
        last = con.execute("SELECT MAX(seq) FROM messages WHERE task_id=?", (task_id,)).fetchone()[0]
        n = self._insert(con, group_id, "buddy" if done else "system", me, text, askers, "answer" if askers else "note",
                         task_id=task_id, seqs=(turn["first_seq"], last))
        if done:
            con.execute("UPDATE buddy_groups SET used=used+1 WHERE id=?", (group_id,))
        con.executemany("UPDATE group_requests SET state='answered', answer_n=? WHERE r=?", [(n, row["r"]) for row in to_me])
        self._answered(con, group_id, askers, n)
        self._tell(con, group_id, "turn", buddy_id=me, state="done")
        self._untie(con, group_id, n)
        self._look_at_limits(con, group_id)

    @staticmethod
    def _waits_for(con: sqlite3.Connection, group_id: str, buddy_id: str) -> set[str]:
        """All Buddies whose answer this one waits for, directly or through others."""
        pairs = [(row["asker"], row["asked"]) for row in con.execute(
            "SELECT DISTINCT asker, asked FROM group_requests WHERE group_id=? AND state='open'", (group_id,))]
        found: set[str] = set()
        todo = {buddy_id}
        while todo:
            here = todo.pop()
            new = {asked for asker, asked in pairs if asker == here} - found
            found |= new
            todo |= new
        return found

    def _untie(self, con: sqlite3.Connection, group_id: str, n: int) -> None:
        """Buddies that wait for each other in a way that the rule above does not catch: let the last one that asked go on."""
        if con.execute("SELECT 1 FROM group_turns WHERE group_id=? AND state<>'done'", (group_id,)).fetchone() is None:
            last = con.execute("SELECT asker FROM group_requests WHERE group_id=? AND state='open' ORDER BY message_n DESC LIMIT 1",
                               (group_id,)).fetchone()
            if last is not None:
                con.execute("UPDATE group_requests SET state='closed' WHERE group_id=? AND asker=? AND state='open'",
                            (group_id, last["asker"]))
                self._answered(con, group_id, [last["asker"]], n)

    def _answered(self, con: sqlite3.Connection, group_id: str, askers: Iterable[str], n: int) -> None:
        """Whoever has all its answers now gets one turn for them."""
        for asker in askers:
            if con.execute("SELECT 1 FROM group_requests WHERE group_id=? AND asker=? AND state='open'",
                           (group_id, asker)).fetchone() is None and con.execute(
                    "SELECT 1 FROM group_members WHERE group_id=? AND buddy_id=?", (group_id, asker)).fetchone():
                self._notify(con, group_id, asker, n, "answers")

    # --------------------------------------------------- the user's own controls

    def go_on(self, group_id: str) -> Group:
        """The user lets a group that reached a limit continue with what waits."""
        with self.store._tx() as con:
            if self._group_row(con, group_id)["state"] != "limit":
                raise Conflict("The group does not wait for this.")
            self._fresh(con, group_id)
            return self._group(con, self._group_row(con, group_id))

    def stop(self, group_id: str) -> list[str]:
        """End all turns of a group. Returns the tasks that the caller must cancel. A message of the user starts it again."""
        with self.store._tx() as con:
            self._group_row(con, group_id)
            return self._stop(con, group_id)

    def stop_all(self) -> list[str]:
        """The same for every group in which somebody works or waits."""
        with self.store._tx() as con:
            return [task for row in con.execute("SELECT DISTINCT group_id FROM group_turns WHERE state<>'done'").fetchall()
                    for task in self._stop(con, row["group_id"])]

    def _stop(self, con: sqlite3.Connection, group_id: str) -> list[str]:
        if con.execute("SELECT 1 FROM group_turns WHERE group_id=? AND state<>'done'", (group_id,)).fetchone():
            con.execute("UPDATE buddy_groups SET stopped_n=? WHERE id=?", (self._last_n(con, group_id), group_id))
        con.execute("DELETE FROM group_turns WHERE group_id=? AND state='waiting'", (group_id,))
        con.execute("UPDATE group_turns SET state='done', ended_at=? WHERE group_id=? AND state='running'", (time.time(), group_id))
        con.execute("UPDATE group_requests SET state='closed' WHERE group_id=? AND state='open'", (group_id,))
        con.execute("DELETE FROM user_input WHERE turn=1 AND seq IS NULL AND task_id IN (SELECT id FROM tasks WHERE group_id=?)",
                    (group_id,))
        con.execute("UPDATE buddy_groups SET state='stopped', why=NULL WHERE id=?", (group_id,))
        self._tell(con, group_id, "state", state="stopped")
        return [row["id"] for row in con.execute(
            f"SELECT id FROM tasks WHERE group_id=? AND parent_id IS NULL AND status NOT IN {_ENDED}", (group_id,)).fetchall()]

    def distrust(self, con: sqlite3.Connection) -> None:
        """An older copy of the database came back: no group goes on by itself."""
        for row in con.execute("SELECT id FROM buddy_groups").fetchall():
            self._stop(con, row["id"])
            for task in con.execute("SELECT id FROM tasks WHERE group_id=? ORDER BY depth, n", (row["id"],)).fetchall():  # subtasks too
                if self.store._task_row(con, task["id"])["status"] not in ("done", "failed", "cancelled"):
                    self.store._finish_task(con, task["id"], TaskStatus.CANCELLED, None,
                                            "Cancelled: an older copy of the database came back.")

    def settle(self) -> None:
        """At the start: an older Buddy may have ended or deleted a lasting task without knowing of its group."""
        with self.store._tx() as con:
            con.execute("UPDATE group_members SET task_id=NULL WHERE task_id NOT IN (SELECT id FROM tasks)")
            for turn in con.execute("SELECT * FROM group_turns WHERE state='running'").fetchall():
                row = con.execute("SELECT * FROM tasks WHERE id=?", (turn["task_id"],)).fetchone()
                if row is None:
                    self.ended(con, turn["task_id"], TaskStatus.FAILED, None, "Its task was deleted.")
                elif row["status"] in ("done", "failed", "cancelled"):
                    # It may never have seen what it was asked, so this is not its answer.
                    self.ended(con, row["id"], TaskStatus.FAILED, None, None, f"{self._name(con, turn['buddy_id'])}'s turn was answered by an "
                               f"older version of Buddy, which did not know the group. It wrote: {row['result'] or row['error'] or '(nothing)'}")

    def status(self, group_id: str) -> dict[str, Any]:
        """Everything about a group that changes by itself, for the page.

        A member's ``state``: "working", "card" (it waits for the user's decision), "question" (for an answer), "subtasks",
        "waiting" (its turn comes), "asked" (it waits for the Buddies in ``waits_for``), "stopping" or "idle".
        """
        con = self.store._con()
        group, members = self._group(con, self._group_row(con, group_id)), []
        for row in con.execute("SELECT * FROM group_members WHERE group_id=? ORDER BY place", (group_id,)).fetchall():
            id = row["buddy_id"]
            turns = {turn["state"]: turn for turn in con.execute(
                "SELECT * FROM group_turns WHERE group_id=? AND buddy_id=? AND state<>'done'", (group_id, id))}
            turn, task = turns.get("running") or turns.get("waiting"), self.store.get_task(row["task_id"]) if row["task_id"] else None
            asked = [self._name(con, item["asked"]) for item in con.execute(
                "SELECT DISTINCT asked FROM group_requests WHERE group_id=? AND asker=? AND state='open'", (group_id, id))]
            state = ("stopping" if task and not task.status.terminal else "waiting" if turn else "asked" if asked else "idle")
            if "running" in turns and task:
                state = {TaskStatus.WAITING_APPROVAL: "card", TaskStatus.WAITING_INPUT: "question",
                         TaskStatus.WAITING_CHILDREN: "subtasks"}.get(task.status, "working")
            step = con.execute("SELECT summary, tool FROM calls WHERE task_id=? AND state='running' ORDER BY started_at DESC LIMIT 1",
                               (row["task_id"],)).fetchone() if state == "working" else None
            members.append({"buddy_id": id, "name": self._name(con, id), "lead": id == group.lead, "state": state,
                            "task_id": row["task_id"], "since": (turn["started_at"] or turn["created_at"]) if turn else None,
                            "message": turn["message_n"] if turn else None, "waits_for": asked,
                            "asked_by": self._askers(con, group_id, id),
                            "step": (step["summary"] or step["tool"]) if step else None})
        return {"state": group.state, "why": group.why, "used": group.used, "message_limit": group.message_limit,
                "tokens": self._tokens(con, group_id), "token_limit": group.token_limit, "handover": group.handover,
                "last_message": self._last_n(con, group_id), "members": members}

    def _askers(self, con: sqlite3.Connection, group_id: str, buddy_id: str) -> list[str]:
        return [self._name(con, row["asker"]) for row in con.execute(
            "SELECT asker FROM group_requests WHERE group_id=? AND asked=? AND state='open' GROUP BY asker ORDER BY MIN(r)", (group_id, buddy_id))]

    def asked_by(self, task_id: str) -> list[str]:
        """The names of the Buddies on whose request this task's Buddy works in its group. Empty when the user asked."""
        con = self.store._con()
        row = con.execute("SELECT group_id, buddy_id FROM tasks WHERE id=?", (task_id,)).fetchone()
        return [] if row is None or row["group_id"] is None else self._askers(con, row["group_id"], row["buddy_id"])

    def overview(self) -> list[dict[str, Any]]:
        """For the list of groups: each with its newest message, who works, and how many cards wait."""
        con, found = self.store._con(), []
        for group in self.list():
            last = con.execute("SELECT * FROM group_messages WHERE group_id=? ORDER BY n DESC LIMIT 1", (group.id,)).fetchone()
            cards = con.execute("SELECT COUNT(*) FROM approvals a JOIN tasks t ON t.id=a.task_id WHERE a.status='pending'"
                                " AND t.group_id=?", (group.id,)).fetchone()[0]
            working = [self._name(con, row["buddy_id"]) for row in con.execute(
                "SELECT buddy_id FROM group_turns WHERE group_id=? AND state='running' ORDER BY t", (group.id,))]
            found.append({"id": group.id, "title": group.title, "folder": group.folder, "state": group.state, "why": group.why,
                          "lead": group.lead, "members": group.members, "working": working, "cards": cards,
                          "updated_at": group.updated_at, "last": None if last is None else {
                              "n": last["n"], "sender": last["sender"], "name": last["name"], "text": last["text"][:200],
                              "at": last["created_at"]}})
        return found

    def groups_of(self, buddy_id: str) -> list[Group]:
        """The groups that a Buddy is in, for the question before it is deleted."""
        return [group for group in self.list() if buddy_id in group.members]

    # ----------------------------------------------------------------- for a task

    def of_lasting_task(self, task_id: str) -> tuple[Group, Buddy, list[Buddy]] | None:
        """The group of a lasting task, its Buddy, and the others in it. None for every other task, subtasks included."""
        con = self.store._con()
        row = con.execute("SELECT group_id, buddy_id FROM group_members WHERE task_id=?", (task_id,)).fetchone()
        group = None if row is None else self.get(row["group_id"])
        buddies = [] if group is None else [buddy for id in group.members if (buddy := self.get_buddy(id)) is not None]
        me = next((buddy for buddy in buddies if buddy.id == row["buddy_id"]), None) if row is not None else None
        return None if group is None or me is None else (group, me, [buddy for buddy in buddies if buddy.id != me.id])
