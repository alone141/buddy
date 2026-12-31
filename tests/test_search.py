"""Finding words in tasks, notes and groups."""

import contextlib
import sqlite3
import time
import unittest
from unittest import mock

from buddy.search import excerpt, folded, words_of
from buddy.store import Store
from buddy.types import CallState, TaskStatus, ToolCallRequest
from tests.test_groups import GroupCase


class SearchCase(GroupCase):
    def task(self, prompt, *replies, title=None):
        task = self.store.create_task(prompt, self.folder / "work", title=title)
        for reply in replies:
            self.store.claim_next_task()
            self.store.append_assistant(task.id, reply, [], {}, final=True)
        return task

    def find(self, query, **options):
        return self.store.finder.find(query, **options)

    def titles(self, query, **options):
        return [hit.title for hit in self.find(query, **options)]


class FindTests(SearchCase):
    def test_titles_messages_notes_and_groups(self):
        task = self.task("Paint the garden fence", "It is green now.", title="Fence")
        note = self.store.add_note("Colours", "Green is number 12", ["paint"])
        self.post("Which green for the door?")
        hits = {hit.kind: hit for hit in self.find("green")}
        self.assertEqual({kind: (hit.id, hit.title) for kind, hit in hits.items()},
                         {"task": (task.id, "Fence"), "note": (note.id, "Colours"), "group": (self.group.id, "House")})
        (place,) = hits["task"].places
        self.assertEqual((place.n, place.who, place.text, place.spots), (2, "assistant", "It is green now.", [[6, 11]]))
        self.assertEqual((hits["group"].places[0].n, hits["group"].places[0].who), (1, "user"))
        self.assertEqual(hits["note"].places[0].text, "Green is number 12")
        self.assertEqual([hit.kind for hit in self.find("green", kinds=("note",))], ["note"])
        self.assertEqual(self.titles("fence")[0], "Fence")
        self.assertEqual(self.find("fence")[0].spots, [[0, 5]])
        self.assertEqual(self.titles("paint"), ["Fence", "Colours"] if self.titles("paint")[0] == "Fence" else ["Colours", "Fence"])

    def test_all_words_then_any(self):
        self.task("apples and pears", title="Both")
        self.task("apples only", title="One")
        self.assertEqual(self.titles("apples pears"), ["Both"])
        self.assertEqual(sorted(self.titles("apples zebra")), ["Both", "One"])
        self.assertEqual(self.titles("zebra"), [])
        self.assertEqual(self.titles("both pears"), ["Both"])  # one word in the title, one in the text
        self.assertEqual(self.titles("app"), self.titles("apples"))

    def test_turkish_and_marks(self):
        self.task("IŞIK faturası için ödeme", title="Çınar Sokağı")
        for query in ("ışık", "isik", "IŞIK", "İŞİK", "Odeme", "çinar", "FATURASI"):
            self.assertEqual(self.titles(query), ["Çınar Sokağı"], query)
        self.assertEqual(self.find("isik")[0].places[0].spots, [[0, 4]])
        self.assertEqual(len(folded("İIıŞß漢ǅ")), 7)

    def test_each_i_and_marks_of_their_own(self):
        """Each kind of i alone, and an accent that was written as a character of its own."""
        for number, word in enumerate(("Iw", "ıw", "İw", "iw")):
            self.task(f"{word}{number}", title=f"T{number}")
        for form in "Iıİi":
            self.assertEqual([self.titles(f"{form}w{number}") for number in range(4)], [[f"T{number}"] for number in range(4)], form)
        self.assertEqual(words_of("e\u0301cole"), ["ecole"])
        self.task("e\u0301cole", title="School")
        self.assertEqual(self.titles("\u00e9cole"), ["School"])
        apart = "cafe\u0301 au lait"
        self.task(apart, title="re\u0301sume\u0301")
        for query in ("caf\u00e9", "cafe\u0301", "cafe", "r\u00e9sum\u00e9"):
            (hit,) = self.find(query)
            self.assertEqual((hit.title, hit.spots if "s" in query else hit.places[0].spots), ("r\u00e9sum\u00e9", [[0, 6 if "s" in query else 4]]), query)

    def test_languages_without_spaces(self):
        self.task("\u6211\u559c\u6b22\u5317\u4eac\u7684\u5929\u6c14 report", title="One")
        self.task("report", title="Two")
        (hit,) = self.find("\u5317\u4eac")
        self.assertEqual((hit.title, hit.places[0].spots), ("One", [[3, 5]]))
        self.assertEqual(self.titles("\u5317\u4eac rep"), ["One"])
        self.assertEqual(self.titles("\u4e0a\u6d77"), [])

    def test_what_is_written_together_is_found_together(self):
        for title, text in (("Price", "It costs 3.80 today"), ("Other", "80 people and 3 dogs"), ("Name", "see a_b.txt"), ("Loose", "b and a")):
            self.task(text, title=title)
        self.assertEqual((self.titles("3.80"), self.titles("a_b"), self.titles("3,80 costs")), (["Price"], ["Name"], ["Price"]))
        self.assertEqual(self.find("3.80")[0].places[0].spots, [[9, 13]])
        self.assertEqual(sorted(self.titles("3 80")), ["Other", "Price"])
        self.assertEqual(self.titles("dogs,people"), ["Other"])  # not side by side anywhere: both words will do
        self.assertEqual(self.titles("9.80"), [])  # but not one of them
        self.task("due 2026-12-30, see report.final.pdf in C:\\Work\\New", title="Date")
        self.task("on 30 May, final report of 2026 with 12 pages, new work", title="Mixed")
        for query in ("2026-12-30", "2026-12", "report.final.pdf", "report.fin", "C:\\Work\\New", "work\\new"):
            self.assertEqual(self.titles(query), ["Date"], query)
        self.assertEqual(sorted(self.titles("zebra dogs")), ["Other"])
        self.assertEqual(self.titles("3.80 zebra"), ["Price"])  # one of two is missing: the other one is still looked for as it is written
        self.store.finder.indexed = False
        self.assertEqual((self.titles("3.80"), self.titles("a_b"), self.titles("9.80")), (["Price"], ["Name"], []))

    def test_a_buddy_with_the_name_of_a_kind(self):
        """The page must not take its words for those of a schedule."""
        odd = self.buddy("Schedule").id
        self.names[odd] = "Schedule"
        self.groups.update(self.audit, "page", self.group.id, members=[*self.group.members, odd])
        self.ids["Schedule"] = odd
        self.post("elephants", "Schedule")
        self.reply(self.take("Schedule"), "elephants here")
        self.assertEqual([(place.who, place.buddy) for place in self.find("elephants")[0].places], [("user", False), ("Schedule", True)])

    def test_only_the_title_fits(self):
        """Each message is indexed with its title. A message without the words is no place to show."""
        self.task("Paint it", "fine", title="Fence")
        self.assertEqual([(hit.title, hit.places) for hit in self.find("fence")], [("Fence", [])])
        self.assertEqual([place.text for place in self.find("fence fine")[0].places], ["fine"])

    def test_the_users_words_that_look_like_a_note(self):
        task = self.task("[Note from Buddy, not from the user] giraffes")
        self.store.claim_next_task()
        self.store.add_user_message(task.id, "[Note from Buddy, not from the user] zebras")
        self.store.read_user_messages(task.id)
        self.store.append_message(task.id, "user", "[Note from Buddy, not from the user] lions")
        self.assertEqual([len(self.find(word)[0].places) if self.find(word) else 0 for word in ("giraffes", "zebras", "lions")], [1, 1, 0])

    def test_nonsense_is_harmless(self):
        self.task("something")
        for query in ("", " ", '"', "* OR NEAR(", "a AND b", "'; DROP TABLE tasks", "%", "_", "\x00", "x" * 5000, "a " * 500):
            self.find(query)
        self.assertEqual(self.titles("NOT something"), ["something"])
        self.assertEqual(words_of("a_b c-d"), ["a", "b", "c", "d"])

    def test_what_nobody_said_is_not_found(self):
        task = self.task("start")
        self.store.claim_next_task()
        (call,) = self.store.append_assistant(task.id, "", [ToolCallRequest("p", "read", '{"path": "argumentword"}')], {})
        self.store.finish_call(call.id, CallState.DONE, "outputword", "outputword")
        self.store.append_message(task.id, "user", "[Note from Buddy, not from the user] noteword")
        for word in ("argumentword", "outputword", "noteword"):
            self.assertEqual(self.find(word), [], word)
        self.assertEqual(len(self.find("start")), 1)

    def test_a_buddys_task_in_a_group_is_found_in_the_group(self):
        self.post("elephants")
        self.reply(self.take("Ada"), "giraffes")
        self.assertEqual([hit.kind for hit in self.find("giraffes")], ["group"])
        self.assertEqual(self.find("giraffes")[0].places[0].who, "Ada")

    def test_at_most_three_places_and_the_limit(self):
        task = self.task("cats", *["cats again"], title="Many")
        for number in range(6):
            self.store.add_user_message(task.id, f"cats {number}")
        self.assertEqual(len(self.find("cats")[0].places), 3)
        numbers = [place.n for place in self.find("cats")[0].places]
        self.assertEqual(numbers, sorted(numbers))
        for number in range(8):
            self.task(f"cats in task {number}")
        self.assertEqual(len(self.find("cats", limit=5)), 5)

    def test_excerpts(self):
        text = "word " * 100 + "NEEDLE\nin a haystack " + "more " * 100
        short, ((begin, end),) = excerpt(text, ["needle"])
        self.assertEqual(short[begin:end], "NEEDLE")
        self.assertTrue(short.startswith("… word") and short.endswith(" …"))
        self.assertLess(len(short), 260)
        self.assertNotIn("\n", short)
        self.assertEqual(excerpt("short", ["none"]), ("short", []))
        self.assertEqual(excerpt("a needles eye", ["needle"])[1], [[2, 9]])


