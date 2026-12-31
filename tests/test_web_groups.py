"""Buddies and groups at the server: what the page gets, and what it may ask for. The core is real."""

from __future__ import annotations

import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import quote

from buddy.app import build_app
from buddy.config import write_config
from buddy.types import TaskStatus
from buddy.web.auth import SETUP_KEY
from buddy.web.corner import Corner
from tests import web_demo
from tests.fake_api import FAKE_KEY, FakeAPI, tool_call
from tests.test_web import Client, DemoCase
from tests.test_web_files import FakeTray, PICTURE


class PeopleCase(DemoCase):
    def setUp(self) -> None:
        super().setUp()
        self.demo.close()
        self.work = self.folder / "work"
        self.work.mkdir()
        self.demo = web_demo.Demo(self.folder / "second", "empty", work=self.work, groups=True)
        self.addCleanup(self.demo.close)
        self.store, self.server, self.ids = self.demo.store, self.demo.server, self.demo.people
        self.client = Client(self.demo)

    def group(self, key: str = "spring", more: str = "") -> dict:
        status, found = self.client.get(f"groups/{self.ids[key]}{more}")
        self.assertEqual(status, 200, found)
        return found

    def form(self, key: str) -> dict:
        """What the page's form for the members shows."""
        return self.server.api.people.group_form(self.store.groups.get(self.ids[key]))

    def delete_buddy(self, key: str) -> int:
        return self.client.post(f"buddies/{self.ids[key]}/delete", {"version": self.store.groups.get_buddy(self.ids[key]).version})[0]

    def upload(self, name: str, content: bytes) -> str:
        return json.loads(self.client.request("POST", "/api/tasks/uploads", content, {
            "Content-Type": "application/octet-stream", "X-Buddy-name": quote(name), "X-Buddy-folder": quote(str(self.work))})[2])["path"]


