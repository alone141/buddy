"""Groups and Buddies on the page: its own scripts against the real server and the real core. Only the model is missing."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from buddy.types import ApprovalKind, Risk, TaskStatus
from tests import web_demo
from tests.test_page import PageCase, WritingCase

MEMBERS = """const { mentioned } = await import("./mention.js"); const members = ["Ada", "Ada Lou", "Işıl", "Can"].map((name) => ({ name })); const names = (found) => found === "everyone" ? found : found.map((one) => one.name);"""


class MentionTest(PageCase):
    CASES = {"@Ada look": ["Ada"], "@ada, @CAN": ["Ada", "Can"], "@Ada Lou please": ["Ada Lou"], "@Adam": [], "mail ada@Can.example": [], "@IŞIL and @işil": ["Işıl"],
             "nobody": [], "@": [], "(@Can)": ["Can"], "@Can @Can": ["Can"], "@Can.": ["Can"], "@Can's list": ["Can"], "@Can_": [], "@Can-": ["Can"], "@@Can": ["Can"],
             "@everyone": "everyone", "@Everyone, now": "everyone", "@everyones": [], "@herkes baksın": "everyone", "a@everyone": [], "@Ada\nLou": ["Ada"], "@ada_lou": ["Ada Lou"], "x @Işıl? @Ada!": ["Işıl", "Ada"]}

    def test_the_page_and_the_core_mean_the_same(self) -> None:
        found = self.run_script(f"{MEMBERS} say({json.dumps(list(self.CASES))}.map((words) => names(mentioned(words, members))));")
        page = {words: sorted(one) if isinstance(one, list) else one for words, one in zip(self.CASES, found)}
        with tempfile.TemporaryDirectory(prefix="buddy-web-", ignore_cleanup_errors=True) as folder:
            demo = web_demo.Demo(Path(folder) / "demo", "empty")
            try:
                groups, log = demo.store.groups, demo.audit
                ids = {name: groups.create_buddy(log, "test", name=name).id for name in ("Ada", "Ada Lou", "Işıl", "Can")}
                group = groups.create(log, "test", title="x", folder="C:\\Work", members=list(ids.values()), lead=ids["Ada"])
                core = {words: sorted(name for name, key in ids.items() if key in groups.mentioned(group, words)) for words in self.CASES}
            finally:
                demo.close()
        core = {words: "everyone" if len(names) == 4 else names for words, names in core.items()}
        self.assertEqual(page, core)
        self.assertEqual(page, {words: sorted(names) if isinstance(names, list) else names for words, names in self.CASES.items()})


class GroupTest(WritingCase):
    groups = True

    def setUp(self) -> None:
        super().setUp()
        self.ids = self.demo.people
        self.core = self.demo.store.groups

    def text(self, body: str) -> object:
        return self.write("""
const keys = (...all) => { for (const key of all) box().dispatchEvent({ type: "keydown", key, preventDefault() {}, stopPropagation() {} }); };
const width = (wide) => { globalThis.matchMedia = (query) => ({ matches: query.includes("max-width") ? !wide : wide }); }; width(true);
const spoken = () => root.querySelectorAll(".spoken");
""" + body)

    def test_the_chat(self) -> None:
        found = self.text(f"""
await show("groups/{self.ids["spring"]}", "The draft is in"); say({{ shown: root.querySelector(".pane").shown, speakers: spoken().map((x) => x.attrs["aria-label"]), colours: spoken().map((x) => x.querySelector(".face").dataset.colour), list: root.querySelector(".list-body").shown }});""")
        self.assertEqual((found["speakers"], found["colours"]), (["Ada", "Ada", "Can", "Ada"], ["blue", "blue", "violet", "blue"]))
        for words in ("to Can", "6 steps, 1 with a problem", "1 step", "Ada wants to run a program", "Read plan of the new beds", "13,680 tokens", "Stop this group", "3 Buddies"):
            self.assertIn(words, found["shown"])
        self.assertIn("Limit reached", found["list"])

    def test_on_a_phone_those_at_work_share_a_line(self) -> None:
        self.demo.runner.post_to_group(self.ids["spring"], "@Can look at it again")
        found = self.text(f"""
