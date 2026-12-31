"""Desktop tools. No test moves the mouse, types, or brings a window to the front: input goes to a fake."""

from __future__ import annotations

import ctypes
import dataclasses
import struct
import threading
import time
import unittest
import zlib
from ctypes import wintypes
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from buddy import screen
from buddy.audit import AuditLog
from buddy.config import Api, Config, Web
from buddy.policy import Policy
from buddy.screen import Control, KeyEvent, MouseEvent, Window
from buddy.tools import desktop
from buddy.types import ApprovalStatus, Risk, ToolContext, ToolResult, Verdict

EDITOR = Window(100, 10, "editor.exe", "notes.txt - Editor", "EditorClass", (200, 100, 1000, 700))
BUDDY = Window(200, 20, "chrome.exe", "(1) Buddy", "Chrome_WidgetWin_1", (0, 0, 1920, 1080))
OTHER = Window(300, 30, "mail.exe", "Mail", "MailClass", (0, 0, 800, 600))


class FakeNative:
    """A desktop with three windows. Buddy's own page is in front, as it is when the user approves."""

    def __init__(self) -> None:
        self.table = {window.handle: window for window in (EDITOR, BUDDY, OTHER)}
        self.front = BUDDY.handle
        self.covering: int | None = None  # the window at every position, if not the one in front
        self.focus: Control | None = Control("Text", EDITOR.pid, False)
        self.at = Control("Save", EDITOR.pid, False)
        self.sent: list[KeyEvent | MouseEvent] = []
        self.higher: set[int] = set()
        self.locked = self.held = False
        self.may_activate = self.accepts = True
        self.after_send: Any = None
        self.owners: dict[int, int] = {}  # window -> the window that it belongs to
        self.paint: Any = lambda x, y: 0  # brightness of a pixel of a picture

    def windows(self) -> list[Window]:
        return list(self.table.values())

    def window(self, handle: int) -> Window | None:
        return self.table.get(handle)

    def foreground(self) -> int:
        return self.front

    def window_at(self, x: int, y: int) -> int:
        return self.front if self.covering is None else self.covering

    def owner_of(self, handle: int) -> int:
        return self.owners.get(handle, handle)

    def activate(self, handle: int) -> bool:
        if self.may_activate:
            self.front = handle
        return self.may_activate

    def monitors(self) -> list[screen.Rect]:
        return [(0, 0, 2800, 1400), (-1280, 0, 0, 1024)]

    def capture_screen(self, rect: screen.Rect, size: tuple[int, int]) -> bytes:
        if self.paint(0, 0) is not None and self.paint.__name__ == "<lambda>":
            return screen.encode_png(*size, bytes(size[0] * size[1] * 4))
        return screen.encode_png(*size, bytes(self.paint(x, y) for y in range(size[1]) for x in range(size[0]) for _byte in range(4)))

    def capture_window(self, window: Window, size: tuple[int, int]) -> bytes:
        return self.capture_screen(window.rect, size)

    def secure_desktop(self) -> bool:
        return self.locked

    def runs_higher(self, pid: int) -> bool:
        return pid in self.higher

    def own_windows(self) -> tuple[set[int], int]:
        return {1}, 0

    def focused_control(self) -> Control | None:
        return self.focus

    def control_at(self, x: int, y: int) -> Control | None:
        return self.at

    def modifiers_down(self) -> bool:
        return self.held

    def send(self, events: Any) -> bool:
        self.sent += events
        if self.after_send is not None:
            self.after_send()
        return self.accepts