class GroupApiTest(PeopleCase):
    def test_the_list_and_one_group(self) -> None:
        groups = {item["title"]: item for item in self.client.get("groups")[1]["groups"]}
        self.assertEqual([(item["state"], item["needs"]) for item in (groups["Spring report"], groups["Trip to the lake"])], [("active", 1), ("limit", 0)])
        found = self.group()
        self.assertEqual([(member["name"], member["state"], member["lead"]) for member in found["group"]["members"]],
                         [("Ada", "card", True), ("Can", "idle", False), ("Işıl Öztürk-Garden_and_Tools", "working", False)])
        self.assertEqual(self.group("lake")["group"]["limit"], {"kind": "messages", "n": 2})
        self.assertEqual(self.client.get("groups/" + "0" * 16)[0], 404)

    def test_only_what_is_new_or_what_is_older(self) -> None:
        self.assertEqual([message["n"] for message in self.group(more="?after=3")["messages"]], [4, 5])
        self.assertEqual([message["n"] for message in self.group(more="?before=3")["messages"]], [1, 2])
        self.assertEqual(len(self.group(more="?after=x&before=-1")["messages"]), 5)

    def test_the_steps_of_one_turn(self) -> None:
        _, found = self.client.get(f"groups/{self.ids['spring']}/messages/3/steps")
        self.assertEqual([call["tool"] for call in found["calls"]], ["read_file"] * 5 + ["write_file"])
        for number in (1, 2, 99):
            self.assertEqual(self.client.get(f"groups/{self.ids['spring']}/messages/{number}/steps")[0], 404)

    def test_a_card_names_the_buddy_from_the_users_own_list(self) -> None:
        card, = self.group()["approvals"]
        self.assertEqual((card["buddy"]["name"], card["group"]["title"]), ("Ada", "Spring report"))
        self.store.groups.update_buddy(self.demo.audit, "test", self.ids["ada"], name="Lena")
        self.assertEqual(self.group()["approvals"][0]["buddy"]["name"], "Lena")

    def test_writing_once_and_with_a_file(self) -> None:
        path = self.upload("plan.png", PICTURE)
        body = {"text": "@Can look at this", "key": "a" * 32, "files": [path]}
        place = f"groups/{self.ids['spring']}/say"
        self.assertEqual(self.client.post(place, body), self.client.post(place, body), "the same message after a lost reply")
        last = self.group()["messages"][-1]
        self.assertEqual((last["from"], last["to"], [item["name"] for item in last["files"]]), ("user", [self.ids["can"]], ["plan.png"]))
        for wrong in ({"key": "x"}, {"text": " "}, {"files": [str(self.work / "other.txt")]}):
            self.assertIn(self.client.post(place, {**body, "key": "b" * 32, **wrong})[0], (400, 409), wrong)
        file, = [item for item in self.client.get(f"groups/{self.ids['spring']}/files")[1]["files"] if item["name"] == "plan.png"]
        at = f"/api/groups/{self.ids['spring']}/files/{file['id']}"
        _, headers, content = self.client.request("GET", at)
        self.assertEqual((content, headers["Content-Type"], headers["Content-Disposition"][:10]), (PICTURE, "application/octet-stream", "attachment"))
        self.assertEqual(self.client.get(at[5:] + "/preview")[1]["kind"], "picture")
        self.assertEqual(self.client.get(f"groups/{self.ids['lake']}/files/{file['id']}")[0], 404, "a file of another group")
        with mock.patch("buddy.web.api.is_loopback", return_value=False):
            self.assertEqual(self.client.post(at[5:] + "/show")[0], 403)

    def test_a_given_file_that_now_leads_elsewhere_is_not_served(self) -> None:
        path = Path(self.upload("plan.txt", b"mine"))
        self.client.post(f"groups/{self.ids['spring']}/say", {"text": "Look", "key": "a" * 32, "files": [str(path)]})
        file = next(item for item in self.client.get(f"groups/{self.ids['spring']}/files")[1]["files"] if item["name"] == "plan.txt")
        outside = self.folder / "outside"
        outside.mkdir()
        (outside / "plan.txt").write_text("private")
        path.unlink()
        path.parent.rmdir()
        subprocess.run(["cmd", "/c", "mklink", "/J", str(path.parent), str(outside)], check=True, capture_output=True)
        self.assertEqual(self.client.get(f"groups/{self.ids['spring']}/files/{file['id']}")[0], 403)

    def test_stop_continue_rename_change_and_delete(self) -> None:
        lake, spring = self.ids["lake"], self.ids["spring"]
        self.assertEqual(self.client.post(f"groups/{lake}/continue")[0], 200)
        self.assertEqual(self.client.post(f"groups/{lake}/continue")[0], 409, "it does not wait any more")
        self.assertEqual(self.client.post(f"groups/{lake}/title", {"title": "Lake"})[1], {"title": "Lake"})
        change = {"members": [self.ids["can"], self.ids["isil"]], "lead": self.ids["isil"], "handover": False, "message_limit": 5, "token_limit": 9000, "seen": self.form("old")}
        self.assertEqual(self.client.post(f"groups/{self.ids['old']}", change)[0], 200)
        group = self.store.groups.get(self.ids["old"])
        self.assertEqual((group.lead, group.handover, group.message_limit, group.token_limit), (self.ids["isil"], False, 5, 9000))
        for wrong in ({"members": [self.ids["can"]]}, {"members": "x"}, {"lead": self.ids["ada"]}, {"message_limit": 0}, {"message_limit": 101}, {"token_limit": "9"}, {"handover": 1}):
            self.assertEqual(self.client.post(f"groups/{self.ids['old']}", {**change, "seen": self.form("old"), **wrong})[0], 400, wrong)
        self.assertEqual(self.client.post(f"groups/{spring}/delete", {"version": self.group()["group"]["version"]})[0], 409, "somebody works")
        self.assertEqual(self.client.post(f"groups/{self.ids['old']}/delete", {"version": group.version + 7})[0], 409, "it is not the one that the question was about")
        self.assertEqual(self.client.post(f"groups/{self.ids['old']}/delete")[0], 400)
        self.assertEqual(self.client.post(f"groups/{self.ids['old']}/delete", {"version": self.group("old")["group"]["version"]})[0], 200)
        self.assertEqual(self.client.get(f"groups/{self.ids['old']}")[0], 404)

    def test_the_folder_of_a_new_group_is_checked(self) -> None:
        body = {"members": [self.ids["ada"], self.ids["can"]], "lead": self.ids["ada"], "handover": True, "title": "", "key": "f" * 32}
        del self.server.api._workspace  # the demo replaces the check
        self.assertEqual(self.client.post("groups", {**body, "workspace": str(self.folder)})[0], 400)
        status, made = self.client.post("groups", {**body, "workspace": str(self.work)})
        self.assertEqual((status, self.store.groups.get(made["id"]).title), (200, "Ada, Can"))
        self.assertEqual(self.client.post("groups", {**body, "workspace": str(self.work)}), (200, made), "once, also after a lost reply")
        self.assertEqual(len(self.store.groups.list()), 4)

    def test_an_old_form_gives_no_right_back(self) -> None:
        """M1: another window has taken it away since this one was opened."""
        old = self.server.api.people.buddy_form(self.store.groups.get_buddy(self.ids["ada"]))
        place = f"buddies/{self.ids['ada']}"
        self.assertEqual(self.client.post(place, {"can": ["files"], "seen": old})[0], 200)
        for body in ({"job": "New words", "seen": old}, {**old, "job": "New words", "seen": old}, {**old, "job": "New words"}):
            status, reply = self.client.post(place, body)
            self.assertEqual((status, reply["error"]["code"]), (409, "changed_elsewhere"))
        self.assertEqual(reply["error"]["now"]["can"], ["files"], "the page can show the newer state")
        self.assertEqual(self.client.post(place, {"job": "New words", "seen": reply["error"]["now"]})[0], 200)
        found = self.store.groups.get_buddy(self.ids["ada"])
        self.assertEqual((found.can, found.job), (["files"], "New words"))
        before = self.form("spring")
        self.client.post(f"groups/{self.ids['spring']}", {"handover": False, "seen": before})
        self.assertEqual(self.client.post(f"groups/{self.ids['spring']}", {"message_limit": 7, "seen": before})[0], 409)
        self.assertFalse(self.store.groups.get(self.ids["spring"]).handover)

    def test_a_message_to_the_task_behind_a_buddy_is_refused(self) -> None:
        """L8: nobody in the group would see it."""
        task_id = next(member["task_id"] for member in self.group()["group"]["members"] if member["state"] == "working")
        status, reply = self.client.post(f"tasks/{task_id}/reply", {"text": "Hello", "key": "a" * 32})
        self.assertEqual((status, reply["error"]["code"]), (409, "write_in_group"))

    def test_the_words_of_a_schedule_are_not_taken_for_a_buddy(self) -> None:
        """L4: the schedule has the name of a Buddy. M2: its words go to the one they name."""
        item = self.store.add_schedule("Can", "@Ada look", self.work, "once", "2020-01-01T00:00", next_run_at=1.0, group_id=self.ids["old"])
        self.store.fire_schedule(item.id, None)
        last = next(group["last"] for group in self.client.get("groups")[1]["groups"] if group["id"] == self.ids["old"])
        self.assertEqual((last["from"], last["schedule"]), ("", True))

    def test_who_asked_stands_on_the_card(self) -> None:
        with mock.patch.object(self.store.groups, "asked_by", return_value=["Can"]):
            self.assertEqual(self.group()["approvals"][0]["asked_by"], ["Can"])
        self.assertEqual(self.group()["approvals"][0]["asked_by"], [], "here the user asked")

    def test_a_window_that_missed_a_lot_is_told_that_there_is_more(self) -> None:
        """L7."""
        with mock.patch("buddy.web.people.SHOWN_MESSAGES", 2):
            self.assertEqual([self.group(more=f"?after={n}")["more"] for n in (1, 3, 5)], [True, True, False])


