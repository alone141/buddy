"""The one path check used by every file tool.

Windows has many spellings for one file: links, junctions, short names, letter
case, ``\\\\?\\`` prefixes, device names, trailing dots, alternate data streams.
A path is therefore checked in three steps:

1. ``normalize`` refuses spellings that Windows would reinterpret.
2. ``resolve`` asks Windows for the real name of the deepest part that exists.
3. Every open checks the name of the *opened handle* again, and writes keep the
   parent folder open so that it cannot be swapped for a link in the meantime.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import math
import msvcrt
import ntpath
import os
import re
import secrets
import shutil
import stat
import struct
import sys
import threading
import time
import unicodedata
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO

if TYPE_CHECKING:
    from .config import Config

ABSENT = "absent"
MAX_LINK_DEPTH = 32
MAX_PATH_CHARS = 4_000  # Windows takes more, but every part costs time and no real path needs it
COPY_CHUNK = 1_000_000
MAX_KEPT_BYTES = 200_000_000  # the largest file that "put back" reads into memory
MAX_VERSIONS = 10  # old versions of one file
MAX_VERSIONS_BYTES = 2_000_000_000  # old versions of all files together
MAX_NAME_CHARS = 120
MAX_MEASURED = 200_000  # files and folders that are counted for the size of one deleted folder
MEASURE_SECONDS = 2.0  # and the time for it
BUSY_SECONDS = 5.0  # so long "put back" waits for another one of the same entry, as after a double click
BACK_SECONDS = 60.0  # so long a second "put back" of a deleted file counts as done, as after a double click
LISTING_SECONDS = 5.0  # after this, a list of the trash measures nothing more
SPARE_BYTES = 50_000_000  # left free on a drive that something is copied to
UPLOADS = "buddy-files"  # in a workspace: what the user gave to a task
WORKSHOP = "buddy-workshop"  # in a workspace: copies of Buddy's source that the agent may edit

_DEVICE_NAME = re.compile(r"(CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|CLOCK\$|(COM|LPT)[0-9¹²³])", re.IGNORECASE)

_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_DELETE = 0x00010000
_READ_CONTROL = 0x00020000
_WRITE_DAC = 0x00040000
_SYNCHRONIZE = 0x00100000
_READ_ATTRIBUTES = 0x0080
_LIST_DIRECTORY = 0x0001
_SHARE_READ, _SHARE_WRITE, _SHARE_DELETE = 1, 2, 4
_SHARE_ALL = 7
_CREATE_NEW, _OPEN_EXISTING = 1, 3
_BACKUP_SEMANTICS = 0x02000000
_OPEN_REPARSE_POINT = 0x00200000
_ATTRIBUTE_READONLY, _ATTRIBUTE_DIRECTORY, _ATTRIBUTE_REPARSE = 0x1, 0x10, 0x400
_NAME_SURROGATE = 0x20000000  # the reparse tag is a link to another name
_KEPT_ATTRIBUTES = 0x2 | 0x4 | 0x20 | 0x2000  # hidden, system, archive, not indexed
_FILE_TYPE_DISK = 1
_BASIC_INFO, _RENAME_INFO, _DISPOSITION_INFO, _ATTRIBUTE_TAG_INFO, _RENAME_INFO_EX = 0, 3, 4, 9, 22
_RENAME_REPLACE, _RENAME_POSIX = 0x1, 0x2
_DACL_INFORMATION = 0x4
_UNPROTECTED_DACL, _PROTECTED_DACL = 0x20000000, 0x80000000

_ID_BOTH_DIRECTORY_INFO = 10
_EPOCH_OFFSET = 116_444_736_000_000_000  # from 1601 to 1970, in units of 100 nanoseconds
_INSTALL_PARTS = ("launcher", "python", "chromium", "versions", "staging", "previous", "current.json")

_NO_MORE_FILES = 18
_END_OF_FILE = 38
_NOT_FOUND = (2, 3)
_NOT_SUPPORTED = (1, 50, 87, 124)
_IN_USE = (5, 32, 33)
_OTHER_DRIVE = 17

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
_ntdll = ctypes.WinDLL("ntdll")

_INVALID_HANDLE = ctypes.c_void_p(-1).value


def _declare(library: ctypes.WinDLL, name: str, result: object, *arguments: object) -> None:
    function = getattr(library, name)
    function.restype = result
    function.argtypes = list(arguments)


_declare(_kernel32, "CreateFileW", wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
         ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
_declare(_kernel32, "CloseHandle", wintypes.BOOL, wintypes.HANDLE)
_declare(_kernel32, "DuplicateHandle", wintypes.BOOL, wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE,
         ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
_declare(_kernel32, "GetFinalPathNameByHandleW", wintypes.DWORD, wintypes.HANDLE, wintypes.LPWSTR,
         wintypes.DWORD, wintypes.DWORD)
_declare(_kernel32, "GetFileType", wintypes.DWORD, wintypes.HANDLE)
_declare(_kernel32, "GetFileInformationByHandleEx", wintypes.BOOL, wintypes.HANDLE, ctypes.c_int,
         ctypes.c_void_p, wintypes.DWORD)
_declare(_kernel32, "SetFileInformationByHandle", wintypes.BOOL, wintypes.HANDLE, ctypes.c_int,
         ctypes.c_void_p, wintypes.DWORD)
_declare(_kernel32, "FindFirstFileNameW", wintypes.HANDLE, wintypes.LPCWSTR, wintypes.DWORD,
         ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR)
_declare(_kernel32, "FindNextFileNameW", wintypes.BOOL, wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD),
         wintypes.LPWSTR)
_declare(_kernel32, "FindFirstStreamW", wintypes.HANDLE, wintypes.LPCWSTR, ctypes.c_int, ctypes.c_void_p,
         wintypes.DWORD)
_declare(_kernel32, "FindNextStreamW", wintypes.BOOL, wintypes.HANDLE, ctypes.c_void_p)
_declare(_kernel32, "FindClose", wintypes.BOOL, wintypes.HANDLE)
_declare(_advapi32, "GetKernelObjectSecurity", wintypes.BOOL, wintypes.HANDLE, wintypes.DWORD,
         ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD))
_declare(_advapi32, "SetKernelObjectSecurity", wintypes.BOOL, wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p)
_declare(_ntdll, "RtlUpcaseUnicodeChar", ctypes.c_uint16, ctypes.c_uint16)


Stop = Callable[[], str | None]  # gives a reason to stop, such as "the task was stopped", or None


class PathError(Exception):
    """The path may not be used, or changed under us. The message is safe to show."""


class Changed(PathError):
    """The file is not the one that the step left behind, so putting the old one back needs a second yes."""


class NotKept(PathError):
    """There is no room for the old version. The message is the reason, as the end of a sentence."""


class _Replaced(PathError):
    """The file was probably replaced between opening it and asking for its name."""


# --- Names -------------------------------------------------------------------


def fold(path: str | Path) -> str:
    """A key that is equal for two spellings that differ only in letter case, as Windows sees it."""
    text = str(path)
    if text.isascii():
        return text.upper()
    return "".join(char if ord(char) > 0xFFFF else chr(_ntdll.RtlUpcaseUnicodeChar(ord(char))) for char in text)


def same_path(first: str | Path, second: str | Path) -> bool:
    return fold(first).rstrip("\\") == fold(second).rstrip("\\")


def is_inside(path: str | Path, folder: str | Path) -> bool:
    """True for the folder itself and everything under it. Both must be resolved."""
    inner, outer = fold(path).rstrip("\\"), fold(folder).rstrip("\\")
    return inner == outer or inner.startswith(outer + "\\")


def long_form(path: str | Path) -> str:
    """The ``\\\\?\\`` form, which Windows takes literally and which has no length limit."""
    text = str(path)
    if text.startswith("\\\\?\\"):
        return text
    if text.startswith("\\\\"):
        return "\\\\?\\UNC\\" + text[2:]
    return "\\\\?\\" + text


def _plain_form(text: str) -> str:
    if fold(text).startswith("\\\\?\\UNC\\"):
        return "\\\\" + text[8:]
    return text[4:] if text.startswith("\\\\?\\") else text


def normalize(raw: str, base: str | Path) -> str:
    """Turn what the model wrote into one absolute spelling, without touching the disk."""
    if not isinstance(raw, str) or not raw.strip():
        raise PathError("The path is empty.")
    if len(raw) > MAX_PATH_CHARS:
        raise PathError(f"The path is too long ({len(raw):,} characters, at most {MAX_PATH_CHARS:,}).")
    text = raw.replace("/", "\\")
    if text.startswith("\\??\\"):
        text = "\\\\?\\" + text[4:]
    if text.startswith(("\\\\?\\", "\\\\.\\")):
        rest = text[4:]
        if rest[:4].upper() == "UNC\\":
            text = "\\\\" + rest[4:]
        elif re.match(r"[A-Za-z]:\\", rest):
            text = rest
        else:
            raise PathError(f"{raw!r} names a device, not a file.")
    if any(ord(char) < 32 or char in '<>"|?*' for char in text):
        raise PathError(f"{raw!r} contains a character that a Windows path cannot have.")

    if text.startswith("\\\\"):
        parts = [part for part in text[2:].split("\\") if part]
        if len(parts) < 2 or parts[0] in (".", "..") or parts[1] in (".", ".."):
            raise PathError(f"{raw!r} is not a complete network path.")
        anchor, names = f"\\\\{parts[0]}\\{parts[1]}\\", parts[2:]
    elif re.match(r"[A-Za-z]:\\", text):
        anchor, names = text[:3].upper(), text[3:].split("\\")
    elif re.match(r"[A-Za-z]:", text) or text.startswith("\\"):
        raise PathError(f"{raw!r} depends on the current drive. Give a full path such as C:\\folder\\file, "
                        "or one relative to the workspace.")
    else:
        anchor, start = ntpath.splitdrive(str(base))
        anchor += "\\"
        names = start.split("\\") + text.split("\\")

    kept: list[str] = []
    for name in names:
        if name in ("", "."):
            continue
        if name == "..":
            if kept:
                kept.pop()
            continue
        _check_name(name, raw)
        kept.append(name)
    return anchor + "\\".join(kept)


def _check_name(name: str, raw: str) -> None:
    if ":" in name:
        raise PathError(f"{raw!r} names an alternate data stream, which is not allowed.")
    if name[-1] in ". ":
        raise PathError(f"{raw!r} has a name that ends in a dot or a space. Windows would change it silently.")
    if _DEVICE_NAME.fullmatch(name.split(".")[0].rstrip(" ")):
        raise PathError(f"{raw!r} contains the reserved device name {name!r}.")


# --- Asking Windows for real names -------------------------------------------


def _open(path: str | Path, access: int, share: int, flags: int, creation: int = _OPEN_EXISTING) -> int:
    handle = _kernel32.CreateFileW(long_form(path), access, share, None, creation, flags, None)
    if handle in (None, _INVALID_HANDLE):
        raise ctypes.WinError(ctypes.get_last_error())
    return handle


def _final_name(handle: int) -> str:
    size = 512
    while True:
        buffer = ctypes.create_unicode_buffer(size)
        length = _kernel32.GetFinalPathNameByHandleW(handle, buffer, size, 0)
        if length == 0:
            error = ctypes.get_last_error()
            # For a moment, a file that was just replaced has no name and Windows says "access denied".
            kind = _Replaced if error in (2, 5) else PathError
            raise kind(f"Windows cannot tell the real location of this path ({ctypes.WinError(error).strerror}).")
        if length < size:
            return _plain_form(buffer.value)
        size = length + 1


def _attributes(handle: int) -> tuple[int, int]:
    info = (wintypes.DWORD * 2)()
    if not _kernel32.GetFileInformationByHandleEx(handle, _ATTRIBUTE_TAG_INFO, info, ctypes.sizeof(info)):
        raise ctypes.WinError(ctypes.get_last_error())
    return info[0], info[1]


def is_link(path: str | Path) -> bool:
    """True for a symbolic link, a junction or a mount point. False if there is nothing."""
    try:
        info = os.lstat(long_form(path))
    except OSError:
        return False
    return bool(info.st_file_attributes & _ATTRIBUTE_REPARSE and info.st_reparse_tag & _NAME_SURROGATE)


def _refuse_remote_links(path: str, depth: int = 0) -> None:
    """Refuse a link to another machine before following it, because following it signs in there."""
    if depth > MAX_LINK_DEPTH:
        raise PathError(f"{path} goes through too many links.")
    drive, rest = ntpath.splitdrive(path)
    names = [name for name in rest.split("\\") if name]
    current = drive + "\\"
    for index, name in enumerate(names):
        parent, current = current, ntpath.join(current, name)
        try:
            info = os.lstat(long_form(current))
        except OSError:
            return
        if info.st_reparse_tag != stat.IO_REPARSE_TAG_SYMLINK:
            continue
        target = _plain_form(os.readlink(long_form(current)).replace("/", "\\"))
        if target.startswith("\\\\"):
            raise PathError(f"{current} is a link to another machine or a device.")
        following = ntpath.normpath(ntpath.join(parent, target, *names[index + 1:]))
        _refuse_remote_links(following, depth + 1)
        return


def real_path(path: str, follow_last: bool = True) -> Path:
    """The true name of a normalized path. Parts that do not exist yet are kept as written.

    With ``follow_last`` False, a link in the last position stands for itself.
    """
    _refuse_remote_links(path)
    head, missing = path, []
    while True:
        flags = _BACKUP_SEMANTICS
        if not follow_last and not missing:
            flags |= _OPEN_REPARSE_POINT
        try:
            handle = _open(head, 0, _SHARE_ALL, flags)
        except OSError as exc:
            if exc.winerror not in _NOT_FOUND:
                raise PathError(f"{head} cannot be opened: {exc.strerror}.") from None
            if os.path.lexists(long_form(head)):
                raise PathError(f"{head} is a link to something that does not exist.") from None
            parent, name = ntpath.split(head.rstrip("\\"))
            if not name or parent == head:
                raise PathError(f"{head} does not exist.") from None
            missing.insert(0, name)
            head = parent
            continue
        try:
            found = _final_name(handle)
            is_folder = _attributes(handle)[0] & _ATTRIBUTE_DIRECTORY
        finally:
            _kernel32.CloseHandle(handle)
        if missing and not is_folder:
            raise PathError(f"{found} is a file, not a folder.")
        return Path(ntpath.join(found, *missing))


def _hard_link_names(path: Path) -> list[str]:
    drive = ntpath.splitdrive(str(path))[0]
    size = 32768
    buffer = ctypes.create_unicode_buffer(size)
    length = wintypes.DWORD(size)
    search = _kernel32.FindFirstFileNameW(long_form(path), 0, ctypes.byref(length), buffer)
    if search in (None, _INVALID_HANDLE):
        return []
    names = []
    try:
        while True:
            names.append(drive + buffer.value)
            length.value = size
            if not _kernel32.FindNextFileNameW(search, ctypes.byref(length), buffer):
                return names
    finally:
        _kernel32.FindClose(search)


# --- States: what the user saw, in one line ----------------------------------


def content_state(data: bytes | None) -> str:
    """Identifies file content. None means that there is no file."""
    return ABSENT if data is None else "sha256:" + hashlib.sha256(data).hexdigest()


def entry_state(path: Path) -> str:
    """Identifies the file, folder or link at ``path``, without reading it."""
    try:
        info = os.lstat(long_form(path))
    except FileNotFoundError:
        return ABSENT
    parts = [info.st_dev, info.st_ino]
    if not stat.S_ISDIR(info.st_mode):
        parts += [info.st_size, info.st_mtime_ns]
    return "item:" + hashlib.sha256(":".join(map(str, parts)).encode()).hexdigest()


# --- Folders and copies -------------------------------------------------------


@dataclass(frozen=True)
class FolderEntry:
    name: str
    is_folder: bool
    is_link: bool
    size: int
    modified: float  # time.time()


def folder_entries(path: Path, stopped: Callable[[], bool] | None = None) -> list[FolderEntry]:
    """What a resolved folder holds, in no particular order. ``stopped`` can end a very long listing.

    The names come from the opened handle whose own name was checked. A listing by path could be sent
    elsewhere by a link that is put there in the meantime.
    """
    try:
        handle = _open(path, _LIST_DIRECTORY | _READ_ATTRIBUTES, _SHARE_ALL, _BACKUP_SEMANTICS)
    except FileNotFoundError:
        raise PathError(f"{path} does not exist.") from None
    except OSError as exc:
        raise PathError(f"{path} cannot be listed: {exc.strerror}.") from None
    try:
        _require_name(handle, path)
        if not _attributes(handle)[0] & _ATTRIBUTE_DIRECTORY:
            raise PathError(f"{path} is a file, not a folder.")
        entries: list[FolderEntry] = []
        buffer = ctypes.create_string_buffer(65_536)
        while _kernel32.GetFileInformationByHandleEx(handle, _ID_BOTH_DIRECTORY_INFO, buffer, len(buffer)):
            entries += _parse_entries(buffer.raw)
            if stopped is not None and stopped():
                raise PathError(f"The listing of {path} was stopped.")
        error = ctypes.get_last_error()
        if error != _NO_MORE_FILES:
            raise PathError(f"{path} cannot be listed: {ctypes.WinError(error).strerror}.")
        return entries
    finally:
        _kernel32.CloseHandle(handle)


def _parse_entries(data: bytes) -> Iterator[FolderEntry]:
    """FILE_ID_BOTH_DIR_INFO records, each with the distance to the next one."""
    at = 0
    while True:
        following, written, size = struct.unpack_from("<I20xq8xq", data, at)
        attributes, length, tag = struct.unpack_from("<III", data, at + 56)
        name = data[at + 104:at + 104 + length].decode("utf-16-le", "surrogatepass")
        if name not in (".", ".."):
            link = bool(attributes & _ATTRIBUTE_REPARSE and tag & _NAME_SURROGATE)
            yield FolderEntry(name, bool(attributes & _ATTRIBUTE_DIRECTORY), link, size,
                              (written - _EPOCH_OFFSET) / 10_000_000)
        if not following:
            return
        at += following


# --- The guard ---------------------------------------------------------------


def _protected_places(config: Config, package: Path) -> list[Path]:
    """Buddy's own data, settings, secrets, running code and interpreter."""
    places = [config.data_dir, config.path, package, Path(sys.prefix), Path(sys.base_prefix)]
    # Whoever changes the last three decides which servers Buddy trusts, or which program it starts.
    places += [config.api.key_file, config.web.tls_key, config.web.tls_cert, config.api.ca_file,
               config.browser.executable]
    install = _install_root(package)
    if install is not None:
        places += [install / name for name in _INSTALL_PARTS]
    return [Path(place) for place in places if place]