class DesktopTest(unittest.TestCase):
    def setUp(self) -> None:
        self.config = Config(path=Path("C:/none/config.toml"), data_dir=Path("C:/none"), api=Api(images=True), web=Web())
        self.native = FakeNative()
        self.audit = AuditLog(self.config)  # used only to redact
        self.tools = {tool.name: tool for tool in desktop.tools(self.config, self.native)}
        self.approval: Any = None
        self.store = SimpleNamespace(list_rules=list, approval_for_call=lambda _call: self.approval,
                                     groups=SimpleNamespace(can=lambda _task: None))  # an ordinary task, not one of a Buddy
        self.policy = Policy(self.store)
        self.calls = 0
        self.cancel = threading.Event()
        self.services: dict[str, Any] = {}

    def context(self) -> ToolContext:
        self.calls += 1
        return ToolContext("task", f"call-{self.calls}", 0, Path("C:/none"), self.config, self.store, self.audit, self.cancel, self.services,
                           time.monotonic() + 60)

    def do(self, name: str, between: Any = None, **args: Any) -> tuple[ToolResult, str, str]:
        """The way of the loop: policy, card, second check, run."""
        tool, ctx = self.tools[name], self.context()
        decision, risk = self.policy.assess(tool, args, ctx)
        self.assertEqual(risk, Risk.CONTROL)
        if decision.verdict is Verdict.DENY:
            return ToolResult(decision.reason, is_error=True), "", ""
        self.assertEqual((decision.verdict, decision.offers), (Verdict.ASK, ()))
        summary, detail = tool.summary(args, ctx), tool.detail(args, ctx) if tool.detail else ""
        if between is not None:
            between()
        refusal = self.policy.forbidden(tool, args, ctx)
        return (ToolResult(refusal, is_error=True) if refusal else tool.run(args, ctx)), summary, detail

    def refused(self, expected: str, name: str, between: Any = None, **args: Any) -> None:
        result, _summary, _detail = self.do(name, between, **args)
        self.assertTrue(result.is_error)
        self.assertIn(expected, result.text)
        self.assertEqual(self.native.sent, [])

    def change(self, **values: Any) -> Any:
        return lambda: self.native.table.update({100: dataclasses.replace(EDITOR, **values)})


class SignInWindowTest(DesktopTest):
    """Buddy's own browser window, in which the user signs in to a site by hand."""

    def setUp(self) -> None:
        super().setUp()
        self.hand: dict[str, Any] | None = {"closed": False}
        self.native.table[400] = Window(400, 40, "chrome.exe", "Sign in - app.example", "Chrome_WidgetWin_1", (0, 0, 1000, 800))
        self.services["browser"] = SimpleNamespace(owns_process=lambda pid: pid == 40, hand_window=lambda: self.hand)

    def test_no_tool_acts_on_it(self) -> None:
        for name, args in (("desktop_type", {"text": "hello"}), ("desktop_key", {"key": "enter"}), ("desktop_scroll", {"direction": "down"}), ("desktop_screenshot", {})):
            self.refused("Buddy's own window", name, window=400, **args)
        self.assertIn('"Sign in - app.example" (chrome.exe), 1000 by 800 at 0, 0 [off limits]', self.do("desktop_windows")[0].text)
        self.assertFalse(self.do("desktop_key", window=100, key="enter")[0].is_error)  # other windows are as before

    def test_no_picture_of_the_screen_while_it_is_open(self) -> None:
        self.refused("sign in", "desktop_screenshot")
        self.assertFalse(self.do("desktop_screenshot", window=100)[0].is_error)
        self.hand = None
        self.refused("sign in", "desktop_screenshot", between=lambda: setattr(self, "hand", {"closed": False}))  # it opened after the approval
        self.hand = {"closed": True}
        self.assertFalse(self.do("desktop_screenshot")[0].is_error)


class LookingTest(DesktopTest):
    def test_window_list_marks_windows_that_are_off_limits(self) -> None:
        text = self.do("desktop_windows")[0].text
        self.assertIn('100: "notes.txt - Editor" (editor.exe), 800 by 600 at 200, 100\n', text)
        self.assertIn("in front [off limits]", text)
        self.assertIn("2: 1280 by 1024", text)

    def test_screenshot_is_scaled_and_named(self) -> None:
        result, summary, _detail = self.do("desktop_screenshot")
        self.assertIn("screen 1, with everything", summary)
        self.assertEqual(struct.unpack(">II", result.images[0][16:24]), (1400, 700))
        self.assertIn('window "Mail"', self.do("desktop_screenshot", window=300)[1])
        self.assertIn("2 screens", self.do("desktop_screenshot", screen=3)[0].text)

    def test_screenshot_needs_a_model_that_sees(self) -> None:
        self.config = dataclasses.replace(self.config, api=Api(images=False))
        self.assertIn("api.images", self.do("desktop_screenshot")[0].text)

    def test_no_picture_of_a_locked_pc(self) -> None:
        self.native.locked = True
        self.assertIn("locked", self.do("desktop_screenshot")[0].text)


