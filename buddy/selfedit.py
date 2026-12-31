"""Buddy's own versions: copies to edit, test runs, proposals, and what is selected for the next start.

The running code is never edited. The agent edits a copy in its workspace. Buddy takes a snapshot of that copy
into its data folder, out of the agent's reach, and names it by its hash. That snapshot, and nothing else, is
tested, shown to the user and installed.

Without the launcher (a plain source folder) everything works except activating: an approved version is stored.
"""

from __future__ import annotations

import ast
import contextlib
import difflib
import hashlib
import importlib.util
import io
import json
import math
import os
import re
import secrets
import shutil
import site
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import tokenize
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import config as settings
from . import paths
from .record import Record
from .types import ApprovalStatus

if TYPE_CHECKING:
    from .audit import AuditLog
    from .config import Config
    from .processes import ProcessManager
    from .store import Store

PARTS = ("buddy", "tests", "docs")
TEXT_TYPES = {".py", ".html", ".css", ".js", ".json", ".svg", ".webmanifest", ".md", ".txt", ".toml"}
BINARY_TYPES = {".png", ".ico"}
MAX_FILES = 1000
MAX_FILE_BYTES = 2_000_000
MAX_BINARY_BYTES = 64_000  # small enough to show every byte on the approval card
MAX_TOTAL_BYTES = 20_000_000
KEEP_VERSIONS = 10
KEEP_SNAPSHOTS = 20
# Test files run in pieces of this many tests, several at once. The pieces of the browser tests are larger, because each starts a browser.
PIECE, BROWSER_PIECE = 10, 14
MOST_AT_ONCE, MOST_BROWSERS = 10, 6
SECOND_TRIES = 5  # so many failed tests run once more, alone: on a busy PC a test can fail only because of the others beside it
OUTCOME_CHARS = 20_000

# The browser tests: tests/test_browser.py and every other test file whose name begins like that. They are slow, and they need
# a browser.
_BROWSER_TESTS = re.compile(r"tests\.test_browser")
BROWSER_LEFT_OUT = "The browser tests were not run, because this change does not touch browser control."
BROWSER_WILL_BE_LEFT_OUT = "The browser tests will not be run, because this change does not touch browser control."
_COULD_AFFECT = "This change could affect how Buddy controls the browser. "
BROWSER_UNCHECKED = {
    "unavailable": f"{_COULD_AFFECT}This PC cannot check that, because no browser for the tests was found.",
    "skipped": f"{_COULD_AFFECT}That was not checked, because the browser tests skip themselves on this PC, although it has a "
               "browser.",
}
TIME_LOST = ("The time was up, because Buddy first had to measure the running version. That measurement is kept, so the next "
             "self_test is quicker.")
GOOGLE_CHROME = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")

_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,120}")
_HASH = re.compile(r"[0-9a-f]{64}")

# Code that decides what may happen, or that keeps the record of it.
_SAFETY = re.compile(
    r"buddy/(policy|loop|store|runner|app|types|context|paths|processes|audit|config|llm|skills|selfedit|record|screen"
    r"|groups|triggers|search|learning|connectors|connector_protocol|documents|document_readers|document_writers|tray"
    r"|__init__|__main__)\.py|buddy/tools/.*|buddy/web/.*\.py"
    r"|buddy/web/static/.*")  # whatever its type: a style sheet can hide a warning on a card

# The only places that cannot affect the browser tests: they neither run nor read any of these. Test files are
# judged by ``browser_files``. Everything else, new files included, counts as able to affect them.
_NO_BROWSER = re.compile(r"(buddy/web/static|docs)/.*(?<!\.[pP][yY])")
_TEST_FILE = re.compile(r"tests/(test_[a-z0-9_]+)\.py")

ANY_CHANGE = "Any change to Buddy's code can change its safety rules. The tests cannot rule that out."
RESULT_NOTE = ("This result comes from the changed code itself, so it can show mistakes but cannot prove that the change is "
               "safe.")
TEST_RISK = ("The test run already executes the changed code, before you approve the change itself. Harmful code could read "
             "the saved API key, change Buddy or keep running afterwards. Allow this only if the changes below look right.")
# What the one dependency brings along.
_BUNDLED = {"playwright", "greenlet", "pyee", "typing_extensions"}


class SelfEditError(Exception):
    """The request cannot be carried out. The message is safe to show."""


@dataclass(frozen=True)
class TestOutcome:
    ok: bool
    passed: int
    failed: int
    skipped: int
    seconds: float
    complete: bool  # False when the run was cut off or a test module crashed
    text: str  # what went wrong, and the end of the output
    id: str = ""
    # The running version's own tests, run against the new code. None when the tests are the same files.
    old_passed: int | None = None
    old_failed: int | None = None
    old_failures: list[str] = field(default_factory=list)
    old_complete: bool = True
    not_run: list[str] = field(default_factory=list)  # tests in the new source that never reported
    lost: list[str] = field(default_factory=list)  # tests of the running version that ran, and now do not
    unknown: int = 0  # reported tests that the source does not hold
    # Compared with the running version's code and tests on this PC.
    good: bool = False  # the verdict: nothing failed, and nothing that passed before is missing
    state: str = "bad"  # "good" | "attention" (nothing failed, but something does not fit) | "bad"
    worse: list[str] = field(default_factory=list)  # "failed: ", "skipped: " or "missing: " and the test's name
    skipped_files: list[str] = field(default_factory=list)
    baseline: bool = False  # whether the running version could be measured
    baseline_note: str = ""  # why not, or what to know about the measurement
    failing_before: list[str] = field(default_factory=list)  # fail already in the running version on this PC
    # The browser tests: "run" | "left_out" (the change cannot matter to them) | "unavailable" (no browser for them on this
    # PC) | "skipped" (there is one, but the running version's own browser tests skip themselves) | "" (there are none)
    browser: str = ""
    time_lost: bool = False  # the time was up because the running version was measured first, which is needed only once
    part_seconds: dict[str, float] = field(default_factory=dict)  # one complete run of "others" and of "browser"

    @property
    def ran(self) -> int:
        return self.passed + self.failed + self.skipped


@dataclass(frozen=True)
class VersionInfo:
    id: str
    parent_id: str | None
    reason: str
    sha256: str
    task_id: str | None
    created_at: float
    approved_at: float | None
    source: str  # "self_edit" | "package"
    state: str  # "running" | "waiting" | "available" | "failed"
    tests: TestOutcome | None
    safety_files: list[str]
    problem: str | None = None  # why it failed
    can_retry: bool = False  # it failed, and its files are still there
    last_output: str = ""  # the end of its error output when it failed
    opened: bool | None = None  # whether its page has ever run in a browser; None when nobody took note
    return_effect: str = ""  # what selecting it would do to tasks and settings


@dataclass(frozen=True)
class RollbackNotice:
    failed_version: str | None  # None when only the database had to go back
    running_version: str
    reason: str
    at: float
    kept_work: str | None  # the newer database, when an older copy was restored
    advice: str = ""
    last_output: str = ""
    kind: str = "failed"  # "failed" | "database" (only that had to go back) | "stopped" (it ended too often)


@dataclass(frozen=True)
class Proposal:
    reason: str
    sha256: str
    diff: str
    tests: TestOutcome
    safety_files: list[str]
    removed_or_changed_tests: list[str]
    warnings: list[str]
    base_id: str | None
    base_sha256: str
    replaces: str | None  # another version that waits and would not be used any more
    new_files: list[str] = field(default_factory=list)
    result_note: str = ""
    problems: list[str] = field(default_factory=list)  # what is wrong. ``warnings`` is this and ``touches``
    touches: list[str] = field(default_factory=list)  # what the change reaches
    notes: list[str] = field(default_factory=list)  # those of ``touches`` that are no warning


@dataclass(frozen=True)
class TestPreview:
    """What a self_test call is about to run."""

    sha256: str
    diff: str
    safety_files: list[str]
    removed_or_changed_tests: list[str]
    new_files: list[str]
    problems: list[str]
    touches: list[str]
    base_id: str | None
    base_sha256: str
    risk: str
    notes: list[str] = field(default_factory=list)  # those of ``touches`` that are no warning


# --- Snapshots ---------------------------------------------------------------


def hash_files(files: Mapping[str, bytes]) -> str:
    """The same hash as ``hash_version`` in the launcher."""
    digest = hashlib.sha256()
    for name in sorted(files):
        digest.update(f"{hashlib.sha256(files[name]).hexdigest()}  {name}\n".encode())
    return digest.hexdigest()


def read_tree(folder: Path, guard: paths.PathGuard | None = None) -> dict[str, bytes]:
    """Every file of a copy of Buddy's source. Refuses anything that a version cannot contain.

    With ``guard``, the folder belongs to the agent, and each file is opened under the rules for file tools.
    """
    files: dict[str, bytes] = {}
    total = 0

    def walk(current: Path, prefix: str) -> None:
        nonlocal total
        with os.scandir(current) as entries:
            found = sorted(entries, key=lambda entry: entry.name)
        for entry in found:
            name = prefix + entry.name
            info = entry.stat(follow_symlinks=False)
            if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise SelfEditError(f"{name} is a link. A version can only contain real files.")
            is_folder = entry.is_dir(follow_symlinks=False)
            if is_folder and entry.name == "__pycache__":
                continue
            if not prefix and (not is_folder or entry.name not in PARTS):
                raise SelfEditError(f"{name} is outside {', '.join(PARTS)}. Only these folders belong to a version. "
                                    "Move or delete it.")
            try:
                paths.normalize(entry.name, "C:\\")
            except paths.PathError as error:
                raise SelfEditError(str(error)) from None
            if not _NAME.fullmatch(entry.name) or entry.name.endswith("."):
                raise SelfEditError(f"{name}: names may only use letters, digits, dots, dashes and underscores.")
            if is_folder:
                walk(current / entry.name, name + "/")
                continue
            suffix = Path(entry.name).suffix.lower()
            if suffix not in TEXT_TYPES | BINARY_TYPES:
                raise SelfEditError(f"{name}: this type of file cannot be part of a version. Allowed: "
                                    f"{', '.join(sorted(TEXT_TYPES | BINARY_TYPES))}.")
            limit = MAX_FILE_BYTES if suffix in TEXT_TYPES else MAX_BINARY_BYTES
            files[name] = _read_file(current / entry.name, limit, name, guard)
            if suffix == ".py":
                _check_encoding(name, files[name])
            total += len(files[name])
            if len(files) > MAX_FILES or total > MAX_TOTAL_BYTES:
                raise SelfEditError(f"The source is too large: at most {MAX_FILES} files and {MAX_TOTAL_BYTES:,} bytes.")

    if paths.is_link(folder) or not folder.is_dir():
        raise SelfEditError(f"{folder} is not a folder with Buddy's source.")
    walk(folder, "")
    _check_twins(files)
    for needed in ("buddy/__init__.py", "buddy/__main__.py", "buddy/store.py"):
        if needed not in files:
            raise SelfEditError(f"{needed} is missing, so this is not a complete copy of Buddy.")
    return files


