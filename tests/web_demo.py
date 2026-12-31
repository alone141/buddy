"""Shows Buddy's page with made-up data, without a model: ``py -3.13 tests/web_demo.py``.

It uses a temporary data folder and a free port on 127.0.0.1, opens no browser window, and
removes everything when it ends. All names, paths and texts here are invented.
"""

from __future__ import annotations

import argparse
import json
import secrets
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time
import zlib
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from buddy.audit import AuditLog
from buddy.config import Config, load_config, write_config
from buddy.policy import prefix_value
from buddy.probe import ProbeItem
from buddy.processes import ProcessInfo
from buddy.runner import Runner
from buddy.selfedit import full_diff
from buddy.skills import SkillLibrary
from buddy.record import Record
from buddy.store import Store
from buddy.types import (CAPABILITIES, ApprovalKind, ApprovalStatus, CallState, Risk, RuleOffer, Task, TaskStatus,
                         ToolCallRequest)
from buddy.tools.browser_parts.errors import BrowserError
from buddy.tools.browser_parts.teaching import Lesson
from buddy.web.auth import SETUP_KEY
from buddy.web.server import WebServer, create_server

PASSWORD = secrets.token_urlsafe(12)  # made up for this run only, for tests of the optional password

REPORT = """I went through the 214 files. This is what I found:

| Year | Files | Size |
|:-----|------:|-----:|
| 2024 | 61 | 118 MB |
| 2025 | 97 | 204 MB |
| 2026 | 56 | 87 MB |

**Two things to decide first:**

1. `scans/IMG_0381.pdf` and `scans/IMG_0381 (1).pdf` are identical. I would keep one.
2. Nine files have no date in their name. I would use the date they were last changed.

Nothing has been moved yet. Shall I sort them into one folder per year?"""

DIFF = """--- C:\\Work\\garden\\watering.py
+++ C:\\Work\\garden\\watering.py
@@ -12,9 +12,12 @@
 def minutes_for(bed, forecast):
     base = bed.minutes
-    if forecast.rain_mm > 2:
-        return 0
-    return base
+    # Less water after light rain, none after heavy rain.
+    if forecast.rain_mm >= 8:
+        return 0
+    share = 1 - forecast.rain_mm / 8
+    return round(base * share)
 
 
 def plan(beds, forecast):
"""

COMMAND = """robocopy "C:\\Work\\reports" "D:\\Archive\\reports-2026" /E /COPY:DAT /R:2 /W:5
  /XD "C:\\Work\\reports\\drafts"
  /LOG:"C:\\Work\\logs\\archive.log\""""


# Folders on a real PC are deep. Short sample paths once hid that a long one pushed a button out of the window.
WORK = r"C:\Users\Public\Documents\Garden and buildings team\Shared working files 2026"


def at(text: str) -> str:
    """The same text with the long folder in place of the short one."""
    return text.replace("C:\\Work", WORK)


DIFF, COMMAND = at(DIFF), at(COMMAND)


class DemoProcesses:
    """Stands in for ProcessManager, so that the demo starts no real program."""

    def __init__(self) -> None:
        now = time.time()
        self.items = {
            "p1": ProcessInfo("p1", "python -m http.server 9000 --bind 127.0.0.1", r"C:\Work\garden", 4120, None, True,
                              True, None, now - 1500, None),
            "p2": ProcessInfo("p2", r"C:\Work\tools\resize.exe --width 1600 photos", r"C:\Work", 5236, None, True,
                              False, 0, now - 5400, now - 5210)}

    def list(self) -> list[ProcessInfo]:
        return list(self.items.values())

    def get(self, process_id: str) -> ProcessInfo | None:
        return self.items.get(process_id)

    def read(self, process_id: str, offset: int = 0, limit: int | None = None) -> tuple[str, int]:
        text = "Serving HTTP on 127.0.0.1 port 9000\n127.0.0.1 - GET /index.html 200\n127.0.0.1 - GET /beds.json 200\n"
        return text, len(text)

    def kill(self, process_id: str) -> bool:
        info = self.items.get(process_id)
        if info is None or not info.running:
            return False
        self.items[process_id] = ProcessInfo(info.id, info.command, info.cwd, info.pid, info.task_id, True, False, 1,
                                             info.started_at, time.time())
        return True

    def kill_all(self) -> int:
        return sum(self.kill(name) for name in list(self.items))


