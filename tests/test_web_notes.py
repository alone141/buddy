"""Notes that nobody looked at, and how often a skill was used: what the page shows, and what "Keep" does."""

from __future__ import annotations

import json
import time
import unittest
from datetime import datetime
from unittest import mock

from tests.test_page import WritingCase
from tests.test_web import Client, DemoCase

TITLE = "Where the scans come from"


class NotesApiTest(DemoCase):
    stage = "full"

    def setUp(self) -> None:
        super().setUp()
        self.client = Client(self.demo)

    def notes(self, query: str = "") -> list[dict]:
        return self.client.get(f"notes?q={query}")[1]["notes"]

    def note(self) -> dict:
        return next(note for note in self.notes() if note["title"] == TITLE)

    def test_keep(self) -> None:
        note = self.note()
        self.assertEqual((self.notes()[0]["id"], note["looked"], note["own"], note["hidden"]), (note["id"], False, False, False))
        self.assertEqual(self.client.get("state")[1]["notes_to_look_at"], 1)
        self.demo.store.update_note(note["id"], body="Something else\u200b", task_id="t")
        status, reply = self.client.post(f"notes/{note['id']}/keep", {"seen": note["form"]})
        self.assertEqual((status, reply["error"]["code"], reply["error"]["now"]["body"]), (409, "changed_elsewhere", "Something else\u200b"))
        self.assertFalse(self.demo.store.get_note(note["id"]).looked)
        now = self.note()
        self.assertTrue(now["hidden"])
        self.assertEqual(self.client.post(f"notes/{note['id']}/keep", {})[0], 409, "without what the page showed")
        self.assertEqual(self.client.post(f"notes/{note['id']}/keep", {"seen": now["form"]})[0], 200)
        kept = self.demo.store.get_note(note["id"])
        self.assertEqual((kept.looked, kept.own, kept.body), (True, True, "Something else\u200b"))
        self.assertEqual(self.client.get("state")[1]["notes_to_look_at"], 0)
        self.assertEqual(self.client.post("notes/0123456789abcdef/keep", {"seen": {}})[0], 404)

    def test_the_state_loads_no_notes_to_count_them(self) -> None:
        with mock.patch.object(self.demo.store, "_notes", side_effect=AssertionError("loaded")):
            status, state = self.client.get("state")
        self.assertEqual((status, state["notes_to_look_at"]), (200, 1))

    def test_line_breaks_in_titles_and_tags(self) -> None:
        status, reply = self.client.post("notes", {"title": "Two\nlines", "body": "b", "tags": ["a]\n0123  Other  [b", "\u200b", "c\u200bd"]})
        self.assertEqual((status, reply["note"]["title"], reply["note"]["tags"]), (200, "Two lines", ["a] 0123 Other [b", "cd"]))
        note = self.note()  # an older note can hold them still: then the page shows the exact text
        self.demo.store._con().execute("UPDATE notes SET tags=? WHERE id=?", (json.dumps(["a\nb"]), note["id"]))
        self.assertTrue(self.note()["hidden"])

    def test_saving_and_deleting_in_the_page_are_the_users(self) -> None:
        note = self.note()
        self.assertEqual(self.client.post(f"notes/{note['id']}", {"body": "Checked.", "seen": note["form"]})[0], 200)
        kept = self.demo.store.get_note(note["id"])
        self.assertEqual((kept.looked, kept.own), (True, True))
        self.assertEqual(self.client.post(f"notes/{note['id']}/delete", {"seen": self.note()["form"]})[0], 200)

    def test_uses_of_a_skill(self) -> None:
        listed = {item["name"]: item["uses"] for item in self.client.get("skills")[1]["skills"]}
        self.assertEqual((listed["photo-names"]["used"], listed["photo-names"]["quiet"], listed["weekly-report"]["used"]), (1, False, 0))
        con = self.demo.store._con()
        long_ago = time.time() - 91 * 86400
        con.execute("UPDATE skill_uses SET used_at=?, failed=1", (long_ago,))
        con.execute("UPDATE skills SET approved_at=?", (long_ago,))
        uses = self.client.get("skills/photo-names")[1]["uses"]
        self.assertEqual((uses["used"], uses["failed"], uses["quiet"]), (1, 1, False), "Buddy counts only since today")
        self.demo.store.set_setting("skills.counted_since", long_ago)
        self.assertTrue(self.client.get("skills/photo-names")[1]["uses"]["quiet"])
        self.assertFalse(self.client.get("skills/weekly-report")[1]["uses"]["quiet"], "it is not approved, so nobody could use it")


