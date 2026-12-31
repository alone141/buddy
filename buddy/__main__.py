"""The ``buddy`` command. For starting and maintenance; daily use happens on the page."""

from __future__ import annotations

import argparse
import getpass
import os
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING

from .loop import visible
from .record import Record
from .runner import AlreadyRunning
from .store import Conflict, Store
from .types import Approval, ApprovalKind, ApprovalStatus, RuleOffer, TaskStatus

if TYPE_CHECKING:
    from .config import Config

EXIT_OK, EXIT_FAILED, EXIT_WAITING = 0, 1, 3
# Under the launcher these say why Buddy ended. The launcher takes any other code for a crash.
FOR_LAUNCHER_RESTART, FOR_LAUNCHER_STOPPED, FOR_LAUNCHER_ELSEWHERE, FOR_LAUNCHER_CANNOT_START = 75, 76, 77, 78

CONFIG_TEMPLATE = """# Buddy settings. The setup page writes this file too, without these comments.
# Write Windows paths in single quotes. The API key does not belong here: enter it on the setup page.

# Tasks that may work at the same time.
workers = 2

[api]
base_url = ""            # for example "https://models.example/v1"
model = ""
reasoning_effort = "high"  # low, high, xhigh, max, or 1 to 100
effort_location = "chat_template_kwargs"  # or "top_level" or "none"
context_tokens = 64000
max_output_tokens = 8192
stream = false
images = false
tool_mode = "native"     # "text" for an API without tool calling

[limits]                 # for each task
max_steps = 100
max_active_seconds = 3600
max_tokens = 2000000
command_timeout = 120

[files]
allowed = []             # for example ['C:\\work']; the first folder is the default workspace
denied = []

[shell]
enabled = true

[browser]
enabled = true
allowed_hosts = []       # for example ["intranet.example", "*.docs.example"]

[desktop]
enabled = false

[web]
host = "127.0.0.1"       # any other address needs tls_cert and tls_key
port = 8765
"""


def say(text: str = "") -> None:
    _write("stdout", text)


def complain(text: str) -> None:
    _write("stderr", text)


def _at_terminal() -> bool:
    return sys.stdout is not None and sys.stdout.isatty()


def _write(name: str, text: str) -> None:
    """Print a line. Buddy must not end because nobody reads it."""
    stream = getattr(sys, name)
    if stream is None:  # there is none under pythonw
        return
    try:
        print(text, file=stream, flush=True)
    except OSError:
        # The line stays in the stream. Python would try it again at the end, and then turn the exit code into 120.
        setattr(sys, name, None)


def serve(config: "Config", window: bool, reset: bool = False) -> int:
    """Run until stopped. Opens at most one window, and never again after a restart from the page.

    With ``reset``, that window shows the part of Settings where the optional password is set.
    """
    from .app import RESTART, build_app, running_page
    from .config import load_config

    if os.environ.get("BUDDY_ONLY_OPEN"):
        return _only_open(config, window, reset)
    managed = bool(os.environ.get("BUDDY_LAUNCHER_STATUS"))
    path = config.path
    while True:
        try:
            url = running_page(config, reset)
            if url is None:
                app = build_app(config)
                app.start()
        except AlreadyRunning as error:
            url = running_page(config, reset)  # another start was faster
            if url is None:
                raise error
        if url is not None:
            say("Buddy already runs.")
            if window:
                _open(url)
            return FOR_LAUNCHER_ELSEWHERE if managed else EXIT_OK
        self_edit = app.services["self_edit"]
        try:
            # The link signs in, so it goes to a person at a terminal, not into a file where output is kept.
            say(f"Buddy runs. Its page: {app.open_url() if not window and _at_terminal() else app.server.url}")
            if window:
                self_edit.report(window=True)
                _open(app.open_url(reset))
                window = reset = False
            reason = app.wait()
        except KeyboardInterrupt:
            reason = "stop"
            say("Stopping. Running tasks continue at the next start.")
        clean = app.stop()
        if reason != RESTART or app.quitting:  # quit may come while a restart is on its way
            return FOR_LAUNCHER_STOPPED if managed else EXIT_OK
        if self_edit.launcher_waits():
            return FOR_LAUNCHER_RESTART
        if not clean:
            complain("A task did not stop in time, so Buddy cannot restart by itself. Start it again.")
            return EXIT_FAILED
        config = load_config(path)


