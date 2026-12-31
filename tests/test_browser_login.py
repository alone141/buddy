"""Starts a hidden browser. Signing in from the pop-up: from the page that asks for it to what the model gets.

Every module whose name starts with test_browser starts a browser. Only one of them may run at a time on a PC.
"""

from __future__ import annotations

import dataclasses
import json
import shutil
import threading
import time
import unittest
from types import SimpleNamespace
from typing import Any
from unittest import mock

from buddy.config import Api, Web
from buddy.loop import AgentLoop
from buddy.policy import Policy, set_all_commands
from buddy.store import Store
from buddy.tools import browser
from buddy.tools.browser_parts import engine, errors, login as pop_up, private, signins
from buddy.types import ApprovalKind, ApprovalStatus, Risk, Suspend, TaskStatus, ToolContext, ToolResult, Verdict

from tests import test_browser  # the module: with a class, its tests would run here again
from tests.test_loop import FakeLLM, calls, say

SECRET = "test-only"
PAGE = "<title>Sign in</title><form method=post><label>Name <input name=user></label><label>Password <input type=password name=password></label><button>Sign in</button></form>"


def setUpModule() -> None:
    missing = test_browser.playwright_missing()
    if missing:
        raise unittest.SkipTest(str(missing))


class Cards:
    """What the browser tools need of the store."""

    def __init__(self) -> None:
        self.made: list[SimpleNamespace] = []
        self.free = False
        self.parents: dict[str, str] = {}

    def create_approval(self, task_id: str, call_id: str, kind: Any, summary: str, detail: str, _offers: Any, status: Any) -> None:
        self.made.append(SimpleNamespace(task_id=task_id, call_id=call_id, kind=kind, summary=summary, detail=detail, status=ApprovalStatus.PENDING, answer=None))

    def approval_for_call(self, call_id: str) -> Any:
        return next((card for card in reversed(self.made) if card.call_id == call_id), None)

    def get_task(self, id: str) -> Any:
        return SimpleNamespace(parent_id=self.parents.get(id))

    def get_setting(self, _key: str) -> Any:
        return {"on": True, "by": "page", "at": 1.0} if self.free else None

    def list_rules(self) -> list[Any]:
        return []


class LoginCase(test_browser.HandTest):
    def setUp(self) -> None:
        super().setUp()
        self.cards, self.ctx = Cards(), None
        self.addCleanup(self.service.forget_signin, self.host)
        self.addCleanup(setattr, self.service, "nothing_asks", self.service.nothing_asks)
        self.service.nothing_asks = lambda: self.cards.free
        self.posted: list[tuple[str, dict[str, str]]] = []
        self.policy.store = SimpleNamespace(list_rules=lambda: self.rules, groups=SimpleNamespace(can=lambda _task: None), get_setting=self.cards.get_setting)

    def context(self, task: str | None = None) -> ToolContext:
        self.ctx = super().context(task)
        self.ctx.store = self.cards
        return self.ctx

    def login(self, request: Any, cookies: dict[str, str], form: dict[str, str]) -> tuple[int, list[tuple[str, str]], str]:
        if form:
            self.posted.append(("/login", form))
        return super().login(request, cookies, form)

    def stop_at(self, path: str = "/home", tool: str = "browser_open", **args: Any) -> str:
        """Run a step that must end at the pop-up. Returns the call."""
        outcome = self.do(tool, **(args or {"url": self.at(path)}))
        self.assertIsInstance(outcome.result, Suspend, getattr(outcome.result, "text", ""))
        return self.ctx.call_id

    def shown(self, call: str) -> Any:
        return self.service.login(self.task, call)

    def enter(self, call: str, name: str = "ada", secret: str = SECRET, save: bool = False, host: str = "") -> Any:
        shown = self.shown(call) or {"turn": 0}
        return self.service.enter_login(self.task, call, host or self.host, shown["turn"], name, secret, save)

    def fresh(self, path: str = "/home") -> str:
        self.service.close_task(self.task)
        self.service.forget_signin(self.host)
        return self.stop_at(path)

    def go_on(self, call: str, answer: str = pop_up.SIGNED_IN, tool: str = "browser_open") -> ToolResult:
        """What the loop does after the answer."""
        card = self.cards.approval_for_call(call)
        card.status, card.answer = ApprovalStatus.ANSWERED, answer
        ctx = super().context()
        ctx.store, ctx.call_id = self.cards, call
        return self.tools[tool].resume({}, ctx)


