"""The browser itself: its thread, its process, and the pages of each task."""

from __future__ import annotations

import asyncio
import concurrent.futures
import ctypes
import inspect
import re
import secrets
import shutil
import struct
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Awaitable, Callable, Collection, Mapping, Sequence, TYPE_CHECKING

from ...audit import _secret_pattern
from ...processes import child_environment
from .errors import BrowserError
from .page_script import INIT_JS, QUIET_JS, READER_JS
from .proxy import GuardProxy, NetworkProblem
from .signins import covers, host_and_ports, is_empty, Kept, Logins, only_for, SignIns
from .sites import BROWSER_SERVICES, canonical_host, SiteRules
from .text import clean, plain, shorten, shown_url

if TYPE_CHECKING:
    from .login import Ask
    from ...audit import AuditLog
    from ...config import Config
    from .look import Look
    from .window import HandWindow


VIEWPORT = {"width": 1280, "height": 900}
ACTION_MS = 6000
MAX_TABS = 10
MAX_SESSIONS = 12
IDLE_CLOSE_SECONDS = 60


@dataclass
class Space:
    """A browser context of a task: the ordinary one, or one that is signed in to ``host`` and serves nothing else."""

    host: str  # empty for the ordinary one
    context: Any
    proxy: GuardProxy
    origin: str = ""
    version: str = ""  # of the sign-in that it holds; empty when changes are not to be kept
    cookies: list[tuple[Any, ...]] = field(default_factory=list)  # as they were kept last
    said: dict[str, list[str]] = field(default_factory=dict)  # the cookies that answers of the host itself set, with their last values
    foreign: set[str] = field(default_factory=set)  # names of cookies that somebody else may have set
    reading: set[Any] = field(default_factory=set)  # answers whose cookies Buddy is just reading
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass
class SignInMemory:
    """What holds for sign-ins until a task ends, also when its pages are closed in between."""

    declined: set[str] = field(default_factory=set)  # hosts where the user did not want to sign in
    worked: set[str] = field(default_factory=set)  # where that let Buddy in, so that a child task may do it once as well
    own: set[str] = field(default_factory=set)  # hosts where this very task did it
    tried: set[str] = field(default_factory=set)  # hosts where Buddy used a saved password by itself. Once is enough: more could lock the account.
    unsure: dict[str, float] = field(default_factory=dict)  # hosts where a password was entered and the page did not say whether it worked: a field for a code may follow
    hidden: dict[str, re.Pattern[str]] = field(default_factory=dict, repr=False)  # passwords that were entered, and every way to write them


@dataclass
class Tab:
    number: int
    page: Any
    space: Space
    requests: dict[Any, float] = field(default_factory=dict)  # started, not finished
    asked: dict[Any, float] = field(default_factory=dict)  # started, and the site has not even begun to answer
    crashed: bool = False
    status: int = 0  # what the site answered when this page was opened by its address
    sent: int = 0  # how many requests the page has made, pictures and the like left out
    latest: int = 0  # what the site answered for the page that is shown now, however it came
    bad_frames: set[Any] = field(default_factory=set)  # frames whose site answered with an error


@dataclass
class Element:
    number: int
    tab: Any
    frame: Any
    token: str  # the document it was read in
    node: int  # its number in that document
    info: dict[str, Any]


@dataclass
class Binding:
    """What an approval is about: one element on one page in one state."""

    args: dict[str, Any]
    tab: Tab
    page_url: str
    title: str
    frame: Any = None
    token: str = ""
    node: int = 0
    frame_url: str = ""
    info: dict[str, Any] = field(default_factory=dict)
    baseline: Look | None = None  # the page as it was when Buddy asked
    own: list[str] = field(default_factory=list)  # places of the element and its labels
    near: list[str] = field(default_factory=list)  # places that must stay as they are
    live: dict[str, set[str | None]] = field(default_factory=dict)  # places that keep changing, and what they said
    moving: list[str] = field(default_factory=list)  # tables whose rows keep changing places
    growing: list[str] = field(default_factory=list)  # lists that get new entries
    trends: dict[str, int] = field(default_factory=dict)  # clocks that count up (1) or down (-1) with the seconds
    listed: bool = True  # whether all of that fits on the card
    markings: dict[str, set[str]] = field(default_factory=dict)  # how entries were marked that came and went
    passed: list[str] = field(default_factory=list)  # covered changes that happened, for the result
    read: Look | None = None  # the page as the model knows it, from its last reading or the last result
    news: list[str] = field(default_factory=list)  # places that changed since then and that nothing else on the card covers
    told: bool = False  # whether the result said what the page showed after the action
    last: Look | None = None  # the page right before the action
    asked_again: bool = False
    has_cursor: bool = False  # Buddy put the cursor into the field before it asked again
    stage: str = ""  # what was sent to the page so far, see _AFTER


