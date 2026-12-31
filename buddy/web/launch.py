"""Opens Buddy's page in its own window, and makes the shortcuts that start Buddy."""

from __future__ import annotations

import ctypes
import ipaddress
import os
import re
import socket
import subprocess
import sys
import threading
import time
import uuid
import winreg
from ctypes import wintypes
from pathlib import Path
from typing import Callable, Iterable
from urllib.parse import urlsplit

ICON = Path(__file__).with_name("static") / "buddy.ico"
SHORTCUT_NAME = "Buddy.lnk"
NO_WINDOW = "BUDDY_NO_WINDOW"  # set it, and open_window does nothing
_BROWSERS = (
    ("msedge.exe", r"Microsoft\Edge\Application\msedge.exe"),
    ("chrome.exe", r"Google\Chrome\Application\chrome.exe"),
    ("brave.exe", r"BraveSoftware\Brave-Browser\Application\brave.exe"),
)
GAP_SECONDS = 3.0  # between two windows, however often somebody clicks
MOST_A_MINUTE = 10
_opened = False
_times: list[float] = []  # when windows were opened, on the steady clock
_lock = threading.Lock()


def open_window(url: str, profile: Path | None = None) -> bool:
    """Open the page once, at the start. Returns False when nothing was opened.

    One process opens at most one window this way, whatever its callers do, and a failure is never retried. For a click
    of the user there is ``open_again``. ``profile`` holds the window's own browser data, by default beside Buddy's
    data, so the user's browser, its extensions and its history are not involved.
    """
    global _opened
    _check(url)
    with _lock:
        if _opened or os.environ.get(NO_WINDOW):
            return False
        _opened = True
        _times.append(time.monotonic())
    return _show(url, profile)


def open_again(make_url: Callable[[], str], profile: Path | None = None) -> str:
    """Open one more window, because the user clicked on Buddy's icon. Gives "opened", "wait", "too many" or "failed".

    This guard holds whatever its callers do: once there was a flood of windows. "wait" is a double click. Each try
    counts, also one that failed. ``make_url`` runs only when a window may open, so no one-time link is made in vain.
    """
    if os.environ.get(NO_WINDOW):
        return "failed"
    with _lock:
        now = time.monotonic()
        _times[:] = [at for at in _times if now - at < 60]
        if _times and now - _times[-1] < GAP_SECONDS:
            return "wait"
        if len(_times) >= MOST_A_MINUTE:
            return "too many"
        _times.append(now)
    url = make_url()
    _check(url)
    return "opened" if _show(url, profile) else "failed"