class ClickTest(DesktopTest):
    def test_click_lands_on_the_scaled_position_in_the_approved_window(self) -> None:
        self.do("desktop_screenshot")  # one picture pixel is two screen pixels
        result, summary, detail = self.do("desktop_click", window=100, x=200, y=100, label="Save")
        self.assertFalse(result.is_error, result.text)
        self.assertIn('in "notes.txt - Editor" (editor.exe)', summary)
        self.assertIn("Position on the screen: 401, 201", detail)
        self.assertEqual(self.native.front, 100)
        self.assertEqual(self.native.sent, [MouseEvent(screen.MOUSE_MOVE, 401, 201), MouseEvent(screen.LEFT_DOWN), MouseEvent(screen.LEFT_UP)])

    def test_window_picture_buttons_and_double(self) -> None:
        self.do("desktop_screenshot", window=100)
        self.do("desktop_click", window=100, x=10, y=20, label="Save", button="right", double=True)
        self.assertEqual(self.native.sent[0], MouseEvent(screen.MOUSE_MOVE, 210, 120))
        self.assertEqual([event.flags for event in self.native.sent[1:]], [8, 16, 8, 16])

    def test_the_card_names_the_control_and_the_click_needs_it(self) -> None:
        self.native.front = 100
        self.do("desktop_screenshot")
        _result, summary, _detail = self.do("desktop_click", window=100, x=200, y=100, label="Save")
        self.assertIn('Click "Save" in', summary)
        self.native.sent.clear()
        self.refused('"Delete" is at this position, not "Save"', "desktop_click", lambda: setattr(self.native, "at", Control("Delete", 10, False)),
                     window=100, x=200, y=100, label="Save")

    def test_positions_that_make_no_sense(self) -> None:
        self.refused("Take a picture", "desktop_click", window=100, x=1, y=1)
        self.do("desktop_screenshot")
        self.refused("outside the last picture", "desktop_click", window=100, x=5000, y=1)
        self.refused("outside this window", "desktop_click", window=100, x=1, y=1)
        self.do("desktop_screenshot", window=300)
        self.refused("shows another window", "desktop_click", window=100, x=200, y=100, label="Save")

    def test_changes_after_the_approval(self) -> None:
        self.do("desktop_screenshot")
        click = {"window": 100, "x": 200, "y": 100, "label": "Save"}
        self.refused("moved", "desktop_click", self.change(rect=(0, 0, 800, 600)), **click)
        self.native.table[100] = EDITOR
        self.refused("is now", "desktop_click", self.change(title="bank.txt - Editor"), **click)
        self.native.table[100] = EDITOR
        self.refused("gone", "desktop_click", self.change(pid=99), **click)
        self.native.table[100] = EDITOR
        self.refused("covers", "desktop_click", lambda: setattr(self.native, "covering", 300), **click)
        self.native.covering = None
        self.refused("gone", "desktop_click", lambda: self.native.table.pop(100), **click)

    def test_scroll(self) -> None:
        self.do("desktop_scroll", window=100, direction="down", amount=2)
        self.assertEqual(self.native.sent, [MouseEvent(screen.MOUSE_MOVE, 600, 400)] + [MouseEvent(screen.WHEEL, data=-120)] * 2)