class Session:
    """The browser context of one task. Used only on the browser thread."""

    def __init__(self, service: BrowserService, task_id: str) -> None:
        self.service = service
        self.task_id = task_id
        self.lock = asyncio.Lock()
        self.used_at = time.monotonic()
        self.closed = False
        self.by_hand = False  # the visible window: the user works in it, and Buddy only watches it close
        self.on_empty: Callable[[], None] = lambda: None
        self.lost = ""  # why the pages are gone, until the next page is opened
        self.problems: list[NetworkProblem] = []
        self._audited: set[str] = set()
        self._reset()

    def _reset(self) -> None:
        self.spaces: dict[str, Space] = {}  # by host
        self.away = False  # the user is working with the page by hand
        self.lent: Tab | None = None  # and this is the page
        self.login: Ask | None = None  # the task waits for the user to sign in, see login.py
        self.tabs: list[Tab] = []
        self.active: Tab | None = None
        self.elements: dict[int, Element] = {}
        self.parts: list[str] = []
        self.parts_url = ""
        self.last_look: Look | None = None  # the page as the model read it last
        self.touched = False  # whether Buddy sent any input since then
        self.untold: list[str] = []  # what changed since the last reading and stands on a card, for the next answer to the model
        self.bindings: dict[str, Binding] = {}
        self.notices: list[str] = []
        self.acting = False
        self.accept_dialog: str | None = None
        self.dialog_answer = ""
        self.expect_download = False
        self.next_number = getattr(self, "next_number", 1)
        self.next_tab = getattr(self, "next_tab", 1)

    # Life

    async def open_space(self, kept: Kept | None = None, state: dict[str, Any] | None = None, only: str = "") -> Space:
        """The ordinary browser context of this task, or with ``kept`` the one that is signed in to that site.

        ``state`` is what the browser of the visible window begins with, and ``only`` the host whose sign-in is in it.
        """
        host = kept.host if kept else ""
        if host in self.spaces:
            return self.spaces[host]
        browser = await self.service.browser()
        rules = self.service.rules
        await asyncio.get_running_loop().run_in_executor(None, rules.learn_api_addresses)
        proxy = GuardProxy(self._only_one_port(host or only) if host or only else rules.check_host, rules.check_address, self._on_problem, self.service.is_browser_process)
        port = await proxy.start()
        options: dict[str, Any] = {"no_viewport": True} if self.by_hand else {"viewport": VIEWPORT}
        if kept or state:
            options["storage_state"] = kept.state if kept else state
        opening = asyncio.ensure_future(browser.new_context(
            proxy={"server": f"http://127.0.0.1:{port}", "bypass": "<-loopback>"}, service_workers="block",
            accept_downloads=self.service.config.browser.downloads and not self.by_hand, **options))
        try:
            try:
                context = await asyncio.shield(opening)
            except asyncio.CancelledError:
                opening.add_done_callback(_close_late_context)  # nobody will use it any more
                raise
            space = self.spaces[host] = Space(host, context, proxy)
            if kept:
                space.origin, space.version, space.cookies = kept.origin, kept.version, _what_counts(kept.state)
                self._keep_narrow(space)
            context.set_default_timeout(ACTION_MS)
            await context.add_init_script(INIT_JS)
            context.on("page", lambda page: self._on_page(page, space))
            if kept and not self.service.sign_ins.is_the_same(kept):  # opening takes a moment, and "Forget" counts from its click on
                raise BrowserError(f"The user removed or changed the sign-in for {host} just now, so it was not used.")
        except BaseException:
            if host in self.spaces:
                await self.close_space(self.spaces[host])
            else:
                await proxy.stop()
            raise
        self.lost = ""
        return space

    def _only_one_port(self, host: str) -> Callable[[str, int], str | None]:
        """The usual rules, and nothing on other ports of the signed-in host: cookies know no ports."""
        name, ports = host_and_ports(host)

        def check(other: str, port: int) -> str | None:
            if canonical_host(other) == name and port not in ports:
                return f"The user's sign-in is only for {host}, not for port {port}."
            return self.service.rules.check_host(other, port)
        return check

    async def close_space(self, space: Space) -> None:
        self.spaces.pop(space.host, None)
        for tab in [tab for tab in self.tabs if tab.space is space]:
            self._tab_closed(tab)
        try:
            await asyncio.wait_for(space.context.close(), 10)
        except Exception:
            pass  # the browser may already be gone
        await space.proxy.stop()

    async def close(self) -> None:
        for space in self.spaces.values():
            await quietly(asyncio.wait_for(self._keep_changes(space, everything=True), 6))
        spaces = list(self.spaces.values())
        self._reset()
        for space in spaces:
            await self.close_space(space)

    # A signed-in site

    def _keep_narrow(self, space: Space) -> None:
        """The site may set a new cookie for its whole company, or for frames in other sites, at any time. It is cut down as
        soon as the answer arrives. What the page itself asks for in the few milliseconds until then can still carry it."""
        async def read(response: Any) -> None:
            for header in await response.headers_array():
                if header["name"].lower() == "set-cookie":
                    for line in header["value"].split("\n"):
                        name, _, rest = line.partition("=")
                        space.said[name.strip()] = [*space.said.get(name.strip(), [])[-20:], rest.split(";")[0].strip()]
                        space.foreign.discard(name.strip())

        def answered(response: Any) -> None:
            if self.service.rules.host_of(response.url) == space.host:
                reading = asyncio.ensure_future(quietly(read(response)))
                space.reading.add(reading)
                reading.add_done_callback(space.reading.discard)
                reading.add_done_callback(lambda _done: asyncio.ensure_future(quietly(self._narrow(space))))
        space.context.on("response", answered)

    async def _narrow(self, space: Space) -> None:
        """Cut wide cookies down to the signed-in host, but only its own. A sibling subdomain can set such a cookie too.

        One that no answer of the host itself has set never takes the place of a cookie of the sign-in, and is never kept.
        """
        name = host_and_ports(space.host)[0]
        async with space.lock:
            for turn in range(2):
                if space.reading:
                    await asyncio.wait(set(space.reading), timeout=1)
                cookies = await space.context.cookies()
                wide = [cookie for cookie in cookies if covers(cookie, name) and (cookie["domain"].startswith(".") or cookie["sameSite"] == "None")]
                if not wide:
                    return
                own = {cookie["name"] for cookie in cookies if cookie["domain"] == name}
                strange = {cookie["name"] for cookie in wide if cookie["domain"].startswith(".") and cookie["value"] not in space.said.get(cookie["name"], ())}
                if turn or not strange & own:
                    break
                await asyncio.sleep(0.2)  # the answer that set it may still be on its way to Buddy
            space.foreign |= strange - own
            known = {(cookie["name"], cookie["path"]) for cookie in wide if not (cookie["name"] in strange and cookie["name"] in own)}
            narrow = [cookie for cookie in only_for({"cookies": cookies}, space.host, space.origin, newest_is_wide=True)["cookies"]
                      if (cookie["name"], cookie["path"]) in known]
            over = [{**cookie, "expires": 1} for cookie in wide if cookie["domain"].startswith(".")]  # one that has run out is deleted
            await space.context.add_cookies([*narrow, *over])

    async def _keep_changes(self, space: Space, everything: bool = False) -> None:
        """Sites renew their cookies while they are used. Without the new ones the sign-in would soon be worth nothing."""
        await self._narrow(space)
        if not space.version:
            return
        ours = lambda found: {**found, "cookies": [cookie for cookie in found["cookies"] if cookie["name"] not in space.foreign]}
        mine = ours(only_for({"cookies": await space.context.cookies()}, space.host, space.origin))
        if not everything and _what_counts(mine) == space.cookies:
            return
        state = ours(only_for(await space.context.storage_state(indexed_db=True, credentials=False), space.host, space.origin))
        if is_empty(state) or (space.cookies and not state["cookies"]):
            return  # the site signed the user out
        renew = lambda: self.service.sign_ins.renew(space.host, space.version, state)
        space.version = await asyncio.get_running_loop().run_in_executor(None, renew) or ""
        space.cookies = _what_counts(state)

    async def after_step(self) -> None:
        for space in list(self.spaces.values()):
            if space.host:
                await quietly(asyncio.wait_for(self._keep_changes(space), 6))

    # Text for the model

    def redact(self, text: str) -> str:
        text = self.service.audit.redact(text)
        about = self.service._about.get(self.task_id)
        for pattern in list(about.hidden.values()) if about else ():
            text = pattern.sub("(hidden)", text)
        return text

    def hide(self, secret: str) -> None:
        """A password must not come back to the model, whatever the page does with it. One of three characters is no word to look for."""
        if len(secret) >= 4:
            self.service.about_sign_ins(self.task_id).hidden[secret] = spellings(secret)

    def tell(self, text: object, limit: int = 300) -> str:
        """One line of page text for the model. Redacted first: a piece of a key is not recognised any more."""
        line = self.redact(clean(text))
        return shorten(line, limit) if limit else line

    def tell_address(self, url: str, limit: int = 300) -> str:
        return self.tell(shown_url(url), limit)

    def _on_problem(self, problem: NetworkProblem) -> None:
        if problem.host in BROWSER_SERVICES:
            return
        if len(self.problems) < 5000:
            self.problems.append(problem)
        if problem.blocked and problem.host not in self._audited and len(self._audited) < 200:
            self._audited.add(problem.host)
            self.service.audit_later("system", self.task_id, event="browser_blocked", host=problem.host, reason=problem.reason)

    # Page events

    def _tab_closed(self, tab: Tab) -> None:
        if tab in self.tabs:
            self.tabs.remove(tab)
        if self.active is tab:
            self.active = self.tabs[-1] if self.tabs else None
        if self.by_hand and not self.tabs:
            self.on_empty()

    def _on_page(self, page: Any, space: Space) -> None:
        tab = Tab(self.next_tab, page, space)
        self.next_tab += 1
        self.tabs.append(tab)

        def request(item: Any) -> None:
            if item.resource_type not in ("eventsource", "websocket", "media", "ping"):
                tab.requests[item] = tab.asked[item] = time.monotonic()
                tab.sent += item.resource_type in ("document", "fetch", "xhr")

        def done(item: Any) -> None:
            tab.requests.pop(item, None)
            tab.asked.pop(item, None)

        def crash(_page: Any) -> None:
            tab.crashed = True

        def answered(response: Any) -> None:
            tab.asked.pop(response.request, None)
            if response.request.is_navigation_request() and response.frame is page.main_frame:
                tab.latest = response.status
            elif response.request.is_navigation_request():
                refused = "x-buddy-proxy" in response.headers  # an advert of a site that is not allowed: always the same, and no error
                (tab.bad_frames.add if response.status >= 400 and not refused else tab.bad_frames.discard)(response.frame)

        page.on("response", lambda response: _harmless(answered, response))
        page.on("request", request)
        page.on("requestfinished", done)
        page.on("requestfailed", done)
        page.on("crash", crash)
        page.on("close", lambda _page: self._tab_closed(tab))
        if self.by_hand:
            page.on("dialog", lambda _dialog: None)  # without this, Playwright answers it. Here the user does.
            self.active = tab
            return
        page.on("dialog", self._on_dialog)
        page.on("download", self._on_download)
        page.on("filechooser", lambda _chooser: self._notice(
            "The page asked for a file to upload. Buddy cannot upload files, so nothing was chosen."))
        if len(self.tabs) > MAX_TABS:
            self._notice("The page opened too many tabs, so Buddy closed the newest one.")
            asyncio.ensure_future(quietly(page.close()))
        elif self.active is None or self.acting:
            self.active = tab

    def _notice(self, text: str) -> None:
        if len(self.notices) < 10:
            self.notices.append(text)

    async def _on_dialog(self, dialog: Any) -> None:
        raw = clean(dialog.message)
        message = self.tell(raw, 500).replace('"', "'")
        try:
            if dialog.type == "beforeunload":
                await dialog.accept()
            elif dialog.type == "alert":
                await dialog.accept()
                self._notice(f'The page showed a message: "{message}"')
            elif self.accept_dialog is not None and self.redact(raw) == raw and clean(self.accept_dialog).replace('"', "'") == raw.replace('"', "'"):
                self.accept_dialog = None
                await dialog.accept(self.dialog_answer) if dialog.type == "prompt" else await dialog.accept()
                self._notice(f'The page asked "{message}" and Buddy accepted.')
            else:
                await dialog.dismiss()
                self._notice(f'The page asked "{message}" and Buddy answered Cancel. To accept, repeat the '
                             "click with accept_dialog set to exactly that text.")
        except Exception:
            pass  # the page closed while the dialog was open

    async def _on_download(self, download: Any) -> None:
        if self.expect_download:
            return
        name = self.tell(download.suggested_filename, 100)
        hint = "Use browser_download to save it." if self.service.config.browser.downloads else self.service.downloads_off
        self._notice(f"The page started a download ({name}). Buddy did not keep it. {hint}")
        await quietly(download.cancel())

    # Helpers for the tools

    def current(self) -> Tab:
        if self.lost:
            raise BrowserError(self.lost)
        if self.active is None:
            raise BrowserError("No page is open. Use browser_open first.")
        if self.active.crashed:
            raise BrowserError("The page crashed. Use browser_open to load it again.")
        return self.active

    def element(self, number: int) -> Element:
        tab = self.current()
        found = self.elements.get(number)
        if found is None:
            older = "is from an older reading of the page" if 0 < number < self.next_number else "does not exist"
            raise BrowserError(f"Element {number} {older}. Use browser_read and take a number from its answer.")
        if found.tab is not tab:
            raise BrowserError(f"Element {number} is on another tab. Use browser_read on this tab first.")
        return found

    def forget_page(self) -> None:
        self.elements.clear()
        self.last_look = None
        self.parts = []

    def take_notices(self) -> list[str]:
        taken, self.notices = self.notices, []
        return taken

    async def settle(self, tab: Tab, limit: float = 6.0) -> bool:
        """Wait until the page has stopped loading and changing. False when it never became quiet."""
        started = time.monotonic()
        end = started + limit
        try:
            await tab.page.wait_for_load_state("domcontentloaded", timeout=limit * 1000)
        except Exception:
            return False
        while (left := end - time.monotonic()) > 0:
            try:
                quiet = await asyncio.wait_for(tab.page.evaluate(QUIET_JS, [300, 1200]), left + 1)
            except asyncio.TimeoutError:
                return False
            except Exception:  # the page moved on to another address in the meantime
                if tab.page.is_closed() or tab.crashed:
                    return False
                await asyncio.sleep(0.1)
                continue
            now = time.monotonic()
            if not any(now - begun < 8 for begun in tab.requests.values()):
                if quiet:
                    return True
                if now - started > 2.5:
                    return False  # nothing is loading, so it is a clock or a counter that never rests
            await asyncio.sleep(0.05)
        return False