width(false); await show("groups/{self.ids["spring"]}", "The draft is in"); const work = root.querySelector(".at-work"); const out = [work.nodeName, work.shown.trim()]; work.open = true; out.push(work.shown); say(out);""")
        self.assertEqual(found[:2], ["DETAILS", "Işıl Öztürk-Garden_and_Tools is working"], "the one that is only next is not named as working")
        self.assertIn("Can is next", found[2])

    def test_steps_are_folded_and_the_same_as_in_a_task(self) -> None:
        found = self.text(f"""
await show("groups/{self.ids["spring"]}", "The draft is in"); const steps = () => spoken()[1].querySelectorAll(".step").length; const out = [steps()]; spoken()[1].querySelector(".fold").click(); await until(steps, "steps"); out.push(steps());
spoken()[1].querySelector(".fold").click(); await sleep(50); out.push(steps()); say(out);""")
        self.assertEqual(found, [0, 6, 0])

    def test_naming_somebody_with_the_keyboard(self) -> None:
        """Enter picks from the list first. Only the next one sends."""
        found = self.text(f"""
await show("groups/{self.ids["spring"]}", "The draft is in"); const goes = () => root.querySelector(".goes-to").shown; const list = () => root.querySelector(".mentions"); const out = {{ first: goes() }};
type("Thanks. @"); box().selectionStart = 9; box().dispatchEvent({{ type: "input" }}); out.open = !list().hidden; keys("ArrowDown", "Enter"); out.typed = box().value; out.goes = goes(); out.closed = list().hidden; await sleep(1200); out.sent = root.querySelectorAll(".user").length;
keys("Enter"); await until(() => root.querySelectorAll(".user").length > 1, "sent"); out.after = box().value; say(out);""")
        self.assertEqual((found["open"], found["typed"], found["closed"], found["sent"], found["after"]), (True, "Thanks. @Can ", True, 1, ""))
        self.assertIn("Without a name, Ada answers.", found["first"])
        self.assertIn("Goes to Can.", found["goes"])
        self.assertIn("does not answer the request above", found["goes"])
        message = self.core.messages(self.ids["spring"])[-1]
        self.assertEqual((message.text, message.to), ("Thanks. @Can", [self.ids["can"]]), "the page and the core understand the same name")

    def test_the_limit(self) -> None:
        found = self.text(f"""
await show("groups/{self.ids["lake"]}", "The Buddies have written 2 messages since you last wrote"); press("Continue"); await until(() => !root.querySelector(".pane").shown.includes("2 messages"), "on"); say(root.querySelector(".chip").shown);""")
        self.assertEqual((found, self.core.get(self.ids["lake"]).state), ("Working", "active"))

    def test_stopping_needs_no_question(self) -> None:
        found = self.text(f"""
await show("groups/{self.ids["spring"]}", "The draft is in"); press("Stop this group"); await until(() => root.querySelector(".pane").shown.includes("This group was stopped"), "stopped"); say(document.body.all("DIALOG").filter((x) => x.open).length);""")
        self.assertEqual((found, self.core.get(self.ids["spring"]).state), (0, "stopped"))

    def test_a_new_group(self) -> None:
        found = self.text("""