class BuddyApiTest(PeopleCase):
    BODY = {"name": "Deniz", "job": "You draw.", "colour": "olive", "can": ["files"], "skills": [], "key": "c" * 32}

    def test_making_one_once(self) -> None:
        first = self.client.post("buddies", self.BODY)
        self.assertEqual((first[0], self.client.post("buddies", self.BODY)), (200, first))
        self.assertEqual(len(self.store.groups.list_buddies()), 4)
        self.assertEqual(self.client.post("buddies", {**self.BODY, "name": "ADA", "key": "d" * 32})[0], 409)
        for wrong in ({"name": "a/b"}, {"name": "everyone"}, {"can": ["everything"]}, {"can": "files"}, {"job": "x" * 8001}, {"colour": "url(x)"}):
            self.assertEqual(self.client.post("buddies", {**self.BODY, "key": "e" * 32, **wrong})[0], 400, wrong)

    def test_what_is_said_before_a_delete_is_what_happens(self) -> None:
        said = {item["id"]: item for item in next(one for one in self.client.get("buddies")[1]["buddies"] if one["name"] == "Ada")["groups"]}
        self.assertEqual((said[self.ids["spring"]]["effect"], said[self.ids["spring"]]["next_lead"], said[self.ids["lake"]]["effect"]), ("lead", "Can", "stops"))
        seen = self.store.groups.get_buddy(self.ids["ada"]).version
        self.store.groups.update_buddy(self.demo.audit, "test", self.ids["ada"], job="Something else")
        self.assertEqual(self.client.post(f"buddies/{self.ids['ada']}/delete", {"version": seen})[0], 409, "it was changed after the question")
        self.assertEqual(self.delete_buddy("ada"), 200)
        self.assertEqual(self.store.groups.get(self.ids["spring"]).lead, self.ids["can"])
        self.assertEqual(self.group("lake")["group"]["state"], "short")
        self.assertEqual(self.group("lake")["former"][self.ids["ada"]]["name"], "Ada", "its words keep its name")

    def test_a_task_for_a_buddy(self) -> None:
        made = self.client.post("tasks", {"prompt": "Check it", "workspace": str(self.work), "buddy": self.ids["can"]})[1]["id"]
        shown = next(item for item in self.client.get("state")[1]["tasks"] if item["id"] == made)
        self.assertEqual((shown["buddy"]["name"], shown["group_id"]), ("Can", None))
        self.assertNotEqual(self.client.post("tasks", {"prompt": "Check it", "workspace": str(self.work), "buddy": "0" * 16})[0], 200)