def spellings(secret: str) -> re.Pattern[str]:
    """A password as it is, in an address (with + for a space) and in JSON, each character for itself: browsers write fewer of them as %XX than Python,
    and a page in an older Turkish or western encoding writes some of them in another way."""
    def ways(char: str) -> str:
        older = {"".join(f"%{byte:02X}" for byte in char.encode(name, "ignore")) for name in ("cp1254", "cp1252", "iso8859_9")} - {""} if ord(char) > 127 else set()
        return "|".join([_secret_pattern(char), *(["\\+"] if char == " " else []), *(f"(?i:{text})" for text in sorted(older))])
    return re.compile("".join(f"(?:{ways(char)})" for char in secret))


async def quietly(work: Awaitable[Any]) -> Any:
    try:
        return await work
    except Exception:
        return None


def quiet_environment(environment: Mapping[str, str]) -> dict[str, str]:
    """Without the switches that make Node, Playwright or Chromium write down what they do: a log would hold cookies and
    passwords, and SSLKEYLOGFILE the keys to recorded traffic."""
    loud = re.compile(r"(DEBUG|PWDEBUG|PW_|PLAYWRIGHT_|NODE_|SSLKEYLOGFILE|CHROME_|CHROMIUM_|ELECTRON_).*", re.IGNORECASE)
    return {name: value for name, value in environment.items() if not loud.fullmatch(name)}


