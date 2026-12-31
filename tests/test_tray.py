"""The icon, its menu, notifications and the start-up link. Nothing visible: a stand-in takes the place of the two calls that
show something. The hidden window and its messages are real, and links are only made in temporary folders."""

import ctypes
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from buddy import tray
from buddy.web import launch

FROM_ICON, SELECT, MENU = tray._FROM_ICON, tray._SELECT, tray._WM_CONTEXTMENU
SHOWN, HIDDEN, TIMEOUT, CLICKED = tray._NOTE_SHOWN, tray._NOTE_HIDDEN, tray._NOTE_TIMEOUT, tray._NOTE_CLICKED


class HiddenWindows(tray.Windows):
    """Notes what would be shown. ``explorer`` says whether there is somebody who takes the icon."""

    def __init__(self):
        super().__init__()
        self.explorer, self.there, self.log, self.choice, self.in_menu = True, False, [], 0, None

    def _notify_icon(self, action, data):
        assert data.size == ctypes.sizeof(tray._IconData) and data.window
        if not self.explorer or (action == tray.ADD) == self.there:
            return False
        self.there = action != tray.DELETE
        if data.flags & 0x10:
            self.log.append(("note", data.title, data.text))
        else:
            self.log.append(({tray.ADD: "add", tray.MODIFY: "change", tray.DELETE: "delete", tray.SET_VERSION: "version"}[action],
                             data.tip))
        return True

    def _track_menu(self, menu):
        if self.in_menu is not None:
            self.in_menu()
        return self.choice

    def send(self, message, event=0):
        self._user.PostMessageW(self._window, message, 0, event | 1 << 16)

    def notes(self):
        return [item[1:] for item in self.log if item[0] == "note"]


class Safe(unittest.TestCase):
    """A mistake in a test must not reach the user's screen or start-up folder."""

    def setUp(self):
        for place, name in ((tray.Windows, "_notify_icon"), (tray.Windows, "_track_menu"), (launch, "_known_folder")):
            patch = mock.patch.object(place, name, side_effect=AssertionError(f"{name} must not run in a test"))
            patch.start()
            self.addCleanup(patch.stop)

    def until(self, condition, seconds=10.0):
        end = time.monotonic() + seconds
        while not condition():
            self.assertLess(time.monotonic(), end, "it did not happen")
            time.sleep(0.01)


