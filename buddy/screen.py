"""Windows calls for the desktop tools: windows, pictures of the screen, focus, and input.

Everything goes through one ``Native`` object, so tests can put a fake in its place.
"""

from __future__ import annotations

import ctypes
import os
import struct
import threading
import time
import zlib
from contextlib import contextmanager
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any, Iterator, Sequence

Rect = tuple[int, int, int, int]  # left, top, right, bottom in physical pixels


@dataclass(frozen=True)
class Window:
    handle: int
    pid: int
    process: str  # file name of the program, lower case
    title: str
    class_name: str
    rect: Rect
    minimized: bool = False


@dataclass(frozen=True)
class Control:
    """What accessibility says about one control on the screen."""

    name: str
    pid: int
    password: bool
    window: int = 0  # the top-level window that has the focus, when this is the focused control


@dataclass(frozen=True)
class KeyEvent:
    code: int  # virtual key, or one UTF-16 unit when ``text`` is set
    up: bool = False
    text: bool = False


@dataclass(frozen=True)
class MouseEvent:
    flags: int
    x: int = 0  # physical pixels on the whole desktop, used with MOVE
    y: int = 0
    data: int = 0


MOUSE_MOVE, LEFT_DOWN, LEFT_UP, RIGHT_DOWN, RIGHT_UP, MIDDLE_DOWN, MIDDLE_UP, WHEEL = 1, 2, 4, 8, 0x10, 0x20, 0x40, 0x800
_ABSOLUTE_ON_ALL_SCREENS = 0x8000 | 0x4000
_EXTENDED_KEYS = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E, 0x5B, 0x5C, 0x5D}

_user32 = ctypes.WinDLL("user32", use_last_error=True)
_gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
_dwmapi = ctypes.WinDLL("dwmapi")
_ole32 = ctypes.WinDLL("ole32")
_oleaut32 = ctypes.WinDLL("oleaut32")

_H, _I, _D, _P, _B = wintypes.HANDLE, ctypes.c_int, wintypes.DWORD, ctypes.c_void_p, wintypes.BOOL
_ENUM_WINDOWS = ctypes.WINFUNCTYPE(_B, _H, wintypes.LPARAM)
_ENUM_MONITORS = ctypes.WINFUNCTYPE(_B, _H, _H, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)


class _ProcessEntry(ctypes.Structure):
    _fields_ = [("size", _D), ("usage", _D), ("pid", _D), ("heap", ctypes.c_size_t), ("module", _D), ("threads", _D),
                ("parent", _D), ("priority", ctypes.c_long), ("flags", _D), ("name", ctypes.c_wchar * 260)]


def _declare(library: ctypes.WinDLL, name: str, result: Any, *arguments: Any) -> None:
    function = getattr(library, name)
    function.restype, function.argtypes = result, list(arguments)


for _name, _result, _arguments in (
    ("SetThreadDpiAwarenessContext", _H, (_H,)), ("EnumWindows", _B, (_ENUM_WINDOWS, wintypes.LPARAM)),
    ("EnumDisplayMonitors", _B, (_H, _P, _ENUM_MONITORS, wintypes.LPARAM)), ("GetForegroundWindow", _H, ()),
    ("IsWindow", _B, (_H,)), ("IsWindowVisible", _B, (_H,)), ("IsIconic", _B, (_H,)), ("GetAncestor", _H, (_H, wintypes.UINT)),
    ("WindowFromPoint", _H, (wintypes.POINT,)), ("GetWindowRect", _B, (_H, ctypes.POINTER(wintypes.RECT))),
    ("GetWindowTextW", _I, (_H, wintypes.LPWSTR, _I)), ("GetClassNameW", _I, (_H, wintypes.LPWSTR, _I)),
    ("GetWindowThreadProcessId", _D, (_H, ctypes.POINTER(_D))), ("SetForegroundWindow", _B, (_H,)),
    ("BringWindowToTop", _B, (_H,)), ("ShowWindow", _B, (_H, _I)), ("AttachThreadInput", _B, (_D, _D, _B)),
    ("GetDC", _H, (_H,)), ("ReleaseDC", _I, (_H, _H)), ("PrintWindow", _B, (_H, _H, wintypes.UINT)),
    ("GetSystemMetrics", _I, (_I,)), ("SendInput", wintypes.UINT, (wintypes.UINT, _P, _I)), ("GetAsyncKeyState", ctypes.c_short, (_I,)),
    ("OpenInputDesktop", _H, (_D, _B, _D)), ("CloseDesktop", _B, (_H,)),
    ("GetUserObjectInformationW", _B, (_H, _I, _P, _D, ctypes.POINTER(_D))), ("GetGUIThreadInfo", _B, (_D, _P)),
    ("GetWindowLongW", ctypes.c_long, (_H, _I)),
):
    _declare(_user32, _name, _result, *_arguments)
