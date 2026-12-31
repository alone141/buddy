"""The icon beside the clock, Windows notifications, and "Start Buddy with Windows".

Only this file talks to that part of Windows. It decides nothing: ``app.py`` says what the icon shows and which notifications
appear. Every wish may come from any thread. It is handed to the icon's own thread, so nobody waits for Windows, and what
the user clicks is called on one more thread. All of them are daemons, so the icon never keeps Buddy from closing.
"""

from __future__ import annotations

import ctypes
import os
import queue
import struct
import sys
import threading
import time
import zlib
from ctypes import wintypes
from pathlib import Path
from typing import Any, Callable

ICON = Path(__file__).with_name("web") / "static" / "buddy.ico"
NO_WINDOW = "BUDDY_NO_WINDOW"
LINK_NAME = "Buddy.lnk"
OPEN, STOP, QUIT = 1, 2, 3
MENU = ((OPEN, "Open Buddy"), (STOP, "Stop everything"), (0, ""), (QUIT, "Close Buddy"))

RETRY_SECONDS = 3.0  # until Explorer takes the icon, for example right after the user signed in to Windows
SHOWN_SECONDS = 15.0  # when Windows does not say that a notification is over
MAX_WAITING = 20  # notifications

_ICON_ID = 1
_WM_DESTROY, _WM_CLOSE, _WM_TIMER, _WM_CONTEXTMENU, _WM_APP = 0x0002, 0x0010, 0x0113, 0x007B, 0x8000
_FROM_ICON, _WAKE = _WM_APP + 1, _WM_APP + 2
_SELECT, _KEY_SELECT = 0x0400, 0x0401
_NOTE_SHOWN, _NOTE_HIDDEN, _NOTE_TIMEOUT, _NOTE_CLICKED = 0x0402, 0x0403, 0x0404, 0x0405
ADD, MODIFY, DELETE, SET_VERSION = 0, 1, 2, 4


class NoIcon(Exception):
    """Windows did not do it. The icon is tried again."""


class StartupError(Exception):
    """The link was not changed. The text is for the user."""