class TrayTests(Safe):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(tray, "RETRY_SECONDS", 0.05)
        patch.start()
        self.addCleanup(patch.stop)
        self.windows, self.calls, self.errors = HiddenWindows(), [], []
        self.tray = tray.Tray(lambda task: self.calls.append(("open", task)), lambda: self.calls.append("stop"),
                              lambda: self.calls.append("quit"), self.errors.append, self.windows)
        self.addCleanup(lambda: self.assertEqual(self.errors, []))
        self.addCleanup(self.tray.close)

    def start(self):
        self.assertTrue(self.tray.start())
        self.until(lambda: self.windows.there)

    def test_shows_what_it_is_told_and_goes_away(self):
        self.tray.update(0, True, False)  # before the start
        self.start()
        self.until(lambda: self.windows.log == [("add", "Buddy is working"), ("version", "Buddy is working")])
        self.tray.update(2, True, False)
        self.until(lambda: self.windows.log[-1] == ("change", "Buddy needs you: 2 decisions wait"))
        length = len(self.windows.log)
        self.tray.update(2, True, False)
        time.sleep(0.2)
        self.assertEqual(len(self.windows.log), length)  # nothing new, so Windows is not asked
        self.tray.close()
        self.assertEqual(self.windows.log[-1][0], "delete")
        self.assertFalse(self.windows.there or self.windows._window or self.tray._thread.is_alive())
        self.tray.close()
        self.tray.update(1, False, False)
        self.tray.notify("a", "b")

    def test_tips(self):
        self.assertEqual([tray.tip(0, False, False), tray.tip(0, True, True), tray.tip(1, True, True)],
                         ["Buddy", "Buddy is paused", "Buddy needs you: 1 decision waits"])

    def test_clicks_and_the_menu(self):
        self.start()
        self.windows.send(FROM_ICON, SELECT)
        self.until(lambda: self.calls == [("open", None)])
        for self.windows.choice, expected in ((tray.OPEN, ("open", None)), (tray.STOP, "stop"), (tray.QUIT, "quit")):
            self.calls.clear()
            self.windows.send(FROM_ICON, MENU)
            self.until(lambda: self.calls == [expected])
        self.calls.clear()
        self.windows.choice = 0
        self.windows.send(FROM_ICON, MENU)
        self.windows.send(FROM_ICON, 0x0200)  # the mouse moves over it
        time.sleep(0.2)
        self.assertEqual(self.calls, [])

    def test_the_menu_has_these_entries(self):
        self.start()
        seen = []

        def look(menu):
            text = ctypes.create_unicode_buffer(100)
            for place in range(self.windows._user.GetMenuItemCount(ctypes.c_void_p(menu))):
                self.windows._user.GetMenuStringW(ctypes.c_void_p(menu), place, text, 100, 0x400)
                seen.append(text.value)
            return 0

        self.windows._track_menu = look
        self.windows.send(FROM_ICON, MENU)
        self.until(lambda: len(seen) == 4)
        self.assertEqual(seen, ["Open Buddy", "Stop everything", "", "Close Buddy"])

    def test_a_slow_or_broken_answer_does_not_stop_the_icon(self):
        gate = threading.Event()
        self.addCleanup(gate.set)
        self.tray._on_open = lambda task: gate.wait(20)
        self.tray._on_stop = lambda: 1 / 0
        self.start()
        self.windows.send(FROM_ICON, SELECT)
        self.tray.update(3, False, False)
        self.until(lambda: self.windows.log[-1][1].endswith("3 decisions wait"))
        gate.set()
        self.windows.choice = tray.STOP
        self.windows.send(FROM_ICON, MENU)
        self.until(lambda: self.errors)
        self.assertIn("ZeroDivisionError", self.errors.pop())
        self.windows.choice = tray.QUIT
        self.windows.send(FROM_ICON, MENU)
        self.until(lambda: self.calls == ["quit"])

    def test_closing_does_not_wait_for_an_answer(self):
        gate = threading.Event()
        self.addCleanup(gate.set)
        self.tray._on_quit = lambda: (self.tray.close(), self.calls.append("closed"), gate.wait(20))
        self.start()
        self.windows.choice = tray.QUIT
        self.windows.send(FROM_ICON, MENU)
        self.until(lambda: self.calls == ["closed"])  # from its own thread for clicks
        self.assertFalse(self.windows.there)

    def test_closing_while_the_menu_is_open(self):
        self.start()
        opened, waiting = threading.Event(), threading.Event()
        self.addCleanup(waiting.set)
        self.windows.in_menu = lambda: (opened.set(), waiting.wait(20))
        self.windows.send(FROM_ICON, MENU)
        self.assertTrue(opened.wait(10))
        began = time.monotonic()
        self.tray.close()  # this menu does not close, which the real one does
        self.assertLess(time.monotonic() - began, 5)
        waiting.set()
        self.until(lambda: not self.windows.there)

    def test_explorer_is_late_and_restarts(self):
        self.windows.explorer = False
        self.tray.notify("Task done", "x", "t1")
        self.assertTrue(self.tray.start())
        time.sleep(0.3)
        self.assertEqual(self.windows.log, [])
        self.windows.explorer = True
        self.until(lambda: self.windows.notes() == [("Task done", "x")])  # nothing was lost
        self.tray.update(1, False, False)
        self.until(lambda: self.windows.log[-1][1].endswith("1 decision waits"))
        self.windows.log.clear()
        self.windows.there = False  # the new Explorer knows nothing of the icon
        self.windows.send(self.windows._taskbar)
        self.until(lambda: self.windows.log[:1] == [("add", "Buddy needs you: 1 decision waits")])
        self.assertTrue(self.windows.there)

    def test_the_icon_is_lost_without_a_word(self):
        self.start()
        self.windows.there = False
        self.tray.update(1, False, False)
        self.until(lambda: self.windows.there)

    def test_notifications_come_one_by_one_and_open_their_task(self):
        self.start()
        self.tray.notify("Buddy needs you", "one", "t1")
        self.tray.notify("Task done", "two", "t2")
        self.until(lambda: self.windows.notes() == [("Buddy needs you", "one")])
        time.sleep(0.2)
        self.assertEqual(len(self.windows.notes()), 1)
        self.windows.send(FROM_ICON, SHOWN)
        self.windows.send(FROM_ICON, CLICKED)
        self.until(lambda: self.calls == [("open", "t1")] and len(self.windows.notes()) == 2)
        self.windows.send(FROM_ICON, TIMEOUT)
        self.until(lambda: self.tray._unanswered == ["t2"])
        self.windows.send(FROM_ICON, CLICKED)  # in the list of Windows, where only this one can be
        self.until(lambda: self.calls[1:] == [("open", "t2")])
        self.tray.notify("Task done", "three", "t3")
        self.until(lambda: len(self.windows.notes()) == 3)
        self.windows.send(FROM_ICON, HIDDEN)
        self.windows.send(FROM_ICON, CLICKED)  # it could be t2 or t3
        self.until(lambda: self.calls[2:] == [("open", None)])

    def test_a_notification_without_an_end(self):
        with mock.patch.object(tray, "SHOWN_SECONDS", 0.2):
            self.start()
            self.tray.notify("a", "one")
            self.tray.notify("b", "two")
            self.until(lambda: len(self.windows.notes()) == 2)

    def test_long_and_strange_texts(self):
        self.start()
        self.tray.notify("T" * 100, "\U0001f600" * 200 + "\ud800\n")
        self.until(lambda: self.windows.notes())
        title, text = self.windows.notes()[0]
        self.assertEqual(title, "T" * 62 + "\u2026")
        self.assertEqual(text, "\U0001f600" * 127 + "\u2026")
        self.assertEqual(tray._cut("a\nb\ud800", 10), "a b ")

    def test_windows_without_a_window(self):
        with mock.patch.object(self.windows, "open", side_effect=OSError("no window")):
            self.assertFalse(self.tray.start())
        self.assertIn("no window", self.errors.pop())
        self.tray.update(1, False, False)