class KeyboardTest(DesktopTest):
    def typed(self) -> str:
        units = b"".join(event.code.to_bytes(2, "little") for event in self.native.sent if event.text and not event.up)
        return units.decode("utf-16-le")

    def test_type_unicode(self) -> None:
        text = "Merhaba dünya, şöyle: € and \U0001f600 in more than one piece"
        result, summary, detail = self.do("desktop_type", window=100, text=text)
        self.assertFalse(result.is_error, result.text)
        self.assertEqual(self.typed(), text)
        self.assertIn('Type "Merhaba', summary)
        self.assertIn(text, detail)

    def test_line_breaks_and_tabs_are_keys(self) -> None:
        self.do("desktop_type", window=100, text="a\r\nb\tc")
        self.assertEqual([event.code for event in self.native.sent if not event.text and not event.up], [0x0D, 0x09])
        self.assertEqual(self.typed(), "abc")

    def test_private_fields(self) -> None:
        for control in (Control("", 10, True), Control("Card number", 10, False), Control("Şifre", 10, False)):
            self.native.focus = control
            self.refused("Buddy never fills these in", "desktop_type", window=100, text="abc")
            self.refused("Buddy never fills these in", "desktop_key", window=100, key="a")
            self.refused("Buddy never fills these in", "desktop_key", window=100, key="ctrl+v")
        self.native.focus = None
        self.refused("cannot tell", "desktop_type", window=100, text="abc")
        self.refused("payment card", "desktop_type", window=100, text="4111 1111 1111 1111")
        with mock.patch.dict("os.environ", {"BUDDY_API_KEY": "test-key-0123456789"}):
            self.refused("API key", "desktop_type", window=100, text="x test-key-0123456789")

    def test_typing_stops_when_something_changes(self) -> None:
        for change, expected in ((lambda: setattr(self.native, "front", 300), "Another window came"),
                                 (lambda: setattr(self.native, "focus", Control("", 10, True)), "never fills"),
                                 (self.change(process="chrome.exe", title="Buddy"), "own window"),
                                 (lambda: self.cancel.set(), "told to stop")):
            self.setUp()
            self.native.after_send = change
            result = self.do("desktop_type", window=100, text="x" * 50)[0]
            self.assertTrue(result.is_error)
            self.assertIn(expected, result.text)
            self.assertIn("20 of 50", result.text)
            self.assertEqual(len(self.native.sent), 40)

    def test_combination(self) -> None:
        self.do("desktop_key", window=100, key="Ctrl+Shift+S")
        self.assertEqual(self.native.sent, [KeyEvent(0x11), KeyEvent(0x10), KeyEvent(0x53), KeyEvent(0x53, True),
                                            KeyEvent(0x10, True), KeyEvent(0x11, True)])
        for bad in ("ctrl+alt+delete", "win+l", "hyper+x", "ctrl+", "abc"):
            self.native.sent.clear()
            result = self.do("desktop_key", window=100, key=bad)[0]
            self.assertTrue(result.is_error, bad)
            self.assertEqual(self.native.sent, [])