def _check(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or re.search(r"[\s\"'<>\x00-\x1f\x7f]", url):
        raise ValueError("Only a web address can be opened.")


def _show(url: str, profile: Path | None) -> bool:
    browser = find_browser()
    if browser is None:
        return _open_default(url)
    folder = profile or _local_folder() / "Buddy" / "window"
    argv = [str(browser), f"--app={url}", f"--user-data-dir={folder}", "--no-first-run",
            "--no-default-browser-check", "--window-size=1280,860"]
    try:
        _start(argv)
    except OSError:
        # The browser did not start at all, so this is still the first and only window.
        return _open_default(url)
    return True


def find_browser() -> Path | None:
    """An installed browser that has app windows, or None."""
    for name, usual in _BROWSERS:
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                found = winreg.QueryValue(hive, rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{name}")
            except OSError:
                continue
            path = Path(found.strip('"'))
            if path.is_absolute() and path.name.lower() == name and path.is_file():
                return path
        for variable in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            root = os.environ.get(variable)
            if root and (Path(root) / usual).is_file():
                return Path(root) / usual
    return None


def _local_folder() -> Path:
    local = os.environ.get("LOCALAPPDATA")
    return Path(local) if local else Path.home() / "AppData" / "Local"


def _start(argv: list[str]) -> None:
    # The browser has no business with secrets that Buddy was started with.
    env = {name: value for name, value in os.environ.items()
           if not re.search(r"KEY|TOKEN|SECRET|PASSWORD", name, re.IGNORECASE)}
    subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     close_fds=True, creationflags=subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP)


def _open_default(url: str) -> bool:
    """Chrome, Edge, Firefox and their relatives lead every name under .localhost to this computer. Another browser asks
    Windows, which may ask a name server. The link must not end up at whatever address that server gives."""
    try:
        for found in socket.getaddrinfo(urlsplit(url).hostname, None):
            if not ipaddress.ip_address(found[4][0]).is_loopback and not _leads_home():
                return False
    except OSError:
        pass  # Windows does not know the name, so such a browser shows an error and goes nowhere
    try:
        os.startfile(url)
    except OSError:
        return False
    return True


def show_in_folder(path: Path) -> bool:
    """Open Explorer with a file marked. It only shows the folder: the file itself is not opened."""
    if os.environ.get(NO_WINDOW) or '"' in str(path):
        return False
    explorer = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "explorer.exe"
    try:
        subprocess.Popen(f'"{explorer}" /select,"{path}"', stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        return False
    return True


def _leads_home() -> bool:
    """Whether the default browser is one that knows .localhost by itself."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"SOFTWARE\Microsoft\Windows\Shell\Associations\UrlAssociations\http\UserChoice") as key:
            name = str(winreg.QueryValueEx(key, "ProgId")[0])
    except OSError:
        return False
    return name.lower().startswith(("chrome", "msedge", "brave", "firefox", "chromium", "vivaldi", "opera"))


# --- Shortcuts ---------------------------------------------------------------


def create_shortcut(folders: Iterable[Path] | None = None, root: Path | None = None) -> list[Path]:
    """Put a "Buddy" shortcut in the Start Menu and on the desktop. Returns the files made.

    ``root`` is the folder of an installed copy: the shortcut then runs its launcher, which picks
    the version. Without it, the shortcut runs this source folder. ``pythonw`` shows no console.
    """
    if root is not None:
        python = Path(root) / "python" / "pythonw.exe"
        arguments, start_in = f'"{Path(root) / "launcher" / "launcher.py"}" start', Path(root)
    else:
        python = Path(sys.executable).with_name("pythonw.exe")
        if not python.is_file():
            python = Path(sys.executable)
        arguments, start_in = "-m buddy start", Path(__file__).resolve().parents[2]
    made = []
    for folder in folders if folders is not None else (_known_folder(_PROGRAMS), _known_folder(_DESKTOP)):
        path = Path(folder) / SHORTCUT_NAME
        _write_link(path, python, arguments, start_in, "Start Buddy", ICON)
        made.append(path)
    return made


_PROGRAMS = "{A77F5D77-2E2B-44C3-A6A2-ABA601054A51}"
_DESKTOP = "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}"
_SHELL_LINK = "{00021401-0000-0000-C000-000000000046}"
_I_SHELL_LINK = "{000214F9-0000-0000-C000-000000000046}"
_I_PERSIST_FILE = "{0000010B-0000-0000-C000-000000000046}"


class _Guid(ctypes.Structure):
    _fields_ = [("raw", ctypes.c_byte * 16)]

    def __init__(self, text: str) -> None:
        super().__init__((ctypes.c_byte * 16)(*(value - 256 if value > 127 else value
                                                for value in uuid.UUID(text).bytes_le)))


def _known_folder(name: str) -> Path:
    shell32, ole32 = ctypes.WinDLL("shell32"), ctypes.WinDLL("ole32")
    shell32.SHGetKnownFolderPath.argtypes = [ctypes.POINTER(_Guid), wintypes.DWORD, wintypes.HANDLE,
                                             ctypes.POINTER(ctypes.c_void_p)]
    shell32.SHGetKnownFolderPath.restype = ctypes.HRESULT
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    result = ctypes.c_void_p()
    shell32.SHGetKnownFolderPath(ctypes.byref(_Guid(name)), 0, None, ctypes.byref(result))
    try:
        return Path(ctypes.wstring_at(result.value or 0))
    finally:
        ole32.CoTaskMemFree(result)


def _call(pointer: ctypes.c_void_p, index: int, *arguments: tuple[object, object]) -> None:
    """Call one method of a COM object by its place in the method table."""
    table = ctypes.cast(pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    kinds = [kind for kind, _ in arguments]
    method = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, *kinds)(table[index])
    method(pointer, *(value for _, value in arguments))


def _release(pointer: ctypes.c_void_p) -> None:
    if pointer.value:
        table = ctypes.cast(pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)(table[2])(pointer)


def _write_link(path: Path, target: Path, arguments: str, folder: Path, description: str, icon: Path) -> None:
    ole32 = ctypes.WinDLL("ole32")
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoCreateInstance.argtypes = [ctypes.POINTER(_Guid), ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Guid),
                                       ctypes.POINTER(ctypes.c_void_p)]
    ole32.CoCreateInstance.restype = ctypes.HRESULT
    started = ole32.CoInitializeEx(None, 2) >= 0
    link, file = ctypes.c_void_p(), ctypes.c_void_p()
    text = ctypes.c_wchar_p
    try:
        ole32.CoCreateInstance(ctypes.byref(_Guid(_SHELL_LINK)), None, 1, ctypes.byref(_Guid(_I_SHELL_LINK)),
                               ctypes.byref(link))
        _call(link, 20, (text, str(target)))  # SetPath
        _call(link, 11, (text, arguments))  # SetArguments
        _call(link, 9, (text, str(folder)))  # SetWorkingDirectory
        _call(link, 7, (text, description))  # SetDescription
        if icon.is_file():
            _call(link, 17, (text, str(icon)), (ctypes.c_int, 0))  # SetIconLocation
        _call(link, 0, (ctypes.POINTER(_Guid), ctypes.pointer(_Guid(_I_PERSIST_FILE))),
              (ctypes.POINTER(ctypes.c_void_p), ctypes.pointer(file)))  # QueryInterface
        path.parent.mkdir(parents=True, exist_ok=True)
        _call(file, 6, (text, str(path)), (wintypes.BOOL, True))  # Save
    finally:
        _release(file)
        _release(link)
        if started:
            ole32.CoUninitialize()
