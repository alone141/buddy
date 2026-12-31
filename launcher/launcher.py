"""Starts the selected version of Buddy, and goes back to the previous one when a new one does not work.

This file lives outside the versions folder and imports nothing from Buddy, so no version can change it.
Standard library only. Layout: <root>/launcher/launcher.py, <root>/versions/<id>/ with buddy, tests and docs,
<root>/versions/<id>.json (the version's record) and <root>/current.json (what is selected).

    launcher.py start [--reset-password] | run   run Buddy until the user stops it
    launcher.py go-back                          end Buddy, and start the version before
    launcher.py rollback                         select the previous version for the next start
    launcher.py install --staged FOLDER --version NAME [--root ROOT]
    launcher.py anything else                    passed on to the selected version

A version that was just selected is on trial. It must report that it works before it counts as good. Every
change of current.json replaces the file in one step, and is made so that a power cut at any moment leaves a
state from which the next start continues.
"""

from __future__ import annotations

import builtins
import contextlib
import ctypes
import errno
import fnmatch
import hashlib
import json
import msvcrt
import os
import platform
import re
import runpy
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import tomllib
from ctypes import wintypes
from pathlib import Path
from typing import Any, Callable, Iterator

FORMAT = 1
RESTART, STOPPED, ELSEWHERE, CANNOT_START = 75, 76, 77, 78  # exit codes of a version. Any other is a crash.
PARTS = ("buddy", "tests", "docs")
MAX_ATTEMPTS = 3  # a power cut during a trial is not the version's fault, but only so often
KEEP_COPIES = 5
PROBATION = 7 * 86400.0  # a version that has worked for longer is not replaced because of crashes
DAY = 86400.0
NEEDED_SPACE = 50_000_000  # with less free space on the disk, a crash on trial may be the disk's fault
HELD_SECONDS = 60.0  # how long the launcher waits for a file that another program holds
SHORT_SECONDS = 6.0  # the same for others that use this file, such as Buddy itself: they can try again later
TELL_AFTER = 5.0  # seconds of waiting before the user is told why
Waiting = Callable[[BaseException, float], None]  # called again and again meanwhile, with the reason and the seconds so far
GO_BACK_ENTRY = '"Go back to the previous Buddy" in the Start Menu'
ADVICE = ("Buddy runs the version from before again. On the Updates page you can read what went wrong, let Buddy correct "
          "the change, or try that version once more.")
NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,120}")

State = dict[str, Any]


class Fault(Exception):
    """Something is wrong. The message is for the user."""


class PcProblem(Fault):
    """Something is wrong with the PC, such as a full disk. No version is to blame, and the next start tries again."""


class Ended(Exception):
    """The user ended Buddy while the launcher was waiting."""


class _NotStarted(Exception):
    """Windows did not let the program start, because another one holds it."""


class NothingBefore(Fault):
    """There is no earlier version to go back to."""


def is_full(error: BaseException) -> bool:
    if isinstance(error, sqlite3.Error):
        return "full" in str(error)
    return isinstance(error, OSError) and (error.errno == errno.ENOSPC or getattr(error, "winerror", None) in (39, 112))


FULL = "The disk is full. Free some space, then start Buddy again."
ALMOST_FULL = "The disk is almost full, and Buddy ended unexpectedly. Free some space, then start Buddy again."


# --- Files -------------------------------------------------------------------
#
# Everything below reads, writes, renames and deletes files only with the functions of this part. They wait for a file that another
# program holds, and never take "cannot be read just now" for "is not there". The few exceptions say so with "Not waited for:".


class _Patience(threading.local):
    """How long this thread waits for a held file, and whom it tells meanwhile."""

    seconds = SHORT_SECONDS
    waiting: Waiting | None = None


_patience = _Patience()


@contextlib.contextmanager
def patience(seconds: float, waiting: Waiting | None = None) -> Iterator[None]:
    before = _patience.seconds, _patience.waiting
    _patience.seconds, _patience.waiting = seconds, waiting
    try:
        yield
    finally:
        _patience.seconds, _patience.waiting = before


def is_held(error: BaseException) -> bool:
    """Whether another program keeps a file to itself right now. A virus scanner does that with files that are new to it.

    That says nothing about the file. A missing or damaged one gives other errors, and those count at once.
    """
    if isinstance(error, sqlite3.Error):
        # SQLite says "disk I/O error" when the file is taken away from it in the middle.
        return (getattr(error, "sqlite_errorcode", 0) & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED,
                                                                  sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_IOERR)
    return isinstance(error, PermissionError)


def patiently(path: Path, work: Callable[[], Any]) -> Any:
    """Do it again while another program holds a file. Raises PcProblem when that does not end: no version is to blame.

    ``work`` must be able to begin again after it was interrupted. ``path`` is only for the message.
    """
    began = time.monotonic()
    while True:
        try:
            return work()
        except (OSError, sqlite3.Error) as error:
            waited = time.monotonic() - began
            if not is_held(error):
                raise
            if waited >= _patience.seconds:
                raise PcProblem(f"Buddy cannot use {path} at the moment. Another program holds it, perhaps the virus scanner, or your "
                                f"Windows account has no right to it. Try again in a few minutes. ({error})") from error
            if _patience.waiting is not None:
                _patience.waiting(error, waited)
            time.sleep(min(0.25, max(0.02, waited)))


def exists(path: Path) -> bool:
    try:
        patiently(path, lambda: os.stat(path))
        return True
    except (FileNotFoundError, NotADirectoryError):
        return False


def read_patiently(path: Path) -> bytes | None:
    """The whole file, or None when it does not exist."""
    try:
        return patiently(path, lambda: Path(path).read_bytes())
    except FileNotFoundError:
        return None


def write_through(path: Path, data: bytes) -> None:
    """Write a file that nobody else knows yet, down to the disk."""
    def write() -> None:
        with open(path, "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
    make_folder(path.parent)
    patiently(path, write)


def move(source: Path, target: Path) -> None:
    """In one step, also over a file that is there."""
    patiently(target, lambda: os.replace(source, target))


def remove_file(path: Path) -> None:
    patiently(path, lambda: Path(path).unlink(missing_ok=True))


def make_folder(path: Path) -> None:
    patiently(path, lambda: Path(path).mkdir(parents=True, exist_ok=True))


def names_in(folder: Path, pattern: str) -> list[Path]:
    """The matching files of a folder. None when the folder does not exist."""
    def look() -> list[Path]:
        try:
            with os.scandir(folder) as entries:
                return [Path(entry.path) for entry in entries if fnmatch.fnmatchcase(entry.name, pattern)]
        except FileNotFoundError:
            return []
    return patiently(folder, look)


def replace_file(path: Path, data: bytes) -> None:
    """Write a file in one step. The temporary file is in versions/, the only folder Buddy may always write."""
    folder = path.parent if path.parent.name == "versions" else path.parent / "versions"
    temporary = folder / f".new-{secrets.token_hex(6)}"
    try:
        write_through(temporary, data)
        move(temporary, path)
    finally:
        clean_up(lambda: remove_file(temporary))


def clean_up(work: Callable[[], Any]) -> None:
    """Something that is only in the way. The next start tries again, so nothing waits long for it, and nothing fails."""
    with contextlib.suppress(OSError, Fault), patience(1.0):
        work()


def remove_folder(folder: Path) -> None:
    def remove() -> None:
        shutil.rmtree(folder, ignore_errors=True)
        if os.path.lexists(folder):
            raise PermissionError(errno.EACCES, "This folder cannot be deleted yet", str(folder))
    patiently(folder, remove)


@contextlib.contextmanager
def file_lock(path: Path, seconds: float = 0.0) -> Iterator[bool]:
    """Yields whether the lock was free within ``seconds``. Windows drops it when the process ends."""
    handle = patiently(path, lambda: os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOINHERIT))
    held = False
    try:
        end = time.monotonic() + seconds
        while True:
            try:
                msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
                held = True
                break
            except OSError:
                if time.monotonic() >= end:
                    break
                time.sleep(0.02)
        yield held
    finally:
        if held:
            os.lseek(handle, 0, os.SEEK_SET)
            msvcrt.locking(handle, msvcrt.LK_UNLCK, 1)
        os.close(handle)


def is_locked(path: Path) -> bool:
    if not exists(path):
        return False
    with file_lock(path) as free:
        return not free


# --- Versions ----------------------------------------------------------------


def list_files(folder: Path) -> list[str]:
    """Every file below a version folder, with forward slashes. Folders named __pycache__ do not count."""
    found: list[str] = []

    def visit(current: Path, prefix: str) -> None:
        def look() -> list[tuple[str, int, bool]]:
            with os.scandir(current) as entries:
                return [(entry.name, entry.stat(follow_symlinks=False).st_file_attributes, entry.is_dir(follow_symlinks=False))
                        for entry in entries]
        for name, attributes, is_folder in patiently(current, look):
            if attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise Fault(f"{current / name} is a link.")
            if not NAME.fullmatch(name) or name.endswith("."):
                raise Fault(f"{current / name} has a name that a version cannot contain.")
            if not is_folder:
                found.append(prefix + name)
            elif name != "__pycache__":
                visit(current / name, f"{prefix}{name}/")

    visit(folder, "")
    return sorted(found)


def hash_version(folder: Path) -> str:
    """SHA-256 of one line per file: its own SHA-256, two spaces, its path."""
    def digest_of(path: Path) -> str:
        with open(path, "rb") as file:
            return hashlib.file_digest(file, "sha256").hexdigest()

    digest = hashlib.sha256()
    for name in list_files(folder):
        digest.update(f"{patiently(folder / name, lambda: digest_of(folder / name))}  {name}\n".encode())
    return digest.hexdigest()


def clean_caches(folder: Path) -> bool:
    """Remove all __pycache__ folders. They are not in the hash, so nothing may be left in one."""
    def refuse(error: OSError) -> None:
        raise error  # else a folder that is held would be passed over

    def look() -> tuple[list[Path], bool]:
        caches, file = [], False
        for current, folders, files in os.walk(folder, onerror=refuse):
            if "__pycache__" in folders:
                folders.remove("__pycache__")
                caches.append(Path(current) / "__pycache__")
            file = file or "__pycache__" in files
        return caches, file

    caches, file = patiently(folder, look)
    for cache in caches:
        remove_folder(cache)
    return not file