def _install_root(package: Path) -> Path | None:
    """<install> when the code runs from <install>/versions/<id>/buddy, else None (a source folder)."""
    versions = package.parent.parent
    return versions.parent if versions.name.lower() == "versions" else None


def _known_names(place: Path) -> list[Path]:
    """A configured place, both as written and as Windows resolves it."""
    written = ntpath.normpath(str(place))
    names = [Path(_plain_form(written))]
    try:
        real = real_path(str(names[0]))
    except PathError:
        return names
    return names if same_path(real, names[0]) else [*names, real]


class PathGuard:
    """Decides which paths the tools of one task may use, and opens them safely.

    ``resolve`` returns the only spelling that the other methods accept.
    """

    allowed: list[Path]
    denied: list[Path]
    code: list[Path]  # off limits except for the workshop

    def __init__(self, config: Config, workspace: Path | None = None) -> None:
        self.allowed, self.denied = [], []
        self._written_allowed = [Path(ntpath.normpath(str(folder))) for folder in config.files.allowed]
        for folder in self._written_allowed:
            self.allowed.append(_known_names(folder)[-1])
        package = Path(__file__).parent
        for place in [*_protected_places(config, package), *config.files.denied]:
            self.denied += _known_names(place)
        # The folder around the package counts as code too: a json.py placed there would be imported. So does
        # all of an install. Only the workshop may lie in it, for a workspace that is Buddy's own folder.
        install = _install_root(package)
        whole = package.parent if install is None or install == install.parent else install
        self.code = _known_names(whole)
        if config.browser.executable:  # a library beside a program is loaded with it
            folder = _known_names(config.browser.executable.parent)[-1]
            if not any(is_inside(used, folder) for used in [*self.allowed, *_known_names(workspace or folder / "-")]):
                self.denied.append(folder)
        if workspace is None:
            workspace = config.files.allowed[0] if config.files.allowed else Path("C:\\")
        self.workspace = Path(workspace)
        self.workshop = _known_names(self.workspace)[-1] / WORKSHOP

    @classmethod
    def from_plain(cls, plain: dict[str, Any]) -> PathGuard:
        """The guard that ``to_plain`` describes, for use in a child process."""
        guard = cls.__new__(cls)
        guard.allowed, guard.denied, guard.code = (
            [Path(folder) for folder in plain[name]] for name in ("allowed", "denied", "code"))
        guard._written_allowed = guard.allowed
        guard.workspace, guard.workshop = Path(plain["workspace"]), Path(plain["workshop"])
        return guard

    def to_plain(self) -> dict[str, Any]:
        return {"allowed": [str(folder) for folder in self.allowed], "denied": [str(place) for place in self.denied],
                "code": [str(folder) for folder in self.code], "workspace": str(self.workspace),
                "workshop": str(self.workshop)}

    def _off_limits(self, path: str | Path) -> bool:
        if any(is_inside(path, place) for place in self.denied):
            return True
        return any(is_inside(path, folder) for folder in self.code) and not is_inside(path, self.workshop)

    def resolve(self, raw: str, follow_last: bool = True) -> Path:
        """Resolve and check a path from the model. Raises PathError."""
        path = normalize(raw, self.workspace)
        if path.startswith("\\\\") and not any(is_inside(path, folder) for folder in self._written_allowed):
            raise PathError(f"{path} is a network path outside the allowed folders.")
        found = real_path(path, follow_last)
        self.check(found)
        return found

    def refusal(self, raw: str, follow_last: bool = True) -> str | None:
        """Why the path may not be used, or None."""
        try:
            self.resolve(raw, follow_last)
        except PathError as exc:
            return str(exc)
        return None

    def check(self, path: Path) -> None:
        """Check a resolved path. Raises PathError."""
        if self._off_limits(path):
            raise PathError(f"{path} is off limits. Buddy's own files and the denied folders cannot be used.")
        if not any(is_inside(path, folder) for folder in self.allowed):
            folders = ", ".join(str(folder) for folder in self.allowed) or "none"
            raise PathError(f"{path} is outside the allowed folders ({folders}).")

    def permits(self, path: Path) -> bool:
        try:
            self.check(path)
        except PathError:
            return False
        return True

    def check_removable(self, path: Path) -> None:
        """Moving or deleting ``path`` must not take an allowed folder or a protected place along."""
        self.check(path)
        if is_link(path):
            return
        if any(is_inside(folder, path) for folder in [*self.allowed, self.workspace]):
            raise PathError(f"{path} is or contains an allowed folder or the workspace. It cannot be moved or deleted.")
        if any(is_inside(place, path) for place in [*self.denied, *self.code]):
            raise PathError(f"{path} contains files that are off limits, so it cannot be moved or deleted.")

    # Opening

    def open_read(self, path: Path) -> BinaryIO:
        """Open a resolved file for reading, and check what was really opened."""
        self.check(path)
        stream = open_exact(path)
        try:
            if os.fstat(stream.fileno()).st_nlink > 1:
                names = _hard_link_names(path)
                if not names:
                    raise PathError(f"{path} has other names that Windows does not tell, so it cannot be used.")
                # Another name that is only outside the allowed folders is no reason to refuse. Package managers
                # link most of their files from a cache elsewhere, and writing never changes the other name.
                if any(self._off_limits(name) for name in names):
                    raise PathError(f"{path} is another name for a file that is off limits.")
        except BaseException:
            stream.close()
            raise
        return stream

    def read(self, path: Path, limit: int) -> bytes | None:
        """The whole file, or None when it does not exist. Raises PathError above ``limit`` bytes."""
        try:
            stream = self.open_read(path)
        except FileNotFoundError:
            return None
        with stream:
            return read_limited(stream, path, limit)

    def file_size(self, path: Path) -> int | None:
        """The size of a file that may be read, or None. Tells nothing about a file that a link leads to."""
        try:
            with self.open_read(path) as stream:
                return os.fstat(stream.fileno()).st_size
        except (OSError, PathError):
            return None

    def write(self, path: Path, data: bytes, expect: str) -> None:
        """Replace or create a resolved file atomically, if it still is in the state ``expect``."""
        self.check(path)
        with _held_folder(path.parent, create=True):
            _replace(path, data, expect)

    def move(self, source: Path, target: Path, expect: str, stop: Stop | None = None) -> None:
        """Move a resolved entry to a resolved path that must not exist yet. See ``move_entry`` for ``stop``."""
        self.check_removable(source)
        self.check(target)
        move_entry(source, target, expect, stop)