class DemoBrowser:
    """Stands in for BrowserService and its one visible window. No browser starts."""

    def __init__(self) -> None:
        now = time.time()
        self.saved = [{"host": "wiki.example", "saved_at": now - 86400 * 3, "last_used_at": now - 7200, "run_out": False, "readable": True, "name": "ada"},
                      {"host": "shop.example", "saved_at": now - 86400 * 40, "last_used_at": None, "run_out": True, "readable": True, "name": None}]
        self.logins: dict[str, dict[str, Any]] = {}  # by task: the pop-up that it waits for
        self.entered: list[tuple[str, ...]] = []
        self.window: dict[str, Any] | None = None
        self.pages: set[str] = set()  # tasks that have a page open
        self.closed: list[str] = []
        self.lesson: Lesson | None = None  # the real one, with steps that nobody did

    def _open(self, kind: str, host: str, task_id: str | None) -> None:
        if self.window is not None:
            raise BrowserError("Another window is open already.")
        now = time.time()
        self.window = {"kind": kind, "host": host, "task_id": task_id, "state": "open", "closed": False, "problem": None,
                       "since": now, "ends_at": now + 900, "blocked": []}

    def signins(self) -> list[dict[str, Any]]:
        return list(self.saved)

    def begin_signin(self, address: str) -> None:
        host = urlsplit(address).hostname
        if not address.startswith("https://") or not host:
            raise BrowserError("That is not a web address.")
        self._open("signin", host, None)

    def begin_teaching(self, address: str, use_sign_in: bool = False) -> None:
        host = urlsplit(address if "://" in address else f"https://{address}").hostname or ""
        if "." not in host:
            raise BrowserError("That is not a web address.")
        if use_sign_in and not any(item["host"] == host for item in self.saved):
            raise BrowserError(f"There is no lasting sign-in for {host}.")
        self._open("teaching", host, None)
        self.lesson = Lesson(lambda text: text)
        self.lesson.page(f"https://{host}/orders?name=Ada", "Orders")
        for told in ({"do": "click", "kind": "button", "label": "New order", "under": "Orders"},
                     {"do": "type", "kind": "text field", "label": "Customer", "text": "Ada Lovelace", "hints": {}},
                     {"do": "choose", "kind": "list", "label": "Delivery", "text": "Next week", "hints": {}},
                     {"do": "type", "kind": "text field", "label": "Access code", "text": None, "hints": {}},
                     {"do": "click", "kind": "link", "label": "Invoices 20261230"},
                     {"do": "click", "kind": "button", "label": "Save as draft\u202e"}):
            self.lesson.event(told, False)

    def teaching_steps(self) -> list[dict[str, Any]]:
        return self._lesson().rows()

    def teaching_text(self, drop: Any = (), use: Any = (), names: Any = None) -> str:
        return self._lesson().text(drop, use, names)

    def forget_teaching(self) -> None:
        self.lesson = None

    def _lesson(self) -> Lesson:
        if self.lesson is None:
            raise BrowserError("There is no recording. It is kept for 30 minutes at most, and not when Buddy closes.")
        return self.lesson

    def forget_signin(self, host: str) -> bool:
        before, self.saved = len(self.saved), [item for item in self.saved if item["host"] != host]
        return len(self.saved) < before

    def can_take_over(self, task_id: str) -> bool:
        return task_id in self.pages and self.window is None

    def take_over(self, task_id: str) -> None:
        self._open("takeover", "wiki.example", task_id)

    def hand_window(self) -> dict[str, Any] | None:
        if self.window is not None and self.window["kind"] == "teaching" and self.lesson is not None:
            return {**self.window, "steps": len(self.lesson.steps), "full": self.lesson.full}
        return self.window

    def end_hand_window(self, save: bool) -> None:
        if self.window and save and self.window["kind"] == "signin":
            self.saved.append({"host": self.window["host"], "saved_at": time.time(), "last_used_at": None, "run_out": False, "readable": True})
        if self.window and self.window["kind"] == "teaching" and not save:
            self.lesson = None
        self.window = None

    def login(self, task_id: str, call_id: str) -> dict[str, Any] | None:
        return self.logins.get(task_id)

    def enter_login(self, task_id: str, call_id: str, host: str, turn: int, name: str, secret: str, save: bool) -> dict[str, Any]:
        self.entered.append((host, name, secret, save))
        if secret == "wrong":
            return {"state": "again", "problem": ""}
        if secret == "code next":
            self.logins[task_id] |= {"kind": "code", "has_name": False}
            return {"state": "next"}
        return {"state": "done", "saved": save, "problem": ""}

    def login_by_hand(self, task_id: str, call_id: str, save: bool) -> None:
        self.take_over(task_id)

    def login_done(self, task_id: str, call_id: str) -> bool:
        return self.logins.pop(task_id).get("signed_in", True)

    def close_task(self, task_id: str) -> None:
        self.closed.append(task_id)


@dataclass(frozen=True)
class DemoTests:
    ok: bool
    passed: int
    failed: int = 0
    skipped: int = 0
    seconds: float = 41.0
    text: str = "Ran 412 tests in 41.0s\n\nOK"
    complete: bool = True
    old_passed: int | None = None
    old_failed: int | None = None
    old_failures: list[str] = field(default_factory=list)
    old_complete: bool | None = None
    unknown: int = 0
    good: bool = True
    state: str = "good"
    worse: list[str] = field(default_factory=list)
    skipped_files: list[str] = field(default_factory=list)
    baseline: bool = True
    not_run: list[str] = field(default_factory=list)
    lost: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class DemoVersion:
    id: str
    parent_id: str | None
    reason: str
    state: str
    created_at: float
    source: str = "self_edit"
    sha256: str = "0" * 64
    task_id: str | None = None
    approved_at: float | None = None
    tests: DemoTests | None = None
    safety_files: list[str] = field(default_factory=list)
    problem: str | None = None
    can_retry: bool = False
    last_output: str = ""
    opened: bool | None = None
    return_effect: str = ""