def folder_of(root: Path, version: str) -> Path:
    if not isinstance(version, str) or not NAME.fullmatch(version):
        raise Fault(f"{version!r} is not a version name.")
    return root / "versions" / version


def problem_with(root: Path, version: str, sha256: str) -> str | None:
    """Why a version cannot be used, or None. Raises PcProblem when another program keeps it from being checked."""
    try:
        folder = folder_of(root, version)
        if not exists(folder / "buddy"):
            return "Its folder is missing."
        if not clean_caches(folder):
            return "It holds cached program files that cannot be removed."
        if hash_version(folder) != sha256:
            return "Its files are not the ones that were installed."
    except PcProblem:
        raise
    except (Fault, OSError) as error:
        return f"Its files cannot be checked: {error}"
    return None


def read_record(root: Path, version: str) -> dict[str, Any] | None:
    """A version's record, or None when it is missing or damaged. Raises when a program holds it: that is neither."""
    try:
        record = json.loads((read_patiently(root / "versions" / f"{version}.json") or b"").decode("utf-8"))
    except ValueError:
        return None
    good = isinstance(record, dict) and record.get("id") == version and isinstance(record.get("sha256"), str)
    return record if good else None


def read_records(root: Path) -> tuple[list[dict[str, Any]], set[str]]:
    """The records of all versions, newest first, and the names of those that another program holds all the time.

    Whoever chooses a version by them must not act as if a held one were not there.
    """
    found, held, end = [], set(), time.monotonic() + _patience.seconds
    for path in names_in(root / "versions", "*.json"):
        if NAME.fullmatch(path.stem):
            try:
                with patience(max(0.2, end - time.monotonic()), _patience.waiting):  # the time is for all of them together
                    found.append(read_record(root, path.stem))
            except PcProblem:
                held.add(path.stem)
    return sorted((record for record in found if record), key=lambda item: item.get("created_at") or 0.0, reverse=True), held


def list_records(root: Path) -> list[dict[str, Any]]:
    """Only to look at. One that a program holds is left out."""
    with contextlib.suppress(PcProblem), patience(0.5):
        return read_records(root)[0]
    return []


def change_record(root: Path, version: str, **changes: Any) -> None:
    """Note something in a version's own record. It outlives current.json, so a repair knows it too.

    ``failed`` holds why the version did not work, ``taken_back`` when the user went back from it.
    """
    record = read_record(root, version)
    if record is not None and any(record.get(name) != value for name, value in changes.items()):
        replace_file(root / "versions" / f"{version}.json", json.dumps({**record, **changes}, indent=2).encode("utf-8"))


def is_rejected(record: dict[str, Any]) -> bool:
    return bool(record.get("failed") or record.get("taken_back"))


def needed_schema(folder: Path) -> int | None:
    """The database schema that a version uses. None when it does not say. Raises when that file is held."""
    text = (read_patiently(folder / "buddy" / "store.py") or b"").decode("utf-8", "replace")
    found = re.search(r"^SCHEMA_VERSION\s*=\s*(\d+)\s*$", text, re.M)
    return int(found.group(1)) if found else None


def schema_of(folder: Path) -> int | None:
    """For Buddy's page, which only says what would happen."""
    try:
        return needed_schema(folder)
    except (Fault, OSError):
        return None


# --- What is selected --------------------------------------------------------


def read_state(root: Path) -> State | None:
    """current.json, or None when it is missing or damaged. Raises when a program holds it: that is neither."""
    try:
        state = json.loads((read_patiently(root / "current.json") or b"").decode("utf-8"))
    except ValueError:
        return None
    if not isinstance(state, dict) or not isinstance(state.get("version"), str) or not isinstance(state.get("sha256"), str):
        return None
    if not isinstance(state.get("format"), int) or state["format"] > FORMAT:
        raise Fault("current.json was written by a newer launcher.")
    return state


def write_state(root: Path, state: State) -> None:
    state["format"] = FORMAT
    replace_file(root / "current.json", json.dumps(state, indent=2).encode("utf-8"))


def change_state(root: Path, change: Callable[[State], Any]) -> State:
    """Read, change and write the state while no other process does. Buddy itself uses this too."""
    with file_lock(root / "versions" / "state.lock", 10.0) as free:
        if not free:
            raise Fault("current.json is in use by another program.")
        state = read_state(root)
        if state is None:
            raise Fault("current.json is missing or damaged.")
        before = json.dumps(state, sort_keys=True)
        change(state)
        if json.dumps(state, sort_keys=True) != before:
            write_state(root, state)
        return state


def _entry(state: State) -> dict[str, Any]:
    return {"version": state["version"], "sha256": state["sha256"], "healthy_since": state.get("healthy_since")}


def _choose(state: State, entry: dict[str, Any], healthy: bool) -> None:
    state.update(version=entry["version"], sha256=entry["sha256"], healthy_since=entry.get("healthy_since"),
                 healthy=healthy, attempts=0, held=0, tried=False, db_copy=None,
                 failing=None)


def is_waiting(state: State) -> bool:
    """True when the selected version has not been started since it was selected."""
    return not state.get("healthy") and not state.get("attempts") and state.get("previous") is not None


def select(root: Path, version: str) -> State:
    """Select a version for the next start. It is then on trial, and the present one becomes "previous".

    Selecting the version that runs, while another one waits, takes the waiting one back. Selecting an older
    version takes the present one back: it is not chosen again by itself.
    """
    record = read_record(root, version)
    if record is None:
        raise Fault(f"There is no version {version}.")
    problem = problem_with(root, version, record["sha256"])
    if problem:
        raise Fault(f"Version {version} cannot be used. {problem}")
    entry = {"version": version, "sha256": record["sha256"], "healthy_since": record.get("healthy_since")}
    change_record(root, version, failed=None, taken_back=None)
    present = read_state(root)
    left = present["version"] if present and present["version"] != version else None
    other = read_record(root, left) if left else None
    if left and other and (other.get("created_at") or 0.0) > (record.get("created_at") or 0.0):
        change_record(root, left, taken_back=time.time())

    def change(state: State) -> None:
        (state.setdefault("bad", {}) or {}).pop(version, None)
        if version == state["version"]:
            return
        if is_waiting(state):
            if version == state["previous"]["version"]:
                running, state["previous"], state["fallback"] = state["previous"], state.get("fallback"), None
                _choose(state, running, healthy=True)
                return
        else:
            state["fallback"], state["previous"] = state.get("previous"), _entry(state)
        _choose(state, entry, healthy=False)

    if present is None:
        with file_lock(root / "versions" / "state.lock", 10.0):
            state: State = {"previous": None, "fallback": None, "bad": {}, "notice": None}
            _choose(state, entry, healthy=False)
            write_state(root, state)
            return state
    return change_state(root, change)


def install(root: Path, staged: Path, name: str) -> dict[str, Any]:
    """Add a packaged version from a folder with buddy, tests and docs, and select it."""
    root, staged = Path(root).resolve(), Path(staged).resolve()
    versions = root / "versions"
    make_folder(versions)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,40}", name) or name.endswith("."):
        raise Fault(f"{name!r} is not a version name.")
    with file_lock(versions / "launcher.lock") as free:
        if not free:
            raise Fault("Buddy is running. Stop it first.")
        parts = {item.split("/")[0] for item in list_files(staged)}
        if "buddy" not in parts or parts - set(PARTS):
            raise Fault(f"{staged} must hold the folders buddy, tests and docs, and nothing else.")
        sha256 = hash_version(staged)
        records = read_records(root)[0]  # one that is held could only be the same version once more, which does no harm
        same = [item for item in records if item["sha256"] == sha256 and not problem_with(root, item["id"], sha256)]
        state = read_state(root)
        if same:
            version = same[0]["id"]
        else:
            version = f"{name}-{sha256[:8]}"
            if exists(versions / version) or exists(versions / f"{version}.json"):
                version = f"{version}-{secrets.token_hex(3)}"
            add_version(root, version, lambda folder: _copy_tree(staged, folder), {
                "parent_id": state["version"] if state else None, "reason": f"Installed from package {name}",
                "sha256": sha256, "source": "package"})
        select(root, version)
    return {"ok": True, "id": version, "sha256": sha256, "already_there": bool(same),
            "self_made": [item["id"] for item in records if item.get("source") == "self_edit"]}


def _copy_tree(source: Path, target: Path) -> None:
    for name in list_files(source):
        data = read_patiently(source / name)
        if data is None:
            raise Fault(f"{source / name} is missing.")
        write_through(target / name, data)


def add_version(root: Path, version: str, fill: Callable[[Path], None], record: dict[str, Any]) -> None:
    """Make versions/<id> and its record. ``fill`` writes the files into a new folder, and the hash must match."""
    target = folder_of(root, version)
    building = target.with_name(f".building-{secrets.token_hex(6)}")
    try:
        make_folder(building)
        fill(building)
        if hash_version(building) != record["sha256"]:
            raise Fault("The copy of the version is not the same as the original.")
        full = {"approved_at": None, "task_id": None, "call_id": None, "tests": None, "safety_files": [],
                "failed": None, "taken_back": None, "healthy_since": None, "opened_at": None,
                "created_at": time.time(), "python": platform.python_version(), **record, "id": version}
        # The record first: a record without its folder is plainly unusable, a folder without one is a riddle.
        replace_file(root / "versions" / f"{version}.json", json.dumps(full, indent=2).encode("utf-8"))
        patiently(target, lambda: building.rename(target))
    finally:
        clean_up(lambda: remove_folder(building))


# --- The database ------------------------------------------------------------


def _config_path(arguments: list[str]) -> Path:
    """Where the version will find its settings. This follows buddy/config.py."""
    named = os.environ.get("BUDDY_CONFIG")
    for index, item in enumerate(arguments):
        if item == "--config" and index + 1 < len(arguments):
            named = arguments[index + 1]
        elif item.startswith("--config="):
            named = item.partition("=")[2]
    local = os.environ.get("LOCALAPPDATA")
    default = (Path(local) if local else Path.home() / "AppData" / "Local") / "Buddy" / "config.toml"
    return Path(os.path.abspath(named)) if named else default