def _only_open(config: "Config", window: bool, reset: bool) -> int:
    """The launcher found another Buddy at work, perhaps one that is still starting. Never become a second one."""
    from .app import running_page

    for _ in range(120):
        url = running_page(config, reset)
        if url is not None:
            say("Buddy already runs.")
            if window:
                _open(url)
            return EXIT_OK
        time.sleep(0.5)
    complain("Another Buddy is using this installation, but its page did not appear.")
    return EXIT_FAILED


def _open(url: str) -> None:
    from .web import launch

    if not launch.open_window(url):
        say(f"Open this address in a browser: {url}")


def run_task(config: "Config", prompt: str) -> int:
    """One task in this terminal. Uses the Buddy that already runs, if there is one."""
    from .app import build_app, open_store

    if not config.ready:
        complain("Buddy is not set up yet. Run 'buddy start' first.")
        return EXIT_FAILED
    app = build_app(config, with_page=False)
    try:
        try:
            app.start()
            store = app.store
        except AlreadyRunning:
            store = open_store(config)
            app = None
            say("Buddy already runs and will do this task.")
        try:
            return _follow(store, config, prompt)
        finally:
            if app is None:
                store.close()
    finally:
        if app is not None:
            app.stop()


def _follow(store: Store, config: "Config", prompt: str) -> int:
    from .audit import AuditLog

    audit = Record(AuditLog(config), store)
    task = store.create_task(prompt, config.files.allowed[0])
    say(f"Task {task.id}")
    seen = 0
    try:
        while True:
            for event in store.events_after(seen, task_id=task.id):
                seen = event.seq
                if event.kind == "call" and event.payload.get("state") == "running":
                    say(f"  {visible(event.payload.get('summary', ''), one_line=True)}")
            for approval in store.list_approvals():
                if _belongs(store, approval.task_id, task.id) and not _ask(store, audit, approval):
                    say("The task waits for your answer. Open Buddy's page to give it.")
                    return EXIT_WAITING
            current = store.get_task(task.id)
            assert current is not None
            if current.status.terminal:
                say()
                say(visible(current.result or current.error or current.status.value))
                return EXIT_OK if current.status is TaskStatus.DONE else EXIT_FAILED
            store.wait_for_event(store.last_event_seq(), 0.5)
    except KeyboardInterrupt:
        store.request_cancel(task.id)
        say("Cancelled.")
        return EXIT_FAILED


def _belongs(store: Store, task_id: str | None, root: str) -> bool:
    while task_id is not None and task_id != root:
        task = store.get_task(task_id)
        task_id = None if task is None else task.parent_id
    return task_id == root


def _ask(store: Store, audit: Record, approval: Approval) -> bool:
    """Put one approval to the person at the terminal. False when nobody is there to answer."""
    def decide(status: ApprovalStatus, answer: str | None = None, rule: RuleOffer | None = None) -> bool:
        store.decide_approval(approval.id, status, "terminal", answer, rule)
        audit.note("approval", approval.task_id, approval_id=approval.id, call_id=approval.call_id,
                   approval_kind=approval.kind.value, status=status.value, by="terminal")
        if rule is not None:
            audit.note("rule", approval.task_id, action="added", tool=rule.tool, match=rule.match, value=rule.value,
                       by="terminal")
        return True

    say(f"\n{visible(approval.summary)}\n")
    if approval.detail:
        say(visible(approval.detail) + "\n")
    try:
        call = store.get_call(approval.call_id)
        if approval.kind is ApprovalKind.QUESTION and call is not None and call.tool.startswith("browser_"):  # never a password in a terminal
            choice = input("Open Buddy's page on this PC to sign in. Or go on without it? [y = go on without / Enter = later] ").strip().lower()
            return decide(ApprovalStatus.DENIED) if choice in ("y", "yes") else False
        if approval.kind is ApprovalKind.QUESTION:
            return decide(ApprovalStatus.ANSWERED, input("Your answer: "))
        for number, offer in enumerate(approval.offers, start=1):
            say(f"  {number}: yes, and {visible(offer.label, one_line=True)}")
        while True:
            choice = input("Allow this? [y/n or a number] ").strip().lower()
            if choice in ("n", "no"):
                return decide(ApprovalStatus.DENIED)
            rule = None
            if choice.isdecimal() and 1 <= int(choice) <= len(approval.offers):
                rule = approval.offers[int(choice) - 1]
            if rule is not None or choice in ("y", "yes"):
                return decide(ApprovalStatus.APPROVED, rule=rule)
    except Conflict as error:
        say(str(error))
        return True
    except EOFError:
        return False