class ScheduleTest(PeopleCase):
    BODY = {"title": "Morning", "prompt": "What is due today?", "kind": "cron", "spec": "0 8 * * *"}

    def test_for_a_buddy_and_for_a_group(self) -> None:
        body = {**self.BODY, "workspace": str(self.work)}
        for more in ({}, {"buddy": self.ids["can"]}, {"group": self.ids["old"]}):
            self.assertEqual(self.client.post("schedules", {**body, **more})[0], 200, more)
        self.assertNotEqual(self.client.post("schedules", {**body, "group": "0" * 16})[0], 200)
        found = self.client.get("schedules")[1]
        self.assertEqual(sorted((item["buddy"] or {}).get("name") or (item["group"] or {}).get("title") or "" for item in found["schedules"]),
                         sorted(["", "Can", self.store.groups.get(self.ids["old"]).title]))
        self.assertEqual({group["id"] for group in found["groups"]}, {self.ids[key] for key in ("spring", "lake", "old")})
        for item in found["schedules"]:
            status, reply = self.client.post(f"schedules/{item['id']}/run")
            self.assertEqual(status, 200)
            if item["group"]:
                self.assertEqual((reply, self.group("old")["messages"][-1]["text"]), ({"group": self.ids["old"]}, "What is due today?"))
            else:
                self.assertEqual(self.store.get_task(reply["id"]).buddy_id, item["buddy_id"])

    def test_somebody_else_does_it_from_now_on(self) -> None:
        body = {**self.BODY, "workspace": str(self.work)}
        made = self.client.post("schedules", {**body, "group": self.ids["old"], "buddy": ""})[1]["id"]
        self.assertEqual(self.client.change(f"schedules/{made}", who=f"buddy {self.ids['can']}")[0], 200)
        self.assertEqual((self.store.get_schedule(made).group_id, self.store.get_schedule(made).buddy_id), (None, self.ids["can"]))
        self.assertEqual(self.client.change(f"schedules/{made}", title="Noon")[0], 200)
        self.assertEqual(self.store.get_schedule(made).buddy_id, self.ids["can"], "a page that says nothing changes nothing")
        for key in ("spring", "lake", "old"):
            self.demo.runner.stop_group(self.ids[key])
        for task in self.store.list_tasks(in_group=True):
            if not task.status.terminal:
                self.store.set_task_status(task.id, TaskStatus.CANCELLED)
        self.assertEqual(next(one for one in self.client.get("buddies")[1]["buddies"] if one["name"] == "Can")["schedules"], ["Noon"], "M5: the question names it")
        self.assertEqual(self.delete_buddy("can"), 200)
        self.assertFalse(self.store.get_schedule(made).enabled)
        status, reply = self.client.post(f"schedules/{made}/enable", {"enabled": True})
        self.assertEqual((status, reply["error"]["code"]), (409, "nobody_does_it"))
        self.assertEqual(self.client.post(f"schedules/{made}/run")[1]["error"]["code"], "nobody_does_it", "L9")
        self.client.change(f"schedules/{made}", who="")
        self.assertEqual(self.client.post(f"schedules/{made}/enable", {"enabled": True})[0], 200)

    def test_planned_words_are_the_users_own(self) -> None:
        item = self.store.add_schedule("Morning", "What is due today?", self.work, "once", "2020-01-01T00:00", next_run_at=1.0, group_id=self.ids["old"])
        self.store.fire_schedule(item.id, None)
        last = self.group("old")["messages"][-1]
        self.assertEqual((last["from"], last["name"], last["text"]), ("schedule", "Morning", "What is due today?"))