@dataclass(frozen=True)
class DemoProposal:
    reason: str
    diff: str
    tests: DemoTests
    sha256: str = "1" * 64
    base_id: str | None = "v3"
    replaces: str | None = "v4"
    result_note: str = "This result comes from the changed code itself, so it cannot prove that the change is safe."
    new_files: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    touches: list[str] = field(default_factory=list)
    safety_files: list[str] = field(default_factory=list)
    removed_or_changed_tests: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class DemoNotice:
    failed_version: str
    running_version: str
    reason: str
    at: float
    kept_work: str | None = None
    advice: str = ""
    last_output: str = ""
    kind: str = "failed"


@dataclass(frozen=True)
class DemoPreview:
    diff: str
    sha256: str = "2" * 64
    safety_files: list[str] = field(default_factory=list)
    new_files: list[str] = field(default_factory=list)
    removed_or_changed_tests: list[str] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    touches: list[str] = field(default_factory=lambda: ["Safety code changed: buddy/policy.py"])
    base_id: str | None = "v3"
    base_sha256: str = "0" * 64
    risk: str = "The test run already executes the changed code, before you approve the change itself. Harmful code could read the saved API key."


class SelfEditError(Exception):
    """Stands in for the error of the same name in buddy.selfedit."""


def gone(folder: tempfile.TemporaryDirectory[str]) -> None:
    """Delete the folder of a test, last of all. It stays only when something still uses it, and then the test did not end what it began."""
    end = time.monotonic() + 10
    while True:
        folder.cleanup()
        if not Path(folder.name).exists():
            return
        if time.monotonic() > end:
            raise AssertionError(f"{folder.name} cannot be deleted: something still uses it.")
        shutil.rmtree(folder.name, ignore_errors=True)
        time.sleep(0.1)


def made_up_diff(files: int = 14, lines: int = 260) -> str:
    """A long change in many files, in the real format. One line looks like a file header on purpose."""
    old, new = {}, {}
    for number in range(files):
        name = ["buddy/policy.py", "tests/test_policy.py", "buddy/web/static/theme.py"][number] if number < 3 else f"buddy/part_{number}.py"
        before = [f"value_{row} = {row}" for row in range(lines)]
        after = [f"value_{row} = {row * 2}  # doubled" if row % 3 == 0 else line for row, line in enumerate(before)]
        if number == 3:
            before[4], after[4] = "-- not a header", "== New: not a file"
        new[name] = "\n".join(after).encode()
        if number != 2:
            old[name] = "\n".join(before).encode()
    return full_diff(old, new)


class DemoSelfEdit:
    """Stands in for the self-edit service: the same methods, with made-up versions."""

    can_activate = True
    root = None
    opened = 0

    def __init__(self) -> None:
        now, passed = time.time(), DemoTests(True, 412, skipped=3)
        self.versions = [
            DemoVersion("v4", "v3", "Show the size of a folder next to its name", "waiting", now - 600, approved_at=now - 300, tests=passed),
            DemoVersion("v2", "v3", "Start faster by loading notes later", "failed", now - 60000, approved_at=now - 58000,
                        tests=DemoTests(True, 401), problem="It did not report that it was healthy within 60 seconds.", can_retry=True, opened=False,
                        last_output="Traceback (most recent call last):\nMemoryError"),
            DemoVersion("v3", "v1", "Ask before a task uses more than half of its token limit", "running", now - 90000,
                        approved_at=now - 86400, tests=DemoTests(True, 409, skipped=3), safety_files=["buddy/loop.py"]),
            DemoVersion("v1", None, "Buddy 1.0", "available", now - 900000, source="package", approved_at=now - 900000, opened=True,
                        return_effect="The database goes back to its copy from before version v3. Newer work is kept in a separate file.")]
        self.notice: DemoNotice | None = DemoNotice(
            "v2", "v3", "It did not report that it was healthy within 60 seconds.", now - 57000, WORK + r"\buddy-kept\v2.db",
            advice="Look at the error output under Updates, or try again.", last_output="MemoryError")
        self.proposals: dict[str, DemoProposal] = {}
        self.previews: dict[str, DemoPreview] = {}

    def list_versions(self) -> list[DemoVersion]:
        return self.versions

    def running_version(self) -> str | None:
        return next((item.id for item in self.versions if item.state == "running"), None)

    def pending(self) -> DemoVersion | None:
        return next((item for item in self.versions if item.state == "waiting"), None)

    def diff(self, version_id: str) -> str:
        if all(item.id != version_id for item in self.versions):
            raise SelfEditError("There is no such version.")
        return DIFF.replace(WORK + "\\garden\\watering.py", "buddy/context.py") if version_id != "v1" else ""

    def return_to(self, version_id: str, by: str) -> DemoVersion:
        if all(item.id != version_id for item in self.versions):
            raise SelfEditError("There is no such version.")
        running = self.running_version()
        self.versions = [replace(item, state="waiting" if item.id == version_id != running else
                                 "available" if item.state == "waiting" else item.state) for item in self.versions]
        return next(item for item in self.versions if item.id == version_id)

    def retry(self, version_id: str, by: str) -> DemoVersion:
        if not next(item for item in self.versions if item.id == version_id).can_retry:
            raise SelfEditError("This version cannot be tried again.")
        return self.return_to(version_id, by)

    def test_preview(self, call_id: str) -> DemoPreview | None:
        return self.previews.get(call_id)

    def fix_prompt(self, version_id: str) -> str:
        output = next(item for item in self.versions if item.id == version_id).last_output
        if not output:
            raise SelfEditError("There is no saved error output for this version.")
        return f"Find out why version {version_id} of Buddy failed. Read its saved error output with self_read_failure."

    def page_opened(self) -> None:
        self.opened += 1

    def rollback_notice(self) -> DemoNotice | None:
        return self.notice

    def dismiss_rollback_notice(self) -> None:
        self.notice = None

    def proposal(self, call_id: str) -> DemoProposal | None:
        return self.proposals.get(call_id)