class LoginTest(LoginCase):
    def test_the_task_stops_and_goes_on_signed_in(self) -> None:
        call = self.stop_at()
        card = self.cards.made[-1]
        self.assertEqual(card.summary, f"Sign in to {self.host}")
        self.assertEqual(self.shown(call), {"host": self.host, "turn": 0, "title": "Sign in", "busy": False, "kind": "password", "problem": "", "has_name": True, "saved": False, "name": "", "encrypted": True})
        self.assertEqual(self.enter(call), {"state": "done", "saved": False, "problem": ""})
        self.assertEqual(self.posted, [("/login", {"user": "ada", "password": SECRET})])
        result = self.go_on(call)
        self.assertFalse(result.is_error, result.text)
        self.assertIn("the user entered the sign-in for", result.text)
        self.assertIn("Welcome Ada", result.text)
        self.assertEqual(self.service.signins(), [])  # nothing is kept without the user's wish
        said = result.text + card.summary + card.detail + str(self.env.audit.records)
        self.assertNotIn(SECRET, said)
        self.assertIn("Welcome Ada", self.do("browser_open", url=self.at("/home")).text)  # and the task stays signed in

    def test_saved_once_and_then_one_click(self) -> None:
        self.assertEqual(self.enter(self.stop_at(), save=True)["state"], "done")
        row, = self.service.signins()
        self.assertEqual((row["host"], row["name"], row["signed_in"], row["readable"]), (self.host, "ada", True, True))
        self.assertNotIn(SECRET, json.dumps(row))
        for path in self.service.logins.folder.iterdir():
            self.assertNotIn(SECRET.encode(), path.read_bytes())
        self.service.close_task(self.task)
        note = self.do("browser_open", url=self.at("/home"))  # the lasting sign-in comes first: its card, or none with a rule
        self.assertIn("browser_sign_in asks whether this task may use it", note.text)
        used = self.do("browser_sign_in", url=self.at("/home"))
        self.assertEqual(used.decision.verdict, Verdict.ASK)
        self.assertIn("Welcome Ada", used.text)
        self.good.clear()  # and when the site no longer takes it, the pop-up is filled in already
        call = self.stop_at()
        self.assertEqual((self.shown(call)["saved"], self.shown(call)["name"]), (True, "ada"))
        self.posted.clear()
        self.assertEqual(self.enter(call, name="", secret="", save=True)["state"], "done")
        self.assertEqual(self.posted, [("/login", {"user": "ada", "password": SECRET})])
        self.assertIn("Welcome Ada", self.go_on(call).text)
        self.assertFalse(self.service.signins()[0]["run_out"])
        self.assertTrue(self.service.forget_signin(self.host))
        self.assertEqual((self.service.signins(), self.service.logins.load(self.host)), ([], None))

    def test_a_wrong_password_is_tried_once_and_not_saved(self) -> None:
        call = self.stop_at()
        self.assertEqual(self.enter(call, secret="wrong", save=True), {"state": "again", "problem": ""})
        self.assertEqual(len(self.posted), 1)
        self.assertEqual(self.service.signins(), [])
        self.assertEqual(self.enter(call, save=True)["state"], "done")
        self.assertEqual(self.service.logins.load(self.host).password, SECRET)
        with self.assertRaisesRegex(errors.BrowserError, "Enter your user name"):
            self.enter(self.fresh(), name="")
        with self.assertRaisesRegex(errors.BrowserError, "Enter the password"):
            self.service.forget_signin(self.host)
            self.enter(self.ctx.call_id, secret="")

    def test_the_user_does_not_want_to(self) -> None:
        call = self.stop_at()
        result = self.go_on(call, pop_up.NOT_NOW)
        self.assertFalse(result.is_error)
        self.assertIn("Page: Sign in", result.text)
        self.assertIn("chose not to sign in", result.text)
        for tool in ("browser_open", "browser_sign_in"):
            again = self.do(tool, url=self.at("/home"))
            self.assertIn("chose not to sign in", again.text)
        self.assertEqual(len(self.cards.made), 1)

    def test_after_a_click(self) -> None:
        self.site.pages["/start"] = f"<title>Shop</title><p>{'Many words about garden tools. ' * 80}</p><a href='{self.at('/login')}'>My account</a>"
        page = self.do("browser_open", url=self.at("/start"))
        call = self.stop_at(tool="browser_click", element=self.number(page.text, "My account"))
        self.assertEqual(self.enter(call)["state"], "done")
        result = self.go_on(call, tool="browser_click")
        self.assertTrue(result.text.startswith('Clicked link "My account".'), result.text)
        self.assertIn("Welcome Ada", result.text)

    def test_only_a_page_that_is_there_for_it(self) -> None:
        words = f"<p>{'Many words about garden tools. ' * 80}</p>"
        box = "<form method=post action=/login><input name=user aria-label=User><input type=password name=password aria-label=Password><button>Go</button></form>"
        pages = {"/shop": f"<title>Shop</title>{words}{box}", "/new": "<title>Join</title><form><input name=user><input type=password><input type=password><button>Join</button></form>",
                 "/change": "<title>Join</title><form><input name=user><input type=password autocomplete=new-password><button>Join</button></form>",
                 "/letter": "<title>News</title><form><label>E-mail <input type=email></label><button>Send me news</button></form>",
                 "/hidden": f"<title>Shop</title><div hidden>{box}</div><p>Hello</p>"}
        for path, html in pages.items():
            self.site.pages[path] = html
            self.assertIsInstance(self.do("browser_open", url=self.at(path)).result, ToolResult, path)
        self.assertEqual(self.cards.made, [])
        call = self.stop_at("/shop", "browser_sign_in")  # but the model can ask for the small box
        self.assertEqual(self.enter(call)["state"], "done")

    def test_the_name_first_and_a_code_last(self) -> None:
        def account(_request: Any, _cookies: Any, form: dict[str, str]) -> tuple[int, list[tuple[str, str]], str]:
            if form:
                self.posted.append(("/signin", form))
            if form.get("code") == "123456":
                return 302, [self.session_cookie(), ("Location", "/home")], ""
            if form.get("password") == SECRET or form.get("code"):
                return 200, [], "<title>Sign in</title><form method=post><label>Verification code <input name=code inputmode=numeric maxlength=6 autocomplete=one-time-code></label><button>Verify</button></form>"
            if form.get("user"):
                return 200, [], "<title>Sign in</title><form method=post>Hello<label>Password <input type=password name=password></label><button>Next</button></form>"
            return 200, [], "<title>Sign in</title><form method=post><label>E-mail <input type=email name=user></label><button>Next</button></form>"

        self.site.apps["/signin"] = account
        call = self.stop_at("/signin")
        self.assertEqual(self.shown(call)["kind"], "name")
        self.assertEqual(self.enter(call, name="ada@example.com", save=True), {"state": "next"})
        self.assertEqual((self.shown(call)["kind"], self.shown(call)["has_name"]), ("code", False))
        self.assertEqual(self.service.signins(), [])  # not before the site let the user in
        self.assertEqual(self.enter(call, name="", secret="000000", save=True)["state"], "again")
        self.assertEqual(self.enter(call, name="", secret="123456", save=True)["state"], "done")
        self.assertEqual([form for _path, form in self.posted], [{"user": "ada@example.com"}, {"password": SECRET}, {"code": "000000"}, {"code": "123456"}])
        saved = self.service.logins.load(self.host)
        self.assertEqual((saved.name, saved.password), ("ada@example.com", SECRET))
        self.assertIn("Welcome Ada", self.go_on(call).text)

    def test_boxes_for_a_code_and_a_page_without_a_form(self) -> None:
        self.site.pages["/login2"] = """<title>Sign in</title><div id=a><input id=u placeholder=Username><input id=p type=password placeholder=Password><button type=button onclick="tried()">Log in</button></div>
<div id=b hidden><p>Enter the 4 digit code</p><input maxlength=1><input maxlength=1><input maxlength=1><input maxlength=1></div>
<script>let n = 0; function tried() { n++; if (u.value === 'ada' && p.value === 'test-only') { setTimeout(() => { a.hidden = true; b.hidden = false; }, 700); } }
const boxes = [...document.querySelectorAll('#b input')]; boxes.forEach((x, i) => x.addEventListener('input', () => { if (boxes[i + 1]) boxes[i + 1].focus(); else if (boxes.map((y) => y.value).join('') === '1234') document.body.innerHTML = '<h1>Inside after ' + n + '</h1>'; }));</script>"""
        call = self.stop_at("/login2")
        self.assertEqual(self.enter(call)["state"], "next")
        self.assertEqual(self.shown(call)["kind"], "code")
        self.assertEqual(self.enter(call, secret="1234")["state"], "done")
        self.assertIn("Inside after 1", self.go_on(call).text)

    def test_only_for_the_host_that_the_pop_up_named(self) -> None:
        call = self.stop_at()
        with self.assertRaisesRegex(errors.BrowserError, "something else now"):
            self.enter(call, host="other.localhost")
        other = self.at("/login", "other.localhost")
        self.script(f"location.href = '{other}'; 0")
        self.wait_until(lambda: self.script("location.hostname") == "other.localhost" and self.script("document.readyState") == "complete")
        self.assertEqual(self.enter(call), {"state": "next"})  # the page moved on: the user sees the new name first
        self.assertEqual((self.posted, self.shown(call)["host"]), ([], f"other.localhost:{self.site.port}"))

    def test_a_saved_password_is_only_for_its_origin(self) -> None:
        self.service.logins.add(self.host, "https://app.localhost", "ada", SECRET)
        call = self.stop_at()
        self.assertFalse(self.shown(call)["saved"])
        with self.assertRaisesRegex(errors.BrowserError, "Enter the password"):
            self.enter(call, secret="")

    def test_a_frame_of_another_site_does_not_count(self) -> None:
        self.site.pages["/frame"] = f"<title>Sign in</title><iframe src='{self.at('/login', 'other.localhost')}'></iframe>"
        self.assertIsInstance(self.do("browser_open", url=self.at("/frame")).result, ToolResult)

    def test_the_password_does_not_come_back(self) -> None:
        self.site.pages["/login"] = "<title>Sign in</title><form><input name=user aria-label=User><input type=password name=password><button>Go</button></form><script>if (location.search) document.body.innerHTML = '<p id=x></p>', x.textContent = 'Hello ' + location.search + ' ' + new URLSearchParams(location.search).get('password')</script>"
        del self.site.apps["/login"]
        call = self.stop_at("/login")
        self.assertEqual(self.enter(call, secret="gar den&9")["state"], "done")
        text = self.go_on(call).text
        self.assertIn("Hello", text)
        for way in ("gar den&9", "gar%20den%269", "gar+den%269"):
            self.assertNotIn(way, text)
        self.assertNotIn("password=", self.script("location.href"))

    def test_an_error_never_names_the_password(self) -> None:
        call = self.stop_at()
        with mock.patch.object(pop_up, "_fill_in", side_effect=RuntimeError(f"fill({SECRET})")), self.assertRaises(errors.BrowserError) as caught:
            self.enter(call)
        self.assertNotIn(SECRET, str(caught.exception))
        self.assertEqual(self.enter(call)["state"], "done")

    def test_the_pages_are_gone(self) -> None:
        call = self.stop_at()
        self.service.close_task(self.task)
        self.assertIsNone(self.shown(call))
        with self.assertRaisesRegex(errors.BrowserError, "is gone"):
            self.enter(call)
        self.assertIn("Open the page again", self.go_on(call, pop_up.OPEN_AGAIN).text)

    def test_in_the_window(self) -> None:
        call = self.stop_at()
        self.site.requests.clear()
        self.service.login_by_hand(self.task, call, True)
        self.wait_open()
        with self.assertRaisesRegex(errors.BrowserError, "window is open"):
            self.enter(call)
        self.fill_in()
        self.service.end_hand_window(save=True)
        self.assertTrue(self.service.login_done(self.task, call))
        self.assertIn("Welcome Ada", self.go_on(call, pop_up.BY_HAND).text)
        row, = self.service.signins()
        self.assertEqual((row["signed_in"], row["name"]), (True, None))  # Buddy does not know what was typed there

    def test_a_card_from_before_does_not_count(self) -> None:
        call = self.stop_at()
        late = self.context()
        self.assertIsNone(self.service.outdated(self.task, late.call_id))
        self.enter(call)
        self.assertIn("does not count any more", self.service.outdated(self.task, late.call_id))

    def test_without_questions(self) -> None:
        self.cards.free = True
        self.site.pages["/shop"] = f"<title>Shop</title><button>Buy</button><a href='{self.at('/blank', 'other.localhost')}'>Other</a>"
        page = self.do("browser_open", url=self.at("/shop"))
        for what in ("Buy", "Other"):
            page = self.do("browser_open", url=self.at("/shop"))
            self.assertEqual(self.do("browser_click", element=self.number(page.text, what)).decision.verdict, Verdict.ALLOW)
        self.assertEqual(self.do("browser_open", url="https://unknown.example/").decision.verdict, Verdict.DENY)
        call = self.stop_at()  # nothing is saved yet, so only the user can do it
        self.enter(call, save=True)
        self.good.clear()
        self.posted.clear()
        self.service.close_task(self.task)
        self.cards.made.clear()
        signed_in = self.do("browser_sign_in", url=self.at("/home"))
        self.assertEqual((signed_in.decision.verdict, signed_in.risk), (Verdict.ALLOW, Risk.EXTERNAL))
        self.assertIn("Buddy entered the name and password that the user saved", signed_in.text)
        self.assertIn("Welcome Ada", signed_in.text)
        self.assertEqual((len(self.posted), self.cards.made), (1, []))

    def test_a_saved_password_is_tried_once_by_itself(self) -> None:
        self.cards.free = True
        self.service.logins.add(self.host, f"http://{self.host}", "ada", "old password")
        call = self.stop_at()
        self.assertEqual(len(self.posted), 1)
        self.assertIn("did not take the saved password", self.shown(call)["problem"])
        self.go_on(call, pop_up.NOT_NOW)
        self.service.about_sign_ins(self.task).declined.clear()
        self.stop_at()
        self.assertEqual(len(self.posted), 1)

    def test_a_sign_in_that_appears_after_the_decision(self) -> None:
        """The card said that only an address is opened. A sign-in that another task has saved since then needs its own card."""
        def saved() -> None:
            self.service.sign_ins.add(self.host, f"http://{self.host}", {"cookies": [], "origins": []})
        with mock.patch.object(browser, "_open_risk", return_value=Risk.EXTERNAL):  # as for a site that only "*" allows
            outcome = self.do("browser_sign_in", between=saved, url=self.at("/home"))
        self.assertIn("since a moment ago", outcome.text)


