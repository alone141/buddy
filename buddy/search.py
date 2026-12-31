"""Full-text search over tasks, notes and groups, for the user's page.

The index holds no text of its own (a contentless FTS5 table), only which words are where, so nothing is stored twice.
It is filled in the background, a little at a time: old tasks after an update, and new messages a few seconds after
they came. What is deleted leaves the index in the same transaction, and its words leave the file soon after. An SQLite
without this kind of table gets a plain, slower search, and so does a language that puts no spaces between its words.

The index can always be made again. A broken one is, and it never stops anything else.
"""

from __future__ import annotations

import contextlib
import json
import re
import sqlite3
import time
import unicodedata
from typing import TYPE_CHECKING, Any, Callable, Iterator

from .types import SearchHit, SearchPlace

if TYPE_CHECKING:
    from .store import Store

MOST_WORDS = 12
MOST_TEXT = 50_000  # characters of one message that can be found
PLACES = 3  # shown for one task, note or group
AT_ONCE = 100  # messages in one transaction, so that nobody waits for the index
AROUND = (70, 170)  # characters shown before and after the word
PURGE_PAUSE = 60.0  # between two purges: one takes about half a second for 15,000 messages, and others wait for it
PLAIN_SECONDS = 3.0  # a search without the index ends after this, with what it has found
_PURGE_KEY = "search.purge"  # set while words of something deleted may still be in the file
_TABLES = ("""CREATE TABLE IF NOT EXISTS search_items (id INTEGER PRIMARY KEY, kind TEXT NOT NULL, owner TEXT NOT NULL,
              n INTEGER NOT NULL, UNIQUE (kind, owner, n))""",
           """CREATE TABLE IF NOT EXISTS search_progress (kind TEXT NOT NULL, owner TEXT NOT NULL, n INTEGER NOT NULL,
              title TEXT NOT NULL, PRIMARY KEY (kind, owner))""")
# Chinese, Japanese, Korean, Thai, Lao, Khmer and Burmese: no spaces, or endings that join the word.
_JOINED = re.compile(r"[\u0e00-\u0eff\u1000-\u109f\u1780-\u17ff\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af\uf900-\ufaff]")
_OWN_NOTES = ("[Note from Buddy, not from the user]", "[Buddy's own summary")


def _folds() -> dict[int, int]:
    """Each letter as small letter without its marks, one for one, so that places in a text stay right.

    The four kinds of i are one letter: SQLite's own folding would keep the one without a dot apart.
    """
    table = {ord("İ"): ord("i"), ord("I"): ord("i"), ord("ı"): ord("i")}
    for code in [*range(0x41, 0x5B), *range(0xC0, 0x250), *range(0x370, 0x530), *range(0x1E00, 0x2000)]:
        if code not in table:
            plain = "".join(char for char in unicodedata.normalize("NFD", chr(code)) if unicodedata.category(char) != "Mn").lower()
            if len(plain) == 1 and ord(plain) != code:
                table[code] = ord(plain)
    return table


_FOLDS = _folds()


def folded(text: str) -> str:
    return text.translate(_FOLDS)


def composed(text: str) -> str:
    """An accent that was written as a character of its own joins its letter."""
    return unicodedata.normalize("NFC", text)


def _is_broken(error: sqlite3.DatabaseError) -> bool:
    """Whether the index itself is the problem, and not a busy database or a full disk."""
    return getattr(error, "sqlite_errorcode", sqlite3.SQLITE_ERROR) & 0xFF in (sqlite3.SQLITE_ERROR, sqlite3.SQLITE_CORRUPT)


def words_of(query: str) -> list[str]:
    return list(dict.fromkeys(re.findall(r"[^\W_]+", folded(composed(query)))))[:MOST_WORDS]


def terms_of(query: str) -> list[str]:
    """The same, but what is written together, such as 3.80 or a_b, is one term: its words with a space between them."""
    parts = (" ".join(re.findall(r"[^\W_]+", part)[:MOST_WORDS]) for part in folded(composed(query)).split())
    return list(dict.fromkeys(filter(None, parts)))[:MOST_WORDS]