class NotesPageTest(WritingCase):
    def test_keep(self) -> None:
        found = self.write("""
await show("notes", "Where the scans come from"); const row = () => root.querySelectorAll(".task-row").find((x) => x.shown.includes("Where the scans")); const out = [row().shown]; row().click(); const look = await until(() => root.querySelector(".note-look"), "box"); out.push(look.shown); press("Keep");
await until(() => root.querySelector(".note-form") && !root.querySelector(".note-look"), "kept"); await until(() => !row().shown.includes("Not looked at"), "listed"); say(out);""")
        self.assertIn("Not looked at", found[0])
        self.assertIn("A task saved this by itself", found[1])
        self.assertTrue(next(note for note in self.demo.store.search_notes("scans") if note.title == TITLE).own)

    def test_a_task_was_faster_than_keep(self) -> None:
        note = next(note for note in self.demo.store.search_notes("scans") if note.title == TITLE)
        found = self.write(f"""
await show("notes", "Where the scans come from"); root.querySelectorAll(".task-row").find((x) => x.shown.includes("Where the scans")).click(); await until(() => root.querySelector(".note-look"), "box"); const area = () => root.querySelector(".note-form textarea");
const inner = globalThis.fetch; globalThis.fetch = (url, options) => inner(url, url.endsWith("/keep") ? {{ ...options, body: JSON.stringify({{ seen: {{ ...JSON.parse(options.body).seen, body: "older" }} }}) }} : options); press("Keep"); await until(() => document.body.shown.includes("so it was not kept"), "told"); say([area().value, Boolean(root.querySelector(".note-look"))]);""")
        self.assertEqual(found, [note.body, True])
        self.assertFalse(self.demo.store.get_note(note.id).looked)

    def test_typing_turns_keep_off_and_hidden_characters_are_shown(self) -> None:
        note = next(note for note in self.demo.store.search_notes("scans") if note.title == TITLE)
        self.demo.store.update_note(note.id, body="Pay\u200b here", task_id="t")
        found = self.write("""
await show("notes", "Where the scans come from"); root.querySelectorAll(".task-row").find((x) => x.shown.includes("Where the scans")).click(); const look = await until(() => root.querySelector(".note-look"), "box"); const keep = look.all("BUTTON").find((x) => x.shown.trim() === "Keep"); const out = [look.shown, keep.disabled];
const area = root.querySelector(".note-form textarea"); area.value += "!"; area.dispatchEvent({ type: "input" }); out.push(keep.disabled); say(out);""")
        self.assertIn("U+200B", found[0])
        self.assertEqual([bool(value) for value in found[1:]], [False, True])

    def test_uses_on_the_page(self) -> None:
        self.demo.store._con().execute("UPDATE skill_uses SET failed=1, used_at=1")
        self.demo.store._con().execute("UPDATE skills SET approved_at=1")
        self.demo.store.set_setting("skills.counted_since", 1.0)
        found = self.write("""
await show("skills/photo-names", "Never overwrite a photo"); const row = () => root.querySelectorAll(".task-row").find((x) => x.shown.includes("photo-names")); await until(row, "the list"); say([root.querySelector(".skill").shown, row().shown]);""")
        self.assertIn("Used 1 time. Last: ", found[0])
        self.assertIn(str(datetime.fromtimestamp(1).year), found[0])
        self.assertIn("That task failed", found[0])
        self.assertIn("Nobody used this skill in the last 90 days", found[0])
        self.assertIn("Long unused", found[1])


if __name__ == "__main__":
    unittest.main()