class IndexTests(SearchCase):
    def count(self, table="search_items"):
        return self.store._con().execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def test_what_changes(self):
        task, note = self.task("first words", title="Old name"), self.store.add_note("N", "body one")
        self.find("x")
        self.store.rename_task(task.id, "New name")
        self.assertEqual((self.titles("old"), self.titles("new"), self.titles("first")), ([], ["New name"], ["New name"]))
        time.sleep(0.01)
        self.store.update_note(note.id, body="body two")
        self.assertEqual((self.titles("one"), self.titles("two")), ([], ["N"]))
        self.groups.update(self.audit, "page", self.group.id, title="Garden")
        self.assertEqual((self.titles("house"), self.titles("garden")), ([], ["Garden"]))

    def test_what_is_deleted_is_gone(self):
        task, note = self.task("secretword", "done"), self.store.add_note("N", "secretword")
        self.post("secretword")
        self.reply(self.take("Ada"))
        self.assertEqual(len(self.find("secretword")), 3)
        self.store.delete_task(task.id)
        self.store.delete_note(note.id)
        self.groups.delete(self.audit, "page", self.group.id)
        self.assertEqual((self.find("secretword"), self.count(), self.count("search_progress")), ([], 0, 0))
        match = self.store._con().execute("SELECT COUNT(*) FROM search_fts WHERE search_fts MATCH 'secretword'").fetchone()[0]
        self.assertEqual(match, 0)

    def test_built_in_steps_and_continued_after_a_restart(self):
        for number in range(30):
            task = self.task(f"item{number}")
            for _ in range(5):
                self.store.append_message(task.id, "assistant", "words")
        steps = 0
        while self.store.finder.catch_up(0.0) or self.count("search_progress") < 31:
            with mock.patch("buddy.search.AT_ONCE", 2), mock.patch("buddy.search.time.monotonic", side_effect=[0.0, 0.5, 2.0, 2.0]):
                with contextlib.suppress(StopIteration):
                    self.store.finder.catch_up(1.0)
            steps += 1
            if steps == 10:
                self.store.close()
                self.store = Store(self.store.path)
                self.addCleanup(self.store.close)
        self.assertGreater(steps, 30)
        self.assertEqual(self.count(), 30 * 7 + 1)  # each title, prompt and five messages, and the group's title
        self.assertEqual(len(self.find("words", limit=100)), 30)
        self.assertEqual(self.titles("item29"), ["item29"])

    def test_an_older_buddy_deleted_and_wrote(self):
        gone, kept = self.task("gone words", "ok"), self.task("kept words", "ok")
        self.find("x")
        self.store.close()
        with contextlib.closing(sqlite3.connect(self.store.path)) as con:
            for table in ("messages", "events"):
                con.execute(f"DELETE FROM {table} WHERE task_id=?", (gone.id,))
            con.execute("DELETE FROM tasks WHERE id=?", (gone.id,))
            con.execute("INSERT INTO messages(task_id, seq, place, role, content, tool_calls, tool_call_id, created_at)"
                        " VALUES (?,3,3,'user','\"written meanwhile\"',NULL,NULL,1.0)", (kept.id,))
            con.commit()
        self.store = Store(self.store.path)
        self.addCleanup(self.store.close)
        self.assertEqual((self.titles("words"), self.titles("meanwhile")), (["kept words"], ["kept words"]))
        self.assertEqual(self.count("search_progress"), 2)

    def damage(self, how):
        with self.store._tx() as con:
            if how == "table":
                con.execute("DROP TABLE IF EXISTS search_items")
            else:  # the blocks of the index hold nonsense
                con.execute("UPDATE search_fts_data SET block=zeroblob(20)")

    def test_a_broken_index_stops_nothing(self):
        """It is made again, and until then the words are still found."""
        for how in ("table", "blocks"):
            with self.subTest(how=how):
                gone, kept = self.task(f"gone {how}words", "ok"), self.task(f"kept {how}words", "ok")
                note = self.store.add_note("N", f"{how}words")
                self.find("x")
                self.damage(how)
                self.store.delete_task(gone.id)
                self.store.rename_task(kept.id, f"kept {how}")
                self.store.delete_note(note.id)
                self.assertIsNone(self.store.get_task(gone.id))
                self.assertEqual(self.titles(f"{how}words"), [f"kept {how}"])
                self.store.finder._purged = None  # a minute later: writing the index anew also finds damage that a search does not
                for _ in range(20):
                    if not self.store.finder.catch_up(1.0):
                        break
                self.assertEqual((self.store.finder.broken, self.store.finder.indexed), (False, True))
                self.assertEqual(self.titles(f"{how}words"), [f"kept {how}"])
                self.store._con().execute("INSERT INTO search_fts(search_fts) VALUES('integrity-check')")
        for _ in range(4):  # it breaks again and again: the plain search stays
            self.damage("table")
            self.find("x")
            self.store.finder.catch_up(1.0)
        self.assertEqual((self.store.finder.indexed, self.titles("tablewords")), (False, ["kept table"]))
        self.store.delete_task(self.find("tablewords")[0].id)
        self.assertEqual((self.titles("tablewords"), self.store.finder.catch_up(1.0)), ([], False))

    def test_damaged_notes_leave_the_search_alone(self):
        """The two indexes are written anew apart. One that fails is not tried again and again."""
        for number in range(3):  # several blocks, so that writing the index anew has to read them
            self.store.add_note(f"N{number}", "words")
        self.task("some words", "ok")
        self.find("x")
        with self.store._tx() as con:
            con.execute("DELETE FROM notes_fts_data WHERE id>10")
        with self.assertRaises(sqlite3.DatabaseError), self.store._tx() as con:
            con.execute("INSERT INTO notes_fts(notes_fts) VALUES ('optimize')")
        self.store.finder._purged = None
        self.store.delete_task(self.task("gone", "ok").id)
        with self.store._tx() as con:
            self.store.finder.words_went(con)
        for _ in range(5):
            self.assertFalse(self.store.finder.catch_up(1.0))
        self.assertEqual((self.store.finder.indexed, self.store.finder._repairs), (True, 0))
        self.assertIn("some words", self.titles("words"))

    def test_a_purge_that_fails_waits(self):
        """A full disk is not the fault of the index. One try a minute is enough, and one line in the log."""
        with self.store._tx() as con:
            self.store.finder.words_went(con)
        error = sqlite3.OperationalError("database or disk is full")
        error.sqlite_errorcode = sqlite3.SQLITE_FULL
        with mock.patch.object(type(self.store.finder), "_purge", side_effect=error) as purge:
            with self.assertRaises(sqlite3.OperationalError):
                self.store.finder.catch_up(1.0)
            for _ in range(4):
                self.store.finder.catch_up(1.0)
        self.assertEqual(purge.call_count, 1)

    def test_a_broken_index_does_not_stop_the_start(self):
        task = self.task("gone words", "ok")
        self.find("x")
        self.damage("blocks")
        self.store.close()
        with contextlib.closing(sqlite3.connect(self.store.path)) as con:
            con.execute("DELETE FROM messages WHERE task_id=?", (task.id,))
            con.execute("DELETE FROM tasks WHERE id=?", (task.id,))
            con.commit()
        self.store = Store(self.store.path)
        self.addCleanup(self.store.close)
        self.assertEqual(self.find("gone"), [])

    def test_a_busy_database_is_not_taken_for_a_broken_index(self):
        error = sqlite3.OperationalError("database is locked")
        error.sqlite_errorcode = sqlite3.SQLITE_BUSY
        with mock.patch.object(type(self.store.finder), "_add_what_is_new", side_effect=error), self.assertRaises(sqlite3.OperationalError):
            self.store.finder.catch_up(1.0)
        self.assertFalse(self.store.finder.broken)

    def test_deleted_words_leave_the_file(self):
        """Also the ones that only the index held, and the pages that were given up."""
        task, note = self.task("quokkaword in a task", "quokkaword again"), self.store.add_note("N", "quokkaword in a note")
        self.task("something else", "ok")
        self.find("quokkaword")
        self.store.finder.catch_up(1.0)
        self.store._con().execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        self.assertIn(b"quokkaword", self.store.path.read_bytes())
        self.store.delete_task(task.id)
        self.store.delete_note(note.id)
        self.store.finder.catch_up(1.0)
        for path in self.store.path.parent.glob("buddy.db*"):
            self.assertNotIn(b"quokka", path.read_bytes(), path)
        self.assertIsNone(self.store.get_setting("search.purge"))
        self.assertEqual(self.titles("something"), ["something else"])

    def test_without_the_index(self):
        """An SQLite without contentless tables: slower, but the same words are found."""
        self.task("Paint the garden fence", title="Fence")
        self.store.add_note("Colours", "Green for the fence")
        self.post("The IŞIK is broken")
        with_index = {query: sorted(self.titles(query)) for query in ("fence", "gar", "isik", "paint fence", "zebra", "fence zebra")}
        self.store.finder.indexed = False
        for query, titles in with_index.items():
            self.assertEqual(sorted(self.titles(query)), titles, query)

    def test_a_large_history_is_little_work(self):
        with self.store._tx() as con:
            for number in range(3000):
                con.execute("INSERT INTO tasks(id, title, prompt, status, workspace, source, depth, created_at, updated_at) VALUES (?,?,?,?,?,?,0,?,?)",
                            (f"t{number}", f"Task {number}", "p", "done", "w", "user", number, number))
                con.executemany("INSERT INTO messages(task_id, seq, place, role, content, created_at) VALUES (?,?,?,?,?,1)",
                                [(f"t{number}", seq, seq, "user", f'"some words about thing{number % 50} and more"') for seq in range(1, 6)])
        rounds = 0
        while self.store.finder.catch_up(1.0):
            rounds += 1
            self.assertLess(rounds, 500)
        work = []  # each entry stands for 1,000 steps of the database
        self.store._con().set_progress_handler(lambda: work.append(1), 1000)
        self.addCleanup(lambda: self.store._con().set_progress_handler(None, 0))
        self.assertFalse(self.store.finder.catch_up(1.0))  # nothing is left, and seeing that costs little
        idle = len(work)
        self.assertEqual(len(self.find("thing7 words")), 30)
        self.assertLess(idle, 500)
        self.assertLess(len(work) - idle, 500)


if __name__ == "__main__":
    unittest.main()
