"""File tools. Every path goes through ``PathGuard``, and every change is shown to the user as a diff."""

from __future__ import annotations

import codecs
import ctypes
import fnmatch
import itertools
import json
import ntpath
import os
import re
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import paths
from ..audit import MASK
from ..paths import ABSENT, PathError, PathGuard, content_state, entry_state, long_form
from ..types import ApprovalStatus, Risk, RuleOffer, Tool, ToolContext, ToolResult
from . import MARKS, always, card_line, hidden_warning, parameters, text_diff, visible, visible_line

if TYPE_CHECKING:
    from ..config import Config

Check = Callable[[dict[str, Any], ToolContext], object]
Run = Callable[[dict[str, Any], ToolContext], ToolResult]

MAX_FILE_BYTES = 10_000_000
MAX_SEARCH_FILE_BYTES = 5_000_000
MAX_LIST_ENTRIES = 500
MAX_MATCHES = 200
MAX_COUNTED = 10_000
MAX_GLOB_CHARS, MAX_GLOB_PARTS = 500, 50
MAX_REGEX_CHARS = 2_000
SEARCH_SECONDS = 20.0
SKIPPED_FOLDERS = {".git", "node_modules", "__pycache__", ".venv"}

_STATE_LINE = re.compile(r"^Checked state: (absent|(?:sha256|item):[0-9a-f]{64})$", re.MULTILINE)
_BOMS = (
    (codecs.BOM_UTF8, "utf-8"),
    (codecs.BOM_UTF32_LE, "utf-32-le"),  # before UTF-16, whose mark is the start of this one
    (codecs.BOM_UTF32_BE, "utf-32-be"),
    (codecs.BOM_UTF16_LE, "utf-16-le"),
    (codecs.BOM_UTF16_BE, "utf-16-be"),
)
_CONTROL = re.compile(r"[\x00-\x07\x0e-\x1a\x1c-\x1f]")


def guard_for(ctx: ToolContext) -> PathGuard:
    return PathGuard(ctx.config, ctx.workspace)


def _refusal(check: Check) -> Callable[[dict[str, Any], ToolContext], str | None]:
    """A ``forbid`` function: run the check and turn its PathError into the refusal."""
    def forbid(args: dict[str, Any], ctx: ToolContext) -> str | None:
        try:
            check(args, ctx)
        except PathError as exc:
            return str(exc)
        return None
    return forbid


