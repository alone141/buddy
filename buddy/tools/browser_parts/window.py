"""The one visible window in which the user works by hand: to sign in to a site, to take over the page of a task, or to
show Buddy how a job is done (teaching.py).

Nothing is read from the page while the user works in it. Only when the user is done, Buddy takes what the sites keep in
the browser: for a sign-in the part of that one site, and for a page that was taken over all of it, for that task alone.
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import replace
from typing import Any, TYPE_CHECKING
from urllib.parse import urlsplit

from .engine import BrowserService, quietly, Session
from .errors import BrowserError
from .reading import go_to, leave_page
from .signins import is_empty, only_for
from .lesson import Lesson
from .teaching import KEEP_SECONDS, Recorder

if TYPE_CHECKING:
    from .engine import Tab

SIGN_IN_SECONDS, TAKE_OVER_SECONDS, TEACH_SECONDS = 15 * 60, 30 * 60, 10 * 60
OPEN_SECONDS = 60.0
_SESSION = "hand-window"  # in the browser service of the window
_STOPPED = "Buddy closed the window. Nothing was saved."


class _Hand:
    """What the window is for, from its opening to its end."""

    def __init__(self, kind: str, host: str, address: str, task_id: str | None, seconds: float) -> None:
        self.kind, self.host, self.address, self.task_id = kind, host, address, task_id
        self.since = time.time()
        self.ends_at = self.since + seconds
        self.state, self.problem = "opening", ""
        self.blocked: list[str] = []
        self.holds = ""  # the host whose lasting sign-in is in the window
        self.cancel = threading.Event()
        self.ready = threading.Event()  # set when the opening has ended, well or badly
        self.timer: threading.Timer | None = None
        self.lesson: Lesson | None = None
        self.recorder: Recorder | None = None


class HandWindow:
    """The methods may be called from any thread."""

    def __init__(self, service: BrowserService) -> None:
        self.service = service  # the one that works for the tasks
        self.shared: BrowserService | None = None  # tests put the headless one here, so that no window opens
        self._own: BrowserService | None = None
        self._guard = threading.RLock()  # for the few lines that read or change what is current
        self._ending = threading.Lock()  # one end at a time
        self._hand: _Hand | None = None
        self._lesson: Lesson | None = None  # the last recording, until it is used, forgotten or too old

    # What the page asks for

    def look(self) -> dict[str, Any] | None:
        with self._guard:
            hand = self._hand
            browser = self.shared or self._own or self.service
            session = browser.session_of(_SESSION) if hand is not None and hand.state != "closed" else None
            if hand is not None and session is not None:
                hand.blocked = list(dict.fromkeys(problem.host for problem in list(session.problems) if problem.blocked))[:20]
            return hand and {"kind": hand.kind, "host": hand.host, "task_id": hand.task_id, "state": hand.state, "closed": hand.state == "closed",
                             "problem": hand.problem or None, "since": hand.since, "ends_at": hand.ends_at, "blocked": list(hand.blocked),
                             **({"steps": len(hand.lesson.steps), "full": hand.lesson.full} if hand.lesson else {})}

    def _checked(self, address: str) -> str:
        address = address.strip()
        address = address if "://" in address else f"https://{address}"
        problem = self.service.rules.check_url(address)
        if problem:
            raise BrowserError(problem)
        return address

    def teach(self, address: str, use_sign_in: bool) -> None:
        """Record what the user does. With ``use_sign_in`` the window begins with the lasting sign-in for that site."""
        address = self._checked(address)
        host = self.service.rules.host_of(address)
        kept = self.service.sign_ins.load(host) if use_sign_in else None
        if use_sign_in and kept is None:
            raise BrowserError(f"There is no lasting sign-in for {host}.")
        hand = _Hand("teaching", host, address, None, TEACH_SECONDS)
        hand.lesson = Lesson(self.service.audit.redact)
        hand.holds = host if kept else ""
        self._begin(hand, kept.state if kept else None)
        if kept and not self.service.sign_ins.is_the_same(kept):
            self.sign_in_gone(host)
        self._lesson = None  # a new recording takes the place of the last one

    def lesson(self) -> Lesson:
        with self._guard:
            hand, kept = self._hand, self._lesson
            if hand is not None and hand.lesson is not None and hand.state != "closed":
                return hand.lesson
            if kept is None:
                raise BrowserError("There is no recording. It is kept for 30 minutes at most, and not when Buddy closes.")
            return kept

    def _keep_lesson(self, lesson: Lesson) -> None:
        """For the user to read, 30 minutes at most, whether anybody asks for it or not."""
        self._lesson = lesson
        timer = threading.Timer(KEEP_SECONDS, self._forget_this, (lesson,))
        timer.daemon = True
        timer.start()

    def _forget_this(self, lesson: Lesson) -> None:
        if self._lesson is lesson:
            self.forget_lesson()

    def forget_lesson(self) -> None:
        with self._guard:
            hand, self._lesson = self._hand, None
            if hand is not None and hand.state == "closed":
                hand.lesson = None

    def sign_in(self, address: str) -> None:
        address = self._checked(address)
        self._begin(_Hand("signin", self.service.rules.host_of(address), address, None, SIGN_IN_SECONDS), None)

    def can_take_over(self, task_id: str) -> bool:
        session = self.service.session_of(task_id)
        if session is None or session.lock.locked() or session.lost or session.away or session.active is None or session.active.crashed:
            return False
        with self._guard:
            return (self._hand is None or self._hand.state == "closed") and session.active.page.url.startswith(("http://", "https://"))

    def take_over(self, task_id: str) -> None:
        if not self.can_take_over(task_id):
            raise BrowserError("The page of this task cannot be taken over now. Either no page is open, the task is using it, or a window is open already.")
        self._may_open()

        async def lend(session: Session) -> tuple[str, dict[str, Any], str]:
            tab = session.current()
            state = await tab.space.context.storage_state(indexed_db=True, credentials=False)
            session.away, session.lent = True, tab
            return tab.page.url, state, tab.space.host

        address, state, holds = self.service.call(task_id, lend, 20)
        try:
            hand = _Hand("takeover", self.service.rules.host_of(address), address, task_id, TAKE_OVER_SECONDS)
            hand.holds = holds
            self._begin(hand, state)
            if holds and not self.service.sign_ins.has(holds):  # "Forget" came in between
                self.sign_in_gone(holds)
        except BaseException:
            self._return_page(task_id)
            raise

    def end(self, save: bool) -> None:
        """Done or Cancel. With ``save`` it raises when there is nothing to save, and then the window stays open."""
        with self._ending:
            with self._guard:
                hand = self._hand
                if hand is None:
                    return
                kept = hand.state == "closed" and hand.lesson is not None and hand.lesson is self._lesson
                if save and hand.state != "open" and not kept:
                    raise BrowserError(hand.problem or "The window is not open yet.")
            if save and not kept:
                {"signin": self._save_sign_in, "takeover": self._give_back, "teaching": self._save_lesson}[hand.kind](hand)
            elif not save and hand.lesson is not None:
                self.forget_lesson()
            self._close(hand)
            with self._guard:
                if self._hand is hand:
                    self._hand = None

    def stop(self) -> None:
        """Close the window, whatever it is for, and keep nothing. Never raises."""
        with self._guard:
            hand = self._hand
        try:
            self.forget_lesson()
            if hand is not None and hand.state != "closed":
                self._fail(hand, _STOPPED, keep=False)
            own, self._own = self._own, None
            if own is not None:
                own.stop()
        except Exception:
            pass

    def task_ended(self, task_id: str) -> None:
        with self._guard:
            hand = self._hand
        if hand is not None and hand.task_id == task_id and hand.state != "closed":
            threading.Thread(target=self._fail, args=(hand, "The task ended, so Buddy closed the window."), daemon=True).start()

    def sign_in_gone(self, host: str) -> None:
        """The user removed or changed a lasting sign-in, so a window that works with it closes."""
        with self._guard:
            hand = self._hand
        if hand is not None and hand.holds == host and hand.state != "closed":
            self._fail(hand, f"The sign-in for {host} was removed or changed, so Buddy closed the window.")

    def owns_process(self, pid: int) -> bool:
        own = self._own
        return own is not None and own.is_browser_process(pid)

    # Opening

    def _may_open(self) -> None:
        if self.shared is None and os.environ.get("BUDDY_NO_WINDOW"):
            raise BrowserError("Buddy may not open a window here (BUDDY_NO_WINDOW is set).")

    def _begin(self, hand: _Hand, state: dict[str, Any] | None) -> None:
        self._may_open()
        with self._guard:
            if self._hand is not None and self._hand.state != "closed":
                raise BrowserError("Buddy's window is open already. Finish there first.")
            self._hand = hand
        threading.Thread(target=self._open, args=(hand, state), name="buddy-window", daemon=True).start()

    def _browser(self) -> BrowserService:
        if self.shared is not None:
            return self.shared
        config = self.service.config
        if not config.browser.headless:
            return self.service  # it is visible anyway
        with self._guard:
            if self._own is None:
                visible = replace(config, browser=replace(config.browser, headless=False, downloads=False))
                self._own = BrowserService(visible, self.service.audit, place="browser-window")
                self._own.rules = self.service.rules
            return self._own

    def _open(self, hand: _Hand, state: dict[str, Any] | None) -> None:
        async def open_window(session: Session) -> None:
            session.by_hand = True
            session.on_empty = lambda: self._closed_by_user(hand)
            space = await session.open_space(state=state, only=hand.holds)
            page = await space.context.new_page()
            if hand.lesson is not None:
                hand.recorder = Recorder(self.service, hand.lesson)
                await hand.recorder.attach(space.context, page)
            await page.bring_to_front()
            with self._guard:
                if hand.state == "opening":
                    hand.state = "open"
            try:
                await go_to(page, hand.address)  # the user sees for himself what comes, an error page included
            except Exception:
                pass

        try:
            self._browser().call(_SESSION, open_window, OPEN_SECONDS, hand.cancel)
            with self._guard:
                if hand.state == "open":
                    hand.timer = threading.Timer(max(0.0, hand.ends_at - time.time()), self._fail, (hand, "The time was over, so Buddy closed the window."))
                    hand.timer.daemon = True
                    hand.timer.start()
            self.service.audit.write("system", hand.task_id, event="hand_window_opened", purpose=hand.kind, host=hand.host)
        except Exception as error:
            if hand.state != "closed":
                self._fail(hand, str(error), wait=False)
        finally:
            hand.ready.set()

    # Ending

    def _closed_by_user(self, hand: _Hand) -> None:
        """Called on the browser's thread, so the rest happens elsewhere."""
        with self._guard:
            if hand.state != "closed" and self._hand is hand:
                threading.Thread(target=self._fail, args=(hand, "The window was closed."), daemon=True).start()

    def _fail(self, hand: _Hand, problem: str, wait: bool = True, keep: bool = True) -> None:
        """End without saving. The reason stays until the page asks for the end or for a new window.

        Steps that were recorded until then are kept: the user reads them before anything happens with them.
        """
        with self._guard:
            if hand.state == "closed":
                return
            recorded = keep and hand.lesson is not None and bool(hand.lesson.steps)
            if recorded:
                self._keep_lesson(hand.lesson)
            hand.problem = problem if problem == _STOPPED or hand.state == "opening" else problem + (
                " What was recorded until then is kept." if recorded else " Nothing was saved.")
        self._close(hand, wait)

    def _close(self, hand: _Hand, wait: bool = True) -> None:
        with self._guard:
            was, hand.state = hand.state, "closed"
            own, self._own = self._own, None
        hand.cancel.set()
        if hand.recorder is not None:
            hand.recorder.stop()
        if hand.timer is not None:
            hand.timer.cancel()
        if wait:
            hand.ready.wait(10)
        browser = self.shared or own or self.service
        browser.close_task(_SESSION)
        if own is not None:
            own.stop()  # now, and not after the usual minute: the window must be gone
        if hand.task_id is not None and was != "closed":
            self._return_page(hand.task_id)

    def _return_page(self, task_id: str) -> None:
        session = self.service.session_of(task_id)
        if session is not None:
            session.away, session.lent = False, None

    # Saving

    def _save_lesson(self, hand: _Hand) -> None:
        async def finish(_session: Session) -> None:
            await hand.recorder.finish()

        if hand.recorder is not None:
            self._browser().call(_SESSION, finish, 30)
        if hand.lesson is None or all(step.kind == "page" for step in hand.lesson.steps):
            raise BrowserError("Nothing was recorded yet. Do the job in the window, then press Done.")
        self.service.audit.write("system", None, event="teaching_recorded", host=hand.host, steps=len(hand.lesson.steps))
        self._keep_lesson(hand.lesson)

    def _save_sign_in(self, hand: _Hand) -> None:
        async def take(session: Session) -> tuple[str, dict[str, Any]]:
            host_of = self.service.rules.host_of
            addresses = [tab.page.url for tab in session.tabs]
            here = [address for address in addresses if host_of(address) == hand.host]
            if not here:
                other = next((host_of(address) for address in reversed(addresses) if host_of(address)), "")
                raise BrowserError(f"The window does not show {hand.host}" + (f", but {other}" if other else "") + ". Go to a page of "
                                   f"{hand.host} that you see only when you are signed in" + (f", or cancel and sign in to {other} instead." if other else "."))
            parts = urlsplit(here[-1])
            origin = f"{parts.scheme}://{parts.netloc}".lower()
            state = await session.spaces[""].context.storage_state(indexed_db=True, credentials=False)
            return origin, only_for(state, hand.host, origin)

        origin, state = self._browser().call(_SESSION, take, 30)
        if is_empty(state):
            raise BrowserError(f"{hand.host} left nothing in the browser that Buddy could keep. Are you signed in?")
        self.service.audit.write("system", None, event="signin_saved", host=hand.host)  # first: without a log nothing new is kept
        self.service.drop_sign_in(hand.host)  # tasks that hold an older one have to ask again
        self.service.sign_ins.add(hand.host, origin, state)

    def _give_back(self, hand: _Hand) -> None:
        async def take(session: Session) -> tuple[str, dict[str, Any]]:
            tab = await _front(session)
            return tab.page.url, await session.spaces[""].context.storage_state(indexed_db=True, credentials=False)

        async def back(session: Session) -> None:
            tab = session.lent  # this one and no other: what the user left must not end up on another page
            if not session.away or tab is None or tab not in session.tabs or session.spaces.get(tab.space.host) is not tab.space:
                raise BrowserError("The page that was taken over is gone, so there is nothing to give back. Use Cancel.")
            space, session.active = tab.space, tab
            self.service.page_given_back(session.task_id)  # from here on, no card from before counts
            await leave_page(tab.page)
            await space.context.set_storage_state(only_for(state, space.host, space.origin) if space.host else state)
            space.version = ""  # what was done by hand counts for this task, and never changes a lasting sign-in
            session.forget_page()
            session.bindings.clear()
            session.touched, session.away, session.lent = True, False, None
            session.accept_dialog = None
            note = "The user took over the page, did something by hand and gave it back. Numbers of elements from before do not work any more. "
            shown = address if self.service.rules.check_url(address) is None else hand.address
            try:
                await go_to(tab.page, shown)
                await session.settle(tab, 8)
                note += "Use browser_read to see the page."
            except Exception:
                await leave_page(tab.page)
                note += "The page could not be opened again. Use browser_open."
            session.notices.insert(0, note)

        address, state = self._browser().call(_SESSION, take, 30)
        self.service.call(str(hand.task_id), back, 60)
        self.service.audit.write("system", hand.task_id, event="page_given_back", host=hand.host)


async def _front(session: Session) -> "Tab":
    """The page that the user looked at last."""
    pages = [tab for tab in session.tabs if tab.page.url.startswith(("http://", "https://"))]
    if not pages:
        raise BrowserError("The window shows no page of a site. Open one, or use Cancel.")
    for tab in reversed(pages):
        if await quietly(tab.page.evaluate("document.hasFocus()")):
            return tab
    return pages[-1]
