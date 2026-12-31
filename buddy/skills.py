"""Skills: folders of plain instructions that the user has approved.

A skill is usable only while its whole folder has the hash that the user approved. The hash covers
every file name and every byte, and the text that is returned comes from the same read as the hash,
so nothing can change in between. A skill grants no permission.

What the user writes, takes back or saves in the page is approved by that act, and so is a ready-made skill that the user
adds after reading it. What a task writes needs the approval card, and what comes from a zip or was changed by hand in the
folder needs a look and a yes of its own.

Every content that Buddy replaces or removes stays in ``data_dir/skill-history/<name>``, one file for each version.
All changes go through one lock, and a reader sees the old skill or the new one, never a mixture.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import secrets
import stat
import threading
import time
import zipfile
import zlib
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import paths
from .audit import MASK, REDACTED, AuditLog
from .paths import ABSENT, PathError
from .store import fold, telling_words

if TYPE_CHECKING:
    from .config import Config
    from .store import Store

MAIN_FILE = "SKILL.md"
READY = Path(__file__).with_name("ready_skills")  # skills that come with Buddy: a folder with one text for each
MAX_FILES = 100
MAX_BYTES = 1_000_000
MAX_LABEL = 200  # characters in the path of a file inside a skill
MAX_DESCRIPTION = 200
MAX_VERSIONS = 20  # of one skill
MAX_HISTORY = 100_000_000  # bytes for all skills together
MAX_ZIP = 2_000_000
KEY_REMOVED = "[key removed]"
MAX_WAITING = 5  # imports that the user looks at
WAITING_SECONDS = 3600.0
MOST_ENTRIES = 500  # files and folders in one skill that are looked at for the prompt

_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
# Explorer reads these when a folder is opened, and some lead elsewhere or start something.
_READ_BY_WINDOWS = re.compile(r"(?i)(?:\.(?:lnk|url|scf|pif|website|appref-ms|library-ms|search-ms|searchconnector-ms|theme|settingcontent-ms)"
                              r"|(?:^|/)(?:desktop|autorun)\.inf|(?:^|/)desktop\.ini)$")
_VERSION = re.compile(r"\d{13}-[0-9a-f]{8}")


class SkillError(Exception):
    """The skill cannot be used or saved. The message is safe to show."""


@dataclass(frozen=True)
class SkillInfo:
    name: str
    description: str
    sha256: str | None  # None when the folder cannot be read
    state: str  # "approved" | "changed" (since it was approved) | "new" (never approved) | "broken"
    problem: str | None = None  # why it is broken


@dataclass(frozen=True)
class SkillPage:
    """A skill as the page shows it for editing."""

    sha256: str
    description: str
    files: dict[str, str | None]  # None for what is not text
    holds_key: bool  # something in it is a key or looks like one, so think before it is given away
    hidden_characters: list[str]  # files with characters that nobody can see
    known_key: bool = False  # it holds a key that Buddy uses, and ``export`` can leave it out


@dataclass(frozen=True)
class SkillVersion:
    id: str
    at: float
    how: str  # "edited" by the user | "task" | "suggested" by Buddy, saved by the user | "found" (changed by hand in the folder) | "taken back" | "imported" | "ready-made"
    sha256: str
    files: list[str]
    size: int


@dataclass(frozen=True)
class FileChange:
    file: str
    change: str  # "added" | "removed" | "changed"
    text: str  # a unified diff with hidden characters made visible


@dataclass(frozen=True)
class SkillFix:
    """One replacement in an approved skill. Nothing of it is saved yet."""

    before: str  # the hash of the skill now
    after: str  # and with the replacement
    text: str  # the whole file with the replacement, as ``use_skill`` would show it
    change: FileChange
    files: dict[str, bytes]


@dataclass(frozen=True)
class ReadySkill:
    """A skill that comes with Buddy. It counts for nothing until the user adds it."""

    name: str
    description: str
    sha256: str
    text: str
    taken: bool  # the user has a skill with this name, added from here or not


@dataclass(frozen=True)
class SkillImport:
    """What a zip holds. Nothing of it is saved yet."""

    token: str
    name: str  # empty when the zip does not say one that can be used
    sha256: str
    files: dict[str, str | None]
    hidden_characters: list[str]
    notes: list[str]


def _shown(*labels: str) -> str:
    """Names of files for a message. One that was made in the folder by hand can hold nearly anything."""
    from .tools import visible_line

    return ", ".join(visible_line(label, MAX_LABEL) for label in sorted(labels))


def check_name(name: str) -> None:
    if not _NAME.fullmatch(name):
        raise SkillError(f"{name!r} is not a skill name. Use small letters a to z, digits and dashes.")
    try:
        paths.normalize(name, "C:\\")
    except PathError as exc:
        raise SkillError(str(exc)) from None


def _encoded(text: str) -> bytes:
    try:
        return text.replace("\r\n", "\n").encode("utf-8")
    except UnicodeEncodeError:
        raise SkillError("The skill contains text that cannot be saved.") from None


def _with_hidden(files: Mapping[str, bytes]) -> list[str]:
    from .tools import hidden_warning

    return sorted(label for label, data in files.items() if hidden_warning(label, _as_text(data) or ""))


def _write_files(folder: Path, files: Mapping[str, bytes]) -> None:
    os.makedirs(paths.long_form(folder))
    for label, data in files.items():
        path = folder / label
        os.makedirs(paths.long_form(path.parent), exist_ok=True)
        with open(paths.long_form(path), "xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())


def skill_hash(files: Mapping[str, bytes]) -> str:
    """A hash of all names and contents. Lengths are included, so files cannot run into each other."""
    digest = hashlib.sha256(b"buddy skill 1\n")
    for name in sorted(files):
        for part in (name.encode("utf-8", "surrogatepass"), files[name]):
            digest.update(len(part).to_bytes(8, "big") + part)
    return digest.hexdigest()


def main_file(content: str) -> dict[str, bytes]:
    """The files of a skill that consists of one text."""
    if not content.strip():
        raise SkillError("The skill has no content.")
    data = _encoded(content)
    if len(data) > MAX_BYTES:
        raise SkillError(f"A skill can hold at most {MAX_BYTES:,} bytes.")
    return {MAIN_FILE: data}


def check_label(label: str) -> None:
    """The path of a file inside a skill, with forward slashes. Refuses everything that could lead out of its folder."""
    shown = ascii(label[:80])
    if not label or len(label) > MAX_LABEL or not label.isprintable() or "\\" in label or label.count("/") > 8:
        raise SkillError(f"{shown} cannot be the name of a file in a skill.")
    try:
        same = not _READ_BY_WINDOWS.search(label) and paths.normalize("C:\\x\\" + label, "C:\\") == "C:\\x\\" + label.replace("/", "\\")
    except PathError as exc:
        raise SkillError(f"{shown} cannot be the name of a file in a skill. {exc}") from None
    if not same or label != MAIN_FILE and label.casefold() == MAIN_FILE.casefold():
        raise SkillError(f"{shown} cannot be the name of a file in a skill.")


def check_files(files: Mapping[str, bytes]) -> None:
    """Whether these files can be saved as a skill. Raises SkillError."""
    if len(files) > MAX_FILES:
        raise SkillError(f"A skill can hold at most {MAX_FILES} files.")
    if sum(map(len, files.values())) > MAX_BYTES:
        raise SkillError(f"A skill can hold at most {MAX_BYTES:,} bytes.")
    names: set[str] = set()  # Windows does not tell small letters from capital ones
    folders: set[str] = set()
    for label in files:
        check_label(label)
        parts = label.upper().split("/")
        folders.update("/".join(parts[:count]) for count in range(1, len(parts)))
        if label.upper() in names:
            raise SkillError(f"Two files of the skill have the same name: {ascii(label[:80])}.")
        names.add(label.upper())
    if names & folders:
        raise SkillError("A file and a folder of the skill have the same name.")
    if MAIN_FILE not in files:
        raise SkillError(f"A skill needs a file named {MAIN_FILE}.")
    if not _text("", MAIN_FILE, files[MAIN_FILE]).strip():
        raise SkillError("The skill has no content.")


def with_description(text: str, description: str) -> str:
    """The text of SKILL.md with this description in its header."""
    description = description.strip()
    if not description or len(description) > MAX_DESCRIPTION or not description.isprintable():
        raise SkillError(f"The description must be one line of 1 to {MAX_DESCRIPTION} characters.")
    if _description(text) == description:
        return text
    lines = text.split("\n")
    line = f"description: {description}"
    place = next((number for number, old in enumerate(lines[:20]) if old.strip().lower().startswith("description:")), None)
    if place is not None:
        lines[place] = line
    elif lines[0].strip() == "---":
        lines.insert(1, line)
    else:
        lines = ["---", line, "---", *lines]
    return "\n".join(lines)


def read_zip(data: bytes, file_name: str = "") -> tuple[str, dict[str, bytes], list[str]]:
    """The name, the files and notes of a skill in a zip. Nothing is written to the disk. Raises SkillError."""
    if len(data) > MAX_ZIP:
        raise SkillError(f"The zip is larger than {MAX_ZIP // 1_000_000} MB.")
    found: dict[str, bytes] = {}
    notes: list[str] = []
    left = MAX_BYTES
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members = [item for item in archive.infolist() if not item.is_dir()]
            for item in members:
                if "\0" in item.orig_filename:
                    raise SkillError("The zip holds a file whose name is damaged.")
            wanted = [item for item in members if not re.search(r"(?i)(?:^|/)(?:__MACOSX/|\.DS_Store$|Thumbs\.db$|desktop\.ini$)", item.filename)]
            if len(wanted) < len(members):
                notes.append("Files that macOS or Windows add by themselves were left out.")
            if len(wanted) > MAX_FILES:
                raise SkillError(f"The zip holds more than {MAX_FILES} files.")
            for item in wanted:
                label, kind = item.filename, stat.S_IFMT(item.external_attr >> 16)
                shown = ascii(label[:80])
                if kind not in (0, stat.S_IFREG) or item.external_attr & 0x400:
                    raise SkillError(f"The zip holds a link or something else that is not a file: {shown}.")
                if item.flag_bits & 1:
                    raise SkillError("The zip is protected with a password.")
                if item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                    raise SkillError("The zip is packed in a way that Buddy does not read.")
                check_label(label)
                if label in found:
                    raise SkillError(f"The zip holds two files with the same name: {shown}.")
                with archive.open(item) as stream:
                    found[label] = stream.read(left + 1)  # what the zip says about the size does not matter
                left -= len(found[label])
                if left < 0:
                    raise SkillError(f"The files in the zip are larger than {MAX_BYTES:,} bytes together.")
    except (zipfile.BadZipFile, zlib.error, NotImplementedError, RuntimeError, ValueError, OverflowError, EOFError, OSError):
        raise SkillError("The zip is damaged, or it is no zip.") from None
    mains = [label for label in found if label.rpartition("/")[2] == MAIN_FILE]
    top = ""
    if MAIN_FILE not in found:
        folders = {label.partition("/")[0] for label in found}
        inner = {label for label in mains if label.count("/") == 1}
        if len(inner) > 1:
            raise SkillError("The zip holds several skills. Import them one by one.")
        if not inner or len(folders) != 1:
            raise SkillError(f"The zip holds no skill: it needs a file {MAIN_FILE}, on its own or in one folder.")
        top = folders.pop()
        found = {label[len(top) + 1:]: content for label, content in found.items()}
    check_files(found)
    name = ""
    for wish in (top, re.split(r"[\\/]", file_name)[-1].rpartition(".")[0]):
        try:
            check_name(wish)
            name = wish
            break
        except SkillError:
            pass
    return name, found, notes


def differences(old: Mapping[str, bytes], new: Mapping[str, bytes]) -> list[FileChange]:
    """What changed between two sets of files, for the user."""
    from .tools import text_diff

    changes = []
    for label in sorted(old.keys() | new.keys(), key=lambda label: (label != MAIN_FILE, label)):
        before, after = old.get(label), new.get(label)
        if before == after:
            continue
        change = "added" if before is None else "removed" if after is None else "changed"
        texts = [_as_text(data) if data is not None else "" for data in (before, after)]
        if None in texts:
            sizes = " to ".join(f"{len(data):,} bytes" for data in (before, after) if data is not None)
            text = f"(not text, {sizes})"
        elif texts[0] == texts[1]:
            text = "(only the kind of line breaks, or an invisible mark at the start, changed)"
        else:
            text = text_diff(*texts)
        changes.append(FileChange(label, change, text))
    return changes


def _as_text(data: bytes) -> str | None:
    try:
        return data.decode("utf-8-sig").replace("\r\n", "\n")
    except UnicodeDecodeError:
        return None


class SkillLibrary:
    def __init__(self, config: Config, store: Store, audit: Any = None) -> None:
        """``audit`` is the log that everybody shares. Only that one knows the keys of connectors."""
        self._config = config
        self._store = store
        self._audit = audit or AuditLog(config)  # only to find and hide keys
        self._lock = threading.RLock()  # for every change, and for every read, so that no half of a change is seen
        self._waiting: dict[str, tuple[float, str, dict[str, bytes]]] = {}  # imports by token
        self._known: dict[str, tuple[Any, SkillInfo, str]] = {}  # for ``fitting``: outline, skill and its words

    @property
    def folder(self) -> Path:
        return paths.data_folder(self._config) / "skills"

    @property
    def _history(self) -> Path:
        return paths.data_folder(self._config) / "skill-history"

    def read(self, name: str) -> dict[str, bytes]:
        """Every file of a skill, approved or not, by its path with forward slashes. Raises SkillError."""
        check_name(name)
        with self._lock:
            return self._read_from(self.folder / name, name)

    def _read_from(self, top: Path, name: str) -> dict[str, bytes]:
        for _ in range(3):
            try:
                return self._read(top, name)
            except FileNotFoundError:
                time.sleep(0.05)  # a file went away between listing and opening: look again from the start
        raise SkillError(f"The files of the skill {name} keep changing, so it cannot be read.")

    def _read(self, top: Path, name: str) -> dict[str, bytes]:
        if paths.is_link(top.parent) or paths.is_link(top):
            raise SkillError(f"The skill {name} is a link, which is not allowed.")
        if not top.is_dir():
            raise SkillError(f"There is no skill named {name}.")
        files: dict[str, bytes] = {}
        total = 0
        folders = [top]
        try:
            while folders:
                folder = folders.pop()
                for entry in sorted(os.scandir(paths.long_form(folder)), key=lambda entry: entry.name):
                    path = folder / entry.name
                    label = path.relative_to(top).as_posix()
                    if paths.is_link(path):
                        raise SkillError(f"The skill {name} contains a link ({_shown(label)}), which is not allowed.")
                    if entry.is_dir(follow_symlinks=False):
                        folders.append(path)
                        continue
                    if len(files) == MAX_FILES:
                        raise SkillError(f"The skill {name} has more than {MAX_FILES} files.")
                    # The name of the opened handle is checked, so a swapped folder cannot redirect this.
                    with paths.open_exact(path) as stream:
                        if os.fstat(stream.fileno()).st_nlink > 1:
                            raise SkillError(f"The skill {name} contains a hard link ({_shown(label)}), which is not allowed.")
                        files[label] = paths.read_limited(stream, path, MAX_BYTES - total)
                    total += len(files[label])
        except PathError as exc:
            raise SkillError(f"The skill {name} cannot be read. {exc}") from None
        except FileNotFoundError:
            raise
        except OSError as exc:
            raise SkillError(f"The skill {name} cannot be read: {exc.strerror}.") from None
        if MAIN_FILE not in files:
            raise SkillError(f"The skill {name} has no {MAIN_FILE}.")
        _text(name, MAIN_FILE, files[MAIN_FILE])
        return files

    def list(self) -> list[SkillInfo]:
        """All skills, usable or not, sorted by name."""
        try:
            with self._lock, os.scandir(self.folder) as entries:
                names = sorted(entry.name for entry in entries
                               if not entry.name.startswith(".") and (entry.is_dir() or paths.is_link(entry.path)))
        except OSError:
            return []
        return [self._info(name) for name in names]

    def get(self, name: str) -> SkillInfo | None:
        return next((info for info in self.list() if info.name == name), None)

    def _info(self, name: str) -> SkillInfo:
        try:
            files = self.read(name)
        except SkillError as exc:
            return SkillInfo(name, "", None, "broken", str(exc))
        now, approved = skill_hash(files), self._store.skill_hash(name)
        state = "new" if approved is None else "approved" if approved == now else "changed"
        text = self._audit.redact(_text(name, MAIN_FILE, files[MAIN_FILE]))  # before the description is cut
        return SkillInfo(name, _description(text), now, state)

    def fitting(self, text: str, limit: int, first: Collection[str] = ()) -> tuple[list[SkillInfo], int]:
        """Approved, unchanged skills for the prompt, and how many there are: ``first``, then those that share the most words with the text.

        This runs before each step, so a skill is read again only if its approval, or the size or time of a file, is
        different. That is enough here: what is shown is the text that was approved, and ``load`` always compares every byte.
        """
        approved, usable = self._store.approved_skills(), []
        known = self._known
        self._known = {name: known[name] for name in approved if name in known}
        words, top = telling_words(text), self.folder
        for name, sha256 in approved.items():
            outline = (sha256, self._outline(top, name))
            if outline[1] is None:
                continue
            if name not in known or known[name][0] != outline:
                info = self._info(name)
                if info.state == "broken":
                    continue  # perhaps only for this moment, so it is not remembered
                self._known[name] = known[name] = (outline, info, f" {name.replace('-', ' ')} | " + " ".join(re.findall(r"\w+", fold(info.description))))
            _, info, own = known[name]
            if info.state != "approved" or info.sha256 != sha256:
                continue
            title = own.partition("|")[0]
            score = sum(3 if f" {word}" in title else f" {word}" in own for word in words)
            usable.append((name not in first, -score, name, info))
        best = [info for *_, info in sorted(usable, key=lambda item: item[:3])[:limit]]
        # Hidden once more, because Buddy may have learned a key since the skill was read.
        return [replace(info, description=self._audit.redact(info.description)) for info in best], len(usable)

    @staticmethod
    def _outline(top: Path, name: str) -> list[tuple[str, int, int]] | None:
        """Path, size and time of every file of a skill. None if there is none, or if it is nothing that could be used."""
        found, folders, count = [], [top / name], 0
        try:
            if not _NAME.fullmatch(name) or paths.is_link(top) or paths.is_link(folders[0]):
                return None
            while folders:
                folder = folders.pop()
                with os.scandir(paths.long_form(folder)) as entries:
                    for entry in entries:
                        info, count = entry.stat(follow_symlinks=False), count + 1
                        if count > MOST_ENTRIES or info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                            return None
                        if stat.S_ISDIR(info.st_mode):
                            folders.append(folder / entry.name)
                        else:
                            found.append((str(folder / entry.name), info.st_size, info.st_mtime_ns))
        except (OSError, PathError):
            return None
        return sorted(found)

    def review(self, name: str) -> tuple[str, dict[str, str]]:
        """The hash and the text of every file, from one read, for a user who decides about the skill."""
        files = self.read(name)
        shown = {}
        for label, data in files.items():
            try:
                shown[label] = data.decode("utf-8")
            except UnicodeDecodeError:
                shown[label] = f"(not text, {len(data):,} bytes)"
        return skill_hash(files), shown

    def load(self, name: str, file: str = MAIN_FILE) -> tuple[str, list[str]]:
        """The text of one file of an approved, unchanged skill, and the names of all its files."""
        return self.load_version(name, file)[:2]

    def load_version(self, name: str, file: str = MAIN_FILE) -> tuple[str, list[str], str]:
        """The same with the hash of the skill, so that files from two versions can be told apart."""
        files = self.read(name)
        approved = self._store.skill_hash(name)
        if approved is None:
            raise SkillError(f"The user has not approved the skill {name}.")
        if approved != skill_hash(files):
            raise SkillError(f"The skill {name} changed after the user approved it. The user must approve it again.")
        if file not in files:
            raise SkillError(f"The skill {name} has no file {file!r}. It has: {_shown(*files)}.")
        return _text(name, file, files[file]), sorted(files), approved

    def state(self, name: str) -> str:
        """Identifies what is there now, in the form that the approval card shows."""
        check_name(name)
        if paths.entry_state(self.folder / name) == ABSENT:
            return ABSENT
        return "sha256:" + skill_hash(self.read(name))

    def save(self, name: str, content: str, expect: str) -> str:
        """Replace the whole skill by this one text of a task, and approve exactly that text.

        Call it only after the user saw ``content`` and approved it. ``expect`` is the ``state`` that the
        user saw. The old files stay in the history. Returns the new hash.
        """
        return self._put(name, main_file(content), None if expect == ABSENT else expect.removeprefix("sha256:"), "task")

    def look_at_fix(self, name: str, file: str, old: str, new: str) -> SkillFix:
        """What the skill would be with ``new`` in place of ``old`` in one file. ``old`` must be there exactly once.

        Only for a skill that is approved and unchanged. Otherwise a yes to this small change would also approve what
        somebody else wrote in the folder.
        """
        files = self.read(name)
        before = skill_hash(files)
        if self._store.skill_hash(name) != before:
            raise SkillError(f"The skill {name} is not approved as it is now, so it cannot be changed. The user has to look at it first.")
        if file not in files:
            raise SkillError(f"The skill {name} has no file {ascii(file[:80])}. It has: {_shown(*files)}.")
        _text(name, file, files[file])
        data = files[file].decode("utf-8")  # with a mark at the start, if there is one, so that it stays
        old, new = old.replace("\r\n", "\n"), new.replace("\r\n", "\n")
        if not old:
            raise SkillError("The old text is empty.")
        if old == new:
            raise SkillError("The old and the new text are the same.")
        if new.count(REDACTED) > old.count(REDACTED):
            raise SkillError(f"The new text contains {REDACTED}, which stands for something that Buddy hides. Leave that part out.")
        # Looked for in the masked text, so that a guess at a hidden key gets the same answer whether it is right or wrong.
        # A place can be found twice, with and without the first half of its line break. It counts once.
        pattern = "\r?\n".join(map(re.escape, old.split("\n")))
        places: dict[int, int] = {}
        for match in re.finditer(f"(?=({pattern}))", self._audit.mask(data)) if MASK not in old else ():
            places.setdefault(match.end(1), match.start(1))
            if len(places) > 1:
                raise SkillError(f"The old text is in {file} more than once. Add surrounding lines to make it unique.")
        if not places:
            raise SkillError(f"The old text was not found in {file}. It must match exactly, spaces included.")
        [(end, start)] = places.items()
        if data.count("\r\n") * 2 > data.count("\n"):
            new = new.replace("\n", "\r\n")
        try:
            made = {**files, file: (data[:start] + new + data[end:]).encode("utf-8")}
        except UnicodeEncodeError:
            raise SkillError("The new text contains something that cannot be saved.") from None
        check_files(made)
        [change] = differences(files, made)
        return SkillFix(before, skill_hash(made), _text(name, file, made[file]), change, made)

    def fix(self, name: str, file: str, old: str, new: str, sha256: str, *, how: str = "task") -> str:
        """Save what ``look_at_fix`` shows, and approve exactly that. Returns the new hash.

        Call it only after the user saw the change and approved it. ``sha256`` is the ``before`` that the user saw. All
        other files stay as they are, and the version before stays in the history. ``how`` is what the history says of the
        new one: "suggested" for a suggestion of Buddy that the user saved.
        """
        with self._lock:
            found = self.look_at_fix(name, file, old, new)
            if found.before != sha256:
                raise SkillError(f"The skill {name} changed after the user looked at it, so nothing was saved.")
            return self._put(name, found.files, sha256, how)

    def approve(self, name: str, sha256: str) -> None:
        """The user approves the version with this hash. Raises SkillError if the folder differs from it."""
        with self._lock:
            files = self.read(name)
            if skill_hash(files) != sha256:
                raise SkillError(f"The skill {name} changed while you were reading it. Look at it again.")
            self._remember(name, files, "found")
            self._store.approve_skill(name, sha256)

    # What only the user does, in the page. ``sha256`` is what the page showed; None means that there is no such skill.

    def ready_made(self) -> list[ReadySkill]:
        """The skills that come with Buddy, by name. One that the user added is a copy, so an upgrade never changes it."""
        with self._lock:
            found = []
            for name, files in self._ready().items():
                text = _text(name, MAIN_FILE, files[MAIN_FILE])
                found.append(ReadySkill(name, _description(text), skill_hash(files), text, paths.entry_state(self.folder / name) != ABSENT))
            return found

    @staticmethod
    def _ready() -> dict[str, dict[str, bytes]]:
        found = {}
        for path in sorted(READY.glob(f"*/{MAIN_FILE}")):
            try:
                found[path.parent.name] = {MAIN_FILE: path.read_bytes()}
            except OSError:
                continue  # a program holds it just now; the others are still there
        return found

    def add_ready(self, name: str, sha256: str) -> str:
        """Add a ready-made skill and approve it. ``sha256`` is the text that the user read. Never replaces a skill."""
        with self._lock:
            files = self._ready().get(name)
            if files is None:
                raise SkillError(f"Buddy has no ready-made skill named {ascii(name[:80])}.")
            if skill_hash(files) != sha256:
                raise SkillError(f"The ready-made skill {name} is another one now, so nothing was added. Look at it again.")
            if paths.entry_state(self.folder / name) != ABSENT:
                raise SkillError(f"There is already a skill named {name}.")
            return self._put(name, files, None, "ready-made")

    def open_for_edit(self, name: str) -> SkillPage:
        files = self.read(name)
        texts = {label: _as_text(data) for label, data in files.items()}
        known = any(self._knows_key_in(label, data) for label, data in files.items())
        return SkillPage(skill_hash(files), _description(texts[MAIN_FILE] or ""), texts,
                         known or any(text and self._audit.redact(text) != text for text in texts.values()), _with_hidden(files), known)

    def _knows_key_in(self, label: str, data: bytes) -> bool:
        """Whether a file, or its name, holds a key that Buddy uses. In what is not text, also with two bytes a letter."""
        text = _as_text(data)
        texts = [label, *([text] if text is not None else [data.decode("latin-1"), *(data[start:].decode("utf-16-le", "replace") for start in (0, 1))])]
        return any(self._audit.mask_secrets(part) != part for part in texts)

    def edit(self, name: str, sha256: str | None, files: Mapping[str, str | None], description: str | None = None,
             new_name: str | None = None, how: str = "edited") -> str:
        """Save what the user wrote, and approve exactly that. ``files`` is the complete new list.

        None instead of a text keeps a file as it is. ``how`` is as in ``fix``. Returns the new hash.
        """
        with self._lock:
            old = self._present(name, sha256) or {}
            fresh: dict[str, bytes] = {}
            for label, text in files.items():
                if text is None or label in old and text == _as_text(old[label]):
                    if label not in old:
                        raise SkillError(f"The skill {name} has no file {ascii(label[:80])} that could be kept.")
                    fresh[label] = old[label]
                else:
                    fresh[label] = _encoded(text)
            if description is not None and MAIN_FILE in fresh:
                text = _text(name, MAIN_FILE, fresh[MAIN_FILE])
                if (changed := with_description(text, description)) != text:
                    fresh[MAIN_FILE] = _encoded(changed)
            return self._put(name, fresh, sha256, how, new_name=new_name)

    def delete(self, name: str, sha256: str | None) -> None:
        """Take a skill away. It stays in the history. ``sha256`` is None for one that is broken; that goes to the trash."""
        check_name(name)
        with self._lock:
            target = self.folder / name
            if sha256 is None:
                self._check_place()
                if paths.entry_state(target) == ABSENT:
                    raise SkillError(f"There is no skill named {name}.")
                try:
                    self.read(name)
                except SkillError:
                    pass
                else:
                    raise SkillError(f"The skill {name} is no longer broken. Look at it again.")
                self._store.revoke_skill(name)
                self._store.forget_skill_uses(name)
                try:
                    paths.move_to_trash(self._config, target, paths.entry_state(target))
                except PathError as exc:
                    raise SkillError(f"The skill {name} was not deleted. {exc}") from None
                return
            files = self._present(name, sha256)
            self._keep(name, files or {})
            with self._set_aside(name, sha256, "deleted"):
                self._store.revoke_skill(name)
            self._store.forget_skill_uses(name)

    def versions(self, name: str) -> list[SkillVersion]:
        """The history of a skill, the newest first. Also for one that was deleted."""
        check_name(name)
        with self._lock:
            found = []
            for version in reversed(self._version_ids(name)):
                try:
                    at, how, files = self._version(name, version)
                except SkillError:
                    continue  # damaged
                found.append(SkillVersion(version, at, how, skill_hash(files), sorted(files), sum(map(len, files.values()))))
            return found

    def difference(self, name: str, older: str, newer: str = "now") -> list[FileChange]:
        """What changed between two versions, or between one and the skill as it is ("now").

        An empty text stands for nothing, so that every file of the other side counts as added.
        """
        check_name(name)
        with self._lock:
            sides = [{} if version == "" else self.read(name) if version == "now" else self._version(name, version)[2]
                     for version in (older, newer)]
        return differences(*sides)

    def take_back(self, name: str, version: str, version_sha256: str, sha256: str | None) -> str:
        """Make an old version, which the user looked at, the present one, and approve it. Returns its hash."""
        check_name(name)
        with self._lock:
            files = self._version(name, version)[2]
            if skill_hash(files) != version_sha256:
                raise SkillError("This is not the version that you looked at. Look at it again.")
            return self._put(name, files, sha256, "taken back")

    def deleted(self) -> list[str]:
        """Names that are only in the history."""
        try:
            with self._lock, os.scandir(self._history) as entries:
                names = [entry.name for entry in entries if _NAME.fullmatch(entry.name) and not paths.is_link(entry.path)]
        except OSError:
            return []
        return sorted(name for name in names if paths.entry_state(self.folder / name) == ABSENT and self._version_ids(name))

    def forget(self, name: str) -> None:
        """Delete the history of a skill for good."""
        check_name(name)
        with self._lock:
            try:
                paths.remove_entry(self._history_of(name))
            except OSError as exc:
                raise SkillError(f"The history of {name} was not deleted: {exc.strerror}.") from None

    def export(self, name: str, without_keys: bool = False) -> tuple[str, bytes]:
        """The skill as a zip: a name for the file, and its content.

        ``without_keys`` puts a remark in place of every key that Buddy uses. What only looks like a key stays.
        """
        files = self.read(name)
        if without_keys:
            files = {label: self._without_keys(label, data) for label, data in files.items()}
        stream = io.BytesIO()
        with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
            for label in sorted(files):
                item = zipfile.ZipInfo(f"{name}/{label}")  # always the same date, so the same skill gives the same zip
                item.compress_type = zipfile.ZIP_DEFLATED
                archive.writestr(item, files[label])
        return f"{name}.zip", stream.getvalue()

    def _without_keys(self, label: str, data: bytes) -> bytes:
        if not self._knows_key_in(label, data):
            return data
        if self._audit.mask_secrets(label) != label:
            raise SkillError("The name of a file in this skill holds a key, so the key cannot be left out. Rename the file first.")
        try:
            return self._audit.mask_secrets(data.decode("utf-8"), KEY_REMOVED).encode("utf-8")
        except UnicodeDecodeError:
            raise SkillError(f"The file {label} holds a key and is not text, so the key cannot be left out. Remove the file first.") from None

    def look_at_import(self, data: bytes, file_name: str = "") -> SkillImport:
        """Check a zip and show what it holds. Nothing is saved before ``save_import``."""
        name, files, notes = read_zip(data, file_name)
        token = secrets.token_hex(16)
        with self._lock:
            now = time.monotonic()
            self._waiting = {key: item for key, item in self._waiting.items() if now - item[0] < WAITING_SECONDS}
            while len(self._waiting) >= MAX_WAITING:
                del self._waiting[next(iter(self._waiting))]
            self._waiting[token] = (now, name, files)
        return SkillImport(token, name, skill_hash(files), {label: _as_text(content) for label, content in files.items()},
                           _with_hidden(files), notes)

    def _import(self, token: str) -> dict[str, bytes]:
        with self._lock:
            item = self._waiting.get(token)
        if item is None or time.monotonic() - item[0] > WAITING_SECONDS:
            raise SkillError("This import is no longer there. Choose the zip again.")
        return item[2]

    def import_difference(self, token: str, name: str) -> tuple[str | None, list[FileChange]]:
        """The hash of the skill that already has this name, or None, and what the import would change in it."""
        files = self._import(token)
        check_name(name)
        with self._lock:
            old = None if paths.entry_state(self.folder / name) == ABSENT else self.read(name)
        return None if old is None else skill_hash(old), differences(old or {}, files)

    def save_import(self, token: str, name: str, sha256: str | None) -> str:
        """Save an import under this name. It is not approved: the user looks at it like at any other new skill."""
        with self._lock:
            made = self._put(name, self._import(token), sha256, "imported", approve=False)
            self._waiting.pop(token, None)
            return made

    # Changes on the disk. The lock is held.

    def _check_place(self) -> None:
        if paths.is_link(self.folder):
            raise SkillError("The folder of the skills is a link, which is not allowed.")

    def _present(self, name: str, sha256: str | None) -> dict[str, bytes] | None:
        """The files of the skill as it is, if it is what the user saw. Raises SkillError if not."""
        check_name(name)
        self._check_place()
        old = None if paths.entry_state(self.folder / name) == ABSENT else self.read(name)
        if (None if old is None else skill_hash(old)) != sha256:
            raise SkillError(f"The skill {name} changed after the user looked at it, so nothing was saved.")
        return old

    def _put(self, name: str, files: Mapping[str, bytes], sha256: str | None, how: str, *, new_name: str | None = None,
             approve: bool = True) -> str:
        """Make these files the skill ``name``, or rename it as well. Returns the hash of the files."""
        final = name if new_name is None else new_name
        check_name(final)
        check_files(files)
        made = skill_hash(files)
        with self._lock:
            old = self._present(name, sha256)
            if final != name and paths.entry_state(self.folder / final) != ABSENT:
                raise SkillError(f"There is already a skill named {final}.")
            if old is not None:
                self._keep(name, old)
            else:
                self._store.forget_skill_uses(name)  # left over from one whose folder was deleted by hand
            if old != files or final != name:
                fresh = self.folder / f".new-{secrets.token_hex(6)}"
                try:
                    _write_files(fresh, files)
                    if old is None:
                        paths.move_entry(fresh, self.folder / final, paths.entry_state(fresh))
                    else:
                        with self._set_aside(name, skill_hash(old), "saved"):
                            paths.move_entry(fresh, self.folder / final, paths.entry_state(fresh))
                except PathError as exc:
                    raise SkillError(f"The skill {name} was not saved. {exc}") from None
                except OSError as exc:
                    raise SkillError(f"The skill {name} was not saved: {exc.strerror}.") from None
                finally:
                    paths.remove_entry(fresh)
            # The hash of what the user saw, not of what is on the disk now.
            if final != name:
                self._store.revoke_skill(final)  # left over from one whose folder was deleted by hand
                self._store.approve_skill(name, made)
                self._store.rename_skill(name, final, made)
                self._move_history(name, final)
            elif approve:
                self._store.approve_skill(name, made)
            elif old != files:
                self._store.revoke_skill(name)  # an old approval must not fit to something that came from outside
            self._remember(final, files, how)
        return made

    @contextmanager
    def _set_aside(self, name: str, sha256: str, done: str) -> Iterator[None]:
        """Move a skill away for the time of the block. It comes back if the block fails, and goes for good if not."""
        target, aside = self.folder / name, self.folder / f".old-{secrets.token_hex(6)}-{name}"
        try:
            paths.move_entry(target, aside, paths.entry_state(target))
        except PathError as exc:
            raise SkillError(f"The skill {name} was not {done}. {exc}") from None
        try:
            # Now that nobody finds it by its name any more: is it still what the user saw?
            if skill_hash(self._read_from(aside, name)) != sha256:
                raise SkillError(f"The skill {name} changed in this moment, so it was not {done}.")
            yield
        except BaseException as exc:
            try:
                paths.move_entry(aside, target, paths.entry_state(aside))
            except PathError:
                raise SkillError(f"The skill {name} was not {done}, and its folder is in use. It comes back when Buddy starts "
                                 "again.") from exc
            raise
        try:
            paths.remove_entry(aside)
        except OSError:
            pass  # some program holds a file of it; the next start clears it away

    def tidy(self) -> None:
        """Clear up after a crash in the middle of a change: a skill that was set aside comes back.

        Only for the Buddy that holds the lock of the data folder. Another one could be in the middle of a change.
        """
        with self._lock:
            self._tidy()

    def _tidy(self) -> None:
        try:
            if paths.is_link(self.folder):
                return
            with os.scandir(self.folder) as entries:
                left = [entry.name for entry in entries if re.match(r"\.(?:new|old)-[0-9a-f]{12}(?:-|$)", entry.name)]
            for entry in left:
                place, name = self.folder / entry, entry[18:]
                if entry.startswith(".new-"):
                    paths.remove_entry(place)
                elif _NAME.fullmatch(name) and paths.entry_state(self.folder / name) == ABSENT:
                    paths.move_entry(place, self.folder / name, paths.entry_state(place))
                else:
                    paths.move_to_trash(self._config, place, paths.entry_state(place))
        except (OSError, PathError):
            pass  # there are no skills yet, or a program holds something; the next start tries again

    # The history

    def _history_of(self, name: str) -> Path:
        place = self._history / name
        if paths.is_link(self._history) or paths.is_link(place):
            raise SkillError("The folder of the history is a link, which is not allowed.")
        return place

    def _version_ids(self, name: str) -> list[str]:
        """The oldest first."""
        try:
            with os.scandir(self._history_of(name)) as entries:
                return sorted(entry.name[:-5] for entry in entries if _VERSION.fullmatch(entry.name[:-5]) and entry.name.endswith(".json"))
        except (OSError, SkillError):
            return []

    def _version(self, name: str, version: str) -> tuple[float, str, dict[str, bytes]]:
        if not _VERSION.fullmatch(version):
            raise SkillError("There is no such version.")
        path = self._history_of(name) / f"{version}.json"
        try:
            with paths.open_exact(path) as stream:
                record = json.loads(paths.read_limited(stream, path, 3 * MAX_BYTES))
            files = {str(label): base64.b64decode(data, validate=True) for label, data in record["files"].items()}
            at, how = float(record["at"]), str(record["how"])
            if skill_hash(files) != record["sha256"] or not 0 <= at < 1e11:
                raise ValueError
        except FileNotFoundError:
            raise SkillError("There is no such version.") from None
        except (OSError, PathError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            raise SkillError("This version is damaged.") from None
        return at, how, files

    def _keep(self, name: str, files: Mapping[str, bytes]) -> None:
        """The present content is about to go, so it must be in the history. Raises SkillError."""
        try:
            self._add_version(name, files, "found")
        except (OSError, PathError) as exc:
            reason = exc.strerror if isinstance(exc, OSError) else exc
            raise SkillError(f"The present version of {name} cannot be kept, so nothing was changed: {reason}.") from None

    def _remember(self, name: str, files: Mapping[str, bytes], how: str) -> None:
        """The new content. If this fails, it still comes into the history before the next change."""
        try:
            self._add_version(name, files, how)
        except (OSError, PathError, SkillError):
            pass

    def _add_version(self, name: str, files: Mapping[str, bytes], how: str) -> None:
        folder, known = self._history_of(name), self._version_ids(name)
        if known:
            try:
                if self._version(name, known[-1])[2] == files:
                    return
            except SkillError:
                pass
        os.makedirs(paths.long_form(folder), exist_ok=True)
        now = time.time()
        number = max(int(now * 1000), int(known[-1][:13]) + 1 if known else 0)  # in order, also when the clock was set back
        fresh, final = folder / f"new-{secrets.token_hex(6)}", folder / f"{number:013}-{secrets.token_hex(4)}.json"
        try:
            with open(paths.long_form(fresh), "x", encoding="ascii") as stream:
                json.dump({"at": now, "how": how, "sha256": skill_hash(dict(files)),
                           "files": {label: base64.b64encode(data).decode() for label, data in files.items()}}, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(paths.long_form(fresh), paths.long_form(final))
        finally:
            paths.remove_entry(fresh)
        self._trim(name)

    def _trim(self, name: str) -> None:
        """Drop the oldest versions above the limits. The newest one of each skill stays."""
        try:
            for version in self._version_ids(name)[:-MAX_VERSIONS]:
                paths.remove_entry(self._history_of(name) / f"{version}.json")
            with os.scandir(self._history) as entries:
                names = [entry.name for entry in entries if _NAME.fullmatch(entry.name)]
            files = [(version, other, os.lstat(paths.long_form(self._history / other / f"{version}.json")).st_size, last)
                     for other in names for ids in [self._version_ids(other)] for version in ids for last in [version == ids[-1]]]
            total = sum(size for _, _, size, _ in files)
            for version, other, size, last in sorted(files):
                if total <= MAX_HISTORY:
                    break
                if not last:
                    paths.remove_entry(self._history / other / f"{version}.json")
                    total -= size
        except (OSError, SkillError):
            pass  # a program holds a file; the next change tries again

    def _move_history(self, name: str, final: str) -> None:
        """Take the history along to the new name. An older one that is there already stays as well."""
        try:
            place = self._history_of(final)
            os.makedirs(paths.long_form(place), exist_ok=True)
            for version in self._version_ids(name):
                os.replace(paths.long_form(self._history_of(name) / f"{version}.json"), paths.long_form(place / f"{version}.json"))
            paths.remove_entry(self._history_of(name))
        except (OSError, SkillError):
            pass  # what could not move stays under the old name, where the page shows it as deleted

    def revoke(self, name: str) -> None:
        with self._lock:  # not in the middle of a change, which would approve the skill again
            self._store.revoke_skill(name)


def _text(name: str, label: str, data: bytes) -> str:
    try:
        return data.decode("utf-8-sig").replace("\r\n", "\n")
    except UnicodeDecodeError:
        raise SkillError(f"The file {_shown(label)} of the skill {name} is not UTF-8 text.") from None


def _description(text: str) -> str:
    """The ``description:`` line of the header, else the first line of prose."""
    lines = [line.strip() for line in text.split("\n")]
    named = next((line for line in lines[:20] if line.lower().startswith("description:")), None)
    if named:
        return named.partition(":")[2].strip()[:200]
    return next((line for line in lines if line and not line.startswith(("#", "---"))), "")[:200]