def read_limited(stream: BinaryIO, path: Path, limit: int) -> bytes:
    data = stream.read(limit + 1)
    if len(data) > limit:
        raise PathError(f"{path} is larger than {limit:,} bytes, which is too large for this tool.")
    return data


def open_exact(path: Path) -> BinaryIO:
    """Open a file whose resolved name must still be exactly ``path``."""
    for _ in range(20):
        try:
            return _open_exact(path)
        except _Replaced as exc:
            problem = str(exc)
            time.sleep(0.001)
    raise PathError(problem)


def _open_exact(path: Path) -> BinaryIO:
    try:
        handle = _open(path, _GENERIC_READ, _SHARE_ALL, _BACKUP_SEMANTICS)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise PathError(f"{path} cannot be opened: {exc.strerror}.") from None
    try:
        _require_name(handle, path)
        if _attributes(handle)[0] & _ATTRIBUTE_DIRECTORY:
            raise PathError(f"{path} is a folder, not a file.")
        if _kernel32.GetFileType(handle) != _FILE_TYPE_DISK:
            raise PathError(f"{path} is not a file on a disk.")
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        _kernel32.CloseHandle(handle)
        raise
    return os.fdopen(descriptor, "rb")


@contextmanager
def unchanged_file(path: Path, sha256: str) -> Iterator[None]:
    """Hold a file that has this content, so that nobody can change, rename or delete it in the block."""
    try:
        handle = _open(path, _GENERIC_READ, _SHARE_READ, 0)
    except OSError as exc:
        reason = "another program is writing to it" if exc.winerror in (32, 33) else exc.strerror
        raise PathError(f"{path} cannot be held: {reason}.") from None
    try:
        with _borrow(handle, "rb") as file:
            if hashlib.file_digest(file, "sha256").hexdigest() != sha256:
                raise PathError(f"{path} is not the file that was confirmed.")
        yield
    finally:
        _kernel32.CloseHandle(handle)