def demo_probe(config: Config, audit: AuditLog, cancel: threading.Event, on_item: Any) -> list[ProbeItem]:
    items = [
        ProbeItem("Plain reply", "ok", "The model answered in 0.8 seconds."),
        ProbeItem("Tool calling", "ok", "The model called a test tool with the right arguments."),
        ProbeItem("Streaming", "ok", "Replies can be streamed.", "api.stream = true"),
        ProbeItem("Effort at top level", "failed", "The server refused this field (status 400)."),
        ProbeItem("Image input", "unknown", "The server accepted the picture, but the reply did not mention it."),
    ]
    for item in items:
        if cancel.wait(0.3):
            break
        on_item(item)
    return items


class Story:
    """Writes tasks into the store the way the loop does, so the page sees true shapes."""

    def __init__(self, store: Store, workspace: str) -> None:
        self.store = store
        self.workspace = workspace

    def task(self, prompt: str, title: str | None = None, **more: Any) -> Task:
        self.store.create_task(prompt, self.workspace, title, **more)
        task = self.store.claim_next_task()
        assert task is not None
        return task

    def ask(self, task: Task, text: str, *calls: tuple[str, dict[str, Any]]) -> list[Any]:
        requests = [ToolCallRequest(f"c{time.time_ns()}{n}", tool, json.dumps(args))
                    for n, (tool, args) in enumerate(calls)]
        made = self.store.append_assistant(task.id, text, requests, {"tokens_in": 2100, "tokens_out": 180})
        self.store.add_usage(task.id, active_seconds=7.5)
        return made

    def done(self, call: Any, summary: str, result: str, state: CallState = CallState.DONE,
             risk: Risk = Risk.READ) -> None:
        self.store.set_call_state(call.id, CallState.RUNNING, risk=risk, summary=summary)
        self.store.finish_call(call.id, state, result, result)

    def end(self, task: Task, text: str) -> None:
        self.ask(task, text)
        self.store.set_task_status(task.id, TaskStatus.DONE, result=text)