def _check_encoding(name: str, data: bytes) -> None:
    """The diff shows UTF-8. Python would run something else if the file named another encoding."""
    try:
        encoding = tokenize.detect_encoding(io.BytesIO(data).readline)[0]
        data.decode("utf-8")
    except (SyntaxError, UnicodeDecodeError):
        encoding = "unknown"
    if encoding not in ("utf-8", "utf-8-sig"):
        raise SelfEditError(f"{name}: Python files must be UTF-8 and may not declare another encoding.")


def _places(files: Iterable[str]) -> tuple[dict[str, str], set[str]]:
    """Python modules by their path without the ending, in small letters, and all folders."""
    modules = {name[:-3].lower(): name for name in files if name.endswith(".py")}
    folders = {str(parent).replace("\\", "/").lower() for name in files for parent in Path(name).parents}
    return modules, folders


def _check_twins(files: Mapping[str, bytes]) -> None:
    modules, folders = _places(files)
    for place, name in modules.items():
        if place in folders:
            raise SelfEditError(f"{name} and a folder of the same name stand side by side. Python would use only one of "
                                "them. Rename one.")


def check_new_names(old: Mapping[str, bytes], new: Mapping[str, bytes]) -> None:
    """Refuse a new module or folder with a name that Python or Playwright already uses for something else."""
    taken = {name.lower() for name in sys.stdlib_module_names | _BUNDLED} - {"__main__"}
    before, after = _places(old), _places(new)
    for place in sorted((after[0].keys() - before[0].keys()) | (after[1] - before[1])):
        if place.rsplit("/", 1)[-1] in taken:
            raise SelfEditError(f"{place}: this name belongs to Python or Playwright, and could take its place. Choose "
                                "another name.")


def _read_file(path: Path, limit: int, name: str, guard: paths.PathGuard | None) -> bytes:
    try:
        if guard is not None:
            data = guard.read(path, limit)
        else:
            with open(path, "rb") as file:
                data = file.read(limit + 1)
    except (paths.PathError, OSError) as error:
        raise SelfEditError(f"{name} cannot be read: {error}") from None
    if data is None or len(data) > limit:
        raise SelfEditError(f"{name} is missing or larger than {limit:,} bytes.")
    return data


def write_tree(folder: Path, files: Mapping[str, bytes]) -> None:
    for name, data in files.items():
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "xb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())


def remove_folder(folder: Path) -> None:
    for _ in range(40):  # a virus scanner may hold a new file for a moment
        shutil.rmtree(folder, ignore_errors=True)
        if not folder.exists():
            return
        time.sleep(0.05)


# --- What changed ------------------------------------------------------------


def _as_text(name: str, data: bytes) -> str | None:
    if Path(name).suffix.lower() in BINARY_TYPES or b"\0" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _shown_lines(text: str) -> list[str]:
    """Lines with hidden characters made visible, a carriage return included."""
    from .tools import visible

    return ["[U+000D]".join(visible(part) for part in line.split("\r")) for line in text.split("\n")]


def _side(name: str | None, data: bytes | None) -> str:
    return "nothing" if name is None or data is None else (
        f"{name} ({len(data):,} bytes, sha256 {hashlib.sha256(data).hexdigest()})")


def _file_diff(old_name: str | None, old: bytes | None, new_name: str | None, new: bytes | None) -> str:
    """One file, whole and never shortened. After the header each line starts with '+', '-', ' ' or '@'."""
    head = f"--- {_side(old_name, old)}\n+++ {_side(new_name, new)}\n"
    before = None if old is None else _as_text(old_name or "", old)
    after = None if new is None else _as_text(new_name or "", new)
    if (old is not None and before is None) or (new is not None and after is None):
        body = ["@@ binary, every byte @@\n"]
        for sign, data in (("-", old), ("+", new)):
            if data is not None:
                body += [f"{sign}{start:08x}  {data[start:start + 32].hex(' ')}\n" for start in range(0, len(data), 32)]
        return head + "".join(body)

    first, second = before or "", after or ""
    if first.count("\n") == first.count("\r\n") and second.count("\n") == second.count("\r\n"):
        first, second = first.replace("\r\n", "\n"), second.replace("\r\n", "\n")  # the same line ends on both sides
    left = [] if old is None else _shown_lines(first)
    right = [] if new is None else _shown_lines(second)
    if len(left) * len(right) <= 25_000_000:
        body = [line + "\n" for line in list(difflib.unified_diff(left, right, n=3, lineterm=""))[2:]]
    else:  # finding the smallest difference would take minutes
        body = [f"@@ -1,{len(left)} +1,{len(right)} @@\n", *(f"-{line}\n" for line in left),
                *(f"+{line}\n" for line in right)]
    return head + "".join(body)


def full_diff(old: Mapping[str, bytes], new: Mapping[str, bytes]) -> str:
    """Everything that differs between two versions."""
    gone = {name: data for name, data in old.items() if name not in new}
    added = {name: data for name, data in new.items() if name not in old}
    parts = []
    for name in sorted(old.keys() & new.keys()):
        if old[name] != new[name]:
            parts.append(f"== Changed: {name}\n" + _file_diff(name, old[name], name, new[name]))
    for name in sorted(gone):
        moved = next((other for other in sorted(added) if added[other] == gone[name]), None)
        if moved is not None:
            parts.append(f"== Renamed without a change: {name} -> {moved}\n--- {_side(name, gone[name])}\n"
                         f"+++ {_side(moved, added.pop(moved))}\n")
        else:
            parts.append(f"== Deleted: {name}\n" + _file_diff(name, gone[name], None, None))
    for name in sorted(added):
        parts.append(f"== New: {name}\n" + _file_diff(None, None, name, added[name]))
    return "\n".join(parts)


def changed_names(old: Mapping[str, bytes], new: Mapping[str, bytes]) -> list[str]:
    return sorted(name for name in old.keys() | new.keys() if old.get(name) != new.get(name))


def safety_files(names: Iterable[str]) -> list[str]:
    return [name for name in names if _SAFETY.fullmatch(name)]


def find_test_browser() -> Path | None:
    """The program that the browser tests start on this PC. None when they cannot run.

    ``find_test_browser`` in tests/test_browser.py makes the same choice. Buddy never asks that one, because it can
    belong to a change that is being tested.
    """
    if importlib.util.find_spec("playwright") is None:
        return None
    return next((path for path in (GOOGLE_CHROME, settings.BUNDLED_BROWSER) if path.is_file()), None)


def is_browser_test(name: str) -> bool:
    """Whether a test, or a whole test module, is one of the browser tests."""
    return _BROWSER_TESTS.match(name) is not None


def browser_files(base: Mapping[str, bytes], files: Mapping[str, bytes]) -> dict[str, bytes]:
    """Those of ``files`` that can affect the browser tests. When in doubt, a file counts.

    ``base`` is the running version. A test file counts if the browser tests of the running version, or anything
    that they use from the tests folder, so much as name it. A change that adds such a use is itself a change of
    a file that counts.
    """
    tests = {match[1]: name for name in base.keys() | files.keys() if (match := _TEST_FILE.fullmatch(name))}
    todo = [name for name in base if name.startswith("tests/") and name not in tests.values()]
    counted = {name for name in tests.values() if is_browser_test(name[:-3].replace("/", "."))}
    todo += counted
    while todo:
        words = set(re.findall(r"\w+", base.get(todo.pop(), b"").decode("utf-8", "replace")))
        new = {tests[word] for word in words & tests.keys()} - counted
        counted |= new
        todo += new
    return {name: data for name, data in files.items()
            if name in counted or not (_NO_BROWSER.fullmatch(name) or _TEST_FILE.fullmatch(name))}


def browser_matters(base: Mapping[str, bytes], files: Mapping[str, bytes]) -> bool:
    """Whether the browser tests must run for a change. This follows from the files alone."""
    return browser_files(base, base) != browser_files(base, files)


def _test_units(data: bytes) -> dict[str, str]:
    """The pieces of a test file: each test, the rest of each class, and the rest of the file."""
    try:
        tree = ast.parse(data)
    except (SyntaxError, ValueError, RecursionError):
        return {"(the whole file)": hashlib.sha256(data).hexdigest()}
    units: dict[str, str] = {}
    rest = []
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            rest.append(ast.dump(node))
            continue
        shared = [ast.dump(item) for item in (*node.bases, *node.decorator_list, *node.keywords)]
        for item in node.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("test"):
                units[f"{node.name}.{item.name}"] = ast.dump(item)
            else:
                shared.append(ast.dump(item))
        units[f"{node.name} (shared code)"] = "\n".join(shared)
    units["(shared code)"] = "\n".join(rest)
    return units


def count_tests(files: Mapping[str, bytes]) -> int:
    """How many tests the source holds, counted without running it."""
    return sum(1 for name, data in files.items() if name.startswith("tests/") and name.endswith(".py")
               for unit in _test_units(data) if re.fullmatch(r"\w+\.test\w*", unit))


