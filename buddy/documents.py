"""Reads documents of other programs as text, in a child process that has little time and little memory."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import sys
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .document_readers import MAX_PICTURE, MAX_TEXT, DocumentError
from .paths import PathError, PathGuard
from .processes import ProcessError, ProcessManager, ProcessResult

if TYPE_CHECKING:
    from .config import Config

__all__ = ["Document", "DocumentError", "PagePicture", "preview", "read_document", "read_pictures"]

MAX_FILE_BYTES = 50_000_000
MAX_SECONDS = 60.0
MAX_MEMORY = 1_000_000_000
READERS_AT_ONCE = 2  # each may take a gigabyte and a processor
_KEEP = 4
_WORKER = "import sys; sys.path += sys.argv[1:]; from buddy.document_readers import child; child()"


@dataclass(frozen=True)
class Document:
    text: str  # already redacted
    kind: str
    notes: tuple[str, ...]
    without_text: int = 0  # pages of a PDF


@dataclass(frozen=True)
class PagePicture:
    page: int
    data: bytes  # JPEG or PNG; empty when there is a problem
    turn: int = 0  # degrees to the right, until it stands upright
    note: str = ""
    problem: str = ""


# Reading on in a long document would parse it again for every part, so the last few results stay here.
_recent: OrderedDict[tuple[object, ...], Document] = OrderedDict()
_recent_lock = threading.Lock()
_places = threading.BoundedSemaphore(READERS_AT_ONCE)


def _import_folders() -> list[str]:
    """Where the child finds Buddy, and pypdf if there is one. The child ignores the current folder and PYTHONPATH."""
    folders = [str(Path(__file__).resolve().parents[1])]
    try:
        found = importlib.util.find_spec("pypdf")
    except (ImportError, ValueError):
        found = None
    if found is not None and found.origin:
        folders.append(str(Path(found.origin).parents[1]))
    return folders


def read_document(guard: PathGuard, processes: ProcessManager, path: Path, *, config: Config | None = None,
                  cancel: threading.Event | None = None, seconds: float = MAX_SECONDS,
                  task_id: str | None = None) -> Document:
    """The text of a resolved document. Raises DocumentError or PathError."""
    data = guard.read(path, MAX_FILE_BYTES)
    if data is None:
        raise PathError(f"{path} does not exist.")
    folders = _import_folders()
    key = (hashlib.sha256(data).digest(), path.name, tuple(folders), config.key_fingerprint() if config else None)
    if config is not None:
        with _recent_lock:
            if key in _recent:
                _recent.move_to_end(key)
                return _recent[key]
    document, complete = _parse(_Run(processes, data, folders, cancel, seconds, task_id), path)
    if config is not None and complete:
        with _recent_lock:
            _recent[key] = document
            while len(_recent) > _KEEP:
                _recent.popitem(last=False)
    return document


def read_pictures(guard: PathGuard, processes: ProcessManager, path: Path, first: int, count: int, *,
                  cancel: threading.Event | None = None, seconds: float = MAX_SECONDS,
                  task_id: str | None = None) -> tuple[int, list[PagePicture]]:
    """The pages of a scanned PDF as pictures, and how many pages it has. Raises DocumentError or PathError."""
    data = guard.read(path, MAX_FILE_BYTES)
    if data is None:
        raise PathError(f"{path} does not exist.")
    items, end, done = _Run(processes, data, _import_folders(), cancel, seconds, task_id).go(
        {"pictures": [first, count]}, count * 2 * MAX_PICTURE)
    parts: dict[int, list[str]] = {}
    found = []
    for item in items:
        page = item.get("page")
        if not isinstance(page, int):
            continue
        if "part" in item:
            parts.setdefault(page, []).append(str(item["part"]))
        elif "problem" in item:
            found.append(PagePicture(page, b"", problem=str(item["problem"])))
        else:
            picture = b"".join(map(base64.b64decode, parts.pop(page, [])))
            if hashlib.sha256(picture).hexdigest() != item.get("sha256"):  # the output of programs is searched for keys on its way
                found.append(PagePicture(page, b"", problem="its picture did not arrive whole"))
            else:
                found.append(PagePicture(page, picture, int(str(item.get("turn", 0))), str(item.get("note", ""))))
    if not end.get("done"):
        reason = f"there was no time left after {done.seconds:.0f} seconds" if done.timed_out else "the reader ended early, perhaps for want of memory"
        if not found:
            raise DocumentError(f"The pages could not be shown: {reason}.")
        found.append(PagePicture(found[-1].page + 1, b"", problem=reason))  # what is ready still counts
    return int(str(end.get("pages", 0))), found


class _Run:
    """One run of the child process. It waits for a place first."""

    def __init__(self, processes: ProcessManager, data: bytes, folders: list[str], cancel: threading.Event | None,
                 seconds: float, task_id: str | None) -> None:
        self._processes, self._data, self._folders = processes, data, folders
        self._cancel, self._task_id = cancel, task_id
        self.seconds = seconds

    def go(self, task: dict[str, object], output_limit: int) -> tuple[list[dict[str, object]], dict[str, object], ProcessResult]:
        """What the child sent, its last word, and how it ended. Raises DocumentError."""
        processes, cancel = self._processes, self._cancel
        end, stops = time.monotonic() + self.seconds, processes.stops
        while not _places.acquire(timeout=0.1):
            if cancel is not None and cancel.is_set() or processes.stops != stops:
                raise DocumentError("Reading the document was stopped.")
            if time.monotonic() > end:
                raise DocumentError("Buddy is still reading other documents. Try again in a moment.")
        try:
            if processes.stops != stops:
                raise DocumentError("Reading the document was stopped.")
            self.seconds = max(1.0, min(end - time.monotonic(), MAX_SECONDS))
            # -B: the child imports Buddy's code, and a version folder must stay as it was installed.
            argv = [sys.executable, "-I", "-B", "-X", "utf8", "-c", _WORKER, *self._folders]
            # The folder only has to exist. The child never uses it.
            done = processes.run(argv, self._folders[0], timeout=self.seconds, cancel=cancel, task_id=self._task_id,
                                 stdin=iter((json.dumps(task).encode() + b"\n", self._data)), label="read_document",
                                 memory=MAX_MEMORY, output_limit=output_limit)
        except ProcessError as exc:
            raise DocumentError(f"The document could not be read: {exc}") from None
        finally:
            _places.release()
        if done.cancelled or done.killed:
            raise DocumentError("Reading the document was stopped.")
        items: list[dict[str, object]] = []
        last: dict[str, object] = {}
        for line in done.output.split("\n"):
            try:
                item = json.loads(line)
            except ValueError:
                continue  # a warning of a library, or a line that was cut off
            if isinstance(item, dict):
                if "done" in item or "error" in item:
                    last = item
                else:
                    items.append(item)
        if "error" in last:
            raise DocumentError(str(last["error"]))
        return items, last, done


def _parse(run: _Run, path: Path) -> tuple[Document, bool]:
    items, end, done = run.go({"name": path.name}, 8 * MAX_TEXT)
    text = "".join(str(item["text"]) for item in items if "text" in item)
    seconds = run.seconds
    if done.timed_out:
        if not text:
            raise DocumentError(f"The document could not be read within {seconds:.0f} seconds.")
        return Document(text, "document", (f"Reading stopped after {seconds:.0f} seconds. The rest is missing.",)), False
    if not end.get("done") or done.truncated:
        raise DocumentError("The document could not be read: the reader ended early. It is damaged, or needs more memory "
                            "than Buddy allows for one document.")
    notes = end.get("notes")
    return Document(text, str(end.get("kind")), tuple(map(str, notes)) if isinstance(notes, list) else (),
                    int(str(end.get("without_text", 0)))), True


def preview(guard: PathGuard, processes: ProcessManager, path: Path, limit: int = 20_000) -> str:
    """The beginning of a document as plain text, for the page. Raises DocumentError or PathError."""
    try:
        document = read_document(guard, processes, path, seconds=30.0)
    except FileNotFoundError:
        raise PathError(f"{path} no longer exists.") from None
    text = document.text.strip("\n")
    if len(text) > limit:
        text = text[:limit] + "\n[...]"
    return "\n".join([*(f"[{note}]" for note in document.notes), text])