def _setting(arguments: list[str], *names: str) -> Any:
    try:
        value: Any = tomllib.loads((read_patiently(_config_path(arguments)) or b"").decode("utf-8-sig"))
        for name in names:
            value = value.get(name)
        return value
    except (OSError, ValueError, AttributeError):
        return None  # Buddy itself explains what is wrong with its settings


def data_folder(arguments: list[str]) -> Path:
    """Where the version will keep its data."""
    folder = _setting(arguments, "data_dir")
    if isinstance(folder, str) and folder:
        return Path(os.path.expandvars(os.path.expanduser(folder)))
    return _config_path(arguments).parent


def _connect(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path, timeout=1, isolation_level=None)  # ``patiently`` waits longer


def _ask_database(path: Path, question: str) -> Any:
    def ask() -> Any:
        with contextlib.closing(_connect(path)) as con:
            return con.execute(question).fetchone()[0]
    return patiently(path, ask)


def database_schema(path: Path) -> int:
    return _ask_database(path, "PRAGMA user_version")


def _last_event(path: Path) -> int | None:
    try:
        return _ask_database(path, "SELECT COALESCE(MAX(seq), 0) FROM events")
    except sqlite3.Error:
        return None


def copy_database(source: Path, target: Path, look: Callable[[], None] = lambda: None) -> None:
    """A complete copy in one file, with everything that is still in the write-ahead log. ``look`` is called in between."""
    temporary = target.with_name(f".new-{secrets.token_hex(6)}")

    def progress(status: int, _left: int, _all: int) -> None:
        look()
        if status & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):  # else ``backup`` itself would try for ever
            raise PermissionError(errno.EACCES, "The database is locked by another program", str(source))

    def copy() -> None:
        with contextlib.closing(_connect(source)) as old, contextlib.closing(_connect(temporary)) as new:
            old.backup(new, pages=2000, progress=progress)
            if new.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise Fault(f"The database {source} is damaged.")
        _to_the_disk(temporary)

    make_folder(target.parent)
    try:
        patiently(source, copy)
        move(temporary, target)
    finally:
        clean_up(lambda: remove_file(temporary))


def _to_the_disk(path: Path) -> None:
    with open(path, "r+b") as file:
        os.fsync(file.fileno())


def _copy_schema(path: Path) -> int:
    found = re.search(r"-schema(\d+)\.db$", path.name)
    return int(found.group(1)) if found else -1


# --- Ending together ---------------------------------------------------------


_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.CreateJobObjectW.restype = wintypes.HANDLE
_kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
_kernel32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
_kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
_kernel32.InitializeProcThreadAttributeList.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                                                        ctypes.POINTER(ctypes.c_size_t)]
_kernel32.UpdateProcThreadAttribute.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.c_size_t, ctypes.c_void_p,
                                                ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p]
_kernel32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
_kernel32.DeleteProcThreadAttributeList.restype = None
_kernel32.CreateProcessW.argtypes = [
    wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p,
    wintypes.LPCWSTR, ctypes.c_void_p, ctypes.c_void_p]
_kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
_kernel32.GetStdHandle.restype = wintypes.HANDLE
_kernel32.DuplicateHandle.argtypes = [wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.HANDLE),
                                      wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
_kernel32.WaitForSingleObject.restype = wintypes.DWORD
_kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
_kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]


class _JobLimits(ctypes.Structure):
    """JOBOBJECT_EXTENDED_LIMIT_INFORMATION. Only ``flags`` is used."""

    _fields_ = [("times", ctypes.c_longlong * 2), ("flags", wintypes.DWORD), ("sizes", ctypes.c_size_t * 2),
                ("active", wintypes.DWORD), ("affinity", ctypes.c_size_t), ("classes", wintypes.DWORD * 2),
                ("io", ctypes.c_ulonglong * 6), ("memory", ctypes.c_size_t * 4)]


def _make_job() -> int | None:
    """A job that ends the version when this process ends, however that happens.

    Programs that the version starts are not in it (silent breakaway). Buddy keeps the tools' programs in jobs of
    its own, which end with it. The user's browser window must not be closed by a restart.
    """
    job = _kernel32.CreateJobObjectW(None, None)
    limits = _JobLimits(flags=0x2000 | 0x1000)  # kill on close, silent breakaway
    if job and _kernel32.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
        return job
    return None


class _StartupInfo(ctypes.Structure):
    """STARTUPINFOEXW."""

    _fields_ = [("cb", wintypes.DWORD), ("texts", ctypes.c_void_p * 3), ("sizes", wintypes.DWORD * 7),
                ("dwFlags", wintypes.DWORD), ("wShowWindow", wintypes.WORD), ("cbReserved2", wintypes.WORD),
                ("lpReserved2", ctypes.c_void_p), ("handles", wintypes.HANDLE * 3), ("lpAttributeList", ctypes.c_void_p)]


class _ProcessInformation(ctypes.Structure):
    _fields_ = [("hProcess", wintypes.HANDLE), ("hThread", wintypes.HANDLE), ("dwProcessId", wintypes.DWORD),
                ("dwThreadId", wintypes.DWORD)]


_STANDARD = {"stdin": -10, "stdout": -11}


