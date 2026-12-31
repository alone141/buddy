"""Teach by showing: the user does a job in the visible window, and Buddy writes down the steps in words.

Only what the user really does counts, one line for each step. The recorder runs in a world of its own inside the page: the
page can neither see it nor send it anything. The text of a field stays in the page until Buddy has looked at what the field
is for, and never leaves it when the field is private or when there is any doubt. Nothing here reaches the model by itself:
the user reads the list first and can delete lines. What he typed stands in it as a placeholder until he says that the text itself may go.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from typing import Any, Awaitable, TYPE_CHECKING
from urllib.parse import urlsplit

from .engine import quietly
from .lesson import Lesson
from .page_script import READER_JS
from .private import private_field
from .reading import SIGN_IN_PATH

if TYPE_CHECKING:
    from .engine import BrowserService

KEEP_SECONDS = 30 * 60
_WORLD, _SEND = "buddy-teach", "buddyTeachStep"

# Runs in every frame before the page's own scripts. ``verdict`` is called by Buddy, in this world only.
_RECORDER_JS = r"""(() => {
  if (globalThis.buddyVerdict) return;
  const reader = %READER%, send = o => globalThis.%SEND%(JSON.stringify(o));
  const ask = n => JSON.parse(reader.queryAll(n, btoa(JSON.stringify({op: 'describe'})))[0].textContent);
  const flat = s => String(s ?? '').replace(/\s+/g, ' ').trim().slice(0, 300);
  // allowed: what the field said about itself when Buddy found it ordinary. A page can use one field again for something else.
  const allowed = new WeakMap(), asked = new Map(), secret = new WeakSet(), told = new WeakMap(), numbers = new Map();
  const waiting = new Map();  // by the number of the question: text that was finished before the answer came. It does not leave the page until then
  let next = 1;
  // ``signing``: the field itself is ordinary, but it stands on a page to sign in.
  globalThis.buddyVerdict = (id, ordinary, signing) => { if (signing) signPage = here(); const n = numbers.get(id)?.deref(); const as = asked.get(id); numbers.delete(id); asked.delete(id);
    if (n && !signing) ordinary ? allowed.set(n, as) : hide(n);
    const late = waiting.get(id); waiting.delete(id);
    if (n && ordinary && late && late.about === as && !secret.has(n) && !late.signingIn) send({...late.step, do: 'late'});
  };
  globalThis.buddyOpen = () => numbers.size;
  const real = e => { const n = e.composedPath()[0]; return n instanceof Element ? n : n && n.parentElement; };
  const above = n => {
    let last = '';
    for (const h of document.querySelectorAll('h1,h2,h3,h4,h5,h6,legend,[role=heading]')) if (h.compareDocumentPosition(n) & Node.DOCUMENT_POSITION_FOLLOWING) last = flat(h.textContent) || last;
    return mask(last);
  };
  // A page can repeat what a private field holds, on a button for example. There it is left out as well.
  const privates = [], hide = n => { if (!secret.has(n)) { secret.add(n); privates.push(new WeakRef(n)); } };
  const mask = s => { for (const ref of privates) { const held = ref.deref() ? flat(textOf(ref.deref())) : ''; if (held.length >= 3) s = s.split(held).join('(private)'); } return s; };
  const words = i => ({kind: i.kind, label: mask(flat(i.label))});
  const typing = n => n instanceof HTMLTextAreaElement || (n instanceof HTMLElement && n.isContentEditable)
    || (n instanceof HTMLInputElement && !['checkbox','radio','button','submit','reset','image','file','hidden','range','color'].includes(n.type));
  // Many sites carry a hidden form to sign in on every page. Only one that the user can see makes this a page to sign in.
  // It stays one until the address changes: many pages show the password in an ordinary field when the user asks for it.
  const seen = p => p.checkVisibility({visibilityProperty: true}), here = () => location.href.split('#')[0];
  let signPage = '';
  const signingIn = () => { if ([...document.querySelectorAll('input[type=password]')].some(seen)) signPage = here(); return signPage === here(); };
  setInterval(signingIn, 400);
  const fields = () => [...document.querySelectorAll('input,textarea')].filter(f => typing(f) && seen(f));
  // One box for each digit of a code, without a word about it: several small fields side by side.
  const boxed = n => { for (let p = n.parentElement, i = 0; p && i < 4; p = p.parentElement, i++) if ([...p.querySelectorAll('input')].filter(f => typing(f) && seen(f) && f.offsetWidth <= 90).length >= 4) return true; return false; };
  // The name to sign in with. Buddy keeps no text of it, only marks to cover it where later pages repeat it.
  const isName = (n, i) => !secret.has(n) && n.type !== 'password' && !/pass|pwd|[sş]ifre|parola|pin|kod|code/i.test([i.label, n.name, n.id].join(' ')) && (n.type === 'email' || /username|email/.test(n.autocomplete || '')
    || /user|e-?mail|login|name|kullan[ıi]c[ıi]|benutzer/i.test([i.label, n.name, n.id].join(' ')));
  const worked = new WeakMap();  // what stood in a field after the last real key, paste or drop of the user since he entered it
  const textOf = n => 'value' in n ? n.value : n.innerText;
  const editor = n => { while (n && n.parentElement && n.parentElement.isContentEditable) n = n.parentElement; return n; };
  const enter = n => {  // what is this field for? Asked before anything is typed into it
    if (!told.has(n)) told.set(n, textOf(n));
    worked.delete(n);
    if (n.type === 'password') hide(n);
    question(n);
  };
  const question = n => {  // and again whenever the page says something else about it. Once private, it stays private
    const hints = ask(n).hints, about = JSON.stringify(hints);
    if (allowed.get(n) === about || secret.has(n) || [...numbers].some(([id, ref]) => ref.deref() === n && asked.get(id) === about)) return;
    const id = next++; numbers.set(id, new WeakRef(n)); asked.set(id, about);
    send({do: 'field', id, hints});
  };
  const leave = n => {  // the final text, once for each change
    if (!worked.has(n)) return;  // what else is in it, the page put there
    const now = worked.get(n);
    if (told.get(n) === now) return;
    told.set(n, now);
    if (n.type === 'password') hide(n);
    const i = ask(n), open = !(String(now).trim().length <= 2 && boxed(n)) && allowed.has(n) && allowed.get(n) === JSON.stringify(i.hints) && !secret.has(n) && !signingIn();
    const step = {...words(i), under: above(n), hints: i.hints, signing: signingIn(), text: String(now).slice(0, 5000)};
    if (String(now).trim().length <= 2 && boxed(n)) step.boxed = true;
    const open_question = [...numbers].filter(([id, ref]) => ref.deref() === n && asked.get(id) === JSON.stringify(i.hints)).map(([id]) => id).pop();
    if (!open && open_question && !step.boxed) { step.held = next++; waiting.set(open_question, {step, about: asked.get(open_question), signingIn: signingIn()}); }
    if (!open && signingIn() && isName(n, i)) send({do: 'name', text: step.text});
    send({do: 'type', ...step, text: open ? step.text : null});
  };
  const listeners = [];  // a page that writes itself anew with document.open() takes them away, so they are set again and again
  const on = (name, fn, where = globalThis) => {
    const heard = e => { if (e.isTrusted) try { signingIn(); const n = real(e); if (n) fn(n, e); } catch {} };  // before the page itself hears of it
    if (where === globalThis) listeners.push([name, heard]);
    where.addEventListener(name, heard, true);
  };
  setInterval(() => { for (const [name, heard] of listeners) addEventListener(name, heard, true); }, 250);
  const inside = new WeakSet();  // shadow parts of the page. A change or a step from field to field in one is not told to the page around it
  const entered = n => {
    for (let r = n.getRootNode(); r instanceof ShadowRoot; r = r.host.getRootNode()) if (!inside.has(r)) { inside.add(r); on('change', changed, r); on('focusin', entered, r); on('focusout', left, r); }
    n = n.isContentEditable ? editor(n) : n; if (typing(n)) enter(n);
  };
  const left = n => { n = n.isContentEditable ? editor(n) : n; if (typing(n)) leave(n); };
  on('focusin', entered);
  on('pointerdown', () => {});  // only to look for a password field before the page can hide it
  on('input', n => { n = n.isContentEditable ? editor(n) : n; worked.set(n, textOf(n)); if (n.type === 'password') hide(n); if (typing(n)) question(n); });
  on('focusout', left);
  const changed = n => {
    if (n instanceof HTMLSelectElement) {
      const i = ask(n);
      send({do: 'choose', ...words(i), under: above(n), hints: i.hints, text: [...n.selectedOptions].map(o => flat(o.label)).join(', ')});
    } else if (n instanceof HTMLInputElement && ['checkbox', 'radio'].includes(n.type)) send({do: 'switch', ...words(ask(n)), under: above(n), on: n.checked});
    else if (n instanceof HTMLInputElement && n.type === 'file') send({do: 'file', ...words(ask(n)), under: above(n)});
    else if (n instanceof HTMLInputElement && ['range', 'color'].includes(n.type)) send({do: 'choose', ...words(ask(n)), under: above(n), hints: null, text: n.value});
    else if (typing(n)) leave(n);
  };
  on('change', changed);
  on('keydown', (n, e) => {
    if (e.key !== 'Enter' || e.repeat || !(n instanceof HTMLInputElement) || !typing(n)) return;
    leave(n); send({do: 'enter', ...words(ask(n)), under: above(n)});
  });
  on('click', (n, e) => {
    if (e.detail === 0 && !(n instanceof HTMLElement && n.matches(':is(:focus)'))) return;  // the browser presses a form's button by itself when Enter is pressed
    for (let p = n; p; p = p.parentElement || (p.getRootNode() instanceof ShadowRoot ? p.getRootNode().host : null)) {
      if (p instanceof HTMLSelectElement || p instanceof HTMLOptionElement || typing(p) || (p instanceof HTMLInputElement && ['checkbox','radio','file','range','color'].includes(p.type))) return;
      if (p instanceof HTMLLabelElement && p.control) return;  // its field tells
      const i = ask(p);
      if (i.kind !== 'element') {
        const short = /^\D*\d\D*$/.test(flat(i.label)) && flat(i.label).length <= 12;  // perhaps a key of a keypad, so Buddy also needs to know what is to be filled in
        return send({do: 'click', ...words(i), under: above(p), ...(short ? {signing: signingIn(), fields: fields().slice(0, 30).map(f => ask(f).hints)} : {})});
      }
    }
  });
  globalThis.buddyFinish = () => { let n = document.activeElement; while (n && n.shadowRoot && n.shadowRoot.activeElement) n = n.shadowRoot.activeElement; if (n && typing(n)) leave(n); };
})()"""


class Recorder:
    """Listens in every frame of the window. Used only on the browser's thread."""

    def __init__(self, service: BrowserService, lesson: Lesson) -> None:
        self.service, self.lesson = service, lesson
        self._worlds: list[tuple[Any, Any, int]] = []  # page, connection, context id
        self._following: set[Any] = set()
        self._sign_pages: dict[Any, str] = {}  # page -> the address at which a password field was seen
        self._held: dict[tuple[Any, int, int], int] = {}  # steps that wait for their text: connection, world and number -> step
        self._queue: asyncio.Queue[Awaitable[None]] = asyncio.Queue()  # one after the other, so that no click overtakes a text
        self._worker: asyncio.Task[None] | None = None

    async def attach(self, context: Any, page: Any) -> None:
        self._worker = asyncio.ensure_future(self._work())
        await self._follow(page, page)
        context.on("page", lambda other: asyncio.ensure_future(quietly(self._follow(other, other))))

    async def _work(self) -> None:
        while True:
            work = await self._queue.get()
            await quietly(asyncio.wait_for(work, 6))
            self._queue.task_done()

    async def _follow(self, page: Any, target: Any) -> None:
        """``target`` is the page, or a frame of another site, which the browser runs apart from the page."""
        if target in self._following:
            return
        self._following.add(target)
        try:
            link = await page.context.new_cdp_session(target)
        except Exception:
            self._following.discard(target)  # it belongs to the page now, but may go to another site later
            raise
        link.on("Runtime.executionContextCreated", lambda event: self._world(page, link, event["context"]))
        link.on("Runtime.bindingCalled", lambda event: self._heard(page, link, event))
        await link.send("Runtime.enable")
        await link.send("Runtime.addBinding", {"name": _SEND, "executionContextName": _WORLD})
        await link.send("Page.enable")
        source = _RECORDER_JS.replace("%READER%", READER_JS).replace("%SEND%", _SEND)
        await link.send("Page.addScriptToEvaluateOnNewDocument", {"source": source, "worldName": _WORLD, "runImmediately": True})
        if target is page:
            page.on("framenavigated", lambda frame: self._moved(page, frame))
            for frame in page.frames[1:]:
                await quietly(self._follow(page, frame))

    def _moved(self, page: Any, frame: Any) -> None:
        if frame is page.main_frame:
            self._queue.put_nowait(self._note_page(page, page.url))
        else:  # it fails for a frame that belongs to the page's own process, and such a frame is heard already
            asyncio.ensure_future(quietly(self._follow(page, frame)))

    async def _note_page(self, page: Any, address: str) -> None:
        if address.startswith(("http://", "https://")):
            await quietly(page.wait_for_load_state("domcontentloaded", timeout=4000))
            self.lesson.page(address, await quietly(page.title()) or "")

    def _world(self, page: Any, link: Any, context: dict[str, Any]) -> None:
        if context.get("name") == _WORLD:
            self._worlds.append((page, link, context["id"]))

    def _heard(self, page: Any, link: Any, event: dict[str, Any]) -> None:
        if event.get("name") != _SEND or (page, link, event["executionContextId"]) not in self._worlds:
            return
        told = json.loads(event["payload"])
        if told.get("do") == "field":
            asyncio.ensure_future(quietly(self._judge(page, link, event["executionContextId"], told)))
        else:
            self._queue.put_nowait(self._note(page, told, (link, event["executionContextId"], told.get("held"))))

    async def _asks_for_password(self, page: Any) -> str:
        """"now", "before" when that was earlier at the same address, or empty. In any frame of the page."""
        here = page.url.split("#")[0]
        if SIGN_IN_PATH.search(urlsplit(here).path):  # the first of two pages often asks only for the name
            return "now"
        for frame in page.frames:
            for field in await frame.query_selector_all("input[type=password]"):
                if await field.is_visible():
                    self._sign_pages[page] = here
                    return "now"
        return "before" if self._sign_pages.get(page) == here else ""

    async def _judge(self, page: Any, link: Any, context: int, told: dict[str, Any]) -> None:
        private = private_field(told.get("hints") or {"masked": True})
        signing = not private and bool(await self._asks_for_password(page))
        await link.send("Runtime.evaluate", {"contextId": context, "expression": f"buddyVerdict({int(told['id'])}, {json.dumps(not private and not signing)}, {json.dumps(signing)})"})

    async def _note(self, page: Any, told: dict[str, Any], held: tuple[Any, int, int]) -> None:
        if told.get("do") == "late":
            step = self._held.pop(held, None)
            return self.lesson.late(step, told) if step is not None else None
        if told.get("do") == "name":
            return self.lesson.withhold_name(str(told.get("text") or ""))
        reason = ""
        if told.get("do") == "type" and told.get("text") is None:  # the recorder may have seen a password field that was gone before Buddy looked
            reason = await self._asks_for_password(page) or ("before" if told.get("signing") and not private_field(told.get("hints") or {}) else "")
        self.lesson.event(told, reason)
        if told.get("held") and self.lesson.steps and not self.lesson.full:
            self._held[held] = self.lesson.steps[-1].id

    async def finish(self) -> None:
        """What was typed last and not left yet."""
        async def tell(link: Any, context: int, what: str) -> int:
            answer = await quietly(asyncio.wait_for(link.send("Runtime.evaluate", {"contextId": context, "expression": what}), 2))
            return int(((answer or {}).get("result") or {}).get("value") or 0)

        worlds = self._worlds[-50:]
        for _page, link, context in worlds:
            await tell(link, context, "buddyFinish()")
        end = time.monotonic() + 3
        while time.monotonic() < end and sum([await tell(link, context, "buddyOpen()") for _page, link, context in worlds]):
            await asyncio.sleep(0.1)  # fields that Buddy is still looking at
        await asyncio.sleep(0.2)
        await quietly(asyncio.wait_for(self._queue.join(), 10))

    def stop(self) -> None:
        """From any thread."""
        if self._worker is not None:
            try:
                self._worker.get_loop().call_soon_threadsafe(self._worker.cancel)
            except RuntimeError:
                pass  # the browser's thread has ended, and the worker with it