class NoteTest(PeopleCase):
    def test_a_new_note_for_a_buddy_that_is_gone_is_not_stored(self) -> None:
        """In two steps it would be stored for everybody first, and stay like that."""
        for key in ("spring", "lake", "old"):
            self.demo.runner.stop_group(self.ids[key])
        for task in self.store.list_tasks(in_group=True):
            if not task.status.terminal:
                self.store.set_task_status(task.id, TaskStatus.CANCELLED)
        self.assertEqual(self.delete_buddy("can"), 200)
        status, _ = self.client.post("notes", {"title": "Only for Can", "body": "x", "tags": [], "buddy": self.ids["can"]})
        self.assertNotEqual(status, 200)
        self.assertEqual(self.store.search_notes("Only for Can", 5), [])

    def test_the_user_decides_who_sees_a_note(self) -> None:
        note = self.client.post("notes", {"title": "Beds", "body": "Four beds", "tags": [], "buddy": self.ids["ada"]})[1]["note"]
        self.assertEqual((note["buddy_id"], note["buddy"]["name"]), (self.ids["ada"], "Ada"))
        self.assertEqual([item["title"] for item in self.client.get(f"notes?buddy={self.ids['ada']}")[1]["notes"]], ["Beds"])
        self.assertEqual(self.store.search_notes("Beds", 5, self.ids["can"]), [], "another Buddy does not find it")
        self.assertEqual(self.client.change(f"notes/{note['id']}", body="Five beds")[1]["note"]["buddy_id"], self.ids["ada"], "a page that says nothing changes nothing")
        self.assertIsNone(self.client.change(f"notes/{note['id']}", buddy="")[1]["note"]["buddy_id"])
        self.assertEqual(len(self.store.search_notes("Beds", 5, self.ids["can"])), 1)