def changed_tests(old: Mapping[str, bytes], new: Mapping[str, bytes]) -> list[str]:
    """Tests that the new version removed or changed. New tests are not listed."""
    found = []
    for name in sorted(old):
        if not name.startswith("tests/") or old[name] == new.get(name):
            continue
        if name not in new:
            found.append(f"removed: {name}")
        elif not name.endswith(".py"):
            found.append(f"changed: {name}")
        else:
            before, after = _test_units(old[name]), _test_units(new[name])
            found += [f"{'changed' if unit in after else 'removed'}: {name} {unit}"
                      for unit in before if before[unit] != after.get(unit)]
    return found


def repeated_names(files: Mapping[str, bytes]) -> list[str]:
    """Classes and tests that are defined twice. Only the last one counts, so the first is switched off."""
    found = []
    for name, data in sorted(files.items()):
        if not (name.startswith("tests/") and name.endswith(".py")):
            continue
        try:
            tree = ast.parse(data)
        except (SyntaxError, ValueError, RecursionError):
            continue
        for where, body in [("", tree.body), *((f"{node.name}.", node.body) for node in tree.body
                                                if isinstance(node, ast.ClassDef))]:
            seen = set()
            for node in body:
                if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                    if node.name in seen:
                        found.append(f"{name} {where}{node.name}")
                    seen.add(node.name)
    return found