def fill(store: Store, audit: AuditLog, config: Config, own: DemoSelfEdit | None = None, work: Path | None = None) -> dict[str, str]:
    """Write the sample data. Returns the ids of the tasks worth looking at."""
    story = Story(store, str(config.files.allowed[0]))
    ids: dict[str, str] = {}

    task = story.task("Compare the two newest price lists and tell me what changed", "Compare the two newest price lists")
    first, second = story.ask(task, "", ("list_folder", {"path": "prices"}), ("read_file", {"path": "prices/may.csv"}))
    story.done(first, at("List C:\\Work\\prices"), "april.csv\nmay.csv")
    story.done(second, at("Read C:\\Work\\prices\\may.csv"), "item,price\nrope,4.20\nbucket,6.90")
    story.end(task, "Three prices went up and none went down. **Rope** rose the most, from 3.80 to 4.20.")

    task = story.task("Fetch the opening hours page of the library and save it as a note", "Save the library's opening hours")
    call, = story.ask(task, "", ("browser_open", {"url": "https://library.example/hours"}))
    story.done(call, "Open https://library.example/hours", "The site library.example is not on the allowed list.",
               CallState.ERROR)
    store.set_task_status(task.id, TaskStatus.FAILED,
                          error="The site library.example is not on the allowed list. Add it in Settings to let Buddy open it.")
    ids["failed"] = task.id

    task = story.task("Sort the files in this folder by year. Show me the plan before you move anything.",
                      "Sort the files in the scans folder by year")
    calls = story.ask(task, "I'll look at the folder first.", ("list_folder", {"path": "scans"}))
    story.done(calls[0], at("List C:\\Work\\scans"), "\n".join(f"IMG_{n:04}.pdf" for n in range(320, 390)))
    calls = story.ask(task, "", *[("read_file", {"path": f"scans/IMG_{n:04}.pdf"}) for n in range(380, 388)],
                      ("report_progress", {"text": "Read the dates of 214 files"}),
                      ("search_files", {"pattern": "invoice", "path": "scans"}))
    for number, call in enumerate(calls):
        name = json.loads(call.arguments)
        story.done(call, {"report_progress": "Report progress", "search_files": at("Search for invoice in C:\\Work\\scans")}.get(
            call.tool, at(f"Read C:\\Work\\{name.get('path', '')}").replace("/", "\\")),
            "[PDF text]\nReceived 14 March 2025\n" * 3, CallState.ERROR if number == 3 else CallState.DONE)
    story.end(task, REPORT)
    ids["report"] = task.id

    task = story.task("Every Friday: move finished reports to the archive drive", "Archive finished reports")
    calls = story.ask(task, "Twelve reports are finished. I'll copy them to the archive drive and leave the drafts where they are.",
                      ("list_folder", {"path": "reports"}))
    story.done(calls[0], at("List C:\\Work\\reports"), "12 files")
    call, = story.ask(task, "", ("run_command", {"command": COMMAND}))
    store.create_approval(task.id, call.id, ApprovalKind.ACTION, at("Run a PowerShell command that copies C:\\Work\\reports to D:\\Archive"),
                          COMMAND, [RuleOffer("run_command", "exact", "{}", "Always allow exactly this command")], risk=Risk.EXECUTE)
    ids["command"] = task.id

    task = story.task("Water less after light rain instead of not at all", "Improve the watering plan after light rain")
    calls = story.ask(task, "", ("read_file", {"path": "garden/watering.py"}), ("search_files", {"pattern": "minutes_for", "path": "garden"}))
    story.done(calls[0], at("Read C:\\Work\\garden\\watering.py"), "def minutes_for(bed, forecast): ...")
    story.done(calls[1], at("Search for minutes_for in C:\\Work\\garden"), "watering.py:12\nplan.py:40")
    call, = story.ask(task, "The rule today is all or nothing: more than 2 mm of rain skips watering. I suggest a sliding scale instead.",
                      ("edit_file", {"path": "garden/watering.py", "old": "...", "new": "..."}))
    store.create_approval(task.id, call.id, ApprovalKind.ACTION, at("Change C:\\Work\\garden\\watering.py"), DIFF, [
        RuleOffer("edit_file", "folder", at("C:\\Work\\garden"), at("Always allow edits in C:\\Work\\garden")),
        RuleOffer("edit_file", "any", "", "Always allow edits in every allowed folder")], risk=Risk.WRITE)
    ids["diff"] = task.id

    task = story.task("Plan the trip to the lake for eight people", "Plan the trip to the lake")
    args = {"question": "The cabin is free on two weekends. Which one suits you?",
            "choices": ["12 to 14 June", "26 to 28 June", "Look for other dates"]}
    call, = story.ask(task, "I found one cabin with enough beds.", ("ask_user", args))
    store.create_approval(task.id, call.id, ApprovalKind.QUESTION, args["question"], args["question"], [],
                          TaskStatus.WAITING_INPUT)
    ids["question"] = task.id

    task = story.task("Summarise this week's log files", "Summarise this week's log files", source="schedule")
    calls = story.ask(task, "I'll read one log per day.", ("list_folder", {"path": "logs"}), ("read_file", {"path": "logs/monday.log"}),
                      ("read_file", {"path": "logs/tuesday.log"}))
    story.done(calls[0], at("List C:\\Work\\logs"), "monday.log\ntuesday.log")
    story.done(calls[1], at("Read C:\\Work\\logs\\monday.log"), "All good")
    store.set_call_state(calls[2].id, CallState.RUNNING, risk=Risk.READ, summary=at("Read C:\\Work\\logs\\tuesday.log"))
    ids["running"] = task.id
    store.add_rule("write_file", "folder", at("C:\\Work\\garden"), "page")
    store.add_rule("run_command", "prefix", prefix_value(["git", "status"], at("C:\\Work\\garden"), at("C:\\Work")), "page")
    store.add_rule("browser_click", "host", "wiki.example", "page")
    store.add_schedule("Archive finished reports", "Move finished reports to the archive drive", story.workspace, "cron", "0 16 * * 5")
    store.add_schedule("Morning summary", "Summarise what changed since yesterday", story.workspace, "cron", "30 8 * * 1-5")
    store.add_schedule("Check free disk space", "Tell me if a drive is nearly full", story.workspace, "interval", "21600", enabled=False)
    later = (datetime.now() + timedelta(days=3)).replace(hour=9, minute=0).strftime("%Y-%m-%dT%H:%M")
    store.add_schedule("Remind me about the cabin", "Ask me whether the cabin is booked", story.workspace, "once", later)
    store.add_note("How reports are named", "Reports are named `YYYY-MM topic.docx`.\nDrafts stay in the drafts folder until they are signed off.", ["reports"])
    store.add_note("Garden beds", "Four beds. The one by the wall dries out first.", ["garden", "watering"])
    store.add_note("Preferred summary style", "Short, with the most important point first.", ["style"])
    for name, text in {
        "weekly-report": "---\ndescription: How to write the weekly report\n---\n# Weekly report\n\n1. Read the notes tagged reports.\n2. List what was finished, then what is late.\n3. Keep it under one page.\n",
        "photo-names": "---\ndescription: Name photos after place and date\n---\n# Photo names\n\nUse `place-YYYY-MM-DD-number.jpg`. Never overwrite a photo.\n",
    }.items():
        folder = config.data_dir / "skills" / name
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text(text, encoding="utf-8")
    library = SkillLibrary(config, store)
    library.approve("photo-names", library.review("photo-names")[0])
    if own is not None:
        task = story.task("Improve yourself. What I want to be different: ask me less often about reading files", "Ask less often about reading files")
        call, = story.ask(task, "The change is ready and tested on a copy of my code.", ("self_propose_update", {"reason": "Ask less often"}))
        proposal = DemoProposal(
            "You asked me to ask less often about reading. Reading inside the allowed folders no longer needs approval when the same file was read a minute ago.",
            made_up_diff(), DemoTests(False, 409, 2, 3, good=False, state="bad", worse=["failed: test_policy.PolicyTest.test_control_always_asks"], old_passed=407, old_failed=3, old_failures=["test_policy.PolicyTest.test_control_always_asks"], text="FAIL: test_rule_never_covers_control\n\nRan 414 tests in 44.2s\n\nFAILED (failures=2, skipped=3)"),
            safety_files=["buddy/policy.py"], removed_or_changed_tests=["tests/test_policy.py"], new_files=["buddy/web/static/theme.py"],
            problems=["2 tests failed."],
            touches=["Safety code changed: buddy/policy.py", "Any change to the code can change the safety rules.",
                     "Tests changed: tests/test_policy.py", "New files: buddy/web/static/theme.py"])
        own.proposals[call.id] = proposal
        trial = story.task("Improve yourself. What I want to be different: show dates in full", "Show dates in full")
        run, = story.ask(trial, "", ("self_test", {"workshop": "0a1b2c3d"}))
        own.previews[run.id] = DemoPreview(made_up_diff(2, 12), safety_files=["buddy/policy.py"])
        store.create_approval(trial.id, run.id, ApprovalKind.ACTION, "Test a change to Buddy's own code", "the plain detail", [],
                              risk=Risk.EXECUTE)
        ids["trial"] = trial.id
        store.create_approval(task.id, call.id, ApprovalKind.ACTION, "Use a new version of Buddy",
                              f"{proposal.warnings}\n{proposal.reason}\n\n{proposal.diff}", [], risk=Risk.CONTROL)
        ids["own"] = task.id

    store.learning()  # the switch as after the first start
    top = max(message.seq for message in store.messages(ids["report"]))
    store.end_review(ids["report"], top, [
        {"kind": "fix", "target": "photo-names", "file": "SKILL.md", "old": "Never overwrite a photo.", "text": "Never overwrite a photo. Show the plan before you rename anything.",
         "reason": "You asked for the plan first, and the skill does not say so.", "evidence": "Show me the plan before you move anything.", "keys": ["demo-fix"]},
        {"kind": "note", "target": "Scans without a date", "file": "", "old": "", "text": "Nine scans have no date in their name. The date of the last change stands in for it.",
         "reason": "This comes up again each time the scans are sorted.", "evidence": "", "keys": ["demo-note"]}])

    # Saved under a rule, so nobody has looked at it, and a skill that this task used.
    store.add_note("Where the scans come from", "The office scanner saves them with the date in front.", ["scans"], task_id=ids["report"])
    store.use_skill("photo-names", library.review("photo-names")[0], ids["report"])

    if work:
        fill_files(store, config, work, ids)

    # Last, because Story.task takes the oldest queued task.
    store.create_task("Rename the holiday photos after the place they show", story.workspace)

    audit.write("task", ids["report"], action="created", by="page")
    audit.write("tool_start", ids["report"], tool="list_folder", summary=at("List C:\\Work\\scans"))
    audit.write("tool_end", ids["report"], tool="list_folder", state="done")
    audit.write("llm_request", ids["report"], model="demo-model", messages=6)
    audit.write("tool_decision", ids["failed"], tool="browser_open", verdict="deny", reason="library.example is not an allowed site")
    audit.write("approval", ids["command"], status="pending", summary=at("Run a PowerShell command that copies C:\\Work\\reports to D:\\Archive"))
    return ids


