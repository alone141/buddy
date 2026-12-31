"""What Buddy learned, on the page: only Save keeps something, and only exactly what was shown."""

from __future__ import annotations

import json
import threading
import unittest
from typing import Any

from buddy.policy import set_all_commands
from tests.test_page import WritingCase
from tests.test_web import Client, DemoCase


class LearnedApiTest(DemoCase):
    stage = "full"

    def setUp(self) -> None:
        super().setUp()
        self.client = Client(self.demo)
        self.fix, self.note = self.listed()

    def listed(self) -> list[dict[str, Any]]:
        status, found = self.client.get("suggestions")
        self.assertEqual(status, 200, found)
        return found["suggestions"]

    def skill(self) -> str:
        return self.demo.services["skills"].review("photo-names")[1]["SKILL.md"].replace("\r\n", "\n")

    def test_what_the_page_gets(self) -> None:
        task = self.demo.ids["report"]
        self.assertEqual((self.fix["kind"], self.note["kind"], self.fix["task"]["id"], self.fix["problem"]), ("fix", "note", task, None))
        self.assertIn("+Use `place-YYYY-MM-DD-number.jpg`. Never overwrite a photo. Show the plan", self.fix["change"]["text"])
        self.assertEqual((self.fix["evidence"], self.note["evidence"]), ("Show me the plan before you move anything.", ""))
        state = self.client.get("state")[1]
        self.assertEqual((state["suggestions"], state["learning"]), (2, True))
        self.assertEqual((self.client.get(f"tasks/{task}")[1]["suggestions"], self.client.get(f"tasks/{self.demo.ids['failed']}")[1]["suggestions"]), (2, 0))
        self.assertNotIn("Nine scans", str(state))
        self.assertEqual(self.client.post(f"tasks/{task}/delete")[0], 200)
        self.assertEqual((self.listed(), self.client.get("state")[1]["suggestions"]), ([], 0))

    def test_only_what_was_shown_is_saved(self) -> None:
        set_all_commands(self.store, self.demo.audit, True, "page")
        place, form, before = f"suggestions/{self.note['id']}/save", self.note["form"], len(self.store.search_notes("", 100))
        for body in ({}, {"seen": None}, {"seen": {**form, "text": "something else"}}, {"seen": {}}):
            status, found = self.client.post(place, body)
            self.assertEqual((status, found["error"]["code"], found["error"]["now"]), (409, "changed_elsewhere", form), body)
        for more in ({"title": 5}, {"title": " "}, {"text": ""}, {"text": ["x"]}, {"title": "t" * 301}, {"buddy": "0" * 16}):
            self.assertEqual(self.client.post(place, {"seen": form, **more})[0], 400, more)
        self.assertEqual(Client(self.demo, sign_in=False).post(place, {"seen": form})[0], 401)
        self.assertEqual((len(self.store.search_notes("", 100)), len(self.listed())), (before, 2))
        status, made = self.client.post(place, {"seen": form, "text": "Ten scans"})
        self.assertEqual(status, 200, made)
        kept = self.store.get_note(made["note"])
        self.assertEqual((kept.title, kept.body, kept.task_id), (form["title"], "Ten scans", None))
        for action in ("save", "no"):
            status, found = self.client.post(f"suggestions/{self.note['id']}/{action}", {"seen": form})
            self.assertEqual((status, found["error"]["code"]), (409, "suggestion_gone"))

    def test_a_fix_names_the_skill_as_it_was_shown(self) -> None:
        place, form, old = f"suggestions/{self.fix['id']}/save", self.fix["form"], self.skill()
        for name, value in (("old", "Use"), ("skill", "weekly-report"), ("file", "x.md"), ("sha256", "0" * 64)):
            self.assertEqual(self.client.post(place, {"seen": form, name: value})[0], 400, name)
        library = self.demo.services["skills"]
        library.edit("photo-names", form["sha256"], {"SKILL.md": old + "\nGreet.\n"})
        status, found = self.client.post(place, {"seen": form})
        self.assertEqual((status, found["error"]["code"]), (409, "changed_elsewhere"))
        self.assertEqual(self.skill(), old + "\nGreet.\n")
        now, _ = self.listed()
        self.assertEqual(self.client.post(place, {"seen": now["form"]}), (200, {"skill": "photo-names"}))
        self.assertIn("Never overwrite a photo. Show the plan before you rename anything.\n\nGreet.", self.skill())
        self.assertEqual((library.get("photo-names").state, library.versions("photo-names")[0].how), ("approved", "suggested"))

    def test_a_fix_that_no_longer_fits_can_only_be_refused(self) -> None:
        self.demo.services["skills"].edit("photo-names", self.fix["form"]["sha256"], {"SKILL.md": "Something else.\n"})
        now, _ = self.listed()
        self.assertIn("was not found", now["problem"])
        self.assertEqual(self.client.post(f"suggestions/{now['id']}/save", {"seen": now["form"]})[0], 409)
        self.assertEqual(self.skill(), "Something else.\n")
        lines = [json.loads(line) for path in sorted((self.demo.config.data_dir / "audit").glob("*.jsonl")) for line in path.read_text("utf-8").splitlines()]
        self.assertEqual([line["fields"]["action"] for line in lines if line["kind"] == "learning"], ["saved", "not applied"], "the log must not claim what did not happen")
        self.assertEqual(self.client.post(f"suggestions/{now['id']}/no")[0], 200)
        self.assertEqual([item["id"] for item in self.listed()], [self.note["id"]])

    def test_two_windows_at_once_save_it_once(self) -> None:
        clients, found = [Client(self.demo) for _ in range(4)], []
        before = len(self.store.search_notes("", 100))
        threads = [threading.Thread(target=lambda one=one: found.append(one.post(f"suggestions/{self.note['id']}/save", {"seen": self.note["form"]})[0])) for one in clients]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual((sorted(found), len(self.store.search_notes("", 100))), ([200, 409, 409, 409], before + 1))

    def test_the_switch(self) -> None:
        self.assertEqual(self.client.post("settings/learning", {"on": "no"})[0], 400)
        for on in (False, True):
            self.assertEqual(self.client.post("settings/learning", {"on": on}), (200, {"on": on}))
            self.assertEqual((self.client.get("state")[1]["learning"], self.store.learning()["on"]), (on, on))