for _name, _result, _arguments in (
    ("CreateCompatibleDC", _H, (_H,)), ("CreateDIBSection", _H, (_H, _P, wintypes.UINT, ctypes.POINTER(_P), _H, _D)),
    ("SelectObject", _H, (_H, _H)), ("DeleteObject", _B, (_H,)), ("DeleteDC", _B, (_H,)), ("SetStretchBltMode", _I, (_H, _I)),
    ("StretchBlt", _B, (_H, _I, _I, _I, _I, _H, _I, _I, _I, _I, _D)), ("GdiFlush", _B, ()),
):
    _declare(_gdi32, _name, _result, *_arguments)
_declare(_kernel32, "OpenProcess", _H, _D, _B, _D)
_declare(_kernel32, "CloseHandle", _B, _H)
_declare(_kernel32, "QueryFullProcessImageNameW", _B, _H, _D, wintypes.LPWSTR, ctypes.POINTER(_D))
_declare(_kernel32, "CreateToolhelp32Snapshot", _H, _D, _D)
_declare(_kernel32, "Process32FirstW", _B, _H, ctypes.POINTER(_ProcessEntry))
_declare(_kernel32, "Process32NextW", _B, _H, ctypes.POINTER(_ProcessEntry))
_declare(_kernel32, "GetConsoleWindow", _H)
_declare(_advapi32, "OpenProcessToken", _B, _H, _D, ctypes.POINTER(_H))
_declare(_advapi32, "GetTokenInformation", _B, _H, _I, _P, _D, ctypes.POINTER(_D))
_declare(_dwmapi, "DwmGetWindowAttribute", ctypes.c_long, _H, _D, _P, _D)
_declare(_ole32, "CoInitializeEx", ctypes.c_long, _P, _D)
_declare(_ole32, "CoUninitialize", None)
_declare(_ole32, "CoCreateInstance", ctypes.c_long, _P, _P, _D, _P, ctypes.POINTER(_P))
_declare(_oleaut32, "SysFreeString", None, _P)


@contextmanager
def _physical_pixels() -> Iterator[None]:
    """Coordinates in real pixels on every screen, for this thread only."""
    before = _user32.SetThreadDpiAwarenessContext(-4)  # PER_MONITOR_AWARE_V2
    try:
        yield
    finally:
        if before:
            _user32.SetThreadDpiAwarenessContext(before)


def encode_png(width: int, height: int, bgra: bytes | bytearray) -> bytes:
    """A PNG from the top-down 32-bit pixels that Windows delivers."""
    if len(bgra) != width * height * 4 or width < 1 or height < 1:
        raise ValueError("the pixels do not fit the size")
    rgb = bytearray(width * height * 3)
    rgb[0::3], rgb[1::3], rgb[2::3] = bgra[2::4], bgra[1::4], bgra[0::4]
    row = width * 3
    raw = b"".join(b"\0" + rgb[start:start + row] for start in range(0, len(rgb), row))

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b"")