class _TiedProcess:
    """A process that is in ``job`` from its first moment. subprocess.Popen cannot do that.

    It has the part of Popen that this file uses, and treats handles, window and environment in the same way.
    ``errors`` is None or subprocess.PIPE. Raises OSError when Windows does not start it.
    """

    def __init__(self, job: int, argv: list[str], env: dict[str, str], errors: int | None) -> None:
        self.args = argv
        self.returncode: int | None = None
        self.stderr: Any = None
        with contextlib.ExitStack() as after:
            handles = None
            if errors is not None:
                handles, self.stderr = self._handles(after)
            try:
                self._handle = self._create(job, subprocess.list2cmdline(argv), env, handles)
            except BaseException:
                if self.stderr is not None:
                    self.stderr.close()
                raise

    @staticmethod
    def _handles(after: contextlib.ExitStack) -> tuple[list[int], Any]:
        """Inheritable input, output and error output for the child, and the end of the last one to read from."""
        read, write = os.pipe()
        after.callback(os.close, write)
        stream = open(read, "rb")  # Not waited for: a pipe of this program, no file.
        try:
            sources = []
            for number in _STANDARD.values():
                source = _kernel32.GetStdHandle(number & 0xFFFFFFFF)
                if source == ctypes.c_void_p(-1).value:  # a failure, and also the number for "this process"
                    raise ctypes.WinError(ctypes.get_last_error())
                if not source:  # started without a console, as the shortcuts do
                    # Not a closed pipe, as Popen would give: the first line that Buddy prints would end it with code 120.
                    nothing = os.open(os.devnull, os.O_RDWR)  # Not waited for: no file.
                    after.callback(os.close, nothing)
                    source = msvcrt.get_osfhandle(nothing)
                sources.append(source)
            handles, this = [], wintypes.HANDLE(-1)
            for source in (*sources, msvcrt.get_osfhandle(write)):
                copy = wintypes.HANDLE()
                if not _kernel32.DuplicateHandle(this, source, this, ctypes.byref(copy), 0, True, 2):  # the same access
                    raise ctypes.WinError(ctypes.get_last_error())
                after.callback(_kernel32.CloseHandle, copy.value)
                handles.append(copy.value)
            return handles, stream
        except BaseException:
            stream.close()
            raise

    @staticmethod
    def _create(job: int, line: str, env: dict[str, str], handles: list[int] | None) -> int:
        # Windows reads these arrays only when it creates the process, so they must live until then.
        values = {0x0002000D: (wintypes.HANDLE * 1)(job)}  # PROC_THREAD_ATTRIBUTE_JOB_LIST
        startup = _StartupInfo(cb=ctypes.sizeof(_StartupInfo))
        if handles is not None:
            values[0x00020002] = startup.handles = (wintypes.HANDLE * 3)(*handles)  # PROC_THREAD_ATTRIBUTE_HANDLE_LIST
            startup.dwFlags = subprocess.STARTF_USESTDHANDLES
        size = ctypes.c_size_t()
        _kernel32.InitializeProcThreadAttributeList(None, len(values), 0, ctypes.byref(size))
        attributes = ctypes.create_string_buffer(size.value)
        if not _kernel32.InitializeProcThreadAttributeList(attributes, len(values), 0, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            for attribute, value in values.items():
                if not _kernel32.UpdateProcThreadAttribute(attributes, 0, attribute, value, ctypes.sizeof(value), None, None):
                    raise ctypes.WinError(ctypes.get_last_error())
            startup.lpAttributeList = ctypes.addressof(attributes)
            block = ctypes.create_unicode_buffer(
                "\0".join(f"{name}={env[name]}" for name in sorted(env, key=str.upper)) + "\0")
            made = _ProcessInformation()
            sys.audit("subprocess.Popen", None, line, None, env)  # as Popen does
            # EXTENDED_STARTUPINFO_PRESENT and CREATE_UNICODE_ENVIRONMENT
            if not _kernel32.CreateProcessW(None, ctypes.create_unicode_buffer(line), None, None, handles is not None,
                                            0x00080000 | 0x00000400, block, None, ctypes.byref(startup), ctypes.byref(made)):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            _kernel32.DeleteProcThreadAttributeList(attributes)
        _kernel32.CloseHandle(made.hThread)
        return made.hProcess

    def wait(self, timeout: float | None = None) -> int:
        if self.returncode is None:
            result = _kernel32.WaitForSingleObject(self._handle, 0xFFFFFFFF if timeout is None else int(timeout * 1000))
            if result == 0x102:  # WAIT_TIMEOUT
                raise subprocess.TimeoutExpired(self.args, timeout or 0.0)
            code = wintypes.DWORD()
            if result != 0 or not _kernel32.GetExitCodeProcess(self._handle, ctypes.byref(code)):
                raise ctypes.WinError(ctypes.get_last_error())
            self.returncode = code.value
            _kernel32.CloseHandle(self._handle)
        return self.returncode

    def kill(self) -> None:
        if self.returncode is None and not _kernel32.TerminateProcess(self._handle, 1):
            error = ctypes.WinError(ctypes.get_last_error())
            if _kernel32.WaitForSingleObject(self._handle, 0) != 0:  # else it has just ended by itself
                raise error


# --- The launcher ------------------------------------------------------------


def own_sid() -> str:
    """The Windows account that runs this program. Names can be changed, this cannot."""
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                             ctypes.POINTER(wintypes.DWORD)]
    advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    _kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    token, size, text = wintypes.HANDLE(), wintypes.DWORD(), ctypes.c_void_p()
    if not advapi32.OpenProcessToken(_kernel32.GetCurrentProcess(), 0x8, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        buffer = ctypes.create_string_buffer(256)
        if not advapi32.GetTokenInformation(token, 1, buffer, len(buffer), ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        # TOKEN_USER starts with a pointer to the SID.
        if not advapi32.ConvertSidToStringSidW(ctypes.c_void_p.from_buffer(buffer), ctypes.byref(text)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return ctypes.wstring_at(text.value or 0)
        finally:
            _kernel32.LocalFree(text)
    finally:
        _kernel32.CloseHandle(token)


def account_name(sid: str) -> str | None:
    """PC\\name of an account, or None when Windows does not know it any more."""
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi32.ConvertStringSidToSidW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p)]
    advapi32.LookupAccountSidW.argtypes = [
        wintypes.LPCWSTR, ctypes.c_void_p, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(ctypes.c_int)]
    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    binary = ctypes.c_void_p()
    if not advapi32.ConvertStringSidToSidW(sid, ctypes.byref(binary)):
        return None
    try:
        name, domain = ctypes.create_unicode_buffer(300), ctypes.create_unicode_buffer(300)
        sizes, kind = (wintypes.DWORD(300), wintypes.DWORD(300)), ctypes.c_int()
        if not advapi32.LookupAccountSidW(None, binary, name, ctypes.byref(sizes[0]), domain, ctypes.byref(sizes[1]),
                                          ctypes.byref(kind)):
            return None
        return f"{domain.value}\\{name.value}"
    finally:
        _kernel32.LocalFree(binary)


class Launcher:
    def __init__(self, root: Path, arguments: list[str]) -> None:
        self.root = Path(root)
        self.versions = self.root / "versions"
        self.arguments = arguments
        self.stop_request = self.versions / "stop.request"
        self.note = self.versions / "launcher.json"  # which launcher runs, or ran last, and for which account
        self.id = secrets.token_hex(8)
        self.health_seconds = 300.0  # a slow PC whose virus scanner reads every new file needs its time
        self.slow_after = 30.0  # seconds after which the user is told that it is still starting
        self.trial_pause = 10.0  # before a version that could not start gets its second try
        self.stop_seconds = 20.0
        self.crash_limit = 3
        self.crash_window = 600.0
        self.crash_pauses = (2.0, 10.0)
        self.quick_restart = 10.0  # a restart sooner than this counts towards quick_limit
        self.quick_limit = 5
        self.day_limits = {"crash": 10, "restart": 50, "user restart": 200}
        self.job = _make_job()
        self.wish = False  # the user wants Buddy to end: Ctrl+C here, "go-back", or the page's button
        self.output = ""  # what ``recognise`` found in the error output of the last version. The rest is never kept.
        self.hint: _Hint | None = None
        self.waited = False
        with patience(HELD_SECONDS, self._waits):  # last, because the settings can be held as well
            self.data = data_folder(arguments)
        self.database = self.data / "buddy.db"
        self.copies = self.data / "db-copies"

    def log(self, text: str) -> None:
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n"
        path = self.versions / "launcher.log"
        with contextlib.suppress(OSError):  # Not waited for: a line in the log is never worth a pause.
            if path.exists() and path.stat().st_size > 1_000_000:
                os.replace(path, path.with_suffix(".log.1"))
            with open(path, "a", encoding="utf-8") as file:
                file.write(line)
        if sys.stderr is not None:
            print(f"Buddy launcher: {text}", file=sys.stderr, flush=True)

    # Waiting

    def _waits(self, error: BaseException, waited: float) -> None:
        """Another program holds a file. "Go back" and its like must work meanwhile, and the user should know."""
        self.waited = True
        self._look()
        if waited >= TELL_AFTER:
            self._tell("Buddy is waiting, because another program holds one of its files. That is often the virus scanner. "
                       f"Buddy goes on by itself as soon as it can.\n\n{error}")

    def _look(self) -> None:
        if self._stop_wanted():
            raise Ended

    def _problem_with(self, version: str, sha256: str) -> str | None:
        """As ``problem_with``. Files can change while one of them is waited for, so only a check without a break counts."""
        for _ in range(20):
            self.waited = False
            problem = problem_with(self.root, version, sha256)
            if problem is not None or not self.waited:
                return problem
        raise PcProblem("Another program holds Buddy's files again and again, perhaps the virus scanner. Try again in a few "
                        "minutes.")

    def _pause(self, seconds: float, why: str = "") -> None:
        began = time.monotonic()
        while (waited := time.monotonic() - began) < seconds:
            if self._stop_wanted():
                raise Ended
            if why and waited >= TELL_AFTER:
                self._tell(why)
            time.sleep(min(0.2, seconds - waited))

    def _tell(self, text: str) -> None:
        """Say once why nothing happens yet. Who has no console sees a small window that holds nothing up."""
        if self.hint is None:
            self.log(text.replace("\n\n", " "))
            self.hint = _Hint(text, sys.stderr is None and ("start" in self.arguments or "go-back" in self.arguments))

    def _no_more_waiting(self) -> None:
        if self.hint is not None:
            self.hint.close()
            self.hint = None

    # Start, watch, start again

    def run(self) -> int:
        """``start`` or ``run``: keep the selected version running until the user stops it."""
        rest = [item for item in self.arguments if not item.startswith("--config=")]
        if "--config" in rest:
            place = rest.index("--config")
            del rest[place:place + 2]
        # A typing mistake must not look like a version that does not work.
        if rest not in (["start"], ["run"], ["start", "--reset-password"]):
            raise Fault(f"Start Buddy with 'start' or 'run', not with {' '.join(self.arguments)!r}.")
        make_folder(self.versions)
        with file_lock(self.versions / "launcher.lock", 1.0) as free:
            if not free:
                self._refuse_other_account(rest[-1] if rest[-1] != "--reset-password" else "start --reset-password")
            if not free or is_locked(self.data / "buddy.lock"):
                return self._only_open()
            self._write_note(tied=self.job is not None)
            self._sweep()
            self._shorten_old_output()
            try:
                return self._keep_running()
            except Ended:
                self.wish = True
                return 0
            finally:
                self._no_more_waiting()

    def _write_note(self, tied: bool) -> None:
        """``tied`` says that Buddy cannot outlive this launcher, so a free lock means that it has ended."""
        replace_file(self.note, json.dumps({"id": self.id, "pid": os.getpid(), "sid": own_sid(), "data": str(self.data),
                                            "tied": tied}).encode("utf-8"))

    def _read_note(self) -> dict[str, Any]:
        """launcher.json, or nothing when it is missing or damaged. Raises when this account may not read it."""
        try:
            with patience(SHORT_SECONDS, _patience.waiting):  # another account's note may never become readable
                note = json.loads((read_patiently(self.note) or b"").decode("utf-8"))
        except ValueError:
            return {}
        return note if isinstance(note, dict) else {}

    def _other_account(self) -> tuple[str | None, str, bool]:
        """Whether another Windows account ran this Buddy last: its name, words for it, and whether it surely ended.

        The words are empty when it was this account, or one that Windows does not know any more: that one was
        removed on purpose.
        """
        try:
            note = self._read_note()
        except PcProblem:  # a file that this account may not read is somebody else's
            return None, "another Windows account", False
        sid = note.get("sid")
        name = account_name(sid) if isinstance(sid, str) and sid != own_sid() else None
        if name is None:
            return None, "", True
        ended = bool(note.get("tied"))  # then it ended together with its launcher
        if not ended:
            try:
                ended = isinstance(note.get("data"), str) and exists(Path(note["data"])) and not is_locked(
                    Path(note["data"]) / "buddy.lock")
            except (OSError, Fault):
                ended = False  # its folder cannot be looked into
        return name, f"the Windows account {name}", ended

    def _refuse_other_account(self, command: str) -> str:
        """Stop when another Windows account runs this Buddy, or perhaps still does.

        Going on would use this account's own data folder: a second Buddy, or a page that never appears.
        Returns a sentence for the question when the other account's Buddy has surely ended, else nothing.
        """
        name, who, ended = self._other_account()
        if not who:
            return ""
        runs = is_locked(self.versions / "launcher.lock")
        if command in ("start", "run"):
            raise Fault(f"This Buddy runs under {who}. Its page can be opened in a browser at the address that Buddy uses there.")
        if not runs and ended:
            return (f"This Buddy last ran under {who}. It is not running now. The version changes for that account too, but "
                    "Buddy then starts under your own account, with your own settings and tasks.")
        state = (f"This Buddy runs under {who}." if runs else
                 f"This Buddy last ran under {who}, and it cannot be seen from here whether it still runs.")
        python = Path(sys.executable).with_name("pythonw.exe")
        line = (f'runas /user:{name or "PC" + chr(92) + "ACCOUNT"} "\\"{python}\\" \\"{os.path.abspath(__file__)}\\" '
                f'{command}"')
        raise Fault(f"{state} To go on, press the Windows key and R, and paste the line below. Windows asks for the password "
                    "of that account. Restart the PC afterwards. (Ctrl+C copies this message. The line is also in "
                    f"{self.versions / 'launcher.log'}.)\n{line}")

    def _stop_wanted(self) -> bool:
        """Whether "go-back" asks exactly this launcher to end. A request for another one is left over.

        Not waited for: this is asked again a moment later.
        """
        try:
            return json.loads(self.stop_request.read_text(encoding="utf-8")).get("launcher") == self.id
        except (OSError, ValueError, AttributeError):
            return False

    def _keep_running(self) -> int:
        crashes: list[float] = []
        quick = refused = 0
        blocked = 0.0
        opened = False
        while True:
            state = self.prepare()
            version = state["version"]
            arguments = self.arguments if not opened else [
                "run" if item == "start" else item for item in self.arguments if item != "--reset-password"]
            began = time.monotonic()
            try:
                code, reported = self._watch(state, arguments)
            except _NotStarted as error:
                # Python itself is held. Whatever is waited for, the files are checked again before the next try.
                self._forget_attempt(version)
                blocked = blocked or time.monotonic()
                if time.monotonic() - blocked >= HELD_SECONDS:
                    raise PcProblem(f"Another program holds Buddy's Python, perhaps the virus scanner. Try again in a few minutes. "
                                    f"({error})") from error
                self._waits(error, time.monotonic() - blocked)
                time.sleep(0.25)
                continue
            blocked = 0.0
            opened = opened or bool(reported.get("window"))
            if self._ended_as_wished(code, reported):
                if self.wish or code == ELSEWHERE:
                    self._forget_attempt(version)
                # When only the version says that the user quit, the attempt counts until it has shown that it works.
                return 0
            quick = quick + 1 if code == RESTART and time.monotonic() - began < self.quick_restart else 0
            if code == RESTART and quick < self.quick_limit:
                # Restarts that the user asked for are no sign of trouble. But only the version says that they were,
                # so there is a limit for them too, far above what a person does in a day.
                kind = "user restart" if reported.get("restart") == "user" else "restart"
                if self._count_end(kind, version):
                    self._stop_starting(version, self._too_often(kind, version))
                continue

            state = change_state(self.root, lambda state: None)
            if state["version"] != version:
                continue  # Buddy selected another version just before it ended
            reason = {None: f"It did not report within {self.health_seconds:.0f} seconds that it works.",
                      RESTART: "It restarted again and again.",
                      STOPPED: "It ended by itself, although nobody closed it.",
                      ELSEWHERE: "It ended because another Buddy was running, but there was none.",
                      CANNOT_START: "It could not start."}.get(code, f"It ended unexpectedly with code {code}.")
            self.log(f"Version {version}: {reason}")
            if self.output and sys.stderr is not None:
                print(self.output, file=sys.stderr, flush=True)
            refused = refused + 1 if code == CANNOT_START else 0
            again = f"Buddy is starting once more. {reason}"
            if not state.get("healthy"):
                if self._disk_is_full() and (state.get("attempts") or 0) <= MAX_ATTEMPTS:
                    raise PcProblem(ALMOST_FULL)  # the attempt counts, so this cannot go on for ever
                if code not in (None, RESTART, STOPPED, ELSEWHERE) and (state.get("attempts") or 0) < 2:
                    # A file that was held in that moment looks the same as a broken version. That one fails again.
                    self.log(f"Version {version} gets a second try.")
                    self._pause(self.trial_pause, again)
                    continue
                self._set_failing(version, reason)
                continue
            if code == CANNOT_START and refused < 2:
                self._pause(self.trial_pause, again)
                continue
            if code == CANNOT_START:
                known = " ".join(line for line in self.output.splitlines() if line in _SENTENCES.values() or _NUMBER.fullmatch(line))
                raise Fault(f"Buddy could not start. {known}\n\nTo see its own message, open Command Prompt and run:\n"
                            f'"{self.root / "launcher" / "buddy.cmd"}" probe')
            too_often = self._count_end("crash", version)
            now = time.monotonic()
            crashes = [moment for moment in crashes if now - moment < self.crash_window] + [now]
            if not too_often and len(crashes) < self.crash_limit and code != RESTART:
                self._pause(self.crash_pauses[min(len(crashes), len(self.crash_pauses)) - 1], again)
                continue
            why = (self._too_often("crash", version) if too_often
                   else f"It crashed {len(crashes)} times. {reason}")
            fresh = time.time() - (state.get("healthy_since") or 0.0) < PROBATION
            if not fresh or not self._others(state):
                self._stop_starting(version, why)
            self._set_failing(version, why)
            crashes, quick = [], 0

    def _ended_as_wished(self, code: int | None, reported: dict[str, Any]) -> bool:
        """Whether Buddy ended because the user wanted that. A version's word alone does not count on trial."""
        if self.wish or reported.get("quit"):
            return True
        if code == ELSEWHERE:
            return is_locked(self.data / "buddy.lock")
        state = read_state(self.root) or {}
        return code == STOPPED and bool(state.get("healthy"))

    def _count_end(self, kind: str, version: str) -> bool:
        """Count a version's crashes and restarts over a day, across starts. True when there were too many."""
        count = 0

        def change(state: State) -> None:
            nonlocal count
            now = time.time()
            recent = [item for item in state.get("ends") or [] if len(item) == 3 and abs(now - item[0]) < DAY]
            state["ends"] = [*recent, [now, kind, version]][-1000:]
            count = sum(item[1:] == [kind, version] for item in state["ends"])
        change_state(self.root, change)
        return count >= self.day_limits[kind]

    def _too_often(self, kind: str, version: str) -> str:
        what = {"crash": "ended unexpectedly {} times or more within a day.",
                "restart": "restarted by itself {} times or more within a day.",
                "user restart": "restarted {} times or more on request within a day. That is more than a person does."}
        return f"Version {version} {what[kind].format(self.day_limits[kind])}"

    def _stop_starting(self, version: str, reason: str) -> None:
        advice = f"Start Buddy again to try once more. If that does not help, use {GO_BACK_ENTRY}."
        reason = f"{reason} So Buddy was not started again by itself."

        def change(state: State) -> None:
            state["notice"] = self._notice(state, "stopped", None, version, reason, advice, self.output)
        change_state(self.root, change)
        raise Fault(f"{reason} {advice}")

    @staticmethod
    def _notice(state: State, kind: str, failed: str | None, running: str, reason: str, advice: str,
                output: str) -> dict[str, Any]:
        """What the page shows. Work that was kept in a separate file stays named until the user dismisses it."""
        return {"kind": kind, "failed_version": failed, "running_version": running, "reason": reason, "at": time.time(),
                "kept_work": (state.get("notice") or {}).get("kept_work"), "logged": False, "advice": advice,
                "last_output": output}

    def _disk_is_full(self) -> bool:
        for folder in (self.versions, self.data):
            try:
                if shutil.disk_usage(folder).free < NEEDED_SPACE:  # Not waited for: it opens no file.
                    return True
            except OSError:
                pass  # the folder does not exist yet
        return False

    def _watch(self, state: State, arguments: list[str]) -> tuple[int | None, dict[str, Any]]:
        """Run a version to its end. The code is None when it was ended here because it never reported."""
        status = self.versions / f".status-{secrets.token_hex(8)}"
        try:
            child = self._spawn(state["version"], arguments, subprocess.PIPE, BUDDY_LAUNCHER_STATUS=str(status))
        except PermissionError as error:
            raise _NotStarted(str(error)) from error
        self._no_more_waiting()
        listener = _Listener(child.stderr)
        healthy, reported, waited, ending = bool(state.get("healthy")), {}, 0.0, 0.0
        marked, next_try = False, 0.0
        try:
            while True:
                before = time.monotonic()
                try:
                    code = child.wait(0.2)
                except subprocess.TimeoutExpired:
                    code = None
                except KeyboardInterrupt:
                    self.wish = True  # the version got the same signal and stops by itself
                    continue
                # Sleep of the PC shows as one long step, and is not the version's time.
                step = min(time.monotonic() - before, 1.0)
                waited += step
                # The status is looked at five times a second, so a held one matters only when it is the last look.
                with patience(0.0) if code is None else contextlib.nullcontext(), \
                        contextlib.suppress(PcProblem, OSError, ValueError):
                    reported = json.loads((read_patiently(status) or b"").decode("utf-8"))
                healthy = healthy or bool(reported.get("healthy"))
                if healthy:
                    self._no_more_waiting()
                elif waited > self.slow_after:
                    self._tell("Buddy is still starting. The first start of a new version can take some minutes.")
                if reported.get("healthy") and not marked and (code is not None or time.monotonic() >= next_try):
                    try:
                        # A Buddy that runs needs this loop, and the user who closed Buddy waits for nothing. But when it ended
                        # by itself, what it reported decides about the version, so the report must not get lost.
                        by_itself = code is not None and not self.wish and not reported.get("quit")
                        with contextlib.nullcontext() if by_itself else patience(1.0):
                            self._mark_healthy(state["version"])
                        marked = True
                    except (Fault, OSError) as error:  # a held file must not end a Buddy that works
                        if by_itself and isinstance(error, PcProblem):
                            raise
                        next_try = time.monotonic() + 5.0
                        self.log(f"The report of version {state['version']} could not be saved yet: {error}")
                if code is not None:
                    return code, reported
                if self._stop_wanted():
                    self.wish = True
                    with contextlib.suppress(OSError):  # Not waited for: it is done again in the next round.
                        status.with_name(f"{status.name}.stop").touch()
                    ending += step
                    if ending > self.stop_seconds:
                        self.log("Buddy did not close by itself, so it was ended.")
                        child.kill()
                        child.wait()
                        return STOPPED, reported
                if not healthy and waited > self.health_seconds:
                    child.kill()  # its own children are in job objects and end with it
                    child.wait()
                    return None, reported
        finally:
            self._no_more_waiting()
            self.output = recognise(said, self.versions / state["version"]) if (said := listener.end()).strip() else ""
            for path in (status, status.with_name(f"{status.name}.stop")):
                clean_up(lambda: remove_file(path))

    def _spawn(self, version: str, arguments: list[str], errors: int | None = None,
               **extra: str) -> subprocess.Popen[bytes] | _TiedProcess:
        env = {name: value for name, value in os.environ.items()
               if name.upper() not in ("BUDDY_LAUNCHER_STATUS", "BUDDY_ONLY_OPEN")}
        env.update(BUDDY_ROOT=str(self.root), BUDDY_VERSION=version, **extra)
        # Cached files are not in the hash. This place for them lies below a file, so nothing can ever be there.
        own = os.path.abspath(__file__)
        argv = [sys.executable, "-B", "-X", f"pycache_prefix={os.path.join(own, 'none')}", own, "--run-version",
                str(folder_of(self.root, version)), *arguments]
        if self.job is not None:
            with contextlib.suppress(OSError):  # then in two steps, as below
                return _TiedProcess(self.job, argv, env, errors)
        missing = {} if errors is None else {name: subprocess.DEVNULL for name, number in _STANDARD.items()
                                             if not _kernel32.GetStdHandle(number & 0xFFFFFFFF)}  # see _handles
        child = subprocess.Popen(argv, env=env, stderr=errors, **missing)
        if self.job is None or not _kernel32.AssignProcessToJobObject(self.job, int(child._handle)):
            self.log("Buddy will go on running if its launcher is ended.")
            if errors is not None:  # the one that is kept running, not a short command beside it
                self._write_note(tied=False)
        return child

    def _mark_healthy(self, version: str) -> None:
        first = False
        change_record(self.root, version, taken_back=None)  # left by a way back that a power cut interrupted
        state = read_state(self.root) or {}
        rejected: set[str] = set()
        if state.get("version") == version and not state.get("healthy"):
            for item in (state.get("previous"), state.get("fallback")):
                if item and is_rejected(read_record(self.root, item["version"]) or {}):
                    rejected.add(item["version"])

        def change(state: State) -> None:
            nonlocal first
            if state["version"] == version and not state.get("healthy"):
                first = True
                # The version that the user went back from stood by until now. It is no place to return to.
                stay = [item for item in (state.get("previous"), state.get("fallback"))
                        if item and item["version"] != version and item["version"] not in rejected]
                state["previous"], state["fallback"] = (stay + [None, None])[:2]
                state.update(healthy=True, attempts=0, healthy_since=state.get("healthy_since") or time.time())
        state = change_state(self.root, change)
        if (read_record(self.root, version) or {}).get("healthy_since") is None:
            change_record(self.root, version, healthy_since=state.get("healthy_since") or time.time())
        if first:
            self.log(f"Version {version} works.")

    def _forget_attempt(self, version: str) -> None:
        def change(state: State) -> None:
            if state["version"] == version and not state.get("healthy") and state.get("attempts"):
                state["attempts"] -= 1
        change_state(self.root, change)

    def _set_failing(self, version: str, reason: str) -> None:
        def change(state: State) -> None:
            if state["version"] == version:
                state["failing"], state["failing_output"] = reason, self.output
        change_state(self.root, change)

    # Before each start

    def prepare(self) -> State:
        """Finish what an interrupted start left, and return a state whose version may be started now."""
        for _ in range(200):  # far more than there are versions to give up, and things to wait for
            state = read_state(self.root) or self._rebuild_state()
            if state.get("restoring"):
                self._restore(state["restoring"])
                continue
            if state.get("failing"):
                self._go_back(state["failing"])
                continue
            version = state["version"]
            if not state.get("tried"):  # from here on, "go back" means from this one, also when its first start has to wait
                change_state(self.root, lambda state: state.update(tried=state["version"] == version))
            try:
                problem = self._problem_with(version, state["sha256"])
            except PcProblem as error:
                problem = self._still_held(version, error)
            if problem is None and not state.get("healthy") and (state.get("attempts") or 0) >= MAX_ATTEMPTS:
                problem = f"It was started {MAX_ATTEMPTS} times and never reported that it works."
            if problem is None:
                try:
                    if not state.get("healthy") and state.get("db_copy") is None:
                        self._copy_before(version)
                        continue
                    if self._plan_restore(version):
                        continue
                    read_patiently(_config_path(self.arguments))  # and so Buddy can read its settings
                    if self.waited:
                        continue  # the files were checked before that
                except PcProblem:
                    raise
                except (OSError, sqlite3.Error, Fault) as error:
                    if is_full(error):
                        raise PcProblem(FULL) from error
                    if state.get("healthy"):
                        raise Fault(f"The database cannot be used: {error}") from error
                    problem = f"The database could not be made ready for it: {error}"
            if problem is not None:
                self.log(f"Version {version}: {problem}")
                self._set_failing(version, problem)
                continue

            def begin(state: State) -> None:
                if state["version"] == version:
                    state["held"] = 0
                    if not state.get("healthy"):
                        state["attempts"] = (state.get("attempts") or 0) + 1
            begun = change_state(self.root, begin)
            if begun["version"] == version and not self.waited:
                return begun
            self._forget_attempt(version)  # another one was selected just now, or the check is too long ago
        raise Fault("No version of Buddy could be made ready.")

    def _still_held(self, version: str, error: PcProblem) -> str:
        """Its files could not be read for a minute. Only when that is so at several starts, the version cannot be used."""
        count = 0

        def change(state: State) -> None:
            nonlocal count
            if state["version"] == version:
                count = state["held"] = (state.get("held") or 0) + 1
        change_state(self.root, change)
        if count < MAX_ATTEMPTS:
            raise error
        return f"Its files could not be read at {count} starts in a row. {error}"

    def _rebuild_state(self) -> State:
        """current.json is missing or damaged. Take the newest version that worked, else the newest that may."""
        found, held = read_records(self.root)
        if held:
            raise self._cannot_choose(held)
        records = [record for record in found if not is_rejected(record)]
        for record in sorted(records, key=lambda item: not item.get("healthy_since")):
            if self._problem_with(record["id"], record["sha256"]) is None:
                self.log(f"current.json was missing or damaged. Selected version {record['id']}.")
                return select(self.root, record["id"])
        raise Fault("No installed version of Buddy was found that works. Install Buddy again.")

    def _others(self, state: State) -> list[dict[str, Any]]:
        """Versions to use instead of the selected one, best first. Never one that failed."""
        found, held = self._candidates(state)
        if held:  # never an older one instead, only because the right one cannot be read just now
            near = [item["version"] for item in (state.get("previous"), state.get("fallback")) if item]
            best = found[0]["version"] if found and not found[0]["taken_back"] else None
            if best not in near or held & set(near[:near.index(best)]):
                raise self._cannot_choose(held)
        return found

    def _candidates(self, state: State) -> tuple[list[dict[str, Any]], set[str]]:
        """The versions that may be used instead of the selected one, best first, and those that cannot be read just now."""
        present, bad = state["version"], state.get("bad") or {}
        known, held = read_records(self.root)
        records = {item["id"]: item for item in known}
        near = {item["version"]: item for item in (state.get("previous"), state.get("fallback")) if item}
        names = [*near, *(name for name in records if name not in near)]
        # A version that the user went back from comes last.
        names.sort(key=lambda name: bool((records.get(name) or {}).get("taken_back")))
        found = []
        for name in names:
            record = records.get(name)
            if record is None or name == present or name in bad or record.get("failed"):
                continue
            try:
                usable = self._problem_with(name, record["sha256"]) is None
            except PcProblem:
                held.add(name)
                continue
            if usable:
                worked = record.get("healthy_since") or near.get(name, {}).get("healthy_since")
                found.append({"version": name, "sha256": record["sha256"], "healthy_since": worked,
                              "taken_back": record.get("taken_back"), "created_at": record.get("created_at") or 0.0})
        return found, held - {present} - bad.keys()

    @staticmethod
    def _cannot_choose(held: set[str]) -> PcProblem:
        return PcProblem(f"Buddy cannot read what it knows about version {', '.join(sorted(held))}. Another program holds it, perhaps "
                         "the virus scanner. Nothing was changed. Try again in a few minutes.")

    def _move_to(self, state: State, target: dict[str, Any]) -> None:
        """Select ``target`` instead of a version that is not wanted any more."""
        gone = state["version"]
        rest = [item for item in (state.get("previous"), state.get("fallback"))
                if item and item["version"] not in (target["version"], gone)]
        _choose(state, target, healthy=target.get("healthy_since") is not None)
        state["failing_output"] = None
        state["previous"], state["fallback"] = (rest + [None, None])[:2]

    def _go_back(self, reason: str) -> None:
        state = read_state(self.root)
        assert state is not None
        failed, output = state["version"], state.get("failing_output") or ""
        others = self._others(state)
        if others:
            change_record(self.root, failed, failed={"reason": reason, "at": time.time(), "output": output})

        def change(state: State) -> None:
            if state["version"] != failed:
                return
            if not others:
                # So that the next start by the user tries again.
                state.update(failing=None, failing_output=None, attempts=0)
                return
            self._move_to(state, others[0])
            state["bad"] = dict([*(state.get("bad") or {}).items(), (failed, {"reason": reason, "at": time.time()})][-50:])
            state["notice"] = self._notice(state, "failed", failed, others[0]["version"], reason, ADVICE, output)

        change_state(self.root, change)
        if not others:
            raise Fault(f"Version {failed} of Buddy does not work, and there is no other version to use. {reason}")
        self.log(f"Went back from version {failed} to {others[0]['version']}. {reason}")

    # When the user goes back

    def go_back(self) -> int:
        """End the running Buddy, select the working version before it, and start that one with its page."""
        make_folder(self.versions)
        with file_lock(self.versions / "go-back.lock") as free:
            if not free:
                return 0  # a second click while the first one is still at work
            about_account = self._refuse_other_account("go-back")
            nothing = "There is no earlier version of Buddy that worked, so there is nothing to go back to."
            target = self._before(read_state(self.root) or self._rebuild_state())
            if target is None:
                raise NothingBefore(nothing)
            if about_account:
                self.log(about_account)
            self._no_more_waiting()  # else its window would stay open behind the question
            if not _ask(f"{about_account + chr(10) * 2 if about_account else ''}"
                        f"Go back to the Buddy from before (version {target['version']})?\n\nBuddy closes and starts again. "
                        "Tasks that are running continue afterwards. You can return to the present version on the Updates "
                        "page."):
                return 0
            with self._quiet_root():
                state = read_state(self.root) or self._rebuild_state()
                target = self._before(state)  # again, now that nothing else can change it
                if target is None:
                    raise NothingBefore(nothing)
                left = {state["version"], self._present(state)}
                for version in left:
                    change_record(self.root, version, taken_back=time.time())

                def change(state: State) -> None:
                    if state["version"] in left:
                        self._move_to(state, target)
                        state["previous"], state["fallback"] = [
                            item if item and item["version"] not in left else None
                            for item in (state["previous"], state["fallback"])]
                change_state(self.root, change)
                self.log(f"The user went back from version {' and '.join(sorted(left))} to {target['version']}.")
        self.wish = False
        self.arguments = ["start" if item == "go-back" else item for item in self.arguments]
        return self.run()

    @staticmethod
    def _present(state: State) -> str:
        """The version that the user wants to leave: the running one, while an approved update still waits for its turn."""
        return state["previous"]["version"] if is_waiting(state) and not state.get("tried") else state["version"]

    def _before(self, state: State) -> dict[str, Any] | None:
        """The newest version older than the present one that has worked and was not given up."""
        present = self._present(state)
        limit = (read_record(self.root, present) or {}).get("created_at") or float("inf")
        usable, held = self._candidates(state)
        found = [item for item in usable if not item["taken_back"] and item["healthy_since"] is not None
                 and item["created_at"] < limit and item["version"] != present]
        best = max(found, key=lambda item: item["created_at"], default=None)
        if held - {present} and (best is None or best["version"] != (state.get("previous") or {}).get("version")):
            raise self._cannot_choose(held - {present})
        return best

    @contextlib.contextmanager
    def _quiet_root(self) -> Iterator[None]:
        """Ask a running launcher to end, and hold its lock."""
        lock = self.versions / "launcher.lock"
        try:
            end = time.monotonic() + self.stop_seconds + 40.0
            while is_locked(lock) and time.monotonic() < end:
                # Again and again, because a launcher that is just starting writes its name a moment later.
                wanted = json.dumps({"launcher": self._read_note().get("id")})
                with contextlib.suppress(OSError):  # Not waited for: it is written again in the next round.
                    self.stop_request.write_text(wanted, encoding="utf-8")
                time.sleep(0.5)
            with file_lock(lock, 2.0) as free:
                if not free:
                    raise Fault("Buddy could not be closed. Close it, then try again.")
                if is_locked(self.data / "buddy.lock"):
                    raise Fault("Buddy runs without its launcher. Close it, then try again.")
                yield
        finally:
            clean_up(lambda: remove_file(self.stop_request))  # it names one launcher only, so nobody else minds it

    # The database

    def _copy_before(self, version: str) -> None:
        name = "none"
        if exists(self.database):
            schema = database_schema(self.database)
            name = f"{time.strftime('%Y%m%d-%H%M%S')}-before-{version}-schema{schema}.db"
            copy_database(self.database, self.copies / name, self._look)

        def change(state: State) -> None:
            if state["version"] == version:
                state["db_copy"] = name
        change_state(self.root, change)
        self._prune_copies(name)

    def _saved_copies(self) -> list[Path]:
        return sorted(names_in(self.copies, "*-before-*.db"), key=lambda path: path.name, reverse=True)

    def _plan_restore(self, version: str) -> bool:
        """When the database is newer than the version understands, write down how to go back to a copy."""
        need = needed_schema(folder_of(self.root, version))
        if need is None or not exists(self.database):
            return False
        have = database_schema(self.database)
        if have <= need:
            return False
        copy = next((path for path in self._saved_copies() if 0 <= _copy_schema(path) <= need), None)
        if copy is None:
            raise Fault(f"it has schema {have}, this version knows only {need}, and there is no older copy")
        now, then = _last_event(self.database), _last_event(copy)
        plan = {"copy": copy.name, "need": need, "work_lost": now is None or now != then,
                "kept": f"kept-{time.strftime('%Y%m%d-%H%M%S')}-schema{have}.db"}
        change_state(self.root, lambda state: state.update(restoring=plan))
        return True

    def _restore(self, plan: dict[str, Any]) -> None:
        """Carry out ``plan``. Every step can be done again after a power cut."""
        kept = self.copies / plan["kept"]
        copy, fresh = self.copies / plan["copy"], self.data / ".buddy-restored.db"

        def refill() -> None:
            fresh.unlink(missing_ok=True)
            shutil.copyfile(copy, fresh)
            _to_the_disk(fresh)

        def put_away_the_log() -> None:
            with contextlib.closing(_connect(self.database)) as con:
                # Without this, the old log would be applied to the restored file.
                if con.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
                    raise PermissionError(errno.EACCES, "The database is in use by another program", str(self.database))

        if exists(self.database) and database_schema(self.database) > plan["need"]:
            if not exists(copy):
                change_state(self.root, lambda state: state.update(restoring=None))
                raise Fault(f"The database copy {plan['copy']} is gone.")
            copy_database(self.database, kept, self._look)
            patiently(copy, refill)
            patiently(self.database, put_away_the_log)
            move(fresh, self.database)

        def change(state: State) -> None:
            state["restoring"] = None
            state["restored"] = {"kept": str(kept), "work_lost": plan["work_lost"]}
            if state.get("notice") is None:
                state["notice"] = self._notice(
                    state, "database", None, state["version"],
                    "This version uses an older database, so the copy from before the change was restored.",
                    "Check what is open before you let Buddy go on.", "")
            state["notice"]["kept_work"] = str(kept)
        change_state(self.root, change)
        self.log(f"Restored the database copy {plan['copy']}. The newer database is kept in {kept}.")
        self._prune_copies(plan["copy"])

    def _prune_copies(self, needed: str) -> None:
        """Keep the newest copies, the one just used, and the newest of each recent schema."""
        clean_up(lambda: self._prune(needed))

    def _prune(self, needed: str) -> None:
        saved = self._saved_copies()
        keep = {path.name for path in saved[:KEEP_COPIES]} | {needed}
        newest: dict[int, str] = {}
        for path in saved:
            newest.setdefault(_copy_schema(path), path.name)
        keep |= {newest[schema] for schema in sorted(newest, reverse=True)[:KEEP_COPIES]}
        kept = sorted(names_in(self.copies, "kept-*.db"), key=lambda path: path.name, reverse=True)
        for path in [*(path for path in saved if path.name not in keep), *kept[KEEP_COPIES:]]:
            with contextlib.suppress(PcProblem):
                remove_file(path)
                self.log(f"Removed the old database copy {path.name}.")

    # Everything else

    def _sweep(self) -> None:
        """Remove what an interrupted run left behind. Only names that this program makes."""
        clean_up(lambda: remove_file(self.stop_request))
        for path in self.versions.glob(".*"):  # Not waited for: what is missed now goes at the next start.
            if re.fullmatch(r"\.(new|status)-[0-9a-f]+(\.stop)?", path.name):
                clean_up(lambda: remove_file(path))
            elif re.fullmatch(r"\.building-[0-9a-f]+|\.no-cache", path.name):
                clean_up(lambda: remove_folder(path))

    def _shorten_old_output(self) -> None:
        """Launchers before 0.4.0 kept what a version wrote as it was, in current.json and in the records of the versions."""
        def shorter(text: Any, version: Any) -> str:
            known = isinstance(version, str) and NAME.fullmatch(version)
            return recognise(text, self.versions / version if known else self.versions) if isinstance(text, str) and text.strip() else ""

        def change(state: State) -> None:
            state["short_output"] = not held
            if state.get("failing_output"):
                state["failing_output"] = shorter(state["failing_output"], state["version"])
            notice = state.get("notice")
            if isinstance(notice, dict) and notice.get("last_output"):
                notice["last_output"] = shorter(notice["last_output"], notice.get("failed_version") or notice.get("running_version"))
        # One that is held gets its turn at the next start. Nothing here is worth a Buddy that does not start.
        with patience(0.0), contextlib.suppress(Exception):
            if (read_state(self.root) or {"short_output": True}).get("short_output"):
                return
            records, held = read_records(self.root)
            for record in records:
                failed = record.get("failed")
                if isinstance(failed, dict) and failed.get("output"):
                    try:
                        change_record(self.root, record["id"], failed={**failed, "output": shorter(failed["output"], record["id"])})
                    except PcProblem:
                        held.add(record["id"])
            change_state(self.root, change)

    def _usable(self) -> str:
        """A version for a short command. One that is still on trial is not used, because it could change data."""
        state = read_state(self.root)
        if state is None:
            raise Fault("current.json is missing or damaged. Start Buddy once to repair it.")
        entries = [state, state.get("previous")] if state.get("healthy") else [state.get("previous"), state]
        for entry in entries:
            if entry and self._problem_with(entry["version"], entry["sha256"]) is None:
                return entry["version"]
        raise Fault("The selected version of Buddy is missing or was changed. Start Buddy once to repair this.")

    def _only_open(self) -> int:
        """Buddy runs already. ``start`` then only opens its page."""
        if "start" not in self.arguments:
            self.log("Buddy already runs.")
            return 0
        code = self._spawn(self._usable(), self.arguments, BUDDY_ONLY_OPEN="1").wait()
        return 0 if code in (0, ELSEWHERE) else 1

    def pass_on(self) -> int:
        child = self._spawn(self._usable(), self.arguments)
        while True:
            try:
                return child.wait()
            except KeyboardInterrupt:
                continue

    def roll_back(self) -> int:
        state = read_state(self.root)
        previous = state.get("previous") if state else None
        if previous is None:
            raise Fault("There is no previous version to go back to.")
        select(self.root, previous["version"])
        self.log(f"Version {previous['version']} is selected. It is used from the next start of Buddy.")
        return 0


class _Listener:
    """Reads a version's error output to its end, so that the version never has to wait. Nothing of it is passed on."""

    KEPT = 200_000

    def __init__(self, stream: Any) -> None:
        self._stream = stream
        self._kept = b""
        self._thread = threading.Thread(target=self._read, name="errors", daemon=True)
        self._thread.start()

    def _read(self) -> None:
        with contextlib.suppress(OSError, ValueError):
            while data := self._stream.read1(65536):
                self._kept = (self._kept + data)[-self.KEPT:]

    def end(self) -> str:
        self._thread.join(1.0)  # not longer: a program that Buddy started may still hold the other end
        if not self._thread.is_alive():
            self._stream.close()
        return self._kept.decode("utf-8", "replace")


# --- What a version wrote ----------------------------------------------------
#
# A version can write anything, also a key. So its words are never written to a file, shown or passed on. Only this is kept: places in
# a Python traceback, if that file, line and function really exist, the class of the exception, if that class really exists, and
# sentences from here. Each is put together anew.

_LEFT_OUT = "More text was left out, because it may contain a key."
_TRACEBACK = "Traceback (most recent call last):"
_FRAME = re.compile(r'  File "([^"\0-\x1f]{1,400})", line (\d{1,6})(?:, in ([A-Za-z_]\w*|<(?:module|lambda|listcomp|genexpr)>))?')
_CLASS = re.compile(r"((?:[A-Za-z_]\w{0,80}\.){0,8}[A-Za-z_]\w{0,80})(?:: .*)?", re.ASCII)
_NUMBER = re.compile(r"Windows error \d{1,5}\.")
_SENTENCES = {
    r"Buddy already runs": "Another Buddy already runs.",
    r"is not valid TOML|is not saved as UTF-8": "The settings file could not be read, because it is not written correctly.",
    r"\bkey\b.* (?:cannot be|is not plain text)": "The API key could not be read.",
    r"must be |must not |cannot be |are required|nknown setting|is not a setting": "One of the settings is not correct.",
}
_OTHER_KIND = "An error of another kind."
# Nothing is loaded in order to know an error: what cannot be loaded just now may be the very reason why the version failed.
_ERRORS = frozenset({
    *(name for name, item in vars(builtins).items() if isinstance(item, type) and issubclass(item, BaseException)),
    *(f"sqlite3.{name}" for name in ("Error", "DatabaseError", "DataError", "IntegrityError", "InterfaceError", "InternalError",
                                     "NotSupportedError", "OperationalError", "ProgrammingError")),
    "ssl.SSLError", "ssl.SSLCertVerificationError", "socket.gaierror", "socket.herror", "struct.error", "zlib.error", "binascii.Error",
    "json.decoder.JSONDecodeError", "tomllib.TOMLDecodeError", "zipfile.BadZipFile", "_queue.Empty", "queue.Full",
    "subprocess.CalledProcessError", "subprocess.TimeoutExpired", "urllib.error.URLError", "urllib.error.HTTPError",
    "http.client.HTTPException", "http.client.RemoteDisconnected", "concurrent.futures._base.CancelledError", "ctypes.ArgumentError",
    "configparser.Error", "shutil.Error"})


def recognise(text: str, version: Path) -> str:
    """What may be kept of ``text``, which the version in this folder wrote. Its own result comes out unchanged."""
    try:
        kept = "\n".join(_recognised(text, version))
    except Exception:  # noqa: BLE001 - whatever is wrong with the text or this PC, Buddy must still start or go back
        kept = ""
    return f"{kept}\n{_LEFT_OUT}" if kept else _LEFT_OUT


def _recognised(text: str, version: Path) -> list[str]:
    found: list[tuple[str, Callable[[], str]]] = []  # a key for what must be looked up on the disk, and how
    inside = False
    for line in text.splitlines()[-2000:]:  # and no endless line, so that this never takes long
        if len(line) > 1000 or line == _LEFT_OUT:
            inside = False
        elif line == _TRACEBACK:
            inside = True
            found.append(("", lambda: _TRACEBACK))
        elif frame := _FRAME.fullmatch(line):
            found.append((line, lambda frame=frame: _place(version, *frame.groups())))
        elif line == _OTHER_KIND:
            inside = False
            found.append(("", lambda: _OTHER_KIND))
        elif line in _SENTENCES.values() or _NUMBER.fullmatch(line):
            found.append(("", lambda line=line: line))
        elif inside and line and not line[0].isspace():
            inside = False
            match = _CLASS.fullmatch(line)
            name = match.group(1) if match else ""
            found.append((name, lambda name=name: name if name and _is_exception(version, name) else _OTHER_KIND))
        elif line.startswith("Buddy: "):
            for sentence in [sentence for pattern, sentence in _SENTENCES.items() if re.search(pattern, line)][:1]:
                found.append(("", lambda sentence=sentence: sentence))
            for number in re.findall(r"\[WinError (\d{1,5})\]", line)[:1]:
                found.append(("", lambda number=number: f"Windows error {number}."))
    kept: list[str] = []
    looked: dict[str, str] = {}
    for key, look in reversed(found):  # from the end, because that is where the reason stands
        if key and key not in looked:
            looked[key] = look() if len(looked) < 200 else ""
        if line := looked[key] if key else look():
            kept.append(line)
        if len(kept) == 60:
            break
    return kept[::-1]


def _source(version: Path, name: str) -> tuple[str, str] | None:
    """The name to show for a source file of this version or of its Python, and its text. None for every other name."""
    python = Path(sys.executable).parent
    for label, base in (("", version), ("python/", python)):
        base_name = os.path.realpath(base)
        own = name[len(label):] if label and name.startswith(label) else name
        for start in {str(base), base_name}:
            # Compared before anything is opened, so that no name leads to another PC.
            path = os.path.normpath(os.path.join(start, own))
            if not os.path.normcase(path).startswith(os.path.normcase(start) + os.sep) or not path.endswith(".py") or not os.path.isfile(path):
                continue
            path = os.path.realpath(path)  # the name as it is on the disk
            if not path.startswith(base_name + os.sep):
                continue
            with contextlib.suppress(PcProblem, OSError, ValueError), patience(0.0):
                data = read_patiently(Path(path))
                if data is not None:
                    return label + path[len(base_name) + 1:].replace(os.sep, "/"), data.decode("utf-8", "replace")
    return None


def _place(version: Path, name: str, line: str, function: str | None) -> str:
    found = _source(version, name)
    if found is None or not 1 <= int(line) <= found[1].count("\n") + 1:
        return ""
    known = function and (function[0] == "<" or re.search(rf"\bdef[ \t]+{function}\b", found[1]))
    return f'  File "{found[0]}", line {int(line)}' + (f", in {function}" if known else "")


def _is_exception(version: Path, name: str) -> bool:
    """A known error, or a class that stands in the source of the version or of its Python. That is only read, never run."""
    module, _, own = name.rpartition(".")
    if name in _ERRORS or not module:
        return name in _ERRORS
    for base in ("", "python/", "python/lib/"):
        for end in (".py", "/__init__.py"):
            found = _source(version, base + module.replace(".", "/") + end)
            if found and re.search(rf"^class[ \t]+{own}\b", found[1], re.M):
                return True
    return False


class _Hint:
    """A small window that says why nothing happens yet. It holds nothing up, and goes away by itself."""

    def __init__(self, text: str, visible: bool) -> None:
        self._id = 0
        self._thread = threading.Thread(target=self._show, args=(text,), daemon=True)
        if visible:
            self._thread.start()

    def _show(self, text: str) -> None:
        self._id = _kernel32.GetCurrentThreadId()
        _box(text, 0x40)

    def close(self) -> None:
        user32 = ctypes.WinDLL("user32")
        user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        found = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)(
            lambda window, _: bool(user32.PostMessageW(window, 0x10, 0, 0)) or True)
        for _ in range(20):  # it may be just about to appear
            if not self._thread.is_alive():
                return
            if self._id:
                user32.EnumThreadWindows(self._id, found, 0)
            self._thread.join(0.1)