def _require_name(handle: int, path: Path) -> None:
    found = _final_name(handle)
    if "\\$Extend\\$Deleted\\" in found:
        raise _Replaced(f"{path} was deleted or replaced in the meantime.")
    if not same_path(found, path):
        raise PathError(f"{path} now leads to {found}. It changed after it was checked, so nothing was done.")


@contextmanager
def _held_folder(folder: Path, create: bool) -> Iterator[None]:
    """Keep a folder open so that neither it nor its parents can be renamed or swapped."""
    missing: list[str] = []
    while not os.path.lexists(long_form(folder)) and folder.parent != folder:
        missing.insert(0, folder.name)
        folder = folder.parent
    if missing and not create:
        raise PathError(f"{folder.joinpath(*missing)} does not exist.")
    handles: list[int] = []
    try:
        handles.append(_hold(folder))
        for name in missing:
            folder = folder / name
            try:
                os.mkdir(long_form(folder))
            except FileExistsError:
                pass
            except OSError as exc:
                raise PathError(f"The folder {folder} cannot be created: {exc.strerror}.") from None
            handles.append(_hold(folder))
        yield
    finally:
        for handle in reversed(handles):
            _kernel32.CloseHandle(handle)


def _hold(folder: Path) -> int:
    try:
        # No delete sharing: that is what blocks a rename.
        handle = _open(folder, _LIST_DIRECTORY | _READ_ATTRIBUTES, _SHARE_READ | _SHARE_WRITE, _BACKUP_SEMANTICS)
    except OSError as exc:
        raise PathError(f"The folder {folder} cannot be opened: {exc.strerror}.") from None
    try:
        _require_name(handle, folder)
        if not _attributes(handle)[0] & _ATTRIBUTE_DIRECTORY:
            raise PathError(f"{folder} is a file, not a folder.")
    except BaseException:
        _kernel32.CloseHandle(handle)
        raise
    return handle


def _replace(path: Path, data: bytes, expect: str) -> None:
    old = _open_old(path)
    temp = path.with_name(f".{path.name[:80]}.{secrets.token_hex(6)}.buddy-tmp")
    new = None
    try:
        found = content_state(None if old is None else _read_handle(old))
        if found != expect:
            raise PathError(f"{path} changed after it was read or approved, so nothing was written. Read it again.")
        new = _open(temp, _GENERIC_READ | _GENERIC_WRITE | _DELETE | _READ_CONTROL | _WRITE_DAC,
                    _SHARE_READ | _SHARE_DELETE, 0, _CREATE_NEW)
        _write_handle(new, data)
        if old is not None:
            _copy_protection(old, new)
        if not _rename(new, path, replace=old is not None):
            # This disk cannot replace a file that is open, so our own handle has to go first.
            _kernel32.CloseHandle(old)
            old = None
            _rename_plain(new, path, replace=True)
        _require_name(new, path)
        _kernel32.CloseHandle(new)
        new = None
    except OSError as exc:
        if exc.winerror in (80, 183):
            raise PathError(f"{path} was created by something else in the meantime. Nothing was written.") from None
        raise PathError(f"{path} cannot be written: {exc.strerror}") from None
    finally:
        if new is not None:
            remove = ctypes.c_ubyte(1)
            _kernel32.SetFileInformationByHandle(new, _DISPOSITION_INFO, ctypes.byref(remove), 1)
            _kernel32.CloseHandle(new)
        if old is not None:
            _kernel32.CloseHandle(old)


def _open_old(path: Path) -> int | None:
    """The file to be replaced, held so that nobody can write to it until the replacement is done."""
    try:
        handle = _open(path, _GENERIC_READ | _READ_CONTROL, _SHARE_READ | _SHARE_DELETE,
                       _OPEN_REPARSE_POINT | _BACKUP_SEMANTICS)
    except OSError as exc:
        if exc.winerror in _NOT_FOUND:
            return None
        reason = "another program is using it" if exc.winerror in (32, 33) else exc.strerror
        raise PathError(f"{path} cannot be replaced: {reason}.") from None
    try:
        attributes, tag = _attributes(handle)
        if attributes & _ATTRIBUTE_DIRECTORY:
            raise PathError(f"{path} is a folder, not a file.")
        if attributes & _ATTRIBUTE_REPARSE and tag & _NAME_SURROGATE:
            raise PathError(f"{path} was swapped for a link after it was checked. Nothing was written.")
        if attributes & _ATTRIBUTE_READONLY:
            raise PathError(f"{path} is marked read-only.")
        _require_name(handle, path)
    except BaseException:
        _kernel32.CloseHandle(handle)
        raise
    return handle


