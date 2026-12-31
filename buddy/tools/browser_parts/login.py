"""Signing in from a pop-up on Buddy's page: a task that meets a page to sign in stops, the user enters name and password,
and Buddy puts them into that page.

The model has no part in it. It never sees what the user entered, and no tool of it can ask for a saved password. What is
entered goes only into a page of the host that the pop-up named, and only into the fields to sign in there. It is in no
error text, no log and not in the database. A saved password (signins.py) is encrypted, and used only after the user's click,
or by Buddy itself, once for each site and task, while the user allows everything without asking.
"""

from __future__ import annotations

import asyncio
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, TYPE_CHECKING
from urllib.parse import urlsplit

from ...record import LogFailure
from ...types import ApprovalKind, ApprovalStatus, Suspend, TaskStatus, ToolContext, ToolResult
from .calls import on_browser, room_for, service_of
from .compare import describe_element
from .errors import BrowserError
from .lesson import SIGN_IN_WORDS
from .look import FrameLook, handle_of, Look, take_look
from .private import speaks_of_a_code
from .reading import open_problem, page_problem, read_page, SIGN_IN_PATH
from .engine import BrowserService, Element, quietly, Session, spellings, Tab
from .signins import covers, host_and_ports, is_empty, only_for

if TYPE_CHECKING:
    from .engine import SignInMemory
    from .signins import Login

SIGNED_IN, BY_HAND, NOT_NOW, OPEN_AGAIN = "Signed in.", "Signed in by hand.", "Not now.", "Open the page again."
ENTER_SECONDS = 150.0
REACT_SECONDS, ANSWER_SECONDS = 12.0, 40.0  # for the page to change, and for a site that has not answered yet
SHORT_PAGE = 1500  # characters. A longer page with a field for a password has something else to say as well.
_STEPS = 3  # pages that ask for the name first, and then for the password
_GONE = "The page to sign in is gone. Buddy has to open it again."
_OTHER = "The page asks for something else now. Look at it again."
_NAME_WORDS = re.compile(r"(?i)(?:\b|_)(?:user|e-?mail|log-?in|account|kullan[ıi]c[ıi]|e-?posta|sicil|tckn|t\.?c\.? kimlik|müşteri n|musteri n|customer n|benutzer|utilisateur|identifiant|usuario|correo|member)")
_SEARCH_WORDS = re.compile(r"(?i)\b(?:search|find|ara|arama|suche|recherche|buscar)\b")
_GO_WORDS = re.compile(r"(?i)\b(?:sign[ -]?in|log[ -]?[io]n|continue|next|submit|verify|confirm|ok|giriş|oturum aç|ileri|devam|gönder|doğrula|onayla|anmelden|einloggen|weiter|connexion|se connecter|suivant|continuer|entrar"
                       r"|iniciar sesión|siguiente|continuar)")
_NOT_GO_WORDS = re.compile(r"(?i)\b(?:with|using|ile|mit|avec|con|google|facebook|apple|microsoft|github|e-devlet|qr|register|sign[ -]?up|create|kayıt|üye ol|forgot|reset|unuttu|cancel|iptal|vazgeç|back|geri|guest|misafir)\b")
_WRONG_WORDS = re.compile(r"(?i)\b(?:wrong|incorrect|invalid|not valid|bad credentials|failed|error|denied|locked|too many|try again|check your|not recogni[sz]e|does(?: not|n't) (?:match|exist)|not found|yanlış|hata|geçersiz|başarısız"
                          r"|kilitlen|tekrar dene|eşleşmiyor|bulunamad[ıi]|kontrol edin|çok fazla|falsch|ungültig|fehlgeschlagen|fehler|erreur|incorrecte?|invalide|échoué|incorrect[oa]|inválid[oa])")