class ReviewTest(DesktopTest):
    """What an independent review found."""

    def test_buddys_page_in_a_browser_of_any_vendor(self) -> None:
        for process, class_name, title in (
                ("browser.exe", "Chrome_WidgetWin_1", "(1) Buddy"), ("thorium.exe", "Chrome_WidgetWin_0", "Buddy - Thorium"),
                ("librewolf.exe", "MozillaWindowClass", "Buddy — LibreWolf"), ("zen.exe", "MozillaWindowClass", "(12) Buddy"),
                ("arc.exe", "Chrome_WidgetWin_1", "\u200bBuddy and 3 more pages - Work"), ("x.exe", "Chrome_WidgetWin_1", "127.0.0.1:8765 - X"),
                ("chrome.exe", "Other", "Buddy"), ("x.exe", "ApplicationFrameWindow", "Buddy")):
            self.native.table[400] = Window(400, 40, process, title, class_name, (0, 0, 1000, 800))
            self.refused("own window", "desktop_key", window=400, key="enter")
        self.native.table[400] = Window(400, 40, "chrome.exe", "Study buddy finder", "Chrome_WidgetWin_1", (0, 0, 1000, 800))
        self.assertFalse(self.do("desktop_key", window=400, key="enter")[0].is_error)

    def test_a_covered_place_needs_the_name_of_the_control(self) -> None:
        self.do("desktop_screenshot")
        self.refused("covers this position", "desktop_click", window=100, x=200, y=100)
        result, summary, detail = self.do("desktop_click", window=100, x=200, y=100, label="Save")
        self.assertFalse(result.is_error, result.text)
        self.assertIn('Click "Save"', summary)
        self.assertIn("the model says", detail)
        self.native.sent.clear()
        self.refused('not "Save"', "desktop_click", lambda: setattr(self.native, "at", Control("Delete everything", 10, False)),
                     window=100, x=200, y=100, label="Save")
        self.native.front = BUDDY.handle
        self.refused("does not say", "desktop_click", lambda: setattr(self.native, "at", None), window=100, x=200, y=100, label="Save")

    def test_a_visible_place_must_be_what_the_model_says(self) -> None:
        self.native.front = 100
        self.do("desktop_screenshot")
        self.refused('not "Open"', "desktop_click", window=100, x=200, y=100, label="Open")
        self.native.at = Control("", 10, False)
        detail = self.do("desktop_click", window=100, x=200, y=100)[2]
        self.assertIn("does not say what is there", detail)
        self.native.sent.clear()
        self.refused('"Delete" is at this position now', "desktop_click", lambda: setattr(self.native, "at", Control("Delete", 10, False)),
                     window=100, x=200, y=100)

    def test_another_window_of_the_same_program(self) -> None:
        other = Window(500, 10, "editor.exe", "Other document", "EditorClass", (0, 0, 2000, 1400))
        self.native.table[500] = other
        self.do("desktop_screenshot")
        self.refused("covers", "desktop_click", lambda: setattr(self.native, "covering", 500), window=100, x=200, y=100, label="Save")
        self.native.owners[500] = 100  # a menu or a dialog of the approved window
        self.assertFalse(self.do("desktop_click", window=100, x=200, y=100, label="Save")[0].is_error)

    def test_a_window_that_moved_after_the_picture(self) -> None:
        self.do("desktop_screenshot")
        self.native.table[100] = dataclasses.replace(EDITOR, rect=(0, 0, 900, 650))
        self.refused("moved", "desktop_click", window=100, x=200, y=100, label="Save")
        self.native.table[600] = dataclasses.replace(EDITOR, handle=600)
        self.refused("moved", "desktop_click", window=600, x=200, y=100, label="Save")

    def test_the_place_must_look_like_the_picture(self) -> None:
        def button(x: int, y: int) -> int:
            return 200 if 280 <= x < 330 and 280 <= y < 310 else 20

        def another(x: int, y: int) -> int:
            return 20 if 280 <= x < 330 and 280 <= y < 310 else 200

        def caret(x: int, y: int) -> int:
            return 255 if x == 300 and 285 <= y < 300 else button(x, y)

        def elsewhere(x: int, y: int) -> int:
            return 255 if y < 200 else button(x, y)

        self.native.at = Control("", 10, False)  # a program that says nothing about its controls
        for now, works in ((button, True), (caret, True), (elsewhere, True), (another, False)):
            self.native.paint, self.native.front = button, 100
            self.native.sent.clear()
            self.do("desktop_screenshot", window=100)
            result = self.do("desktop_click", lambda: setattr(self.native, "paint", now), window=100, x=305, y=295)[0]
            self.assertEqual(not result.is_error, works, now.__name__)
            self.assertEqual(bool(self.native.sent), works, now.__name__)
            if not works:
                self.assertIn("looks different from the picture", result.text)

    def test_the_whole_row_must_look_like_the_picture(self) -> None:
        """A list of names with a Delete button in each row: the name stands far from the button."""
        def row(name: int) -> Any:
            def paint(x: int, y: int) -> int:
                if 760 <= x < 790 and 285 <= y < 305:
                    return 200  # the button
                return 230 if 40 <= x < 100 and 288 <= y < 300 and (x * name + y * 3) % 7 < 3 else 20  # the strokes of a name
            return paint

        def far_below(x: int, y: int) -> int:
            return 230 if y > 400 else row(2)(x, y)

        def caret(x: int, y: int) -> int:
            return 255 if x == 300 and 285 <= y < 300 else row(2)(x, y)

        self.native.at = Control("Delete", 10, False)
        for name, now, works in (("same", row(2), True), ("another name", row(5), False), ("far below", far_below, True), ("caret", caret, True)):
            self.native.paint, self.native.front = row(2), 100
            self.native.sent.clear()
            self.do("desktop_screenshot", window=100)
            result = self.do("desktop_click", lambda: setattr(self.native, "paint", now), window=100, x=775, y=295)[0]
            self.assertEqual((not result.is_error, bool(self.native.sent)), (works, works), name)

    def test_private_names_are_the_same_as_in_the_browser(self) -> None:
        for name in ("6-digit code", "Onay kodu", "ONAY KODU", "Expiry date", "Tek kullanımlık şifre", "Güvenlik kodu", "Login code"):
            self.native.focus = Control(name, 10, False)
            self.refused("never fills these in", "desktop_type", window=100, text="123456")
        for name in ("Postcode", "Project code", "Search"):
            self.native.focus = Control(name, 10, False)
            self.assertFalse(self.do("desktop_type", window=100, text="a")[0].is_error, name)

    def test_the_focus_must_be_in_the_approved_window(self) -> None:
        self.native.focus = Control("Text", 999, False)
        self.refused("another program", "desktop_type", window=100, text="abc")

    def test_programs_that_hang_cannot_pile_up_threads(self) -> None:
        release = threading.Event()
        self.addCleanup(release.set)
        before = threading.active_count()
        for _turn in range(12):
            self.assertIsNone(screen._with_limit(lambda: release.wait(20), 0.02))
        self.assertLessEqual(threading.active_count() - before, 4)
        release.set()
        time.sleep(0.3)
        self.assertEqual(screen._with_limit(lambda: "works again"), "works again")

    def test_window_titles_are_redacted_before_they_are_cut(self) -> None:
        key = "Zq7mXw2Rk9Tb4Lp8Vn3Hc6Yd1Gf5Js0A"
        with mock.patch.dict("os.environ", {"BUDDY_API_KEY": key}):
            for before in (0, 120, 130, 140):
                self.native.table[100] = dataclasses.replace(EDITOR, title=f"{'t' * before} {key} - Editor")
                self.native.at = Control(f"{'c' * before} {key}", 10, False)
                self.native.front = 100
                self.do("desktop_screenshot")
                texts = [self.do("desktop_windows")[0].text, self.do("desktop_click", window=100, x=200, y=100)[0].text,
                         self.do("desktop_key", self.change(title=f"{'u' * before} {key}"), window=100, key="enter")[0].text]
                for text in texts:
                    self.assertFalse(any(key[start:start + 6] in text for start in range(len(key) - 5)), text)

    def test_the_card_shows_the_text_exactly(self) -> None:
        text = "Bearer abcdef0123456789abcdef  two spaces\u200b"
        detail = self.do("desktop_type", window=100, text=text)[2]
        self.assertIn(f"\n{text}\n", detail)


