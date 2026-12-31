"""Workers, the schedule clock, recovery after a crash, and the stop button."""

from __future__ import annotations

import json
import msvcrt
import os
import re
import shutil
import stat
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping

from .learning import KEEP_SECONDS, Learner
from .paths import is_link, long_form
from .record import Record
from .schedule import ScheduleError, next_run
from .triggers import Watcher
from .store import PAUSED_KEY, PAUSED_WHY_KEY, Conflict, Store
from .types import Group, GroupMessage, Message, Schedule, Task, TaskStatus

if TYPE_CHECKING:
    from .audit import AuditLog
    from .config import Config
    from .loop import AgentLoop

IDLE_POLL = 1.0  # another process may queue a task, so workers also look by themselves
SCHEDULE_POLL = 10.0  # short, because the wall clock can jump: sleep, time sync, a new time zone
HOUSEKEEPING = 3600.0
KEEP_EVENTS = 30 * 86400.0
ERROR_PAUSE = 5.0
HAND_WINDOW_SECONDS = 12.0
USAGE_SECONDS = 5.0
TRIGGER_POLL = 5.0
LEARNING_POLL = 15.0
LOG_RETRY = 10.0
CLOCK_JUMP = 3 * 86400.0  # less may be a weekend in hibernation, which not every clock counts
CLOCK_GAP = 7 * 86400.0
CLOCK_DISTRUST = 7 * 86400.0
CLOCK_KEY = "runner.clock"


class AlreadyRunning(RuntimeError):
    """Another Buddy uses this data folder."""