def _run_version(folder: str, arguments: list[str]) -> None:
    """In the child: become the version. An embeddable Python ignores PYTHONPATH and the current folder."""
    own = os.path.dirname(os.path.abspath(__file__))
    sys.path[:] = [folder, *(item for item in sys.path if item and os.path.abspath(item) != own)]
    sys.argv = ["buddy", *arguments]
    runpy.run_module("buddy", run_name="__main__", alter_sys=True)


def _option(arguments: list[str], name: str, default: str | None = None) -> str:
    if name in arguments and arguments.index(name) + 1 < len(arguments):
        return arguments[arguments.index(name) + 1]
    if default is None:
        raise Fault(f"{name} is missing.")
    return default


def _command(arguments: list[str]) -> str:
    """The first word that is neither an option nor the value of --config."""
    rest = iter(arguments)
    for item in rest:
        if item == "--config":
            next(rest, None)
        elif not item.startswith("-"):
            return item
    return ""


def _box(text: str, style: int) -> int:
    if os.environ.get("BUDDY_NO_WINDOW"):
        return 0
    return ctypes.WinDLL("user32").MessageBoxW(None, text, "Buddy", style)


def _ask(question: str) -> bool:
    """Yes or no in a box. Without windows the command itself was the answer."""
    return _box(question, 0x4 | 0x20 | 0x10000) in (0, 6)