def png_band(png: bytes, first: int, end: int, above: int, below: int) -> tuple[tuple[int, int], bytes]:
    """A part of a picture that ``encode_png`` made, columns ``first`` to ``end`` and lines ``above`` to ``below``: size and RGB bytes."""
    width, height = struct.unpack(">II", png[16:24])
    length = struct.unpack(">I", png[33:37])[0]
    raw, row = zlib.decompress(png[41:41 + length]), width * 3 + 1
    left, right, top, bottom = max(0, first), min(width, end), max(0, above), min(height, below)
    pixels = b"".join(raw[line * row + 1 + left * 3:line * row + 1 + right * 3] for line in range(top, bottom))
    return (max(0, right - left), max(0, bottom - top)), pixels


def looks_alike(first: bytes, second: bytes, size: tuple[int, int], tile: int = 16, tolerance: int = 48) -> bool:
    """Whether two pictures of the same size show the same, apart from a blinking caret.

    They are compared in small tiles, because one changed word is little in a wide row but much where it stands.
    """
    width, height = size
    if len(first) != len(second) or len(first) != width * height * 3:
        return False
    if first == second:
        return True
    slight = 0
    for top in range(0, height, tile):
        for left in range(0, width, tile):
            pixels = different = 0
            for line in range(top, min(top + tile, height)):
                start, end = (line * width + left) * 3, (line * width + min(left + tile, width)) * 3
                pixels += (end - start) // 3
                if first[start:end] != second[start:end]:
                    different += sum(1 for at in range(start, end, 3) if max(abs(first[at + part] - second[at + part]) for part in range(3)) > tolerance)
            if different > pixels * 0.15:
                return False
            slight += different > pixels * 0.04
    return slight <= 3  # a caret touches up to four tiles when it stands on a corner, but then only slightly


def pack_input(events: Sequence[KeyEvent | MouseEvent], screen: Rect) -> bytes:
    """The INPUT array for SendInput on 64-bit Windows, 40 bytes for each event."""
    left, top, right, bottom = screen
    packed = b""
    for event in events:
        if isinstance(event, KeyEvent):
            flags = (2 if event.up else 0) | (4 if event.text else 1 if event.code in _EXTENDED_KEYS else 0)
            key, scan = (0, event.code) if event.text else (event.code, 0)
            packed += struct.pack("<I4xHHII4xQ8x", 1, key, scan, flags, 0, 0)
        else:
            flags, x, y = event.flags, 0, 0
            if flags & MOUSE_MOVE:
                flags |= _ABSOLUTE_ON_ALL_SCREENS
                x = ((event.x - left) * 65536 + 32768) // max(1, right - left)
                y = ((event.y - top) * 65536 + 32768) // max(1, bottom - top)
            packed += struct.pack("<I4xiiiII4xQ", 0, x, y, event.data, flags, 0, 0)
    return packed