class WholeWayTest(unittest.TestCase):
    """The page's requests, the real store, runner, loop and tools. Only the model is a stand-in."""

    def test_ada_asks_can_and_the_page_shows_it(self) -> None:
        def model(request: dict) -> object:
            words, last = json.dumps(request["messages"], ensure_ascii=False), request["messages"][-1]
            if "say_to_group" not in [tool["function"]["name"] for tool in request.get("tools", [])]:
                return "?"
            if "as the user wrote it:\nYou check." in request["messages"][0]["content"]:
                return "It is right." if last["role"] == "tool" else tool_call("read_file", {"path": "list.txt"})
            return "Can agrees." if "It is right." in words else "I asked Can." if last["role"] == "tool" else tool_call("say_to_group", {"text": "Please check list.txt", "to": ["Can"]})

        with tempfile.TemporaryDirectory(prefix="buddy-web-", ignore_cleanup_errors=True) as name, FakeAPI(model) as api:
            folder = Path(name).resolve()
            work, key = folder / "work", folder / "key.txt"
            work.mkdir()
            key.write_text(FAKE_KEY)
            (work / "list.txt").write_text("rope")
            app = build_app(write_config(folder / "data" / "config.toml", {
                "api": {"base_url": api.base_url, "model": "fake-model", "key_file": str(key), "max_retries": 0},
                "files": {"allowed": [str(work)]}, "browser": {"enabled": False}, "web": {"port": 0}}))
            try:
                app.start()
                client = Client(app)
                app.store.set_setting(SETUP_KEY, False)
                ada, can = (client.post("buddies", {"name": one, "job": {"Ada": "You write.", "Can": "You check."}[one], "colour": "blue", "can": ["files"], "skills": [], "key": digit * 32})[1]["id"]
                            for one, digit in (("Ada", "1"), ("Can", "2")))
                group = client.post("groups", {"title": "List", "workspace": str(work), "members": [ada, can], "lead": ada, "handover": True, "key": "4" * 32})[1]["id"]
                self.assertEqual(client.post(f"groups/{group}/say", {"text": "Is the list right?", "key": "3" * 32})[0], 200)
                end = time.monotonic() + 40
                while (found := client.get(f"groups/{group}")[1])["messages"][-1]["text"] != "Can agrees.":
                    self.assertLess(time.monotonic(), end, [message["text"] for message in found["messages"]])
                    time.sleep(0.1)
                self.assertEqual([(message["from"], message["text"]) for message in found["messages"]],
                                 [("user", "Is the list right?"), (ada, "Please check list.txt"), (ada, "I asked Can."), (can, "It is right."), (ada, "Can agrees.")])
                self.assertEqual({member["state"] for member in found["group"]["members"]}, {"idle"})
                steps = client.get(f"groups/{group}/messages/4/steps")[1]["calls"]
                self.assertEqual([call["tool"] for call in steps], ["read_file"])
                self.assertEqual([task["id"] for task in client.get("state")[1]["tasks"]], [], "a group's work is not among the tasks")
            finally:
                app.stop()


class GroupIconTest(PeopleCase):
    def test_a_turn_is_no_news_and_a_card_leads_to_the_group(self) -> None:
        opened: list[str] = []
        corner = Corner(self.store, self.demo.runner, self.demo.audit, root=None, open_page=opened.append, page_in_front=lambda: False, quit=lambda: None, make=FakeTray)
        icon = FakeTray(None, None, None)
        seen = corner._look(icon, None)
        working = next(task for task in self.store.list_tasks(TaskStatus.RUNNING) if task.group_id == self.ids["spring"])
        self.store.append_assistant(working.id, "Done.", [], {"tokens_in": 1, "tokens_out": 1}, final=True)
        corner._look(icon, seen)
        self.assertEqual(icon.notes, [])
        card = next(item for item in self.store.list_approvals())
        corner.open(card.task_id)
        self.assertEqual(opened, [f"/groups/{self.ids['spring']}"])


    def test_a_group_at_its_limit_is_news_once(self) -> None:
        opened: list[str] = []
        corner = Corner(self.store, self.demo.runner, self.demo.audit, root=None, open_page=opened.append, page_in_front=lambda: False, quit=lambda: None, make=FakeTray)
        icon, lake = FakeTray(None, None, None), self.ids["lake"]
        self.demo.runner.stop_group(lake)
        seen = corner._look(icon, None)
        before = icon.shown[-1][0]
        self.demo.runner.post_to_group(lake, "And the cabin?")
        task = self.store.claim_next_task()
        self.store.read_user_messages(task.id)
        self.store.groups.say(task.id, "again", "Is the cabin big enough?", ["Can"])
        self.store.append_assistant(task.id, "I asked Can.", [], {"tokens_in": 1, "tokens_out": 1}, final=True)
        self.assertEqual(self.store.groups.get(lake).state, "limit")
        seen = corner._look(icon, seen)
        corner._look(icon, seen)
        self.assertEqual((icon.notes, icon.shown[-1][0]), ([("Buddy needs you", "A group has reached its limit.", f"group {lake}")], before + 1))
        corner.open(icon.notes[0][2])
        self.assertEqual(opened, [f"/groups/{lake}"])
        self.assertEqual(self.client.get("state")[1]["groups_waiting"], [{"id": lake, "title": "Trip to the lake"}])


if __name__ == "__main__":
    unittest.main()
