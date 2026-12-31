"""Puts the parts together. Other modules are imported inside, so that a broken one is named clearly."""

from __future__ import annotations

import inspect
import socket
import threading
import time
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from .loop import AgentLoop
from .policy import all_commands, Policy
from .record import Record
from .runner import AlreadyRunning, InstanceLock, Runner
from .store import Store

if TYPE_CHECKING:
    from .config import Config

WEB_WORKED = "web.last_working"  # the page's address settings with which Buddy last ran well
WEB_FALLBACK = "web.fallback"  # set while these are used instead of the settings in the file
RESTART, STOP = "restart", "stop"
HEALTHY_AFTER = 3.0


class App:
    """One running Buddy. ``start`` raises AlreadyRunning when another one uses the data folder."""

    def __init__(self, config: "Config", store: Store, audit: Any, runner: Runner, services: dict[str, Any],
                 with_page: bool) -> None:
        self.config = config
        self.store = store
        self.audit = Record.of(audit, store)
        self.runner = runner
        self.services = services
        self.server: Any = None
        self.corner: Any = None  # the icon beside the clock
        self._with_page = with_page
        self._server_thread: threading.Thread | None = None
        self._finished = threading.Event()
        self._reason = STOP
        self._stopped = False
        self.quitting = False  # the user asked to quit, which no restart may undo
        self._last_problem: str | None = None
        self._healthy_at: float | None = None  # when to tell the launcher; None when there is nothing to tell
        runner.on_restart = self.request_restart

    def start(self) -> None:
        try:
            self.runner.lock.acquire()
            skills = self.services.get("skills")
            if skills is not None:
                skills.tidy()  # what a crash left half saved, and only the Buddy that holds the lock may do it
            if self._with_page:
                self._open_page()
            self_edit = self.services.get("self_edit")
            if self_edit is not None:
                self_edit.after_start()
            if self.config.ready:
                self.runner.start()
            if self.server is not None:
                self._server_thread = threading.Thread(target=self.server.serve_forever, name="web", daemon=True)
                self._server_thread.start()
                self.runner.lock.write_info(url=self.server.home)
                self._start_corner()
            self._healthy_at = time.monotonic() + HEALTHY_AFTER
        except BaseException:
            self.stop()
            raise

    def _start_corner(self) -> None:
        from .web import launch
        from .web.corner import Corner

        def open_page(route: str) -> None:
            done = launch.open_again(lambda: self.server.open_route(route))
            if done in ("failed", "too many"):
                self.audit.note("system", None, action="error", where="tray", error="No browser could be opened." if done == "failed"
                                else "Too many windows in one minute, so no other one was opened.")

        self_edit = self.services.get("self_edit")
        self.corner = Corner(self.store, self.runner, self.audit, root=getattr(self_edit, "root", None), open_page=open_page,
                             page_in_front=self.server.api.page_in_front, quit=self.request_stop)
        self.server.api.corner = self.corner
        self.corner.start()

    def _open_page(self) -> None:
        """Start the page. When the web settings do not work, open it for this computer only, and say so there.

        Without this, a wrong port or certificate would take away the page on which it can be corrected. The
        fallback never reaches further than what was asked for: no other address that worked before is used.
        """
        try:
            self.server = self._make_server(self.config)
            self.store.set_setting(WEB_FALLBACK, None)
            return
        except (OSError, ValueError) as error:
            failure = error
        local = replace(self.config.web, host="127.0.0.1", tls_cert=None, tls_key=None)
        worked = self.store.get_setting(WEB_WORKED)
        ports = [worked.get("port") if isinstance(worked, dict) else None, self.config.web.port, 0]
        for port in dict.fromkeys(port for port in ports if isinstance(port, int)):
            try:
                self.server = self._make_server(replace(self.config, web=replace(local, port=port)))
                break
            except (OSError, ValueError):
                continue
        else:
            raise failure
        problem, wanted = f"{type(failure).__name__}: {failure}", _web_settings(self.config.web)
        used = {**_web_settings(local), "port": self.server.port}
        self.store.set_setting(WEB_FALLBACK, {"at": time.time(), "error": problem, "wanted": wanted, "used": used})
        self.audit.note("system", None, action="web_fallback", error=problem, wanted=wanted, used=used)

    def _make_server(self, config: "Config") -> Any:
        from .probe import run_probe
        from .web.server import create_server

        options = {"quit": self.request_stop} if "quit" in inspect.signature(create_server).parameters else {}
        server = create_server(config, self.store, self.runner, self.audit, services=self.services, probe=run_probe,
                               restart=self._restart_for_user, **options)
        from .tools.browser_parts.sites import this_is_buddy

        this_is_buddy(server.ports)  # Buddy's browser never opens them, whatever the settings say
        return server

    def open_url(self, reset: bool = False) -> str:
        """The page's address with a new one-time link. With ``reset`` it leads to the password in Settings."""
        return self.server.open_url("password" if reset else "open")

    def request_restart(self) -> None:
        self._reason = RESTART
        self._finished.set()

    def _restart_for_user(self) -> None:
        self._report(restart="user")
        self.request_restart()

    def _report(self, **facts: Any) -> None:
        """Tell the launcher why Buddy is about to end, so that it does not take this for a failure."""
        self_edit = self.services.get("self_edit")
        if self_edit is not None:
            try:
                self_edit.report(**facts)
            except OSError as error:
                self.audit.note("system", None, action="error", where="report", error=str(error))

    def request_stop(self) -> None:
        self.quitting = True
        self._report(quit=True)
        self._finished.set()

    def wait(self) -> str:
        """Block until somebody asks to stop or restart. Returns "stop" or "restart"."""
        while not self._finished.wait(0.5):  # short waits, so that Ctrl+C is noticed on Windows
            if self._launcher_ends_this():
                break
            self._look_after_versions()
        return STOP if self.quitting else self._reason

    def _launcher_ends_this(self) -> bool:
        """The user chose "Go back to the previous Buddy" in the Start Menu, and the launcher passes that on."""
        self_edit = self.services.get("self_edit")
        if self_edit is None or not self_edit.asked_to_stop():
            return False
        self.audit.note("system", None, action="quit", by="go-back")
        self.quitting = True
        return True

    def _look_after_versions(self) -> None:
        """Tell the launcher that this version works, and restart into an approved one when nothing runs."""
        self_edit = self.services.get("self_edit")
        if self_edit is None:
            return
        try:
            if self._healthy_at is not None and time.monotonic() >= self._healthy_at and self._works():
                self_edit.report(healthy=True)
                self._healthy_at = None  # only now: until the report is written, it is tried again
                if self.server is not None and self.store.get_setting(WEB_FALLBACK) is None:
                    self.store.set_setting(WEB_WORKED, _web_settings(self.config.web))
                self_edit.prune()
            waiting = self_edit.launcher_waits() and self_edit.pending() is not None
            programs = self._background_programs() if waiting else []
            # A program may run for days, so other tasks go on until it ends. For a running task, new ones wait.
            hold = waiting and not programs
            if self.runner.holding and not hold:
                self.runner.holding = False
                self.runner.wake()
            self.runner.holding = hold
            tasks = self.runner.status()["running"] if waiting else []
            self.runner.update_waits_for = {"tasks": tasks, "programs": programs} if waiting else None
            # A task that ended just now may have left a program behind, so look at the programs last.
            if waiting and not tasks and not programs and not self._background_programs():
                self.audit.note("system", None, action="restart", by="update")
                self._restart_for_user()  # the user approved it
            self._last_problem = None
        except Exception as error:
            problem = f"{type(error).__name__}: {error}"
            if problem != self._last_problem:  # this runs twice a second
                self._last_problem = problem
                self.audit.note("system", None, action="error", where="versions", error=problem)

    def _background_programs(self) -> list[dict[str, Any]]:
        """Programs that tasks started and that a restart would end."""
        processes = self.services.get("processes")
        return [] if processes is None else [
            {"id": item.id, "command": item.command, "task_id": item.task_id}
            for item in processes.list() if item.background and item.running]

    def _works(self) -> bool:
        """The page answers, the workers live, and the database can be written."""
        if self._server_thread is not None:
            if not self._server_thread.is_alive():
                return False
            host, port = self.server.server_address[:2]
            # Windows does not connect to "every address", only to one.
            with socket.create_connection(({"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host), port), timeout=5):
                pass
        if self.config.ready and not self.runner.alive():
            return False
        self.store.add_event(None, "system", {"action": "healthy"})
        return True

    def stop(self, timeout: float = 15.0) -> bool:
        """Stop everything. Running tasks continue at the next start. Returns False if a worker hung."""
        if self._stopped:
            return True
        self._stopped = True
        self._finished.set()
        if self.corner is not None:
            self.corner.close()  # first, so that no click arrives at a Buddy that is closing
        if self.server is not None:
            if self._server_thread is not None:
                self.server.shutdown()
            self.server.server_close()
        ended = self.runner.stop(timeout)
        processes, browser = self.services.get("processes"), self.services.get("browser")
        connectors = self.services.get("connectors")
        if connectors is not None:
            connectors.stop()
        if processes is not None:
            processes.kill_all()
        if browser is not None:
            browser.stop()
        if not ended:
            ended = self.runner.stop(5.0)
        if ended:
            self.store.close()
        return ended


def _web_settings(web: Any) -> dict[str, Any]:
    return {"host": web.host, "port": web.port, "tls_cert": str(web.tls_cert) if web.tls_cert else None,
            "tls_key": str(web.tls_key) if web.tls_key else None}


def open_store(config: "Config", audit: Any = None) -> Store:
    """The store of a data folder. The API key is taken out of everything that is saved in it."""
    from .audit import AuditLog

    store = Store(config.data_dir / "buddy.db")
    store.hide_secrets((audit or AuditLog(config)).mask_secrets)
    return store


def build_app(config: "Config", with_page: bool = True) -> App:
    """Wire everything for ``config``. Nothing runs until ``App.start``.

    Without a finished setup (``config.ready`` False) only the page runs, so the user can set Buddy up there.
    """
    from .audit import AuditLog

    config.data_dir.mkdir(parents=True, exist_ok=True)
    log = AuditLog(config)
    store = open_store(config, log)
    audit = Record(log, store)
    from .selfedit import SelfEdit

    services: dict[str, Any] = {"self_edit": SelfEdit(config, store, audit)}
    loop = None
    if config.ready:
        from .connectors import ConnectorService
        from .llm import LLMClient
        from .processes import ProcessManager
        from .skills import SkillLibrary
        from .tools import build_tools

        services["processes"] = ProcessManager(config)
        services["skills"] = SkillLibrary(config, store, audit)  # the shared log knows the keys of connectors, too
        services["connectors"] = ConnectorService(config, store, audit, services["processes"])  # starts nothing by itself
        if config.browser.enabled:
            from .tools.browser import BrowserService

            services["browser"] = BrowserService(config, audit)
            services["browser"].nothing_asks = lambda: all_commands(store).on
        loop = AgentLoop(config, store, audit, LLMClient(config, audit), build_tools(config), Policy(store), services)
    runner = Runner(config, store, audit, loop, services, InstanceLock(config.data_dir))
    services["runner"] = runner
    return App(config, store, audit, runner, services, with_page)


def running_page(config: "Config", reset: bool = False) -> str | None:
    """The address of a Buddy that already runs for this data folder, with a new one-time link, or None.

    Only the hash of its token is handed over, through the store. With ``reset`` it leads to the password in Settings.
    """
    lock = InstanceLock(config.data_dir)
    try:
        lock.acquire()
    except AlreadyRunning:
        pass
    else:
        lock.release()
        return None
    url = None
    for _ in range(50):  # the other one may just be starting
        url = lock.read_info().get("url")
        if url:
            break
        time.sleep(0.1)
    if not isinstance(url, str):
        raise AlreadyRunning("Buddy already runs, but without its page. Close it first.")

    from .web.auth import make_link

    store = open_store(config)
    try:
        return make_link(store, url, "password" if reset else "open")
    finally:
        store.close()