class Native:
    """The real desktop of the signed-in user."""

    # Windows

    def windows(self) -> list[Window]:
        """Visible windows with a title, front to back."""
        handles: list[int] = []

        def visit(handle: int, _extra: int) -> bool:
            handles.append(handle)
            return True

        _user32.EnumWindows(_ENUM_WINDOWS(visit), 0)
        found = [self.window(handle) for handle in handles]
        return [window for window in found if window is not None and window.title]

    def window(self, handle: int) -> Window | None:
        """One top-level window, or None when it is gone or hidden."""
        if not handle or not _user32.IsWindow(handle) or not _user32.IsWindowVisible(handle):
            return None
        cloaked = _D()
        _dwmapi.DwmGetWindowAttribute(handle, 14, ctypes.byref(cloaked), 4)
        if cloaked.value:
            return None  # on another virtual desktop, or a suspended app
        title, class_name = ctypes.create_unicode_buffer(512), ctypes.create_unicode_buffer(256)
        _user32.GetWindowTextW(handle, title, 512)
        _user32.GetClassNameW(handle, class_name, 256)
        pid, rect = _D(), wintypes.RECT()
        _user32.GetWindowThreadProcessId(handle, ctypes.byref(pid))
        with _physical_pixels():
            _user32.GetWindowRect(handle, ctypes.byref(rect))
        return Window(handle, pid.value, _process_name(pid.value), title.value, class_name.value,
                      (rect.left, rect.top, rect.right, rect.bottom), bool(_user32.IsIconic(handle)))

    def foreground(self) -> int:
        return _user32.GetForegroundWindow() or 0

    def window_at(self, x: int, y: int) -> int:
        """The top-level window that would receive a click there."""
        with _physical_pixels():
            handle = _user32.WindowFromPoint(wintypes.POINT(x, y))
            return (_user32.GetAncestor(handle, 2) or 0) if handle else 0  # GA_ROOT

    def owner_of(self, handle: int) -> int:
        """The window that a menu or a dialog belongs to, or the window itself."""
        return _user32.GetAncestor(handle, 3) or handle  # GA_ROOTOWNER

    def activate(self, handle: int) -> bool:
        """Bring a window to the front. True when it really is in front."""
        if _user32.IsIconic(handle):
            _user32.ShowWindow(handle, 9)  # SW_RESTORE
        end = time.monotonic() + 1.5
        while time.monotonic() < end:
            if self.foreground() == handle:
                return True
            if not _user32.SetForegroundWindow(handle):
                # Windows lets only the program in front give the front away, so join its input for a moment.
                front = _user32.GetWindowThreadProcessId(self.foreground(), None)
                own = _kernel32.GetCurrentThreadId()
                if front and front != own and _user32.AttachThreadInput(own, front, True):
                    try:
                        _user32.BringWindowToTop(handle)
                        _user32.SetForegroundWindow(handle)
                    finally:
                        _user32.AttachThreadInput(own, front, False)
            time.sleep(0.05)
        return self.foreground() == handle

    # Pictures

    def monitors(self) -> list[Rect]:
        """All screens, the main one first."""
        found: list[Rect] = []

        def visit(_monitor: int, _dc: int, rect: Any, _extra: int) -> bool:
            box = rect.contents
            found.append((box.left, box.top, box.right, box.bottom))
            return True

        with _physical_pixels():
            _user32.EnumDisplayMonitors(None, None, _ENUM_MONITORS(visit), 0)
        return sorted(found, key=lambda box: (box[:2] != (0, 0), box))

    def capture_screen(self, rect: Rect, size: tuple[int, int]) -> bytes:
        """A PNG of a part of the desktop, scaled to ``size``."""
        with _physical_pixels():
            screen = _user32.GetDC(None)
            if not screen:
                raise OSError("Windows does not give access to the screen.")
            try:
                return self._copy(screen, rect[0], rect[1], rect[2] - rect[0], rect[3] - rect[1], size)
            finally:
                _user32.ReleaseDC(None, screen)

    def capture_window(self, window: Window, size: tuple[int, int]) -> bytes:
        """A PNG of one window, also when other windows cover it."""
        width, height = window.rect[2] - window.rect[0], window.rect[3] - window.rect[1]
        with _physical_pixels(), _bitmap(width, height) as (device, _pixels):
            if not _user32.PrintWindow(window.handle, device, 2):  # PW_RENDERFULLCONTENT
                raise OSError("The window does not let itself be pictured.")
            return self._copy(device, 0, 0, width, height, size)

    @staticmethod
    def _copy(source: int, x: int, y: int, width: int, height: int, size: tuple[int, int]) -> bytes:
        with _bitmap(*size) as (device, pixels):
            _gdi32.SetStretchBltMode(device, 4)  # HALFTONE
            if not _gdi32.StretchBlt(device, 0, 0, *size, source, x, y, width, height, 0x40CC0020):  # SRCCOPY | CAPTUREBLT
                raise OSError("Windows did not copy the picture.")
            _gdi32.GdiFlush()
            return encode_png(*size, ctypes.string_at(pixels, size[0] * size[1] * 4))

    # Safety questions

    def secure_desktop(self) -> bool:
        """True on the lock screen and while Windows asks for elevation. Input would not arrive."""
        desktop = _user32.OpenInputDesktop(0, False, 1)  # DESKTOP_READOBJECTS
        if not desktop:
            return True
        try:
            name, needed = ctypes.create_unicode_buffer(128), _D()
            read = _user32.GetUserObjectInformationW(desktop, 2, name, ctypes.sizeof(name), ctypes.byref(needed))
            return not read or name.value.lower() != "default"
        finally:
            _user32.CloseDesktop(desktop)

    def runs_higher(self, pid: int) -> bool:
        """True when Windows would silently drop input, because the program has more rights than Buddy."""
        return _elevated(pid) is not False and not _elevated(os.getpid())

    def own_windows(self) -> tuple[set[int], int]:
        """Process ids of Buddy and the programs that started it, and the console window."""
        parents: dict[int, tuple[int, str]] = {}
        snapshot = _kernel32.CreateToolhelp32Snapshot(2, 0)
        entry = _ProcessEntry(size=ctypes.sizeof(_ProcessEntry))
        more = _kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            parents[entry.pid] = (entry.parent, entry.name.lower())
            more = _kernel32.Process32NextW(snapshot, ctypes.byref(entry))
        _kernel32.CloseHandle(snapshot)
        found, pid = {os.getpid()}, os.getpid()
        for _step in range(20):
            pid = parents.get(pid, (0, ""))[0]
            if pid in found or parents.get(pid, (0, "explorer.exe"))[1] in ("explorer.exe", "services.exe", "svchost.exe"):
                break
            found.add(pid)
        return found, _kernel32.GetConsoleWindow() or 0

    def focused_control(self) -> Control | None:
        """The control that would receive typing. None when that is unknown."""
        control = _with_limit(lambda: _automation(lambda api: api.focused()))
        info = ctypes.create_string_buffer(72)  # GUITHREADINFO
        struct.pack_into("<I", info, 0, 72)
        if control is not None and _user32.GetGUIThreadInfo(0, info):
            focus = struct.unpack_from("<Q", info, 16)[0]
            if focus:
                return Control(control.name, control.pid, control.password or is_password_edit(focus), _user32.GetAncestor(focus, 2) or 0)
        return control

    def control_at(self, x: int, y: int) -> Control | None:
        def look() -> Control | None:
            with _physical_pixels():
                return _automation(lambda api: api.at(x, y))
        return _with_limit(look)

    def control_of(self, handle: int) -> Control | None:
        """The control that belongs to a window handle."""
        return _with_limit(lambda: _automation(lambda api: api.of(handle)))

    def modifiers_down(self) -> bool:
        """True while someone holds Shift, Ctrl, Alt or the Windows key."""
        return any(_user32.GetAsyncKeyState(key) & 0x8000 for key in (0x10, 0x11, 0x12, 0x5B, 0x5C))

    # Input

    def send(self, events: Sequence[KeyEvent | MouseEvent]) -> bool:
        """Send input to the window in front. True when Windows took all of it."""
        with _physical_pixels():
            left, top, width, height = (_user32.GetSystemMetrics(index) for index in (76, 77, 78, 79))
            data = pack_input(events, (left, top, left + width, top + height))
            return _user32.SendInput(len(events), data, 40) == len(events)