def _borrow(handle: int, mode: str) -> BinaryIO:
    """A Python file over a handle that stays ours. The caller must close it before the handle."""
    duplicate = wintypes.HANDLE()
    process = wintypes.HANDLE(-1)
    if not _kernel32.DuplicateHandle(process, wintypes.HANDLE(handle), process, ctypes.byref(duplicate), 0, False, 2):
        raise ctypes.WinError(ctypes.get_last_error())
    flags = os.O_BINARY | (os.O_RDONLY if mode == "rb" else os.O_WRONLY)
    return os.fdopen(msvcrt.open_osfhandle(duplicate.value, flags), mode)


def _read_handle(handle: int) -> bytes:
    with _borrow(handle, "rb") as stream:
        return stream.read()


def _write_handle(handle: int, data: bytes) -> None:
    with _borrow(handle, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _copy_protection(old: int, new: int) -> None:
    """The replacement keeps the access list, the creation time and the attributes."""
    needed = wintypes.DWORD()
    _advapi32.GetKernelObjectSecurity(old, _DACL_INFORMATION, None, 0, ctypes.byref(needed))
    descriptor = ctypes.create_string_buffer(max(needed.value, 1))
    if not _advapi32.GetKernelObjectSecurity(old, _DACL_INFORMATION, descriptor, needed.value, ctypes.byref(needed)):
        error = ctypes.get_last_error()
        if error not in _NOT_SUPPORTED:
            raise ctypes.WinError(error)
    else:
        protected = struct.unpack_from("<H", descriptor, 2)[0] & 0x1000
        which = _DACL_INFORMATION | (_PROTECTED_DACL if protected else _UNPROTECTED_DACL)
        if not _advapi32.SetKernelObjectSecurity(new, which, descriptor):
            error = ctypes.get_last_error()
            if error not in _NOT_SUPPORTED:
                raise ctypes.WinError(error)

    basic = ctypes.create_string_buffer(40)  # four times, attributes, padding
    if _kernel32.GetFileInformationByHandleEx(old, _BASIC_INFO, basic, 40):
        created = struct.unpack_from("<q", basic, 0)[0]
        attributes = struct.unpack_from("<I", basic, 32)[0] & _KEPT_ATTRIBUTES
        update = ctypes.create_string_buffer(struct.pack("<qqqqI4x", created, 0, 0, 0, attributes), 40)
        _kernel32.SetFileInformationByHandle(new, _BASIC_INFO, update, 40)


def _rename_buffer(target: Path, flags: int) -> ctypes.Array[ctypes.c_char]:
    name = long_form(target).encode("utf-16-le")
    return ctypes.create_string_buffer(struct.pack("<I4xQI", flags, 0, len(name)) + name + b"\0\0")


def _rename(handle: int, target: Path, replace: bool) -> bool:
    """Rename an open file. False when the disk lacks the call that can replace an open file."""
    if not replace:
        _rename_plain(handle, target, replace=False)
        return True
    buffer = _rename_buffer(target, _RENAME_REPLACE | _RENAME_POSIX)
    if _kernel32.SetFileInformationByHandle(handle, _RENAME_INFO_EX, buffer, len(buffer)):
        return True
    error = ctypes.get_last_error()
    if error in _NOT_SUPPORTED:
        return False
    raise ctypes.WinError(error)


def _rename_plain(handle: int, target: Path, replace: bool) -> None:
    buffer = _rename_buffer(target, int(replace))
    if not _kernel32.SetFileInformationByHandle(handle, _RENAME_INFO, buffer, len(buffer)):
        raise ctypes.WinError(ctypes.get_last_error())


def move_entry(source: Path, target: Path, expect: str, stop: Stop | None = None) -> None:
    """Move a file, folder or link. Both names must be resolved, and the target must be free.

    The caller has checked both names. This only makes sure that they still mean the same. ``stop`` is asked
    often while something is copied to another drive. When it gives a reason, nothing has changed.
    """
    with _held_folder(source.parent, create=False), _held_folder(target.parent, create=True):
        try:
            handle = _open(source, _DELETE | _READ_ATTRIBUTES | _SYNCHRONIZE, _SHARE_READ | _SHARE_WRITE,
                           _BACKUP_SEMANTICS | _OPEN_REPARSE_POINT)
        except OSError as exc:
            reason = "it or something in it is in use, or Windows refused access" if exc.winerror in _IN_USE \
                else exc.strerror
            raise PathError(f"{source} cannot be moved: {reason}.") from None
        try:
            if entry_state(source) != expect:
                raise PathError(f"{source} changed after it was checked or approved, so it was not moved.")
            _rename_plain(handle, target, replace=False)
            return
        except OSError as exc:
            if exc.winerror != _OTHER_DRIVE:
                reason = "something already has that name" if exc.winerror in (80, 183) else \
                    "it or something in it is in use, or Windows refused access" if exc.winerror in _IN_USE else \
                    exc.strerror
                raise PathError(f"{source} cannot be moved to {target}: {reason}.") from None
        finally:
            _kernel32.CloseHandle(handle)
        _move_to_other_drive(source, target, stop)


def data_folder(config: Config) -> Path:
    """The resolved data folder. Only Buddy's own code may use it."""
    return real_path(normalize(str(config.data_dir), "C:\\"))


def move_to_trash(config: Config, source: Path, expect: str, stop: Stop | None = None, **about: str) -> Path:
    """Move a resolved entry into Buddy's trash, with a record of where it was. Returns its new place."""
    place = _new_place(config)
    target = place / "item" / source.name
    record = {"original": str(source), "deleted_at": time.time(), "change": "deleted", **about}
    try:
        os.makedirs(long_form(target.parent))
        # Written first: after a crash there is never an item without its record.
        _write_record(place, record)
    except OSError as exc:
        raise PathError(f"Buddy's trash folder cannot be used: {exc.strerror}. Nothing was deleted.") from None
    try:
        move_entry(source, target, expect, stop)
    except PathError:
        if entry_state(target) == ABSENT:  # nothing arrived, so the record would be wrong
            remove_entry(place)
        raise
    return target


# --- Old versions, kept in the trash -----------------------------------------


_KEPT_ID = re.compile(r"\d{8}-\d{6}-[0-9a-f]{8}")
_trash_lock = threading.RLock()  # for everything that changes the trash; every overwriting waits for it, so hold it briefly
_released = threading.Condition(_trash_lock)
_came_back: OrderedDict[str, tuple[float, Path]] = OrderedDict()  # deleted things that were put back just now
_busy: set[str] = set()  # entries that are being put back or deleted, which can take long and happens without the lock


@contextmanager
def _claimed(kept_id: str, seconds: float = 0.0) -> Iterator[bool]:
    """Take an entry of the trash for oneself. Gives False when somebody else still has it after some seconds."""
    with _trash_lock:
        free = _released.wait_for(lambda: kept_id not in _busy, seconds)
        if free:
            _busy.add(kept_id)
    try:
        yield free
    finally:
        if free:
            with _trash_lock:
                _busy.discard(kept_id)
                _released.notify_all()


@dataclass(frozen=True)
class _Version:
    """One entry of the trash, as far as the limits need it."""

    changed: bool  # a kept old version, not something that was deleted
    original: str  # folded
    task: str
    at: float
    size: int  # 0 for what was deleted, since the limits do not count that


_versions: dict[str, dict[str, _Version]] = {}  # by trash folder; reading every record for each write would be slow


def _new_place(config: Config) -> Path:
    return data_folder(config) / "trash" / f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(4)}"


def _write_record(place: Path, record: dict[str, Any], name: str = "record.json") -> None:
    with open(long_form(place / name), "w", encoding="utf-8") as file:
        json.dump(record, file, ensure_ascii=False, indent=1)
        file.flush()
        os.fsync(file.fileno())