def fill_groups(store: Store, audit: Record, workspace: str) -> dict[str, str]:
    """Three Buddies in three groups: one at work with a card, one at its limit, one that was stopped. Every turn goes the way of the loop."""
    groups, story, ids = store.groups, Story(store, workspace), {}
    waiting = [task.id for task in store.list_tasks(TaskStatus.QUEUED)]
    assert not waiting, "an ordinary task would be claimed instead of a turn"
    buddies = [("ada", "Ada", "blue", ["files", "change_files", "commands"], "You write the reports of the garden and buildings team. Short sentences, plain words, and the most important point first. Always name the file that a number comes from."),
               ("can", "Can", "violet", ["files"], "You check what others wrote."), ("isil", "Işıl Öztürk-Garden_and_Tools", "green", list(CAPABILITIES), "")]
    for key, name, colour, can, job in buddies:
        ids[key] = groups.create_buddy(audit, "demo", name=name, colour=colour, can=can, job=job).id

    def make(key: str, title: str, *members: str, **more: Any) -> str:
        ids[key] = groups.create(audit, "demo", title=title, folder=workspace, members=[ids[item] for item in members], lead=ids[members[0]], **more).id
        return ids[key]

    def turn() -> Task:
        task = store.claim_next_task()
        assert task is not None and task.group_id is not None
        store.read_user_messages(task.id)  # as the loop does before it asks the model
        return task

    def reply(task: Task, text: str) -> None:
        store.append_assistant(task.id, text, [], {"tokens_in": 2100, "tokens_out": 180}, final=True)

    old = make("old", "Işıl and Can about the garden tools that need to be ordered before the end of the month", "isil", "can")
    groups.post(old, "What do we need?")
    reply(turn(), "Two spades and a hose.")
    groups.stop(old)
    lake = make("lake", "Trip to the lake", "ada", "can", message_limit=2)
    groups.post(lake, "Which weekend is better?")
    task = turn()
    groups.say(task.id, "lake-1", "June 12 to 14 is free, and the train is cheaper. Do you agree?", ["Can"])
    reply(task, "I asked Can.")

    spring = make("spring", "Spring report", "ada", "can", "isil")
    groups.post(spring, "Write the spring report from the price lists. Let Can check it before I see it.")
    task = turn()
    for number, call in enumerate(story.ask(task, "", *[("read_file", {"path": f"prices/{name}.csv"}) for name in ("january", "february", "march", "april", "may")], ("write_file", {"path": "spring-report.md"}))):
        name = json.loads(call.arguments)["path"]
        story.done(call, f"{'Write' if number == 5 else 'Read'} {workspace}\\{name}".replace("/", "\\"), "item,price", CallState.ERROR if number == 1 else CallState.DONE)
    groups.say(task.id, "spring-1", "The draft is in `spring-report.md`. Three prices went up, and none went down:\n\n| Item | April | May |\n|:--|--:|--:|\n| Rope | 3.80 | 4.20 |\n| Bucket | 6.40 | 6.90 |\n\nPlease check the table against the two lists.", ["Can"])
    reply(task, "Can checks the draft now.")
    task = turn()
    call, = story.ask(task, "", ("read_file", {"path": "spring-report.md"}))
    story.done(call, f"Read {workspace}\\spring-report.md", "...")
    reply(task, "The numbers are right. One gap: the first sentence does not say which month is meant.")
    task = turn()
    groups.say(task.id, "spring-2", "Please add the plan of the new beds.", ["Işıl Öztürk-Garden_and_Tools"])
    call, = story.ask(task, "Corrected. I want to copy it to the archive drive now.", ("run_command", {"command": COMMAND}))
    store.create_approval(task.id, call.id, ApprovalKind.ACTION, "Run a PowerShell command that copies the report to D:\\Archive", COMMAND, [RuleOffer("run_command", "exact", "{}", "Always allow exactly this command")], risk=Risk.EXECUTE)
    task = turn()
    call, = story.ask(task, "", ("read_file", {"path": "beds.csv"}))
    store.set_call_state(call.id, CallState.RUNNING, risk=Risk.READ, summary="Read plan of the new beds, second version.csv")
    return ids