def expected_tests(files: Mapping[str, bytes]) -> set[str]:
    """The ids of all tests that a run should report, worked out from the source without running it."""
    classes: dict[tuple[str, str], tuple[list[str], set[str]]] = {}
    imported: dict[tuple[str, str], tuple[str, str]] = {}
    for name, data in files.items():
        if not (name.startswith("tests/") and name.endswith(".py")):
            continue
        module = name[:-3].replace("/", ".")
        try:
            tree = ast.parse(data)
        except (SyntaxError, ValueError, RecursionError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                above = module.split(".")[:-node.level] if node.level else []  # from . import, from .test_one import
                source = ".".join([*above, *([node.module] if node.module else [])])
                imported.update({(module, item.asname or item.name): (source, item.name) for item in node.names})
            elif isinstance(node, ast.Import):
                imported.update({(module, item.asname): tuple(item.name.rpartition(".")[::2]) for item in node.names if item.asname})
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                own = {item.name for item in node.body if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                       and item.name.startswith("test")}
                classes[module, node.name] = [ast.unparse(base) for base in node.bases], own

    def look(module: str, name: str, depth: int = 0) -> tuple[bool, set[str]]:
        """Whether a class is a test case, and all its tests."""
        place = (module, name) if (module, name) in classes else imported.get((module, name))
        if place is None and "." in name:  # a class of an imported module: test_one.Base, or tests.test_one.Base
            owner, _, own = name.rpartition(".")
            place = (".".join(part for part in imported.get((module, owner), ("", owner)) if part), own)
        if place is None or place not in classes or depth > 20:
            return name.split(".")[-1].endswith("TestCase"), set()
        bases, tests = classes[place]
        found = [look(place[0], base, depth + 1) for base in bases]
        return any(is_case for is_case, _ in found), tests.union(*(inherited for _, inherited in found))

    wanted = set()
    for module in test_modules(files):
        for owner, name in classes:
            if owner == module:
                is_case, tests = look(module, name)
                wanted |= {f"{module}.{name}.{test}" for test in tests} if is_case else set()
    return wanted


def unknown_imports(files: Mapping[str, bytes]) -> list[str]:
    """Modules that the source imports but that neither Python nor Buddy brings along."""
    known = {*sys.stdlib_module_names, *PARTS, "playwright", "launcher"}
    known |= {Path(name).stem for name in files if name.startswith("tests/")}
    found = set()
    for name, data in files.items():
        if not name.endswith(".py"):
            continue
        try:
            nodes = list(ast.walk(ast.parse(data)))
        except (SyntaxError, ValueError, RecursionError):
            found.add(f"{name} is not valid Python")
            continue
        for node in nodes:
            modules = [alias.name for alias in node.names] if isinstance(node, ast.Import) else (
                [node.module or ""] if isinstance(node, ast.ImportFrom) and not node.level else [])
            found |= {f"{name} imports {module}" for module in modules if module.split(".")[0] not in known}
    return sorted(found)


# --- Running the tests -------------------------------------------------------

# Runs one test module in its own process. Buddy counts from the result object, never from printed text. The
# secret arrives on standard input before any changed code runs, so a result file made by accident does not count.
_WORKER = """
import json, os, sys
root, module, place, piece, pieces = *sys.argv[1:4], *map(int, sys.argv[4:6])
secret = sys.stdin.readline().strip()
sys.path.insert(0, root)
sys.argv = ["unittest"]
import unittest
seen = []
class Result(unittest.TextTestResult):
    def startTest(self, test):
        seen.append(test.id())
        super().startTest(test)
whole = []
try:
    suite = unittest.defaultTestLoader.loadTestsFromName(module)
except unittest.SkipTest:  # raised while the file loads, which only "discover" understands by itself
    suite, whole = unittest.TestSuite(), [module]
def single(item):
    return [test for one in item for test in single(one)] if isinstance(item, unittest.TestSuite) else [item]
suite = unittest.TestSuite(single(suite)[piece::pieces])  # every test is in exactly one piece, also one that nobody expected
result = unittest.TextTestRunner(stream=sys.stderr, verbosity=1, resultclass=Result).run(suite)
bad = sorted({getattr(case, "test_case", case).id() for case, _ in result.failures + result.errors})
surprises = {case.id() for case in result.unexpectedSuccesses}
bad += [case.id() + " (passed although it was expected to fail)" for case in result.unexpectedSuccesses]
left_out = {case.id() for case, _ in result.skipped if hasattr(case, "_testMethodName")}
good = sorted(set(seen) - left_out - surprises - set(bad))
groups = whole + [case.id() for case, _ in result.skipped + result.errors if not hasattr(case, "_testMethodName")]
with open(place, "w", encoding="utf-8") as file:
    json.dump({"secret": secret, "good": good, "bad": bad, "skipped": len(result.skipped) + len(whole),
               "left_out": sorted(left_out), "groups": groups}, file)
sys.stdout.flush()
sys.stderr.flush()
os._exit(1 if bad else 0)
"""


TIME_UP, STOPPED = "did not finish: the time was up", "did not finish: it was stopped"


@dataclass
class _ModuleRun:
    module: str
    good: list[str] = field(default_factory=list)  # ids of the tests that passed
    bad: list[str] = field(default_factory=list)
    skipped: int = 0
    left_out: list[str] = field(default_factory=list)  # ids of the tests that were skipped one by one
    groups: list[str] = field(default_factory=list)  # classes and modules that were skipped or failed as a whole
    problem: str | None = None  # why there is no usable result
    again: list[str] = field(default_factory=list)  # ids of the tests that passed only when they ran alone
    output: str = ""

    @property
    def seen(self) -> set[str]:
        # A test that failed only in one of its parts is in "bad" by its own name too.
        return {*self.good, *self.left_out, *(name.split(" (passed although")[0] for name in self.bad)}


def test_modules(files: Mapping[str, bytes]) -> list[str]:
    return sorted(name[:-3].replace("/", ".") for name in files
                  if re.fullmatch(r"tests/(\w+/)*test\w*\.py", name))


def run_tests(files: Mapping[str, bytes], processes: "ProcessManager", seconds: float, cancel: threading.Event,
              task_id: str | None = None, old: Mapping[str, bytes] | None = None,
              baseline: "Baseline | Callable[[list[_ModuleRun], list[_ModuleRun] | None], Baseline] | None" = None) -> TestOutcome:
    """Run the suite of a snapshot on throw-away copies, with an empty data folder for each test file.

    ``old`` is the running version. When the tests differ, its own tests run against the new code first.
    ``baseline`` is what the running version's own tests do on this PC, or a function that finds it out from the runs.
    The browser tests depend on timing, so they never run beside the others, and only if the change can matter to them.
    """
    started, run_id = time.monotonic(), secrets.token_hex(8)
    end, times = started + seconds, dict[str, float]()
    others, browser = _parts(files)
    before: list[_ModuleRun] | None = None
    mixed: dict[str, bytes] = {}
    if old is not None:
        mixed = _with_tests_of(old, files)
        if mixed != files:
            before = _run_suite(mixed, processes, started + seconds / 2, cancel, task_id, _parts(mixed)[0])
    runs = _timed(times, "others", files, processes, end, cancel, task_id, others)
    left_out = old is not None and not browser_matters(old, files)
    if left_out:
        files = {name: data for name, data in files.items() if name[:-3].replace("/", ".") not in browser}
    else:
        same = before is None or browser_files(old or {}, mixed) == browser_files(old or {}, files)
        if before is not None and not same and _parts(mixed)[1]:
            now = time.monotonic()
            before += _run_suite(mixed, processes, now + (end - now) / 2, cancel, task_id, _parts(mixed)[1])
        if browser:
            found = _timed(times, "browser", files, processes, end, cancel, task_id, browser)
            runs += found
            if before is not None and same:
                before += found  # exactly the same files matter to both
    if callable(baseline):
        baseline = baseline(runs, before)
    # Judged by this PC and by the running version. The changed tests cannot have a say in it.
    state = ("" if not browser else "left_out" if left_out else "unavailable" if find_test_browser() is None else
             "skipped" if baseline is not None and baseline.skipped else "run")
    if state in BROWSER_UNCHECKED:
        times.pop("browser", None)  # says nothing about a run with a browser
    outcome = _outcome(files, runs, before, baseline or Baseline(), time.monotonic() - started, run_id,
                       state in BROWSER_UNCHECKED)
    return replace(outcome, browser=state, part_seconds=times)


def _with_tests_of(old: Mapping[str, bytes], files: Mapping[str, bytes]) -> dict[str, bytes]:
    return {**{name: data for name, data in files.items() if not name.startswith("tests/")},
            **{name: data for name, data in old.items() if name.startswith("tests/")}}


def _parts(files: Mapping[str, bytes]) -> tuple[list[str], list[str]]:
    """The test modules without the browser tests, and the browser tests."""
    modules = test_modules(files)
    return [name for name in modules if not is_browser_test(name)], [name for name in modules if is_browser_test(name)]


def _timed(times: dict[str, float], part: str, files: Mapping[str, bytes], processes: "ProcessManager", end: float,
           cancel: threading.Event, task_id: str | None, modules: list[str]) -> list[_ModuleRun]:
    """Run a part of the tests and note how long it took, if it ran to its end."""
    started = time.monotonic()
    runs = _run_suite(files, processes, end, cancel, task_id, modules)
    if not any(run.problem for run in runs):
        times[part] = round(time.monotonic() - started, 1)
    return runs


def _skipped_classes(files: Mapping[str, bytes], runs: list[_ModuleRun]) -> list[str]:
    """Classes of the browser tests in which every test was skipped. A run that broke off is reported as a whole."""
    if any(run.problem for run in runs):
        return []
    ran = {name.split(" (passed although")[0].rpartition(".")[0] for run in runs for name in (*run.good, *run.bad)}
    modules = {run.module for run in runs}
    return sorted({name.rpartition(".")[0] for name in expected_tests(files) if name.rsplit(".", 2)[0] in modules} - ran)


@dataclass(frozen=True)
class Baseline:
    """What the running version's own tests do on this PC, before any change."""

    passing: list[str] | None = None  # None when that is not known
    failing: list[str] = field(default_factory=list)
    note: str = ""  # why it is not known, or what the user should know about the measurement
    too_slow: bool = False
    complete: bool = True  # False when only the browser tests could not be measured
    seconds: dict[str, float] = field(default_factory=dict)
    skipped: list[str] = field(default_factory=list)  # classes of the browser tests that skip themselves on this PC
    kept: bool = False  # measured just now, and stored for the next time


def measure(files: Mapping[str, bytes], processes: "ProcessManager", seconds: float, cancel: threading.Event,
            task_id: str | None, part: str, modules: list[str] | None = None) -> Baseline:
    """Run one part of a version's own tests, or only these ``modules`` of it, and note which pass. Not known when the time
    was up or it was stopped."""
    times: dict[str, float] = {}
    runs = _timed(times, part, files, processes, time.monotonic() + seconds, cancel, task_id,
                  _parts(files)[part == "browser"] if modules is None else modules)
    too_slow = any(run.problem == TIME_UP for run in runs)
    passing = sorted(name for run in runs for name in run.good)
    failing = sorted([*(name for run in runs for name in run.bad),
                      *(f"{run.module} {run.problem}" for run in runs if run.problem)])
    if too_slow or cancel.is_set() or not passing and modules is None and not (part == "browser" and not failing):
        return Baseline(too_slow=too_slow and not cancel.is_set())
    skipped = _skipped_classes(files, runs) if part == "browser" else []
    return Baseline(passing, failing, seconds={} if skipped else times, skipped=skipped)


def tests_at_once(browser: bool) -> int:
    """How many pieces run side by side. Tests with a browser depend on timing, so they leave more of the PC free."""
    cores = os.cpu_count() or 1
    return max(1, min(MOST_BROWSERS, cores * 3 // 8)) if browser else max(2, min(MOST_AT_ONCE, cores * 2 // 3))


def _pieces(files: Mapping[str, bytes], modules: list[str]) -> list[tuple[str, int, int]]:
    """The work, as (module, piece, number of pieces). What is probably longest comes first, so that nothing long is left for the end."""
    count = Counter(name.rsplit(".", 2)[0] for name in expected_tests({name: data for name, data in files.items() if name.startswith("tests/")}))
    parts = {module: max(1, math.ceil(count[module] / (BROWSER_PIECE if is_browser_test(module) else PIECE))) for module in modules}
    share = {module: len(files[f"{module.replace('.', '/')}.py"]) // parts[module] for module in modules}  # of the file: long tests take long
    return [(module, piece, parts[module]) for module, piece in sorted(((module, piece) for module in modules for piece in range(parts[module])),
                                                                               key=lambda item: (-share[item[0]], item[1], item[0]))]


def _joined(module: str, runs: list[_ModuleRun]) -> _ModuleRun:
    """The pieces of a test file as one run. A class or file that was skipped as a whole is so in every piece, and counts once."""
    if len(runs) == 1:
        return runs[0]
    groups = sorted({group for run in runs for group in run.groups})
    twice = sum(len(run.groups) for run in runs) - len(groups)
    return _ModuleRun(module, sorted(name for run in runs for name in run.good), sorted(name for run in runs for name in run.bad),
                      max(0, sum(run.skipped for run in runs) - twice), sorted(name for run in runs for name in run.left_out), groups,
                      next((run.problem for run in runs if run.problem), None), again=sorted(name for run in runs for name in run.again), output="\n".join(run.output for run in runs if run.output and (run.bad or run.problem)))


def _only_what_is_in_doubt(base: Mapping[str, bytes], runs: list[_ModuleRun], before: list[_ModuleRun] | None, browser: bool,
                          processes: "ProcessManager", seconds: float, cancel: threading.Event, task_id: str | None) -> Baseline | None:
    """What the running version's own tests do, measured only where it can matter.

    A test that passes with the change cannot have been broken by it, so nobody needs to know whether it passed before. Of
    the others, such as those that skip themselves on this PC, the whole test files run once more with the running
    version. None when that is not enough: a test failed, a run broke off, or more than half of the tests are in doubt.
    """
    if any(run.problem or run.bad for run in [*runs, *(before or [])]):
        return None
    ended = time.monotonic() + seconds
    others, chrome = _parts(base)
    expected = {name for name in expected_tests(base) if browser or not is_browser_test(name)}
    good = {name for run in runs for name in run.good}
    if before is not None:
        good &= {name for run in before for name in run.good}
    doubt = {name.rsplit(".", 2)[0] for name in expected - good}
    if 2 * sum(name.rsplit(".", 2)[0] in doubt for name in expected) > len(expected):
        return None
    passing, failing, skipped = expected & good, list[str](), list[str]()
    for part, modules in (("others", others), ("browser", chrome)):
        if asked := [module for module in modules if module in doubt]:
            found = measure(base, processes, max(1.0, ended - time.monotonic()), cancel, task_id, part, asked)
            if found.passing is None:
                return None
            passing |= {*found.passing}
            failing += found.failing
            skipped += found.skipped
    return Baseline(sorted(passing), sorted(failing), skipped=skipped)


def _run_suite(files: Mapping[str, bytes], processes: "ProcessManager", end: float, cancel: threading.Event,
               task_id: str | None, modules: list[str]) -> list[_ModuleRun]:
    # Short names: the tests make long paths of their own, and 260 characters is the usual limit.
    top = Path(tempfile.mkdtemp(prefix="bst-"))
    try:
        source = top / "s"
        write_tree(source, files)

        work = _pieces(files, modules)

        def one(item: tuple[str, int, int], place: str = "") -> _ModuleRun:
            module = item[0]
            left = end - time.monotonic()
            if left <= 0 or cancel.is_set():
                return _ModuleRun(module, problem=STOPPED if cancel.is_set() else TIME_UP)
            return _run_module(source, top / f"{work.index(item)}{place}", module, processes, left, cancel, task_id, *item[1:])

        with ThreadPoolExecutor(tests_at_once(any(map(is_browser_test, modules)))) as pool:
            runs = list(zip(work, pool.map(one, work)))
        failed = [index for index, (_item, run) in enumerate(runs) if run.bad and not run.problem]
        if len(work) > 1 and sum(len(runs[index][1].bad) for index in failed) <= SECOND_TRIES:
            for index in failed:
                item, first = runs[index]
                alone = one(item, "again")
                if not alone.problem and not {*alone.bad} - {*first.bad}:
                    runs[index] = item, replace(alone, again=sorted({*alone.good} & {*first.bad}))
        return [_joined(module, [run for item, run in runs if item[0] == module]) for module in modules]
    finally:
        remove_folder(top)


def _console_python() -> str:
    """python.exe, also when Buddy runs under pythonw.exe. That one has no console, so Windows would open a window for
    every console program that a test starts."""
    python = Path(sys.executable)
    beside = python.with_name("python.exe")
    return str(beside if python.name.lower() == "pythonw.exe" and beside.is_file() else python)


def _run_module(source: Path, home: Path, module: str, processes: "ProcessManager", seconds: float,
                cancel: threading.Event, task_id: str | None, piece: int = 0, pieces: int = 1) -> _ModuleRun:
    for name in ("t", "l", "r"):
        (home / name).mkdir(parents=True)
    result, secret = home / "result.json", secrets.token_hex(16)
    env = {"TEMP": str(home / "t"), "TMP": str(home / "t"), "LOCALAPPDATA": str(home / "l"),
           "APPDATA": str(home / "r"), "BUDDY_CONFIG": str(home / "l" / "config.toml"),
           "BUDDY_NO_WINDOW": "1"}
    if site.ENABLE_USER_SITE:
        env["PYTHONUSERBASE"] = site.getuserbase()  # found through APPDATA otherwise
    done = processes.run([_console_python(), "-B", "-X", "utf8", "-c", _WORKER, str(source), module, str(result), str(piece), str(pieces)], source,
                         env, seconds, cancel, task_id=task_id, stdin=(secret + "\n").encode(), label=f"test {module}")
    run = _ModuleRun(module, output=done.output)
    if done.timed_out or done.cancelled or done.killed:
        run.problem = TIME_UP if done.timed_out else STOPPED
        return run
    try:
        data = json.loads(result.read_text(encoding="utf-8"))
        if data["secret"] != secret or (not data["bad"]) != (done.exit_code == 0):
            raise ValueError
        run.good, run.bad = [str(item) for item in data["good"]], [str(item) for item in data["bad"]]
        run.skipped = int(data["skipped"])
        run.left_out, run.groups = [str(item) for item in data["left_out"]], [str(item) for item in data["groups"]]
    except (OSError, ValueError, KeyError, TypeError):
        run.problem = f"ended with exit code {done.exit_code} without a usable result"
    return run


def _groups(runs: list[_ModuleRun]) -> set[str]:
    """Classes and test files that were skipped or failed as a whole."""
    return {part for run in runs for group in run.groups for part in re.findall(r"[\w.]+", group)}


def _missing(names: Iterable[str], runs: list[_ModuleRun]) -> list[str]:
    """Which tests did not report. A class or file that was skipped as a whole accounts for its tests."""
    seen = {name for run in runs for name in run.seen}
    groups = _groups(runs)
    return sorted(name for name in names if name not in seen and name.rsplit(".", 1)[0] not in groups
                  and name.rsplit(".", 2)[0] not in groups)


def _worse(passing: set[str], runs: list[_ModuleRun]) -> list[str]:
    """Tests that pass in the running version, and what became of them."""
    good = {name for run in runs for name in run.good}
    bad = {name.split(" (passed although")[0] for run in runs for name in run.bad}
    broken = {run.module for run in runs if run.problem}
    missing = set(_missing(passing, runs))
    return [f"{'failed' if name in bad or name.rsplit('.', 2)[0] in broken else 'missing' if name in missing else 'skipped'}"
            f": {name}" for name in sorted(passing - good)]


def _counts(runs: list[_ModuleRun]) -> tuple[int, int, int]:
    return sum(len(run.good) for run in runs), sum(len(run.bad) for run in runs), sum(run.skipped for run in runs)


def _outcome(files: Mapping[str, bytes], runs: list[_ModuleRun], before: list[_ModuleRun] | None,
             baseline: Baseline, seconds: float, run_id: str, unchecked: bool) -> TestOutcome:
    """``unchecked``: the change can matter to the browser tests, and they could not run."""
    passing = None if baseline.passing is None else set(baseline.passing)
    passed, failed, skipped = _counts(runs)
    complete = bool(runs) and all(run.problem is None for run in runs)
    lines = [f"{run.module} {run.problem}." for run in runs if run.problem]
    lines += [f"FAILED {name}" for run in runs for name in run.bad]
    lines += [f"Passed only at a second try, alone: {name}" for run in runs for name in run.again]
    if not runs:
        lines.append("There are no tests.")
    old_bad = [name for run in before or [] for name in run.bad]
    lines += [f"FAILED with the running version's tests: {name}" for name in old_bad]
    lines += [f"With the running version's tests: {run.module} {run.problem}." for run in before or [] if run.problem]

    worse = _worse(passing or set(), runs)
    if before is not None:  # the old tests may skip themselves although the new ones pass
        known = {item.partition(": ")[2] for item in worse}
        worse += [f"{item} (the running version's own test)" for item in _worse(passing or set(), before)
                  if item.partition(": ")[2] not in known]
    lines += [f"PASSES IN THE RUNNING VERSION, now {item}" for item in worse if not item.startswith("failed")]
    files_before = {name.rsplit(".", 2)[0] for name in passing or ()}
    skipped_files = sorted(f"{module.replace('.', '/')}.py" for module in _groups([*runs, *(before or [])]) & files_before)
    old_complete = all(run.problem is None for run in before or [])
    expected = expected_tests(files)
    seen = {name for run in runs for name in run.seen}
    done = [run.module for run in runs if run.problem is None]  # the others are reported as a whole
    not_run = [name for name in _missing(expected, runs) if any(name.startswith(module + ".") for module in done)]
    lost = _missing({name for run in before or [] for name in run.seen}, runs)
    unknown = len(seen - expected)
    if not complete or failed or not passed:
        state = "bad"
    elif (unchecked or passing is None or not baseline.complete or baseline.failing or worse or skipped_files or old_bad
          or not old_complete or not_run or lost or unknown):
        state = "attention"
    else:
        state = "good"

    broken = [run for run in [*runs, *(before or [])] if run.problem or run.bad]
    room = max(0, OUTCOME_CHARS - sum(map(len, lines))) // max(1, len(broken))
    lines += [f"\n--- End of the output of {run.module} ---\n{run.output[-room:] if room else ''}" for run in broken]
    return TestOutcome(
        ok=state == "good", good=state == "good", state=state, passed=passed, failed=failed, skipped=skipped,
        seconds=round(seconds, 1), complete=complete, text="\n".join(lines)[:2 * OUTCOME_CHARS], id=run_id,
        old_passed=None if before is None else _counts(before)[0], old_failed=None if before is None else len(old_bad),
        old_failures=old_bad, old_complete=old_complete, not_run=not_run, lost=lost, unknown=unknown, worse=worse,
        skipped_files=skipped_files, baseline=passing is not None and baseline.complete, baseline_note=baseline.note,
        failing_before=baseline.failing)


# --- The service -------------------------------------------------------------


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".new-{secrets.token_hex(6)}")
    with open(temporary, "w", encoding="utf-8") as file:
        json.dump(value, file, indent=2)
        file.flush()
        os.fsync(file.fileno())
    for attempt in range(60):
        try:
            os.replace(temporary, path)
            return
        except PermissionError:  # somebody reads the old file just now: the launcher, or a virus scanner
            if attempt == 59:
                temporary.unlink(missing_ok=True)
                raise
            time.sleep(0.05)


def _digest_of(names: list[Any]) -> str:
    return hashlib.sha256(json.dumps(names).encode()).hexdigest()


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def _minutes(number: int) -> str:
    return f"{number} minute{'' if number == 1 else 's'}"


def _outcome_from(value: Any) -> TestOutcome | None:
    try:
        return TestOutcome(**value)
    except TypeError:
        return None


class SelfEdit:
    """Versions of Buddy. The page and the tools use this one object, as ``services["self_edit"]``."""

    def __init__(self, config: "Config", store: "Store", audit: "AuditLog",
                 environ: Mapping[str, str] = os.environ, source: Path | None = None) -> None:
        self.config = config
        self.store = store
        self.audit = Record.of(audit, store)
        self.source = source or Path(__file__).resolve().parents[1]
        self.folder = Path(config.data_dir) / "self_edit"
        self.root: Path | None = None
        self._launcher: Any = None
        self._running: str | None = None
        self._status = environ.get("BUDDY_LAUNCHER_STATUS")
        self._lock = threading.RLock()
        self._opened = False
        self._base: tuple[str, dict[str, bytes]] | None = None
        self._cards: dict[tuple[str, ...], Proposal] = {}
        self.change_first = True  # test the change, and then the running version only where that leaves a doubt
        root, version = environ.get("BUDDY_ROOT"), environ.get("BUDDY_VERSION")
        if root and version and (Path(root) / "launcher" / "launcher.py").is_file():
            self.root, self._running = Path(root), version
            spec = importlib.util.spec_from_file_location("buddy_launcher", self.root / "launcher" / "launcher.py")
            assert spec is not None and spec.loader is not None
            self._launcher = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self._launcher)

    # What runs now

    @property
    def can_activate(self) -> bool:
        return self.root is not None

    @property
    def versions(self) -> Path:
        return self.root / "versions" if self.root else self.folder / "versions"

    def running_version(self) -> str | None:
        return self._running

    def _state(self) -> dict[str, Any]:
        if self.root is None:
            return {}
        try:
            return self._launcher.read_state(self.root) or {}
        except (self._launcher.Fault, OSError):
            return {}

    def _change_state(self, change: Any) -> None:
        try:
            self._launcher.change_state(self.root, change)
        except (self._launcher.Fault, OSError) as error:
            raise SelfEditError(str(error)) from None

    def base(self) -> tuple[str, dict[str, bytes]]:
        """Hash and files of the running version. In a plain source folder: as they are on disk now."""
        with self._lock:
            if self._base is None or self.root is None:
                files = read_tree(self.source) if self.root else self._plain_source()
                self._base = hash_files(files), files
            return self._base

    def _plain_source(self) -> dict[str, bytes]:
        """A plain source folder may hold more than a version does, so only the three folders are read."""
        with tempfile.TemporaryDirectory(prefix="buddy-source-", ignore_cleanup_errors=True) as top:
            for part in PARTS:
                if (self.source / part).is_dir():
                    shutil.copytree(self.source / part, Path(top) / part,
                                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".*"))
            return read_tree(Path(top))

    # Snapshots and test runs

    def snapshot_for(self, call_id: str, workshop: str, guard: paths.PathGuard) -> str:
        """Take a snapshot of a workshop for one tool call. Later calls with the same id get the same snapshot.

        So what the user sees is what runs, whatever happens to the workshop in between.
        """
        if not re.fullmatch(r"[0-9a-f]{16}", call_id) or not re.fullmatch(r"[0-9a-f]{8}", workshop):
            raise SelfEditError("There is no such workshop. Use the id that self_checkout gave.")
        with self._lock:
            pin = self.folder / "calls" / f"{call_id}.json"
            taken = _read_json(pin)
            if taken is not None and _HASH.fullmatch(str(taken.get("sha256"))):
                return taken["sha256"]
            try:
                folder = guard.resolve(f"{paths.WORKSHOP}\\{workshop}")
                expected = guard.resolve(".") / paths.WORKSHOP / workshop
            except paths.PathError as error:
                raise SelfEditError(str(error)) from None
            if not paths.same_path(folder, expected) or not folder.is_dir():
                raise SelfEditError(f"There is no workshop {workshop} in this workspace.")
            files = read_tree(folder, guard)
            for name, data in files.items():
                text = data.decode("latin-1")
                if self.audit.mask_secrets(text) != text:  # hiding it on the card would hide what is installed
                    raise SelfEditError(f"{name} contains the real API key. Remove it.")
            check_new_names(self.base()[1], files)
            sha256 = hash_files(files)
            self._save_snapshot(sha256, files)
            _write_json(pin, {"sha256": sha256, "at": time.time()})
            return sha256

    def _save_snapshot(self, sha256: str, files: Mapping[str, bytes]) -> None:
        target = self.folder / "snapshots" / sha256
        if target.is_dir():
            try:
                self.snapshot(sha256)
                os.utime(target)
                return
            except SelfEditError:
                remove_folder(target)
        building = target.with_name(f".building-{secrets.token_hex(6)}")
        write_tree(building, files)
        building.rename(target)

    def snapshot(self, sha256: str) -> dict[str, bytes]:
        """The files of a snapshot, checked against its hash each time."""
        folder = self.folder / "snapshots" / sha256
        if not _HASH.fullmatch(sha256) or not folder.is_dir():
            raise SelfEditError("There is no snapshot with this hash. Run self_test first and use the hash it gives.")
        files = read_tree(folder)
        if hash_files(files) != sha256:
            raise SelfEditError("The snapshot was changed or damaged. Run self_test again.")
        return files

    def outcome(self, sha256: str) -> TestOutcome | None:
        """The last test run of exactly these files."""
        if not _HASH.fullmatch(sha256):
            return None
        value = _read_json(self.folder / "tests" / f"{sha256}.json")
        return _outcome_from(value.get("outcome")) if value and value.get("sha256") == sha256 else None

    def test(self, sha256: str, processes: "ProcessManager", seconds: float, cancel: threading.Event,
             task_id: str | None = None, spare: float = 0.0) -> TestOutcome:
        """Test a snapshot. ``spare`` is time beyond ``seconds`` that measuring the running version may use once."""
        files, (base_sha, base) = self.snapshot(sha256), self.base()
        started, matters, measured = time.monotonic(), browser_matters(base, files), dict[str, float]()

        def afterwards(runs: list[_ModuleRun], before: list[_ModuleRun] | None) -> Baseline:
            left = max(1.0, seconds + spare - (time.monotonic() - started))
            found = _only_what_is_in_doubt(base, runs, before, matters, processes, left, cancel, task_id)
            if found is None:
                left = max(1.0, seconds + spare - (time.monotonic() - started))
                found = self._baseline(base_sha, base, matters, processes, left, left / 2, cancel, task_id)
                measured.update(found.seconds)
            return found

        known = all(self._stored_baseline(part, key).passing is not None for part, key in (
            ("others", base_sha), *([("browser", self._browser_key(base))] if matters and _parts(base)[1] else [])))
        if self.change_first and not known:
            outcome, lost = run_tests(files, processes, seconds, cancel, task_id, base, afterwards), False
        else:
            baseline = self._baseline(base_sha, base, matters, processes, seconds, spare, cancel, task_id)
            left = min(seconds, seconds + spare - (time.monotonic() - started))
            outcome = run_tests(files, processes, left, cancel, task_id, base, baseline)
            measured.update(baseline.seconds)
            lost = (baseline.kept and left < seconds - 1 and not outcome.complete and not cancel.is_set()
                    and TIME_UP in outcome.text)
        outcome = replace(outcome, text=self.audit.mask_secrets(outcome.text), time_lost=lost)
        _write_json(self.folder / "tests" / f"{sha256}.json",
                    {"sha256": sha256, "outcome": asdict(outcome), "at": time.time()})
        _write_json(self.folder / "durations.json", {**self._durations(), **measured, **outcome.part_seconds})
        self._tell("tested", task_id, sha256=sha256, ok=outcome.ok, passed=outcome.passed, failed=outcome.failed)
        return outcome

    def _durations(self) -> dict[str, float]:
        """How long one run of each part of the tests took on this PC the last time."""
        known = _read_json(self.folder / "durations.json") or {}
        return {part: float(known[part]) for part in ("others", "browser")
                if isinstance(known.get(part), (int, float)) and not isinstance(known[part], bool) and 0 <= known[part] < 1e6}

    def _expected_time(self, base_sha: str, base: Mapping[str, bytes], files: Mapping[str, bytes]) -> str:
        """How long a self_test will take, in plain words. Only a guess, from the last one on this PC."""
        known = self._durations()
        if "others" not in known:
            return "It is not known yet how long this test run takes on this PC."
        browser = browser_matters(base, files) and bool(_parts(files)[1]) and find_test_browser() is not None
        other_tests = any(name.startswith("tests/") for name in changed_names(base, files))
        measuring = not self.change_first  # else only for the few tests that are in doubt
        times = 1 + other_tests + (measuring and self._stored_baseline("others", base_sha).passing is None)
        total = known["others"] * times
        if browser and "browser" in known:
            again = browser_files(base, _with_tests_of(base, files)) != browser_files(base, files)
            key = self._browser_key(base)
            total += known["browser"] * (1 + again + (measuring and self._stored_baseline("browser", key).passing is None))
        minutes = math.ceil(total / 60)
        unknown = browser and "browser" not in known
        words = (f"at least {_minutes(minutes)}" if unknown else
                 "less than a minute" if minutes <= 1 else f"about {_minutes(minutes)}")
        return (f"This test run takes {words} on this PC, going by the last one."
                f"{' How long the browser tests take is not known yet.' if unknown else ''}")

    def _baseline(self, sha256: str, files: Mapping[str, bytes], browser: bool, processes: "ProcessManager",
                  seconds: float, spare: float, cancel: threading.Event, task_id: str | None) -> Baseline:
        """Which tests of the running version pass on this PC, the browser tests only if they are needed.

        The two parts are measured and stored apart. The browser tests have a key of their own, so that a new
        version that cannot matter to them keeps their measurement.
        """
        started = time.monotonic()
        others = self._measured("others", sha256, files, processes, seconds, seconds / 2 + spare, cancel, task_id)
        if not browser or not _parts(files)[1]:
            return others
        room = seconds / 2 + spare - (time.monotonic() - started)
        tests = self._measured("browser", self._browser_key(files), files, processes, seconds, room, cancel, task_id)
        known = [part for part in (others, tests) if part.passing is not None]
        return Baseline(
            sorted(name for part in known for name in part.passing or ()) if others.passing is not None else None,
            sorted([*others.failing, *tests.failing]), " ".join(part.note for part in (others, tests) if part.note),
            complete=len(known) == 2, seconds={**others.seconds, **tests.seconds}, skipped=tests.skipped,
            kept=others.kept or tests.kept)

    @staticmethod
    def _browser_key(files: Mapping[str, bytes]) -> str:
        """Everything that decides how a version's browser tests end: their files, and the browser that they find."""
        return hashlib.sha256(f"{hash_files(browser_files(files, files))} {find_test_browser()}".encode()).hexdigest()

    def _place_of(self, part: str, key: str) -> Path:
        return self.folder / "baseline" / f"{'browser-' if part == 'browser' else ''}{key}.json"

    def _stored_baseline(self, part: str, key: str) -> Baseline:
        known = self._baseline_record(part, key)
        passing = known.get("passing")
        if not isinstance(passing, list) or not (passing or part == "browser") or known.get("digest") != _digest_of(passing):
            return Baseline()
        # A file of an earlier version of Buddy holds both parts in one.
        return Baseline([str(name) for name in passing
                         if is_browser_test(str(name)) == (part == "browser")])

    def _baseline_record(self, part: str, key: str) -> dict[str, Any]:
        known = _read_json(self._place_of(part, key)) or {}
        return known if known.get("sha256") == key and known.get("python") == sys.version else {}

    def _measured(self, part: str, key: str, files: Mapping[str, bytes], processes: "ProcessManager", seconds: float,
                  room: float, cancel: threading.Event, task_id: str | None) -> Baseline:
        """One part of the baseline. Measured once for each key and Python. ``room`` is all the time there is for it.

        A third of the time limit is enough on most PCs, and half of it for the browser tests. If not, there is one
        longer try, and its end is remembered too, so that a slow PC does not lose this time at every self_test.
        """
        stored = self._stored_baseline(part, key)
        if stored.passing is not None:
            return stored
        tests = "browser tests" if part == "browser" else "tests"
        started = time.monotonic()
        found = Baseline(too_slow=True)
        value = self._baseline_record(part, key).get("too_slow")
        tried = float(value) if isinstance(value, (int, float)) else 0.0
        first = min(seconds / (2 if part == "browser" else 3), room)
        longer = min(seconds, room - first)  # what is left for the tests of the change is not touched
        if not tried and first > 0:
            found = measure(files, processes, first, cancel, task_id, part)
        if found.too_slow and longer > max(first, tried * 1.1):
            tried = longer
            found = measure(files, processes, longer, cancel, task_id, part)
            if found.passing is not None:
                minutes = (time.monotonic() - started) / 60
                found = replace(found, note=f"Measuring the running version's own {tests} took longer than planned on this PC "
                                            f"({minutes:.0f} minutes). This is needed only once for each version.")
        record = {"sha256": key, "python": sys.version, "at": time.time()}
        place = self._place_of(part, key)
        unknown = f"Buddy could not measure which {tests} pass in the running version, so nobody knows what this change broke."
        if found.passing is not None and not found.failing and not found.skipped:
            found = replace(found, kept=True)
            _write_json(place, {**record, "passing": found.passing, "digest": _digest_of(found.passing)})
        elif found.too_slow:
            if tried:
                _write_json(place, {**record, "too_slow": tried})
            found = replace(found, note=(
                f"{unknown} This PC is too slow for the time limit: {max(tried, first, 0) / 60:.0f} minutes were not enough. "
                "A higher limits.max_command_timeout in the settings file gives more time."))
        elif found.passing is None:
            found = replace(found, note=unknown)
        return found

    # Proposals

    def make_proposal(self, sha256: str, reason: str) -> Proposal:
        files, tests = self.snapshot(sha256), self.outcome(sha256)
        if tests is None:
            raise SelfEditError("This snapshot has not been tested. Run self_test first.")
        base_sha, base = self.base()
        if sha256 == base_sha:
            raise SelfEditError("This is the same as the running version, so there is nothing to propose.")
        if tests.browser == "left_out" and browser_matters(base, files):
            raise SelfEditError("Something changed after the test run: another version of Buddy runs now, and compared with it "
                                "this snapshot changes something that the browser tests check. Run self_test again.")
        waiting = self.pending()
        key = (sha256, tests.id, base_sha, reason, waiting.id if waiting else "")
        with self._lock:
            if key in self._cards:
                return self._cards[key]
        problems = [*self._test_problems(tests), *self._code_problems(sha256, base, files)]
        notes = [BROWSER_LEFT_OUT] if tests.browser == "left_out" else []
        touches = [*self._touches(base, files), *notes]
        proposal = Proposal(
            reason, sha256, full_diff(base, files), tests, safety_files(changed_names(base, files)),
            changed_tests(base, files), problems + touches, self._running, base_sha, waiting.id if waiting else None,
            sorted(files.keys() - base.keys()), RESULT_NOTE, problems, touches, notes)
        with self._lock:
            self._cards = dict([*self._cards.items(), (key, proposal)][-4:])
        return proposal

    @staticmethod
    def _names(items: Iterable[str], most: int = 40) -> str:
        listed = list(items)
        more = f"; and {len(listed) - most} more, see the test output or the changes" if len(listed) > most else ""
        return "; ".join(listed[:most]) + more

    def _test_problems(self, tests: TestOutcome) -> list[str]:
        """What is wrong with a test result, the most serious first."""
        found, names = [], self._names
        if tests.state == "bad":
            cut = "" if tests.complete else " The test run was not complete."
            found.append(f"THE TESTS DID NOT PASS: {tests.failed} failed, {tests.passed} passed.{cut}")
        if tests.time_lost:
            found.append(TIME_LOST)
        if tests.browser in BROWSER_UNCHECKED:
            found.append(BROWSER_UNCHECKED[tests.browser])
        if tests.skipped_files:
            found.append(f"Whole test files were skipped that run in the running version: {names(tests.skipped_files)}")
        if tests.worse:
            found.append(f"{len(tests.worse)} tests pass in the running version on this PC and do not pass with this change: "
                         f"{names(tests.worse)}")
        if not tests.baseline:
            found.append(tests.baseline_note or "Buddy could not measure which tests pass in the running version, so nobody "
                                                "knows what this change broke.")
        if tests.failing_before:
            found.append(f"{len(tests.failing_before)} tests fail already in the running version on this PC, before this change: "
                         f"{names(tests.failing_before)}")
        if tests.old_failures or not tests.old_complete:
            cut = "" if tests.old_complete else " That run was not complete."
            found.append(f"The running version's own tests fail with the new code: {names(tests.old_failures) or 'none by name'}."
                         f"{cut}")
        if tests.lost:
            found.append(f"{len(tests.lost)} tests of the running version no longer run: {names(tests.lost)}")
        if tests.not_run or tests.unknown:
            found.append(f"The test result does not fit the source: {len(tests.not_run)} tests in the source never reported"
                         f"{' (' + names(tests.not_run) + ')' if tests.not_run else ''}, and {tests.unknown} reported tests "
                         "are not in it.")
        return found

    def _code_problems(self, sha256: str, base: Mapping[str, bytes], files: Mapping[str, bytes]) -> list[str]:
        """What is wrong with a change, whatever its tests say."""
        found = []
        for item in self._records():
            if item["sha256"] == sha256 and (item.get("failed") or item.get("taken_back")):
                why = (item.get("failed") or {}).get("reason") or "You went back from it."
                found.append(f"EXACTLY THIS CODE WAS USED BEFORE as version {item['id']}, and did not stay. {why}")
        repeated = [item for item in repeated_names(files) if item not in repeated_names(base)]
        if repeated:
            found.append(f"Defined twice, so that the first one is switched off: {self._names(repeated)}")
        before, now = count_tests(base), count_tests(files)
        if now < before:
            found.append(f"Fewer tests than in the running version: the source holds {now}, against {before}.")
        imports = [item for item in unknown_imports(files) if item not in unknown_imports(base)]
        if imports:
            found.append("The code needs something that is not installed or cannot be read: " + self._names(imports))
        return found

    def _touches(self, base: Mapping[str, bytes], files: Mapping[str, bytes]) -> list[str]:
        """What a change reaches."""
        found, changed = [], changed_names(base, files)
        safety, tests_changed = safety_files(changed), changed_tests(base, files)
        if safety:
            found.append("SAFETY CODE CHANGED. These files decide what Buddy may do, keep the record of it, or show it to you: "
                         + ", ".join(safety))
        if any(name.startswith("buddy/") for name in changed):
            found.append(ANY_CHANGE)
        new = [name for name in changed if name not in base]
        if new:
            found.append(f"New files: {', '.join(new)}")
        touched = [f"{'new' if name not in base else 'changed' if name in files else 'removed'}: {name}"
                   for name in changed if name.startswith("tests/")]
        if touched:
            found.append(f"Files of the tests that differ, so the test result says less: {self._names(touched)}")
        if tests_changed:
            found.append(f"Tests that were changed or removed: {self._names(tests_changed)}")
        return found

    def test_preview(self, call_id: str) -> TestPreview | None:
        """What a self_test call would run, for the page. None for any other call."""
        call = self.store.get_call(call_id)
        pin = _read_json(self.folder / "calls" / f"{call_id}.json") if call and call.tool == "self_test" else None
        try:
            return None if pin is None else self.make_preview(str(pin["sha256"]))
        except (SelfEditError, KeyError, OSError):
            return None

    def make_preview(self, sha256: str) -> TestPreview:
        files, (base_sha, base) = self.snapshot(sha256), self.base()
        matters, problems = browser_matters(base, files), self._code_problems(sha256, base, files)
        left_out = bool(_parts(files)[1]) and not matters
        if matters and _parts(files)[1] and find_test_browser() is None:
            problems.append(BROWSER_UNCHECKED["unavailable"])
        notes = [*([BROWSER_WILL_BE_LEFT_OUT] if left_out else []), self._expected_time(base_sha, base, files)]
        return TestPreview(sha256, full_diff(base, files), safety_files(changed_names(base, files)),
                           changed_tests(base, files), sorted(files.keys() - base.keys()),
                           problems, [*self._touches(base, files), *notes],
                           self._running, base_sha, TEST_RISK, notes)

    def proposal(self, call_id: str) -> Proposal | None:
        """The proposal behind a self_propose_update call, for the page. None when it can no longer be built."""
        call = self.store.get_call(call_id)
        if call is None or call.tool != "self_propose_update":
            return None
        try:
            args = json.loads(call.arguments)
            return self.make_proposal(str(args["snapshot"]), str(args["reason"]))
        except (SelfEditError, ValueError, KeyError, TypeError, OSError):
            return None

    def install(self, proposal: Proposal, task_id: str, call_id: str, approved_at: float) -> VersionInfo:
        """Store an approved proposal as a version, and select it when there is a launcher. Safe to repeat."""
        with self._lock:
            done = next((record for record in self._records() if record.get("call_id") == call_id), None)
            if done is None:
                files = self.snapshot(proposal.sha256)
                version = f"{time.strftime('%Y%m%d-%H%M%S')}-{proposal.sha256[:8]}"
                if (self.versions / version).exists():
                    version += f"-{secrets.token_hex(2)}"
                self._add(version, files, proposal, task_id, call_id, approved_at)
            else:
                version = done["id"]
            if self.root is not None:
                self._select(version)
            self._tell("selected" if self.root else "stored", task_id, version=version, sha256=proposal.sha256)
            self.prune()
            return self.version(version)

    def _add(self, version: str, files: Mapping[str, bytes], proposal: Proposal, task_id: str, call_id: str,
             approved_at: float) -> None:
        record = {"id": version, "parent_id": proposal.base_id, "reason": proposal.reason, "sha256": proposal.sha256,
                  "source": "self_edit", "task_id": task_id, "call_id": call_id, "approved_at": approved_at,
                  "created_at": time.time(), "tests": asdict(proposal.tests), "safety_files": proposal.safety_files}
        self.versions.mkdir(parents=True, exist_ok=True)
        (self.versions / f"{version}.diff").write_text(proposal.diff, encoding="utf-8", newline="\n")
        if self._launcher is not None:
            try:
                self._launcher.add_version(self.root, version, lambda folder: write_tree(folder, files), record)
            except (self._launcher.Fault, OSError) as error:
                raise SelfEditError(f"The version could not be stored: {error}") from None
            return
        target = self.versions / version
        building = target.with_name(f".building-{secrets.token_hex(6)}")
        write_tree(building, files)
        _write_json(self.versions / f"{version}.json", record)
        building.rename(target)

    # Versions

    def _records(self) -> list[dict[str, Any]]:
        found = [_read_json(path) for path in self.versions.glob("*.json") if _NAME.fullmatch(path.stem)]
        good = [item for item in found if item and _NAME.fullmatch(str(item.get("id"))) and item.get("sha256")
                and (self.versions / str(item["id"])).is_dir()]
        return sorted(good, key=lambda item: item.get("created_at") or 0.0, reverse=True)

    def list_versions(self) -> list[VersionInfo]:
        """All versions, newest first."""
        state = self._state()
        bad = state.get("bad") or {}
        result = []
        for item in self._records():
            name = item["id"]
            failure = item.get("failed") or bad.get(name) or {}
            now = ("running" if name == self._running else "waiting" if name == state.get("version")
                   else "failed" if failure else "available")
            result.append(VersionInfo(
                name, item.get("parent_id"), str(item.get("reason") or ""), item["sha256"], item.get("task_id"),
                float(item.get("created_at") or 0.0), item.get("approved_at"), str(item.get("source") or "package"), now,
                _outcome_from(item["tests"]) if item.get("tests") else None, list(item.get("safety_files") or []),
                failure.get("reason"), can_retry=now == "failed" and self.can_activate,
                last_output=self.audit.mask_secrets(str(failure.get("output") or "")),
                opened=item["opened_at"] is not None if "opened_at" in item else None,
                return_effect="" if now == "running" else self._effect_of(name)))
        return result

    def _effect_of(self, version: str) -> str:
        """What selecting a version would do to the database, in one sentence, or nothing when all of it stays."""
        if self._launcher is None:
            return ""
        need, have = self._launcher.schema_of(self.versions / version), self.store.schema_version()
        if need is None or need >= have:
            return ""
        copies = [found for path in (Path(self.config.data_dir) / "db-copies").glob("*-before-*.db")
                  if (found := re.fullmatch(r"(\d{8}-\d{6})-before-.*-schema(\d+)\.db", path.name))
                  and int(found.group(2)) <= need]
        if not copies:
            return "This version cannot read the present database, and there is no older copy of it, so it would not start."
        newest = max(found.group(1) for found in copies)
        when = time.strftime("%d %B %Y, %H:%M", time.strptime(newest, "%Y%m%d-%H%M%S"))
        return (f"This version needs the older database from {when}. Tasks, notes, rules and settings that changed since then "
                "are kept in a separate file and are not shown any more.")

    def version(self, version_id: str) -> VersionInfo:
        found = next((item for item in self.list_versions() if item.id == version_id), None)
        if found is None:
            raise SelfEditError(f"There is no version {version_id}.")
        return found

    def pending(self) -> VersionInfo | None:
        """The version that is selected for the next start, when that is not the running one."""
        selected = self._state().get("version")
        if selected is None or selected == self._running:
            return None
        return next((item for item in self.list_versions() if item.id == selected), None)

    def diff(self, version_id: str) -> str:
        """The full difference between a version and the one it was made from."""
        info = self.version(version_id)
        try:
            return (self.versions / f"{info.id}.diff").read_text(encoding="utf-8")
        except OSError:
            pass
        parent = self.versions / info.parent_id if info.parent_id and _NAME.fullmatch(info.parent_id) else None
        if parent is None or not parent.is_dir():
            return "The version that this one replaced is not here any more, so there is nothing to compare it with."
        return full_diff(read_tree(parent), read_tree(self.versions / info.id))

    def return_to(self, version_id: str, by: str) -> VersionInfo:
        """Select another version for the next start. Selecting the running version takes a waiting one back."""
        if self.root is None:
            raise SelfEditError("Buddy runs from a plain source folder, without its launcher, so it cannot change "
                                "versions. Install the package to use them.")
        self.version(version_id)
        self._select(version_id)
        self._tell("selected", None, version=version_id, by=by)
        return self.version(version_id)

    def retry(self, version_id: str, by: str) -> VersionInfo:
        """Select a version that failed once more, for example after something on the PC was put right."""
        if self.version(version_id).state != "failed":
            raise SelfEditError(f"Version {version_id} did not fail, so there is nothing to try again.")
        return self.return_to(version_id, by)

    def failure_of(self, version_id: str) -> str:
        """What a failed version left behind: why it was given up, and the end of its error output."""
        info = self.version(version_id)
        if info.state != "failed" or not info.last_output.strip():
            raise SelfEditError(f"There is no saved output of a failure of version {version_id}.")
        return f"{info.problem or 'It did not work.'}\n\nThe end of its error output:\n{info.last_output}"

    def fix_prompt(self, version_id: str) -> str:
        """The request for a task that corrects a failed version. The output itself is not in it.

        It comes from a program, so the agent reads it with a tool, where it is marked as data.
        """
        self.failure_of(version_id)
        return (f"Version {version_id} of your own code did not work, and Buddy went back to the version before. Find out why "
                f"and correct it. Read what went wrong with self_read_failure (version \"{version_id}\"). Then change a fresh "
                "copy of the running version with self_checkout, test it with self_test, and propose the corrected update.")

    def roll_back(self, by: str) -> VersionInfo:
        """Select the previous version."""
        previous = self._state().get("previous")
        if self.root is not None and not previous:
            raise SelfEditError("There is no previous version to go back to.")
        return self.return_to(previous["version"] if previous else "", by)

    def _select(self, version: str) -> None:
        try:
            self._launcher.select(self.root, version)
        except (self._launcher.Fault, OSError) as error:
            raise SelfEditError(str(error)) from None

    def prune(self) -> None:
        """Remove the oldest versions and snapshots. Never one that runs, waits, or can be gone back to."""
        state = self._state()
        keep = {self._running, state.get("version")}
        keep |= {(state.get(name) or {}).get("version") for name in ("previous", "fallback")}
        records = self._records()
        packaged = [item["id"] for item in records if item.get("source") == "package"]
        keep |= {item["id"] for item in records[:KEEP_VERSIONS]} | set(packaged[:1])
        for item in records:
            if item["id"] in keep:
                continue
            (self.versions / f"{item['id']}.json").unlink(missing_ok=True)
            (self.versions / f"{item['id']}.diff").unlink(missing_ok=True)
            remove_folder(self.versions / item["id"])
            self.audit.note("system", None, action="version_removed", version=item["id"])
        self._prune_snapshots()

    def _prune_snapshots(self) -> None:
        folder = self.folder / "snapshots"
        if not folder.is_dir():
            return
        needed = set()
        for approval in self.store.list_approvals(ApprovalStatus.PENDING):
            call = self.store.get_call(approval.call_id)
            if call is not None:
                needed |= set(_HASH.findall(call.arguments))
                needed.add(str((_read_json(self.folder / "calls" / f"{call.id}.json") or {}).get("sha256")))
        saved = sorted(folder.iterdir(), key=lambda path: path.stat().st_mtime, reverse=True)
        for path in saved[KEEP_SNAPSHOTS:]:
            if path.name not in needed:
                remove_folder(path)
        for name, most in (("calls", 500), ("tests", 200), ("baseline", 20)):
            for path in sorted((self.folder / name).glob("*.json"), key=lambda path: path.stat().st_mtime)[:-most]:
                path.unlink(missing_ok=True)

    # The launcher's side

    def launcher_waits(self) -> bool:
        """Whether a launcher started this process and is still there to start the next one."""
        if self.root is None or not self._status:
            return False
        try:
            return self._launcher.is_locked(self.root / "versions" / "launcher.lock")
        except OSError:
            return False

    def report(self, **facts: Any) -> None:
        """Tell the launcher something, such as healthy=True. Earlier facts stay."""
        if self._status and self.root is not None:
            _write_json(Path(self._status), {**(_read_json(Path(self._status)) or {}), **facts})

    def asked_to_stop(self) -> bool:
        """Whether the launcher wants this Buddy to close, because the user goes back to the version before."""
        return bool(self._status) and os.path.exists(f"{self._status}.stop")

    def page_opened(self) -> None:
        """The page's scripts ran in a browser. That is all it says: it does not make a version count as good."""
        if self._opened or self.root is None:
            return
        self._opened = True
        try:
            if (self._launcher.read_record(self.root, self._running) or {}).get("opened_at") is None:
                self._launcher.change_record(self.root, self._running, opened_at=time.time())
                self._tell("opened", None, version=self._running)
        except (self._launcher.Fault, OSError):
            self._opened = False  # the next page load tries again

    def rollback_notice(self) -> RollbackNotice | None:
        found = self._state().get("notice")
        if not isinstance(found, dict):
            return None
        return RollbackNotice(found.get("failed_version"), str(found.get("running_version")), str(found.get("reason")),
                              float(found.get("at") or 0.0), found.get("kept_work"), str(found.get("advice") or ""),
                              self.audit.mask_secrets(str(found.get("last_output") or "")),
                              str(found.get("kind") or ("failed" if found.get("failed_version") else "database")))

    def dismiss_rollback_notice(self) -> None:
        if self.root is not None:
            self._change_state(lambda state: state.update(notice=None))
            self._tell("notice", None, dismissed=True)

    def after_start(self) -> None:
        """Call before any task runs: finish what the launcher did while no Buddy was running."""
        state = self._state()
        restored = state.get("restored")
        if restored:
            if restored.get("work_lost"):
                if self.store.distrust_restored_work():
                    self.audit.note("policy", None, action="all commands off", by="restored database")
                self._keep_password(restored.get("kept"))
            self._change_state(lambda state: state.update(restored=None))
        self._clean_records()
        notice = state.get("notice")
        if notice and not notice.get("logged"):
            self._tell("notice", None, failed_version=notice.get("failed_version"), reason=notice.get("reason"),
                       running_version=notice.get("running_version"), kept_work=notice.get("kept_work"))
            # The launcher does not know every key, so the saved text is cleaned once more here.
            clean = self.audit.mask_secrets(str(notice.get("last_output") or ""))
            self._change_state(lambda state: (state.get("notice") or {}).update(logged=True, last_output=clean))

    def _clean_records(self) -> None:
        """Hide the key in saved error output. The launcher does not know every place where a key can be."""
        for item in self._records() if self._launcher is not None else []:
            failure = item.get("failed")
            output = str(failure.get("output") or "") if isinstance(failure, dict) else ""
            clean = self.audit.mask_secrets(output)
            if clean != output:
                try:
                    self._launcher.change_record(self.root, item["id"], failed={**failure, "output": clean})
                except (self._launcher.Fault, OSError) as error:
                    self.audit.note("system", None, action="error", where="clean record", error=type(error).__name__)

    def _keep_password(self, newer: Any) -> None:
        """A password that was replaced since the copy must not work again."""
        try:
            with contextlib.closing(sqlite3.connect(f"{Path(newer).as_uri()}?mode=ro", uri=True)) as con:
                row = con.execute("SELECT value FROM settings WHERE key='web.password'").fetchone()
            if row is not None and json.loads(row[0]) != self.store.get_setting("web.password"):
                self.store.set_settings({"web.password": json.loads(row[0])}, end_sessions=True)
        except (sqlite3.Error, OSError, ValueError, TypeError) as error:
            self.audit.note("system", None, action="error", where="restored password", error=type(error).__name__)

    def _tell(self, action: str, task_id: str | None, **facts: Any) -> None:
        self.audit.note("system", task_id, action=f"update_{action}", **facts)
        self.store.add_event(task_id, "update", {"action": action})
