"""The pop-up to sign in, on the page and in its server. The browser is a stand-in: test_browser_login.py has the real one."""

from __future__ import annotations

import json
import unittest
from typing import Any
from unittest import mock

from buddy.types import ApprovalKind, ApprovalStatus, CallState, Risk, TaskStatus

from tests import web_demo
from tests.test_page import PageCase
from tests.test_web import Client, DemoCase

SECRET = "copper-meadow-7"  # invented
LOGIN = {"host": "wiki.example", "kind": "password", "problem": "", "has_name": True, "saved": False, "name": "", "encrypted": True, "turn": 3, "title": "Wiki", "busy": False}


class LoginApiTest(DemoCase):
    def setUp(self) -> None:
        super().setUp()
        self.client, self.browser = Client(self.demo), self.demo.browser

    def ask(self, tool: str = "browser_open") -> Any:
        story = web_demo.Story(self.store, self.at("Work"))
        task = story.task("Read the wiki")
        call, = story.ask(task, "", (tool, {"url": "https://wiki.example/", "question": "?"}))
        self.browser.logins[task.id] = dict(LOGIN)
        self.browser.pages.add(task.id)
        return self.store.create_approval(task.id, call.id, ApprovalKind.QUESTION, "Sign in to wiki.example", "detail", (), TaskStatus.WAITING_INPUT, risk=Risk.READ)

    def enter(self, item: Any, **more: Any) -> Any:
        return self.client.post(f"approvals/{item.id}/sign-in", {"how": "enter", "host": "wiki.example", "turn": 3, "name": "ada", "secret": SECRET, "save": True, **more})

    def test_from_the_request_to_the_answer(self) -> None:
        item, question = self.ask(), self.ask("ask_user")
        shown = {one["id"]: one["sign_in"] for one in self.client.get("state")[1]["approvals"]}
        self.assertEqual((shown[item.id], shown[question.id]), (True, False))
        self.assertEqual(self.client.get(f"approvals/{item.id}/sign-in"), (200, {"login": LOGIN}))
        self.assertEqual(self.client.get(f"approvals/{question.id}/sign-in")[0], 404)
        self.assertEqual(self.enter(item, secret="wrong"), (200, {"state": "again", "problem": ""}))
        self.assertIs(self.store.get_approval(item.id).status, ApprovalStatus.PENDING)
        self.assertEqual(self.enter(item), (200, {"state": "done", "saved": True, "problem": ""}))
        self.assertEqual(self.browser.entered[-1], ("wiki.example", "ada", SECRET, True))
        decided = self.store.get_approval(item.id)
        self.assertEqual((decided.status, decided.answer, self.store.get_call(item.call_id).state), (ApprovalStatus.ANSWERED, "Signed in.", CallState.SUSPENDED))
        self.assertEqual(self.enter(item)[0], 404)

    def test_a_password_is_kept_nowhere(self) -> None:
        self.enter(self.ask())
        self.client.get("activity?day=&kinds=")
        for path in self.demo.config.data_dir.rglob("*"):
            if path.is_file():
                self.assertNotIn(SECRET.encode(), path.read_bytes(), path.name)

    def test_a_password_as_an_ordinary_answer_is_refused(self) -> None:
        item = self.ask()
        status, reply = self.client.post(f"approvals/{item.id}", {"decision": "answer", "answer": SECRET})
        self.assertEqual((status, reply["error"]["code"]), (400, "sign_in"))
        self.assertEqual(self.client.post(f"approvals/{item.id}", {"decision": "deny", "answer": SECRET})[0], 400)
        self.assertEqual(self.client.post(f"approvals/{item.id}", {"decision": "deny"})[0], 200)
        self.assertIn("chose not to sign in", self.store.get_call(item.call_id).result)

    def test_not_now_and_open_again(self) -> None:
        for how, answer in (("skip", "Not now."), ("open", "Open the page again.")):
            item = self.ask()
            self.assertEqual(self.client.post(f"approvals/{item.id}/sign-in", {"how": how}), (200, {"state": "done"}))
            self.assertEqual(self.store.get_approval(item.id).answer, answer)

    def test_not_now_while_buddy_signs_in(self) -> None:
        item = self.ask()
        self.browser.logins[item.task_id]["busy"] = True
        for how in ("skip", "open"):
            self.assertEqual(self.client.post(f"approvals/{item.id}/sign-in", {"how": how})[0], 409)
        self.assertIs(self.store.get_approval(item.id).status, ApprovalStatus.PENDING)

    def test_wrong_requests(self) -> None:
        item = self.ask()
        for body in ({"how": None}, {"name": 1}, {"secret": None}, {"secret": "a\nb"}, {"secret": "x" * 1001}, {"host": ""}, {"turn": None}, {"turn": "3"}, {"turn": True}):
            self.assertEqual(self.enter(item, **body)[0], 400, body)
        self.assertEqual(self.browser.entered, [])
        self.assertEqual(Client(self.demo, sign_in=False).post(f"approvals/{item.id}/sign-in", {"how": "skip"})[0], 401)
        self.assertEqual(self.client.post(f"approvals/{item.id}/sign-in", {"how": "skip"}, {"Origin": "http://evil.example"})[0], 403)

    def test_only_on_this_pc(self) -> None:
        item = self.ask()
        with mock.patch("buddy.web.api.is_loopback", return_value=False):
            self.assertEqual(self.client.get(f"approvals/{item.id}/sign-in")[0], 403)
            for how in ("enter", "window"):
                self.assertEqual(self.enter(item, how=how)[0], 403)
            self.assertEqual(self.browser.entered, [])
            self.assertEqual(self.client.post(f"approvals/{item.id}/sign-in", {"how": "skip"})[0], 200)  # this gives nothing away

    def test_in_the_window(self) -> None:
        item, other = self.ask(), self.ask()
        status, reply = self.enter(item, how="window")
        self.assertEqual((status, reply["state"], reply["window"]["kind"]), (200, "window", "takeover"))
        self.client.post("window/end", {"save": False})
        self.assertIs(self.store.get_approval(item.id).status, ApprovalStatus.PENDING)
        self.browser.logins[item.task_id]["signed_in"] = False  # the user gave the page back without signing in
        self.enter(item, how="window")
        self.client.post("window/end", {"save": True})
        self.assertIs(self.store.get_approval(item.id).status, ApprovalStatus.PENDING)
        self.browser.logins[item.task_id] = dict(LOGIN)
        self.enter(item, how="window")
        self.client.post("window/end", {"save": True})
        self.assertEqual(self.store.get_approval(item.id).answer, "Signed in by hand.")
        self.assertIs(self.store.get_approval(other.id).status, ApprovalStatus.PENDING)