@contextmanager
def _bitmap(width: int, height: int) -> Iterator[tuple[int, Any]]:
    """A memory device with a 32-bit top-down bitmap, and the address of its pixels."""
    header = struct.pack("<IiiHHIIiiII", 40, width, -height, 1, 32, 0, 0, 0, 0, 0, 0)
    device, pixels = _gdi32.CreateCompatibleDC(None), _P()
    bitmap = _gdi32.CreateDIBSection(device, header, 0, ctypes.byref(pixels), None, 0)
    if not bitmap:
        _gdi32.DeleteDC(device)
        raise OSError("There is not enough memory for the picture.")
    before = _gdi32.SelectObject(device, bitmap)
    try:
        yield device, pixels
    finally:
        _gdi32.SelectObject(device, before)
        _gdi32.DeleteObject(bitmap)
        _gdi32.DeleteDC(device)


def _process_name(pid: int) -> str:
    process = _kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
    if not process:
        return ""
    try:
        path, size = ctypes.create_unicode_buffer(1024), _D(1024)
        if not _kernel32.QueryFullProcessImageNameW(process, 0, path, ctypes.byref(size)):
            return ""
        return path.value.rsplit("\\", 1)[-1].lower()
    finally:
        _kernel32.CloseHandle(process)


def _elevated(pid: int) -> bool | None:
    """Whether a process runs as administrator. None when Windows does not say."""
    process, token = _kernel32.OpenProcess(0x1000, False, pid), _H()
    if not process:
        return None
    try:
        if not _advapi32.OpenProcessToken(process, 8, ctypes.byref(token)):
            return None
        value, size = _D(), _D()
        read = _advapi32.GetTokenInformation(token, 20, ctypes.byref(value), 4, ctypes.byref(size))  # TokenElevation
        _kernel32.CloseHandle(token)
        return bool(value.value) if read else None
    finally:
        _kernel32.CloseHandle(process)