_WAY_OUT = re.compile(r"(?i)\b(?:(?:log|sign)[ -]?(?:out|off)|çıkış(?: yap)?|oturumu kapat|abmelden|ausloggen|déconnexion|se déconnecter|cerrar sesión)\b")
CODE_SECONDS = 180.0  # so long after an entry that did not say whether it worked, a page may still ask for its code
# A message box turns the whole page behind it to aria-hidden, so that counts only when the field for the password is not behind it, too.
_LOOK_JS = """(one, other) => { const box = one.getBoundingClientRect(), hidden = one.closest('[aria-hidden=true]');
  const unseen = box.width < 3 || box.height < 3 || box.right <= 0 || box.bottom + scrollY <= 0 || !one.checkVisibility({opacityProperty: true, visibilityProperty: true});
  return {same: one.form === other.form, unseen, trap: unseen || one.tabIndex < 0 || !!hidden && !hidden.contains(other)} }"""


@dataclass
class Form:
    """The fields to sign in on a page, as they are now."""

    host: str
    origin: str
    kind: str  # "password", "name" (the password comes on the next page) or "code"
    view: FrameLook
    name: dict[str, Any] | None = None
    secret: dict[str, Any] | None = None
    busy: bool = False  # the page has turned its fields off, for as long as it checks what was entered


@dataclass
class Ask:
    """One pause for the user. It ends with the pages of the task, and is never written down."""

    call_id: str
    host: str
    origin: str
    kind: str
    has_name: bool
    result: str  # what the step had found, for a user who does not sign in
    title: str = ""  # of the page, so that the user knows what it is about
    busy: bool = False  # an entry is on its way
    problem: str = ""
    turn: int = 0  # goes up with every entry. One that was made for what the pop-up showed before does not count.
    save: bool = False
    since: tuple[Any, Any] = (None, None)  # what the user had forgotten until the password was entered
    entered: dict[str, tuple[str, str, str]] = field(default_factory=dict, repr=False)  # host -> origin, name, password


# Finding the form

def _usable(info: dict[str, Any]) -> bool:
    return not info.get("disabled") and not info.get("readonly")


def _text_field(info: dict[str, Any], readonly: bool = False) -> bool:
    return info.get("type") in ("text", "email", "tel", "number") and not info["secret"] and not info.get("disabled") and (readonly or not info.get("readonly")) and not _SEARCH_WORDS.search(str(info.get("label", "")))


def _looks_like_name(info: dict[str, Any]) -> bool:
    return info.get("type") == "email" or any(word in ("username", "email") for word in info.get("auto", "").split()) or any(
        _NAME_WORDS.search(text) for text in [str(info.get("label", "")), *info.get("names", ())])