await show("groups", "Pick a group"); press("New group"); const dialog = await until(() => document.body.all("DIALOG").find((x) => x.open), "dialog"); const save = dialog.all("BUTTON").find((x) => x.shown.trim() === "Save"); const out = [save.disabled];
const tick = (n) => { const input = dialog.querySelectorAll(".people li")[n].all("INPUT")[0]; input.checked = true; input.dispatchEvent({ type: "change" }); }; tick(0); out.push(save.disabled); tick(1); out.push(save.disabled);
dialog.all("FORM")[0].dispatchEvent({ type: "submit", preventDefault() {} }); await until(() => location.hash.length > 15, "made"); say(out);""")
        self.assertEqual(found, [True, True, False], "two are needed")
        made, = [group for group in self.core.list() if group.id not in self.ids.values()]
        self.assertEqual((made.members, made.lead, made.title, made.message_limit), ([self.ids["ada"], self.ids["can"]], self.ids["ada"], "Ada, Can", 20))

    def test_the_name_on_a_card_and_its_group(self) -> None:
        found = self.text("""await show("needs", "Ada wants to run a program"); const link = root.querySelectorAll(".ask-task").find((x) => x.shown.includes("Spring report")); say([link.attrs.href, root.shown.includes("Buddy wants to change something")]);""")
        self.assertEqual(found, [f"#/groups/{self.ids["spring"]}", True], "an ordinary task still says Buddy")

    def test_a_schedule_for_a_group_and_its_words_in_the_chat(self) -> None:
        self.text(f"""
await show("schedules", "Morning summary"); press("New schedule"); const dialog = await until(() => document.body.all("DIALOG").find((x) => x.open), "dialog"); const pick = dialog.all("SELECT").find((x) => x.shown.includes("Group: Trip to the lake"));
pick.value = pick.all("OPTION").find((x) => x.shown.includes("Trip to the lake")).value; pick.dispatchEvent({{ type: "change" }}); dialog.all("TEXTAREA")[0].value = "Any news?"; dialog.all("FORM")[0].dispatchEvent({{ type: "submit", preventDefault() {{}} }}); await until(() => !dialog.open, "saved"); say(1);""")
        item, = [one for one in self.demo.store.list_schedules() if one.group_id]
        self.assertEqual((item.group_id, item.prompt), (self.ids["lake"], "Any news?"))
        self.demo.store.update_schedule(item.id, next_run_at=1.0)
        self.demo.store.fire_schedule(item.id, None)
        found = self.text(f"""await show("groups/{self.ids["lake"]}", "Any news?"); const said = await until(() => root.querySelectorAll(".user").at(-1), "chat"); say(said.shown);""")
        self.assertIn("From your schedule", found)

    def test_a_note_for_one_buddy(self) -> None:
        self.text("""
await show("notes", "Garden beds"); root.querySelectorAll(".task-row").find((x) => x.shown.includes("Garden beds")).click(); const form = await until(() => root.querySelector(".note-form"), "form"); const pick = form.all("SELECT")[0];
pick.value = pick.all("OPTION").find((x) => x.shown.trim() === "Can").value; pick.dispatchEvent({ type: "change" }); form.dispatchEvent({ type: "submit", preventDefault() {} }); await until(() => root.querySelector(".list-body").shown.includes("Can"), "saved"); say(1);""")
        self.assertEqual([note.title for note in self.demo.store.search_notes("", 50) if note.buddy_id == self.ids["can"]], ["Garden beds"])

    def test_the_card_for_a_suggested_buddy(self) -> None:
        store = self.demo.store
        task = next(item for item in store.list_tasks(TaskStatus.RUNNING) if item.group_id is None)
        call, = web_demo.Story(store, str(self.work)).ask(task, "", ("suggest_buddy", {"name": "Deniz"}))
        store.create_approval(task.id, call.id, ApprovalKind.ACTION, "Make a new Buddy: Deniz", "Name: Deniz\nIts job: You draw.", [], risk=Risk.CONTROL)
        found = self.text("""await show("needs", "Buddy suggests a new Buddy"); say(root.shown);""")
        for words in ("Its job: You draw.", "Make this Buddy"):
            self.assertIn(words, found)

    def test_tasks_of_a_group_are_not_among_the_tasks(self) -> None:
        found = self.text("""await show("tasks", "Plan the trip to the lake"); await sleep(300); say(root.querySelector(".list-body").shown);""")
        self.assertNotIn("Spring report", found)
        self.assertIn("Plan the trip to the lake", found)

    def test_a_task_for_one_buddy(self) -> None:
        found = self.text("""await show("tasks/new", "What should Buddy do?"); const pick = document.getElementById("new-buddy"); const out = pick.all("OPTION").map((x) => x.shown.trim()); pick.value = pick.all("OPTION")[2].attrs.value ?? pick.all("OPTION")[2].value;