def _read_record(place: Path) -> dict[str, Any]:
    """The record of an entry. Raises OSError or ValueError when it is not one that Buddy wrote."""
    with open(long_form(place / "record.json"), encoding="utf-8") as file:
        text = file.read(1_000_000)
    try:
        record = json.loads(text)
        original, at = record["original"], float(record["deleted_at"])
        if normalize(original, "C:\\") != original or not Path(original).name or not math.isfinite(at) or not 0 <= at < 1e11:
            raise ValueError
    except (KeyError, TypeError, AttributeError, OverflowError, RecursionError, PathError):
        raise ValueError("a damaged record") from None
    return {**record, "deleted_at": at}


def _known_versions(config: Config) -> dict[str, _Version]:
    known = _versions.setdefault(str(data_folder(config)), {})
    present = {place.name: place for place in _trash_places(config)}
    for kept_id in known.keys() - present.keys():
        del known[kept_id]
    for kept_id in present.keys() - known.keys():
        place = present[kept_id]
        try:
            record = _read_record(place)
            changed, size = record.get("change") == "changed", 0
            if changed:
                size = os.lstat(long_form(place / "item" / Path(record["original"]).name)).st_size  # always a single file
            known[kept_id] = _Version(changed, fold(record["original"]), str(record.get("task_id")), record["deleted_at"], size)
        except (OSError, ValueError):
            known[kept_id] = _Version(False, "", "", 0.0, 0)
    return known


def _make_room(config: Config, path: Path, size: int) -> None:
    """Drop old versions, the oldest first, until one more fits into the limits. Deleted files are never dropped.

    The first version that a task kept of a file is what "put back" on the page needs, so it goes last.
    """
    known = {kept_id: entry for kept_id, entry in _known_versions(config).items()
             if entry.changed and kept_id not in _busy}
    first: dict[tuple[str, str], str] = {}
    for kept_id, entry in sorted(known.items(), key=lambda item: item[1].at):
        first.setdefault((entry.original, entry.task), kept_id)
    protected = set(first.values())

    def drop(candidates: dict[str, _Version]) -> None:
        kept_id = min(candidates, key=lambda key: (key in protected, candidates[key].at))
        del known[kept_id]
        remove_entry(data_folder(config) / "trash" / kept_id)

    while len(same := {key: entry for key, entry in known.items() if entry.original == fold(path)}) >= MAX_VERSIONS:
        drop(same)
    while known and sum(entry.size for entry in known.values()) + size > MAX_VERSIONS_BYTES:
        drop(known)


def keep_problem(config: Config, size: int) -> str | None:
    """Why an old version of this size cannot be kept, as the end of a sentence, or None."""
    folder = data_folder(config)
    if is_link(folder / "trash"):
        return "Buddy's trash folder is a link"
    if size > MAX_VERSIONS_BYTES:
        return "it is larger than everything that Buddy keeps"
    while not folder.exists() and folder.parent != folder:
        folder = folder.parent  # the data folder is made with the first entry
    try:
        free = shutil.disk_usage(long_form(folder)).free
    except OSError as exc:
        return f"Buddy's trash folder cannot be used ({exc.strerror})"
    return "there is not enough room on the disk" if free < size + SPARE_BYTES else None


def keep_copy(config: Config, path: Path, data: bytes, after: str, **about: str) -> str:
    """Keep the present content of a file before it is overwritten. Returns the id for ``put_back``.

    ``after`` is the state that the overwriting leaves behind. It tells later whether anybody changed the file since.
    At most MAX_VERSIONS of a file and MAX_VERSIONS_BYTES in all are kept. Raises NotKept when there is no room.
    """
    problem = keep_problem(config, len(data))
    if problem:
        raise NotKept(problem)
    with _trash_lock:
        try:
            _make_room(config, path, len(data))
        except OSError:
            pass  # a program holds an old version; one more than the limit does no harm
        return _keep_copy(config, path, data, after, about)