def _what_counts(state: dict[str, Any]) -> list[tuple[Any, ...]]:
    return sorted((cookie["name"], cookie["path"], cookie["value"]) for cookie in state["cookies"])


def _harmless(work: Callable[[Any], None], item: Any) -> None:
    try:
        work(item)
    except Exception:
        pass  # the frame is gone already


def _close_late_context(opening: asyncio.Future[Any]) -> None:
    if not opening.cancelled() and opening.exception() is None:
        asyncio.ensure_future(quietly(opening.result().close()))


def _remove_folder(folder: Path) -> None:
    for _attempt in range(10):
        shutil.rmtree(folder, ignore_errors=True)
        if not folder.exists():
            return
        time.sleep(0.2)  # the ended browser still holds a file for a moment


class _Job:
    """A Windows job object: when Buddy ends, for whatever reason, the browser ends too."""

    def __init__(self, pid: int) -> None:
        k32 = self._k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = k32.OpenProcess.restype = wintypes.HANDLE
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
        self.handle = k32.CreateJobObjectW(None, None)
        limits = ctypes.create_string_buffer(144)  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION on x64
        struct.pack_into("<I", limits, 16, 0x2000)  # KILL_ON_JOB_CLOSE
        process = k32.OpenProcess(0x0101, False, pid)  # SET_QUOTA | TERMINATE
        try:
            if not (self.handle and process and k32.SetInformationJobObject(self.handle, 9, limits, 144)
                    and k32.AssignProcessToJobObject(self.handle, process)):
                raise ctypes.WinError(ctypes.get_last_error())
        except OSError:
            self.end()
            raise
        finally:
            if process:
                k32.CloseHandle(process)

    def contains(self, pid: int) -> bool:
        if not self.handle:
            return False  # without a job Windows would answer for any job
        process = self._k32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not process:
            return False
        try:
            inside = wintypes.BOOL()
            return bool(self._k32.IsProcessInJob(process, self.handle, ctypes.byref(inside)) and inside.value)
        finally:
            self._k32.CloseHandle(process)

    def end(self) -> None:
        if self.handle:
            self._k32.TerminateJobObject(self.handle, 1)
            self._k32.CloseHandle(self.handle)
            self.handle = None