class OffTests(Safe):
    def test_not_started_where_nothing_may_be_shown(self):
        for environment, desktop in (({tray.NO_WINDOW: "1"}, True), ({tray.NO_WINDOW: ""}, False)):
            with self.subTest(environment), mock.patch.dict(os.environ, environment), \
                    mock.patch.object(tray, "has_desktop", return_value=desktop), mock.patch.object(tray, "Windows") as windows:
                item = tray.Tray(mock.Mock(), mock.Mock(), mock.Mock())
                self.assertFalse(item.start())
                item.update(1, True, True)
                item.notify("a", "b")
                item.close()
                windows.assert_not_called()

    def test_buddy_ends_although_nobody_closed_the_icon(self):
        code = ("import sys, time; sys.path.insert(0, sys.argv[1])\n"
                "from tests.test_tray import HiddenWindows; from buddy.tray import Tray\n"
                "t = Tray(None, None, None, windows=HiddenWindows()); assert t.start(); print('runs')")
        done = subprocess.run([sys.executable, "-B", "-c", code, str(Path(tray.__file__).parents[1])], capture_output=True, text=True,
                              timeout=60, creationflags=subprocess.CREATE_NO_WINDOW)
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "runs"), done.stderr)


class PictureTests(unittest.TestCase):
    def points(self, *state, size=16):
        data = tray.picture(*state, size, tray.ICON.read_bytes())
        self.assertEqual(len(data), 40 + size * size * 4 + (size + 31) // 32 * 4 * size)
        return [data[40 + 4 * place:44 + 4 * place] for place in range(size * size)]  # blue, green, red, opacity

    def test_each_state_looks_different(self):
        for size in (16, 20, 24, 32, 40, 48, 64):
            with self.subTest(size):
                states = [(0, False, False), (0, True, False), (0, False, True), (1, False, False), (2, False, False), (10, False, False)]
                self.assertEqual(len({tuple(self.points(*state, size=size)) for state in states}), len(states))
        red = bytes(reversed(tray._RED[:3])) + b"\xff"
        self.assertNotIn(red, self.points(0, True, False))
        self.assertIn(red, self.points(3, False, True))
        self.assertEqual(self.points(10, False, False), self.points(99, True, False))
        self.assertTrue(all(b == g == r for b, g, r, _ in self.points(0, False, True)))

    def test_the_plain_icon_is_the_one_of_the_file(self):
        """Windows reads the same file by itself, so both must give the same picture."""
        user, gdi = ctypes.WinDLL("user32"), ctypes.WinDLL("gdi32")
        handle, number = ctypes.c_void_p, ctypes.c_int
        user.LoadImageW.restype = user.CreateIconFromResourceEx.restype = user.GetDC.restype = handle
        gdi.CreateCompatibleDC.restype = gdi.CreateDIBSection.restype = gdi.SelectObject.restype = handle
        user.LoadImageW.argtypes = [handle, ctypes.c_wchar_p, number, number, number, number]
        user.CreateIconFromResourceEx.argtypes = [ctypes.c_char_p, number, number, number, number, number, number]
        user.DrawIconEx.argtypes = [handle, number, number, handle, number, number, number, handle, number]
        gdi.CreateCompatibleDC.argtypes = gdi.DeleteDC.argtypes = gdi.DeleteObject.argtypes = user.DestroyIcon.argtypes = [handle]
        gdi.SelectObject.argtypes = [handle, handle]
        gdi.CreateDIBSection.argtypes = [handle, ctypes.c_char_p, number, ctypes.POINTER(handle), handle, number]

        def drawn(icon, size):
            self.assertTrue(icon)
            bits, dc = handle(), gdi.CreateCompatibleDC(None)
            bitmap = gdi.CreateDIBSection(dc, tray.struct.pack("<IiiHHIIiiII", 40, size, size, 1, 32, 0, 0, 0, 0, 0, 0), 0,
                                          ctypes.byref(bits), None, 0)
            before = gdi.SelectObject(dc, bitmap)
            self.assertTrue(user.DrawIconEx(dc, 0, 0, icon, size, size, 0, None, 3))
            gdi.GdiFlush()
            result = ctypes.string_at(bits, size * size * 4)
            gdi.SelectObject(dc, before), gdi.DeleteObject(bitmap), gdi.DeleteDC(dc), user.DestroyIcon(icon)
            return result

        for size in (16, 24, 32, 48):
            data = tray.picture(0, False, False, size, tray.ICON.read_bytes())
            own = drawn(user.CreateIconFromResourceEx(data, len(data), 1, 0x30000, size, size, 0), size)
            theirs = drawn(user.LoadImageW(None, str(tray.ICON), 1, size, size, 0x10), size)
            self.assertTrue(any(own))
            self.assertEqual(own, theirs)

    def test_the_form_that_windows_expects(self):
        self.assertEqual(ctypes.sizeof(tray._IconData), 976)


class StartupTests(Safe):
    def setUp(self):
        super().setUp()
        self.folder = Path(tempfile.mkdtemp(prefix="büdy ")).resolve()
        self.addCleanup(__import__("shutil").rmtree, self.folder, True)
        self.root, self.start_up = self.folder / "Programs" / "Büdy", self.folder / "Startup"
        for part in ("python/pythonw.exe", "launcher/launcher.py"):
            (self.root / part).parent.mkdir(parents=True)
            (self.root / part).write_bytes(b"")
        self.link = self.start_up / "Buddy.lnk"

    def test_on_and_off(self):
        self.assertFalse(tray.startup_on(self.root, self.start_up))
        tray.set_startup(self.root, True, self.start_up)
        self.assertTrue(tray.startup_on(self.root, self.start_up))
        self.assertEqual(tray._read_link(self.link), (str(self.root / "python" / "pythonw.exe"),
                                                      f'"{self.root / "launcher" / "launcher.py"}" run', str(self.root)))
        self.assertFalse(tray.startup_on(self.folder / "other", self.start_up))
        tray.set_startup(self.root, True, self.start_up)
        tray.set_startup(self.root, False, self.start_up)
        self.assertEqual(list(self.start_up.iterdir()), [])
        tray.set_startup(self.root, False, self.start_up)

    def test_a_source_folder(self):
        tray.set_startup(None, True, self.start_up)
        self.assertTrue(tray.startup_on(None, self.start_up))
        self.assertEqual(tray._read_link(self.link)[1], "-m buddy run")
        self.assertFalse(tray.startup_on(self.root, self.start_up))

    def test_a_link_of_somebody_else_stays(self):
        launch._write_link(self.link, Path(sys.executable), "other.py", self.folder, "x", launch.ICON)
        for broken in (False, True):
            if broken:
                self.link.write_bytes(b"not a link")
            before = self.link.read_bytes()
            self.assertFalse(tray.startup_on(self.root, self.start_up))
            with self.assertRaisesRegex(tray.StartupError, "already exists and starts something else"):
                tray.set_startup(self.root, True, self.start_up)
            tray.set_startup(self.root, False, self.start_up)
            self.assertEqual(self.link.read_bytes(), before)

    def test_windows_refuses(self):
        self.start_up.write_text("a file is in the way")
        with self.assertRaisesRegex(tray.StartupError, "Windows did not allow it"):
            tray.set_startup(self.root, True, self.start_up)

    def test_the_real_folder_is_not_touched_without_windows(self):
        with mock.patch.dict(os.environ, {tray.NO_WINDOW: "1"}):
            self.assertFalse(tray.startup_on(self.root))
            with self.assertRaises(tray.StartupError):
                tray.set_startup(self.root, True)

    def test_the_folder_is_the_one_of_windows(self):
        with mock.patch.dict(os.environ, {tray.NO_WINDOW: ""}), \
                mock.patch.object(launch, "_known_folder", return_value=self.start_up) as known:
            tray.set_startup(self.root, True)
            self.assertTrue(tray.startup_on(self.root))
        known.assert_called_with(tray._STARTUP)
        self.assertTrue(self.link.is_file())


if __name__ == "__main__":
    unittest.main()