class LearnedPageTest(WritingCase):
    def test_reading_saving_and_refusing(self) -> None:
        task = self.demo.ids["report"]
        found = self.write(f"""
await show("tasks/{task}", "Two things to decide first"); const out = {{ line: root.querySelector(".quiet-line").shown }};
out.badge = root.all("A").filter((x) => x.attrs["data-name"] === "skills")[0].attrs["aria-label"]; await show("skills", "Buddy learned something: 2 suggestions");
await show("learned", "Scans without a date"); const cards = () => root.querySelectorAll(".suggestion"); root.querySelector(".diff-file").dispatchEvent({{ type: "toggle" }}); out.cards = cards().map((x) => x.shown); await sleep(700);
const button = (card, words) => card.all("BUTTON").find((x) => x.shown.trim() === words); button(cards()[0], "Save").click(); out.early = cards().length;
await until(() => cards().length === 1 && document.activeElement?.nodeName === "H1", "saved"); out.focus = document.activeElement?.nodeName; button(cards()[0], "No").click(); await sleep(300); out.tooSoon = cards().length;
await sleep(700); button(cards()[0], "No").click(); await until(() => root.shown.includes("Nothing to decide"), "empty"); out.empty = root.querySelector("main").shown; say(out);""")
        self.assertIn("Buddy learned something here: 2 suggestions", found["line"])
        self.assertIn("3", found["badge"], "one skill to review and two suggestions")
        fix, note = found["cards"]
        for words in ("A change to a skill", "photo-names/SKILL.md", "From your words", "Show me the plan before you move anything.", "You asked for the plan first", "Show the plan before you rename anything."):
            self.assertIn(words, fix)
        for words in ("A note", "Scans without a date", "Nine scans have no date", "From Buddy's own work, check it", "Every task can read this note."):
            self.assertIn(words, note)
        self.assertNotIn("From your words", note)
        self.assertEqual((found["focus"], found["tooSoon"]), ("H1", 1), "a second click in the same moment does not decide about the next one")
        self.assertIn("When Buddy finds something worth keeping", found["empty"])
        self.assertIn("Show the plan", self.demo.services["skills"].review("photo-names")[1]["SKILL.md"])
        self.assertNotIn("Scans without a date", [note.title for note in self.demo.store.search_notes("", 100)])

    def test_editing_and_a_skill_that_changed_meanwhile(self) -> None:
        found = self.write("""
await show("learned", "Scans without a date"); await sleep(700); const cards = () => root.querySelectorAll(".suggestion"); const out = {};
const button = (words) => cards()[0].all("BUTTON").find((x) => x.shown.trim() === words); button("Edit").click(); const area = () => cards()[0].querySelector("textarea"); out.first = area().value;
area().value = "Never overwrite a photo. Ask first."; area().dispatchEvent({ type: "input" }); const now = await net.get("skills/photo-names");
await net.post("skills/photo-names/edit", { name: "photo-names", sha256: now.sha256, files: { "SKILL.md": `${now.files["SKILL.md"]}Greet.\n` } }); await sleep(600); out.kept = area()?.value;
cards()[0].querySelector("form").dispatchEvent({ type: "submit", preventDefault() {} }); await until(() => cards()[0].shown.includes("nothing was saved"), "told"); out.after = area().value;
cards()[0].querySelector("form").dispatchEvent({ type: "submit", preventDefault() {} }); await until(() => cards().length === 1, "saved"); say(out);""")
        self.assertEqual(found, {"first": "Never overwrite a photo. Show the plan before you rename anything.", "kept": "Never overwrite a photo. Ask first.", "after": "Never overwrite a photo. Ask first."})
        text = self.demo.services["skills"].review("photo-names")[1]["SKILL.md"]
        self.assertTrue(text.endswith("Never overwrite a photo. Ask first.\nGreet.\n"), text)

    def test_the_switch_in_settings(self) -> None:
        found = self.write("""
await show("settings/learning", "Learn from finished work"); const input = root.querySelector("#set-learning input"); const out = { on: input.checked, text: root.querySelector("#set-learning").shown };
input.checked = false; input.dispatchEvent({ type: "change" }); await until(() => !input.disabled, "saved"); await show("learned", "What Buddy learned"); say(out);""")
        self.assertTrue(found["on"])
        for words in ("At most 10 times a day", "to the model once more", "You decide about each suggestion"):
            self.assertIn(words, found["text"])
        self.assertFalse(self.demo.store.learning()["on"])


if __name__ == "__main__":
    unittest.main()