class LimitsTest(DesktopTest):
    def test_windows_that_are_never_touched(self) -> None:
        for window, expected in (
                (BUDDY, "own window"), (dataclasses.replace(OTHER, pid=1), "own window"),
                (dataclasses.replace(OTHER, process="consent.exe"), "security prompt"),
                (dataclasses.replace(OTHER, class_name="Credential Dialog Xaml Host"), "security prompt"),
                (dataclasses.replace(OTHER, process=""), "more rights")):
            self.native.table[window.handle] = window
            self.refused(expected, "desktop_type", window=window.handle, text="x")
        self.native.higher.add(10)
        self.refused("more rights", "desktop_key", window=100, key="enter")
        self.refused("no window 5", "desktop_key", window=5, key="enter")

    def test_a_program_named_buddy_is_not_buddys_page(self) -> None:
        self.native.table[100] = dataclasses.replace(EDITOR, title="buddy.txt - Editor")
        self.assertFalse(self.do("desktop_key", window=100, key="enter")[0].is_error)

    def test_states_in_which_nothing_is_sent(self) -> None:
        for name, value, expected in (("locked", True, "locked"), ("may_activate", False, "to the front")):
            self.setUp()
            self.refused(expected, "desktop_key", lambda: setattr(self.native, name, value), window=100, key="enter")
        self.setUp()
        self.refused("holding", "desktop_key", lambda: setattr(self.native, "held", True), window=100, key="enter")
        self.setUp()
        self.native.accepts = False
        self.assertIn("did not accept", self.do("desktop_key", window=100, key="enter")[0].text)

    def test_an_approval_from_before_a_restart(self) -> None:
        self.approval = SimpleNamespace(status=ApprovalStatus.APPROVED)
        self.refused("restarted", "desktop_key", window=100, key="enter")

    def test_running_without_the_checks_and_running_twice(self) -> None:
        tool, ctx, args = self.tools["desktop_key"], self.context(), {"window": 100, "key": "enter"}
        self.assertTrue(tool.run(args, ctx).is_error)
        self.assertIsNone(tool.forbid(args, ctx))
        self.assertFalse(tool.run(args, ctx).is_error)
        self.assertTrue(tool.run(args, ctx).is_error)