# With all of Playwright's default switches, Chrome 159 ended at once with code 0 on the PC where this was
# written. Without these it runs. Buddy needs none of them. --disable-extensions is here too: an extension that the company installs is its decision.
_DROPPED_SWITCHES = [
    "--disable-field-trial-config", "--disable-component-extensions-with-background-pages", "--disable-dev-shm-usage",
    "--disable-edgeupdater", "--disable-extensions", "--allow-pre-commit-input", "--disable-hang-monitor",
    "--disable-ipc-flooding-protection", "--disable-updater-scheduler", "--optimization-guide-performance-class=8",
    "--use-mock-keychain", "--no-service-autorun", "--unsafely-disable-devtools-self-xss-warnings",
    "--enable-unsafe-swiftshader", "--edge-skip-compat-layer-relaunch", "--disable-stack-profiler", "--disable-infobars",
    "--do-not-de-elevate",
]

# The proxy is the real barrier. These keep Chromium from going around it.
_SWITCHES = [
    "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1",  # the browser itself looks up no names
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--webrtc-ip-handling-policy=disable_non_proxied_udp",
    "--disable-quic",
    "--dns-prefetch-disable",
    "--auth-server-allowlist=_",  # never sign in to a site with the user's Windows account
]


def check_switches(switches: Sequence[str]) -> None:
    """A switch with a stray line ending is ignored by Chromium, "--headless" included."""
    for switch in switches:
        if not switch.startswith("--") or switch != switch.strip() or re.search(r"[\x00-\x1f]", switch):
            raise BrowserError(f"The browser switch {switch!r} is not valid.")


