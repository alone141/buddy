"""What Buddy's icon beside the clock shows, and which notifications appear. ``tray.py`` only talks to Windows.

A notification says that something happened, and names the task only when the user allowed that: others may see the screen.
"""

from __future__ import annotations

import re
import threading
import time
from typing import TYPE_CHECKING, Any, Callable

from .. import tray
from ..types import TaskStatus

if TYPE_CHECKING:
    from pathlib import Path

    from ..runner import Runner
    from ..store import Store

ICON_KEY = "tray.icon"
WORDS_KEY = "tray.words"
LOOK_EVERY = 5.0  # besides every event
_HIDDEN = re.compile(r"[\x00-\x1f\x7f-\x9f\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b-\u200f\u2028-\u202e\u2060-\u206f\u3164\ufe00-\ufe0f\ufeff\uffa0\ufff0-\uffff\U000e0000-\U000e0fff]")
ENDINGS = {TaskStatus.DONE: "A task is done", TaskStatus.FAILED: "A task failed"}


class Corner:
    def __init__(self, store: "Store", runner: "Runner", audit: Any, *, root: "Path | None", open_page: Callable[[str], None],
                 page_in_front: Callable[[], bool], quit: Callable[[], None], make: Callable[..., Any] = tray.Tray) -> None:
        self.store, self.runner, self.audit, self.root = store, runner, audit, root
        self._open_page, self._in_front, self._quit, self._make = open_page, page_in_front, quit, make
        self._lock = threading.Lock()
        self._icon: Any = None
        self._end: threading.Event | None = None
        self._watcher: threading.Thread | None = None

    # --- the switches -------------------------------------------------------

    def start(self) -> None:
        """At Buddy's start: the icon comes back when the user wants it."""
        if self._wanted(ICON_KEY):
            self._show()

    def close(self) -> None:
        self._hide()

    def switches(self) -> dict[str, bool]:
        return {"icon": self._wanted(ICON_KEY), "words": self._wanted(WORDS_KEY), "startup": tray.startup_on(self.root)}

    def set(self, name: str, on: bool) -> bool:
        """Turn a switch. False when Windows has no place for the icon. Raises tray.StartupError."""
        if name == "startup":
            tray.set_startup(self.root, on)
        elif name == "words":
            self.store.set_setting(WORDS_KEY, True if on else None)
        elif on:
            if not self._show():
                return False
            self.store.set_setting(ICON_KEY, True)
        else:
            self.store.set_setting(ICON_KEY, None)
            self._hide()
        return True

    @property
    def shown(self) -> bool:
        return self._icon is not None

    def _wanted(self, key: str) -> bool:
        return self.store.get_setting(key) is True

    def _show(self) -> bool:
        with self._lock:
            if self._icon is not None:
                return True
            icon = self._make(self.open, self._stop_all, self._ask_to_quit,
                              lambda text: self.audit.note("system", None, action="error", where="tray", error=text))
            if not icon.start():
                return False
            self._icon, self._end = icon, threading.Event()
            self._watcher = threading.Thread(target=self._watch, args=(icon, self._end), name="tray-state", daemon=True)
            self._watcher.start()
            return True

    def _hide(self) -> None:
        with self._lock:
            icon, end, self._icon, self._end = self._icon, self._end, None, None
        if icon is not None:
            end.set()
            icon.close()
            self._watcher.join(2.0)  # the store may close next

    # --- what the user clicks -----------------------------------------------

    def open(self, task_id: str | None) -> None:
        if task_id and task_id.startswith("group "):  # a notification about a whole group
            self._open_page(f"/groups/{task_id[6:]}")
            return
        task = self.store.get_task(task_id) if task_id else None
        place = f"/groups/{task.group_id}" if task is not None and task.group_id else f"/tasks/{task_id}" if task_id else None
        self._open_page(place or ("/needs" if self.store.list_approvals() else "/tasks"))

    def _stop_all(self) -> None:
        # Like the button on the page: stopping comes first, whatever happens to the log.
        try:
            self.runner.stop_all()
        finally:
            self.audit.note("system", None, action="stop_all", by="tray")

    def _ask_to_quit(self) -> None:
        if self.store.list_tasks(status=TaskStatus.RUNNING, limit=1):
            self._open_page("/quit")  # the page asks, because running tasks stop
            return
        self.audit.note("system", None, action="quit", by="tray")
        self._quit()

    # --- what the icon tells ------------------------------------------------

    def _watch(self, icon: Any, end: threading.Event) -> None:
        seen: tuple[set[str], set[str]] | None = None
        problem = None
        while not end.is_set():
            try:
                seq = self.store.last_event_seq()
                seen = self._look(icon, seen)
                problem = None
                until = time.monotonic() + LOOK_EVERY
                while not end.is_set() and time.monotonic() < until and not self.store.wait_for_event(seq, 1.0):
                    pass
                end.wait(0.3)  # a busy task sends many events
            except Exception as error:  # noqa: BLE001 - the icon must not stand still for good because of one bad look
                if end.is_set():
                    return
                if str(error) != problem:
                    problem = str(error)
                    self.audit.note("system", None, action="error", where="tray", error=problem)
                end.wait(LOOK_EVERY)

    def _look(self, icon: Any, seen: tuple[set[str], set[str]] | None) -> tuple[set[str], set[str]]:
        waiting = {item.id: item.task_id for item in self.store.list_approvals()}
        # A group at its limit waits for the user, too. It counts anew each time it gets there.
        full = {f"{group['id']} {group['last']['n'] if group['last'] else 0}": group for group in self.store.groups.overview() if group["state"] == "limit"}
        counts = self.store.count_tasks()
        icon.update(len(waiting) + len(full), counts.get(TaskStatus.RUNNING.value, 0) > 0, self.runner.paused)
        active = {task.id for status in TaskStatus if not status.terminal
                  for task in self.store.list_tasks(status=status, limit=1000, in_group=False) if task.parent_id is None}  # a turn in a group ends often
        if seen is not None and not self._in_front():
            for approval_id in waiting.keys() - seen[0]:
                self._tell(icon, "Buddy needs you", waiting[approval_id])
            for key in full.keys() - seen[0]:
                group = full[key]
                icon.notify("Buddy needs you", (_HIDDEN.sub("", group["title"]) if self._wanted(WORDS_KEY) else "") or "A group has reached its limit.", f"group {group['id']}")
            for task_id in seen[1] - active:
                task = self.store.get_task(task_id)
                if task is not None and task.status in ENDINGS:
                    self._tell(icon, ENDINGS[task.status], task_id)
        return waiting.keys() | full.keys(), active

    def _tell(self, icon: Any, title: str, task_id: str) -> None:
        task = self.store.get_task(task_id) if self._wanted(WORDS_KEY) else None
        words = _HIDDEN.sub("", task.title) if task is not None else ""  # nothing may turn the text around or hide in it
        icon.notify(title, words or "Click to open Buddy.", task_id)