def is_password_edit(handle: int) -> bool:
    """True for a classic Windows text field that hides its text."""
    name = ctypes.create_unicode_buffer(256)
    _user32.GetClassNameW(handle, name, 256)
    return "edit" in name.value.lower() and bool(_user32.GetWindowLongW(handle, -16) & 0x20)  # ES_PASSWORD


# --- UI Automation -----------------------------------------------------------

_CLSID_AUTOMATION = struct.pack("<IHH8s", 0xFF48DBA4, 0x60EF, 0x4201, bytes.fromhex("aa8754103eef594e"))
_IID_AUTOMATION = struct.pack("<IHH8s", 0x30CBE57D, 0xD9D0, 0x452A, bytes.fromhex("ab137ac5ac4825ee"))


def _method(pointer: Any, index: int, *types: Any) -> Any:
    table = ctypes.cast(pointer, ctypes.POINTER(ctypes.POINTER(_P))).contents
    return ctypes.WINFUNCTYPE(ctypes.c_long, _P, *types)(table[index])


class _Automation:
    def __init__(self, pointer: Any) -> None:
        self._pointer = pointer

    def _element(self, index: int, types: tuple[Any, ...], *arguments: Any) -> Control | None:
        element = _P()
        if _method(self._pointer, index, *types, ctypes.POINTER(_P))(self._pointer, *arguments, ctypes.byref(element)) or not element:
            return None
        try:
            pid, name, password = _I(), _P(), _B()
            if _method(element, 20, ctypes.POINTER(_I))(element, ctypes.byref(pid)) \
                    or _method(element, 35, ctypes.POINTER(_B))(element, ctypes.byref(password)):
                return None
            text = ""
            if not _method(element, 23, ctypes.POINTER(_P))(element, ctypes.byref(name)) and name:
                text = ctypes.wstring_at(name)
                _oleaut32.SysFreeString(name)
            return Control(text, pid.value, bool(password.value))
        finally:
            _method(element, 2)(element)

    def of(self, handle: int) -> Control | None:
        return self._element(6, (_H,), handle)

    def at(self, x: int, y: int) -> Control | None:
        return self._element(7, (wintypes.POINT,), wintypes.POINT(x, y))

    def focused(self) -> Control | None:
        return self._element(8, ())


def _automation(use: Any) -> Control | None:
    started = _ole32.CoInitializeEx(None, 0)
    try:
        pointer = _P()
        if _ole32.CoCreateInstance(_CLSID_AUTOMATION, None, 1, _IID_AUTOMATION, ctypes.byref(pointer)):
            return None
        try:
            return use(_Automation(pointer))
        finally:
            _method(pointer, 2)(pointer)
    finally:
        if started >= 0:
            _ole32.CoUninitialize()


_waiting = threading.BoundedSemaphore(4)


def _with_limit(work: Any, seconds: float = 3.0) -> Any:
    """Accessibility calls wait for the other program. One that hangs must not hold up Buddy, and when several
    hang, further questions go unanswered instead of adding threads."""
    if not _waiting.acquire(blocking=False):
        return None
    result: list[Any] = []

    def run() -> None:
        try:
            result.append(work())
        except Exception:
            pass
        finally:
            _waiting.release()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(seconds)
    return result[0] if result else None