def fill_files(store: Store, config: Config, work: Path, ids: dict[str, str]) -> None:
    """A task with real files: a table, a web page, a picture, and a long output."""
    work.mkdir(parents=True, exist_ok=True)
    (work / "prices by month and supplier, second try.csv").write_text("item,april,may\nrope,3.80,4.20\nbucket,6.40,6.90\n", encoding="utf-8")
    (work / "summary.html").write_text("<!doctype html><title>Prices</title><script>alert(1)</script><h1>Prices</h1>", encoding="utf-8")
    (work / "chart.png").write_bytes(made_up_picture(640, 360))
    story = Story(store, str(work))
    task = story.task("Compare the price lists, and make a small web page and a chart of it", "Prices as a page and a chart")
    first, second, third = story.ask(task, "I'll write the table first.", ("write_file", {"path": "prices.csv"}), ("run_command", {"command": "python chart.py"}), ("browser_screenshot", {}))
    folder = config.data_dir / "outputs" / task.id
    folder.mkdir(parents=True)
    (folder / f"{second.id}.txt").write_text("\n".join(f"row {n}: read" for n in range(4000)), encoding="utf-8")
    (folder / f"{third.id}-0.png").write_bytes(made_up_picture(900, 500))
    for call, more in ((first, {"files": [{"path": str(work / name), "change": change} for name, change in (
            ("prices by month and supplier, second try.csv", "created"), ("summary.html", "created"), ("chart.png", "changed"), ("old prices.csv", "deleted"))]}),
            (second, {"output": f"{second.id}.txt"}), (third, {"images": [f"{third.id}-0.png"]})):
        store.set_call_state(call.id, CallState.RUNNING, risk=Risk.WRITE, summary={"write_file": "Write the files", "run_command": "Run python chart.py"}.get(call.tool, "Take a picture of the page"))
        store.finish_call(call.id, CallState.DONE, "row 0: read\n[Buddy left out 60000 characters here.]\nrow 3999: read", "done", **more)
    story.end(task, "The page and the chart are ready.")
    ids["files"] = task.id