async def _name_field(tab: Tab, view: FrameLook, secret: dict[str, Any], before: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The field for the name: in the same form, and not one that people do not see. Sites put such traps there to catch programs."""
    below, fitting = await handle_of(_place(tab, view, secret)), []
    for info in before[-6:]:
        found = await handle_of(_place(tab, view, info))
        about = await quietly(found.evaluate(_LOOK_JS, below)) if found is not None and below is not None else None
        if about and about["same"] and not about["trap"]:
            fitting.append(info)
    return next((info for info in reversed(fitting) if _looks_like_name(info)), fitting[-1] if fitting else None)


async def _unseen(tab: Tab, view: FrameLook, info: dict[str, Any]) -> bool:
    found = await handle_of(_place(tab, view, info))
    about = await quietly(found.evaluate(_LOOK_JS, found)) if found is not None else None
    return bool(about and about["unseen"])


def _place(tab: Tab, view: FrameLook, info: dict[str, Any]) -> Element:
    return Element(0, tab, view.frame, view.token, info["id"], info)


async def find_form(session: Session, tab: Tab, look: Look, code: bool = False) -> Form | None:
    """The one form to sign in on this page, in a frame of the same host at most. ``code``: a field for a one-time code counts too.

    Two fields for a password are a page to register or to change one, and that is not for a pop-up.
    """
    host_of = session.service.rules.host_of
    host = host_of(tab.page.url)
    if not host:
        return None
    for view in look.frames:
        if host_of(view.url) != host:
            continue
        parts = urlsplit(view.url)
        origin = f"{parts.scheme}://{parts.netloc}".lower()
        fields = [info for info in view.elements if info.get("type")]
        secrets = [info for info in fields if info["type"] == "password" and not (code and info["code"])]
        later = len(secrets) == 1 and await _unseen(tab, view, secrets[0])  # some pages for the name hold it already, out of sight
        if len(secrets) == 1 and not later and "new-password" not in secrets[0].get("auto", ""):
            if secrets[0].get("disabled"):
                return Form(host, origin, "password", view, None, secrets[0], True)
            closed = bool(secrets[0].get("readonly"))  # against programs that fill in forms: the fields open when somebody goes into them
            before = [info for info in fields[:fields.index(secrets[0])] if _text_field(info, closed)]
            return Form(host, origin, "password", view, await _name_field(tab, view, secrets[0], before), secrets[0])
        if secrets and not later:
            continue
        codes = [info for info in fields if info["code"]]
        if code and not codes and len(entries := [info for info in fields if info["bare code"] or _text_field(info)]) == 1 and entries[0]["bare code"]:
            text = _text_of(look)
            codes = entries if len(text) < SHORT_PAGE and speaks_of_a_code(text) else []
        if code and codes and not any(info["card"] for info in fields):  # "security code" beside the number of a card is another thing
            return Form(host, origin, "code", view, None, codes[0], bool(codes[0].get("disabled")))
        texts = [info for info in fields if _text_field(info)]
        names = [info for info in texts if _looks_like_name(info)]
        if len(names) == 1 and len(texts) <= 2 and (later or SIGN_IN_PATH.search(urlsplit(tab.page.url).path)):
            return Form(host, origin, "name", view, names[0])
    return None


def _text_of(look: Look) -> str:
    return " ".join(part[1] for view in look.frames for part in view.parts if isinstance(part[1], str))


def _all_words(look: Look) -> str:
    return " ".join([_text_of(look), *(str(info.get("label", "")) for view in look.frames for info in view.elements)])


def _is_for_that(tab: Tab, look: Look, title: str) -> bool:
    """Whether the page is there to sign in, and not one of the many with a small box for it in a corner."""
    if SIGN_IN_PATH.search(urlsplit(tab.page.url).path) or tab.status in (401, 403) or SIGN_IN_WORDS.search(title):
        return True
    return len(_text_of(look)) < SHORT_PAGE


# In the middle of a task

def _root(ctx: ToolContext) -> str:
    """The task that the user started. What he said about sign-ins holds for its child tasks as well."""
    task_id = ctx.task_id
    for _level in range(10):
        task = ctx.store.get_task(task_id)
        if task is None or not task.parent_id:
            break
        task_id = task.parent_id
    return task_id


def pause(ctx: ToolContext, result: ToolResult, wanted: bool, reads: bool) -> ToolResult | Suspend | None:
    """Ask the user to sign in when the page that a step has led to wants that. Never spoils a step that is done.

    ``wanted``: the model asked for it with browser_sign_in, so a small box to sign in is enough. ``reads``: the step only read.
    """
    if ctx.store is None or ctx.cancel.is_set():
        return None
    service, about = service_of(ctx), service_of(ctx).about_sign_ins(_root(ctx))
    unsure = service.about_sign_ins(ctx.task_id).unsure
    before = service.session_of(ctx.task_id)
    if before is not None and before.login is not None and before.login.call_id != ctx.call_id:  # its question never came back to a tool: it was denied
        approval = ctx.store.approval_for_call(before.login.call_id)
        if approval is not None and approval.status is ApprovalStatus.DENIED:
            about.declined.add(before.login.host)
        before.login = None

    async def look(session: Session) -> Ask | None:
        tab, seen = session.active, session.last_look
        if tab is None or tab.crashed or seen is None or session.lost:
            return None
        late = time.monotonic() - unsure.get(service.rules.host_of(tab.page.url), -CODE_SECONDS) < CODE_SECONDS
        form, title = await find_form(session, tab, seen, code=late), await quietly(tab.page.title()) or ""
        if form is None or form.busy or not (wanted or form.kind == "code" or _is_for_that(tab, seen, title)):
            return None
        if form.host in about.declined:
            result.text += f"\nNote: the user chose not to sign in to {form.host} in this task. Go on without it."
            return None
        if tab.space.host != form.host and form.kind != "code":
            kept = service.sign_ins.load(form.host)
            if kept is not None and not kept.run_out:  # the card about it is one click, or none with a rule
                if "browser_sign_in asks" not in result.text:
                    result.text += f"\nNote: the user has a lasting sign-in for {form.host}. browser_sign_in asks whether this task may use it."
                return None
        session.login = Ask(ctx.call_id, form.host, form.origin, form.kind, form.name is not None, result.text, title)
        return session.login

    try:
        ask = on_browser(ctx, look, 20)
    except BrowserError:
        return None
    if ask is None:
        return None
    if service.nothing_asks():
        signed_in = _by_itself(ctx, service, ask, reads)
        if signed_in is not None:
            return signed_in
    try:
        ctx.store.create_approval(ctx.task_id, ctx.call_id, ApprovalKind.QUESTION, f"{'Enter a code for' if ask.kind == 'code' else 'Sign in to'} {ask.host}",
                                  "The page asks for a sign-in. Do it on Buddy's page, on this PC. Never write a password into a message.", (), TaskStatus.WAITING_INPUT)
    except Exception:  # the task is being stopped, for example
        _forget(service, ctx.task_id, ask)
        return None
    return Suspend(TaskStatus.WAITING_INPUT)


def _by_itself(ctx: ToolContext, service: BrowserService, ask: Ask, reads: bool) -> ToolResult | None:
    """The user allowed everything without asking and saved a password for this page, so Buddy signs in. None: the user has to."""
    about, mine, host = service.about_sign_ins(_root(ctx)), service.about_sign_ins(ctx.task_id), ask.host
    if ask.kind == "code" or _saved(service, ask) is None:
        return None
    turn = service.own_entry(host)
    while not turn.acquire(timeout=0.2):  # another task tries the same password at this moment, and may find out that it is wrong
        if ctx.cancel.is_set() or time.monotonic() > ctx.deadline:
            return None
    try:
        if host in mine.own or (host in about.tried and host not in about.worked) or _saved(service, ask) is None:
            return None
        mine.own.add(host)
        return _by_itself_now(ctx, service, ask, reads, about, host)
    finally:
        turn.release()


def _by_itself_now(ctx: ToolContext, service: BrowserService, ask: Ask, reads: bool, about: SignInMemory, host: str) -> ToolResult | None:
    session = service.session_of(ctx.task_id)
    if session is None:
        return None
    about.tried.add(host)
    service.audit.write("browser", ctx.task_id, action="sign_in", host=host, saved=True, by="Buddy")  # first: nothing is used that the log does not mention
    try:
        outcome = enter(service, ctx.task_id, ctx.call_id, host, ask.turn, "", "", True, ctx.cancel)
    except BrowserError as error:
        if session.login is not ask:  # its pages are closed
            return ToolResult(str(error), is_error=True)
        ask.problem = str(error)
        return None
    if outcome["state"] == "done":
        _forget(service, ctx.task_id, ask)
        if outcome["saved"]:
            about.worked.add(host)
        return _page_now(ctx, ask, reads, f"Buddy entered the name and password that the user saved for {host}")
    if outcome["state"] == "again":
        ask.problem = outcome["problem"] or "The site did not take the saved password."
    return None


def _page_now(ctx: ToolContext, ask: Ask, reads: bool, what: str) -> ToolResult:
    done = "" if reads else ask.result.split("\n", 1)[0] + "\n"

    async def work(session: Session) -> str:
        tab = session.current()
        quiet = await session.settle(tab, 4)
        return await read_page(session, tab, room_for(ctx), quiet=quiet)
    try:
        return ToolResult(f"{done}The page asked for a sign-in, and {what}. This is the page now. Check that the sign-in worked.\n{on_browser(ctx, work)}")
    except BrowserError as error:
        return ToolResult(f"{done}The page asked for a sign-in, and {what}. {error}", is_error=True)


def _forget(service: BrowserService, task_id: str, ask: Ask) -> None:
    session = service.session_of(task_id)
    if session is not None and session.login is ask:
        session.login = None


def resume(reads: bool) -> Any:
    """What the model gets after the pause."""
    def run(_args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        approval = ctx.store.approval_for_call(ctx.call_id)
        answer = approval.answer if approval is not None and approval.status is ApprovalStatus.ANSWERED else NOT_NOW
        session = service_of(ctx).session_of(ctx.task_id)
        ask = session.login if session is not None else None
        if ask is None or ask.call_id != ctx.call_id:
            return ToolResult("The page asked for a sign-in, and its pages were closed while Buddy waited for the user." + (
                " The user does not want to sign in there." if answer == NOT_NOW else " Open the page again. Buddy then asks the user to sign in there."), is_error=True)
        _forget(service_of(ctx), ctx.task_id, ask)
        if answer == OPEN_AGAIN:
            return ToolResult("The page to sign in was closed. Open it again. Buddy then asks the user to sign in there.", is_error=True)
        if answer not in (SIGNED_IN, BY_HAND):
            service_of(ctx).about_sign_ins(_root(ctx)).declined.add(ask.host)
            more = "" if answer == NOT_NOW else f" They wrote: {answer}"
            return ToolResult(f"{ask.result}\nNote: this page asks for a sign-in, and the user chose not to sign in to {ask.host}.{more} "
                              "Go on without it, or finish and say what is missing.")
        return _page_now(ctx, ask, reads, f"the user entered the sign-in for {ask.host}")
    return run


# For Buddy's page. These run on the thread of a request.

def _ask_of(session: Session | None, call_id: str) -> Ask:
    if session is None or session.lost or session.login is None or session.login.call_id != call_id or session.active is None:
        raise BrowserError(_GONE)
    return session.login


def shown(service: BrowserService, task_id: str, call_id: str) -> dict[str, Any] | None:
    """What the pop-up says, or None when the page is gone. The entry has to name ``host`` and ``turn``."""
    try:
        ask = _ask_of(service.session_of(task_id), call_id)
    except BrowserError:
        return None
    turn = ask.turn  # first: if the rest changes meanwhile, the entry does not count
    saved = _saved(service, ask)
    name = urlsplit(ask.origin).hostname or ""
    return {"host": ask.host, "turn": turn, "title": ask.title[:300], "busy": ask.busy, "kind": ask.kind, "problem": ask.problem, "has_name": ask.has_name, "saved": saved is not None, "name": saved.name if saved else "",
            "encrypted": ask.origin.startswith("https://") or name in ("localhost", "127.0.0.1", "::1") or name.endswith(".localhost")}


def _saved(service: BrowserService, ask: Ask) -> Login | None:
    """Only for exactly the origin it was entered at. A page without encryption never gets what was saved for one with it."""
    login = service.logins.load(ask.host)
    return login if login is not None and login.origin == ask.origin and not login.refused else None


def by_hand(service: BrowserService, task_id: str, call_id: str, save: bool) -> None:
    """The user goes on in the visible window."""
    ask = _ask_of(service.session_of(task_id), call_id)
    if ask.busy:
        raise BrowserError("Buddy is signing in at this moment. Wait until that is done.")
    ask.save, ask.since = save, _forgets(service)


def _forgets(service: BrowserService) -> tuple[Any, Any]:
    return service.logins.forgets.copy(), service.sign_ins.forgets.copy()


def enter(service: BrowserService, task_id: str, call_id: str, host: str, turn: int, name: str, secret: str, save: bool,
          cancel: threading.Event | None = None) -> dict[str, Any]:
    """Put what the user entered into the page. ``host`` and ``turn`` are what the pop-up showed. An empty ``secret`` means the saved password.

    Returns the ``state``: "done" (with ``saved``), "next" (another question of the site: look at ``shown`` again) or "again" with a ``problem``.
    """
    _ask_of(service.session_of(task_id), call_id)
    used = [secret]

    async def work(session: Session) -> dict[str, Any]:
        if session.away:
            raise BrowserError("Buddy's window is open for this page. Finish there first.")
        ask, given, word = _ask_of(session, call_id), name, secret
        if (ask.host, ask.turn) != (host, turn):  # checked here, where nothing else can change it
            raise BrowserError(_OTHER)
        if ask.kind != "code" and not word:
            saved = _saved(service, ask)
            if saved is None:
                raise BrowserError("Enter the password.")
            word, given = saved.password, given or saved.name
            used[0] = word
        if ask.kind != "code" and ask.has_name and not given:
            raise BrowserError("Enter your user name.")
        if not word:
            raise BrowserError("Enter the code.")
        ask.save, ask.problem, ask.busy = save, "", True
        ask.turn += 1
        if ask.kind != "code":
            ask.since = _forgets(service)
            session.hide(word)
            service.audit.add_secret(word)
        try:
            return await _enter(session, ask, given, word)
        except BrowserError:
            raise
        except Exception:  # its text can hold what was entered
            raise BrowserError("The page did not take the entry. Try again, or use the browser window.") from None
        finally:
            ask.busy = False

    outcome = service.call(task_id, work, ENTER_SECONDS, cancel)
    refused = outcome.pop("refused", False)
    if outcome["state"] == "done":
        outcome = {"state": "done", **_finish(service, task_id, call_id, outcome["answer"])}
    if refused:
        service.logins.refuse(host, used[0])
    return outcome


def given_back(service: BrowserService, task_id: str, call_id: str) -> bool:
    """The user gave the page back from the visible window. False when it still asks for a sign-in: then nothing is saved, and the question stays."""
    async def look(session: Session) -> bool:
        tab = session.current()
        await session.settle(tab, 6)
        ask, form = _ask_of(session, call_id), await find_form(session, tab, await take_look(tab), code=True)
        if form is None:
            return True
        await _next(session, ask, form)
        ask.problem = "The page still asks for a sign-in."
        return False

    if not service.call(task_id, look, 30):
        return False
    _finish(service, task_id, call_id, "yes")
    return True


def _finish(service: BrowserService, task_id: str, call_id: str, answer: str) -> dict[str, Any]:
    """Keep the sign-in, if the user wants that and it surely worked, and let no card from before count for the new page.

    Whatever goes wrong here changes nothing about the sign-in itself, so it is told and not raised.
    """
    ask = _ask_of(service.session_of(task_id), call_id)
    unsure, sure = service.about_sign_ins(task_id).unsure, answer in ("yes", "likely")
    unsure.pop(ask.host, None) if answer == "yes" else unsure.update({ask.host: time.monotonic()})

    async def take(session: Session) -> tuple[Any, str, str, dict[str, Any]] | None:
        tab = session.current()
        session.forget_page()
        session.bindings.clear()
        session.touched = True
        host = service.rules.host_of(tab.page.url)
        if not (ask.save and sure) or not host or page_problem(session, tab):
            return None
        parts = urlsplit(tab.page.url)
        origin = f"{parts.scheme}://{parts.netloc}".lower()
        state = only_for(await tab.space.context.storage_state(indexed_db=True, credentials=False), host, origin)
        return None if is_empty(state) else (tab.space, host, origin, state)

    service.page_given_back(task_id)
    kept, problem = False, ""
    try:
        found = service.call(task_id, take, 30)
        if ask.save and sure:
            for host, (origin, name, password) in ask.entered.items():
                service.audit.write("system", task_id, event="password_saved", host=host)  # first: without a log nothing new is kept
                kept = service.logins.add(host, origin, name, password, ask.since[0]) or kept
        if found is not None:
            space, host, origin, state = found
            service.audit.write("system", task_id, event="signin_saved", host=host)
            version = service.sign_ins.add(host, origin, state, ask.since[1])
            kept = bool(version) or kept
            if version and space.host == host:
                space.version = version  # this page goes on with the new one
    except (BrowserError, LogFailure, OSError) as error:
        problem = str(error) if isinstance(error, BrowserError) else "Buddy could not write it down."
    ask.entered.clear()
    return {"saved": kept and not problem, "problem": problem}


async def _enter(session: Session, ask: Ask, name: str, secret: str) -> dict[str, Any]:
    tab = session.current()
    form = await find_form(session, tab, await take_look(tab), code=ask.kind == "code")
    for _step in range(_STEPS):
        if form is None:
            return {"state": "done", "answer": "unsure"}  # the page went on by itself
        if form.busy:
            raise BrowserError("The page is still busy. Try again in a moment.")
        if (form.host, form.origin) != (ask.host, ask.origin) or (form.kind == "code") != (ask.kind == "code"):
            return await _next(session, ask, form)
        look = await quietly(take_look(tab))
        was, sent, out = (tab.page.url, await _kept_by_site(session, tab, form.host)), tab.sent, look is not None and _WAY_OUT.search(_all_words(look)) is not None
        left = await _fill_in(session, tab, form, name, secret)
        if form.kind == "password":
            ask.entered[form.host] = form.origin, name, secret
        before, tab = form, session.current()
        form, waiting = await _after(session, tab, before, *was)
        problem = page_problem(session, tab)
        if problem or tab.page.url.startswith("chrome-error:"):
            reason = open_problem(session, tab.page.url, "") if session.problems else problem or "The next page could not be opened."
            return {"state": "again", "problem": f"The site led to a page that Buddy could not open. {reason}"}
        if spellings(secret).search(tab.page.url):  # a form that puts everything into the address
            await quietly(tab.page.evaluate("history.replaceState(null, '', location.pathname)"))
        if form is None:
            answer = await _let_in(session, tab, before.host, was[1], out)
            return {"state": "done", "answer": answer, "refused": answer == "no" and before.kind == "password"}
        if waiting:
            ask.kind, ask.has_name = form.kind, form.name is not None or ask.has_name
            return {"state": "again", "problem": "The site has not answered yet. It may still let you in, so wait a little before you try again."}
        if (form.host, form.origin) != (before.host, before.origin) or (form.kind == "code" and before.kind != "code"):
            return await _next(session, ask, form)
        if not (before.kind == "name" and form.kind == "password"):
            ask.kind, ask.has_name = form.kind, form.name is not None
            if before.kind != "code":  # a wrong code says nothing about the password
                ask.entered.pop(form.host, None)
            if not left or (tab is session.active and tab.sent == sent):
                return {"state": "again", "problem": "Nothing was sent. The button of the page did not react. Use the browser window."}
            return {"state": "again", "problem": "", "refused": before.kind == "password"}
    return {"state": "again", "problem": ""}


async def _next(session: Session, ask: Ask, form: Form) -> dict[str, Any]:
    ask.title = await quietly(session.current().page.title()) or ""
    ask.host, ask.origin, ask.kind, ask.has_name = form.host, form.origin, form.kind, form.name is not None
    ask.turn += 1
    return {"state": "next"}


async def _kept_by_site(session: Session, tab: Tab, host: str) -> tuple[Any, Any]:
    """What a site changes in the browser when it lets somebody in."""
    name = host_and_ports(host)[0]
    cookies = await quietly(tab.space.context.cookies()) or []
    return sorted((cookie["name"], cookie["value"]) for cookie in cookies if covers(cookie, name)), await quietly(tab.page.evaluate("JSON.stringify([{...localStorage}, {...sessionStorage}])"))


async def _let_in(session: Session, tab: Tab, host: str, kept: tuple[Any, Any], out: bool) -> str:
    """Whether the page shows that the sign-in worked: "yes", "likely", "unsure" or "no". That no form is there any more is not enough: a page about
    an error has none either. A way to sign out that was not there before (``out``) is a yes. Something new that the site keeps in the browser makes
    it likely: a page for a code may still follow."""
    look = await quietly(take_look(tab))
    if look is None or tab.latest >= 500:
        return "unsure"
    text, changed = _all_words(look), await _kept_by_site(session, tab, host) != kept
    if not out and _WAY_OUT.search(text) and tab.latest < 400:
        return "yes"
    if len(text) < SHORT_PAGE and _WRONG_WORDS.search(text):
        return "unsure" if changed or tab.latest == 404 else "no"
    if tab.latest >= 400 or SIGN_IN_PATH.search(urlsplit(tab.page.url).path):
        return "unsure"
    return "likely" if changed else "unsure"


async def _fill_in(session: Session, tab: Tab, form: Form, name: str, secret: str) -> bool:
    """One try, and never a second one by itself: too many wrong ones lock an account. False when it certainly did not leave."""
    async def handle(info: dict[str, Any]) -> Any:
        found = await handle_of(_place(tab, form.view, info))
        if found is None or session.service.rules.host_of(form.view.frame.url) != form.host:
            raise BrowserError("The page changed just now. Nothing was sent. Try again.")
        return found

    async def put(target: Any, text: str) -> None:
        await target.focus()
        if await target.evaluate("n => n.readOnly"):
            await target.click(timeout=2000, force=True, no_wait_after=True)
        await target.fill(text, timeout=5000)

    session.problems = []
    if form.name is not None:
        await put(await handle(form.name), name)
    last = form.secret or form.name
    target = await handle(last)
    if form.kind == "code":
        await target.focus()
        await target.evaluate("n => n.select && n.select()")
        await tab.page.keyboard.type(secret, delay=20)  # some sites have a box for each digit
    elif form.secret is not None:
        await put(target, secret)
    end = time.monotonic() + 2
    while True:  # many pages turn their button on only now
        await asyncio.sleep(0.15)
        about = await describe_element(_place(tab, form.view, last))
        if about is None:
            return True  # it went on by itself after the last digit
        button = (about.get("form") or {}).get("button")
        if button is not None and not button["disabled"]:
            break
        found, asleep = (None, True) if button is not None else await _go_button(tab, form, last)
        if found is not None:
            return await _send(found.click(timeout=5000, no_wait_after=True))  # not when something lies over the button
        if not asleep or time.monotonic() > end:
            break
    return await _send(target.press("Enter", timeout=5000, no_wait_after=True))


async def _send(step: Any) -> bool:
    """From here on the site may have the entry, so nothing is raised: what the page shows then counts."""
    try:
        await step
        return True
    except Exception:
        return False


async def _go_button(tab: Tab, form: Form, last: dict[str, Any]) -> tuple[Any, bool]:
    """For a page without a real form: the button behind the last field, and whether there is one that is still turned off."""
    look = await quietly(take_look(tab))
    view = next((view for view in look.frames if view.frame is form.view.frame and view.token == form.view.token), None) if look is not None else None
    at = next((index for index, info in enumerate(view.elements) if info["id"] == last["id"]), None) if view is not None else None
    if at is None:
        return None, False
    fitting = [info for info in view.elements[at + 1:] if info.get("kind") == "button" and len(label := str(info.get("label", ""))) <= 40
               and _GO_WORDS.search(label) and not _NOT_GO_WORDS.search(label)]
    ready = next((info for info in fitting if _usable(info)), None)
    return (await handle_of(_place(tab, view, ready)) if ready else None), bool(fitting) and ready is None


async def _after(session: Session, tab: Tab, before: Form, url: str, kept: tuple[Any, Any]) -> tuple[Form | None, bool]:
    """The form that the page shows after the entry, or None, and whether the site still owes an answer. The same form, or none, counts only
    when nothing moves any more."""
    began, still = time.monotonic(), 0
    await asyncio.sleep(0.3)
    while True:
        await session.settle(tab, 1.5)
        if session.closed or session.lost or tab.crashed or tab.page.is_closed():
            raise BrowserError(_GONE)
        look = await quietly(take_look(tab))
        form = await find_form(session, tab, look, code=True) if look is not None else before
        now = time.monotonic()
        if form is not None and not form.busy and (form.host, form.kind) != (before.host, before.kind):
            return form, False
        # A page that is a new one already may go on loading for ever. On the old one, a request that is open is the site's answer.
        waiting = look is None or (form is not None and form.busy) or (tab.page.url == url and any(started >= began - 1 for started in tab.asked.values()))
        if waiting and look is not None and form is None and await _kept_by_site(session, tab, before.host) != kept:
            waiting = False  # the site has let the user in, and its page keeps a line open for news
        if look is not None and form is None and tab.page.url != url and tab.asked and len(_all_words(look).strip()) < 40 and now - began < REACT_SECONDS:
            waiting = True  # the next page is still being built
        still = 0 if waiting else still + 1
        if still >= (2 if form is None else 3) or now - began > (ANSWER_SECONDS if waiting else REACT_SECONDS):
            return form, waiting
        await asyncio.sleep(0.5)