class Tray:
    """One icon. ``start`` once, ``close`` once; everything between them may come at any time and from any thread.

    ``windows`` is for tests: it stands in for everything that could be seen.
    """

    def __init__(self, on_open: Callable[[str | None], None], on_stop: Callable[[], None], on_quit: Callable[[], None],
                 on_error: Callable[[str], None] | None = None, windows: "Windows | None" = None) -> None:
        self._on_open, self._on_stop, self._on_quit, self._on_error = on_open, on_stop, on_quit, on_error
        self._windows = windows
        self._lock = threading.Lock()
        self._state = (0, False, False)
        self._notes: list[tuple[str, str, str | None]] = []
        self._closing = False
        self._thread: threading.Thread | None = None
        self._clicks: queue.SimpleQueue[Callable[[], None] | None] = queue.SimpleQueue()
        # Only the icon's own thread uses these.
        self._there = False
        self._drawn: tuple[int, bool, bool] | None = None
        self._showing: tuple[str | None, float] | None = None  # the task of the notification on the screen, and its end
        self._unanswered: list[str | None] = []  # tasks of those that ended without a click. Windows keeps them in a list.

    def start(self) -> bool:
        """False when nothing can be shown here. True also when Explorer is only late."""
        if self._thread is not None:
            raise RuntimeError("The icon was already started.")
        if self._windows is None:
            if os.environ.get(NO_WINDOW) or not has_desktop():
                return False
            self._windows = Windows()
        ready: queue.SimpleQueue[bool] = queue.SimpleQueue()
        self._thread = threading.Thread(target=self._run, args=(ready,), name="tray", daemon=True)
        self._thread.start()
        if not ready.get():
            return False
        threading.Thread(target=self._answer_clicks, name="tray-clicks", daemon=True).start()
        return True

    def update(self, waiting: int, busy: bool, paused: bool) -> None:
        """What the icon tells: how many decisions wait, whether a task runs, and whether everything is paused."""
        with self._lock:
            self._state = (max(0, waiting), bool(busy), bool(paused))
        self._wake()

    def notify(self, title: str, text: str, task_id: str | None = None) -> None:
        """One Windows notification. They are shown one after the other, and the oldest are dropped when too many wait."""
        with self._lock:
            self._notes = [*self._notes, (title, text, task_id)][-MAX_WAITING:]
        self._wake()

    def close(self) -> None:
        """Take the icon away. Waits a moment for that, and never longer."""
        with self._lock:
            self._closing = True
            self._notes = []
        self._wake()
        self._clicks.put(None)
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(3.0)

    def _wake(self) -> None:
        if self._thread is not None and self._windows is not None:
            self._windows.wake()

    # --- the icon's thread ---

    def _run(self, ready: "queue.SimpleQueue[bool]") -> None:
        windows = self._windows
        assert windows is not None
        try:
            windows.open(self._heard)
        except Exception as error:  # whatever it is, Buddy goes on without the icon
            self._failed(error)
            ready.put(False)
            return
        ready.put(True)
        try:
            self._work()
            windows.loop()
        except Exception as error:
            self._failed(error)
        finally:
            try:
                windows.shut()
            except Exception as error:
                self._failed(error)

    def _heard(self, what: str, value: int = 0) -> None:
        """Something happened: "wake", "timer", "taskbar" (Explorer is new) or "icon" with the event of the icon."""
        try:
            if what == "taskbar":
                self._there, self._drawn, self._showing = False, None, None
            elif what == "icon":
                self._icon_event(value)
            self._work()
        except Exception as error:  # an error must not get lost inside Windows, and the loop goes on
            self._failed(error)

    def _work(self) -> None:
        """Bring the icon in line with what is wanted."""
        windows = self._windows
        assert windows is not None
        with self._lock:
            state, closing = self._state, self._closing
        if closing:
            windows.end_loop()
            return
        try:
            if not self._there or state != self._drawn:
                windows.show(state, tip(*state), first=not self._there)
                self._there, self._drawn = True, state
            if self._showing is not None and time.monotonic() >= self._showing[1]:
                self._note_ended()
            if self._showing is None:
                with self._lock:
                    note = self._notes.pop(0) if self._notes else None
                if note is not None:
                    try:
                        windows.notify(note[0], note[1])
                    except NoIcon:
                        with self._lock:
                            self._notes.insert(0, note)
                        raise
                    self._showing = (note[2], time.monotonic() + SHOWN_SECONDS)
        except NoIcon:
            # Explorer is not there. The timer tries again, from the start.
            self._there, self._showing = False, None

    def _icon_event(self, event: int) -> None:
        if event in (_SELECT, _KEY_SELECT):
            self._clicks.put(lambda: self._on_open(None))
        elif event == _WM_CONTEXTMENU:
            assert self._windows is not None
            chosen = self._windows.menu(MENU)
            action = {OPEN: lambda: self._on_open(None), STOP: self._on_stop, QUIT: self._on_quit}.get(chosen)
            if action is not None:
                self._clicks.put(action)
        elif event == _NOTE_CLICKED:
            task = self._clicked_task()
            self._showing = None
            self._clicks.put(lambda: self._on_open(task))
        elif event in (_NOTE_HIDDEN, _NOTE_TIMEOUT) and self._showing is not None:
            self._note_ended()

    def _note_ended(self) -> None:
        assert self._showing is not None
        self._unanswered = [*self._unanswered, self._showing[0]][-MAX_WAITING:]
        self._showing = None

    def _clicked_task(self) -> str | None:
        """Windows does not say which notification was clicked. One on the screen is certain, an old one only when all the
        others were about the same task."""
        if self._showing is not None:
            return self._showing[0]
        tasks = set(self._unanswered)
        return tasks.pop() if len(tasks) == 1 else None

    # --- the thread for clicks ---

    def _answer_clicks(self) -> None:
        while (action := self._clicks.get()) is not None:
            if self._closing:
                return
            try:
                action()
            except Exception as error:
                self._failed(error)

    def _failed(self, error: Exception) -> None:
        if self._on_error is not None:
            try:
                self._on_error(f"{type(error).__name__}: {error}")
            except Exception:
                pass  # there is nobody left to tell