class LoginPageTest(PageCase):
    HEAD = """
const root = document.createElement("div"); root.id = "app"; document.body.append(root); globalThis.fetch = async () => ({ status: 200, ok: true, json: async () => ({ signed_in: false, boot: "b" }) });
const { app } = await import("./app.js"); const { popUp, signInCard } = await import("./signin.js"); const sent = []; let login = %s; const replies = []; let clock = Date.now(); Date.now = () => clock; performance.now = () => clock;
const item = { id: "1".repeat(16), kind: "question", sign_in: true, tool: "browser_open", summary: "Sign in to wiki.example", task_id: "t", task_title: "Read the wiki", created_at: 1, offers: [], choices: [] };
globalThis.fetch = async (url, options = {}) => { const body = options.body && JSON.parse(options.body); sent.push([url.replace("/api/", ""), body]); return { status: 200, ok: true, json: async () => body ? replies.shift() ?? { state: "done" } : { login } }; };
app.state = { here: true, paused: false, approvals: [item], tasks: [], groups_waiting: [] }; app.refresh = () => { sent.push(["refresh"]); };
const box = () => document.querySelector("dialog"); const press = (words) => [...box().querySelectorAll("button")].find((one) => one.shown.trim() === words).click();
const show = async () => { clock += 5000; popUp(); await sleep(30); clock += 5000; }; const submit = async () => { clock += 5000; box().querySelector("form").dispatchEvent({ type: "submit", preventDefault() {} }); await sleep(60); };
const [name, secret] = [() => box().querySelector("input[type=text]"), () => box().querySelector("input[type=password]")];
"""

    def page(self, body: str, **login: Any) -> Any:
        return self.run_script(self.HEAD % json.dumps({**LOGIN, **login}) + body)

    def test_it_opens_by_itself_and_sends_once(self) -> None:
        found = self.page(f"""
await show(); const text = box().shown; name().value = " ada "; secret().value = "{SECRET}"; replies.push({{ state: "again", problem: "" }}); await submit(); const again = [box().shown, name().value, secret().value];
secret().value = "x"; await submit(); popUp(); await sleep(30); say({{ text, again, sent, left: Boolean(box()) }});""")
        self.assertIn("wiki.example", found["text"])
        self.assertIn("Read the wiki", found["text"])
        self.assertIn("Save for next time", found["text"])
        self.assertIn("Title of the page:\nWiki", found["text"])
        self.assertIn("still asks for a sign-in", found["again"][0])
        self.assertEqual(found["again"][1:], ["ada", ""])
        posts = [body for path, *rest in found["sent"] if rest and (body := rest[0]) and "how" in body]
        self.assertEqual(posts[0], {"how": "enter", "host": "wiki.example", "turn": 3, "name": "ada", "secret": SECRET, "save": True})
        self.assertEqual((len(posts), found["left"]), (2, False))

    def test_a_saved_password_needs_one_press(self) -> None:
        found = self.page("""await show(); const values = [name().value, secret().value, secret().attrs.placeholder, "required" in secret().attrs]; await submit(); say([values, sent.find((x) => x[1]?.how)[1]]);""", saved=True, name="ada")
        self.assertEqual(found[0], ["ada", "", "Saved password", False])
        self.assertEqual((found[1]["name"], found[1]["secret"]), ("ada", ""))

    def test_it_says_what_was_saved(self) -> None:
        for reply, said in (({"saved": True}, "it is saved"), ({"saved": False}, "Nothing was saved"), ({"saved": False, "problem": "The disk is full."}, "The disk is full.")):
            found = self.page("""await show(); secret().value = "x"; replies.push(%s); await submit(); say(document.getElementById("toasts").shown);""" % json.dumps({"state": "done", **reply}))
            self.assertIn(said, found)

    def test_a_code(self) -> None:
        found = self.page("""await show(); const text = box().shown; box().querySelector("input").value = "123456"; await submit(); say([text, sent.find((x) => x[1]?.how)[1]]);""", kind="code", has_name=False)
        self.assertIn("Send the code", found[0])
        self.assertNotIn("Save for next time", found[0])
        self.assertEqual(found[1]["secret"], "123456")

    def test_it_never_catches_what_is_typed_elsewhere(self) -> None:
        found = self.page("""
const out = []; clock += 5000; fire("keydown", { key: "a", target: document.body }); popUp(); out.push(Boolean(box())); clock += 5000; popUp(); await sleep(30); out.push(Boolean(box()));
box().querySelector("form").dispatchEvent({ type: "submit", preventDefault() {} }); await sleep(30); out.push(sent.some((x) => x[1]?.how)); say(out);""", saved=True, name="ada")
        self.assertEqual(found, [False, True, False], "not while typing, and Enter does not count at once")

    def test_it_waits_for_another_dialog_and_does_not_come_back(self) -> None:
        found = self.page("""
const out = []; const other = document.createElement("dialog"); document.body.append(other); await show(); out.push(document.querySelectorAll("dialog").length); other.remove(); await show(); out.push(document.querySelectorAll("dialog").length);
box().close(); await show(); out.push(document.querySelectorAll("dialog").length); say(out);""")
        self.assertEqual(found, [1, 1, 0])

    def test_when_it_was_settled_elsewhere(self) -> None:
        self.assertEqual(self.page("""await show(); const before = Boolean(box()); app.state.approvals = []; popUp(); say([before, Boolean(box())]);"""), [True, False])

    def test_not_from_another_computer_and_not_while_paused(self) -> None:
        found = self.page("""
app.state.here = false; await show(); const far = Boolean(box()); const card = signInCard(item, null).shown; app.state.here = true; app.state.paused = true; await show(); say([far, card, Boolean(box())]);""")
        self.assertEqual((found[0], found[2]), (False, False))
        self.assertIn("on the computer that runs Buddy", found[1])
        self.assertIn("Not now", found[1])

    def test_the_page_is_gone_and_a_page_without_encryption(self) -> None:
        plain = self.page("""await show(); const text = box().shown; login = null; app.state.approvals = [{ ...item, id: "2".repeat(16) }]; popUp(); await show(); const gone = box().shown; press("Open it again"); await sleep(30); say([text, gone, sent.find((x) => x[1]?.how)[1]]);""", encrypted=False)
        self.assertIn("not encrypted", plain[0])
        self.assertIn("closed in the meantime", plain[1])
        self.assertEqual(plain[2], {"how": "open"})


if __name__ == "__main__":
    unittest.main()