def _show(text: str, command: str) -> None:
    """Without a console, a failed click would otherwise look as if nothing happened."""
    if sys.stderr is None and command in ("start", "go-back"):
        _box(text, 0x10)


def main(arguments: list[str], root: Path | None = None) -> int:
    if arguments[:1] == ["--run-version"]:
        _run_version(arguments[1], arguments[2:])
        return 0
    root = root or Path(os.path.abspath(__file__)).parents[1]
    command = _command(arguments)
    if command == "install":
        try:
            with patience(HELD_SECONDS):
                answer = install(Path(_option(arguments, "--root", str(root))), Path(_option(arguments, "--staged")),
                                 _option(arguments, "--version"))
        except (Fault, OSError) as error:
            answer = {"ok": False, "error": str(error)}
        print(json.dumps(answer), flush=True)
        return 0 if answer["ok"] else 1
    try:
        launcher = Launcher(root, arguments)
    except PcProblem as error:  # the settings were held all the time
        if sys.stderr is not None:
            print(f"Buddy launcher: {error}", file=sys.stderr, flush=True)
        _show(str(error), command)
        return 1
    try:
        with patience(HELD_SECONDS, launcher._waits):
            if command in ("start", "run"):
                return launcher.run()
            if command == "go-back":
                return launcher.go_back()
            return launcher.roll_back() if command == "rollback" else launcher.pass_on()
    except (Fault, OSError, sqlite3.Error) as error:
        text = FULL if is_full(error) else str(error)
        launcher.log(text)
        _show(text, command)
        return 3 if isinstance(error, NothingBefore) else 1
    finally:
        launcher._no_more_waiting()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
