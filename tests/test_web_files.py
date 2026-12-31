"""Messages while Buddy works, files in both directions, sign-ins by hand, and the icon beside the clock.

Real files in a temporary folder, a stand-in browser and a stand-in icon. No window, no shortcut, no start-up entry.
"""

from __future__ import annotations

import http.client
import inspect
import json
import os
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import quote, urlsplit

from buddy import context, tray
from buddy.app import build_app
from buddy.config import write_config
from buddy.types import ApprovalKind, ApprovalStatus, CallState, Risk, TaskStatus
from buddy.web import files as files_module
from buddy.web import launch
from buddy.web.auth import SETUP_KEY
from buddy.web.corner import Corner
from tests import web_demo
from tests.fake_api import FAKE_KEY, FakeAPI, tool_call
from tests.test_web import Client, DemoCase

PICTURE = web_demo.made_up_picture(8, 8)


class WorkCase(DemoCase):
    """A demo whose folder really exists."""

    def setUp(self) -> None:
        super().setUp()
        self.demo.close()
        self.work = self.folder / "work"
        self.work.mkdir()
        self.demo = web_demo.Demo(self.folder / "second", "empty", work=self.work)
        self.addCleanup(self.demo.close)
        self.store, self.server = self.demo.store, self.demo.server
        self.client = Client(self.demo)
        self.story = web_demo.Story(self.store, str(self.work))

    def upload(self, name: str, content: bytes, folder: Path | None = None, client: Client | None = None, **headers: str | None) -> tuple[int, Any]:
        client = client or self.client
        status, _, reply = client.request("POST", "/api/tasks/uploads", content, {
            "Content-Type": "application/octet-stream", "X-Buddy-name": quote(name), "X-Buddy-folder": quote(str(folder or self.work)), **headers})
        return status, json.loads(reply)

    def in_folder(self) -> list[str]:
        folder = self.work / "buddy-files"
        return sorted(os.listdir(folder)) if folder.is_dir() else []

    def say(self, task_id: str, text: str, key: str = "a" * 32, **more: Any) -> tuple[int, Any]:
        return self.client.post(f"tasks/{task_id}/reply", {"text": text, "key": key, **more})

    def step(self, task: Any, tool: str = "write_file", **more: Any) -> Any:
        call, = self.story.ask(task, "", (tool, {}))
        self.store.set_call_state(call.id, CallState.RUNNING, risk=Risk.WRITE, summary="A step")
        self.store.finish_call(call.id, CallState.DONE, "done", "done", **more)
        return call


class MessageTest(WorkCase):
    def test_a_message_while_buddy_works_waits_and_arrives_once(self) -> None:
        task = self.story.task("Count the files")
        status, first = self.say(task.id, "Only the pictures")
        self.assertEqual((status, first["pending"]), (200, True))
        self.assertEqual(self.say(task.id, "Only the pictures")[1], first, "the same message after a lost reply")
        self.assertEqual(self.say(task.id, "Something else")[0], 409, "the same mark for other words")
        _, seen = self.client.get(f"tasks/{task.id}")
        self.assertEqual([(item["id"], item["text"]) for item in seen["pending"]], [(first["id"], "Only the pictures")])
        self.assertEqual([item["text"] for item in seen["messages"]], ["Count the files"])

    def test_a_new_task_is_made_once(self) -> None:
        body = {"prompt": "Count the files", "workspace": str(self.work), "files": [self.upload("a.txt", b"x")[1]["path"]], "key": "d" * 32}
        status, first = self.client.post("tasks", body)
        self.assertEqual((status, self.client.post("tasks", body)), (200, (200, first)))
        self.assertEqual(self.client.post("tasks", {**body, "prompt": "Something else"})[0], 409)
        self.assertEqual(self.client.post("tasks", {**body, "key": "short"})[0], 400)
        self.assertEqual([task.id for task in self.store.list_tasks()], [first["id"]])
        log = "".join(path.read_text("utf-8") for path in self.demo.audit.folder.glob("*.jsonl"))
        self.assertEqual(log.count('"created"'), 1)

    def test_a_message_that_nobody_answered(self) -> None:
        task = self.story.task("Count the files")
        self.assertFalse(self.client.get(f"tasks/{task.id}")[1]["unanswered"])
        self.say(task.id, "Only the pictures")
        self.store.request_cancel(task.id)
        self.store.set_task_status(task.id, TaskStatus.CANCELLED)
        self.assertTrue(self.client.get(f"tasks/{task.id}")[1]["unanswered"])
        self.assertEqual(self.client.post(f"tasks/{task.id}/answer")[0], 200)
        self.assertIs(self.store.get_task(task.id).status, TaskStatus.QUEUED)
        self.assertEqual(self.client.post(f"tasks/{task.id}/answer")[0], 409)

    def test_a_card_that_was_decided_meanwhile_is_logged_as_not_denied(self) -> None:
        card = self.waiting()
        self.store.decide_approval(card.id, ApprovalStatus.APPROVED, "page", None, None)
        self.assertEqual(self.say(card.task_id, "Not that", how="deny", approval=card.id)[0], 409)
        log = "".join(path.read_text("utf-8") for path in self.demo.audit.folder.glob("*.jsonl"))
        self.assertIn("not applied", log)

    def test_a_message_needs_a_mark_and_a_known_way(self) -> None:
        task = self.story.task("Count the files")
        for wrong in ({"key": None}, {"key": "x" * 32}, {"key": "ab"}, {"how": "now"}):
            self.assertEqual(self.client.post(f"tasks/{task.id}/reply", {"text": "Hello", "key": "a" * 32, **wrong})[0], 400, wrong)
        self.assertEqual(self.store.pending_messages(task.id), [])

    def test_a_message_does_not_answer_a_card(self) -> None:
        card = self.waiting()
        self.assertEqual(self.say(card.task_id, "Wait a moment")[0], 200)
        self.assertEqual(self.store.get_approval(card.id).status, ApprovalStatus.PENDING)

    def test_deny_it_and_send_this_instead(self) -> None:
        for kind in (ApprovalKind.ACTION, ApprovalKind.QUESTION):
            card = self.waiting(kind)
            if kind is ApprovalKind.QUESTION:
                self.store.set_call_state(card.call_id, CallState.SUSPENDED)
            with self.subTest(kind=kind):
                for wrong in ({}, {"approval": "0" * 16}, {"approval": 5}):
                    self.assertEqual(self.say(card.task_id, "Use the other folder", how="deny", **wrong)[0], 404)
                self.assertEqual(self.store.get_approval(card.id).status, ApprovalStatus.PENDING)
                for _ in range(2):  # the second one is the same message after a lost reply
                    self.assertEqual(self.say(card.task_id, "Use the other folder", how="deny", approval=card.id)[0], 200)
                self.assertEqual(self.store.get_approval(card.id).status, ApprovalStatus.DENIED)
                texts = [item.content for item in [*self.store.messages(card.task_id), *self.store.pending_messages(card.task_id)] if item.role == "user"]
                self.assertEqual(texts.count("Use the other folder"), 1)
            self.store.request_cancel(card.task_id)  # otherwise the next card would belong to it, too

    def test_a_card_of_another_task_is_not_denied(self) -> None:
        card, other = self.waiting(), self.story.task("Another one")
        self.assertEqual(self.say(other.id, "No", how="deny", approval=card.id)[0], 404)
        self.assertEqual(self.store.get_approval(card.id).status, ApprovalStatus.PENDING)

    def test_reading_now_stops_the_step(self) -> None:
        task = self.story.task("Count the files")
        self.demo.runner.loop = mock.Mock()
        self.demo.runner.loop.interrupt.return_value = True
        self.assertEqual(self.client.post(f"tasks/{task.id}/interrupt"), (200, {"stopped": False}), "no message waits")
        self.say(task.id, "Stop, please")
        self.assertEqual(self.client.post(f"tasks/{task.id}/interrupt"), (200, {"stopped": True}))
        self.assertIs(self.store.get_task(task.id).status, TaskStatus.RUNNING)

    def test_names_and_pins(self) -> None:
        task = self.story.task("Count the files")
        self.assertEqual(self.client.post(f"tasks/{task.id}/title", {"title": "Pictures"}), (200, {"title": "Pictures"}))
        self.assertEqual(self.client.post(f"tasks/{task.id}/title", {"title": "  "})[0], 400)
        for on in (True, False):
            self.assertEqual(self.client.post(f"tasks/{task.id}/pin", {"on": on}), (200, {"pinned": on}))
            shown = next(item for item in self.client.get("state")[1]["tasks"] if item["id"] == task.id)
            self.assertEqual((shown["title"], shown["pinned"]), ("Pictures", on))