def _keep_copy(config: Config, path: Path, data: bytes, after: str, about: dict[str, str]) -> str:
    place = _new_place(config)
    try:
        os.makedirs(long_form(place / "item"))
        _write_record(place, {"original": str(path), "deleted_at": time.time(), "change": "changed", "after": after,
                              **about})
        with open(long_form(place / "item" / path.name), "xb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
    except OSError as exc:
        remove_entry(place)
        raise PathError(f"The old version of {path} cannot be kept in Buddy's trash: {exc.strerror}. Nothing was "
                        "changed.") from None
    return place.name


def drop_copy(config: Config, kept_id: str) -> None:
    """Forget a kept version whose overwriting did not happen."""
    if _KEPT_ID.fullmatch(kept_id):
        remove_entry(data_folder(config) / "trash" / kept_id)


def put_back(config: Config, kept_id: str, force: bool = False, left: str | None = None) -> Path:
    """Put an old version, or a deleted file or folder, back in its place, at the user's wish. Returns the place.

    Raises ``Changed`` when something else is there now. With ``force`` that goes to the trash first, so this can
    be undone as well. ``left`` is what the task's last step left there, when that was a later step than the one
    that kept this version: a SHA-256, or "absent". The place must still be allowed.
    """
    if not _KEPT_ID.fullmatch(kept_id):
        raise PathError("There is no such old version.")
    with _claimed(kept_id, BUSY_SECONDS) as free:
        if not free:
            raise PathError("This old version is being put back or deleted right now.")
        when, back = _came_back.get(kept_id, (0.0, None))
        if back is not None and time.monotonic() - when < BACK_SECONDS and entry_state(back) != ABSENT \
                and not (data_folder(config) / "trash" / kept_id).exists():
            return back
        return _put_back(config, kept_id, force, left)


def _put_back(config: Config, kept_id: str, force: bool, left: str | None) -> Path:
    place = data_folder(config) / "trash" / kept_id
    try:
        record = _read_record(place)
        original = Path(record["original"])
        overwritten = record.get("change") == "changed"
        expected = {str(record["after"]) if overwritten else ABSENT}
    except (OSError, ValueError, KeyError):
        raise PathError("This old version is no longer in Buddy's trash.") from None
    if left:
        expected.add(left if left == ABSENT or left.startswith("sha256:") else f"sha256:{left}")
    item = place / "item" / original.name
    if entry_state(item) == ABSENT:
        raise PathError("This old version is no longer in Buddy's trash.")
    guard = PathGuard(config)
    target = guard.resolve(str(original), follow_last=False)
    if not same_path(target, original):
        raise PathError(f"{original} now leads to {target}, so nothing was put back.")

    here = entry_state(target)
    is_file = here != ABSENT and not is_link(target) and not target.is_dir()
    state, size = here, 0
    if is_file:
        with guard.open_read(target) as file:
            size = os.fstat(file.fileno()).st_size
            state = "sha256:" + hashlib.file_digest(file, "sha256").hexdigest()
    old = b""
    if overwritten:
        with open_exact(item) as file:
            old = read_limited(file, item, MAX_KEPT_BYTES)
        if state == content_state(old):
            return target
    if state not in expected and not force:
        raise Changed(f"{target} was {'deleted' if here == ABSENT else 'changed'} after this step.")
    if overwritten and is_file and size <= MAX_KEPT_BYTES:
        now = guard.read(target, MAX_KEPT_BYTES) or b""
        try:
            kept = keep_copy(config, target, now, content_state(old))
        except NotKept as exc:
            raise PathError(f"Nothing was changed: the present version of {target} cannot be kept, because {exc}.") from None
        try:
            guard.write(target, old, state)
        except PathError:
            drop_copy(config, kept)
            raise
        return target
    moved: Path | None = None
    if here != ABSENT:
        guard.check_removable(target)
        moved = move_to_trash(config, target, here)
    try:
        if overwritten:
            guard.write(target, old, ABSENT)
        else:
            move_entry(item, target, entry_state(item))
    except PathError as exc:
        if moved is None:
            raise
        try:
            move_entry(moved, target, entry_state(moved))
            remove_entry(moved.parents[1])
        except (PathError, OSError):
            raise PathError(f"{exc} {target} is empty now. What was there is in {moved}, and the older one is in "
                            f"{item}.") from None
        raise PathError(f"{exc} Nothing was changed.") from None
    if not overwritten:
        remove_entry(place)
        _came_back[kept_id] = (time.monotonic(), target)
        while len(_came_back) > 100:
            _came_back.popitem(last=False)
    return target


@dataclass(frozen=True)
class TrashEntry:
    id: str
    original: str  # empty when the record is damaged
    change: str  # "changed" (a kept old version) | "deleted"
    kept_at: float
    size: int
    folder: bool
    more: bool = False  # there is more in it than ``size`` says; counting all of it would take too long


@dataclass(frozen=True)
class Trash:
    entries: list[TrashEntry]  # newest first
    count: int  # of all entries, also those that are not listed
    size: int


def _trash_places(config: Config) -> list[Path]:
    folder = data_folder(config) / "trash"
    return [folder / name for name in trash_ids(config)]


def trash_ids(config: Config) -> list[str]:
    """The ids of everything in Buddy's trash, the newest first. Nothing is opened or measured, so this is quick."""
    try:
        entries = folder_entries(data_folder(config) / "trash")  # refuses a link in the place of the folder
    except (OSError, PathError):
        return []
    return sorted((entry.name for entry in entries if entry.is_folder and not entry.is_link and _KEPT_ID.fullmatch(entry.name)),
                  reverse=True)


def _size_of(place: Path) -> tuple[int, bool]:
    """The size of a file or a folder, and whether all of it was counted. Links are not entered, and it always ends soon."""
    size = seen = 0
    until = time.monotonic() + MEASURE_SECONDS
    waiting = [long_form(place)]
    while waiting:
        try:
            with os.scandir(waiting.pop()) as entries:
                for entry in entries:
                    seen += 1
                    if seen > MAX_MEASURED or time.monotonic() > until:
                        return size, False
                    info = entry.stat(follow_symlinks=False)
                    if info.st_file_attributes & _ATTRIBUTE_REPARSE and info.st_reparse_tag & _NAME_SURROGATE:
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        waiting.append(entry.path)
                    else:
                        size += info.st_size
        except OSError:
            pass  # may not be read, or was deleted a moment ago
    return size, True


def _folder_size(place: Path, record: dict[str, Any], until: float) -> tuple[int, bool]:
    """The size of a deleted folder. It is measured once, and then remembered in the record."""
    known, whole = record.get("size"), record.get("size_whole")
    if type(known) is int and 0 <= known < 2 ** 53 and type(whole) is bool:
        return known, whole
    if time.monotonic() > until:
        return 0, False
    size, whole = _size_of(place / "item")
    with _trash_lock:
        if record and place.name not in _busy:
            fresh = place / "record.new"
            try:
                _write_record(place, {**record, "size": size, "size_whole": whole}, fresh.name)
                os.replace(long_form(fresh), long_form(place / "record.json"))
            except OSError:
                pass  # then it is measured again the next time
    return size, whole


def trash_entries(config: Config, limit: int = 500, ids: Iterable[str] | None = None) -> Trash:
    """What lies in Buddy's trash, for the user. With ``ids`` only these, in this order; unknown ones are left out."""
    entries = []
    until = time.monotonic() + LISTING_SECONDS
    places = _trash_places(config)
    if ids is not None:
        known = {place.name: place for place in places}
        places = [known[kept_id] for kept_id in dict.fromkeys(ids) if kept_id in known]
    for place in places:
        item = place / "item"
        try:
            record = _read_record(place)
            original, kept_at = record["original"], record["deleted_at"]
            change = "changed" if record.get("change") == "changed" else "deleted"
        except (OSError, ValueError):
            record = {}
            original, change = "", "deleted"
            try:
                kept_at = time.mktime(time.strptime(place.name[:15], "%Y%m%d-%H%M%S"))
            except (ValueError, OverflowError):
                kept_at = 0.0
        try:
            found = item / Path(original).name if original else next(item.iterdir(), item)
            folder = found.is_dir() and not is_link(found)
        except OSError:
            folder = False
        if is_link(item):
            size, whole = 0, True
        else:
            size, whole = _folder_size(place, record, until) if folder else _size_of(item)
        entries.append(TrashEntry(place.name, original, change, kept_at, size, folder, not whole))
    if ids is not None:
        return Trash(entries, len(entries), sum(entry.size for entry in entries))
    entries.sort(key=lambda entry: (entry.kept_at, entry.id), reverse=True)
    return Trash(entries[:limit], len(entries), sum(entry.size for entry in entries))


def delete_trash(config: Config, ids: Iterable[str]) -> tuple[int, int]:
    """Delete entries of the trash for good, at the user's wish. Returns how many went and how many could not."""
    deleted = 0
    ids = list(dict.fromkeys(ids))
    places = {place.name: place for place in _trash_places(config)}
    for kept_id in ids:
        if kept_id not in places:
            continue
        with _claimed(kept_id) as free:
            try:
                if free:
                    remove_entry(places[kept_id] / "item")  # first, so that something that is in use keeps its record
                    remove_entry(places[kept_id])
                    deleted += 1
            except OSError:
                pass
    return deleted, len(ids) - deleted


# --- Files from the user -----------------------------------------------------


def clean_name(raw: str) -> str:
    """One harmless file name made from a name that came from elsewhere."""
    text = unicodedata.normalize("NFC", raw.replace("\\", "/").rsplit("/", 1)[-1])
    name = ""
    for char in text:
        kind = unicodedata.category(char)
        if kind in ("Cc", "Cf", "Cn", "Co", "Cs", "Zl", "Zp"):
            continue  # invisible, or turns the reading direction around
        name += "_" if char in '<>:"|?*' else " " if kind == "Zs" else char
    name = name.strip().rstrip(". ") or "file"
    stem, ending = ntpath.splitext(name)
    if len(ending) > 20:
        stem, ending = name, ""
    name = stem[:MAX_NAME_CHARS - len(ending)].rstrip(" " if ending else ". ") + ending
    if name.lower().endswith(".buddy-tmp"):  # Buddy's own ending for files that are not finished
        name = name[:-len(".buddy-tmp")] + "_buddy-tmp"
    if _DEVICE_NAME.fullmatch(name.split(".")[0].rstrip(" ")):
        name = "_" + name
    return name


def _numbered(name: str, number: int) -> str:
    stem, ending = ntpath.splitext(name)
    return name if number == 1 else f"{stem} ({number}){ending}"


class Upload:
    """What ``new_upload`` yields: write the content to it. ``path`` is final once the block has ended."""

    def __init__(self, path: Path, stream: BinaryIO, size: int) -> None:
        self.path = path
        self._stream = stream
        self._left = size

    @property
    def missing(self) -> int:
        return self._left

    def write(self, data: bytes) -> int:
        self._left -= len(data)
        if self._left < 0:
            raise PathError("The file is larger than announced.")
        try:
            return self._stream.write(data)
        except OSError as exc:
            raise PathError(f"The file cannot be saved: {exc.strerror}.") from None


def _uploads(guard: PathGuard, workspace: Path) -> Path:
    folder = real_path(normalize(str(workspace), "C:\\")) / UPLOADS
    guard.check(folder)
    if is_link(folder):
        raise PathError(f"{folder} is a link, so no file is saved there.")
    return folder


@contextmanager
def new_upload(guard: PathGuard, workspace: Path, name: str, size: int) -> Iterator[Upload]:
    """Save a file from the user in <workspace>/buddy-files under a clean name that is still free.

    If the block fails, nothing stays behind.
    """
    folder, name = _uploads(guard, workspace), clean_name(name)
    if size < 0:
        raise PathError("The size of the file is not known.")
    with _held_folder(folder, create=True):
        free = shutil.disk_usage(long_form(folder)).free
        if size + SPARE_BYTES > free:
            raise PathError(f"There is not enough room on the disk for {name}.")
        planned = next(folder / _numbered(name, number) for number in range(1, 1_000_000)
                       if not os.path.lexists(long_form(folder / _numbered(name, number))))
        temp = folder / f".{secrets.token_hex(8)}.buddy-tmp"
        try:
            handle = _open(temp, _GENERIC_READ | _GENERIC_WRITE | _DELETE, _SHARE_READ | _SHARE_DELETE, 0, _CREATE_NEW)
        except OSError as exc:
            raise PathError(f"The file cannot be saved in {folder}: {exc.strerror}.") from None
        done = False
        try:
            with _borrow(handle, "wb") as stream:
                upload = Upload(planned, stream, size)
                yield upload
                if upload.missing:
                    raise PathError("The file did not arrive completely.")
                try:
                    stream.flush()
                    os.fsync(stream.fileno())
                except OSError as exc:
                    raise PathError(f"The file cannot be saved: {exc.strerror}.") from None
            for number in range(1, 1_000_000):
                target = folder / _numbered(name, number)
                try:
                    _rename_plain(handle, target, replace=False)
                    break
                except OSError as exc:
                    if exc.winerror not in (80, 183):
                        raise PathError(f"{target} cannot be saved: {exc.strerror}.") from None
            _require_name(handle, target)
            upload.path, done = target, True
        finally:
            if not done:
                remove = ctypes.c_ubyte(1)
                _kernel32.SetFileInformationByHandle(handle, _DISPOSITION_INFO, ctypes.byref(remove), 1)
            _kernel32.CloseHandle(handle)


def is_upload(guard: PathGuard, workspace: Path, path: str | Path) -> bool:
    """True for an ordinary file that lies directly in the upload folder of this workspace."""
    try:
        folder, found = _uploads(guard, workspace), guard.resolve(str(path), follow_last=False)
        if not same_path(found.parent, folder) or not same_path(found, path) or found.name.endswith(".buddy-tmp"):
            return False
        guard.open_read(found).close()
    except (PathError, OSError):
        return False
    return True


Streams = tuple[tuple[str, int], ...]  # name and size of each alternate data stream


def _streams(path: Path) -> Streams:
    """The extra data beside a file's own content, such as the mark "this came from the internet"."""
    data = ctypes.create_string_buffer(8 + 2 * 296)  # WIN32_FIND_STREAM_DATA
    search = _kernel32.FindFirstStreamW(long_form(path), 0, data, 0)
    if search in (None, _INVALID_HANDLE):
        error = ctypes.get_last_error()
        if error in (_END_OF_FILE, *_NOT_SUPPORTED):
            return ()  # none, or a disk that has no streams
        raise ctypes.WinError(error)
    found = []
    try:
        while True:
            name = ctypes.wstring_at(ctypes.addressof(data) + 8)
            if name != "::$DATA":  # that one is the content itself
                found.append((name.removesuffix(":$DATA"), struct.unpack_from("<q", data, 0)[0]))
            if not _kernel32.FindNextStreamW(search, data):
                return tuple(sorted(found))
    finally:
        _kernel32.FindClose(search)


def _inventory(source: Path, check: Callable[[], None]) -> list[tuple[Path, FolderEntry, Streams]]:
    """Everything under ``source`` by relative path, folders before what is in them. Refuses links."""
    if not source.is_dir():
        info = os.lstat(long_form(source))
        entry = FolderEntry(source.name, False, is_link(source), info.st_size, info.st_mtime)
        return [(Path(), entry, _streams(source))]
    found = [(Path(), FolderEntry(source.name, True, is_link(source), 0, 0.0), _streams(source))]
    folders = [Path()]
    while folders:
        folder = folders.pop()
        check()
        for entry in sorted(folder_entries(source / folder), key=lambda entry: entry.name):
            if entry.is_link:
                raise PathError(f"{source / folder / entry.name} is a link, and links cannot be moved to another "
                                "drive. Nothing was moved.")
            if entry.is_folder:
                entry = FolderEntry(entry.name, True, False, 0, 0.0)  # reading may touch a folder's own time
                folders.append(folder / entry.name)
            check()
            found.append((folder / entry.name, entry, _streams(source / folder / entry.name)))
    return found


def _copy_file(source: Path, target: Path, check: Callable[[], None]) -> None:
    with open_exact(source) as old, open(long_form(target), "xb") as new:
        while data := old.read(COPY_CHUNK):
            check()
            new.write(data)
        new.flush()
        os.fsync(new.fileno())


def _copy_stream(source: Path, target: Path, name: str, check: Callable[[], None]) -> None:
    with open(long_form(source) + name, "rb") as old, open(long_form(target) + name, "xb") as new:
        while data := old.read(COPY_CHUNK):
            check()
            new.write(data)


def _move_to_other_drive(source: Path, target: Path, stop: Stop | None) -> None:
    """Copy completely, make sure that the copy is right, and only then put it in place of the original."""
    def check() -> None:
        reason = stop() if stop is not None else None
        if reason:
            raise PathError(f"{source} was not moved, because {reason}. It is unchanged.")

    if is_link(source):
        raise PathError(f"{source} is a link, and links cannot be moved to another drive. Nothing was moved.")
    token = secrets.token_hex(6)
    partial = target.with_name(f"{target.name}.{token}.buddy-tmp")
    aside = source.with_name(f".{source.name}.{token}.buddy-tmp")
    try:
        entries = _inventory(source, check)
        size = sum(entry.size + sum(count for _, count in streams) for _, entry, streams in entries)
        free = shutil.disk_usage(long_form(target.parent)).free
        if size + SPARE_BYTES > free:
            raise PathError(f"{source} holds {size:,} bytes, and the other drive has only {free:,} bytes free. "
                            "Nothing was moved.")
        for name, entry, streams in entries:
            check()
            if entry.is_folder:
                os.mkdir(long_form(partial / name))
            else:
                _copy_file(source / name, partial / name, check)
            for stream, _ in streams:
                try:
                    _copy_stream(source / name, partial / name, stream, check)
                except OSError as exc:
                    raise PathError(f"{source / name} has extra data ({stream[1:]}) that cannot be copied to the other "
                                    f"drive: {exc.strerror}. Nothing was moved.") from None
        for name, _, _ in reversed(entries):  # times last, and a folder after what is in it
            shutil.copystat(long_form(source / name), long_form(partial / name))
        copied = [(name, entry.size, streams) for name, entry, streams in _inventory(partial, check)]
        wanted = [(name, entry.size, streams) for name, entry, streams in entries]
        if _inventory(source, check) != entries or copied != wanted:
            raise PathError(f"{source} changed while it was copied, so it was not moved.")
        check()
        # From here on it takes two renames, which are quick, so there is nothing to stop.
        try:
            os.rename(long_form(source), long_form(aside))
        except OSError as exc:
            raise PathError(f"{source} cannot be moved: it or something in it is in use, or Windows refused access "
                            f"({exc.strerror}). It is unchanged.") from None
        try:
            os.rename(long_form(partial), long_form(target))
        except OSError:
            os.rename(long_form(aside), long_form(source))
            raise
    except (OSError, PathError) as exc:
        remove_entry(partial)
        if isinstance(exc, PathError):
            raise
        raise PathError(f"{source} could not be copied to {target}: {exc.strerror}. The original is "
                        "unchanged.") from None
    try:
        remove_entry(aside)
    except OSError as exc:
        raise PathError(f"{source} was moved to {target}, but a part of the original could not be removed and is "
                        f"still in {aside}: {exc.strerror}.") from None


def remove_entry(path: Path) -> None:
    """Remove a file or a whole folder for good, without following links."""
    def make_writable(function: object, name: str, _error: BaseException) -> None:
        os.chmod(name, stat.S_IWRITE)
        function(name)  # type: ignore[operator]

    if not os.path.lexists(long_form(path)):
        return
    if path.is_dir():
        shutil.rmtree(long_form(path), onexc=make_writable)
        return
    os.chmod(long_form(path), stat.S_IWRITE)
    os.unlink(long_form(path))