class BrowserService:
    """Owns the browser thread. The methods may be called from any thread."""

    def __init__(self, config: Config, audit: AuditLog, extra_switches: Sequence[str] = (), place: str = "browser") -> None:
        self.config = config
        self.sign_ins = SignIns(config.data_dir / "signins")
        self.logins = Logins(config.data_dir / "signins")
        self.nothing_asks: Callable[[], bool] = lambda: False  # whether the user allows steps on sites without asking, see app.py
        self._place = place  # the folder for temporary profiles; each running browser needs its own
        self.audit = audit
        self.rules = SiteRules(config)
        self.downloads_off = f"Downloads are turned off. The user can turn them on in Buddy's settings (browser.downloads in {config.path})."
        self._extra_switches = list(extra_switches)
        self._guard = threading.Lock()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stopped = False
        # The rest is used only on the browser thread.
        self._sessions: dict[str, Session] = {}
        self._launch_lock: asyncio.Lock | None = None
        self._launching: asyncio.Task[Any] | None = None
        self._playwright: Any = None
        self._browser: Any = None
        self._lost_browser: Any = None
        self.helper_pid = 0  # Playwright's own process, the parent of the browser
        self._deny: GuardProxy | None = None
        self._job: _Job | None = None
        self._folder: Path | None = None  # temporary profiles and downloads of the running browser
        self._idle: asyncio.TimerHandle | None = None
        self._window: HandWindow | None = None
        self._about: dict[str, SignInMemory] = {}  # by task
        self._own_entries: dict[str, threading.Lock] = {}  # by host: one task at a time signs in by itself
        self.sign_in_cards: dict[str, bool] = {}  # by call: whether the user's lasting sign-in was there when Buddy decided about it
        self._handed: dict[str, int] = {}  # how often the user gave a page back, by task
        self._cards: dict[str, dict[str, int]] = {}  # the same number when Buddy first saw a call, by task and call

    # Any thread

    def start(self) -> None:
        """Allow calls. The thread and the browser start with the first call that needs them."""
        with self._guard:
            self._stopped = False

    def stop(self) -> None:
        """Close every page and end the browser and the thread."""
        self.close_hand_window()
        with self._guard:
            self._stopped = True
            thread, loop = self._thread, self._loop
            self._thread = self._loop = None
        if thread is None or loop is None:
            return
        future = asyncio.run_coroutine_threadsafe(self._shut_down(), loop)
        try:
            future.result(30)
        except Exception:
            if self._job is not None:
                self._job.end()
        loop.call_soon_threadsafe(loop.stop)
        thread.join(10)

    def about_sign_ins(self, task_id: str) -> SignInMemory:
        with self._guard:
            return self._about.setdefault(task_id, SignInMemory())

    def own_entry(self, host: str) -> threading.Lock:
        with self._guard:
            return self._own_entries.setdefault(host, threading.Lock())

    def close_task(self, task_id: str) -> None:
        """The task ended: close its pages, and forget what the user said about sign-ins in it."""
        self._close_pages(task_id)
        with self._guard:
            self._about.pop(task_id, None)

    def _close_pages(self, task_id: str) -> None:
        """Safe when the task never used the browser."""
        if self._window is not None:
            self._window.task_ended(task_id)
        with self._guard:  # its pages go, and with them what the user did there
            self._handed.pop(task_id, None)
            self._cards.pop(task_id, None)
        with self._guard:
            loop = self._loop
        if loop is None:
            return
        future = asyncio.run_coroutine_threadsafe(self._discard(task_id), loop)
        try:
            future.result(15)
        except Exception:
            pass  # it keeps closing in the background

    def call(self, task_id: str, fn: Callable[[Session], Any], timeout: float = 60.0,
             cancel: threading.Event | None = None) -> Any:
        """Run ``fn(session)`` on the browser thread and return its result. ``fn`` may be async.

        Raises BrowserError when it is cancelled or takes too long. The pages of the task are then
        closed, because a half-finished action must not complete later.
        """
        if cancel is not None and cancel.is_set():
            raise BrowserError("Cancelled.")
        loop = self._running_loop()
        future = asyncio.run_coroutine_threadsafe(self._run(task_id, fn), loop)
        end = time.monotonic() + max(0.0, timeout)
        while True:
            try:
                return future.result(0.05)
            except concurrent.futures.CancelledError:
                raise BrowserError("The browser was stopped.") from None
            except concurrent.futures.TimeoutError:
                if future.done():
                    raise BrowserError("The page took too long to react.") from None
            stopped = cancel is not None and cancel.is_set()
            if stopped or time.monotonic() >= end:
                future.cancel()
                self._close_pages(task_id)
                raise BrowserError("Cancelled. The pages of this task were closed. An action that had begun may have taken effect." if stopped else
                                   f"The browser did not finish within {timeout:.0f} seconds, so the pages of this "
                                   "task were closed. The action may have happened. Open the page again and check.")

    def session_of(self, task_id: str) -> Session | None:
        """Only to look at from another thread."""
        return self._sessions.get(task_id)

    def outdated(self, task_id: str, call_id: str) -> str | None:
        """Why a call no longer counts: the user approved it for the page as it was before he took it over, or None.

        What he did there, signing in for example, would give an old approval a new meaning.
        """
        with self._guard:
            now = self._handed.get(task_id, 0)
            if self._cards.setdefault(task_id, {}).setdefault(call_id, now) == now:
                return None
        return ("The user took over the page after this was proposed, so it does not count any more. Nothing was done. "
                "Use browser_read, and propose it again if it is still right.")

    def page_given_back(self, task_id: str) -> None:
        with self._guard:
            self._handed[task_id] = self._handed.get(task_id, 0) + 1

    def owns_process(self, pid: int) -> bool:
        """Whether a program belongs to Buddy's browser, the one with the visible window included."""
        return self.is_browser_process(pid) or (self._window is not None and self._window.owns_process(pid))

    # Lasting sign-ins, and the visible window for the user

    @property
    def window(self) -> HandWindow:
        from .window import HandWindow

        with self._guard:
            if self._window is None:
                self._window = HandWindow(self)
            return self._window

    def signins(self) -> list[dict[str, Any]]:
        """Every site with a lasting sign-in, a saved password or both. ``name`` is None without a saved password."""
        rows = {row["id"]: {**row, "name": None, "signed_in": True} for row in self.sign_ins.rows()}
        for login in self.logins.rows():
            row = rows.setdefault(login["id"], {"id": login["id"], "host": login["host"], "saved_at": login["saved_at"], "last_used_at": None, "run_out": False,
                                                "readable": login["host"] is not None, "signed_in": False})
            row["name"] = login["name"]
        return sorted(rows.values(), key=lambda row: row["host"] or "~")

    def forget_signin(self, host_or_id: str) -> bool:
        """The lasting sign-in for a site and the saved password."""
        login, host = self.logins.forget(host_or_id), self.sign_ins.forget(host_or_id)
        if host is None:
            if login is None:
                return False
            self.audit.write("system", None, event="password_forgotten", host=login)
            return True
        self.drop_sign_in(host)
        self.audit.write("system", None, event="signin_forgotten", host=host)
        return True

    def drop_sign_in(self, host: str) -> None:
        """Close the pages that tasks and the user have open with the sign-in for a host. What they changed is not kept."""
        async def drop() -> None:
            for session in list(self._sessions.values()):
                space = session.spaces.get(host) if host else None
                if space is not None:
                    space.version = ""
                    await session.close_space(space)
                    session.bindings.clear()
                    session._notice(f"The user changed or removed the sign-in for {host}, so Buddy closed the pages that used it.")
        with self._guard:
            loop = self._loop
        if loop is not None:
            try:
                asyncio.run_coroutine_threadsafe(drop(), loop).result(20)
            except Exception:
                raise BrowserError("The pages that use this sign-in could not be closed. Use Stop everything.") from None
        if self._window is not None and host:
            self._window.sign_in_gone(host)

    def begin_signin(self, address: str) -> None:
        self.window.sign_in(address)

    def can_take_over(self, task_id: str) -> bool:
        return self.window.can_take_over(task_id)

    def take_over(self, task_id: str) -> None:
        self.window.take_over(task_id)

    def hand_window(self) -> dict[str, Any] | None:
        return self._window.look() if self._window is not None else None

    def end_hand_window(self, save: bool) -> None:
        if self._window is not None:
            self._window.end(save)

    def close_hand_window(self) -> None:
        """For "Stop everything". Never raises, and may be called at any time and more than once."""
        if self._window is not None:
            self._window.stop()

    # Signing in from the pop-up

    def login(self, task_id: str, call_id: str) -> dict[str, Any] | None:
        """What a task that waits at a page to sign in needs, or None when its page is gone."""
        from . import login

        return login.shown(self, task_id, call_id)

    def enter_login(self, task_id: str, call_id: str, host: str, turn: int, name: str, secret: str, save: bool) -> dict[str, Any]:
        from . import login

        return login.enter(self, task_id, call_id, host, turn, name, secret, save)

    def login_by_hand(self, task_id: str, call_id: str, save: bool) -> None:
        """Open the visible window for a page to sign in. ``login_done`` follows when the user gave the page back."""
        from . import login

        login.by_hand(self, task_id, call_id, save)
        self.take_over(task_id)

    def login_done(self, task_id: str, call_id: str) -> bool:
        """False when the page that the user gave back still asks for a sign-in."""
        from . import login

        return login.given_back(self, task_id, call_id)

    # Teaching

    def begin_teaching(self, address: str, use_sign_in: bool = False) -> None:
        """Open the visible window and write down what the user does there. ``use_sign_in`` only if the user ticked it."""
        self.window.teach(address, use_sign_in)

    def teaching_steps(self) -> list[dict[str, Any]]:
        """What was recorded, also while it goes on. See ``Lesson.rows``."""
        return self.window.lesson().rows()

    def teaching_text(self, drop: Collection[int] = (), use: Collection[int] = (), names: Mapping[int, str] | None = None) -> str:
        """Exactly what the model may get: without the steps in ``drop``. What was typed is only in the steps in ``use``."""
        return self.window.lesson().text(drop, use, names)

    def forget_teaching(self) -> None:
        self.window.forget_lesson()

    # Page triggers

    def page_parts(self, url: str) -> list[dict[str, Any]]:
        """The parts of a page that a trigger can watch: id, kind, title, first words, and whether it stands still."""
        from .watching import page_parts

        return page_parts(self, url)

    def read_page_part(self, url: str, part_id: str, known: str = "", cancel: threading.Event | None = None) -> dict[str, Any]:
        """Text and fingerprint of one part, whether it changed since ``known``, and whether it is "restless": it never looked
        the same twice, so nobody can say. BrowserError is a problem, not a change."""
        from .watching import read_page_part

        return read_page_part(self, url, part_id, known, cancel)

    def print_pdf(self, html: str, *, timeout: float = 60.0, cancel: threading.Event | None = None) -> bytes:
        """Print HTML that Buddy made itself. Raises BrowserError."""
        from .printing import MAX_HTML_CHARS, pdf_of

        if len(html) > MAX_HTML_CHARS:
            raise BrowserError("The document is too large to print.")
        hidden = self
        if not self.config.browser.headless:  # a visible browser would show a window
            hidden = BrowserService(replace(self.config, browser=replace(self.config.browser, headless=True)), self.audit, self._extra_switches, "browser-print")
        name = f"print-{secrets.token_hex(4)}"
        try:
            return hidden.call(name, lambda session: pdf_of(session, html, timeout), timeout + 5, cancel)
        finally:
            hidden.close_task(name) if hidden is self else hidden.stop()

    def _running_loop(self) -> asyncio.AbstractEventLoop:
        with self._guard:
            if self._stopped:
                raise BrowserError("The browser is stopped.")
            if self._loop is None:
                loop = asyncio.ProactorEventLoop()
                loop.set_exception_handler(lambda _loop, _context: None)  # closed pages leave harmless errors
                self._launch_lock = asyncio.Lock()
                self._thread = threading.Thread(target=self._serve, args=(loop,), name="buddy-browser", daemon=True)
                self._loop = loop
                self._thread.start()
            return self._loop

    @staticmethod
    def _serve(loop: asyncio.AbstractEventLoop) -> None:
        asyncio.set_event_loop(loop)
        try:
            loop.run_forever()
        finally:
            loop.close()

    # Browser thread

    async def _run(self, task_id: str, fn: Callable[[Session], Any]) -> Any:
        session = self._sessions.get(task_id)
        if session is None:
            session = self._sessions[task_id] = Session(self, task_id)
            await self._limit_sessions()
        async with session.lock:
            if session.closed:
                raise BrowserError("The pages of this task were closed.")
            session.used_at = time.monotonic()
            try:
                result = fn(session)
                result = await result if inspect.isawaitable(result) else result
            except BrowserError:
                await session.after_step()
                raise
            except Exception as error:
                await session.after_step()
                if session.lost:
                    raise BrowserError(session.lost) from None
                raise BrowserError(explain(error, session.redact)) from None
            await session.after_step()
            return result

    async def _limit_sessions(self) -> None:
        open_ones = [s for s in self._sessions.values() if s.spaces and not s.lock.locked() and not s.away]
        if len(open_ones) >= MAX_SESSIONS:
            oldest = min(open_ones, key=lambda s: s.used_at)
            await oldest.close()
            oldest.lost = "Buddy closed the page because too many tasks had pages open. Use browser_open to open it again."

    async def _discard(self, task_id: str) -> None:
        session = self._sessions.pop(task_id, None)
        if session is not None:
            session.closed = True
            await session.close()
        if self._browser is not None:
            self._end_when_unused()

    async def _close_when_idle(self) -> None:
        assert self._launch_lock is not None
        async with self._launch_lock:
            if self._launching is None and not any(s.spaces or s.lock.locked() for s in self._sessions.values()):
                await self._end_browser()

    async def _shut_down(self) -> None:
        if self._launching is not None:
            self._launching.cancel()
            await asyncio.gather(self._launching, return_exceptions=True)
        for task_id in list(self._sessions):
            await self._discard(task_id)
        if self._idle is not None:
            self._idle.cancel()
        await self._end_browser()

    async def _end_browser(self) -> None:
        browser, playwright, deny, job, folder = self._browser, self._playwright, self._deny, self._job, self._folder
        self._browser = self._playwright = self._deny = self._job = self._folder = None
        if browser is not None:
            try:
                await asyncio.wait_for(browser.close(), 8)
            except Exception:
                if job is not None:
                    job.end()
        if playwright is not None:
            try:
                await asyncio.wait_for(playwright.stop(), 8)
            except Exception:
                pass
        if job is not None:
            job.end()
        if deny is not None:
            await deny.stop()
        if folder is not None:
            await asyncio.get_running_loop().run_in_executor(None, _remove_folder, folder)

    async def browser(self) -> Any:
        """The running browser. Starts it, or starts it again after a crash."""
        assert self._launch_lock is not None
        async with self._launch_lock:
            if self._launching is None:
                if self._browser is not None and self._browser is not self._lost_browser and self._browser.is_connected():
                    return self._browser
                self._launching = asyncio.ensure_future(self._start_browser())
            launching = self._launching
        # The start goes on when the task that asked for it is cancelled. It then serves the next one, or ends unused.
        return await asyncio.shield(launching)

    async def _start_browser(self) -> Any:
        try:
            await self._end_browser()
            try:
                return await self._launch()
            except BaseException:
                await self._end_browser()
                raise
        finally:
            self._launching = None
            self._end_when_unused()

    def _end_when_unused(self) -> None:
        if self._idle is not None:
            self._idle.cancel()
        self._idle = asyncio.get_running_loop().call_later(IDLE_CLOSE_SECONDS, lambda: asyncio.ensure_future(self._close_when_idle()))

    def is_browser_process(self, pid: int) -> bool:
        return self._job is not None and self._job.contains(pid)

    def download_folder(self) -> Path | None:
        return self._folder

    async def _launch(self) -> Any:
        try:
            from playwright._impl import transport
            from playwright.async_api import async_playwright
        except ImportError:
            raise BrowserError("The browser cannot be used because the Playwright package is not installed.") from None
        settings = self.config.browser
        places = self.config.data_dir / self._place
        await asyncio.get_running_loop().run_in_executor(None, _remove_folder, places)  # left by a crash of Buddy
        self._folder = places / secrets.token_hex(4)
        self._folder.mkdir(parents=True)
        environment = quiet_environment(child_environment(self.config, {"TEMP": str(self._folder), "TMP": str(self._folder)}))
        # Playwright copies the whole environment to its helper process, the API key included. This is the only hook.
        original = transport.get_driver_env

        # To force the browser to end, Playwright runs "taskkill /T", which finds child processes by their parent's
        # number. Windows uses numbers again, so that could end a program of the user. Without a search path the
        # helper process does not find taskkill, and Buddy's job object ends the browser instead.
        without_path = {name: value for name, value in environment.items() if name.upper() != "PATH"}
        without_path |= {"PATH": str(self._folder), "NoDefaultCurrentDirectoryInExePath": "1"}

        def driver_environment() -> dict[str, str]:
            return without_path | {name: value for name, value in original().items()
                                   if name in ("PW_LANG_NAME", "PW_LANG_NAME_VERSION", "PW_CLI_DISPLAY_VERSION")}

        connect, started = transport.PipeTransport.connect, []

        async def connect_in_job(this: Any) -> None:
            await connect(this)
            started.append(this._proc)  # this process starts the browser
            self._job = _Job(this._proc.pid)
            self.helper_pid = this._proc.pid

        transport.get_driver_env, transport.PipeTransport.connect = driver_environment, connect_in_job
        try:
            self._playwright = await async_playwright().start()
        finally:
            transport.get_driver_env, transport.PipeTransport.connect = original, connect
        await self._playwright.selectors.register("buddy", script=READER_JS, content_script=True)

        self._deny = GuardProxy(lambda _host, _port: "The browser itself may not use the network.",
                                lambda _host, _port, _address: None, lambda _problem: None)
        port = await self._deny.start()
        switches = [*_SWITCHES, *self._extra_switches]
        check_switches(switches)
        options: dict[str, Any] = {"channel": settings.channel}
        if settings.executable is not None:
            options = {"executable_path": str(settings.executable)}
        try:
            browser = await asyncio.wait_for(self._playwright.chromium.launch(
                **options, headless=settings.headless, chromium_sandbox=True, timeout=30000, args=switches,
                ignore_default_args=_DROPPED_SWITCHES, env=environment, handle_sigint=False, handle_sigterm=False,
                handle_sighup=False, proxy={"server": f"http://127.0.0.1:{port}", "bypass": "<-loopback>"}), 40)
        except Exception as error:
            text = str(error) or "it gave no answer in time"
            if re.search(r"is not found at|executable doesn't exist|Error: spawn", text, re.IGNORECASE):
                raise BrowserError(f"No browser was found for browser.channel = {settings.channel!r}. The user can set "
                                   f"browser.channel or browser.executable in {self.config.path}.") from None
            raise BrowserError(f"The browser did not start: {plain(text, 300)}") from None
        browser.on("disconnected", self._on_disconnected)
        self._browser = browser
        asyncio.ensure_future(self._watch(started[0], browser))
        self.audit_later("system", None, event="browser_started", version=browser.version)
        return browser

    async def _watch(self, helper: asyncio.subprocess.Process, browser: Any) -> None:
        await helper.wait()  # when this process dies, Playwright sends no event
        self._on_disconnected(browser)

    def _on_disconnected(self, browser: Any) -> None:
        if browser is not self._browser or self._lost_browser is browser:
            return  # closed on purpose, or already handled
        self._lost_browser = browser
        for session in self._sessions.values():
            if session.spaces:
                spaces = list(session.spaces.values())
                session._reset()
                session.on_empty()
                session.lost = ("The browser stopped unexpectedly and its pages are gone. Use browser_open to open the "
                                "page again, and check whether your last action took effect.")
                for space in spaces:
                    asyncio.ensure_future(space.proxy.stop())
        self.audit_later("system", None, event="browser_crashed")

    def audit_later(self, kind: str, task_id: str | None, **fields: Any) -> None:
        """Write to the audit log without holding up the browser thread. The log waits for the disk."""
        asyncio.get_running_loop().run_in_executor(None, lambda: self.audit.write(kind, task_id, **fields))


def explain(error: Exception, redact: Callable[[str], str] = str) -> str:
    """Playwright's message without its call log."""
    text = str(error).split("Call log:")[0].split("Browser logs:")[0]
    if "Timeout" in text and "exceeded" in text:
        return "The page did not react in time. Read the page again to see its state."
    if "has been closed" in text or "Connection closed" in text:
        return "The page was closed. Use browser_tabs or browser_open."
    return shorten(redact(clean(re.sub(r"^\w+\.\w+: ", "", text))), 400) or type(error).__name__
