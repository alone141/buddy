"""Files in a conversation: what the user sends, and what tasks made or changed.

Nothing here runs or opens a file for its meaning. A file leaves as plain bytes to save, or as text and pictures that
the page draws itself.
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, Callable, Iterable

from .. import context, paths
from .auth import change_list

if TYPE_CHECKING:
    from ..config import Config
    from ..store import Store
    from ..types import Group, Task

MAX_UPLOAD = 50 * 1024 * 1024
MAX_FILES = 20  # in one message
UPLOADS_AT_ONCE = 3
WAIT_FOR_PLACE = 15.0  # seconds, for one more; the page sends two at a time
KEEP_UNSENT = 24 * 3600
UPLOADS_KEY = "web.uploads"  # copies that an upload made within the last day: where they are, and their checksum
SHOWN_TEXT = 200_000
SHOWN_FILES = 300
SHOWN_TRASH = 100
_PART = 256 * 1024

PICTURES = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
DOCUMENTS = {".pdf", ".docx", ".xlsx", ".pptx", ".rtf", ".eml"}


class FileRefused(Exception):
    """``code`` picks the text on the page."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


class TaskFiles:
    def __init__(self, config: "Config", store: "Store", service: Callable[[str], Any]) -> None:
        self.config = config
        self.store = store
        self._service = service
        self._places = threading.BoundedSemaphore(UPLOADS_AT_ONCE)

    def _guard(self, workspace: str | Path | None = None) -> paths.PathGuard:
        return paths.PathGuard(self.config, Path(workspace) if workspace else None)

    # --- sending ------------------------------------------------------------

    def upload(self, workspace: str, name: str, size: int, chunks: Iterable[bytes]) -> dict[str, Any]:
        """Save one file that the user chose into ``buddy-files`` of the folder. It never replaces another one."""
        if size > MAX_UPLOAD:
            raise FileRefused(413, "file_too_big", "A file can be at most 50 MB.")
        if not self._places.acquire(timeout=WAIT_FOR_PLACE):
            raise FileRefused(503, "busy", "Buddy is busy. Try again in a moment.")
        digest, head, count = hashlib.sha256(), b"", 0
        try:
            with paths.new_upload(self._guard(workspace), Path(workspace), name, size) as target:
                for chunk in chunks:
                    target.write(chunk)
                    digest.update(chunk)
                    head = head or chunk[:64]
                    count += len(chunk)
            saved = Path(target.path)  # the name is final only now
        except paths.PathError as error:
            raise FileRefused(400, "file_refused", str(error)) from None
        finally:
            self._places.release()
        entry = {"path": str(saved), "name": saved.name, "size": count, "picture": context.picture_type(head) is not None,
                 "sha256": digest.hexdigest(), "folder": str(workspace), "at": time.time()}
        change_list(self.store, UPLOADS_KEY, lambda items: ([*items, entry], None))
        return self._shown(entry)

    @staticmethod
    def _shown(entry: dict[str, Any]) -> dict[str, Any]:
        return {**{name: entry[name] for name in ("path", "name", "size", "picture", "sha256")},
                "too_big_to_see": bool(entry["picture"]) and entry["size"] > context.MAX_PICTURE_BYTES}

    def _copies(self) -> list[dict[str, Any]]:
        found = self.store.get_setting(UPLOADS_KEY)
        return [item for item in found if isinstance(item, dict)] if isinstance(found, list) else []

    def attachments(self, given: Any, workspace: str) -> list[dict[str, Any]]:
        """What a message brings along. Only copies that an upload made for this folder, and that are still there."""
        if given in (None, []):
            return []
        if not isinstance(given, list) or not all(isinstance(item, str) for item in given):
            raise FileRefused(400, "bad_request", "Buddy could not read that request.")
        if len(given) > MAX_FILES:
            raise FileRefused(400, "too_many_files", f"One message can have at most {MAX_FILES} files.")
        guard = self._guard(workspace)
        known = {item["path"]: item for item in self._copies() if paths.same_path(item["folder"], workspace)}
        chosen = []
        for path in dict.fromkeys(given):
            entry = known.get(path)
            # One that was sent already comes again only when the same message does, and the task may have moved it.
            if entry is None or not (entry.get("sent") or paths.is_upload(guard, Path(workspace), Path(path))):
                raise FileRefused(409, "file_gone", f"{Path(path).name} is no longer there. Choose it again.")
            chosen.append(self._shown(entry))
        return chosen

    def sent(self, attachments: list[dict[str, Any]]) -> None:
        """From now on these files belong to a message, and nothing here removes them. They stay on the list for the
        rest of the day, so that a message that is sent again after a lost reply finds them."""
        gone = {item["path"] for item in attachments}
        if gone:
            change_list(self.store, UPLOADS_KEY, lambda items: (
                [{**item, "sent": True} if item.get("path") in gone else item for item in items], None))

    def still_open(self, given: list[str]) -> list[str]:
        """These copies are in a message that is still being written, so their day starts again. Returns those that are there."""
        wanted, now = set(given), time.time()
        change_list(self.store, UPLOADS_KEY, lambda items: ([{**item, "at": now} if item.get("path") in wanted else item for item in items], None))
        return [item["path"] for item in self._copies() if item["path"] in wanted]

    def discard(self, path: str) -> bool:
        """The user took a file out of the message again."""
        return any(self._remove(item) for item in self._copies() if item["path"] == path and not item.get("sent"))

    def clean(self, now: float | None = None) -> int:
        """Remove copies that never became part of a message, and forget the others."""
        now, removed = time.time() if now is None else now, 0
        for item in self._copies():
            if now - float(item.get("at") or 0) > KEEP_UNSENT:
                if item.get("sent"):
                    self._forget(item)
                else:
                    removed += self._remove(item)
        return removed

    def _forget(self, entry: dict[str, Any]) -> None:
        change_list(self.store, UPLOADS_KEY, lambda items: ([item for item in items if item.get("path") != entry["path"]], None))

    def _remove(self, entry: dict[str, Any]) -> bool:
        """Delete a copy only while it is exactly what the upload wrote. Whatever became of it since is the user's."""
        path, removed = Path(entry["path"]), False
        self._forget(entry)
        try:
            with self._guard(entry["folder"]).open_read(path) as stream:
                same = os.fstat(stream.fileno()).st_size == entry["size"] and _digest(stream) == entry["sha256"]
            if same:
                path.unlink()
                removed = True
                path.parent.rmdir()  # does nothing while other files are in it
        except (OSError, paths.PathError):
            pass
        return removed

    # --- what a task has ----------------------------------------------------

    def _given(self, task: "Task") -> list[dict[str, Any]]:
        """The files that came with the user's messages, read or not."""
        return [{"id": f"{message.id}-{index}", "path": item["path"]}
                for message in [*self.store.messages(task.id, include_archived=True), *self.store.pending_messages(task.id)]
                for index, item in enumerate(message.attachments or [])]

    def listing(self, task: "Task") -> list[dict[str, Any]]:
        """Each file once: first what the steps made or changed, the newest on top, and then what the user gave."""
        made = [{"id": str(item.n), "path": item.path, "change": item.change, "call_id": item.call_id, "folder": item.folder,
                 "can_put_back": item.kept is not None, "at": item.at} for item in reversed(self.store.task_files(task.id))]
        known = {paths.fold(item["path"]) for item in made}
        given = {paths.fold(item["path"]): {**item, "change": "given", "call_id": None, "folder": False, "can_put_back": False, "at": None}
                 for item in self._given(task) if paths.fold(item["path"]) not in known}
        guard, shown = self._guard(task.workspace), []
        for item in [*made, *given.values()][:SHOWN_FILES]:
            path = Path(item["path"])
            size = guard.file_size(path) if item["change"] != "deleted" else None  # never through a link to elsewhere
            shown.append({**item, "name": path.name, "size": size, "kind": _kind(path) if size is not None else "none"})
        return shown

    def given_to(self, group: "Group", given: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Files that came with messages to a group, as ``listing`` shows them."""
        guard, shown = self._guard(group.folder), []
        for item in {paths.fold(item["path"]): item for item in given}.values():
            path = Path(item["path"])
            size = guard.file_size(path)
            shown.append({**item, "change": "given", "call_id": None, "folder": False, "can_put_back": False, "at": None, "name": path.name, "size": size,
                          "kind": _kind(path) if size is not None else "none"})
        return shown

    def _recorded(self, task: "Task | Group", file_id: str, given: list[dict[str, Any]] | None = None) -> tuple[Path, Any]:
        """Where a recorded file is, and what the core knows about the step that made or changed it. A group has only what was given."""
        if given is not None:
            found = next((item for item in given if item["id"] == file_id), None)
            if found is None:
                raise FileRefused(404, "gone", "This file is not part of the group any more.")
            return Path(found["path"]), None
        if file_id.isdigit():
            found = self.store.task_file(task.id, int(file_id))
            if found is not None:
                return Path(found.path), found
        for item in self._given(task):
            if item["id"] == file_id:
                return Path(item["path"]), None
        raise FileRefused(404, "gone", "This file is not part of the task any more.")

    def open(self, task: "Task | Group", file_id: str, given: list[dict[str, Any]] | None = None) -> tuple[BinaryIO, int, Path]:
        """A recorded file, checked again now: it must still lie in an allowed folder, and be no link to elsewhere."""
        path, _ = self._recorded(task, file_id, given)
        try:
            stream = self._guard(_folder(task)).open_read(path)
        except FileNotFoundError:
            raise FileRefused(404, "file_missing", "This file is not there any more.") from None
        except (OSError, paths.PathError) as error:
            raise FileRefused(403, "file_refused", str(error)) from None
        return stream, os.fstat(stream.fileno()).st_size, path

    def preview(self, task: "Task | Group", file_id: str, given: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        """Text to show, or the word that the page may draw the bytes as a picture. HTML and SVG are text like any other."""
        stream, size, path = self.open(task, file_id, given)
        with stream:
            head = stream.read(SHOWN_TEXT * 4 + 1)
        if context.picture_type(head) is not None:
            return {"kind": "picture", "size": size}
        if path.suffix.lower() in DOCUMENTS:
            from .. import documents

            try:
                text = documents.preview(self._guard(_folder(task)), self._service("processes"), path, limit=SHOWN_TEXT)
            except (documents.DocumentError, paths.PathError) as error:
                raise FileRefused(409, "no_preview", str(error)) from None
            return {"kind": "document", "size": size, "text": text, "cut": text.endswith("\n[...]")}
        text = _as_text(head, whole=size <= len(head))
        if text is None:
            return {"kind": "none", "size": size}
        return {"kind": "text", "size": size, "text": text[:SHOWN_TEXT], "cut": size > len(head) or len(text) > SHOWN_TEXT}

    def path_of(self, task: "Task", file_id: str) -> Path:
        stream, _, path = self.open(task, file_id)
        stream.close()
        return path

    def put_back(self, task: "Task", file_id: str, force: bool) -> Path:
        """Bring back what a step replaced or deleted. Refuses first when the file was changed since."""
        _, found = self._recorded(task, file_id)
        if found is None or found.kept is None:
            raise FileRefused(409, "nothing_kept", "Buddy has no older copy of this file.")
        return self.put_back_entry(found.kept, force, "absent" if found.change == "deleted" else found.sha256)

    def put_back_entry(self, kept: str, force: bool, left: str | None = None) -> Path:
        try:
            return paths.put_back(self.config, kept, force=force, left=left)
        except paths.Changed as error:
            raise FileRefused(409, "file_changed", str(error)) from None
        except paths.PathError as error:
            raise FileRefused(409, "not_put_back", str(error)) from None

    def trash(self, before: str = "") -> dict[str, Any]:
        """A page of the trash, the newest first. ``before`` is the last entry of the page before this one."""
        ids = paths.trash_ids(self.config)
        rest = [item for item in ids if item < before] if before else ids
        found = paths.trash_entries(self.config, ids=rest[:SHOWN_TRASH])
        return {"count": len(ids), "more": len(rest) > SHOWN_TRASH, "last": rest[:SHOWN_TRASH][-1] if rest else "", "entries": [
            {"id": item.id, "original": item.original, "name": Path(item.original).name, "place": str(Path(item.original).parent) if item.original else "",
             "change": item.change, "kept_at": item.kept_at, "size": item.size, "folder": item.folder} for item in found.entries]}

    def delete_trash(self, ids: list[str]) -> tuple[int, int]:
        return paths.delete_trash(self.config, ids)

    def empty_trash(self, newest: str) -> tuple[int, int]:
        """Everything up to the newest entry that the user saw. What came in later stays."""
        return paths.delete_trash(self.config, [item for item in paths.trash_ids(self.config) if item <= newest])

    # --- pictures and full outputs of steps ---------------------------------

    def kept_output(self, task: "Task", call_id: str, picture: int | None = None) -> tuple[BinaryIO, int, Path]:
        """A picture or the whole output that Buddy kept for a step. Only from the task's own folder of outputs."""
        record = self.store.call_records(task.id).get(call_id)
        names = [] if record is None else record.images if picture is not None else [record.output] if record.output else []
        folder, index = paths.data_folder(self.config) / "outputs" / task.id, picture or 0
        path = folder / Path(names[index]).name if index < len(names) else None  # the name alone never leads elsewhere
        if path is None or paths.is_link(path) or not path.is_file():
            raise FileRefused(404, "gone", "This is no longer kept.")
        stream = path.open("rb")
        return stream, os.fstat(stream.fileno()).st_size, path


def _folder(source: "Task | Group") -> str:
    return getattr(source, "workspace", None) or source.folder


def _digest(stream: BinaryIO) -> str:
    digest = hashlib.sha256()
    while part := stream.read(_PART):
        digest.update(part)
    return digest.hexdigest()


def _kind(path: Path) -> str:
    suffix = path.suffix.lower()
    return "picture" if suffix in PICTURES else "document" if suffix in DOCUMENTS else "file"


def _as_text(data: bytes, whole: bool) -> str | None:
    """The content as text, or None for something that is not text."""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data[: len(data) // 2 * 2].decode("utf-16", "replace")
    if b"\0" in data:
        return None
    try:
        return data.decode("utf-8-sig") if whole else data.decode("utf-8-sig", "ignore")
    except UnicodeDecodeError:
        return data.decode("mbcs" if os.name == "nt" else "latin-1", "replace")
