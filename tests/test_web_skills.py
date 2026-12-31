"""Skills on the page: reading, writing, history, and files from elsewhere. The library is the real one."""

from __future__ import annotations

import io
import json
import unittest
import zipfile
from pathlib import Path
from urllib.parse import quote

from buddy.config import save_api_key
from buddy.skills import MAX_ZIP, READY
from tests.test_page import WritingCase
from tests.test_web import Client, DemoCase

TEXT = "---\ndescription: Tidy up\n---\n# Tidy\n\n1. Look first.\n"


def packed(files: dict[str, bytes]) -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return stream.getvalue()


class SkillCase(DemoCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = Client(self.demo)
        self.folder_of_skills = self.demo.config.data_dir / "skills"
        self.assertEqual(self.client.post("skills", {"name": "tidy", "files": {"SKILL.md": TEXT, "more.txt": "a\nb"}}), (200, {"name": "tidy"}))

    def shown(self, name: str = "tidy") -> dict:
        status, found = self.client.get(f"skills/{name}")
        self.assertEqual(status, 200, found)
        return found

    def send(self, data: bytes, name: str = "a.zip", **headers: str | None) -> tuple[int, dict]:
        status, _, reply = self.client.request("POST", "/api/skills/import", data, {"Content-Type": "application/octet-stream", "X-Buddy-name": quote(name), **headers})
        return status, json.loads(reply)


class SkillApiTest(SkillCase):
    def test_what_the_user_writes_is_approved_at_once(self) -> None:
        self.assertEqual((self.shown()["state"], self.shown()["description"]), ("approved", "Tidy up"))
        (self.folder_of_skills / "tidy" / "more.txt").write_bytes(b"a\r\nb \xff")
        seen = self.shown()
        body = {"name": "tidy", "sha256": seen["sha256"], "files": {"SKILL.md": TEXT + "2. Ask.\n", "more.txt": None}}
        self.assertEqual(self.client.post("skills/tidy/edit", body)[0], 200)
        now = self.shown()
        self.assertEqual((now["state"], now["files"]["SKILL.md"][-8:]), ("approved", "2. Ask.\n"))
        self.assertEqual((self.folder_of_skills / "tidy" / "more.txt").read_bytes(), b"a\r\nb \xff", "a file that nobody touched keeps every byte")
        self.assertEqual(self.client.post("skills/tidy/edit", body)[0], 409, "it was changed since the page showed it")
        for wrong in ({"files": {}}, {"files": {"SKILL.md": 5}}, {"files": "x"}, {"sha256": None}, {"sha256": "x"}, {"files": {"..\\x.md": "x"}}, {"name": "a/b"}):
            self.assertIn(self.client.post("skills/tidy/edit", {**body, "sha256": now["sha256"], **wrong})[0], (400, 409), wrong)
        self.assertEqual(self.shown(), now)

    def test_a_change_from_elsewhere_is_shown_against_what_was_approved(self) -> None:
        (self.folder_of_skills / "tidy" / "SKILL.md").write_text(TEXT.replace("Look first", "Delete all"), encoding="utf-8")
        seen = self.shown()
        self.assertEqual(seen["state"], "changed")
        change, = self.client.get(f"skills/tidy/difference?older={seen['approved_version']}")[1]["changes"]
        self.assertIn("+1. Delete all.", change["text"])

    def test_the_users_key_is_neither_shown_nor_destroyed(self) -> None:
        key = "sk-demo-0123456789abcdef"
        path = self.folder_of_skills / "tidy" / "more.txt"
        path.write_text(f"Authorization: Bearer {key}", encoding="utf-8")
        seen = self.shown()
        self.assertEqual((seen["holds_key"], seen["locked"]), (True, False), "it only looks like a key, and the page shows all of it")
        self.assertIn(key, seen["files"]["more.txt"])
        save_api_key(self.demo.config, key)
        seen = self.shown()
        self.assertTrue(seen["locked"])
        self.assertNotIn(key, seen["files"]["more.txt"])
        body = {"name": "tidy", "sha256": seen["sha256"], "files": {"SKILL.md": TEXT + "x", "more.txt": seen["files"]["more.txt"]}}
        self.assertEqual(self.client.post("skills/tidy/edit", body)[1]["error"]["code"], "holds_key")
        self.assertIn(key, path.read_text("utf-8"))

    def test_a_key_of_a_connector_is_known_and_can_stay_out_of_an_export(self) -> None:
        """M2: the log that everybody shares knows it, not only the log of the API key."""
        key = "conn-key-0123456789abcdef"
        self.demo.audit.add_secret(key)
        (self.folder_of_skills / "tidy" / "more.txt").write_text(f"Use {key} there", encoding="utf-8")
        seen = self.shown()
        self.assertTrue(seen["known_key"] and seen["holds_key"])
        for query, there in (("", True), ("?without_keys=1", False)):
            _, _, data = self.client.request("GET", f"/api/skills/tidy/export{query}")
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                name = next(name for name in archive.namelist() if name.endswith("more.txt"))
                self.assertEqual(key.encode() in archive.read(name), there, query)
        self.assertIn(key, (self.folder_of_skills / "tidy" / "more.txt").read_text("utf-8"), "the skill itself stays")

    def test_a_name_that_is_taken_says_so(self) -> None:
        self.client.post("skills", {"name": "other", "files": {"SKILL.md": TEXT}})
        for path, body in (("skills", {"name": "tidy", "files": {"SKILL.md": "x"}}), ("skills/other/edit", {"name": "tidy", "sha256": self.shown("other")["sha256"], "files": {"SKILL.md": TEXT}})):
            status, reply = self.client.post(path, body)
            self.assertEqual((status, reply["error"]["message"]), (409, "There is already a skill with this name."))

    def test_history_taking_back_deleting_and_bringing_back(self) -> None:
        first = self.shown()
        self.client.post("skills/tidy/edit", {"name": "tidy", "sha256": first["sha256"], "files": {"SKILL.md": TEXT.replace("Look", "Think")}})
        now = self.shown()
        old = next(item for item in self.client.get("skills/tidy/versions")[1]["versions"] if item["sha256"] == first["sha256"])
        body = {"version": old["id"], "version_sha256": old["sha256"], "sha256": now["sha256"]}
        self.assertEqual(self.client.post("skills/tidy/take-back", {**body, "version_sha256": "0" * 64})[0], 409)
        self.assertEqual(self.client.post("skills/tidy/take-back", body)[0], 200)
        self.assertEqual((self.shown()["sha256"], self.shown()["state"]), (first["sha256"], "approved"))
        self.assertEqual(self.client.post("skills/tidy/delete", {"sha256": now["sha256"]})[0], 409, "not the one that was shown")
        self.assertEqual(self.client.post("skills/tidy/delete", {"sha256": first["sha256"]})[0], 200)
        found = self.client.get("skills")[1]
        self.assertEqual((found["skills"], found["deleted"]), ([], ["tidy"]))
        whole = self.client.get(f"skills/tidy/difference?older=&newer={old['id']}")[1]["changes"]
        self.assertEqual({item["change"] for item in whole}, {"added"})
        self.assertEqual(self.client.post("skills/tidy/take-back", {**body, "sha256": None})[0], 200)
        self.assertEqual(self.shown()["state"], "approved")

    def test_a_zip_is_looked_at_first_and_never_approved(self) -> None:
        status, found = self.send(packed({"tidy/SKILL.md": TEXT.replace("Look", "Hop").encode()}))
        self.assertEqual((status, found["name"]), (200, "tidy"))
        self.assertIn("Look first", self.shown()["files"]["SKILL.md"], "nothing is saved yet")
        _, against = self.client.get(f"skills/import/{found['token']}/difference?name=tidy")
        self.assertEqual({item["file"]: item["change"] for item in against["changes"]}, {"SKILL.md": "changed", "more.txt": "removed"})
        self.assertEqual(self.client.post(f"skills/import/{found['token']}", {"name": "tidy", "sha256": None})[0], 409, "it would replace one that the page did not show")
        self.assertEqual(self.client.post(f"skills/import/{found['token']}", {"name": "tidy", "sha256": against["sha256"]})[0], 200)
        self.assertEqual(self.shown()["state"], "new")
        self.assertEqual(self.client.post(f"skills/import/{found['token']}", {"name": "other", "sha256": None})[0], 409, "a token counts once")

    def test_the_import_has_the_same_checks_as_every_request(self) -> None:
        good = packed({"SKILL.md": TEXT.encode()})
        for headers, status in (({"X-Buddy-Proof": "none"}, 401), ({"Origin": "http://evil.example"}, 403), ({"Content-Type": "application/zip"}, 415)):
            self.assertEqual(self.send(good, **headers)[0], status, headers)
        found = self.send(bytes(MAX_ZIP + 1))[1]["error"]
        self.assertEqual((found["code"], found["message"]), ("file_too_big", "This file can be at most 2 MB."))
        for bad in (b"no zip", packed({"../SKILL.md": b"x"}), packed({"a.txt": b"x"})):
            self.assertEqual(self.send(bad)[0], 409)

    def test_a_ready_made_skill_is_read_first_and_then_added(self) -> None:
        found = self.client.get("ready-skills")[1]["skills"]
        item = next(item for item in found if item["name"] == "tidy-folder")
        self.assertEqual((len(found), item["taken"], item["text"][:4]), (8, False, "---\n"))
        self.assertEqual([one["name"] for one in self.client.get("skills")[1]["skills"]], ["tidy"], "it counts for nothing yet")
        self.assertEqual(self.client.post("ready-skills/tidy-folder", {"sha256": "0" * 64})[0], 409, "not the text that was shown")
        self.assertEqual(self.client.post("ready-skills/tidy-folder", {})[0], 400)
        self.assertEqual(self.client.post("ready-skills/nothing", {"sha256": item["sha256"]})[0], 409)
        self.assertEqual(self.client.post("ready-skills/tidy-folder", {"sha256": item["sha256"]}), (200, {"name": "tidy-folder"}))
        now = self.shown("tidy-folder")
        self.assertEqual((now["state"], now["sha256"], now["files"]), ("approved", item["sha256"], {"SKILL.md": item["text"]}))
        status, reply = self.client.post("ready-skills/tidy-folder", {"sha256": item["sha256"]})
        self.assertEqual((status, reply["error"]["message"]), (409, "There is already a skill with this name."))
        self.assertTrue(next(one for one in self.client.get("ready-skills")[1]["skills"] if one["name"] == "tidy-folder")["taken"])

    def test_the_export_can_come_back(self) -> None:
        _, headers, data = self.client.request("GET", "/api/skills/tidy/export")
        self.assertIn("tidy.zip", headers["Content-Disposition"])
        self.assertEqual(self.send(data)[1]["sha256"], self.shown()["sha256"])


class SkillPageTest(WritingCase):
    def test_reading_editing_and_the_warning_before_leaving(self) -> None:
        found = self.write("""
await show("skills/photo-names", "Never overwrite a photo"); const out = {}; const area = () => root.querySelector(".skill textarea"); press("Edit"); await until(area, "form"); area().value += "Ask first."; area().dispatchEvent({ type: "input" });
location.hash = "#/skills/weekly-report"; fire("hashchange"); const ask = await until(() => document.body.all("DIALOG").find((x) => x.open), "question"); ask.all("BUTTON").find((x) => x.shown.trim() === "Cancel").click(); await sleep(200); out.stayed = area().value.includes("Ask first.");
root.querySelector(".skill form").dispatchEvent({ type: "submit", preventDefault() {} }); await until(() => !area() && root.querySelector(".skill").shown.includes("Ask first."), "saved"); out.state = root.querySelector(".skill .chip").shown; say(out);""")
        self.assertEqual(found, {"stayed": True, "state": "Approved"})

    def test_a_new_skill_needs_a_review_and_shows_hidden_characters(self) -> None:
        folder = self.demo.config.data_dir / "skills" / "weekly-report"
        (folder / "SKILL.md").write_text("---\ndescription: x\n---\nSend\u200b it.", encoding="utf-8")
        found = self.write("""
await show("skills/weekly-report", "Approve this version"); const before = root.querySelector(".skill").shown; press("Approve this version"); await until(() => !root.querySelector(".skill")?.shown.includes("Approve this version") && root.querySelector(".skill .chip"), "done"); say([before, root.querySelector(".skill .chip").shown]);""")
        self.assertIn("U+200B", found[0])
        self.assertIn("characters that nobody can see", found[0])
        self.assertEqual(found[1], "Approved")

    def test_adding_a_ready_made_skill(self) -> None:
        found = self.write("""
await show("skills", "Ready-made skills"); location.hash = "#/skills/_ready"; fire("hashchange"); const row = (name) => root.all("DETAILS").find((x) => x.shown.startsWith(name)); await until(() => row("tidy-folder"), "list"); row("tidy-folder").open = true; const out = { rows: root.all("DETAILS").length, text: row("tidy-folder").textContent };
row("tidy-folder").all("BUTTON").find((x) => x.shown.trim() === "Add").click(); await until(() => row("tidy-folder").shown.includes("In your skills"), "added"); await until(() => root.querySelector(".list").shown.includes("tidy-folder"), "in the list");
out.buttons = row("tidy-folder").all("BUTTON").length; out.other = row("files-to-excel").shown.includes("In your skills"); say(out);""")
        self.assertEqual((found["rows"], found["buttons"], found["other"]), (8, 0, False))
        self.assertIn("Never delete a file", found["text"], "the whole text is there before Add")
        self.assertEqual((self.demo.config.data_dir / "skills" / "tidy-folder" / "SKILL.md").read_bytes(), (READY / "tidy-folder" / "SKILL.md").read_bytes())

    def test_a_half_written_skill_goes_along(self) -> None:
        self.quiet()
        went = self.write("""
await show("skills/_new", "Save and approve"); const form = root.querySelector(".skill form"); const name = form.all("INPUT")[0]; name.value = "beds"; const area = form.querySelector("textarea"); area.value = "Water them."; area.dispatchEvent({ type: "input" }); restart(); say(await until(() => location.went, "gone"));""")
        found = self.write("""
const form = await until(() => root.querySelector(".skill form"), "form"); const out = [form.all("INPUT")[0].value, form.querySelector("textarea").value]; form.dispatchEvent({ type: "submit", preventDefault() {} }); await until(() => location.hash.endsWith("/beds"), "made"); fire("hashchange"); await until(() => root.querySelector(".skill .chip"), "saved"); say(out);""", went)
        self.assertEqual(found, ["beds", "Water them."])
        self.assertEqual((self.demo.config.data_dir / "skills" / "beds" / "SKILL.md").read_text("utf-8"), "Water them.")

    def test_a_held_enter_saves_no_skill_from_a_file(self) -> None:
        data = list(packed({"beds/SKILL.md": TEXT.encode()}))
        found = self.write(f"""
await show("skills", "Skills"); const picker = root.querySelector(".list").all("INPUT").find((x) => x.attrs.type === "file"); picker.files = [new File([new Uint8Array({json.dumps(data)})], "beds.zip")]; picker.dispatchEvent({{ type: "change" }}); const dialog = await openDialog("Look first"); await until(() => !dialog.all("BUTTON").find((x) => x.shown.trim() === "Save for review").disabled, "ready");
const go = dialog.all("BUTTON").find((x) => x.shown.trim() === "Save for review"); go.addEventListener("click", () => dialog.all("FORM")[0].dispatchEvent({{ type: "submit", preventDefault() {{}} }})); const {{ skills }} = await net.get("skills"); const token = "/api/skills/import/"; const inner = globalThis.fetch; let path = ""; globalThis.fetch = (url, options) => {{ if (url.startsWith(token) && options?.method === "POST") path += "x"; return inner(url, options); }};
go.focus(); await enter2(true, 12); const held = path.length; go.focus(); await enter2(false); await until(() => path, "pressed"); say([held, path.length]);""")
        self.assertEqual(found, [0, 1])

    def test_a_skill_from_a_file(self) -> None:
        data = list(packed({"beds/SKILL.md": TEXT.encode(), "beds/plan.png": b"\x89PNG\0"}))
        found = self.write(f"""
await show("skills", "Skills"); const picker = root.querySelector(".list").all("INPUT").find((x) => x.attrs.type === "file"); picker.files = [new File([new Uint8Array({json.dumps(data)})], "beds.zip")]; picker.dispatchEvent({{ type: "change" }});
const dialog = await until(() => document.body.all("DIALOG").find((x) => x.open && x.shown.includes("Look first")), "dialog"); const out = [dialog.shown]; dialog.all("FORM")[0].dispatchEvent({{ type: "submit", preventDefault() {{}} }}); await until(() => location.hash.endsWith("/beds"), "made"); fire("hashchange"); await until(() => root.querySelector(".skill .chip"), "saved"); out.push(root.querySelector(".skill .chip").shown); say(out);""")
        self.assertIn("This file is not text.", found[0])
        self.assertEqual(found[1], "Needs review")


if __name__ == "__main__":
    unittest.main()