class InstanceLock:
    """One Buddy per data folder. Windows drops the lock when the process ends, however it ends."""

    def __init__(self, data_dir: Path) -> None:
        self.path = Path(data_dir) / "buddy.lock"
        self.info_path = Path(data_dir) / "buddy.running.json"
        self._handle: int | None = None

    @property
    def held(self) -> bool:
        return self._handle is not None

    def acquire(self) -> None:
        if self.held:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOINHERIT)
        try:
            msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
        except OSError:
            os.close(handle)
            raise AlreadyRunning(f"Buddy already runs with the data folder {self.path.parent}.") from None
        self._handle = handle
        self._forget_info()  # left by a Buddy that crashed

    def _forget_info(self) -> None:
        try:
            self.info_path.unlink(missing_ok=True)
        except OSError:
            pass

    def write_info(self, **info: Any) -> None:
        """Tell a second start where the page is. Never put a token in here."""
        temporary = self.info_path.with_suffix(".tmp")
        temporary.write_text(json.dumps({"pid": os.getpid(), **info}), encoding="utf-8")
        os.replace(temporary, self.info_path)

    def read_info(self) -> dict[str, Any]:
        try:
            info = json.loads(self.info_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return info if isinstance(info, dict) else {}

    def release(self) -> None:
        if self._handle is None:
            return
        self._forget_info()
        handle, self._handle = self._handle, None
        try:
            os.lseek(handle, 0, os.SEEK_SET)
            msvcrt.locking(handle, msvcrt.LK_UNLCK, 1)
        finally:
            os.close(handle)


class Runner:
    def __init__(self, config: "Config", store: Store, audit: "AuditLog", loop: "AgentLoop | None",
                 services: dict[str, Any], lock: InstanceLock | None = None) -> None:
        self.config = config
        self.store = store
        # One record for both, so that a problem seen by the loop stops the runner.
        self.audit = loop.audit if isinstance(getattr(loop, "audit", None), Record) else Record.of(audit, store)
        self.retention_days = int(getattr(config.limits, "retention_days", 0))
        self.loop = loop
        self.services = services
        self.lock = lock or InstanceLock(config.data_dir)
        self.on_restart: Callable[[], None] | None = None  # set by the app
        store.groups.on_cancel = self._stop_cancelled
        self.triggers = Watcher(config, store, self.audit, services)
        self._no_looks = threading.Event()  # set to end a look at a web page
        self.triggers.paused = lambda: self._paused
        self.learner = Learner(config, store, self.audit, getattr(loop, "llm", None), services)
        self._no_lessons = threading.Event()  # set to end a look back at finished work: anything else goes first
        self._threads: list[threading.Thread] = []
        self._stopping = threading.Event()
        self._wake = threading.Condition()
        self._signal = 0
        # Held while a worker claims, so that a pause or stop sees every claimed task.
        self._claim_lock = threading.Lock()
        self._active: dict[str, set[threading.Event]] = {}
        self._active_lock = threading.Lock()
        self._paused = bool(store.get_setting(PAUSED_KEY, False))
        self.holding = False  # True while an update waits: running tasks finish, and no new one starts
        self._started_at: float | None = None
        self.update_waits_for: dict[str, Any] | None = None  # set by the app
        self._last_cleaning: float | None = None  # on the steady clock
        self._last_log_try = float("-inf")
        self._clocks: tuple[float, float] | None = None  # wall and steady clock at the last look

    # ------------------------------------------------------------- start and stop

    def start(self) -> None:
        """Take the lock, recover interrupted tasks and start working. Raises AlreadyRunning."""
        if self._threads:
            return
        if self.loop is None:
            raise RuntimeError("Buddy is not set up yet, so it cannot run tasks.")
        self.lock.acquire()
        self._stopping.clear()
        self._paused = bool(self.store.get_setting(PAUSED_KEY, False))
        self._recover()
        self._started_at = time.time()
        self._threads = [threading.Thread(target=self._worker, name=f"worker-{number}", daemon=True)
                         for number in range(max(1, self.config.workers))]
        self._no_looks.clear()
        self._threads.append(threading.Thread(target=self._clock, name="schedules", daemon=True))
        # Pages apart: reading one can take a minute, and files should not wait for that.
        self._threads.append(threading.Thread(target=self._watch, args=(self.triggers.look_at_files,), name="files", daemon=True))
        self._threads.append(threading.Thread(target=self._watch, args=(lambda: self.triggers.look_at_pages(self._no_looks),),
                                              name="pages", daemon=True))
        self._threads.append(threading.Thread(target=self._learn, name="learning", daemon=True))
        for thread in self._threads:
            thread.start()
        self.audit.note("system", None, action="runner_started", workers=self.config.workers, paused=self._paused)

    def _recover(self) -> None:
        self.store.settle_messages()
        self.store.groups.settle()
        self.store.triggers.settle()
        self._wake_parents()
        for task in self.store.recoverable_tasks():
            status = self.store.recover_task(task.id)
            self.audit.note("task", task.id, status=status.value, reason="recovered after an unexpected stop")

    def _wake_parents(self) -> None:
        for task_id in self.store.wake_parents():
            self.audit.note("task", task_id, status="queued", reason="its child tasks had ended and nobody woke it")

    def _find_lost_tasks(self) -> None:
        """A task that counts as running although no worker has it would never move again. None should ever be; this is
        the repair. While the claim lock is held, no task is between the two."""
        with self._claim_lock:
            if self._stopping.is_set():
                return
            with self._active_lock:
                active = set(self._active)
            lost = [task.id for task in self.store.recoverable_tasks() if task.id not in active]
            for task_id in lost:
                status = self.store.recover_task(task_id)
                self.audit.note("task", task_id, status=status.value, reason="nobody worked on it")
        self._wake_parents()
        if lost:
            self.wake()

    def stop(self, timeout: float = 15.0) -> bool:
        """Stop working. Running tasks go back to the queue and continue at the next start.

        Returns False when a worker did not end in time. The lock is then kept until this process ends,
        and the next start treats that worker's call as interrupted.
        """
        with self._claim_lock:
            self._stopping.set()
        self._no_looks.set()
        self._no_lessons.set()
        self._set_cancel(None)
        self.wake()
        end = time.monotonic() + timeout
        for thread in self._threads:
            thread.join(max(0.0, end - time.monotonic()))
        ended = not any(thread.is_alive() for thread in self._threads)
        if self._threads:
            self.audit.note("system", None, action="runner_stopped", clean=ended)
        if ended:
            self._threads = []
            self._started_at = None
            self.lock.release()
        return ended

    def wake(self) -> None:
        """Tell the workers and the clock that there may be work. Call it after queueing a task."""
        with self._wake:
            self._signal += 1
            self._wake.notify_all()

    def _wait(self, seen: int, seconds: float) -> None:
        with self._wake:
            if self._signal == seen and not self._stopping.is_set():
                self._wake.wait(max(0.0, seconds))

    # ------------------------------------------------------------------- control

    def add_message(self, task_id: str, text: str, attachments: Iterable[Mapping[str, Any]] = (), *,
                    key: str | None = None, interrupt: bool = False) -> Message:
        """Give a task a message from the user, whatever the task does now. See ``Store.add_user_message``.

        With ``interrupt``, what the task does right now is stopped, so that it reads the message at once.
        """
        message = self.store.add_user_message(task_id, text, attachments, key=key, urgent=interrupt)
        self.audit.note("message", task_id, action="added", message_id=message.id, characters=len(text),
                        files=len(message.attachments), waits=message.pending, interrupt=interrupt)
        if interrupt and message.pending and self.loop is not None:
            self.loop.interrupt(task_id)
        self.wake()
        return message

    def interrupt(self, task_id: str) -> bool:
        """Have the messages that wait read now. True when a running step was told to stop for it.

        A card stays open, and child tasks go on: the messages are read after them.
        """
        if not self.store.mark_urgent(task_id) or self.loop is None:
            return False
        stopped = self.loop.interrupt(task_id)
        self.audit.note("message", task_id, action="interrupt", stopped_a_step=stopped)
        return stopped

    # A group's own rules are in groups.py. These also log, and wake or stop the workers.

    def post_to_group(self, group_id: str, text: str, to: Iterable[str] | None = None,
                      attachments: Iterable[Mapping[str, Any]] = (), *, key: str | None = None) -> GroupMessage:
        message = self.store.groups.post(group_id, text, to, attachments, key=key)
        self.audit.note("group", None, action="message", group_id=group_id, message=message.n, to=message.to,
                        characters=len(text), files=len(message.attachments))
        self.wake()
        return message

    def continue_group(self, group_id: str) -> Group:
        """The user lets a group go on that reached a limit."""
        group = self.store.groups.go_on(group_id)
        self.audit.note("group", None, action="continued", group_id=group_id)
        self.wake()
        return group

    def stop_group(self, group_id: str) -> None:
        """End all turns of a group. The next message of the user starts it again."""
        tasks = self.store.groups.stop(group_id)
        for task_id in tasks:
            self.cancel(task_id)
        self.audit.note("group", None, action="stopped", group_id=group_id, tasks=tasks)

    def delete_group(self, group_id: str, by: str, expect: int | None = None) -> int:
        """Delete a group with all its messages and work. Returns how many tasks went."""
        return self._deleted(self.store.groups.delete(self.audit, by, group_id, expect))

    def cancel(self, task_id: str) -> list[str]:
        """Cancel a task and its descendants. Returns the affected ids."""
        affected = self.store.request_cancel(task_id)
        self._stop_cancelled(affected)
        if affected:
            self._end_programs(task_id)
        self.audit.note("task", task_id, status="cancel_requested", affected=affected)
        return affected

    def _stop_cancelled(self, affected: list[str]) -> None:
        """The store has cancelled these tasks. Stop what they do right now."""
        for item in affected:
            self._set_cancel(item)
        for item in affected:
            self._let_go(item)
        self.wake()

    def _end_programs(self, task_id: str) -> None:
        """End what a task and all tasks below it left running, those that finished long ago included."""
        self._end_programs_of((task_id, *self.store.descendants(task_id)))

    def _end_programs_of(self, task_ids: Iterable[str]) -> None:
        processes = self.services.get("processes")
        if processes is None:
            return
        for item in task_ids:
            try:
                processes.kill_task(item)
            except Exception as error:
                self._report("task_end", item, error)

    def _let_go(self, task_id: str) -> None:
        """Close the pages of a task that has ended, and end the programs of a cancelled one."""
        try:
            task = self.store.get_task(task_id)
            if task is None or not task.status.terminal:
                return
            browser = self.services.get("browser")
            if browser is not None:
                browser.close_task(task_id)
            if task.status is TaskStatus.CANCELLED:
                self._end_programs(task_id)
        except Exception as error:
            self._report("task_end", task_id, error)

    def stop_all(self) -> list[str]:
        """The stop button: claim nothing more, cancel running tasks, kill every child process.

        Queued and waiting tasks stay as they are. ``resume`` starts claiming again.
        """
        with self._claim_lock:
            self._paused = True
        problems: list[Exception] = []
        cancelled: list[str] = []
        busy = set(self._running_ids())
        # Signals and kills come before anything that writes to disk, so a full disk cannot delay them.
        self._no_looks.set()
        self._no_lessons.set()
        self._set_cancel(None)
        slow = [("The browser window for signing in did not close in time.", self._in_background("browser", "close_hand_window"))]
        self._kill_processes(problems)
        slow.append(("Connectors did not end in time.", self._in_background("connectors", "stop_all")))
        try:
            self.store.set_setting(PAUSED_KEY, True)
            for task_id in self.store.groups.stop_all():  # also those that wait for a card
                cancelled += self.store.request_cancel(task_id)
            busy |= {task.id for task in self.store.list_tasks(TaskStatus.RUNNING, limit=10_000)}
            for task_id in sorted(busy):
                task = self.store.get_task(task_id)
                # QUEUED too: a run that saw the signal before this request has put its task back in the queue.
                if task is not None and task.status in (TaskStatus.RUNNING, TaskStatus.QUEUED):
                    cancelled += self.store.request_cancel(task_id)
        except Exception as error:
            problems.append(error)
        self._set_cancel(None)
        end = time.monotonic() + 2.0
        while time.monotonic() < end and self._running_ids():
            time.sleep(0.05)
        # A tool may have been between its cancel check and starting a process.
        self._kill_processes(problems)
        end = time.monotonic() + HAND_WINDOW_SECONDS
        for late, thread in slow:
            if thread is not None:
                thread.join(max(0.0, end - time.monotonic()))
                if thread.is_alive():
                    problems.append(RuntimeError(late))
        self.audit.note("system", None, action="stop_all", cancelled=cancelled,
                         problems=[str(problem) for problem in problems])
        if problems:
            raise RuntimeError(f"Everything was told to stop, but there was a problem: {problems[0]}") from problems[0]
        return cancelled

    def _in_background(self, service: str, action: str) -> threading.Thread | None:
        """Call something that can take some seconds, such as closing the visible browser window or ending connectors."""
        call = getattr(self.services.get(service), action, None)
        if call is None:
            return None
        thread = threading.Thread(target=call, name=f"{service}-{action}", daemon=True)
        thread.start()
        return thread

    def _kill_processes(self, problems: list[Exception]) -> None:
        processes = self.services.get("processes")
        if processes is None:
            return
        try:
            processes.kill_all()
        except Exception as error:
            problems.append(error)

    def resume(self) -> None:
        """Start claiming tasks again after ``stop_all``."""
        self.store.set_setting(PAUSED_KEY, None)
        self.store.set_setting(PAUSED_WHY_KEY, None)
        with self._claim_lock:
            self._paused = False
            if not self._stopping.is_set():
                self._no_looks.clear()
        self.audit.note("system", None, action="resumed")
        self.wake()

    @property
    def paused(self) -> bool:
        return self._paused

    def alive(self) -> bool:
        """Whether all workers and the schedule clock are running."""
        return bool(self._threads) and all(thread.is_alive() for thread in self._threads)

    def status(self) -> dict[str, Any]:
        counts = self.store.count_tasks()
        return {
            "started": bool(self._threads) and not self._stopping.is_set(),
            "started_at": self._started_at,
            "paused": self._paused,
            "paused_reason": self.store.get_setting(PAUSED_WHY_KEY) if self._paused else None,
            "holding": self.holding,
            "update_waits_for": self.update_waits_for,
            "log_problem": self.audit.problem,
            "workers": self.config.workers,
            "running": self._running_ids(),
            "queued": counts.get("queued", 0),
            "waiting": sum(counts.get(status.value, 0) for status in TaskStatus if status.waiting),
        }

    def _running_ids(self) -> list[str]:
        with self._active_lock:
            return sorted(self._active)

    def _set_cancel(self, task_id: str | None) -> None:
        with self._active_lock:
            chosen = self._active.values() if task_id is None else [self._active.get(task_id, set())]
            for events in chosen:
                for event in events:
                    event.set()

    # ------------------------------------------------------------------- workers

    def _claim(self) -> tuple[Task, threading.Event] | None:
        with self._claim_lock:
            if self._paused or self.holding or self._stopping.is_set() or self.audit.problem:
                return None
            task = self.store.claim_next_task(max(1, self.config.workers))
            if task is None:
                return None
            self._no_lessons.set()
            cancel = threading.Event()
            with self._active_lock:
                # Two entries are possible for a moment: the run that parked the task is still leaving.
                self._active.setdefault(task.id, set()).add(cancel)
            return task, cancel

    def _worker(self) -> None:
        while not self._stopping.is_set():
            seen = self._signal
            try:
                claimed = self._claim()
            except Exception as error:
                self._report("claim", None, error)
                self._stopping.wait(ERROR_PAUSE)
                continue
            if claimed is None:
                self._wait(seen, IDLE_POLL)
                continue
            task, cancel = claimed
            try:
                assert self.loop is not None
                self.loop.run(task, cancel)
            except Exception as error:
                self._report("task", task.id, error)
                self._give_up(task, error)
            finally:
                with self._active_lock:
                    events = self._active.get(task.id, set())
                    events.discard(cancel)
                    if not events:
                        self._active.pop(task.id, None)
            self._let_go(task.id)
            self.wake()  # a finished child may have queued its parent

    def _give_up(self, task: Task, error: Exception) -> None:
        """The loop could not even save its failure. Without this the task would look busy until a restart."""
        self._stopping.wait(ERROR_PAUSE)
        try:
            with self._active_lock:
                shared = len(self._active.get(task.id, set())) > 1
            if not shared:
                self.store.set_task_status(task.id, TaskStatus.FAILED, expect=TaskStatus.RUNNING,
                                           error=self.audit.redact(f"Buddy hit an internal error: {error}"))
        except Exception as second:
            self._report("task", task.id, second)

    def _report(self, where: str, task_id: str | None, error: Exception) -> None:
        self.audit.note("system", task_id, action="error", where=where, error=f"{type(error).__name__}: {error}")

    # ----------------------------------------------------------------- schedules

    def _clock(self) -> None:
        while not self._stopping.is_set():
            seen = self._signal
            pause = SCHEDULE_POLL
            try:
                now = time.time()
                if self.audit.problem and not self._log_works():
                    self._stopping.wait(min(SCHEDULE_POLL, LOG_RETRY, 1.0))
                    continue
                self._find_lost_tasks()
                self._clean_up(now, time.monotonic())
                more = self._index()
                if not self._paused and not self.audit.problem:  # the log may have failed since the first look
                    self._correct_times(now)
                    if self.fire_due(now):
                        self.wake()
                    pause = self._until_next(time.time())
                if more:  # the search index is still being built
                    pause = min(pause, 0.5)
            except Exception as error:
                self._report("schedules", None, error)
                pause = ERROR_PAUSE
            self._wait(seen, pause)

    def _index(self) -> bool:
        """Work on the search index. It can always be made again, so nothing else may wait for it or fail with it."""
        try:
            return self.store.finder.catch_up(1.0)
        except Exception as error:
            self._report("search", None, error)
            return False

    def _watch(self, look: Callable[[], int]) -> None:
        """Look at what the triggers watch, now and then. Not while Buddy is paused, and not while the log does not work."""
        while not self._stopping.wait(TRIGGER_POLL):
            try:
                if not (self._paused or self.holding or self.audit.problem) and look():
                    self.wake()
            except Exception as error:
                self._report("triggers", None, error)
                self._stopping.wait(ERROR_PAUSE)

    def _learn(self) -> None:
        """Look back at finished work while there is nothing else to do. ``_claim``, ``stop_all`` and ``stop`` end that at once."""
        while not self._stopping.wait(LEARNING_POLL):
            with self._claim_lock:
                if self._paused or self.holding or self._stopping.is_set() or self.audit.problem or self._running_ids():
                    continue
                self._no_lessons.clear()
            try:
                self.learner.look(self._no_lessons)
            except Exception as error:
                self._report("learning", None, error)
                self._stopping.wait(ERROR_PAUSE)

    def set_learning(self, on: bool) -> None:
        self.store.set_learning(on)
        if not on:
            self._no_lessons.set()

    def run_trigger(self, trigger_id: str) -> bool:
        """The user wants a trigger's work now, with whatever is new. False while the last one goes on."""
        if self._paused:
            raise Conflict("Buddy is paused. Let it go on first.")
        started = self.triggers.run_now(trigger_id, self._no_looks)
        self.wake()
        return started

    def _log_works(self) -> bool:
        """Try the log again now and then. Until it works no task is claimed and no schedule starts."""
        if time.monotonic() - self._last_log_try < LOG_RETRY:
            return False
        works = self.audit.note("system", None, action="log_works_again")
        self._last_log_try = time.monotonic()
        if works:
            self.wake()
        return works

    def _until_next(self, now: float) -> float:
        coming = [item.next_run_at - now for item in self.store.list_schedules()
                  if item.enabled and item.next_run_at is not None and item.next_run_at > now]
        return min([SCHEDULE_POLL, *coming])

    def fire_due(self, now: float) -> list[Task | GroupMessage]:
        """Start each due schedule once, however many of its times were missed."""
        started = []
        for item in self.store.due_schedules(now):
            if self.audit.problem:
                break  # it stays due until the log works again
            try:
                upcoming = next_run(item.kind, item.spec, now, anchor=item.next_run_at)
            except ScheduleError as error:
                self.store.update_schedule(item.id, enabled=False, next_run_at=None)
                self.audit.note("schedule", None, schedule_id=item.id, action="turned_off", error=str(error))
                continue
            task = self.store.fire_schedule(item.id, upcoming)
            if task is not None:
                self.audit.note("schedule", task.id if isinstance(task, Task) else None, schedule_id=item.id, action="fired",
                                planned=item.next_run_at, next_run_at=upcoming, group_id=item.group_id)
                started.append(task)
        return started

    def _correct_times(self, now: float) -> None:
        """Plan again after the PC's clock or time zone changed. Only times still ahead are touched."""
        for item in self.store.list_schedules():
            if not item.enabled or item.next_run_at is None or item.next_run_at <= now:
                continue
            right = self._planned(item, now)
            if right is not None and abs(right - item.next_run_at) > 1:
                self.store.update_schedule(item.id, next_run_at=right)
                self.audit.note("schedule", None, schedule_id=item.id, action="planned_again",
                                 before=item.next_run_at, next_run_at=right)

    @staticmethod
    def _planned(item: Schedule, now: float) -> float | None:
        try:
            soonest = next_run(item.kind, item.spec, now)
        except ScheduleError:
            return None
        if item.kind == "interval":
            assert item.next_run_at is not None and soonest is not None
            return min(item.next_run_at, soonest)
        return soonest

    def _clean_up(self, now: float, steady: float) -> None:
        """``steady`` is a clock that nobody sets. Nothing old is deleted while the date itself is in doubt."""
        jumped = self._clocks is not None and abs((now - self._clocks[0]) - (steady - self._clocks[1])) > CLOCK_JUMP
        self._clocks = now, steady
        if not jumped and self._last_cleaning is not None and steady - self._last_cleaning < HOUSEKEEPING:
            return
        self._last_cleaning = steady
        seen = self.store.get_setting(CLOCK_KEY) or {}
        last, wait_until = float(seen.get("at", now)), float(seen.get("wait_until", 0.0))
        if jumped or not -HOUSEKEEPING <= now - last <= CLOCK_GAP:
            # A wrong date, a corrected one, or a long pause: they look the same, so wait before believing it.
            wait_until = now + CLOCK_DISTRUST
        self.store.set_setting(CLOCK_KEY, {"at": now, "wait_until": wait_until})
        self.store.purge_sessions()
        if now < wait_until:
            return
        self.store.purge_events(now - KEEP_EVENTS)
        self.store.drop_old_suggestions(now - KEEP_SECONDS)
        self.remove_old_data(now)

    # ------------------------------------------------------------------ old data

    def remove_old_data(self, now: float) -> None:
        """Delete finished tasks, their saved outputs and trash older than ``limits.retention_days``.

        0 days keeps everything. The log, versions, notes, rules, schedules and unfinished work always stay.
        """
        if self.retention_days <= 0:
            return
        before, count = now - self.retention_days * 86400.0, 0
        while gone := self.store.delete_finished_tasks(before):
            self._end_programs_of(gone)
            count += len(gone)
        folder = Path(self.config.data_dir)
        for path in self._entries(folder / "outputs"):
            # Also what an earlier clean-up could not delete because a program held it.
            if re.fullmatch(r"[0-9a-f]{16}", path.name) and self.store.get_task(path.name) is None:
                self._remove(path)
        for path in self._entries(folder / "trash"):
            made = re.fullmatch(r"(\d{8}-\d{6})-[0-9a-f]{8}", path.name)
            if made and time.mktime(time.strptime(made.group(1), "%Y%m%d-%H%M%S")) < before:
                self._remove(path)
        if count:
            self.store.compact()
            self.audit.note("system", None, action="old_tasks_removed", count=count, days=self.retention_days)

    def delete_task(self, task_id: str) -> int:
        """Delete one finished task at the user's wish. Returns how many went, its subtasks included."""
        return self._deleted(self.store.delete_task(task_id))

    def delete_finished_tasks(self, before: float) -> int:
        """Delete every task that ended before a moment, at the user's wish. Files in the trash stay."""
        count = 0
        while gone := self.store.delete_finished_tasks(before):
            count += self._deleted(gone)
        return count

    def _deleted(self, gone: list[str]) -> int:
        self._end_programs_of(gone)  # nobody could find them any more
        for path in self._entries(Path(self.config.data_dir) / "outputs"):
            if path.name in gone:
                self._remove(path)
        self.store.compact()
        return len(gone)

    def _entries(self, folder: Path) -> list[Path]:
        if is_link(folder):  # whatever it leads to is not Buddy's to delete
            self._report("clean_up", None, OSError(f"{folder} is a link, so nothing in it was deleted."))
            return []
        return list(folder.iterdir()) if folder.is_dir() else []

    @staticmethod
    def _remove(path: Path) -> None:
        def make_writable(function: Callable[..., Any], name: str, _error: BaseException) -> None:
            try:
                os.chmod(name, stat.S_IWRITE)
                function(name)
            except OSError:
                pass  # held by a program; the next clean-up tries again

        # The long form reaches paths beyond 260 characters. Links are removed, never followed.
        shutil.rmtree(long_form(path), onexc=make_writable)

    def data_usage(self) -> dict[str, int]:
        """Bytes on disk by kind, for the settings page. Walks the folders, so do not call it often.

        Links are not followed: they lead out, or in circles. After ``USAGE_SECONDS`` it stops, and ``partial`` is 1:
        then it is more than these numbers say.
        """
        folder = Path(self.config.data_dir)
        usage = dict.fromkeys(("database", "outputs", "trash", "audit", "database_copies", "versions", "other"), 0)
        places = {"outputs": "outputs", "trash": "trash", "audit": "audit", "db-copies": "database_copies",
                  "self_edit": "versions"}
        end, todo = time.monotonic() + USAGE_SECONDS, [(long_form(folder), "")]
        while todo:
            place, kind = todo.pop()
            try:
                with os.scandir(place) as entries:
                    for entry in entries:
                        if time.monotonic() >= end:
                            return {**usage, "total": sum(usage.values()), "partial": 1}
                        try:
                            info = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue  # deleted a moment ago
                        if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                            continue
                        own = kind or places.get(entry.name, "database" if entry.name.startswith("buddy.db") else "other")
                        if stat.S_ISDIR(info.st_mode):
                            todo.append((entry.path, own))
                        else:
                            usage[own] += info.st_size
            except OSError:
                continue
        return {**usage, "total": sum(usage.values())}