class ScreenTest(unittest.TestCase):
    """The real Windows calls that only look."""

    def decode(self, png: bytes) -> tuple[int, int, bytes]:
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        position, data, width, height = 8, b"", 0, 0
        while position < len(png):
            length, kind = struct.unpack(">I4s", png[position:position + 8])
            body = png[position + 8:position + 8 + length]
            self.assertEqual(zlib.crc32(kind + body), struct.unpack(">I", png[position + 8 + length:position + 12 + length])[0])
            if kind == b"IHDR":
                width, height = struct.unpack(">II", body[:8])
            elif kind == b"IDAT":
                data += body
            position += 12 + length
        raw = zlib.decompress(data)
        self.assertEqual(len(raw), height * (width * 3 + 1))
        return width, height, raw

    def test_png_has_the_right_colours(self) -> None:
        blue, red = b"\xff\x00\x00\x00", b"\x00\x00\xff\x00"
        self.assertEqual(self.decode(screen.encode_png(2, 1, blue + red)), (2, 1, b"\0\x00\x00\xff\xff\x00\x00"))
        with self.assertRaises(ValueError):
            screen.encode_png(2, 2, b"")

    def test_input_layout_matches_windows(self) -> None:
        class Mouse(ctypes.Structure):
            _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("data", wintypes.DWORD), ("flags", wintypes.DWORD),
                        ("time", wintypes.DWORD), ("extra", ctypes.c_size_t)]

        class Key(ctypes.Structure):
            _fields_ = [("vk", wintypes.WORD), ("scan", wintypes.WORD), ("flags", wintypes.DWORD), ("time", wintypes.DWORD),
                        ("extra", ctypes.c_size_t)]

        class Either(ctypes.Union):
            _fields_ = [("mouse", Mouse), ("key", Key)]

        class Input(ctypes.Structure):
            _fields_ = [("type", wintypes.DWORD), ("u", Either)]

        self.assertEqual(ctypes.sizeof(Input), 40)
        events = [KeyEvent(0x20AC, True, True), KeyEvent(0x26), MouseEvent(screen.MOUSE_MOVE, 99, -50), MouseEvent(screen.WHEEL, data=-120)]
        data = screen.pack_input(events, (-100, -100, 100, 100))
        self.assertEqual(len(data), 160)
        text, arrow, move, wheel = (Input * 4).from_buffer_copy(data)
        self.assertEqual((text.type, text.u.key.vk, text.u.key.scan, text.u.key.flags), (1, 0, 0x20AC, 6))
        self.assertEqual((arrow.u.key.vk, arrow.u.key.flags), (0x26, 1))
        self.assertEqual((move.type, move.u.mouse.flags), (0, 0xC001))
        self.assertEqual((move.u.mouse.dx * 200 // 65536, move.u.mouse.dy * 200 // 65536), (199, 50))  # back to pixels
        self.assertEqual(ctypes.c_int32(wheel.u.mouse.data).value, -120)

    def test_one_real_picture(self) -> None:
        native = screen.Native()
        screens = native.monitors()
        if native.secure_desktop() or not screens:
            self.skipTest("the PC is locked or has no screen")
        size, _scale = desktop.fit(screens[0])
        self.assertEqual(self.decode(native.capture_screen(screens[0], size))[:2], size)

    def test_questions_that_only_read(self) -> None:
        native = screen.Native()
        self.assertTrue(all(window.title and window.pid for window in native.windows()))
        pids, _console = native.own_windows()
        self.assertIn(__import__("os").getpid(), pids)
        self.assertFalse(native.runs_higher(__import__("os").getpid()))
        self.assertIsNone(native.window(0))

    def test_password_field_is_recognised(self) -> None:
        """Two text fields in a window of this test that is never shown."""
        user32 = ctypes.WinDLL("user32")
        user32.CreateWindowExW.restype = wintypes.HWND
        user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, *[ctypes.c_int] * 4,
                                           wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p]
        user32.DestroyWindow.argtypes = [wintypes.HWND]
        create = lambda name, style, parent: user32.CreateWindowExW(0, name, "", style, 0, 0, 100, 30, parent, None, None, None)
        top = create("STATIC", 0, None)
        self.addCleanup(user32.DestroyWindow, top)
        plain, secret = create("EDIT", 0x40000000, top), create("EDIT", 0x40000000 | 0x20, top)
        self.assertEqual((screen.is_password_edit(plain), screen.is_password_edit(secret)), (False, True))

        native, found = screen.Native(), []
        ask = threading.Thread(target=lambda: found.extend([native.control_of(plain), native.control_of(secret)]))
        ask.start()
        message = wintypes.MSG()
        while ask.is_alive():  # the answers come from this thread
            while user32.PeekMessageW(ctypes.byref(message), None, 0, 0, 1):
                user32.DispatchMessageW(ctypes.byref(message))
            time.sleep(0.005)
        self.assertEqual([control and control.password for control in found], [False, True])
        self.assertEqual(found[0].pid, __import__("os").getpid())


if __name__ == "__main__":
    unittest.main()