def probe(config: "Config") -> int:
    from .audit import AuditLog
    from .probe import run_probe

    items = run_probe(config, AuditLog(config), threading.Event(), lambda item: say(
        f"[{item.status}] {item.name}: {visible(item.detail)}"))
    for item in items:
        if item.change:
            say(f"Suggested setting: {item.change}")
    return EXIT_FAILED if any(item.status == "failed" for item in items) else EXIT_OK


def set_password(config: "Config") -> int:
    from .audit import AuditLog
    from .web import auth

    first = getpass.getpass("New password: ")
    if getpass.getpass("Again: ") != first:
        complain("The two entries differ. Nothing was changed.")
        return EXIT_FAILED
    store = Store(config.data_dir / "buddy.db")
    try:
        auth.set_password(store, first, AuditLog(config))
    except auth.AuthError as error:
        complain(str(error))
        return EXIT_FAILED
    finally:
        store.close()
    say("The password is saved. Everyone was signed out. Buddy's shortcut still opens the page without it.")
    return EXIT_OK


def verify_log(config: "Config") -> int:
    from .audit import AuditLog

    intact, message = AuditLog(config).verify()
    say(message)
    return EXIT_OK if intact else EXIT_FAILED


def rollback(config: "Config") -> int:
    from .audit import AuditLog
    from .selfedit import SelfEdit, SelfEditError

    store = Store(config.data_dir / "buddy.db")
    try:
        version = SelfEdit(config, store, AuditLog(config)).roll_back("terminal")
    except SelfEditError as error:
        complain(str(error))
        return EXIT_FAILED
    finally:
        store.close()
    say(f"Version {version.id} is selected. It is used from the next start of Buddy.")
    return EXIT_OK


def init(path: Path) -> int:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8", newline="\n") as file:
            file.write(CONFIG_TEMPLATE)
    except FileExistsError:
        complain(f"{path} already exists. Nothing was changed.")
        return EXIT_FAILED
    say(f"Wrote {path}")
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="buddy", description="Buddy, an agent for this PC.")
    parser.add_argument("--config", type=Path, help="settings file (default: BUDDY_CONFIG, then the local app data)")
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("start", help="run Buddy and open its page")
    start.add_argument("--reset-password", action="store_true", help="open the page where the optional password is set")
    commands.add_parser("run", help="run Buddy without opening a window")
    commands.add_parser("task", help="do one task in this terminal").add_argument("prompt")
    commands.add_parser("probe", help="check the connection to the model")
    commands.add_parser("set-password", help="set the optional password, for opening the page from elsewhere")
    commands.add_parser("verify-log", help="check that the audit log was not changed")
    commands.add_parser("rollback", help="go back to the previous version of Buddy at the next start")
    commands.add_parser("init", help="write a settings file with comments")
    options = parser.parse_args(argv)

    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")

    from .config import ConfigError, default_config_path, load_config
    from .processes import no_error_boxes

    no_error_boxes()
    try:
        if options.command == "init":
            return init(options.config or default_config_path())
        config = load_config(options.config)
        if options.command in ("start", "run"):
            return serve(config, options.command == "start", getattr(options, "reset_password", False))
        if options.command == "task":
            return run_task(config, options.prompt)
        return {"probe": probe, "set-password": set_password, "verify-log": verify_log,
                "rollback": rollback}[options.command](config)
    except (ConfigError, AlreadyRunning, OSError, ValueError) as error:
        complain(f"Buddy: {error}")
        return FOR_LAUNCHER_CANNOT_START if os.environ.get("BUDDY_LAUNCHER_STATUS") else EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