def made_up_picture(width: int, height: int) -> bytes:
    """A small picture with a few coloured bars, as PNG."""
    rows = b"".join(b"\0" + b"".join((b"\x2f\x6f\xb5" if x // (width // 8) % 2 and y > height * (1 + x // (width // 8)) // 10 else b"\xf4\xf6\xf9") for x in range(width)) for y in range(height))
    parts = ((b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)), (b"IDAT", zlib.compress(rows)), (b"IEND", b""))
    return b"\x89PNG\r\n\x1a\n" + b"".join(struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data)) for name, data in parts)


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


class Demo:
    """A page with its own temporary folder. ``stage``: "full", "empty" or "setup"."""

    def __init__(self, folder: Path, stage: str = "full", port: int | None = None, work: Path | None = None, groups: bool = False) -> None:
        """``work`` is a real folder for the tasks. Without it the folder is only a name. ``groups`` adds Buddies and their groups."""
        self.folder = folder
        data = folder / "data"
        path = data / "config.toml"
        port = port or free_port()
        # Only names: nobody makes them, and no user can have them by chance. A test that needs a folder gives ``work``.
        self.made_up = folder / "made up"
        if stage == "setup":
            values: dict[str, Any] = {"web": {"port": port}}
        else:
            values = {"api": {"base_url": "http://127.0.0.1:9/v1", "model": "demo-model", "key_env": "BUDDY_DEMO_NO_KEY"},
                      "files": {"allowed": [str(work) if work else WORK if stage == "full" else str(self.made_up / "Work"), str(self.made_up / "Photos")]}, "browser": {"allowed_hosts": ["wiki.example", "*.docs.example"]},
                      "web": {"port": port}}
        write_config(path, values)
        self.config = load_config(path)
        self.store = Store(data / "buddy.db")
        self.audit = Record(AuditLog(self.config), self.store)
        self.processes = DemoProcesses()
        self.self_edit = DemoSelfEdit()
        self.browser = DemoBrowser()
        self.services: dict[str, Any] = {} if stage == "setup" else {
            "processes": self.processes, "skills": SkillLibrary(self.config, self.store, self.audit),
            "self_edit": self.self_edit, "browser": self.browser}
        if self.services:
            from buddy.connectors import ConnectorService
            from buddy.processes import ProcessManager

            self.services["connectors"] = ConnectorService(self.config, self.store, self.audit, ProcessManager(self.config))
        # Never started: nothing here may run a task. It still knows how to pause, resume and cancel.
        self.runner = Runner(self.config, self.store, self.audit, None, self.services)
        self.ids: dict[str, str] = {}
        if stage != "setup":
            self.store.set_setting(SETUP_KEY, False)
        if groups:
            self.people = fill_groups(self.store, self.audit, str(self.config.files.allowed[0]))
        if stage == "full":
            self.ids = fill(self.store, self.audit, self.config, self.self_edit, work)
            self.browser.pages.add(self.ids["question"])
        self.server: WebServer = create_server(self.config, self.store, self.runner, self.audit,
                                               services=self.services, probe=demo_probe)
        if stage != "setup":
            # The sample folders do not exist, so the check that they do is left out.
            self.server.api._workspace = lambda raw: raw or str(self.config.files.allowed[0])  # type: ignore[method-assign]
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(5)
        if "connectors" in self.services:
            self.services["connectors"].stop()
        self.store.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Show Buddy's page with sample data.")
    parser.add_argument("--stage", choices=("full", "empty", "setup"), default="full")
    parser.add_argument("--port", type=int)
    options = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="buddy-demo-", ignore_cleanup_errors=True) as folder:
        demo = Demo(Path(folder) / "demo", options.stage, options.port, None if options.stage == "setup" else Path(folder).resolve() / "Garden and buildings team", options.stage == "full")
        print(f"Open {demo.server.open_url()}")
        print("The link works once, for five minutes. Start the demo again for another one.")
        print("Press Ctrl+C to end the demo.", flush=True)
        try:
            while True:
                time.sleep(1)
        except KeyboardInterrupt:
            pass
        finally:
            demo.close()


if __name__ == "__main__":
    main()