def _pattern(term: str) -> str:
    """Finds a term in a folded text: the words side by side, the last one perhaps only begun."""
    core = r"[\W_]+".join(map(re.escape, term.split(" ")))
    return core if _JOINED.search(term) else rf"(?<![^\W_]){core}[^\W_]*"


class Search:
    """One for each store, as ``store.finder``."""

    def __init__(self, store: "Store") -> None:
        self.store = store
        self.broken, self._repairs = False, 0
        self._purged: float | None = None
        self.indexed = self._has_index()

    def _has_index(self) -> bool:
        return self.store._con().execute("SELECT 1 FROM sqlite_master WHERE name='search_fts'").fetchone() is not None

    def _failed(self, error: sqlite3.DatabaseError) -> None:
        """Raises what is not the fault of the index. Otherwise ``catch_up`` makes a new one."""
        if not _is_broken(error):
            raise error
        self.broken = True

    @staticmethod
    def make(con: sqlite3.Connection) -> None:
        for table in _TABLES:
            con.execute(table)
        if con.execute("SELECT 1 FROM sqlite_master WHERE name='search_fts'").fetchone() is not None:
            return
        try:
            con.execute("CREATE VIRTUAL TABLE search_fts USING fts5(title, text, content='', contentless_delete=1,"
                        " tokenize='unicode61 remove_diacritics 0')")
        except sqlite3.OperationalError:
            return  # too old an SQLite; ``find`` reads the tables instead

    # ------------------------------------------------------------- the index

    def _put(self, con: sqlite3.Connection, kind: str, owner: str, n: int, title: str, text: str) -> None:
        id = con.execute("INSERT INTO search_items(kind, owner, n) VALUES (?,?,?)", (kind, owner, n)).lastrowid
        con.execute("INSERT INTO search_fts(rowid, title, text) VALUES (?,?,?)", (id, folded(composed(title)), folded(composed(text[:MOST_TEXT]))))

    def forget(self, con: sqlite3.Connection, kind: str, owner: str) -> None:
        """Take something out of the index, inside the transaction that deletes it. That one goes on even if the index is broken."""
        try:
            if not self.indexed:
                return
            con.execute("DELETE FROM search_fts WHERE rowid IN (SELECT id FROM search_items WHERE kind=? AND owner=?)", (kind, owner))
            gone = con.execute("DELETE FROM search_items WHERE kind=? AND owner=?", (kind, owner)).rowcount
            con.execute("DELETE FROM search_progress WHERE kind=? AND owner=?", (kind, owner))
        except sqlite3.DatabaseError as error:
            self._failed(error)
        else:
            if gone:
                self.words_went(con)

    @staticmethod
    def words_went(con: sqlite3.Connection) -> None:
        """Words of something deleted or changed are still in the blocks of an index."""
        con.execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?, 'true')", (_PURGE_KEY,))

    def tidy(self) -> None:
        """At the start: forget what an older Buddy deleted without knowing of the index."""
        with self.store._tx() as con:
            for kind, table in (("task", "tasks"), ("note", "notes"), ("group", "buddy_groups")):
                try:
                    for row in con.execute(f"SELECT owner FROM search_progress WHERE kind=? AND owner NOT IN (SELECT id FROM {table})",
                                           (kind,)).fetchall():
                        self.forget(con, kind, row["owner"])
                except sqlite3.DatabaseError as error:
                    self._failed(error)

    def _make_again(self) -> None:
        """Throw a broken index away. It fills up again in the background. When that does not help, the plain search stays."""
        self._repairs += 1
        with self.store._tx() as con:
            for table in ("search_fts", "search_items", "search_progress"):
                try:
                    con.execute(f"DROP TABLE IF EXISTS {table}")
                except sqlite3.DatabaseError as error:
                    self._failed(error)
            if self._repairs <= 3:
                try:
                    self.make(con)
                except sqlite3.DatabaseError as error:
                    self._failed(error)
        self.broken, self.indexed = False, self._repairs <= 3 and self._has_index()

    def _purge(self) -> None:
        """Deleted words stay in the blocks of an FTS5 index until it is written anew."""
        with self.store._tx() as con:
            for table, there in (("search_fts", self.indexed), ("notes_fts", self.store._fts)):
                try:
                    if there:
                        con.execute(f"INSERT INTO {table}({table}) VALUES ('optimize')")
                except sqlite3.DatabaseError as error:
                    if table == "search_fts" or not _is_broken(error):
                        self._failed(error)
            con.execute("DELETE FROM settings WHERE key=?", (_PURGE_KEY,))
        with self.store._write_lock, contextlib.suppress(sqlite3.OperationalError):  # a reader may hold it; the next one gets it
            self.store._con().execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()

    # What is not in the index yet: owner, title, the last number that is in it, whether the title is another one now.
    _BEHIND = {
        "task": "SELECT t.id AS owner, t.title AS title, p.n AS n, p.title IS NOT t.title AS renamed FROM tasks t LEFT JOIN"
                " search_progress p ON p.kind='task' AND p.owner=t.id WHERE t.group_id IS NULL AND (p.n IS NULL OR p.title<>t.title OR"
                " p.n<(SELECT MAX(seq) FROM messages WHERE task_id=t.id)) ORDER BY t.n DESC LIMIT 50",
        "note": "SELECT o.id AS owner, o.title AS title, NULL AS n, 1 AS renamed FROM notes o LEFT JOIN search_progress p ON p.kind='note'"
                " AND p.owner=o.id WHERE p.n IS NULL OR p.title<>CAST(o.updated_at AS TEXT) LIMIT 50",
        "group": "SELECT g.id AS owner, g.title AS title, p.n AS n, p.title IS NOT g.title AS renamed FROM buddy_groups g LEFT JOIN"
                 " search_progress p ON p.kind='group' AND p.owner=g.id WHERE p.n IS NULL OR p.title<>g.title OR"
                 " p.n<(SELECT COALESCE(MAX(n), 0) FROM group_messages WHERE group_id=g.id) LIMIT 50",
    }

    def catch_up(self, seconds: float) -> bool:
        """Work on the index for about that long, the newest tasks first. Returns whether anything is left to do."""
        if self.broken:
            self._make_again()
        try:
            if self.indexed and self._add_what_is_new(time.monotonic() + seconds):
                return True
            rested = self._purged is None or time.monotonic() - self._purged > PURGE_PAUSE
            if seconds >= 1.0 and rested and self.store.get_setting(_PURGE_KEY):  # not while somebody waits for a search
                self._purged = time.monotonic()  # first: one that fails waits as well
                self._purge()
        except sqlite3.DatabaseError as error:
            self._failed(error)
        return self.broken

    def _add_what_is_new(self, end: float) -> bool:
        for kind, behind in self._BEHIND.items():
            while (self.store._con().execute(behind).fetchone()) is not None:
                if time.monotonic() >= end:
                    return True
                with self.store._tx() as con:
                    added = 0
                    for row in con.execute(behind).fetchall():
                        added += self._add_some(con, kind, row)
                        if added >= AT_ONCE:
                            break
        return False

    def _add_some(self, con: sqlite3.Connection, kind: str, row: sqlite3.Row) -> int:
        """Add the next messages of one task or group, or a whole note. Returns how many."""
        owner, title, n = row["owner"], row["title"], row["n"]
        if n is None or row["renamed"]:
            self.forget(con, kind, owner)
            self._put(con, kind, owner, 0, title, "")
            n = 0
        mark, begin = title, n
        if kind == "note":
            note = con.execute("SELECT * FROM notes WHERE id=?", (owner,)).fetchone()
            self._put(con, kind, owner, 1, title, f"{note['body']}\n{' '.join(json.loads(note['tags']))}")
            n, mark = 1, str(con.execute("SELECT CAST(? AS TEXT)", (note["updated_at"],)).fetchone()[0])
        else:
            last = n
            for last, _, text, *_ in self._messages(con, kind, owner, n, AT_ONCE):
                if text.strip():
                    self._put(con, kind, owner, last, title, text)
            n = last
        con.execute("INSERT INTO search_progress(kind, owner, n, title) VALUES (?,?,?,?) ON CONFLICT(kind, owner) DO UPDATE SET n=excluded.n,"
                    " title=excluded.title", (kind, owner, n, mark))
        return 1 + n - begin

    @staticmethod
    def _messages(con: sqlite3.Connection, kind: str, owner: str, after: int, most: int) -> list[tuple[int, str, str, float, bool]]:
        """(number, who, text, time, whether a Buddy of a group said it). What nobody said, such as the output of a tool, has an empty text."""
        found = []
        if kind == "task":
            for row in con.execute("SELECT seq, role, content, input_id, created_at FROM messages WHERE task_id=? AND seq>? ORDER BY seq LIMIT ?",
                                   (owner, after, most)):
                content = json.loads(row["content"]) if row["role"] in ("user", "assistant") else ""
                text = content if isinstance(content, str) and (
                    row["seq"] == 1 or row["input_id"] is not None or not content.startswith(_OWN_NOTES)) else ""
                found.append((row["seq"], row["role"], text, row["created_at"], False))
        else:
            for row in con.execute("SELECT n, sender, name, text, created_at FROM group_messages WHERE group_id=? AND n>? ORDER BY n LIMIT ?",
                                   (owner, after, most)):
                found.append((row["n"], row["name"] if row["sender"] == "buddy" else row["sender"], row["text"], row["created_at"],
                              row["sender"] == "buddy"))
        return found

    # -------------------------------------------------------------- the search

    def find(self, query: str, limit: int = 30, kinds: tuple[str, ...] = ("task", "note", "group"),
             among: tuple[str, tuple[Any, ...]] | None = None) -> list[SearchHit]:
        """The tasks, notes and groups that hold all the words (their beginnings), the best first. If none does: any of them.

        ``among`` is a query that gives the ids of what may be found, with its values. Without it, everything may.
        """
        words, terms = words_of(query), terms_of(query)
        if not words:
            return []
        # First what is written together stands together, then all words anywhere, then any term, then any word. One term is not split that far.
        ways = [(terms, True)] + ([(words, True)] if terms != words else []) + (
            [(terms, False), (words, False)] if len(terms) > 1 else [])
        self.catch_up(0.3)
        indexed = self.indexed and not self.broken and not any(map(_JOINED.search, words))
        try:
            return self._find(ways, limit, kinds, indexed, among)
        except sqlite3.DatabaseError as error:
            if not indexed:
                raise
            self._failed(error)
            return self._find(ways, limit, kinds, False, among)

    def _find(self, ways: list[tuple[list[str], bool]], limit: int, kinds: tuple[str, ...], indexed: bool,
              among: tuple[str, tuple[Any, ...]] | None) -> list[SearchHit]:
        for words, every in ways:
            found: dict[tuple[str, str], list[int]] = {}
            for kind, owner, n in (self._matches if indexed else self._plain_matches)(words, every, kinds, among):
                places = found.setdefault((kind, owner), [])
                if len(places) < PLACES and n:
                    places.append(n)
                if len(found) > limit:
                    found.pop((kind, owner))
                    break
            hits = [hit for (kind, owner), places in found.items() if (hit := self._hit(kind, owner, places, words)) is not None]
            if hits:
                return hits
        return []

    def _matches(self, words: list[str], every: bool, kinds: tuple[str, ...],
                 among: tuple[str, tuple[Any, ...]] | None) -> Iterator[tuple[str, str, int]]:
        con, marks = self.store._con(), ",".join("?" * len(kinds))
        match = (" AND " if every else " OR ").join(f'"{word}"*' for word in words)
        only, ids = (f" AND i.owner IN ({among[0]})", among[1]) if among else ("", ())
        for row in con.execute(f"SELECT i.kind, i.owner, i.n FROM search_fts f JOIN search_items i ON i.id=f.rowid WHERE search_fts MATCH ?"
                               f" AND i.kind IN ({marks}){only} ORDER BY bm25(search_fts, 4, 1), i.id DESC LIMIT 2000", (match, *kinds, *ids)).fetchall():
            yield row["kind"], row["owner"], row["n"]

    def _plain_matches(self, words: list[str], every: bool, kinds: tuple[str, ...],
                       among: tuple[str, tuple[Any, ...]] | None) -> Iterator[tuple[str, str, int]]:
        """Reads the texts themselves, the newest first."""
        con, end = self.store._con(), time.monotonic() + PLAIN_SECONDS
        test: Callable[[Any], bool] = all if every else any
        patterns = [re.compile(_pattern(word)) for word in words]
        for kind, table in (("task", "tasks"), ("note", "notes"), ("group", "buddy_groups")):
            if kind not in kinds:
                continue
            only, ids = "group_id IS NULL" if kind == "task" else "1", ()
            if among:
                only, ids = f"{only} AND id IN ({among[0]})", among[1]
            for row in con.execute(f"SELECT * FROM {table} WHERE {only} ORDER BY created_at DESC LIMIT 2000", ids).fetchall():
                if time.monotonic() > end:
                    return
                title = folded(composed(row["title"]))
                texts = [(1, row["body"])] if kind == "note" else [
                    (item[0], item[2]) for item in self._messages(con, kind, row["id"], 0, 100_000)]
                for n, text in [(0, ""), *texts]:
                    whole = f"{title} {folded(composed(text))}"
                    if test(pattern.search(whole) for pattern in patterns):
                        yield kind, row["id"], n

    def _hit(self, kind: str, owner: str, places: list[int], words: list[str]) -> SearchHit | None:
        con = self.store._con()
        table = {"task": "tasks", "note": "notes", "group": "buddy_groups"}[kind]
        row = con.execute(f"SELECT * FROM {table} WHERE id=?", (owner,)).fetchone()
        if row is None:
            return None
        shown = []
        for n in sorted(places):
            if kind == "note":
                who, text, at, buddy = "note", row["body"], row["updated_at"], False
            else:
                found = self._messages(con, kind, owner, n - 1, 1)
                if not found or found[0][0] != n:
                    continue
                _, who, text, at, buddy = found[0]
            short, spots = excerpt(text, words)
            if spots:  # else only the title fits
                shown.append(SearchPlace(n, who, buddy, short, spots, at))
        title = composed(row["title"])
        return SearchHit(kind, owner, title, excerpt(title, words, whole=True)[1], shown, row["updated_at"],
                         parent_id=row["parent_id"] if kind == "task" else None)


def excerpt(text: str, words: list[str], whole: bool = False) -> tuple[str, list[list[int]]]:
    """The part of a text around the first word that was found, in one line, and where the words are in it."""
    text = composed(text)
    plain = folded(text)
    pattern = re.compile("|".join(map(_pattern, sorted(words, key=len, reverse=True))) or r"(?!)")
    first = pattern.search(plain)
    begin, end = (0, len(text)) if whole else (max(0, (first.start() if first else 0) - AROUND[0]), (first.start() if first else 0) + AROUND[1])
    if not whole and begin > 0:  # not in the middle of a word
        begin = next((place + 1 for place in range(begin, first.start()) if text[place].isspace()), begin) if first else begin
    short = re.sub(r"\s", " ", text[begin:end])
    lead, trail = "… " if begin > 0 else "", " …" if end < len(text) else ""
    spots = [[match.start() + len(lead), match.end() + len(lead)] for match in pattern.finditer(folded(short))]
    return f"{lead}{short}{trail}", spots