class UploadTest(WorkCase):
    def test_a_file_lands_in_its_own_folder_and_replaces_nothing(self) -> None:
        big = os.urandom(3 * 1024 * 1024)  # more than any other request may bring
        for name, content, saved in (("list.csv", b"a,b", "list.csv"), ("list.csv", b"c,d", "list (2).csv"), ("big.bin", big, "big.bin"), ("Fotoğraf.png", PICTURE, "Fotoğraf.png")):
            status, found = self.upload(name, content)
            self.assertEqual((status, found.get("name"), found.get("size")), (200, saved, len(content)), found)
            self.assertEqual((self.work / "buddy-files" / saved).read_bytes(), content)
            self.assertEqual(found["picture"], content is PICTURE)
        self.assertEqual(len(self.in_folder()), 4)

    def test_no_name_leads_out_of_the_folder(self) -> None:
        for name in ("..\\..\\out.txt", "../../out.txt", "C:\\out.txt", "a.txt:stream", "CON", "x\u202egnp.exe", "dots. . ."):
            status, found = self.upload(name, b"x")
            if status == 200:
                self.assertEqual(Path(found["path"]).parent, self.work / "buddy-files", name)
                self.assertNotIn("\u202e", found["name"])
            else:
                self.assertEqual(status, 400, name)
        self.assertEqual([item.name for item in self.work.iterdir()], ["buddy-files"])
        self.assertEqual(self.upload("x.txt", b"x", self.folder)[0], 400, "not an allowed folder")

    def test_an_upload_needs_the_same_proof_as_everything_else(self) -> None:
        stranger = Client(self.demo, sign_in=False)
        self.assertEqual(self.upload("x.txt", b"x", client=stranger)[0], 401)
        for headers, status in (({"X-Buddy-Proof": "none"}, 401), ({"Origin": "http://evil.example"}, 403), ({"Origin": None}, 403),
                                ({"Content-Type": "text/plain"}, 415), ({"Content-Type": "multipart/form-data"}, 415), ({"Sec-Fetch-Site": "cross-site"}, 403)):
            self.assertEqual(self.upload("x.txt", b"x", **headers)[0], status, headers)
        self.assertEqual(self.in_folder(), [])

    def test_too_large_or_cut_off_leaves_nothing(self) -> None:
        head = (f"POST /api/tasks/uploads HTTP/1.1\r\nHost: {urlsplit(self.client.origin).netloc}\r\nOrigin: {self.client.origin}\r\n"
                f"Cookie: {self.client.cookie_header()}\r\nX-Buddy-Proof: {self.client.proof}\r\nContent-Type: application/octet-stream\r\n"
                f"X-Buddy-name: x.bin\r\nX-Buddy-folder: {quote(str(self.work))}\r\n")
        self.assertIn(b" 413 ", self.raw(f"{head}Content-Length: {files_module.MAX_UPLOAD + 1}\r\n\r\n".encode()))
        self.raw(f"{head}Content-Length: 1000\r\n\r\n".encode() + b"only this")
        for _ in range(50):
            if not self.in_folder():
                break
            time.sleep(0.05)
        self.assertEqual(self.in_folder(), [])
        self.assertEqual(self.store.get_setting(files_module.UPLOADS_KEY) or [], [])
        self.assertEqual(self.upload("x.bin", b"x")[0], 200, "the place is free again")

    def test_files_go_with_a_message(self) -> None:
        path = self.upload("list.csv", b"a,b")[1]["path"]
        _, made = self.client.post("tasks", {"prompt": "Read this", "workspace": str(self.work), "files": [path]})
        message, = self.client.get(f"tasks/{made['id']}")[1]["messages"]
        self.assertEqual([(item["name"], item["size"]) for item in message["files"]], [("list.csv", 3)])
        other = self.upload("more.csv", b"c,d")[1]["path"]
        self.assertEqual(self.say(made["id"], "And this", files=[other])[0], 200)
        Path(other).unlink()  # the task may have moved it before the reply was lost
        self.assertEqual(self.say(made["id"], "And this", files=[other])[0], 200)
        waiting, = self.store.pending_messages(made["id"])
        self.assertEqual([item["name"] for item in waiting.attachments], ["more.csv"])

    def test_a_message_brings_only_uploaded_files(self) -> None:
        (self.work / "secret.txt").write_text("x")
        mine = self.upload("a.txt", b"x")[1]["path"]
        elsewhere = self.work / "sub"
        elsewhere.mkdir()
        for wrong in ([str(self.work / "secret.txt")], [str(self.demo.config.path)], "a.txt", [5], [mine] * 1 + ["C:\\x"], [f"C:\\{n}" for n in range(21)]):
            status, _ = self.client.post("tasks", {"prompt": "Read this", "workspace": str(self.work), "files": wrong})
            self.assertIn(status, (400, 409), wrong)
        self.assertEqual(self.client.post("tasks", {"prompt": "Read", "workspace": str(elsewhere), "files": [mine]})[0], 409, "it lies in another folder")
        self.assertEqual(self.store.list_tasks(), [])

    def test_a_file_taken_out_again_does_not_stay(self) -> None:
        """Only the copy that the upload made, and only while it is unchanged."""
        gone, changed, sent = (self.upload(name, b"x")[1]["path"] for name in ("gone.txt", "changed.txt", "sent.txt"))
        Path(changed).write_text("the user's own words")
        self.client.post("tasks", {"prompt": "Read this", "workspace": str(self.work), "files": [sent]})
        own = self.work / "own.txt"
        own.write_text("x")
        found = [self.client.post("tasks/uploads/remove", {"path": path})[1]["removed"] for path in (gone, changed, sent, str(own), gone)]
        self.assertEqual(found, [True, False, False, False, False])
        self.assertEqual((self.in_folder(), own.exists()), (["changed.txt", "sent.txt"], True))

    def test_copies_that_were_never_sent_go_after_a_day(self) -> None:
        old, sent = (self.upload(name, b"x")[1]["path"] for name in ("old.txt", "sent.txt"))
        self.client.post("tasks", {"prompt": "Read this", "workspace": str(self.work), "files": [sent]})
        files, now = self.server.api.files, time.time()
        self.assertEqual((files.clean(now + 23 * 3600), len(self.in_folder())), (0, 2))
        self.assertEqual((files.clean(now + 25 * 3600), self.in_folder()), (1, ["sent.txt"]))
        self.assertFalse(Path(old).exists())
        self.assertEqual(self.store.get_setting(files_module.UPLOADS_KEY) or [], [])

    def test_the_server_cleans_up_by_itself(self) -> None:
        self.upload("old.txt", b"x")
        with mock.patch.object(files_module, "KEEP_UNSENT", -1):
            self.server._clean_at = time.monotonic()
            for _ in range(100):
                if not self.in_folder():
                    break
                time.sleep(0.1)
        self.assertEqual(self.in_folder(), [])

    def test_only_a_few_at_once(self) -> None:
        """H2: the reason arrives, also when the browser was still sending a large file."""
        for _ in range(files_module.UPLOADS_AT_ONCE):
            self.server.api.files._places.acquire()
        head = (f"POST /api/tasks/uploads HTTP/1.1\r\nHost: {urlsplit(self.client.origin).netloc}\r\nOrigin: {self.client.origin}\r\n"
                f"Cookie: {self.client.cookie_header()}\r\nX-Buddy-Proof: {self.client.proof}\r\nContent-Type: application/octet-stream\r\n"
                f"X-Buddy-name: x.bin\r\nX-Buddy-folder: {quote(str(self.work))}\r\nContent-Length: 20000000\r\n\r\n")
        with mock.patch.object(files_module, "WAIT_FOR_PLACE", 0.2), socket.create_connection(("127.0.0.1", self.client.port), timeout=20) as sock:
            sock.sendall(head.encode())
            for _ in range(200):  # like a browser, which sends on until it is done
                sock.sendall(bytes(100_000))
                time.sleep(0.003)
            reply = sock.recv(65536)
        self.assertIn(b" 503 ", reply)
        self.assertEqual(self.in_folder(), [])

    def test_many_at_once_wait_for_each_other(self) -> None:
        """H2."""
        found: list[int] = []
        threads = [threading.Thread(target=lambda n=n: found.append(self.upload(f"{n}.bin", bytes(2_000_000))[0])) for n in range(10)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        self.assertEqual((found, len(self.in_folder())), ([200] * 10, 10))

    def test_a_copy_in_an_open_message_stays(self) -> None:
        """L2."""
        held, left = (self.upload(name, b"x")[1]["path"] for name in ("held.txt", "left.txt"))
        self.store.set_setting(files_module.UPLOADS_KEY, [{**item, "at": item["at"] - 25 * 3600} for item in self.store.get_setting(files_module.UPLOADS_KEY)])
        self.assertEqual(self.client.post("tasks/uploads/keep", {"paths": [held, "C:\\x"]})[1], {"there": [held]})
        self.server.api.files.clean()
        self.assertEqual(self.in_folder(), ["held.txt"])
        self.assertFalse(Path(left).exists())
        self.assertEqual(self.client.post("tasks/uploads/keep", {"paths": "x"})[0], 400)

    def test_after_a_long_sleep_open_pages_come_first(self) -> None:
        """L2: the PC wakes up after two days, and the page has not said yet which copies it holds."""
        self.server._clean_at = time.monotonic() - 2 * 86400
        with mock.patch.object(self.server.api.files, "clean") as clean:
            time.sleep(1.5)
        clean.assert_not_called()
        self.assertGreater(self.server._clean_at, time.monotonic() + 300)


class TaskFileTest(WorkCase):
    def record(self, *items: tuple[str, str, str], **more: Any) -> tuple[Any, list[dict[str, Any]]]:
        task = self.story.task("Make files")
        for name, content, change in items:
            if change != "deleted":
                (self.work / name).write_text(content, encoding="utf-8")
        self.step(task, files=[{"path": str(self.work / name), "change": change, **more} for name, _, change in items])
        return task, self.client.get(f"tasks/{task.id}/files")[1]["files"]

    def fetch(self, path: str) -> tuple[int, http.client.HTTPMessage, bytes]:
        return self.client.request("GET", f"/api/{path}")

    def test_the_list(self) -> None:
        _, files = self.record(("a.txt", "one", "created"), ("b.txt", "", "deleted"), ("c.txt", "three", "changed"))
        self.assertEqual({(item["name"], item["change"], item["size"]) for item in files}, {("a.txt", "created", 3), ("b.txt", "deleted", None), ("c.txt", "changed", 5)})

    def test_a_download_is_never_a_page(self) -> None:
        page = "<script>alert(1)</script>"
        task, files = self.record(("Übersicht ;\u2019.html", page, "created"))
        status, headers, content = self.fetch(f"tasks/{task.id}/files/{files[0]['id']}")
        self.assertEqual((status, content.decode()), (200, page))
        self.assertEqual((headers["Content-Type"], headers["X-Content-Type-Options"], headers["Cache-Control"]), ("application/octet-stream", "nosniff", "no-store"))
        self.assertTrue(headers["Content-Disposition"].startswith("attachment; filename*=UTF-8''"))
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        self.assertEqual(self.client.request("GET", f"/api/tasks/{task.id}/files/{files[0]['id']}", headers={"Sec-Fetch-Dest": "document"})[0], 404)

    def test_html_and_svg_are_shown_as_text(self) -> None:
        for name, content in (("a.html", "<h1>Hi</h1>"), ("b.svg", "<svg onload='x()'/>"), ("c.png", "<svg onload='x()'/>")):
            task, files = self.record((name, content, "created"))
            _, found = self.client.get(f"tasks/{task.id}/files/{files[0]['id']}/preview")
            self.assertEqual((found["kind"], found["text"]), ("text", content), name)

    def test_a_picture_is_known_by_its_content(self) -> None:
        task, files = self.record(("a.dat", "", "created"), ("b.bin", "", "created"))
        (self.work / "a.dat").write_bytes(PICTURE)
        (self.work / "b.bin").write_bytes(b"\0\1\2")
        kinds = {item["name"]: self.client.get(f"tasks/{task.id}/files/{item['id']}/preview")[1]["kind"] for item in files}
        self.assertEqual(kinds, {"a.dat": "picture", "b.bin": "none"})

    def test_only_recorded_files_that_are_still_allowed(self) -> None:
        outside = self.folder / "outside.txt"
        outside.write_text("private")
        task = self.story.task("Make files")
        self.step(task, files=[{"path": str(path), "change": "created"} for path in (outside, self.demo.config.path, self.work / "gone.txt")])
        found = [self.client.get(f"tasks/{task.id}/files/{item['id']}") for item in self.client.get(f"tasks/{task.id}/files")[1]["files"]]
        self.assertEqual(sorted(status for status, _ in found), [403, 403, 404])
        self.assertNotIn("private", json.dumps(found))
        for other in ("99", "x-0", "..%2F..%2Fx"):
            self.assertEqual(self.client.get(f"tasks/{task.id}/files/{other}")[0], 404)
        other, _ = self.record(("a.txt", "one", "created"))
        number = self.store.task_files(other.id)[0].n
        self.assertEqual(self.client.get(f"tasks/{task.id}/files/{number}")[0], 404, "a file of another task")

    def test_put_back_asks_when_the_file_changed(self) -> None:
        from buddy import paths

        path = self.work / "a.txt"
        path.write_bytes(b"old")
        kept = paths.keep_copy(self.demo.config, path, b"old", paths.content_state(b"new"))
        path.write_bytes(b"new")
        task = self.story.task("Change it")
        self.step(task, files=[{"path": str(path), "change": "changed", "kept": kept}])
        place = f"tasks/{task.id}/files/{self.store.task_files(task.id)[0].n}/back"
        path.write_bytes(b"mine")
        status, reply = self.client.post(place)
        self.assertEqual((status, reply["error"]["code"], path.read_bytes()), (409, "file_changed", b"mine"))
        self.assertEqual((self.client.post(place, {"confirmed": True})[0], path.read_bytes()), (200, b"old"))

    def test_the_trash(self) -> None:
        from buddy import paths

        kept = {}
        for name in ("a.txt", "b.txt", "c.txt"):
            (self.work / name).write_bytes(b"new")
            kept[name] = paths.keep_copy(self.demo.config, self.work / name, b"old", paths.content_state(b"new"))
        _, seen = self.client.get("trash")
        self.assertEqual((seen["count"], {(item["name"], item["place"], item["change"]) for item in seen["entries"]}),
                         (3, {(name, str(self.work), "changed") for name in kept}))
        self.assertEqual(self.client.post("trash/back", {"id": kept["a.txt"]})[0], 200)
        self.assertEqual((self.work / "a.txt").read_bytes(), b"old")
        for wrong in ({}, {"ids": []}, {"ids": "x"}, {"ids": [1]}, {"ids": ["x"] * 101}, {"newest": ""}, {"newest": 5}, {"ids": ["x"], "newest": "x"}):
            self.assertEqual(self.client.post("trash/delete", wrong)[0], 400, wrong)
        self.assertEqual(self.client.post("trash/delete", {"ids": [kept["b.txt"], "..\\..", "gone"]})[1]["deleted"], 1)
        left = {item["id"] for item in self.client.get("trash")[1]["entries"]}
        self.assertNotIn(kept["b.txt"], left)
        self.assertIn(kept["c.txt"], left, "only what was named")
        self.assertEqual(self.client.post("trash/back", {"id": kept["b.txt"]})[0], 409)
        self.assertTrue(self.demo.config.path.is_file())

    def test_a_full_trash_comes_in_pages_and_is_emptied_up_to_what_was_seen(self) -> None:
        """L3."""
        from buddy import paths

        path = self.work / "a.txt"
        path.write_bytes(b"new")
        kept = [paths.keep_copy(self.demo.config, path, b"old", paths.content_state(b"new")) for _ in range(5)]
        with mock.patch.object(files_module, "SHOWN_TRASH", 2):
            seen, before = [], ""
            while True:
                _, found = self.client.get(f"trash?before={quote(before)}")
                seen += [item["id"] for item in found["entries"]]
                before = found["last"]
                if not found["more"]:
                    break
        self.assertEqual((seen, found["count"]), (sorted(kept, reverse=True), 5))
        time.sleep(1.1)  # the names go by the second
        later = paths.keep_copy(self.demo.config, path, b"older", paths.content_state(b"new"))
        self.assertEqual(self.client.post("trash/delete", {"newest": seen[0]})[1], {"deleted": 5, "left": 0})
        self.assertEqual(paths.trash_ids(self.demo.config), [later])

    def test_the_size_of_a_file_elsewhere_is_not_told(self) -> None:
        outside = self.folder / "outside"
        outside.mkdir()
        (outside / "a.txt").write_text("private words")
        subprocess.run(["cmd", "/c", "mklink", "/J", str(self.work / "link"), str(outside)], check=True, capture_output=True)
        task = self.story.task("Look")
        self.step(task, files=[{"path": str(self.work / "link" / "a.txt"), "change": "created"}])
        self.assertIsNone(self.client.get(f"tasks/{task.id}/files")[1]["files"][0]["size"])

    def test_show_in_folder_only_on_this_computer(self) -> None:
        task, files = self.record(("a.txt", "one", "created"))
        place = f"tasks/{task.id}/files/{files[0]['id']}/show"
        with mock.patch.object(launch, "show_in_folder", return_value=True) as show:
            self.assertEqual(self.client.post(place)[0], 200)
            show.assert_called_once_with(self.work / "a.txt")
            with mock.patch("buddy.web.api.is_loopback", return_value=False):
                self.assertEqual(self.client.post(place)[0], 403)
            self.assertEqual(show.call_count, 1)

    def test_explorer_only_marks_the_file(self) -> None:
        with mock.patch.object(launch.subprocess, "Popen") as run, mock.patch.dict(os.environ):
            os.environ.pop(launch.NO_WINDOW, None)
            self.assertTrue(launch.show_in_folder(Path("C:\\Work\\a, b.exe")))
            self.assertTrue(run.call_args.args[0].endswith('explorer.exe" /select,"C:\\Work\\a, b.exe"'))
            os.environ[launch.NO_WINDOW] = "1"
            self.assertFalse(launch.show_in_folder(Path("C:\\Work\\a.exe")))
            self.assertEqual(run.call_count, 1)

    def test_pictures_and_whole_outputs_of_steps(self) -> None:
        task = self.story.task("Look")
        folder = self.demo.config.data_dir / "outputs" / task.id
        folder.mkdir(parents=True)
        (folder / "shot.png").write_bytes(PICTURE)
        (folder / "out.txt").write_text("all of it", encoding="utf-8")
        call = self.step(task, output="out.txt", images=["shot.png", "..\\..\\buddy.db"])
        self.assertEqual(self.client.get(f"tasks/{task.id}")[1]["kept"], {call.id: {"output": True, "pictures": 2}})
        place = f"tasks/{task.id}/calls/{call.id}"
        self.assertEqual(self.fetch(f"{place}/images/0")[::2], (200, PICTURE))
        self.assertEqual([self.fetch(f"{place}/images/{index}")[0] for index in (1, 2)], [404, 404])
        self.assertEqual(self.client.get(f"{place}/output"), (200, {"text": "all of it", "cut": False}))
        self.assertEqual(self.fetch(f"{place}/output?save=1")[2], b"all of it")
        other = self.story.task("Another")
        self.assertEqual(self.fetch(f"tasks/{other.id}/calls/{call.id}/output")[0], 404)


class WholeWayTest(unittest.TestCase):
    """The page's requests, the real store, runner, loop and file tools. Only the model is a stand-in."""

    def test_a_file_in_a_file_out_and_a_message_between(self) -> None:
        with tempfile.TemporaryDirectory(prefix="buddy-web-", ignore_cleanup_errors=True) as name, FakeAPI([
                tool_call("write_file", {"path": "list.txt", "content": "new"}), "Written.", "In capitals, then."]) as api:
            folder = Path(name).resolve()
            work, key = folder / "work", folder / "key.txt"
            work.mkdir()
            key.write_text(FAKE_KEY)
            (work / "list.txt").write_text("old")
            app = build_app(write_config(folder / "data" / "config.toml", {
                "api": {"base_url": api.base_url, "model": "fake-model", "key_file": str(key), "max_retries": 0, "images": True},
                "files": {"allowed": [str(work)]}, "browser": {"enabled": False}, "web": {"port": 0}}))
            try:
                app.start()
                client = Client(app)
                app.store.set_setting(SETUP_KEY, False)
                sent = {"Content-Type": "application/octet-stream", "X-Buddy-name": "photo.png", "X-Buddy-folder": quote(str(work))}
                photo = json.loads(client.request("POST", "/api/tasks/uploads", PICTURE, sent)[2])
                task = client.post("tasks", {"prompt": "Look at this", "workspace": str(work), "files": [photo["path"]]})[1]["id"]
                card = self.until(lambda: client.get("state")[1]["approvals"])[0]
                self.assertTrue(client.post(f"tasks/{task}/reply", {"text": "Write it in capitals", "key": "c" * 32})[1]["pending"])
                self.assertEqual(client.post(f"approvals/{card['id']}", {"decision": "approve"})[0], 200)
                self.until(lambda: client.get(f"tasks/{task}")[1]["task"]["status"] == "done" and not client.get(f"tasks/{task}")[1]["pending"])
                shown = client.get(f"tasks/{task}")[1]
                self.assertIn("Write it in capitals", [item["text"] for item in shown["messages"]])
                asked = json.dumps([request for request in api.requests], default=str)
                self.assertIn("photo.png", asked)
                self.assertIn("data:image/png;base64", asked)
                files = {item["name"]: item for item in client.get(f"tasks/{task}/files")[1]["files"]}
                self.assertEqual({name: item["change"] for name, item in files.items()}, {"list.txt": "changed", "photo.png": "given"})
                place = f"/api/tasks/{task}/files/{files['list.txt']['id']}"
                self.assertEqual(client.request("GET", place)[2], b"new")
                self.assertEqual(client.request("POST", f"{place}/back", {})[0], 200)
                self.assertEqual((work / "list.txt").read_text(), "old")
            finally:
                app.stop()

    def until(self, check: Any) -> Any:
        end = time.monotonic() + 30
        while not (found := check()):
            self.assertLess(time.monotonic(), end, "it did not happen in time")
            time.sleep(0.05)
        return found


class InstructionsTest(WorkCase):
    def test_two_windows_do_not_overwrite_each_other(self) -> None:
        """L1."""
        first = self.client.post("settings/instructions", {"text": "Write in Turkish.", "at": None})[1]
        self.client.post("settings/instructions", {"text": "Write in German.", "at": first["at"]})
        status, reply = self.client.post("settings/instructions", {"text": "Write in Turkish, and briefly.", "at": first["at"]})
        self.assertEqual((status, reply["error"]["code"], reply["error"]["text"]), (409, "instructions_changed", "Write in German."))
        self.assertEqual(context.standing_instructions(self.store).text, "Write in German.")
        self.assertEqual(self.client.post("settings/instructions", {"text": "Both.", "at": reply["error"]["at"]})[0], 200)

    def test_the_user_writes_them_on_the_page(self) -> None:
        at = self.client.get("settings/instructions")[1]["at"]
        self.assertEqual(self.client.get("settings/instructions")[1]["text"], "")
        text = "Write in Turkish.\nInvoices are in D:\\Invoices."
        at = (saved := self.client.post("settings/instructions", {"text": text, "at": at})[1])["at"]
        self.assertEqual(saved["text"], text)
        self.assertEqual(context.standing_instructions(self.store).text, text)
        self.assertEqual(self.client.post("settings/instructions", {"text": "x" * 8001})[0], 400)
        self.assertEqual(self.client.post("settings/instructions", {"text": "", "at": at})[1]["text"], "")

    def test_instructions_from_an_older_copy_are_told_until_they_are_saved(self) -> None:
        text = "Write in Turkish."
        self.client.post("settings/instructions", {"text": text})
        self.assertFalse(self.client.get("state")[1]["old_instructions"])
        self.store.distrust_restored_work()
        self.assertEqual((self.client.get("state")[1]["old_instructions"], self.client.get("settings/instructions")[1]["from_copy"]), (True, True))
        self.assertFalse(self.client.post("settings/instructions", {"text": text})[1]["from_copy"], "saved without a change")
        self.assertFalse(self.client.get("state")[1]["old_instructions"])

    def test_a_note_names_its_task(self) -> None:
        task = self.story.task("Save the opening hours")
        note = self.store.add_note("Hours", "9 to 5", [], task_id=task.id)
        shown = next(item for item in self.client.get("notes")[1]["notes"] if item["id"] == note.id)
        self.assertEqual((shown["made_by"], shown["edited_by"]), ({"id": task.id, "title": task.title}, None))


class ElsewhereTest(WorkCase):
    def test_another_computer_does_not_reach_this_screen_or_its_sign_ins(self) -> None:
        """M2."""
        card = self.waiting()
        self.demo.browser.pages.add(card.task_id)
        with mock.patch("buddy.web.api.is_loopback", return_value=False):
            for path, body in (("signins", {"address": "https://mail.example"}), ("signins/forget", {"host": "wiki.example"}), ("window/end", {"save": True}),
                               (f"tasks/{card.task_id}/take-over", {}), ("settings/tray", {"startup": True}), ("settings/tray", {"icon": True}), ("settings/tray", {"words": True})):
                status, reply = self.client.post(path, body)
                self.assertEqual((status, reply["error"]["code"]), (403, "link_local"), path)
            for path in ("window", "signins", "settings/tray"):
                status, reply = self.client.get(path)
                self.assertEqual((status, reply["error"]["code"]), (403, "link_local"), path)
            state = self.client.get("state")[1]
            self.assertEqual((state["here"], state["hand_window"], self.client.get(f"tasks/{card.task_id}")[1]["can_take_over"]), (False, None, False))
        self.assertIsNone(self.demo.browser.window)
        self.assertEqual(len(self.demo.browser.saved), 2)
        self.assertTrue(self.client.get("state")[1]["here"])


class HandTest(WorkCase):
    def test_signing_in_to_a_site(self) -> None:
        status, reply = self.client.post("signins", {"address": "file:///c:/x"})
        self.assertEqual((status, reply["error"]["message"]), (409, "That is not a web address."))
        self.assertIsNone(self.client.get("state")[1]["hand_window"])
        self.assertEqual(self.client.post("signins", {"address": "https://mail.example/in"})[1]["window"]["host"], "mail.example")
        self.assertEqual(self.client.get("state")[1]["hand_window"], "open")
        self.assertEqual(self.client.post("window/end", {"save": True}), (200, {"window": None}))
        self.assertIn("mail.example", [item["host"] for item in self.client.get("signins")[1]["signins"]])
        self.assertEqual(self.client.post("signins/forget", {"host": "mail.example"}), (200, {"forgotten": True}))

    def test_taking_over_only_while_the_task_waits(self) -> None:
        card, busy = self.waiting(), self.story.task("Busy")
        self.demo.browser.pages |= {card.task_id, busy.id}
        self.assertEqual([self.client.get(f"tasks/{task_id}")[1]["can_take_over"] for task_id in (card.task_id, busy.id)], [True, False])
        self.assertEqual(self.client.post(f"tasks/{busy.id}/take-over")[0], 409)
        self.assertEqual(self.client.post(f"tasks/{card.task_id}/take-over")[1]["window"]["kind"], "takeover")

    def test_the_real_service_takes_the_same_calls(self) -> None:
        """No browser starts: without a window it refuses in words, and the rest are look-ups."""
        from buddy.tools.browser import BrowserService

        for name in ("signins", "begin_signin", "forget_signin", "can_take_over", "take_over", "hand_window", "end_hand_window",
                     "login", "enter_login", "login_by_hand", "login_done"):
            real, stand_in = (list(inspect.signature(getattr(kind, name)).parameters) for kind in (BrowserService, web_demo.DemoBrowser))
            self.assertEqual(len(real), len(stand_in), name)
        service = BrowserService(self.demo.config, self.demo.audit)
        self.addCleanup(service.stop)
        self.demo.services["browser"] = service
        with mock.patch.dict(os.environ, {launch.NO_WINDOW: "1"}):
            self.assertEqual(self.client.get("signins")[1], {"available": True, "signins": []})
            status, reply = self.client.post("signins", {"address": "wiki.example"})
            self.assertEqual((status, reply["error"]["code"]), (409, "browser"))
            self.assertEqual(self.client.get("window")[1], {"window": None})
            self.assertIsNone(self.client.get("state")[1]["hand_window"])
            self.assertEqual(self.client.post("signins/forget", {"host": "wiki.example"})[1], {"forgotten": False})
            card = self.waiting()
            self.assertFalse(self.client.get(f"tasks/{card.task_id}")[1]["can_take_over"])

    def test_a_window_that_closed_by_itself_is_told(self) -> None:
        self.client.post("signins", {"address": "https://mail.example"})
        self.demo.browser.window |= {"closed": True, "state": "closed", "problem": "The time was over."}
        self.assertEqual(self.client.get("state")[1]["hand_window"], "closed")
        self.client.post("window/end", {"save": False})
        self.assertIsNone(self.client.get("state")[1]["hand_window"])

    def test_without_a_browser(self) -> None:
        del self.demo.services["browser"]
        self.assertEqual(self.client.get("signins")[1], {"available": False, "signins": []})
        self.assertEqual(self.client.post("signins", {"address": "https://mail.example"})[0], 409)
        self.assertIsNone(self.client.get("state")[1]["hand_window"])


class FakeTray:
    """What Windows would show."""

    works = True

    def __init__(self, on_open: Any, on_stop: Any, on_quit: Any, on_error: Any = None) -> None:
        self.on_open, self.on_stop, self.on_quit = on_open, on_stop, on_quit
        self.shown: list[Any] = []
        self.notes: list[Any] = []
        self.open = False

    def start(self) -> bool:
        self.open = self.works
        return self.works

    def update(self, *state: Any) -> None:
        self.shown.append(state)

    def notify(self, *note: Any) -> None:
        self.notes.append(note)

    def close(self) -> None:
        self.open = False


class CornerTest(WorkCase):
    def setUp(self) -> None:
        super().setUp()
        self.icons: list[FakeTray] = []
        self.opened: list[str] = []
        self.ended: list[bool] = []

        def make(*args: Any) -> FakeTray:
            self.icons.append(FakeTray(*args))
            return self.icons[-1]

        self.corner = Corner(self.store, self.demo.runner, self.demo.audit, root=None, open_page=self.opened.append,
                             page_in_front=self.server.api.page_in_front, quit=lambda: self.ended.append(True), make=make)
        self.server.api.corner = self.corner
        self.addCleanup(self.corner.close)
        for name in ("has_desktop",):
            fake = mock.patch(f"buddy.web.api.{name}", return_value=True)
            fake.start()
            self.addCleanup(fake.stop)
        environ = mock.patch.dict(os.environ)
        environ.start()
        self.addCleanup(environ.stop)
        os.environ.pop(tray.NO_WINDOW, None)
        self.links = self.folder / "startup"
        self.links.mkdir()
        fake = mock.patch.object(tray, "_startup_link", lambda folder: self.links / tray.LINK_NAME)
        fake.start()
        self.addCleanup(fake.stop)

    def until(self, check: Any) -> None:
        end = time.monotonic() + 15
        while not check():
            self.assertLess(time.monotonic(), end, "it did not happen in time")
            time.sleep(0.05)

    def test_everything_is_off_at_first(self) -> None:
        self.corner.start()
        self.assertEqual(self.client.get("settings/tray")[1], {"available": True, "icon": False, "words": False, "startup": False})
        self.assertEqual((self.icons, os.listdir(self.links)), ([], []))

    def test_the_icon_comes_goes_and_comes_back(self) -> None:
        self.assertTrue(self.client.post("settings/tray", {"icon": True})[1]["icon"])
        self.assertTrue(self.icons[0].open and self.client.get("state")[1]["tray"])
        self.corner.close()
        self.corner.start()  # the next start of Buddy
        self.assertEqual([icon.open for icon in self.icons], [False, True])
        self.client.post("settings/tray", {"icon": False})
        self.assertFalse(any(icon.open for icon in self.icons) or self.client.get("state")[1]["tray"])

    def test_a_page_on_another_computer_still_tells_by_itself(self) -> None:
        self.client.post("settings/tray", {"icon": True})
        with mock.patch("buddy.web.api.is_loopback", return_value=False):
            self.assertFalse(self.client.get("state")[1]["tray"])

    def test_no_place_for_an_icon(self) -> None:
        with mock.patch.object(FakeTray, "works", False):
            self.assertEqual(self.client.post("settings/tray", {"icon": True})[0], 409)
        self.assertFalse(self.client.get("settings/tray")[1]["icon"])

    def test_it_counts_and_tells_without_naming_the_task(self) -> None:
        self.client.post("settings/tray", {"icon": True})
        icon = self.icons[0]
        self.until(lambda: icon.shown)
        first = self.waiting()
        self.until(lambda: icon.notes)
        self.assertEqual(icon.notes, [("Buddy needs you", "Click to open Buddy.", first.task_id)])
        self.until(lambda: icon.shown[-1][0] == 1)
        self.client.post("settings/tray", {"words": True})
        task = self.story.task("Count", "Count the files")
        self.until(lambda: icon.shown[-1][1])
        self.story.end(task, "Three")
        self.until(lambda: len(icon.notes) == 2)
        self.assertEqual(icon.notes[1], ("A task is done", "Count the files", task.id))

    def test_the_icon_goes_on_after_a_problem_with_the_store(self) -> None:
        with mock.patch("buddy.web.corner.LOOK_EVERY", 0.2):
            broken = mock.patch.object(self.store, "wait_for_event", side_effect=OSError("held for a moment"))
            broken.start()
            self.client.post("settings/tray", {"icon": True})
            icon = self.icons[0]
            self.until(lambda: icon.shown)
            time.sleep(0.5)
            broken.stop()
            self.waiting()
            self.until(lambda: icon.shown[-1][0] == 1)
        self.corner.close()
        self.assertFalse(self.corner._watcher.is_alive())

    def test_nothing_hides_in_a_notification(self) -> None:
        """L5."""
        self.client.post("settings/tray", {"icon": True})
        self.client.post("settings/tray", {"words": True})
        icon = self.icons[0]
        self.until(lambda: icon.shown)
        task = self.story.task("x", "Open \u202egnp.exe\u202c\u200b now \U000e0041")
        self.until(lambda: icon.shown[-1][1])
        self.story.end(task, "Done")
        self.until(lambda: icon.notes)
        self.assertEqual(icon.notes[0][1], "Open gnp.exe now ")

    def test_quiet_while_a_page_is_in_front(self) -> None:
        self.client.post("settings/tray", {"icon": True})
        icon = self.icons[0]
        self.until(lambda: icon.shown)
        self.client.post("front", {"page": "p1", "on": True})
        self.assertFalse(self.server.api.page_in_front(), "without its live stream it does not count")
        connection = http.client.HTTPConnection("127.0.0.1", self.client.port, timeout=20)
        self.addCleanup(connection.close)
        connection.request("GET", "/api/events?after=0&page=p1", headers={"Cookie": self.client.cookie_header(), "Host": urlsplit(self.client.origin).netloc, "X-Buddy-Proof": self.client.proof})
        reply = connection.getresponse()
        self.client.post("front", {"page": "p1", "on": True})
        self.assertTrue(self.server.api.page_in_front())
        self.waiting()
        self.until(lambda: icon.shown[-1][0] == 1)
        self.assertEqual(icon.notes, [])
        self.client.post("front", {"page": "p1", "on": False})
        self.waiting()
        self.until(lambda: len(icon.notes) == 1)
        self.client.post("front", {"page": "p1", "on": True})
        reply.close()
        connection.sock and connection.sock.shutdown(socket.SHUT_RDWR)
        connection.close()
        self.store.add_event(None, "system", {})
        self.until(lambda: not self.server.api.page_in_front())

    def test_a_click_opens_the_task(self) -> None:
        self.corner.open("a" * 16)
        self.assertEqual(self.opened, ["/tasks/" + "a" * 16])
        link = self.server.open_route(self.opened[0])
        self.assertTrue(link.startswith(self.server.home + "#open=") and link.endswith("&to=/tasks/" + "a" * 16))

    def test_stop_and_close(self) -> None:
        self.corner._stop_all()
        self.assertTrue(self.demo.runner.paused)
        task = self.story.task("Busy")
        self.corner._ask_to_quit()
        self.assertEqual((self.opened, self.ended), (["/quit"], []), "the page asks while a task runs")
        self.story.end(task, "Done")
        self.corner._ask_to_quit()
        self.assertEqual(self.ended, [True])

    def test_start_with_windows_is_only_a_link(self) -> None:
        with mock.patch.object(launch, "_write_link", side_effect=lambda path, *more: path.write_bytes(b"link")), mock.patch.object(tray, "_is_ours", return_value=True):
            self.assertTrue(self.client.post("settings/tray", {"startup": True})[1]["startup"])
            self.assertEqual(os.listdir(self.links), [tray.LINK_NAME])
            self.assertFalse(self.client.post("settings/tray", {"startup": False})[1]["startup"])
        self.assertEqual(os.listdir(self.links), [])
        with mock.patch.object(tray, "set_startup", side_effect=tray.StartupError("Windows did not allow it.")):
            status, reply = self.client.post("settings/tray", {"startup": True})
        self.assertEqual((status, reply["error"]["message"]), (409, "Windows did not allow it."))


if __name__ == "__main__":
    unittest.main()