class ReviewTest(LoginCase):
    """What the review of 0.4.1 found."""

    def site_with(self, answer: Any, page: str = PAGE) -> None:
        """A page to sign in at /login, and what the site says after the entry."""
        def app(request: Any, cookies: dict[str, str], form: dict[str, str]) -> Any:
            if not form:
                return 200, [], page
            self.posted.append(("/login", form))
            return answer(form)
        self.site.apps["/login"] = app

    def test_a_page_about_an_error_is_no_sign_in(self) -> None:
        for number, (status, path, text) in enumerate(((200, "/login", "Wrong user name or password."), (401, "/login", "No."), (200, "/sorry", "Kullan\u0131c\u0131 ad\u0131 veya \u015fifre hatal\u0131."))):
            with self.subTest(text=text):
                self.site.pages["/sorry"] = f"<title>Shop</title><p>{text}</p><a href=/login>Try it once more</a>"
                self.site_with(lambda form: (302, [("Location", path)], "") if path != "/login" else (status, [], f"<title>Shop</title><p>{text}</p>"))
                self.service.close_task(self.task)
                self.assertEqual(self.enter(self.stop_at("/login"), secret=f"totally wrong {number}", save=True), {"state": "done", "saved": False, "problem": ""})
                self.assertEqual(self.service.signins(), [])

    def test_a_slow_site(self) -> None:
        """It turns its fields off while it checks, or does nothing at all. Buddy waits for the answer, and does not take silence for a yes or a no."""
        page = """<title>Sign in</title><form id=f><input name=user aria-label=User><input type=password name=password><button>Sign in</button></form><p id=m></p><script>
f.onsubmit = async (e) => { e.preventDefault(); const off = %s; const body = new URLSearchParams(new FormData(f)); if (off) for (const x of f.elements) x.disabled = true;
const r = await fetch('/check', {method: 'POST', body}); if (r.ok) location.href = '/home'; else { m.textContent = 'Wrong password'; for (const x of f.elements) x.disabled = false; } };</script>"""

        def check(_request: Any, _cookies: Any, form: dict[str, str]) -> Any:
            time.sleep(5)
            return (200, [self.session_cookie()], "ok") if form.get("password") == SECRET else (403, [], "no")
        self.site.apps["/check"] = check
        with mock.patch.object(pop_up, "REACT_SECONDS", 2.0):
            for off in ("true", "false"):
                self.service.close_task(self.task)
                self.site_with(None, page % off)
                call = self.stop_at("/login")
                self.assertEqual(self.enter(call, secret="bad", save=True)["state"], "again", off)
                self.assertEqual(self.service.signins(), [])
                self.assertEqual(self.enter(call), {"state": "done", "saved": False, "problem": ""}, off)
            with mock.patch.object(pop_up, "ANSWER_SECONDS", 1.0):
                self.service.close_task(self.task)
                self.assertIn("not answered yet", self.enter(self.stop_at("/login"))["problem"])

    def test_a_code_page_that_comes_late(self) -> None:
        self.site.pages["/wait"] = "<title>Shop</title><p>Please wait</p>"
        self.site.pages["/code"] = "<title>Shop</title><p>We sent a verification code to your phone.</p><form method=post action=/login><input name=code placeholder=Code><button>Send</button></form>"
        self.site_with(lambda form: (302, [self.session_cookie(), ("Location", "/home")], "") if form.get("code") else (302, [("Location", "/wait")], ""))
        call = self.stop_at("/login")
        self.enter(call)
        self.go_on(call)
        call = self.stop_at("/code")
        self.assertEqual((self.shown(call)["kind"], self.cards.made[-1].summary), ("code", f"Enter a code for {self.host}"))
        self.assertEqual(self.enter(call, name="", secret="4711")["state"], "done")

    def test_a_field_of_a_payment_is_no_code(self) -> None:
        pay = """<title>Pay</title><form method=post action=/pay><label>Card number <input name=cardnumber></label><label>Security code <input name=cvv></label><button>Pay now</button></form>"""
        for fields in (pay, "<title>Keys</title><form method=post action=/pay><label>API key <input name=key></label><button>Save</button></form>"):
            self.site_with(lambda form: (200, [self.session_cookie()], fields))
            self.service.close_task(self.task)
            self.assertEqual(self.enter(self.stop_at("/login"))["state"], "done")
        self.assertNotIn("/pay", [path for _method, _host, path in self.site.requests])
        hints = lambda *texts, **more: {"texts": texts, **more}
        for good in (hints("Do\u011frulama kodu"), hints("SMS code"), hints("x", auto="one-time-code"), hints("Enter the 6-digit code"), hints("G\u00fcvenlik kodu")):
            self.assertTrue(private.one_time_code(good), good)
        for bad in (hints("Discount code", "code"), hints("Postal code", "kod"), hints("Kod"), hints("CVV security code"), hints("Card PIN"), hints("API key"), hints("Discount code"), hints("Kart no"), hints("x", auto="cc-csc"), hints("Password"), hints("Son kullanma tarihi")):
            self.assertFalse(private.one_time_code(bad), bad)

    def test_a_form_that_the_site_answers_late(self) -> None:
        """An ordinary form, without a script. The browser itself waits for the next page."""
        def slow(form: dict[str, str]) -> Any:
            time.sleep(6)
            return (302, [self.session_cookie(), ("Location", "/home")], "") if form["password"] == SECRET else (200, [], PAGE)
        button = PAGE.replace("<form method=post>", "<form method=post id=f><button type=button onclick='f.submit()' id=b>Sign in</button>").replace("<button>Sign in</button>", "")
        for page in (PAGE, button.replace("</form>", "</form><script>f.append(b)</script>")):
            self.posted.clear()
            self.site_with(slow, page)
            self.assertEqual(self.enter(self.fresh("/login"), save=True), {"state": "done", "saved": True, "problem": ""})
            self.assertEqual(len(self.posted), 1)

    def test_what_comes_after_the_sign_in_is_no_code(self) -> None:
        for number, field_ in enumerate(("Discount code <input name=code>", "<input name=kod placeholder=Kod>", "Postal code <input id=code>")):
            self.site.pages[f"/after{number}"] = f"<title>Shop</title><p>Welcome</p><a href=/out>Log out</a><form><label>{field_}</label><button>Go</button></form>"
            self.site_with(lambda form: (302, [self.session_cookie(), ("Location", f"/after{number}")], ""))
            self.assertEqual(self.enter(self.fresh("/login"), save=True), {"state": "done", "saved": True, "problem": ""}, field_)
        self.site.pages["/transfer"] = "<title>Confirm your transfer of 50.000 TL</title><form><label>SMS onay kodu <input name=sms></label><button>Send</button></form>"
        self.assertIsInstance(self.do("browser_open", url=self.at("/transfer")).result, ToolResult)

    def test_open_it_again_is_no_refusal(self) -> None:
        call = self.stop_at()
        result = self.go_on(call, pop_up.OPEN_AGAIN)
        self.assertIn("Open it again", result.text)
        self.stop_at()

    def test_more_words_about_an_error(self) -> None:
        for text in ("Bad credentials", "Login error. Please check your entry.", "Too many attempts", "Kullanici bulunamadi", "We do not recognise this user.", "Bilgilerinizi kontrol ediniz."):
            self.site.pages["/result"] = f"<title>Shop</title><p>{text}</p>"
            self.site_with(lambda form: (302, [self.session_cookie(), ("Location", "/result")], ""))
            self.assertFalse(self.enter(self.fresh("/login"), secret="totally wrong", save=True)["saved"], text)

    def test_a_good_saved_password_stays_good(self) -> None:
        saved = lambda: (login := self.service.logins.load(self.host)) and (login.password, login.refused)
        self.site.pages["/board"] = "<title>Board</title><p>Last failed login: none</p><a href=/out>\u00c7\u0131k\u0131\u015f</a>"
        for answer, page in ((lambda form: (302, [("Location", "/board")], ""), PAGE), (lambda form: (503, [], "<title>Shop</title><p>Maintenance</p>"), PAGE),
                             (None, PAGE.replace("<button>", "<button disabled>"))):
            self.site_with(answer, page)
            call = self.fresh("/login")
            self.service.logins.add(self.host, f"http://{self.host}", "ada", SECRET)
            self.enter(call, name="", secret="", save=True)
            self.assertEqual(saved(), (SECRET, False))
        self.assertIn("Nothing was sent", self.enter(call, name="", secret="")["problem"])
        self.site_with(lambda form: (200, [], PAGE))
        self.service.close_task(self.task)
        self.enter(self.stop_at("/login"), secret="a slip of the finger")
        self.assertEqual(saved(), (SECRET, False))
        other, real = f"other.localhost:{self.site.port}", pop_up._after

        async def forget(*args: Any) -> Any:
            self.service.forget_signin(other)
            return await real(*args)
        with mock.patch.object(pop_up, "_after", forget):
            self.site_with(lambda form: (302, [self.session_cookie(), ("Location", "/home")], ""))
            self.assertTrue(self.enter(self.fresh("/login"), save=True)["saved"])

    def test_several_tasks_at_once(self) -> None:
        self.cards.free = True
        self.service.logins.add(self.host, f"http://{self.host}", "ada", "old password")
        names = [f"{self.task}-{number}" for number in range(3)]
        for name in names:
            self.addCleanup(self.service.close_task, name)
        threads = [threading.Thread(target=self.do, args=("browser_open",), kwargs={"task": name, "url": self.at("/home")}) for name in names]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(90)
        self.assertEqual((len(self.posted), len(self.cards.made)), (1, 3))

    def test_not_now_holds_for_a_child_task(self) -> None:
        self.go_on(self.stop_at(), pop_up.NOT_NOW)
        child = f"{self.task}-child"
        self.cards.parents[child] = self.task
        self.addCleanup(self.service.close_task, child)
        self.assertIn("chose not to sign in", self.do("browser_open", task=child, url=self.at("/home")).text)

    def test_the_password_stays_hidden_after_an_interrupted_step(self) -> None:
        self.enter(self.stop_at())
        self.service._close_pages(self.task)
        self.site.pages["/show"] = f"<title>x</title><p>Yours is {SECRET}.</p>"
        self.assertIn("Yours is (hidden).", self.do("browser_open", url=self.at("/show")).text)
        self.assertNotIn(self.task, self.service.sign_in_cards)

    def test_an_address_in_an_older_encoding(self) -> None:
        found = engine.spellings("\u015fifre 9")
        for text in ("\u015fifre 9", "%FEifre+9", "%c5%9fifre%209", "\\u015fifre 9"):
            self.assertEqual(found.sub("-", f"a={text}&b"), "a=-&b")

    def test_fields_that_open_when_somebody_goes_into_them(self) -> None:
        for event in ("onfocus", "onclick"):
            trick = f"readonly {event}=\"this.removeAttribute('readonly')\""
            self.posted.clear()
            self.site_with(lambda form: (302, [self.session_cookie(), ("Location", "/home")], ""), PAGE.replace("name=user", f"name=user {trick}").replace("name=password", f"name=password {trick}"))
            self.assertEqual(self.enter(self.fresh("/login"))["state"], "done")
            self.assertEqual(self.posted[0][1], {"user": "ada", "password": SECRET})

    def test_a_line_that_stays_open(self) -> None:
        """An app without a new address that keeps asking its server for news."""
        def news(_request: Any, _cookies: Any, _form: Any) -> Any:
            time.sleep(8)
            return 200, [], "none"
        self.site.apps["/news"] = news
        self.site_with(None, PAGE + "<script>document.forms[0].onsubmit = (e) => { e.preventDefault(); localStorage.token = Math.random(); document.body.innerHTML = '<h1>Inside</h1>'; fetch('/news'); }</script>")
        began = time.monotonic()
        self.assertEqual(self.enter(self.stop_at("/login"))["state"], "done")
        self.assertLess(time.monotonic() - began, 8)

    def test_a_password_field_out_of_sight(self) -> None:
        hidden = "<div style='position:absolute;left:-5000px'><input type=password name=password></div>"
        self.site_with(lambda form: (302, [self.session_cookie(), ("Location", "/home")], "") if form.get("password") == SECRET else (200, [], PAGE.replace("<label>Name <input name=user></label>", "")),
                       f"<title>Sign in</title><form method=post><label>E-mail <input type=email name=user></label>{hidden}<button>Next</button></form>")
        call = self.stop_at("/login")
        self.assertEqual(self.shown(call)["kind"], "name")
        self.assertIn("Nothing was sent", self.enter(call, name="no address")["problem"])
        self.assertEqual(self.enter(call, name="ada@example.com")["state"], "done")
        self.assertEqual([form.get("password", "") for _path, form in self.posted], ["", SECRET])

    def test_a_message_box_over_the_form(self) -> None:
        """It turns the page behind it to aria-hidden, but the form is still there."""
        page = PAGE.replace("<form", "<main id=m><form id=f").replace("</form>", "</form></main>") + """<script>f.onsubmit = async (e) => { e.preventDefault(); m.setAttribute('aria-hidden', 'true');
const box = document.createElement('div'); box.textContent = 'Please wait'; document.body.append(box); const r = await fetch('/check', {method: 'POST', body: new URLSearchParams(new FormData(f))});
if (r.ok) location.href = '/home'; else box.textContent = 'Wrong password'; };</script>"""

        def check(_request: Any, _cookies: Any, form: dict[str, str]) -> Any:
            time.sleep(3)
            return (200, [self.session_cookie()], "ok") if form.get("password") == SECRET else (403, [], "no")
        self.site.apps["/check"] = check
        self.site_with(None, page)
        call = self.stop_at("/login")
        self.assertEqual(self.enter(call, secret="bad", save=True)["state"], "again")
        self.assertEqual((self.shown(call)["kind"], self.shown(call)["has_name"]), ("password", True))
        self.assertEqual(self.enter(self.fresh("/login"), save=True), {"state": "done", "saved": True, "problem": ""})

    def test_a_refused_password_is_marked_also_without_a_form(self) -> None:
        self.cards.free = True
        self.site_with(lambda form: (200, [], "<title>Shop</title><a href=/me>My account</a><p>Wrong user name or password</p>"))
        self.service.logins.add(self.host, f"http://{self.host}", "ada", "old password")
        for _ in range(3):
            self.service.close_task(self.task)
            self.do("browser_open", url=self.at("/login"))
        self.assertEqual((len(self.posted), self.service.logins.load(self.host).refused), (1, True))
        self.assertFalse(self.enter(self.fresh("/login"), secret="totally wrong", save=True)["saved"])

    def test_child_tasks_at_once_with_the_right_password(self) -> None:
        self.cards.free = True
        self.service.logins.add(self.host, f"http://{self.host}", "ada", SECRET)
        names, texts = [f"{self.task}-{number}" for number in range(3)], []
        for name in names:
            self.cards.parents[name] = self.task
            self.addCleanup(self.service.close_task, name)
        threads = [threading.Thread(target=lambda name=name: texts.append(self.do("browser_sign_in", task=name, url=self.at("/home")).text)) for name in names]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(90)
        self.assertEqual((len([text for text in texts if "Welcome Ada" in text]), self.cards.made), (3, []))

    def test_an_end_in_the_middle_is_quick(self) -> None:
        self.site_with(lambda form: (time.sleep(12), (200, [], PAGE))[1])
        call, cancel, began = self.stop_at("/login"), threading.Event(), time.monotonic()
        threading.Timer(1.5, cancel.set).start()
        with self.assertRaises(errors.BrowserError):
            pop_up.enter(self.service, self.task, call, self.host, 0, "ada", SECRET, True, cancel)
        self.assertLess(time.monotonic() - began, 10)
        self.assertEqual(self.service.signins(), [])

    def test_an_entry_that_never_left_says_nothing_about_the_password(self) -> None:
        cover = "<div style='position:fixed;inset:0;background:#fff8'>Cookies?</div><script>setInterval(() => fetch('/blank'), 300)</script>"
        self.site.pages["/login4"] = f"<title>Sign in</title><input id=u aria-label=User><input id=p type=password><button type=button onclick='document.title=1'>Sign in</button>{cover}"
        self.service.logins.add(self.host, f"http://{self.host}", "ada", SECRET)
        call = self.stop_at("/login4")
        self.assertIn("Nothing was sent", self.enter(call, name="", secret="")["problem"])
        self.assertFalse(self.service.logins.load(self.host).refused)

    def test_a_code_page_that_is_built_slowly(self) -> None:
        self.site.apps["/part"] = lambda *_all: (time.sleep(5), (200, [], "x"))[1]
        self.site.pages["/verify"] = "<title>Shop</title><script>fetch('/part').then(() => { document.body.innerHTML = '<form method=post action=/login><label>Verification code <input name=code></label><button>Send</button></form>'; })</script>"
        self.site_with(lambda form: (302, [self.session_cookie(), ("Location", "/home" if form.get("code") else "/verify")], ""))
        call = self.stop_at("/login")
        self.assertEqual((self.enter(call, save=True)["state"], self.shown(call)["kind"]), ("next", "code"))

    def test_two_entries_at_once(self) -> None:
        """The first leads to another site. The second was meant for the first one, so it goes nowhere."""
        other = self.at("/login", "other.localhost")
        self.site.pages["/other"] = f"<script>location.href = '{other}'</script>"
        self.site_with(lambda form: (302, [("Location", "/other")], ""))
        call, results = self.stop_at("/login"), []

        def one() -> None:
            try:
                results.append(self.service.enter_login(self.task, call, self.host, 0, "ada", SECRET, True)["state"])
            except errors.BrowserError as error:
                results.append(str(error))
        threads = [threading.Thread(target=one) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        self.assertEqual(sorted(results), ["The page asks for something else now. Look at it again.", "next"])
        self.assertEqual((len(self.posted), self.shown(call)["host"]), (1, f"other.localhost:{self.site.port}"))

    def test_not_now_holds_after_an_interrupted_step(self) -> None:
        self.go_on(self.stop_at(), pop_up.NOT_NOW)
        self.service._close_pages(self.task)  # what an interrupt and a timeout do
        self.assertIn("chose not to sign in", self.do("browser_open", url=self.at("/home")).text)
        self.service.close_task(self.task)
        self.stop_at()  # a new task

    def test_a_denied_question_counts_as_not_now(self) -> None:
        self.cards.approval_for_call(self.stop_at()).status = ApprovalStatus.DENIED
        self.assertIn("chose not to sign in", self.do("browser_open", url=self.at("/home")).text)

    def test_forget_wins_against_a_sign_in_that_is_running(self) -> None:
        real = pop_up._after

        async def forget(*args: Any) -> Any:
            found = await real(*args)
            self.service.logins.forget(self.host)
            self.service.sign_ins.forget(self.host)
            return found
        self.service.logins.add(self.host, f"http://{self.host}", "ada", SECRET)
        with mock.patch.object(pop_up, "_after", forget):
            self.assertEqual(self.enter(self.stop_at(), save=True), {"state": "done", "saved": False, "problem": ""})
        self.assertEqual(self.service.signins(), [])

    def test_every_spelling_of_the_password_is_hidden(self) -> None:
        self.site.pages["/login"] = "<title>Sign in</title><form><input name=user aria-label=User><input type=password name=pw><button>Go</button></form><script>if (location.search) document.body.innerHTML = `<a href='/x${location.search}'>${location.search}</a>`</script>"
        del self.site.apps["/login"]
        for secret in ("Gar*den!9", "Gar~d'en9", "\u015fif re(1)"):
            self.service.close_task(self.task)
            call = self.stop_at("/login")
            self.enter(call, secret=secret)
            self.assertNotIn("pw=", self.script("location.href"))
            text = self.go_on(call).text
            self.assertIn("(hidden)", text)
            self.assertNotRegex(text, r"Gar.d|%C5%9Fif|re\(1")
            guess = self.do("browser_wait", text=secret, seconds=1).text, self.do("browser_wait", text="something", seconds=1).text
            self.assertEqual(guess[0], guess[1])

    def test_an_old_password_is_not_tried_in_every_task(self) -> None:
        self.cards.free = True
        self.service.logins.add(self.host, f"http://{self.host}", "ada", "old password")
        for _ in range(3):
            self.service.close_task(self.task)
            self.stop_at()
        self.assertEqual(len(self.posted), 1)
        self.assertEqual([record["by"] for record in self.env.audit.records if record.get("action") == "sign_in" and record["task_id"] == self.task], ["Buddy"])
        self.assertFalse(self.shown(self.ctx.call_id)["saved"])

    def test_the_right_field_for_the_name(self) -> None:
        trap = "<div style='position:absolute;left:-5000px'><input name=website aria-label=Website></div>"
        for fields, wanted in (("<input name=user aria-label=User>" + trap, "user"), ("<input name=user aria-label=User><input name=company aria-label=Company>", "user"),
                               ("<input type=number name=customer aria-label='Customer number'>", "customer"), ("<input name=q aria-label=Search><input name=who>", "who")):
            with self.subTest(wanted=wanted, fields=fields):
                self.posted.clear()
                self.site_with(lambda form: (302, [self.session_cookie(), ("Location", "/home")], ""), f"<title>Sign in</title><form method=post>{fields}<input type=password name=password><button>Go</button></form>")
                self.service.close_task(self.task)
                self.enter(self.stop_at("/login"), name="4711")
                self.assertEqual({key: value for key, value in self.posted[0][1].items() if value}, {wanted: "4711", "password": SECRET})

    def test_a_button_that_wakes_up_late(self) -> None:
        for label, form in (("Oturum a\u00e7\u0131n", "div"), ("\u00dcye Giri\u015fi", "div"), ("Sign in to your account", "div"), ("Go", "form")):
            with self.subTest(label=label):
                self.site.pages["/login3"] = f"""<title>Sign in</title><{form} id=f><input id=u aria-label=User><input id=p type=password><button type=button onclick="document.title='wrong one'">Sign in with Google</button>
<button id=b disabled>{label}</button></{form}><script>const go = (e) => {{ e.preventDefault(); document.cookie = 'in=' + Math.random(); location.href = '/blank'; }}; {'f.onsubmit = go' if form == 'form' else 'b.onclick = go'};
p.oninput = () => setTimeout(() => b.disabled = !u.value, 400)</script>"""
                self.assertTrue(self.enter(self.fresh("/login3"), save=True)["saved"], label)

    def test_given_back_without_signing_in(self) -> None:
        self.service.sign_ins.add(self.host, f"http://{self.host}", {"cookies": [], "origins": []})
        self.service.sign_ins.note(self.host, self.service.sign_ins.load(self.host).version, run_out=True)
        before, call = self.service.sign_ins.load(self.host), self.stop_at()
        self.site.requests.clear()
        self.service.login_by_hand(self.task, call, True)
        self.wait_open()
        self.service.end_hand_window(save=True)
        self.assertFalse(self.service.login_done(self.task, call))
        self.assertEqual(self.service.sign_ins.load(self.host), before)
        self.assertIn("still asks", self.shown(call)["problem"])

    def test_saving_that_fails_does_not_spoil_the_sign_in(self) -> None:
        call = self.stop_at()
        with mock.patch.object(self.service.logins, "add", side_effect=errors.BrowserError("The password could not be saved (disk full).")):
            self.assertEqual(self.enter(call, save=True), {"state": "done", "saved": False, "problem": "The password could not be saved (disk full)."})
        self.assertIn("Welcome Ada", self.go_on(call).text)


class LoopTest(LoginCase):
    """The real loop, policy, store and answer. Nothing that the user entered may be in the database or go to the model."""

    def test_through_the_loop(self) -> None:
        for free in (False, True):
            with self.subTest(free=free):
                self.good.clear()
                folder = self.workspace / str(free)
                folder.mkdir()
                store = Store(folder / "buddy.db")
                self.addCleanup(store.close)
                if free:
                    set_all_commands(store, self.env.audit, True, "page")
                config = dataclasses.replace(self.config, api=Api(base_url="http://127.0.0.1:1/v1", model="fake"), web=Web(port=self.env.own.port))
                seen: list[str] = []

                def click(messages: Any, _cancel: Any) -> Any:
                    seen.append(json.dumps(messages))
                    return calls(("browser_click", {"element": self.number(messages[-1]["content"], '"Order"')}))
                model = FakeLLM(calls(("browser_open", {"url": self.at("/home")})), click, say("finished"))
                loop = AgentLoop(config, store, self.env.audit, model, self.tools, Policy(store), {"browser": self.service})
                task = store.create_task("Order", self.workspace)
                self.addCleanup(self.service.close_task, task.id)
                loop.run(store.claim_next_task(), threading.Event())
                (card,) = store.list_approvals()
                self.assertEqual((card.kind, store.get_task(task.id).status), (ApprovalKind.QUESTION, TaskStatus.WAITING_INPUT))
                self.assertEqual(self.service.enter_login(task.id, card.call_id, self.host, 0, "ada", SECRET, False)["state"], "done")
                store.decide_approval(card.id, ApprovalStatus.ANSWERED, "user", pop_up.SIGNED_IN)
                loop.run(store.claim_next_task(), threading.Event())
                if not free:
                    (card,) = store.list_approvals()
                    self.assertIn("Order", card.summary)
                    store.decide_approval(card.id, ApprovalStatus.APPROVED, "user")
                    loop.run(store.claim_next_task(), threading.Event())
                self.assertEqual((store.get_task(task.id).result, store.list_approvals()), ("finished", []))
                self.assertEqual(self.service.call(task.id, lambda session: session.current().page.title(), 15), "pressed")
                self.assertIn("Welcome Ada", seen[0])
                kept = b"".join(path.read_bytes() for path in folder.iterdir())
                self.assertNotIn(SECRET, seen[0] + str(self.env.audit.records))
                self.assertNotIn(SECRET.encode(), kept)


class StoreTest(unittest.TestCase):
    def setUp(self) -> None:
        from tempfile import TemporaryDirectory
        from pathlib import Path

        folder = TemporaryDirectory(prefix="buddy-login-", ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.logins = signins.Logins(Path(folder.name) / "signins")

    def test_kept_encrypted_and_only_under_its_name(self) -> None:
        self.assertEqual((self.logins.rows(), self.logins.load("a.example"), self.logins.forget("a.example")), ([], None, None))
        self.logins.add("a.example", "https://a.example", "ada", "ge\u00e7 & 1")
        self.assertEqual(self.logins.load("a.example").password, "ge\u00e7 & 1")
        self.assertNotIn("ge\u00e7", repr(self.logins.load("a.example")))
        path, = self.logins.folder.iterdir()
        self.assertNotIn(b"ada", path.read_bytes())
        self.assertNotIn("password", self.logins.rows()[0])
        shutil.copy(path, self.logins.folder / f"{signins._file_name('b.example')}.login")
        self.assertIsNone(self.logins.load("b.example"))
        self.assertEqual(self.logins.forget("b.example"), "")
        self.assertEqual(self.logins.forget("a.example"), "a.example")
        self.assertEqual(list(self.logins.folder.iterdir()), [])