def tip(waiting: int, busy: bool, paused: bool) -> str:
    if waiting:
        return "Buddy needs you: 1 decision waits" if waiting == 1 else f"Buddy needs you: {waiting} decisions wait"
    return "Buddy is paused" if paused else "Buddy is working" if busy else "Buddy"


# --- the picture ---------------------------------------------------------------

# 3 by 5 points for each sign, one number for each row
_SIGNS = {"0": (7, 5, 5, 5, 7), "1": (2, 6, 2, 2, 7), "2": (7, 1, 7, 4, 7), "3": (7, 1, 7, 1, 7), "4": (5, 5, 7, 1, 1),
          "5": (7, 4, 7, 1, 7), "6": (7, 4, 7, 5, 7), "7": (7, 1, 1, 1, 1), "8": (7, 5, 7, 5, 7), "9": (7, 5, 7, 1, 7),
          "+": (0, 2, 7, 2, 0)}
_RED, _GREEN, _WHITE = (0xC4, 0x2B, 0x1C, 0xFF), (0x10, 0x7C, 0x10, 0xFF), (0xFF, 0xFF, 0xFF, 0xFF)
Pixels = list[list[tuple[int, int, int, int]]]  # rows from the top, each point red, green, blue, opacity


def picture(waiting: int, busy: bool, paused: bool, size: int, icon: bytes) -> bytes:
    """Buddy's icon as Windows wants it: grey when paused, with a red number, or a green point while a task runs."""
    pixels = _scaled(_read_icon(icon, size), size)
    if paused:
        pixels = [[(*(((r * 30 + g * 59 + b * 11) // 100,) * 3), a) for r, g, b, a in row] for row in pixels]
    if waiting:
        _number(pixels, str(waiting) if waiting < 10 else "9+")
    elif busy:
        side = max(4, size * 3 // 8)
        _box(pixels, size - side, size - side, side, side, _GREEN)
    return _for_windows(pixels)


def _number(pixels: Pixels, text: str) -> None:
    size = len(pixels)
    scale = max(1, size * 9 // 16 // 7)
    width, height = (len(text) * 4 + 1) * scale, 7 * scale
    left, top = max(0, size - width), max(0, size - height)
    _box(pixels, left, top, width, height, _RED)
    for place, sign in enumerate(text):
        for y, bits in enumerate(_SIGNS[sign]):
            for x in range(3):
                if bits & (4 >> x):
                    _box(pixels, left + (place * 4 + 1 + x) * scale, top + (1 + y) * scale, scale, scale, _WHITE)


def _box(pixels: Pixels, left: int, top: int, width: int, height: int, colour: tuple[int, int, int, int]) -> None:
    for y in range(top, min(top + height, len(pixels))):
        for x in range(left, min(left + width, len(pixels))):
            pixels[y][x] = colour


def _read_icon(data: bytes, size: int) -> Pixels:
    """The smallest picture of an .ico file that is at least ``size`` wide. They are PNG, 8 bits, with opacity."""
    entries = [struct.unpack_from("<BBBBHHII", data, 6 + 16 * number) for number in range(struct.unpack_from("<H", data, 4)[0])]
    widths = sorted((entry[0] or 256, entry[7]) for entry in entries)
    place = next((start for width, start in widths if width >= size), widths[-1][1])
    if data[place:place + 8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("Buddy's icon is not a PNG picture.")
    place, packed, width, height = place + 8, b"", 0, 0
    while True:
        length, kind = struct.unpack_from(">I4s", data, place)
        body = data[place + 8:place + 8 + length]
        if kind == b"IHDR":
            width, height, *form = struct.unpack(">IIBBBBB", body)
            if form != [8, 6, 0, 0, 0]:
                raise ValueError("Buddy's icon has an unexpected form.")
        elif kind == b"IDAT":
            packed += body
        elif kind == b"IEND":
            break
        place += 12 + length
    raw, line, rows, before = zlib.decompress(packed), width * 4, [], bytearray(width * 4)
    for y in range(height):
        rule, row = raw[y * (line + 1)], bytearray(raw[y * (line + 1) + 1:(y + 1) * (line + 1)])
        for x in range(line):
            left, up, corner = row[x - 4] if x >= 4 else 0, before[x], before[x - 4] if x >= 4 else 0
            row[x] = (row[x] + (0, left, up, (left + up) // 2, _nearest(left, up, corner))[rule]) & 0xFF
        rows.append([tuple(row[x:x + 4]) for x in range(0, line, 4)])
        before = row
    return rows


def _nearest(left: int, up: int, corner: int) -> int:
    guess = left + up - corner
    return min((left, up, corner), key=lambda value: abs(guess - value))


def _scaled(pixels: Pixels, size: int) -> Pixels:
    have = len(pixels)
    return [[pixels[y * have // size][x * have // size] for x in range(size)] for y in range(size)]


def _for_windows(pixels: Pixels) -> bytes:
    """An icon picture in memory: a bitmap from the bottom up, and an empty mask because the opacity says it all."""
    size = len(pixels)
    head = struct.pack("<IiiHHIIiiII", 40, size, size * 2, 1, 32, 0, size * size * 4, 0, 0, 0, 0)
    colours = b"".join(bytes((b, g, r, a)) for row in reversed(pixels) for r, g, b, a in row)
    return head + colours + bytes((size + 31) // 32 * 4 * size)


# --- Windows -------------------------------------------------------------------


class _IconData(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("window", wintypes.HWND), ("id", wintypes.UINT), ("flags", wintypes.UINT),
                ("message", wintypes.UINT), ("icon", wintypes.HANDLE), ("tip", wintypes.WCHAR * 128), ("state", wintypes.DWORD),
                ("state_mask", wintypes.DWORD), ("text", wintypes.WCHAR * 256), ("version", wintypes.UINT),
                ("title", wintypes.WCHAR * 64), ("info_flags", wintypes.DWORD), ("guid", ctypes.c_byte * 16),
                ("large_icon", wintypes.HANDLE)]


_Procedure = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class _WindowClass(ctypes.Structure):
    _fields_ = [("style", wintypes.UINT), ("procedure", _Procedure), ("class_extra", ctypes.c_int), ("extra", ctypes.c_int),
                ("instance", wintypes.HANDLE), ("icon", wintypes.HANDLE), ("cursor", wintypes.HANDLE),
                ("background", wintypes.HANDLE), ("menu", wintypes.LPCWSTR), ("name", wintypes.LPCWSTR)]


def has_desktop() -> bool:
    """Services, and tasks that start with the PC, run in a session that nobody sees."""
    session = wintypes.DWORD()
    found = ctypes.WinDLL("kernel32").ProcessIdToSessionId(os.getpid(), ctypes.byref(session))
    return bool(found) and session.value != 0


class Windows:
    """A hidden window that hears from the icon, and the calls that show something. Used on the icon's thread only, but for
    ``wake``. Tests replace ``_notify_icon`` and ``_track_menu``, which are the only ones that a user can see."""

    def __init__(self) -> None:
        user = self._user = ctypes.WinDLL("user32", use_last_error=True)
        shell = self._shell = ctypes.WinDLL("shell32", use_last_error=True)
        kernel = self._kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        handle, text, number = wintypes.HANDLE, wintypes.LPCWSTR, ctypes.c_int
        for function, result, *arguments in (
                (kernel.GetModuleHandleW, handle, text),
                (user.RegisterClassW, wintypes.ATOM, ctypes.POINTER(_WindowClass)),
                (user.UnregisterClassW, wintypes.BOOL, text, handle),
                (user.CreateWindowExW, handle, wintypes.DWORD, text, text, wintypes.DWORD, number, number, number, number,
                 handle, handle, handle, ctypes.c_void_p),
                (user.DestroyWindow, wintypes.BOOL, handle),
                (user.DefWindowProcW, ctypes.c_ssize_t, handle, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM),
                (user.PostMessageW, wintypes.BOOL, handle, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM),
                (user.GetMessageW, number, ctypes.POINTER(wintypes.MSG), handle, wintypes.UINT, wintypes.UINT),
                (user.DispatchMessageW, ctypes.c_ssize_t, ctypes.POINTER(wintypes.MSG)),
                (user.RegisterWindowMessageW, wintypes.UINT, text),
                (user.ChangeWindowMessageFilterEx, wintypes.BOOL, handle, wintypes.UINT, wintypes.DWORD, ctypes.c_void_p),
                (user.SetTimer, ctypes.c_size_t, handle, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p),
                (user.SetThreadDpiAwarenessContext, handle, handle),
                (user.CreateIconFromResourceEx, handle, ctypes.c_char_p, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD,
                 number, number, wintypes.UINT),
                (user.DestroyIcon, wintypes.BOOL, handle),
                (user.CreatePopupMenu, handle),
                (user.AppendMenuW, wintypes.BOOL, handle, wintypes.UINT, ctypes.c_size_t, text),
                (user.SetMenuDefaultItem, wintypes.BOOL, handle, wintypes.UINT, wintypes.UINT),
                (user.DestroyMenu, wintypes.BOOL, handle),
                (user.SetForegroundWindow, wintypes.BOOL, handle),
                (user.GetCursorPos, wintypes.BOOL, ctypes.POINTER(wintypes.POINT)),
                (user.TrackPopupMenuEx, number, handle, wintypes.UINT, number, number, handle, ctypes.c_void_p),
                (shell.Shell_NotifyIconW, wintypes.BOOL, wintypes.DWORD, ctypes.POINTER(_IconData))):
            function.restype, function.argtypes = result, arguments
        self._window: int | None = None
        self._procedure = _Procedure(self._message)  # kept, because Windows calls it as long as the window lives
        self._class = f"BuddyTray{id(self):x}"
        self._heard: Callable[..., None] = lambda what, value=0: None
        self._taskbar = 0
        self._image: int | None = None
        self._large: int | None = None  # for notifications
        self._shown = False
        self._file = ICON.read_bytes()

    def open(self, heard: Callable[..., None]) -> None:
        """Make the window. A hidden ordinary one: Explorer tells only those that it is new."""
        self._heard = heard
        self._user.SetThreadDpiAwarenessContext(-4)  # else the menu opens in the wrong place on a scaled screen
        module = self._kernel.GetModuleHandleW(None)
        if not self._user.RegisterClassW(ctypes.byref(_WindowClass(procedure=self._procedure, instance=module, name=self._class))):
            raise ctypes.WinError(ctypes.get_last_error())
        self._taskbar = self._user.RegisterWindowMessageW("TaskbarCreated")
        self._window = self._user.CreateWindowExW(0, self._class, "Buddy", 0x80000000, 0, 0, 0, 0, None, None, module, None)
        if not self._window:
            raise ctypes.WinError(ctypes.get_last_error())
        self._user.ChangeWindowMessageFilterEx(self._window, self._taskbar, 1, None)  # also when Buddy has more rights than Explorer
        self._large = self._draw((0, False, False), max(32, self._user.GetSystemMetrics(11)))
        self._user.SetTimer(self._window, 1, int(RETRY_SECONDS * 1000), None)

    def loop(self) -> None:
        message = wintypes.MSG()
        while self._user.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
            self._user.DispatchMessageW(ctypes.byref(message))

    def wake(self) -> None:
        if self._window:
            self._user.PostMessageW(self._window, _WAKE, 0, 0)

    def end_loop(self) -> None:
        self._user.EndMenu()
        self._user.PostQuitMessage(0)

    def shut(self) -> None:
        if self._shown:
            self._notify_icon(DELETE, self._data(0))
            self._shown = False
        if self._window:
            window, self._window = self._window, None
            self._user.DestroyWindow(window)
        self._user.UnregisterClassW(self._class, self._kernel.GetModuleHandleW(None))
        for image in (self._image, self._large):
            if image:
                self._user.DestroyIcon(image)
        self._image = self._large = None

    def _message(self, window: int, message: int, first: int, second: int) -> int:
        if message == _FROM_ICON:
            self._heard("icon", second & 0xFFFF)
        elif message == _WAKE:
            self._heard("wake")
        elif message == _WM_TIMER:
            self._heard("timer")
        elif message == self._taskbar and message:
            self._shown = False
            self._heard("taskbar")
        elif message != _WM_CLOSE:  # only Buddy ends this window
            return self._user.DefWindowProcW(window, message, first, second)
        return 0

    def _draw(self, state: tuple[int, bool, bool], size: int) -> int:
        data = picture(*state, size, self._file)
        image = self._user.CreateIconFromResourceEx(data, len(data), True, 0x00030000, size, size, 0)
        if not image:
            raise ctypes.WinError(ctypes.get_last_error())
        return image

    def show(self, state: tuple[int, bool, bool], text: str, first: bool) -> None:
        image = self._draw(state, max(16, self._user.GetSystemMetrics(49)))
        about = self._data(0x01 | 0x02 | 0x04 | 0x80)  # message, icon, tip, and show the tip
        about.message, about.icon, about.tip = _FROM_ICON, image, text[:127]
        # After a failure it can be there already, so each way is tried.
        done = self._notify_icon(ADD, about) or self._notify_icon(MODIFY, about) if first else self._notify_icon(MODIFY, about)
        if not done:
            self._user.DestroyIcon(image)
            raise NoIcon
        old, self._image, self._shown = self._image, image, True
        if old:
            self._user.DestroyIcon(old)
        if first:
            about.version = 4
            self._notify_icon(SET_VERSION, about)

    def notify(self, title: str, text: str) -> None:
        about = self._data(0x10)
        about.title, about.text = _cut(title, 63), _cut(text, 255) or " "  # without a text Windows shows nothing
        about.info_flags = 0x04 | 0x20 | 0x80  # with Buddy's large icon, and not while the user wants quiet
        about.large_icon = self._large
        if not self._notify_icon(MODIFY, about):
            raise NoIcon

    def menu(self, items: tuple[tuple[int, str], ...]) -> int:
        """Show the menu at the mouse and wait for the choice. 0 when nothing was chosen."""
        menu = self._user.CreatePopupMenu()
        try:
            for item, text in items:
                self._user.AppendMenuW(menu, 0 if item else 0x800, item, text)
            self._user.SetMenuDefaultItem(menu, items[0][0], False)
            return self._track_menu(menu)
        finally:
            self._user.DestroyMenu(menu)

    def _data(self, flags: int) -> _IconData:
        return _IconData(size=ctypes.sizeof(_IconData), window=self._window, id=_ICON_ID, flags=flags)

    def _notify_icon(self, action: int, data: _IconData) -> bool:
        return bool(self._shell.Shell_NotifyIconW(action, ctypes.byref(data)))

    def _track_menu(self, menu: int) -> int:
        place = wintypes.POINT()
        self._user.GetCursorPos(ctypes.byref(place))
        self._user.SetForegroundWindow(self._window)  # else the menu stays when the user clicks somewhere else
        chosen = self._user.TrackPopupMenuEx(menu, 0x0100 | 0x0080 | 0x0020, place.x, place.y, self._window, None)
        self._user.PostMessageW(self._window, 0, 0, 0)
        return chosen


def _cut(text: str, limit: int) -> str:
    """At most ``limit`` of Windows' characters, which count some signs twice, and never half a sign."""
    text = "".join(" " if ord(sign) < 32 or 0xD800 <= ord(sign) < 0xE000 else sign for sign in text)
    if len(text.encode("utf-16-le")) // 2 <= limit:
        return text
    return text.encode("utf-16-le")[:(limit - 1) * 2].decode("utf-16-le", "ignore") + "\u2026"


# --- Start with Windows ----------------------------------------------------------

_STARTUP = "{B97D20BB-F46A-4C97-BA10-5E3608430854}"


def startup_on(root: Path | None, folder: Path | None = None) -> bool:
    """Whether Windows starts this Buddy when the user signs in. ``root`` is the folder of an installed copy."""
    if folder is None and os.environ.get(NO_WINDOW):
        return False
    path = _startup_link(folder)
    return path.is_file() and _is_ours(path, root)


def set_startup(root: Path | None, on: bool, folder: Path | None = None) -> None:
    """Make or remove the link in the user's Startup folder. It starts Buddy without opening its page.

    A link of that name that leads somewhere else is never touched. Raises StartupError.
    """
    from .web import launch

    if folder is None and os.environ.get(NO_WINDOW):
        raise StartupError("This Buddy may not change what starts with Windows.")
    path = _startup_link(folder)
    try:
        if path.is_file() and not _is_ours(path, root):
            if on:
                raise StartupError(f"{path} already exists and starts something else. Delete or rename it first.")
            return
        if on:
            target, arguments, start_in = _command(root)
            launch._write_link(path, target, arguments, start_in, "Start Buddy without opening its page", launch.ICON)
        else:
            path.unlink(missing_ok=True)
    except OSError as error:
        raise StartupError(f"Windows did not allow it: {error}") from error


def _startup_link(folder: Path | None) -> Path:
    from .web import launch

    return (launch._known_folder(_STARTUP) if folder is None else Path(folder)) / LINK_NAME


def _command(root: Path | None) -> tuple[Path, str, Path]:
    """The program, its arguments and its folder. Like Buddy's shortcut, but with "run", which opens no window."""
    if root is not None:
        return Path(root) / "python" / "pythonw.exe", f'"{Path(root) / "launcher" / "launcher.py"}" run', Path(root)
    beside = Path(sys.executable).with_name("pythonw.exe")
    return beside if beside.is_file() else Path(sys.executable), "-m buddy run", Path(__file__).resolve().parents[1]


def _is_ours(path: Path, root: Path | None) -> bool:
    target, arguments, start_in = _command(root)
    try:
        found = _read_link(path)
    except OSError:
        return False
    return [os.path.normcase(os.path.normpath(item)) for item in (found[0], found[2])] == [
        os.path.normcase(os.path.normpath(item)) for item in (target, start_in)] and found[1].lower() == arguments.lower()


def _read_link(path: Path) -> tuple[str, str, str]:
    """The program, the arguments and the folder of a shortcut."""
    from .web import launch

    ole32: Any = ctypes.WinDLL("ole32")
    ole32.CoInitializeEx.argtypes, ole32.CoInitializeEx.restype = [ctypes.c_void_p, wintypes.DWORD], ctypes.c_long
    ole32.CoCreateInstance.argtypes = [ctypes.POINTER(launch._Guid), ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(launch._Guid),
                                       ctypes.POINTER(ctypes.c_void_p)]
    ole32.CoCreateInstance.restype = ctypes.HRESULT
    started = ole32.CoInitializeEx(None, 2) >= 0
    link, file, buffer = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.create_unicode_buffer(32768)
    text, number = ctypes.c_wchar_p, ctypes.c_int
    try:
        ole32.CoCreateInstance(ctypes.byref(launch._Guid(launch._SHELL_LINK)), None, 1,
                               ctypes.byref(launch._Guid(launch._I_SHELL_LINK)), ctypes.byref(link))
        launch._call(link, 0, (ctypes.POINTER(launch._Guid), ctypes.pointer(launch._Guid(launch._I_PERSIST_FILE))),
                     (ctypes.POINTER(ctypes.c_void_p), ctypes.pointer(file)))  # QueryInterface
        launch._call(file, 5, (text, str(path)), (wintypes.DWORD, 0))  # Load
        launch._call(link, 3, (text, buffer), (number, 32768), (ctypes.c_void_p, None), (wintypes.DWORD, 4))  # GetPath, as written
        target = buffer.value
        launch._call(link, 10, (text, buffer), (number, 32768))  # GetArguments
        arguments = buffer.value
        launch._call(link, 8, (text, buffer), (number, 32768))  # GetWorkingDirectory
        return target, arguments, buffer.value
    finally:
        launch._release(file)
        launch._release(link)
        if started:
            ole32.CoUninitialize()