def _reported(run: Run) -> Run:
    """A ``run`` function whose PathError becomes an error result."""
    def reported(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        try:
            return run(args, ctx)
        except PathError as exc:
            return ToolResult(str(exc), is_error=True)
    return reported


# --- What the user saw -------------------------------------------------------


def state_line(state: str) -> str:
    return f"Checked state: {state}"


def approved_state(ctx: ToolContext) -> str | None:
    """The state that the approval card showed, or None when a standing rule allowed the call.

    The card's text is the only thing that the contract keeps between approval and run, so the state is
    a line in it. It stands before the diff, so text from a file cannot come first.
    """
    approval = ctx.store.approval_for_call(ctx.call_id)
    if approval is None or approval.status is not ApprovalStatus.APPROVED:
        return None
    found = _STATE_LINE.search(approval.detail or "")
    if found is None:
        raise PathError("Buddy cannot tell which state of the file was approved, so nothing was changed. "
                        "Look at the file and ask again.")
    return found.group(1)


def _require_approved(ctx: ToolContext, path: Path, state: str) -> None:
    seen = approved_state(ctx)
    if seen is not None and seen != state:
        raise PathError(f"{path} changed after the user approved this, so nothing was done. Look at it again first.")


# --- Text files --------------------------------------------------------------


@dataclass(frozen=True)
class TextFile:
    text: str
    encoding: str
    bom: bytes = b""

    @property
    def newline(self) -> str:
        """The line ending in use: CRLF, LF, mixed, or an empty string when there is no line break."""
        both = self.text.count("\r\n")
        single = self.text.count("\n") - both
        return "mixed" if both and single else "CRLF" if both else "LF" if single else ""

    @property
    def label(self) -> str:
        return self.encoding + (" with byte order mark" if self.bom else "")


def _ansi_encoding() -> str:
    page = ctypes.windll.kernel32.GetACP()
    return "cp1252" if page == 65001 else f"cp{page}"


def decode_text(data: bytes) -> TextFile | None:
    """Decode a text file without losing anything, or None when it is not text."""
    for bom, encoding in _BOMS:
        if data.startswith(bom):
            try:
                return TextFile(data[len(bom):].decode(encoding), encoding, bom)
            except UnicodeDecodeError:
                return None
    if b"\0" in data:
        return None
    try:
        text = data.decode("utf-8")
        return None if len(_CONTROL.findall(text)) * 100 > len(text) else TextFile(text, "utf-8")
    except UnicodeDecodeError:
        pass
    encoding = _ansi_encoding()
    try:
        text = data.decode(encoding)
        if _CONTROL.search(text) or text.encode(encoding) != data:
            return None
        return TextFile(text, encoding)
    except (UnicodeError, LookupError):
        return None


def _encode(text: str, like: TextFile) -> bytes:
    try:
        return like.bom + text.encode(like.encoding)
    except UnicodeEncodeError as exc:
        char = text[exc.start]
        advice = " Use write_file with encoding set to utf-8 to convert the file." if like.encoding != "utf-8" else ""
        raise PathError(f"The character U+{ord(char):04X} cannot be saved in this file's encoding "
                        f"({like.encoding}).{advice}") from None


def _with_newline(text: str, style: str) -> str:
    plain = text.replace("\r\n", "\n")
    return plain.replace("\n", "\r\n") if style == "CRLF" else plain


# --- Reading -----------------------------------------------------------------


def numbered_part(about: str, lines: list[str], args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """The lines from ``start_line`` to ``end_line`` with their numbers, as many as fit in one answer."""
    first = args.get("start_line") or 1
    last = min(args.get("end_line") or len(lines), len(lines))
    if first > len(lines) or first > last:
        raise PathError(f"There are {len(lines):,} lines, so there is nothing from line {first} to {last}.")
    room = max(1000, ctx.config.limits.tool_output_chars - 600)
    shown: list[str] = []
    number = first
    while number <= last and room > 0:
        line = f"{number}\t{lines[number - 1]}"
        if len(line) > room:
            if shown:
                break
            line = line[:room] + f" [... the line goes on, {len(lines[number - 1]):,} characters in all]"
        shown.append(line)
        room -= len(line) + 1
        number += 1
    note = "" if number > last else f"\n[Stopped after line {number - 1} of {last}. Continue with start_line {number}.]"
    return ToolResult(f"{about}\n" + "\n".join(shown) + note)


def _read_file(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    guard = guard_for(ctx)
    path = guard.resolve(args["path"])
    data = guard.read(path, MAX_FILE_BYTES)
    if data is None:
        raise PathError(f"{path} does not exist.")
    file = decode_text(data)
    if file is None:
        raise PathError(f"{path} is not a text file ({len(data):,} bytes).")
    # Redacted as a whole, before anything is cut: a piece of a key is not recognised any more.
    lines = ctx.audit.redact(file.text).replace("\r\n", "\n").split("\n")
    if lines[-1] == "":
        lines.pop()
    about = f"{path} ({len(lines):,} lines, {file.label}" + (f", {file.newline}" if file.newline else "") + ")"
    return numbered_part(about, lines, args, ctx) if lines else ToolResult(f"{about}\nThe file is empty.")


def _size(count: int) -> str:
    if count < 1000:
        return f"{count} bytes"
    return f"{count / 1000:,.0f} kB" if count < 1_000_000 else f"{count / 1_000_000:,.1f} MB"


def _list_folder(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    guard = guard_for(ctx)
    folder = guard.resolve(args.get("path") or ".")
    entries = sorted(paths.folder_entries(folder), key=lambda entry: (not entry.is_folder, entry.name.lower()))
    lines = []
    for entry in entries[:MAX_LIST_ENTRIES]:
        when = f"{datetime.fromtimestamp(max(0.0, entry.modified)):%Y-%m-%d %H:%M}"
        if not guard.permits(folder / entry.name):
            lines.append(f"{entry.name}  (off limits)")
        elif entry.is_link:
            lines.append(f"{entry.name}  (link)")
        elif entry.is_folder:
            lines.append(f"{entry.name}\\  {when}")
        else:
            lines.append(f"{entry.name}  {_size(entry.size)}  {when}")
    text = f"{folder} ({len(entries):,} entries)\n" + "\n".join(lines)
    if len(entries) > MAX_LIST_ENTRIES:
        text += f"\n[{len(entries) - MAX_LIST_ENTRIES:,} more are not shown. Use search_files with a glob.]"
    return ToolResult(ctx.audit.redact(text))


# --- Searching ---------------------------------------------------------------
#
# A regular expression can take years on the wrong text, and Python cannot interrupt it. The matching
# therefore runs in a child process that Buddy ends when the time is up. Buddy itself reads the files and
# removes secrets, so the child, and any pattern that is made to find a key, only ever meets clean text.
# What stays here is bounded: the glob is short and matched without backtracking, and time and cancel are
# checked for every name. A search counts as complete only if every step says so. Anything else is reported as
# cut off, because "nothing found" would make the model believe that nothing exists.

_WORKER = "import sys; sys.path.append(sys.argv[1]); from buddy.tools.files import search_worker; search_worker()"


def _search_files(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    guard = guard_for(ctx)
    base = guard.resolve(args.get("path") or ".")
    if not base.is_dir():
        raise PathError(f"{base} is not a folder.")
    pattern, limit = args.get("regex") or "", min(args.get("max_results") or 100, MAX_MATCHES)
    seconds = min(args.get("timeout_seconds") or SEARCH_SECONDS, max(1.0, ctx.deadline - time.monotonic()))
    deadline = time.monotonic() + seconds
    ended = threading.Event()
    cut: list[str] = []  # why the walk through the files ended before its end: the first reason
    skipped: list[str] = []

    def stopped() -> bool:
        if not cut:
            if ctx.cancel.is_set():
                cut.append("cancel")
            elif time.monotonic() > deadline:
                cut.append("time")
            elif ended.is_set():
                cut.append("ended")
        return bool(cut)

    names = _matching_names(guard, base, glob_matcher(args.get("glob") or "**"), ctx, stopped, skipped)
    if not pattern:
        found = [name for name, _ in itertools.islice(names, limit + 1)]
        if cut == ["cancel"]:
            return _stopped_search()
        return _found(base, "files", found[:limit], limit if len(found) > limit else None,
                      seconds if cut else None, len(skipped))
    all_read = threading.Event()
    feeder: list[threading.Thread] = []

    def feed() -> Iterator[bytes]:
        feeder.append(threading.current_thread())
        yield json.dumps({"regex": pattern, "ignore_case": bool(args.get("ignore_case")),
                          "limit": limit}).encode() + b"\n"
        for name, path in names:
            try:
                data = guard.read(path, MAX_SEARCH_FILE_BYTES)
            except (PathError, OSError):
                data = None
            file = None if data is None else decode_text(data)
            if file is None:
                skipped.append(name)
                continue
            yield json.dumps([name, ctx.audit.redact(file.text)]).encode() + b"\n"
        if not cut:
            all_read.set()
            yield b"null\n"  # the child takes this, and nothing else, as the end of the files

    # -B: the child imports Buddy's code, and a version folder must stay as it was installed.
    argv = [sys.executable, "-I", "-B", "-X", "utf8", "-c", _WORKER, str(Path(__file__).resolve().parents[2])]
    try:
        done = ctx.services["processes"].run(argv, base, timeout=seconds, cancel=ctx.cancel, task_id=ctx.task_id,
                                             stdin=feed(), label="search_files")
    finally:
        ended.set()
        for thread in feeder:
            thread.join(5)  # it looks at ``stopped`` for every name, so this is quick
    if done.cancelled or done.killed or cut == ["cancel"]:
        return _stopped_search()
    found, summary = [], None
    for line in done.output.splitlines():
        try:
            item = json.loads(line)
        except ValueError:
            continue  # the last line may be cut off
        if isinstance(item, list):
            found.append(f"{item[0]}:{item[1]}: {item[2]}")
        elif isinstance(item, dict):
            summary = item
    if summary is not None and "error" in summary:
        return ToolResult(f"The regular expression is not valid: {summary['error']}", is_error=True)
    if done.timed_out or cut == ["time"]:
        return _found(base, "matching lines", found, timeout=seconds, skipped=len(skipped))
    more = summary is not None and summary["more"]
    if summary is None or done.exit_code != 0 or done.truncated or not (more or all_read.is_set()):
        return ToolResult(f"The search ended early, so this is not the whole result. Try it again.\n"
                          f"{done.output[-1000:]}", is_error=True)
    return _found(base, "matching lines", found, limit if more else None, skipped=len(skipped))


def _stopped_search() -> ToolResult:
    return ToolResult("The search was stopped before its end, so its result is not known.", is_error=True)


def _matching_names(guard: PathGuard, base: Path, wanted: Callable[[str], bool], ctx: ToolContext,
                    stopped: Callable[[], bool], skipped: list[str]) -> Iterator[tuple[str, Path]]:
    """The files whose name fits. The name is redacted before the test, so a glob cannot probe for a key either."""
    for path in _walk(guard, base, stopped, skipped):
        name = ctx.audit.redact(ntpath.relpath(path, base))
        if wanted(name):
            yield name, path


def _found(base: Path, what: str, found: list[str], limit: int | None = None, timeout: float | None = None,
           skipped: int = 0) -> ToolResult:
    text = f"{base}: {len(found)} {what}\n" + "\n".join(found)
    if timeout is not None:
        text += (f"\n[Stopped after {timeout:.0f} seconds, so there may be more. "
                 "Use a simpler pattern, a narrower glob or a smaller folder.]")
    elif limit is not None:
        text += f"\n[Stopped at {limit} results. Narrow the search to see the rest.]"
    if skipped:
        what = "file or folder was" if skipped == 1 else "files or folders were"
        text += f"\n[{skipped} {what} skipped: too large, not text, or not readable.]"
    return ToolResult(text, is_error=timeout is not None and not found)


def glob_matcher(pattern: str) -> Callable[[str], bool]:
    """Match a path relative to the search folder. ``**`` spans folders. A plain name matches at any depth.

    The work for one path is at most its number of parts times the length of the pattern times 255.
    """
    if len(pattern) > MAX_GLOB_CHARS:
        raise PathError(f"The glob is too long ({len(pattern):,} characters, at most {MAX_GLOB_CHARS}).")
    parts: list[str] = []
    for part in pattern.replace("\\", "/").split("/"):
        if part not in ("", ".") and not (part == "**" and parts[-1:] == ["**"]):  # "**/**" means "**"
            parts.append(part)
    if len(parts) > MAX_GLOB_PARTS:
        raise PathError(f"The glob has too many parts ({len(parts)}, at most {MAX_GLOB_PARTS}).")
    if len(parts) == 1 and parts[0] != "**":
        parts.insert(0, "**")
    tests = [None if part == "**" else re.compile(fnmatch.translate(part), re.IGNORECASE).match for part in parts]

    def matches(path: str) -> bool:
        # Positions in the pattern that the names so far can have reached. No backtracking.
        reached = {0}
        for index, test in enumerate(tests):
            if test is not None:
                break
            reached.add(index + 1)
        for name in path.replace("\\", "/").split("/"):
            following: set[int] = set()
            for at in reached:
                if at < len(tests) and tests[at] is None:
                    following.add(at)
                elif at < len(tests) and tests[at](name):  # type: ignore[misc]
                    following.add(at + 1)
            for at in sorted(following):
                while at < len(tests) and tests[at] is None:
                    at += 1
                    following.add(at)
            reached = following
        return len(tests) in reached or (bool(tests) and tests[-1] is None and len(tests) - 1 in reached)

    return matches


def _walk(guard: PathGuard, base: Path, stopped: Callable[[], bool], skipped: list[str]) -> Iterator[Path]:
    """Files under ``base``, without following links and without entering places that are off limits.

    ``skipped`` gets the folders that cannot be read.
    """
    folders = [base]
    while folders and not stopped():
        folder = folders.pop()
        try:
            entries = sorted(paths.folder_entries(folder, stopped), key=lambda entry: entry.name.lower())
        except (PathError, OSError):
            if not stopped():
                skipped.append(str(folder))
            continue
        inner = []
        for entry in entries:
            if stopped():
                return
            path = folder / entry.name
            if entry.is_link or not guard.permits(path):
                continue
            if not entry.is_folder:
                yield path
            elif entry.name.lower() not in SKIPPED_FOLDERS:
                inner.append(path)
        folders += reversed(inner)


def search_worker() -> None:
    """The child process: clean text comes in on standard input, one file per line, and matches go out."""
    lines = iter(sys.stdin.buffer.readline, b"")
    request = json.loads(next(lines))
    try:
        regex = re.compile(request["regex"], re.IGNORECASE if request["ignore_case"] else 0)
    except (re.error, RecursionError, OverflowError) as exc:
        print(json.dumps({"error": str(exc)}), flush=True)
        return
    count = 0
    for data in lines:
        file = json.loads(data)
        if file is None:
            print(json.dumps({"more": False}), flush=True)
            return
        name, content = file
        for number, line in enumerate(content.split("\n"), start=1):
            match = regex.search(line)
            if match is None:
                continue
            if count == request["limit"]:
                print(json.dumps({"more": True}), flush=True)
                return
            start = max(0, match.start() - 100)
            text = line[start:start + 300].strip() + ("..." if start + 300 < len(line) else "")
            print(json.dumps([name, number, ("..." if start else "") + text]), flush=True)
            count += 1


# --- Writing and editing -----------------------------------------------------


@dataclass(frozen=True)
class _Change:
    path: Path
    old: bytes | None
    new: bytes
    old_text: str | None  # None when there is no file, or when it is not text
    new_text: str
    notes: tuple[str, ...]


def _plan_write(args: dict[str, Any], ctx: ToolContext) -> _Change:
    guard = guard_for(ctx)
    path = guard.resolve(args["path"])
    old = guard.read(path, MAX_FILE_BYTES)
    content = args["content"]
    before = None if old is None else decode_text(old)
    like = before or TextFile("", "utf-8")
    if args.get("encoding") == "utf-8":
        like = TextFile(like.text, "utf-8")
    style = like.newline
    if style == "mixed":
        style = "CRLF" if like.text.count("\r\n") * 2 > like.text.count("\n") else "LF"
    text = _with_newline(content, style) if style else content
    _keep_secrets(path, before.text if before else "", text, ctx, whole=True)
    result = TextFile(text, like.encoding, like.bom)
    notes = [f"Encoding: {result.label}" + (f", {result.newline} line endings" if result.newline else "")]
    if before is not None and (before.label, before.newline) != (result.label, result.newline):
        notes.append(f"The current file is {before.label}, {before.newline or 'no'} line endings.")
    if old is not None and before is None:
        notes.append(f"The current file is not text ({len(old):,} bytes). All of it is replaced.")
    return _Change(path, old, _encode(text, like), before and before.text, text, tuple(notes))


def _plan_edit(args: dict[str, Any], ctx: ToolContext) -> _Change:
    guard = guard_for(ctx)
    path = guard.resolve(args["path"])
    data = guard.read(path, MAX_FILE_BYTES)
    if data is None:
        raise PathError(f"{path} does not exist. Use write_file to create it.")
    file = decode_text(data)
    if file is None:
        raise PathError(f"{path} is not a text file.")
    old, new = args["old_string"], args["new_string"]
    if not old:
        raise PathError("old_string is empty.")
    # The model sees plain line breaks. Look for the text with the breaks that the file really has.
    styles = [file.newline] if file.newline in ("CRLF", "LF") else ["LF", "CRLF"]
    versions = {_with_newline(old, style): _with_newline(new, style) for style in styles}
    if file.newline == "mixed":
        versions.setdefault(old, new)
    # Looking in the masked text means that a guess at a hidden key gets the same answer whether it is right
    # or wrong, and that the key itself cannot be changed by accident. Positions are the same in both texts.
    masked = ctx.audit.mask(file.text)
    if masked != file.text and any(MASK in version for version in versions):
        versions = {}
    found = [(before, after, _count(masked, before)) for before, after in versions.items()]
    found = [item for item in found if item[2]]
    total = max((item[2] for item in found), default=0) if len(versions) == 1 else sum(item[2] for item in found)
    if not found:
        raise PathError(f"old_string was not found in {path}. It must match exactly, spaces included, and "
                        "without the line numbers that read_file adds.")
    if total > 1:
        raise PathError(f"old_string appears {total} times in {path}. Add surrounding lines to make it unique.")
    before, after, _ = found[0]
    if before == after:
        raise PathError("old_string and new_string are the same.")
    at = masked.index(before)
    text = file.text[:at] + after + file.text[at + len(before):]
    _keep_secrets(path, file.text, text, ctx, whole=False)
    note = f"Encoding: {file.label}" + (f", {file.newline} line endings" if file.newline else "")
    return _Change(path, data, _encode(text, file), file.text, text, (note,))


def _keep_secrets(path: Path, old: str, new: str, ctx: ToolContext, whole: bool) -> None:
    """The model sees a mark in place of a secret. Writing what it saw would destroy the secret for good."""
    hidden = ctx.audit.hidden_parts(old)
    if whole and any(new.count(part) < old.count(part) for part in set(hidden)):
        raise PathError(f"{path} holds a key or token that Buddy hides from you, and this would remove it. Change "
                        "only the other lines, with edit_file.")
    if not hidden and paths.is_inside(path, guard_for(ctx).workshop):
        return  # Buddy's own source contains these marks as ordinary text
    for mark in set(MARKS.findall(new)):
        if new.count(mark) > old.count(mark):
            raise PathError(f"The text contains {mark}, which stands for a secret that Buddy hides. It would be "
                            "written as it is, in place of the secret. Leave that part out.")


def _count(text: str, part: str) -> int:
    """Occurrences, overlapping ones included, up to a few."""
    count, at = 0, text.find(part)
    while at >= 0 and count < 1000:
        count, at = count + 1, text.find(part, at + 1)
    return count


def _change_detail(change: _Change, ctx: ToolContext) -> str:
    action = "Create a new file" if change.old is None else "Change a file"
    return (f"{action}: {visible(str(change.path))}\n"
            + "\n".join(change.notes) + "\n"
            + state_line(content_state(change.old)) + "\n" + kept_line(ctx, change.old)
            + hidden_warning(change.new_text) + "\n"
            + text_diff(change.old_text or "", change.new_text))


_NOT_KEPT = "WARNING: the old version will NOT be kept"


def kept_line(ctx: ToolContext, old: bytes | None) -> str:
    """What becomes of the old version, for the card. Stands right after the state line."""
    if old is None:
        return ""
    problem = paths.keep_problem(ctx.config, len(old))
    if problem:
        return f"{_NOT_KEPT}, because {problem}. This cannot be undone.\n"
    return "The old version is kept in Buddy's trash, and you can put it back.\n"


def _user_knows(ctx: ToolContext, state: str) -> bool:
    """Whether the user approved a card which said that the old version is not kept."""
    approval = ctx.store.approval_for_call(ctx.call_id)
    return approval is not None and approval.status is ApprovalStatus.APPROVED \
        and f"{state_line(state)}\n{_NOT_KEPT}" in approval.detail


def write_kept(ctx: ToolContext, path: Path, old: bytes | None, new: bytes) -> dict[str, Any]:
    """Write a resolved file and keep its old version in the trash. Returns the entry for ``data["files"]``.

    Without room for the old version, this writes only after a card that said so.
    """
    state, after = content_state(old), content_state(new)
    _require_approved(ctx, path, state)
    entry = {"path": str(path), "sha256": after.removeprefix("sha256:")}
    if old is None:
        guard_for(ctx).write(path, new, state)
        return {**entry, "change": "created"}
    try:
        kept = paths.keep_copy(ctx.config, path, old, after, task_id=ctx.task_id, call_id=ctx.call_id)
    except paths.NotKept as exc:
        if not _user_knows(ctx, state):
            raise PathError(f"{path} was not written: its old version cannot be kept, because {exc}. The user has to make "
                            "room, or approve this change on a card.") from None
        guard_for(ctx).write(path, new, state)
        return {**entry, "change": "changed"}
    try:
        guard_for(ctx).write(path, new, state)
    except PathError:
        paths.drop_copy(ctx.config, kept)
        raise
    return {**entry, "change": "changed", "kept": kept}


def _apply(change: _Change, ctx: ToolContext) -> ToolResult:
    if change.old == change.new:
        return ToolResult(f"{change.path} already has exactly this content. Nothing was written.")
    entry = write_kept(ctx, change.path, change.old, change.new)
    verb = "Created" if change.old is None else "Changed"
    lost = "" if change.old is None or "kept" in entry else " The old version was not kept."
    return ToolResult(f"{verb} {change.path} ({len(change.new):,} bytes). {' '.join(change.notes)}{lost}",
                      data={"path": str(change.path), "files": [entry]})


def _change_tool(name: str, description: str, schema: dict[str, Any], verb: str,
                 plan: Callable[[dict[str, Any], ToolContext], _Change]) -> Tool:
    def summary(args: dict[str, Any], ctx: ToolContext) -> str:
        path = guard_for(ctx).resolve(args["path"])
        word = "Create" if entry_state(path) == ABSENT else verb
        return f"{word} {card_line(ctx, str(path), 400)}"

    def offers(args: dict[str, Any], ctx: ToolContext) -> list[RuleOffer]:
        return _folder_offers(name, _RULE_WORDS[name], guard_for(ctx), guard_for(ctx).resolve(args["path"]).parent)

    return Tool(name, description, schema, _reported(lambda args, ctx: _apply(plan(args, ctx), ctx)),
                always(Risk.WRITE), summary, detail=lambda args, ctx: _change_detail(plan(args, ctx), ctx),
                offers=offers, forbid=_refusal(plan))


_RULE_WORDS = {"write_file": "creating and overwriting files", "edit_file": "editing existing files"}


def _folder_offers(tool: str, what: str, guard: PathGuard, folder: Path) -> list[RuleOffer]:
    """The folder itself, and the allowed folder that holds it."""
    roots = [root for root in guard.allowed if paths.is_inside(folder, root)]
    choices = [folder] if roots else []
    if roots and not paths.same_path(roots[0], folder):
        choices.append(roots[0])
    return [RuleOffer(tool, "folder", str(choice), f"Always allow {what} in {visible_line(str(choice), 300)} and its subfolders")
            for choice in choices]


# --- Moving and deleting -----------------------------------------------------


def _kind(path: Path) -> str:
    if paths.is_link(path):
        return "link (what it points to stays)"
    return "folder" if path.is_dir() else "file"


def _contents(path: Path) -> str:
    """What is inside a folder, for the approval card. Bounded, and the same for the same content."""
    if paths.is_link(path):
        return ""
    if not path.is_dir():
        return f"Size: {path.stat().st_size:,} bytes\n"
    names, count, size, seen = [], 0, 0, 0
    for folder, folders, files in os.walk(long_form(path)):
        links = [name for name in folders if paths.is_link(ntpath.join(folder, name))]
        folders[:] = sorted(set(folders) - set(links))  # what a link leads to is not in this folder
        files += links
        seen += 1
        for name in sorted(files):
            seen += 1
            if seen > MAX_COUNTED:
                break
            count += 1
            full = ntpath.join(folder, name)
            try:
                size += os.lstat(full).st_size
            except OSError:
                pass
            if len(names) < 50:
                mark = " (a link; what it leads to stays)" if name in links else ""
                names.append(f"  {visible(ntpath.relpath(full, long_form(path)))}{mark}\n")
        if seen > MAX_COUNTED:  # folders count as well, so that this always ends
            return f"More than {MAX_COUNTED:,} files and folders. The first files:\n" + "".join(names)
    more = f"  ... and {count - len(names):,} more\n" if count > len(names) else ""
    return f"Contains {count:,} files, {size:,} bytes:\n" + "".join(names) + more


def _existing_entry(guard: PathGuard, raw: str) -> Path:
    path = guard.resolve(raw, follow_last=False)
    if entry_state(path) == ABSENT:
        raise PathError(f"{path} does not exist.")
    guard.check_removable(path)
    return path


def _plan_move(args: dict[str, Any], ctx: ToolContext) -> tuple[Path, Path]:
    guard = guard_for(ctx)
    source = _existing_entry(guard, args["source"])
    target = guard.resolve(args["destination"], follow_last=False)
    if paths.same_path(source, target):
        name = ntpath.basename(paths.normalize(args["destination"], guard.workspace))
        if name == source.name:
            raise PathError("The source and the destination are the same.")
        return source, source.with_name(name)  # only the letter case changes
    if entry_state(target) != ABSENT:
        raise PathError(f"{target} already exists. Give the full new name, and nothing is ever overwritten.")
    if paths.is_inside(target, source):
        raise PathError("A folder cannot be moved into itself.")
    return source, target


def _stop_reason(ctx: ToolContext) -> Callable[[], str | None]:
    def reason() -> str | None:
        if ctx.cancel.is_set():
            return "the task was stopped"
        return "the time limit of the task was reached" if time.monotonic() > ctx.deadline else None
    return reason


def _move(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    source, target = _plan_move(args, ctx)
    state = entry_state(source)
    _require_approved(ctx, source, state)
    folder = _is_folder(source)
    guard_for(ctx).move(source, target, state, _stop_reason(ctx))
    return ToolResult(f"Moved {source} to {target}.", data={"files": [
        {"path": str(source), "change": "deleted", **folder}, {"path": str(target), "change": "created", **folder}]})


def _is_folder(path: Path) -> dict[str, bool]:
    return {"folder": True} if path.is_dir() and not paths.is_link(path) else {}


def _move_detail(args: dict[str, Any], ctx: ToolContext) -> str:
    source, target = _plan_move(args, ctx)
    return (f"Move this {_kind(source)}:\n  from {visible(str(source))}\n  to   {visible(str(target))}\n"
            f"{state_line(entry_state(source))}\n{_contents(source)}")


def _move_summary(args: dict[str, Any], ctx: ToolContext) -> str:
    source, target = _plan_move(args, ctx)
    return f"Move {card_line(ctx, str(source), 300)} to {card_line(ctx, str(target), 300)}"


def _move_offers(args: dict[str, Any], ctx: ToolContext) -> list[RuleOffer]:
    source, target = _plan_move(args, ctx)
    try:
        common = Path(ntpath.commonpath([source.parent, target.parent]))
    except ValueError:
        return []
    return _folder_offers("move_path", "moving things", guard_for(ctx), common)


def _plan_delete(args: dict[str, Any], ctx: ToolContext) -> Path:
    return _existing_entry(guard_for(ctx), args["path"])


def _delete(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    source = _plan_delete(args, ctx)
    state = entry_state(source)
    _require_approved(ctx, source, state)
    folder = _is_folder(source)
    target = paths.move_to_trash(ctx.config, source, state, _stop_reason(ctx), task_id=ctx.task_id, call_id=ctx.call_id)
    return ToolResult(f"Moved {source} to Buddy's trash. The user can get it back from {target}.",
                      data={"trash": str(target), "files": [
                          {"path": str(source), "change": "deleted", "kept": target.parents[1].name, **folder}]})


def _delete_detail(args: dict[str, Any], ctx: ToolContext) -> str:
    path = _plan_delete(args, ctx)
    return (f"Move this {_kind(path)} to Buddy's trash, where the user can get it back:\n  {visible(str(path))}\n"
            f"{state_line(entry_state(path))}\n{_contents(path)}")


def tools(config: Config) -> list[Tool]:
    path = {"type": "string", "description": "A full path, or a path relative to the workspace."}
    read = always(Risk.READ)

    def reads(name: str, description: str, schema: dict[str, Any], run: Run, verb: str) -> Tool:
        return Tool(name, description, schema, _reported(run), read,
                    lambda args, ctx: f"{verb} {card_line(ctx, args.get('path') or '.', 300)}",
                    forbid=_refusal(lambda args, ctx: guard_for(ctx).resolve(args.get("path") or ".")))

    return [
        reads("read_file", "Read a text file. Lines come with their number and a tab, which are not part of the file. "
              "Long files come in parts: use start_line and end_line.",
              parameters(("path",), path=path,
                         start_line={"type": "integer", "minimum": 1},
                         end_line={"type": "integer", "minimum": 1}), _read_file, "Read"),
        reads("list_folder", "List the files and folders directly inside a folder. The default is the workspace.",
              parameters(path=path), _list_folder, "List"),
        reads("search_files", "Find files by name, or lines in text files by regular expression (Python syntax, one "
              "line at a time). Links are not followed. " + ", ".join(sorted(SKIPPED_FOLDERS)) + " are skipped.",
              parameters(path=path,
                         glob={"type": "string", "maxLength": MAX_GLOB_CHARS,
                               "description": "For example *.py at any depth, or src/**/*.txt."},
                         regex={"type": "string", "maxLength": MAX_REGEX_CHARS,
                                "description": "Leave out to list matching file names."},
                         ignore_case={"type": "boolean"},
                         max_results={"type": "integer", "minimum": 1, "maximum": MAX_MATCHES},
                         timeout_seconds={"type": "integer", "minimum": 1, "maximum": 120}), _search_files, "Search"),
        _change_tool("write_file", "Create a text file or replace all of its content. An existing file keeps its "
                     "encoding and line endings. Missing folders are created.",
                     parameters(("path", "content"), path=path, content={"type": "string"},
                                encoding={"type": "string", "enum": ["keep", "utf-8"],
                                          "description": "utf-8 converts an older file. The default is keep."}),
                     "Replace", _plan_write),
        _change_tool("edit_file", "Replace one exact piece of text in a file. old_string must appear exactly once.",
                     parameters(("path", "old_string", "new_string"), path=path, old_string={"type": "string"},
                                new_string={"type": "string"}),
                     "Edit", _plan_edit),
        Tool("move_path", "Move or rename a file or folder. destination is the full new name, and must not exist.",
             parameters(("source", "destination"), source=path, destination=path), _reported(_move),
             always(Risk.WRITE), _move_summary, detail=_move_detail, offers=_move_offers, forbid=_refusal(_plan_move)),
        Tool("delete_path", "Move a file or folder to Buddy's trash, where the user can get it back.",
             parameters(("path",), path=path), _reported(_delete), always(Risk.WRITE),
             lambda args, ctx: f"Delete (to Buddy's trash) {card_line(ctx, str(_plan_delete(args, ctx)), 400)}",
             detail=_delete_detail,
             offers=lambda args, ctx: _folder_offers("delete_path", "deleting to Buddy's trash", guard_for(ctx),
                                                     _plan_delete(args, ctx).parent),
             forbid=_refusal(_plan_delete)),
    ]