let sent = null; const inner = globalThis.fetch; globalThis.fetch = (url, options) => { if (url === "/api/tasks") sent = JSON.parse(options.body); return inner(url, options); }; type("Check the list"); press("Start"); await until(() => /^#.tasks.[0-9a-f]{16}$/.test(location.hash), "the new task"); say([out, sent.buddy]);""")
        self.assertEqual(found, [["Buddy", "Ada", "Can", "Işıl Öztürk-Garden_and_Tools"], self.ids["can"]])
        self.assertEqual([task.prompt for task in self.demo.store.list_tasks() if task.buddy_id == self.ids["can"] and not task.group_id], ["Check the list"])

    def test_no_choice_without_buddies(self) -> None:
        for key in ("spring", "lake", "old"):
            self.demo.runner.stop_group(self.ids[key])
        for task in self.demo.store.list_tasks(in_group=True):
            if not task.status.terminal:
                self.demo.store.set_task_status(task.id, TaskStatus.CANCELLED)
        for key in ("ada", "can", "isil"):
            self.core.delete_buddy(self.demo.audit, "test", self.ids[key])
        self.assertIsNone(self.text("""await show("tasks/new", "What should Buddy do?"); say(document.getElementById("new-buddy"));"""))

    def test_the_editor(self) -> None:
        found = self.text("""
await show("buddies", "You check what others wrote."); root.querySelectorAll('[data-focus="edit"]')[1].click(); const dialog = await until(() => document.body.all("DIALOG").find((x) => x.open), "dialog"); const out = {};
const note = () => dialog.querySelector(".cans .ask-warning").hidden; const toggles = dialog.querySelector(".cans").all("INPUT"); out.before = note(); toggles[2].checked = true; toggles[2].dispatchEvent({ type: "change" }); out.after = note();
dialog.all("FORM")[0].dispatchEvent({ type: "submit", preventDefault() {} }); await until(() => !dialog.open, "saved"); say(out);""")
        self.assertEqual(found, {"before": True, "after": False}, "with commands it can also change files")
        self.assertEqual(self.core.get_buddy(self.ids["can"]).can, ["files", "commands"])

    def test_text_in_the_editor_is_not_lost(self) -> None:
        """M3: a question before closing, and it goes along at a restart."""
        self.quiet()
        for group in self.core.list():
            self.demo.runner.stop_group(group.id)
        opened = """const editor = () => document.body.all("DIALOG").find((x) => x.open && x.shown.includes("Its job")); const job = () => editor().all("TEXTAREA")[0];
await show("buddies", "You check what others wrote."); """
        went = self.text(opened + """
root.querySelectorAll('[data-focus="edit"]')[1].click(); await until(editor, "editor"); job().value = "Half a thought"; job().dispatchEvent({ type: "input" }); const mine = editor(); mine.dispatchEvent({ type: "cancel", cancelable: true, preventDefault() {} });
const ask = await until(() => document.body.all("DIALOG").find((x) => x.open && x !== mine), "question"); ask.all("BUTTON").find((x) => x.shown.trim() === "Cancel").click(); await sleep(50); if (!mine.open) throw new Error("closed");
mine.dispatchEvent({ type: "cancel", cancelable: false, preventDefault() {} }); mine.close(); const again = await until(() => document.body.all("DIALOG").find((x) => x.open && x !== mine), "question after a second Escape"); again.all("BUTTON").find((x) => x.shown.trim() === "Cancel").click(); await sleep(50); if (!mine.open || document.body.all("DIALOG").length !== 1) throw new Error("closed by the second Escape");
const key = { type: "keydown", key: "Escape", preventDefault() { this.defaultPrevented = true; } }; mine.dispatchEvent(key); const third = await until(() => document.body.all("DIALOG").find((x) => x.open && x !== mine), "question after the key"); if (!key.defaultPrevented) throw new Error("the browser would close both"); third.dispatchEvent({ ...key, defaultPrevented: false }); await sleep(50); if (!mine.open || third.open) throw new Error("only the question closes"); restart(); say(await until(() => location.went, "gone"));""")
        found = self.write(opened + """
await until(editor, "editor again"); const out = [job().value]; editor().all("FORM")[0].dispatchEvent({ type: "submit", preventDefault() {} }); await until(() => !editor(), "saved"); say(out);""", went)
        self.assertEqual(found, ["Half a thought"])
        self.assertEqual(self.core.get_buddy(self.ids["can"]).job, "Half a thought")

    def test_signing_out_elsewhere_leaves_nothing_blocked(self) -> None:
        """Another window signs out while a dialog is open. Opened again in this window, everything goes on."""
        self.quiet()
        for group in self.core.list():
            self.demo.runner.stop_group(group.id)
        again = self.demo.server.open_url().partition("#")[2]
        found = self.text(f"""
const editor = () => document.body.all("DIALOG").find((x) => x.open && x.shown.includes("Its job")); const job = () => editor().all("TEXTAREA")[0]; const out = {{}};
await show("buddies", "You check what others wrote."); root.querySelectorAll('[data-focus="edit"]')[1].click(); await until(editor, "editor"); job().value = "Half a thought"; job().dispatchEvent({{ type: "input" }});
fire("storage", {{ key: "buddy.out", newValue: "1" }}); await until(() => root.querySelector(".gate.closed"), "gate"); await sleep(100); out.dialogs = document.body.all("DIALOG").length;
location.hash = "#{again}"; fire("hashchange"); await until(framed, "open again"); await show("buddies", "You check what others wrote."); await until(editor, "editor again"); out.job = job().value; say(out);""")
        self.assertEqual(found, {"dialogs": 0, "job": "Half a thought"})

    def test_an_old_form_shows_the_newer_state(self) -> None:
        """M1: what the user did not touch takes the newer value, and a right that was taken away stays away."""
        found = self.text(f"""
const editor = () => document.body.all("DIALOG").find((x) => x.open && x.shown.includes("Its job")); await show("buddies", "You write the reports"); root.querySelectorAll('[data-focus="edit"]')[0].click(); await until(editor, "editor");
const now = (await net.get("buddies")).buddies[0]; const seen = Object.fromEntries(["name", "job", "colour", "can", "skills"].map((key) => [key, now[key]])); await net.post("buddies/{self.ids["ada"]}", {{ can: ["files"], colour: "olive", seen }});
const first = editor(); const job = first.all("TEXTAREA")[0]; job.value = "New words"; job.dispatchEvent({{ type: "input" }}); first.all("FORM")[0].dispatchEvent({{ type: "submit", preventDefault() {{}} }}); await until(() => editor() && editor() !== first, "shown again");
const out = [editor().shown.includes("Another window has saved something else"), editor().all("TEXTAREA")[0].value, editor().querySelector(".cans").all("INPUT").map((x) => Boolean(x.checked))]; editor().all("FORM")[0].dispatchEvent({{ type: "submit", preventDefault() {{}} }}); await until(() => !editor(), "saved"); say(out);""")
        self.assertEqual(found, [True, "New words", [True, False, False, False, False, False]])
        buddy = self.core.get_buddy(self.ids["ada"])
        self.assertEqual((buddy.can, buddy.job, buddy.colour), (["files"], "New words", "olive"))

    def test_what_happens_to_groups_is_said_before_a_buddy_is_deleted(self) -> None:
        found = self.text("""
await show("buddies", "You check what others wrote."); root.querySelectorAll('[data-focus="delete"]')[0].click(); const dialog = await until(() => document.body.all("DIALOG").find((x) => x.open), "question"); say(dialog.shown);""")
        self.assertIn('"Spring report" goes on, and Can becomes the lead.', found)
        self.assertIn('"Trip to the lake" stops', found)
        self.assertEqual(len(self.core.list_buddies()), 3)


if __name__ == "__main__":
    unittest.main()
