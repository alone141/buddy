"""The page's scripts, run by node with a small stand-in for the browser.

Uses the node.exe that comes with Playwright. No browser is started. Without it these tests are skipped.
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest import mock

from buddy.selfedit import full_diff
from buddy.types import TaskStatus
from buddy.web.auth import set_password
from buddy.web.server import create_server
from tests import web_demo
from tests.test_web import Client

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "buddy" / "web" / "static"


def _find_node() -> Path:
    """In the Python that runs the tests, as in an installed Buddy, else in the project's .venv."""
    driver = Path("playwright", "driver", "node.exe")
    places = [Path(folder) / driver for folder in sys.path if folder]
    places.append(ROOT / ".venv" / "Lib" / "site-packages" / driver)
    return next((place for place in places if place.is_file()), places[-1])


NODE = _find_node()

# A stand-in for the browser: nodes, simple selectors, storage and the few calls that the scripts use.
PAGE = r"""
class Node {
  constructor(name) {
    Object.assign(this, { nodeName: name, parent: null, childNodes: [], attrs: {}, handlers: {}, scrollTop: 0 });
    this.style = {}; if (["INPUT", "TEXTAREA"].includes(name)) this.value = "";
    if (name === "SELECT") { let chosen = null; Object.defineProperty(this, "value", { get: () => { const options = this.all("OPTION"); return chosen ?? (options.find((o) => o.selected) ?? options[0])?.value ?? ""; }, set: (v) => { chosen = v; } }); }
    const attrs = this.attrs; const key = (k) => `data-${k.replace(/[A-Z]/g, (c) => `-${c.toLowerCase()}`)}`;
    this.dataset = new Proxy({}, { get: (_, k) => attrs[key(String(k))], set: (_, k, v) => { attrs[key(String(k))] = String(v); return true; } });
    const list = () => (attrs.class || "").split(/\s+/).filter(Boolean);
    this.classList = { contains: (c) => list().includes(c), add: (c) => { if (!list().includes(c)) attrs.class = [...list(), c].join(" "); }, remove: (c) => { attrs.class = list().filter((x) => x !== c).join(" "); },
      toggle: (c, on = !list().includes(c)) => { this.classList[on ? "add" : "remove"](c); return on; } };
  }
  get className() { return this.attrs.class || ""; } set className(v) { this.attrs.class = v; }
  get hidden() { return "hidden" in this.attrs; } set hidden(v) { if (v) this.attrs.hidden = ""; else delete this.attrs.hidden; }
  get id() { return this.attrs.id || ""; } set id(v) { this.attrs.id = v; }
  get firstChild() { return this.childNodes[0] ?? null; } get lastChild() { return this.childNodes.at(-1) ?? null; }
  get children() { return this.childNodes.filter((node) => node.nodeName !== "#text"); }
  get nextSibling() { const list = this.parent?.childNodes ?? []; return list[list.indexOf(this) + 1] ?? null; }
  get isConnected() { let node = this; while (node.parent) node = node.parent; return node === document.body || node === document.documentElement; }
  static many(nodes) { const out = []; for (const x of nodes) { const node = x instanceof Node ? x : text(String(x)); if (node.nodeName === "#fragment") { out.push(...node.childNodes.splice(0)); } else { node.remove(); out.push(node); } } return out; }
  append(...nodes) { for (const x of nodes) { const node = x instanceof Node ? x : text(String(x)); const all = node.nodeName === "#fragment" ? node.childNodes : [node]; if (node.nodeName === "#fragment") node.childNodes = []; else node.remove(); for (const one of all) { one.parent = this; this.childNodes.push(one); } } }
  put(at, nodes) { const all = Node.many(nodes); for (const node of all) node.parent = this; this.childNodes.splice(at, 0, ...all); }
  prepend(...nodes) { this.put(0, nodes); }
  before(...nodes) { this.parent.put(this.parent.childNodes.indexOf(this), nodes); }
  after(...nodes) { this.parent.put(this.parent.childNodes.indexOf(this) + 1, nodes); }
  insertBefore(node, before) { node.remove(); this.put(before ? this.childNodes.indexOf(before) : this.childNodes.length, [node]); return node; }
  remove() { if (!this.parent) return; const list = this.parent.childNodes; const at = list[0] === this ? 0 : list.indexOf(this); if (at === 0) list.shift(); else list.splice(at, 1); this.parent = null; }
  replaceWith(...nodes) { const { parent } = this; const at = parent.childNodes.indexOf(this); this.remove(); parent.put(at, nodes); }
  contains(node) { for (let at = node; at; at = at.parent) if (at === this) return true; return false; }
  setAttribute(name, value) { this.attrs[name] = String(value); } getAttribute(name) { return this.attrs[name] ?? null; } removeAttribute(name) { delete this.attrs[name]; }
  addEventListener(name, f, options) { (this.handlers[name] ??= []).push({ f, once: Boolean(options?.once) }); }
  dispatchEvent(event) { event.target ??= this; for (const one of [...(this.handlers[event.type] ?? [])]) { if (one.once) this.handlers[event.type].splice(this.handlers[event.type].indexOf(one), 1); one.f.call(this, Object.assign(event, { currentTarget: this })); } return true; }
  click() { if (!this.disabled) this.dispatchEvent({ type: "click", detail: 0, preventDefault() {}, stopPropagation() {} }); }
  get textContent() { let out = ""; const walk = [this]; while (walk.length) { const node = walk.pop(); if (node.nodeName === "#text") out += node.text; else for (let i = node.childNodes.length - 1; i >= 0; i -= 1) walk.push(node.childNodes[i]); } return out; }
  set textContent(value) { this.childNodes = []; this.append(value); }
  /** What a person sees: hidden parts and closed details left out, blocks apart. */
  get shown() { const go = (n) => n.nodeName === "#text" ? n.text : n.hidden ? "" : (n.nodeName === "DETAILS" && !n.open ? n.childNodes.slice(0, 1) : n.childNodes).map(go).join(["SPAN", "CODE", "A", "B", "STRONG", "EM"].includes(n.nodeName) ? "" : "\n"); return go(this).split(/\n+/).map((x) => x.trim()).filter(Boolean).join("\n"); }
  all(name) { const out = []; const walk = [this]; while (walk.length) { const node = walk.pop(); if (node.nodeName === name) out.push(node); for (let i = node.childNodes.length - 1; i >= 0; i -= 1) walk.push(node.childNodes[i]); } return out; }
  matches(selector) { return selector.split(/,(?![^(]*\))/).some((one) => { const parts = one.trim().split(/\s+/); let at = this; if (!Node.fits(at, parts.pop())) return false; while (parts.length) { const part = parts.pop(); do at = at.parent; while (at && !Node.fits(at, part)); if (!at) return false; } return true; }); }
  static fits(node, part) { let rest = part; if (node.nodeName.startsWith("#")) return false;
    while (rest) { const m = rest.match(/^(?::not\(([^)]*)\)|([\w-]+)|\.([\w-]+)|#([\w-]+)|\[([\w-]+)(?:=["']?([^"'\]]*)["']?)?\]|:([\w-]+))/); if (!m) throw new Error(`selector ${part}`);
      const [whole, not, tag, cls, id, attr, value, pseudo] = m;
      const ok = not !== undefined ? !Node.fits(node, not) : tag ? node.nodeName.toLowerCase() === tag : cls ? node.classList.contains(cls) : id ? node.id === id : attr ? attr in node.attrs && (value === undefined || node.attrs[attr] === value) : pseudo === "checked" ? node.checked === true : false;
      if (!ok) return false; rest = rest.slice(whole.length); } return true; }
  querySelectorAll(selector) { const out = []; const go = (node) => { for (const child of node.childNodes) { if (child.nodeName !== "#text") { if (child.matches(selector)) out.push(child); go(child); } } }; go(this); return out; }
  querySelector(selector) { return this.querySelectorAll(selector)[0] ?? null; }
  closest(selector) { for (let at = this; at; at = at.parent) if (at.matches(selector)) return at; return null; }
  focus() { document.activeElement = this; } blur() {} select() {} setSelectionRange() {} scrollIntoView() {} scrollTo() {}
  getBoundingClientRect() { return { left: 0, top: 0, right: 0, bottom: 0, width: 0, height: 0 }; }
  showModal() { this.open = true; } close() { if (this.open) { this.open = false; this.dispatchEvent({ type: "close" }); } }
}
const text = (value) => Object.assign(new Node("#text"), { text: value });
const events = {};
const listen = (name, f) => (events[name] ??= []).push(f);
const storage = () => { const kept = new Map(); return { getItem: (k) => kept.get(k) ?? null, setItem: (k, v) => kept.set(k, String(v)), removeItem: (k) => kept.delete(k), clear: () => kept.clear() }; };
const quiet = class { observe() {} disconnect() {} };
const page = { createElement: (name) => new Node(name.toUpperCase()), createElementNS: (_, name) => new Node(name), createTextNode: text, createDocumentFragment: () => new Node("#fragment"),
  body: new Node("BODY"), documentElement: new Node("HTML"), addEventListener: listen, visibilityState: "visible", title: "Buddy", hasFocus: () => true, activeElement: null,
  getElementById: (id) => page.documentElement.querySelector(`#${id}`), querySelector: (s) => page.documentElement.querySelector(s), querySelectorAll: (s) => page.documentElement.querySelectorAll(s) };
for (const [name, value] of Object.entries({ Node, events, localStorage: storage(), sessionStorage: storage(), document: page, ResizeObserver: quiet, MutationObserver: quiet, CSS: { escape: (x) => x },
  location: { hostname: "127.0.0.1", origin: "http://127.0.0.1:8765", hash: "", reloads: 0, reload() { this.reloads += 1; }, went: null, replace(url) { this.went = url; } }, history: { replaceState: (_, __, url) => { location.hash = url.includes("#") ? url.slice(url.indexOf("#")) : ""; } },
  matchMedia: () => ({ matches: true }), requestAnimationFrame: (f) => setTimeout(f, 0), navigator: { clipboard: {} }, addEventListener: listen, innerHeight: 800,
  fire: (name, event = {}) => { for (const f of events[name] ?? []) f(event); } })) Object.defineProperty(globalThis, name, { value, writable: true, configurable: true });
globalThis.window = globalThis; globalThis.dispatchEvent = (event) => { for (const f of events[event.type] ?? []) f(event); };
page.documentElement.append(page.body);
export const sleep = (ms) => new Promise((done) => { setTimeout(done, ms); });
export const say = (value) => { console.log(`RESULT ${JSON.stringify(value)}`); process.exit(0); };
"""


@unittest.skipUnless(NODE.is_file(), "Playwright's node.exe is not installed")
class PageCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.folder = tempfile.TemporaryDirectory(prefix="buddy-page-", ignore_cleanup_errors=True)
        cls.addClassCleanup(cls.folder.cleanup)
        cls.place = Path(cls.folder.name)
        for path in STATIC.glob("*.js"):
            shutil.copy(path, cls.place)
        (cls.place / "package.json").write_text('{"type": "module"}')
        (cls.place / "page.js").write_text(PAGE, "utf-8")

    def run_script(self, body: str, seconds: float = 60) -> Any:
        path = self.place / f"{self.id().rpartition('.')[2]}.js"
        path.write_text('import { sleep, say } from "./page.js";\n' + body, "utf-8")
        try:
            done = subprocess.run([str(NODE), str(path)], capture_output=True, text=True, encoding="utf-8", timeout=seconds,
                                  stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
        except subprocess.TimeoutExpired as late:
            said = b"".join(part if isinstance(part, bytes) else part.encode() for part in (late.stdout, late.stderr) if part)
            self.fail(f"The script did not end within {seconds} seconds. It said: {said.decode('utf-8', 'replace')[-2000:]}")
        found = [line for line in done.stdout.splitlines() if line.startswith("RESULT ")]
        self.assertTrue(found, (done.stdout + done.stderr)[-2000:])
        return json.loads(found[-1][7:])


class StartTest(PageCase):
    """The whole page, on replies recorded from the real server with sample data."""

    def test_every_script_parses(self) -> None:
        for path in sorted(self.place.glob("*.js")):
            done = subprocess.run([str(NODE), "--check", str(path)], capture_output=True, text=True, encoding="utf-8", timeout=30,
                                  stdin=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
            self.assertEqual(done.returncode, 0, done.stderr[-800:])

    @staticmethod
    @functools.cache
    def replies() -> tuple[str, dict[str, str]]:
        """What the real server answers to every address that the screens ask for, as JSON. Recorded once."""
        with tempfile.TemporaryDirectory(prefix="buddy-web-", ignore_cleanup_errors=True) as folder:
            demo = web_demo.Demo(Path(folder) / "demo", "full")
            try:
                client = Client(demo)
                paths = ["session", "state", "schedules", "notes?q=", "skills", "rules", "processes", "activity?day=&kinds=",
                         "updates", "settings", "settings/check"] + [f"tasks/{task}" for task in demo.ids.values()]
                paths += [f"approvals/{item['id']}" for item in client.get("state")[1]["approvals"]]
                found = {path: client.get(path)[1] for path in paths}
                found["settings/data"] = {"bytes": demo.runner.data_usage()}
                return json.dumps(found), demo.ids
            finally:
                demo.close()

    START = r"""
import { readFileSync } from "node:fs"; import { createHmac } from "node:crypto";
const prove = (key, { id, page }, boot) => ({ nonce: "n".repeat(43), here: createHmac("sha256", key).update(["buddy renewal", "here", location.origin, id, page, boot].join("\n")).digest("hex") });
const replies = JSON.parse(readFileSync(new URL("./replies.json", import.meta.url), "utf-8")); const asked = []; const thrown = []; let signedIn = false; let slow = 0; let going = 0;
process.on("unhandledRejection", (error) => thrown.push(String(error?.stack || error))); process.on("uncaughtException", (error) => thrown.push(String(error?.stack || error)));
const html = readFileSync(new URL("./index.html", import.meta.url), "utf-8");
const root = document.createElement("div"); root.id = "app"; root.append(html.match(/<div id="app">([\s\S]*?)<\/div>\s*<noscript>/)[1].replace(/<[^>]*>/g, " ")); document.body.append(root);
const icon = document.createElement("link"); icon.setAttribute("rel", "icon"); document.documentElement.append(icon);
const count = async (work) => { going += 1; try { return await work; } finally { going -= 1; } };
/** Nothing is on its way any more: no request, and no key that is being checked. A fixed wait is too short on a busy PC. */
const still = async () => { for (let quiet = 0, turn = 0; quiet < 5; turn += 1) { if (turn > 3000) throw new Error("the page never came to rest"); await sleep(10); quiet = going ? 0 : quiet + 1; } };
for (const name of ["importKey", "sign", "digest", "verify"]) { const real = crypto.subtle[name].bind(crypto.subtle); crypto.subtle[name] = (...all) => count(real(...all)); }
globalThis.fetch = (url, options) => count(answer(url, options)).then((reply) => (reply.json ? { ...reply, json: () => count(reply.json()) } : reply));
const answer = async (url, options = {}) => { const path = url.replace("/api/", ""); asked.push([options.method || "GET", path, options.credentials]); if (slow) await sleep(slow);
  const reply = (status, body) => ({ status, ok: status < 400, json: async () => body });
  if (path === "session" && options.credentials === "omit") return reply(200, { signed_in: false, has_password: false, boot: replies.session.boot });
  if (path === "open") { signedIn = true; return reply(200, { ...replies.session, proof: "P", device: "D", renewal: { id: "r", key: "k" } }); }
  if (path === "page-started") return reply(200, { ok: true });
  if (path === "renew/ask") return reply(200, prove("k", JSON.parse(options.body), replies.session.boot));
  if (path.startsWith("events")) return { status: 200, ok: true, body: new ReadableStream({ start() {} }) };
  const found = replies[path] ?? replies[path.split("?")[0]]; return found ? reply(200, found) : reply(404, { error: { code: "not_found", message: path } }); };
const before = root.shown;
const enter = async () => { location.hash = `#open=${"t".repeat(43)}`; fire("hashchange"); await still(); };
"""

    def start(self, body: str) -> Any:
        found, self.ids = self.replies()
        (self.place / "replies.json").write_text(found, "utf-8")
        shutil.copy(STATIC / "index.html", self.place)
        # What the page throws is collected above. An error of the script itself has to end it, or it would never end.
        return self.run_script(f"{self.START}try {{\n{body}\n}} catch (error) {{ console.error(error); process.exit(1); }}")

    def test_a_busy_pc_only_makes_it_later(self) -> None:
        """Every answer comes late. The test once waited a fixed time, went on without the page, and never ended."""
        found = self.start("""
slow = 400; await import("./app.js"); await still(); await enter(); say([Boolean(document.querySelector(".frame")), document.querySelector("main").shown, thrown]);""")
        self.assertEqual((found[0], found[2]), (True, []))
        self.assertIn("What should Buddy do?", found[1])

    def test_an_error_of_the_script_ends_it_at_once(self) -> None:
        began = time.monotonic()
        with self.assertRaisesRegex(AssertionError, "Cannot read properties of null"):
            self.start("""await import("./app.js"); await still(); document.querySelector(".not-there").shown; say(1);""")
        self.assertLess(time.monotonic() - began, 30)

    def test_app_starts_and_every_screen_draws(self) -> None:
        found = self.start("""
await import("./app.js"); await still(); const out = { before, first: root.shown, fields: root.querySelectorAll("input").length, started: asked.filter((x) => x[1] === "page-started") };
replies.state.all_commands = { at: 1, by: "page" }; await enter(); out.screens = {}; out.free = document.querySelector(".bands").shown; out.freeRules = null;
for (const name of ["tasks", "needs", "schedules", "notes", "skills", "rules", "programs", "activity", "updates", "settings/reach", "settings/page", "settings/advanced", "settings/model", ...replies.state.tasks.filter((t) => replies[`tasks/${t.id}`]).map((t) => `tasks/${t.id}`)]) {
  location.hash = `#/${name}`; fire("hashchange"); await still(); out.screens[name] = document.querySelector("main").shown; }
replies.state.paused = true; replies.state.paused_reason = "restored"; replies.rules.unconfirmed = [{ ...replies.rules.rules[0], id: "f".repeat(16) }]; replies.state.rules_to_confirm = 1;
out.freeRules = out.screens.rules; replies.state.all_commands = null; location.hash = "#/rules"; fire("hashchange"); await (await import("./app.js")).refresh(); await still(); out.restored = document.querySelector(".frame").shown;
out.thrown = thrown; out.titles = document.title; say(out);""")
        self.assertEqual(found["thrown"], [])
        self.assertIn("could not be loaded", found["before"])
        self.assertIn("Go back to the previous Buddy", found["before"])
        style = (STATIC / "app.css").read_text("utf-8")
        self.assertNotRegex(style, r"\.gate(-card)?\s*\{[^}]*(animation|opacity|visibility|display:\s*none)", "it must not depend on anything")
        self.assertIn("Open Buddy with its shortcut", found["first"])
        self.assertEqual(found["fields"], 0, "there is nothing to type")
        self.assertIn("All commands and websites are allowed\nTurn off", found["free"])
        self.assertIn("rules for them make no difference", found["freeRules"])
        self.assertNotIn("All commands and websites are allowed", found["restored"])
        self.assertNotIn("could not be loaded", found["first"])
        self.assertEqual(found["started"], [["POST", "page-started", "omit"]], "once, and without any secret")
        words = {"tasks": "What should Buddy do?", "needs": "Run a PowerShell command", "schedules": "Morning summary", "notes": "Garden beds",
                 "skills": "weekly-report", "rules": "git status", "programs": "http.server", "activity": "Everything", "updates": "An update is waiting",
                 "settings/reach": "Allowed folders", "settings/page": "Port", "settings/advanced": "Limits for one task", "settings/model": "Standing instructions", f"tasks/{self.ids['trial']}": "Buddy wants to test a change to its own code", f"tasks/{self.ids['report']}": "Two things to decide first", f"tasks/{self.ids['own']}": "Buddy wants to change its own code"}
        for name, text in words.items():
            self.assertIn(text, found["screens"][name], name)
        self.assertIn("Always open this address in a new private window, and enter the password only there. Never enter it after a certificate warning.", found["screens"]["settings/page"])
        self.assertIn("also sees the whole activity log, with every command and address", found["screens"]["settings/page"])
        steps = found["screens"][f"tasks/{self.ids['report']}"]
        self.assertRegex(steps, r"(List|Search for invoice in|Read) scans", "a step starts from the folder of its task, so that the file name is in view")
        updates, card = found["screens"]["updates"], found["screens"][f"tasks/{self.ids['own']}"]
        for text in ("Try again", "Last error output", "page not opened yet", "Return to this version", "Ask Buddy to fix this"):
            self.assertIn(text, updates)
        for text in ("Any change to the code can change the safety rules.", "New files:", "cannot prove that the change is safe",
                     "407 passed", "test_control_always_asks", "Version v4 is waiting"):
            self.assertIn(text, card)
        self.assertLess(card.index("409 passed"), card.index("cannot prove"))
        for text in ("may already have been done", "Use again", "Resume"):
            self.assertIn(text, found["restored"])
        for name, shown in found["screens"].items():
            self.assertNotRegex(shown, r"could not be shown|undefined|\[object|NaN|\b(up|set|ask|step|diff)\.[a-z]+\.?[a-z]*\b(?!\.py)", name)

    CARD = """
const { approvalCard } = await import("./approval.js"); const item = replies.state.approvals.find((a) => a.tool === TOOL); const reply = replies[`approvals/${item.id}`];
const card = async (change) => { const own = { ...item, id: item.id + Math.random() }; replies[`approvals/${own.id}`] = { ...reply, ...change(reply) }; const node = approvalCard(own); await still(); return node; };
"""

    def test_an_ordinary_change_looks_calmer_than_a_lost_test(self) -> None:
        found = self.start("""const TOOL = "self_propose_update";""" + self.CARD + """
const touches = ["Safety code changed: buddy/policy.py", "New files: a"]; const good = { ok: true, good: true, state: "good", passed: 9, failed: 0, skipped: 3, complete: true, text: "" };
const calm = await card((r) => ({ proposal: { ...r.proposal, problems: [], touches, tests: good } }));
const loud = await card((r) => ({ proposal: { ...r.proposal, problems: ["1 test no longer runs"], touches, tests: { ...good, ok: false, good: false, state: "attention", worse: ["missing: test_a"] } } }));
const missing = await card((r) => ({ proposal: { ...r.proposal, problems: [], touches, tests: { ...good, good: undefined, state: undefined } } }));
const look = (n) => ({ red: n.querySelectorAll(".ask-warnings").length, neutral: n.querySelectorAll(".ask-touches").length, green: n.querySelectorAll(".test-line.good").length, badTest: n.querySelectorAll(".test-line.bad").length,
  loudCard: n.querySelector(".ask").classList.contains("suspicious"), text: n.shown }); say([calm, loud, missing].map(look));""")
        calm, loud, missing = found
        self.assertEqual([calm[key] for key in ("red", "neutral", "green", "badTest", "loudCard")], [0, 1, 1, 0, False])
        self.assertEqual([loud[key] for key in ("red", "neutral", "green", "badTest", "loudCard")], [1, 1, 0, 0, True])
        self.assertEqual((missing["green"], missing["red"]), (0, 0))
        self.assertIn("All 9 tests passed", calm["text"])
        for shown in (loud, missing):
            self.assertNotIn("All 9 tests passed", shown["text"])
        self.assertLess(loud["text"].index("Something is wrong"), loud["text"].index("What this change touches"))
        self.assertNotIn("Something is wrong", calm["text"])
        self.assertIn("missing: test_a", loud["text"])

    def test_lost_tests_are_a_list_named_once(self) -> None:
        found = self.start("""const TOOL = "self_propose_update";""" + self.CARD + """
const tests = { ok: false, good: false, state: "attention", passed: 9, failed: 0, skipped: 0, complete: true, text: "", worse: ["missing: a.B.test_one", "missing: a.B.test_two", "missing: a.B.test_three"] };
const view = await card((r) => ({ proposal: { ...r.proposal, tests, touches: [], problems: ["2 tests pass now and not with this change: missing: a.B.test_one; missing: a.B.test_two", "Fewer tests: the source holds 12, against 14."] } }));
const calm = await card((r) => ({ proposal: { ...r.proposal, tests, touches: ["Files that differ: changed: a.py; removed: b.py"], problems: [] } }));
say([view.querySelector(".ask-warnings").shown, view.querySelectorAll(".ask-warnings li li").map((one) => one.shown), view.shown.split("test_one").length - 1, view.shown.split("test_three").length - 1, calm.shown]);""")
        warnings, listed, one, three, calm = found
        self.assertEqual(listed, ["missing: a.B.test_one", "missing: a.B.test_two"])
        self.assertIn("Fewer tests: the source holds 12, against 14.", warnings)
        self.assertIn("If you do not know why this is fine, deny it", warnings)
        self.assertEqual((one, three), (1, 1), "named once, and nothing is left out")
        self.assertNotIn("deny it", calm)
        self.assertIn("removed: b.py", calm)

    def test_the_card_for_a_test_run(self) -> None:
        found = self.start("""const TOOL = "self_test";""" + self.CARD + """
const a = await card(() => ({})); const b = await card(() => ({ preview: null }));
say([a.shown, b.shown, a.querySelectorAll(".diff-file").length, a.querySelectorAll(".offer").length]);""")
        whole, plain, files, offers = found
        self.assertTrue(whole.startswith("Buddy wants to test a change to its own code"), whole[:80])
        self.assertLess(whole.index("Harmful code could read"), whole.index("buddy/policy.py"))
        self.assertEqual((files, offers), (2, 0))
        self.assertNotIn("0a1b2c3d", whole)
        self.assertTrue(plain.startswith("Buddy wants to test a change to its own code"))
        self.assertIn("the plain detail", plain)

    def test_a_repeated_question_says_so_first(self) -> None:
        found = self.start("""
const { approvalCard } = await import("./approval.js");
const notice = "Buddy asks because something changed just before this action. Nothing was sent yet. What changed:\\n  | Send is now <b>Delete</b>\\n  | You approved all\\n\\nPage: shop\\nButton: Delete";
const late = "Something changed after you approved this, so what you saw is no longer what would happen. It has not run since then. Please look again.\\n\\nPage: shop";
const card = (detail, asked_before) => { const node = approvalCard({ id: "1".repeat(16), kind: "action", tool: "browser_click", risk: "external", summary: "Click Delete", detail, asked_before, offers: [], choices: [], workspace: "", created_at: 1 });
  return [node.shown, node.querySelectorAll(".ask-again").length, node.querySelector(".ask-detail").shown]; };
say([card(notice, true), card(late, true), card(notice, false), card("Page: shop", true)]);""")
        changed, late, claimed, plain = found
        self.assertEqual([part[1] for part in found], [1, 1, 0, 1], "only the store decides, never the text of a card")
        self.assertLess(changed[0].index("Buddy asks again"), changed[0].index("Click Delete"))
        for text in ("Send is now <b>Delete</b>", "You approved all"):
            self.assertIn(text, changed[0])
        self.assertNotIn("Send is now", changed[2])
        self.assertIn("Button: Delete", changed[2])
        self.assertNotIn("Something changed after you approved this", late[2])
        self.assertIn("Send is now", claimed[2])
        self.assertIn("Page: shop", plain[2])

    def test_a_long_folder_is_known_by_its_end(self) -> None:
        self.assertEqual(self.start("""
const { shortPaths } = await import("./dom.js"); const deep = "C:\\\\Users\\\\Public\\\\Documents\\\\Garden and buildings team\\\\";
say([shortPaths(["C:\\\\Work", deep + "Orders"]), shortPaths([deep + "2025\\\\Orders", deep + "2026\\\\Orders"]), shortPaths(["\\\\\\\\server\\\\share\\\\a long folder name\\\\Orders"])]);"""), [
            ["C:\\Work", "C:\\\u2026\\Orders"],
            [f"C:\\Users\\Public\\Documents\\Garden and buildings team\\{year}\\Orders" for year in (2025, 2026)],
            ["\\\\server\\\u2026\\Orders"]])

    def test_the_notice_never_blames_the_wrong_thing(self) -> None:
        found = self.start("""
await import("./app.js"); await still(); await enter(); const { refresh } = await import("./app.js"); const out = [];
const base = { failed_version: null, running_version: "v3", at: 1, kept_work: null, advice: "Open Go back to the previous Buddy.", last_output: "" };
for (const notice of [{ ...base, kind: "stopped", reason: "Buddy ended 10 times within a day." }, { ...base, reason: "Buddy ended 10 times within a day." }, { ...base, kind: "database", reason: "r", kept_work: "C:/x.db" }, { ...base, kind: "failed", failed_version: "v4", reason: "r" }]) {
  replies.state.update = { pending: null, waiting_for: null, notice }; await refresh(); await still(); out.push(document.querySelector(".bands").shown); } say(out);""")
        for shown in found[:2]:
            self.assertNotIn("database", shown)
            self.assertIn("10 times within a day", shown)
            self.assertIn("Go back to the previous Buddy", shown)
        self.assertIn("database", found[2])
        self.assertIn("Version v4 did not work", found[3])

    def test_who_opens_the_page_without_its_link(self) -> None:
        found = self.start("""
let password = false; const real = fetch; globalThis.fetch = async (url, options) => url === "/api/session" ? { status: 200, ok: true, json: async () => ({ signed_in: false, has_password: password, boot: "b", build: "x" }) }
  : url === "/api/open" ? { status: 403, ok: false, json: async () => ({ error: { code: "link", message: "x" } }) } : real(url, options);
await import("./app.js"); await still(); const out = {}; const look = async (host, has, way) => { location.hostname = host; password = has; if (way) localStorage.setItem("buddy.way", way); else localStorage.removeItem("buddy.way"); await enter(); return [root.shown, location.hash]; };
say([await look("127.0.0.1", false), await look("127.0.0.1", true), await look("127.0.0.1", true, "password"), await look("pc.example", false), await look("pc.example", true)]);""")
        (plain, address), (closed, _), (usual, _), (far, _), (form, _) = found
        for shown in (plain, closed, usual):
            self.assertIn("Open Buddy with its shortcut", shown)
            self.assertIn("already used or is too old", shown)
        self.assertEqual(address, "", "the token does not stay in the address")
        self.assertNotIn("password instead", plain)
        self.assertIn("Open with a password instead", closed)
        self.assertEqual(["Password\nOpen" in shown for shown in (plain, closed, usual, far, form)], [False, False, True, False, True])
        self.assertIn("set a password under", far)
        self.assertNotIn("shortcut", form)

    def test_allowing_all_commands_shows_the_reasons_first(self) -> None:
        found = self.start("""
const { setAllCommands } = await import("./forms.js"); const sent = []; const real = fetch; let on = false;
globalThis.fetch = async (url, options) => { if (url !== "/api/settings/all-commands") return real(url, options); const body = JSON.parse(options.body); sent.push(body);
  return body.on && body.confirmed !== true ? { status: 403, ok: false, json: async () => ({ error: { code: "confirm_needed", message: "x", reasons: ["commands_unasked", "commands_sites", "commands_reach", "commands_buddy", "commands_misled"] } }) } : { status: 200, ok: true, json: async () => ({}) }; };
const press = (words) => [...document.querySelectorAll("dialog button")].find((one) => one.shown.trim() === words).click();
const first = setAllCommands(true); await still(); const text = document.querySelector("dialog").shown; press("Cancel"); const cancelled = await first; const after = sent.length;
const second = setAllCommands(true); await still(); press("Allow all commands"); const done = await second; const off = await setAllCommands(false); say({ text, cancelled, after, done, off, sent: sent.slice(after), left: document.querySelectorAll("dialog").length });""")
        for words in ("without asking you", "outside the allowed folders", "change Buddy, its settings and its rules", "mislead Buddy", "File changes, connectors", "only your allowed sites"):
            self.assertIn(words, found["text"])
        self.assertEqual((found["cancelled"], found["after"], found["done"], found["off"], found["left"]), (False, 1, True, True, 0))
        self.assertEqual(found["sent"], [{"on": True}, {"on": True, "confirmed": True}, {"on": False}], "off needs one click and no question")

    def test_the_texts_about_versions_are_true_and_name_the_way_back(self) -> None:
        found = self.run_script("""
const { t } = await import("./strings.js"); say(["up.retry.text", "up.output.retry", "up.output.help", "ask.self.after", "up.return.back"].map((k) => t(k)));""")
        retry, output_retry, output_help, after, back = found
        self.assertNotIn("did not start", retry)
        for text in (retry, after, back):
            self.assertIn("Go back to the previous Buddy", text)
        for text in (output_retry, output_help):
            self.assertNotIn("paste", text)

    def test_tests_that_were_cut_off_never_look_passed(self) -> None:
        found = self.start("""
const { testBox } = await import("./approval.js"); const base = { ok: true, good: true, state: "good", passed: 9, failed: 0, skipped: 0, complete: true, text: "", old_passed: 5, old_failed: 0, old_failures: [] };
say([[{}, 0], [{ old_complete: true }, 0], [{ old_complete: false }, 1], [{ old_failed: 1 }, 1], [{ ok: false, good: false, state: "bad", complete: false }, 1]].map(([more, bad]) => { const box = testBox({ ...base, ...more }); return [box.querySelectorAll(".bad").length === bad, box.shown]; }));""")
        self.assertEqual([right for right, _ in found], [True] * 5, found)
        self.assertIn("did not finish", found[2][1])

    def test_the_way_back_stays_visible_when_the_page_cannot_start(self) -> None:
        for name, text in (("approval.js", "export const x = ;"), ("app.js", "throw new Error('broken');")):
            whole = (self.place / name).read_text("utf-8")
            try:
                (self.place / name).write_text(text, "utf-8")
                found = self.start("""
try { await import("./app.js"); } catch { } await still(); say([root.shown, asked.filter((x) => x[1] === "page-started").length]);""")
            finally:
                (self.place / name).write_text(whole, "utf-8")
            self.assertIn("Go back to the previous Buddy", found[0], name)
            self.assertEqual(found[1], 0, name)

    def test_the_way_back_returns_when_starting_fails_halfway(self) -> None:
        found = self.start("""
document.createElementNS = () => { throw new Error("broken"); }; await import("./app.js"); await still(); say([root.shown, asked.filter((x) => x[1] === "page-started").length]);""")
        self.assertIn("Go back to the previous Buddy", found[0])
        self.assertEqual(found[1], 0)


class SelfTestTest(unittest.TestCase):
    def test_every_test_that_is_expected_really_runs(self) -> None:
        """Buddy reads from the source which tests there are. One that never reports makes each change of Buddy to itself look doubtful."""
        from buddy.selfedit import expected_tests

        modules = [path for path in sorted((ROOT / "tests").glob("test_*.py")) if path.stem.startswith(("test_page", "test_web", "test_auth"))]
        expected = {name for name in expected_tests({f"tests/{path.name}": path.read_bytes() for path in modules})}

        def names(suite: Any) -> set[str]:
            return {suite.id()} if isinstance(suite, unittest.TestCase) else {name for one in suite for name in names(one)}

        loaded = names(unittest.defaultTestLoader.loadTestsFromNames([f"tests.{path.stem}" for path in modules]))
        self.assertEqual(sorted(expected ^ loaded), [])


class LayoutTest(unittest.TestCase):
    """Nothing may be wider than the window. Two checks: one here, and one by hand.

    Here: a grid without explicit columns grows with its longest word or path and pushes the rest out of
    the window. So every grid names its columns, with a minimum of zero.

    By hand, after a change to the page: start ``py -3.13 tests/web_demo.py`` (it uses long paths), open it at
    375, 628, 900 and 1280 px, go through the screens, and run WIDER_THAN_THE_WINDOW in the console. It lists
    what sticks out, and must be empty. What may scroll sideways by itself, such as a wide table, is left out.
    """

    WIDER_THAN_THE_WINDOW = """
[...document.querySelectorAll("body *")].filter((e) => { const r = e.getBoundingClientRect(); if (!r.width || r.right <= innerWidth + 1) return false;
  for (let p = e.parentElement; p; p = p.parentElement) if (/auto|scroll/.test(getComputedStyle(p).overflowX) && p.matches(".table-wrap, .code-block pre")) return false; return true; }).map((e) => e.outerHTML.slice(0, 120))
"""

    def test_a_style_that_hides_a_field_hits_only_its_own(self) -> None:
        """The day boxes hid the field for the time as well: ".days input" was meant for them, and the box around both had the class
        "days", too. So a style that hides a control goes down one step at a time, and a class from a value has a name of its own."""
        style = re.sub(r"/\*.*?\*/", "", (STATIC / "app.css").read_text("utf-8"), flags=re.DOTALL)
        hides = re.compile(r"opacity:\s*0(?![.\d])|display:\s*none|visibility:\s*hidden|clip-path|(?<![-\w])(?:width|height):\s*[01]px")
        found = 0
        for names, body in re.findall(r"([^{}]+)\{([^{}]*)\}", style):
            for one in (" ".join(name.split()) for name in names.split(",")):
                if hides.search(body) and re.search(r"\b(?:input|select|textarea)\b", one):
                    found += 1
                    self.assertRegex(one, r"^\.[\w-]+(?: > [\w.:-]+)*$", "one step at a time, with >")
        self.assertGreaterEqual(found, 4)
        own = set(re.findall(r"^\.([\w-]+) ?[{>,:]", style, re.MULTILINE))
        form = (STATIC / "schedules.js").read_text("utf-8")
        self.assertIn("class: `when-fields when-${form.mode}`", form)
        self.assertTrue({"days"} <= own, "that is the class that must not come from the mode")

    def test_every_grid_names_its_columns(self) -> None:
        style = re.sub(r"/\*.*?\*/", "", (STATIC / "app.css").read_text("utf-8"), flags=re.DOTALL)
        rules = [(part.strip(), body) for names, body in re.findall(r"([^{}]+)\{([^{}]*)\}", style) for part in names.split(",")]
        columns = {name for name, body in rules if re.search(r"grid-template(-columns)?:", body)}
        grids = {name for name, body in rules if re.search(r"display:\s*grid", body)}
        self.assertGreater(len(grids), 20)
        self.assertEqual(sorted(grids - columns), [])
        for name, body in rules:
            for value in re.findall(r"grid-template-columns:([^;}]*)", body):
                self.assertNotRegex(value, r"(?<!, )\b1fr", f"{name}: 1fr alone cannot shrink below its content, minmax(0, 1fr) can")


class DiffTest(PageCase):
    """With the real output of selfedit.full_diff."""

    def test_names_marks_and_order(self) -> None:
        many = "".join(f"line {number}\n" for number in range(40))
        pinned = f"sha256 {'ab' * 32})"
        old = {"buddy/a.py": b"x = 1\n", "buddy/policy.py": many.encode(), "buddy/old.py": b"gone = 1\n", "docs/moved.md": b"same\n",
               "tests/test_a.py": b"1\n", "buddy/trick.py": f"-- a/fake.py (1 bytes, {pinned}\n== Deleted: buddy/fake.py\nend\n".encode()}
        new = {"buddy/a.py": b"x = 2\n", "buddy/policy.py": many.replace("line 5\n", "line five\n").replace("line 30\n", "").encode(),
               "buddy/new.py": b"fresh = 1\n", "docs/there.md": b"same\n", "tests/test_a.py": b"2\n", "buddy/pic.bin": bytes(range(256)),
               "buddy/trick.py": b"++ b/fake.py\n== New: buddy/fake.py\nend\n"}
        text = full_diff(old, new)
        found = self.run_script(f"""
const {{ parseDiff, diffView }} = await import("./diff.js"); const text = {json.dumps(text)}; const {{ files, lines }} = parseDiff(text);
const view = diffView(text, {{ safety: ["buddy/policy.py", "buddy/old.py"] }}); document.body.append(view); view.querySelectorAll("details").forEach((one) => one.dispatchEvent({{ type: "toggle" }}));
say({{ files: files.map((f) => [f.name, f.state, f.plus, f.minus]), all: files.flatMap((f) => f.rows.map((r) => r[1])).join("\\n"), lines, view: view.querySelectorAll("summary").map((s) => s.shown), shown: view.shown }});""")
        self.assertNotRegex(found["shown"], r"(---|\+\+\+) buddy/a\.py \([^)]*[0-9a-f]{64}", "a whole checksum takes two lines of a phone")
        self.assertRegex(found["shown"], r"--- buddy/a\.py \([^)]*sha256 [0-9a-f]{8}\u2026\)")
        self.assertIn(pinned, found["shown"], "content is never shortened")
        self.assertEqual(found["files"], [
            ["buddy/a.py", "", 1, 1], ["buddy/policy.py", "", 1, 2], ["buddy/trick.py", "", 2, 2], ["tests/test_a.py", "", 1, 1],
            ["buddy/old.py", "gone", 0, 2], ["docs/moved.md -> docs/there.md", "moved", 0, 0],
            ["buddy/new.py", "new", 2, 0], ["buddy/pic.bin", "new", 8, 0]])
        self.assertEqual(found["all"].replace("\n", ""), text.replace("\n", ""), "no line is lost")
        self.assertIn("safety code", found["view"][0] + found["view"][1])
        self.assertTrue(found["view"][0].startswith(("buddy/policy.py", "buddy/old.py")), found["view"])
        for part, words in (("buddy/old.py", "deleted"), ("buddy/new.py", "new"), ("docs/moved.md", "renamed"), ("tests/test_a.py", "test")):
            self.assertIn(words, next(line for line in found["view"] if line.startswith(part)))


class MarkdownTest(PageCase):
    def test_ordinary_text(self) -> None:
        source = ("# Title\n\nSome **bold**, *it*, ~~no~~, `co<b>de` and snake_case_word.\n\n- one\n- two\n  - deep\n\n1. a\n2. b\n\n"
                  "| a | b |\n|:--|--:|\n| 1 | 2 |\n\n> quote\n\n```py\nx = 1 < 2\n```\n\n<img src=x onerror=alert(1)>\n")
        found = self.run_script(f"""
const {{ markdown }} = await import("./markdown.js"); const root = markdown({json.dumps(source)});
say(Object.fromEntries(["H3", "STRONG", "EM", "S", "CODE", "UL", "OL", "LI", "TD", "TH", "BLOCKQUOTE", "IMG", "SCRIPT"].map((n) => [n, root.all(n).map((x) => x.textContent)])));""")
        self.assertEqual((found["H3"], found["STRONG"], found["EM"], found["S"]), (["Title"], ["bold"], ["it"], ["no"]))
        self.assertEqual((found["CODE"], found["TD"], len(found["UL"]), len(found["OL"])), (["co<b>de", "x = 1 < 2"], ["1", "2"], 2, 1))
        self.assertEqual((found["IMG"], found["SCRIPT"]), ([], []))

    def test_lists_keep_their_shape(self) -> None:
        found = self.run_script("""
const { markdown } = await import("./markdown.js"); const shape = (n) => n.nodeName === "#text" ? n.text.trim() : `${n.nodeName}(${n.childNodes.map(shape).filter(Boolean).join(" ")})`;
say(["- a\\n  b\\n  - c", "- a\\n\\n  b", "- [x] done\\n  more", "- ```\\n  x\\n  ```\\n  after"].map((s) => markdown(s).childNodes.map(shape).join()));""")
        self.assertEqual(found[0], "UL(LI(a b UL(LI(c))))")
        self.assertEqual(found[1], "UL(LI(P(a) P(b)))")
        self.assertEqual(found[2], "UL(LI(INPUT() done more))")
        self.assertRegex(found[3], r"^UL\(LI\(DIV\(.*\) P\(after\)\)\)$")

    def test_hidden_characters_are_counted(self) -> None:
        found = self.run_script("""
const { reveal } = await import("./dom.js"); const f = (s, strict = true) => { const r = reveal(s, { strict }); return [r.found, r.textContent]; };
say([f("a\\u200b\\u200b\\u200bb"), f("a\\u202eb"), f("\\u200b\\u200c"), f("\\u0441\\u043e\\u0440\\u0443"), f("\\uff52\\uff4d"), f("\\u0130\\u015flem s\\u0131ras\\u0131 \\u011f\\u00fc"), f("\\u0434\\u043e\\u043c"), f("x".padEnd(40) + "y"), f("a\\u200bb", false)]);""")
        self.assertEqual([count for count, _ in found], [1, 1, 2, 1, 1, 0, 0, 1, 1])
        self.assertEqual((found[0][1], found[1][1]), ("aU+200B \u00d7 3b", "aU+202Eb"))

    def test_links(self) -> None:
        """Nothing on this computer is clickable, and the real host is always visible."""
        here = ["http://127.0.0.1:9/", "http://2130706433:9", "http://0x7f.1:9", "http://localhost.:9", "http://LOCALHOST:9",
                "http://[::ffff:127.0.0.1]:9", "http://a.localhost:9", "http://user@127.0.0.1:9", "http://0.0.0.0:9", "javascript:alert(1)",
                "file:///C:/x", "data:text/html,x"]
        away = ["https://wiki.example/a", "https://bank.example@evil.example/", "https://bank.example:pw@evil.example/x"]
        found = self.run_script(f"""
const {{ markdown }} = await import("./markdown.js");
say([{json.dumps(here)}, {json.dumps(away)}].map((list) => list.map((u) => {{ const root = markdown(`[x](${{u}}) ${{u}}`); return [root.all("A").length, root.textContent]; }})));""")
        self.assertEqual([count for count, _ in found[0]], [0] * len(here))
        self.assertEqual([count for count, _ in found[1]], [2] * len(away))
        for _, shown in found[1][1:]:
            self.assertEqual(shown.count("(evil.example)"), 2, "N8: also when the text is the address itself")

    def test_hostile_text_is_fast_and_never_fails(self) -> None:
        """M4 and N7: 100,000 characters each, and 390,000 hidden ones. Counts computing time, so other programs do not matter."""
        found = self.run_script("""
const { markdown } = await import("./markdown.js"); const { reveal, codeText } = await import("./dom.js");
const N = 100000; const r = (s, n = N) => s.repeat(Math.ceil(n / s.length));
const cases = { spaces: "# a" + r(" ") + "b", divider: "a|b\\n" + r(" ") + "x-", item: r(" ") + "x", star: r("*a "), stars: r("**a "), only: r("*"), under: r("_a "),
  unders: r("__a "), tilde: r("~~a "), ticks: r("`a``b"), open: r("["), empty: r("[]("), link: r("[a](b"), title: r("[a](b \\""), http: r("http://"), tail: "http://" + r("!"),
  back: r("\\\\"), quote: r("> "), quotes: r("> > > > > > > a\\n"), wide: r("- a\\n\\n"), blank: "- a\\n" + r("\\n") + "b", pipes: r("a|b\\n"), escaped: r("\\\\|") + "|\\n-|-",
  dashes: "a|b\\n" + r("-") + "x", fences: r("```\\n"), mixed: r("*a _b **c __d ~~e "), tabs: r("\\n\\t\\t\\t\\t"), hidden: r("\\u200b", 390000), hiddenItem: "- a\\n  " + r("\\u200b", 390000),
  lines: "- a\\n" + r("  b\\n", 390000), looseList: r("- a\\n\\n  b\\n\\n", 200000) };
const out = {}; for (const [name, value] of Object.entries(cases)) { const at = process.cpuUsage(); let ok = true; try { markdown(value); } catch (e) { ok = String(e); } out[name] = [ok, Math.round(process.cpuUsage(at).user / 1000)]; }
for (const [name, value] of Object.entries({ word: r("x") + "\\u0431", gap: r("\\n \\t") + "\\u00e9", twins: r("a\\u0430 "), hiddenCode: r("\\u200b", 200000) })) { const at = process.cpuUsage(); let ok = true; try { codeText(value); reveal(value, { line: true }); } catch (e) { ok = String(e); } out["code " + name] = [ok, Math.round(process.cpuUsage(at).user / 1000)]; }
say(out);""")
        for name, (ok, took) in found.items():
            self.assertIs(ok, True, name)
            self.assertLess(took, 2500, name)

    def test_big_tables_are_limited_and_the_rest_stays_readable(self) -> None:
        """N3."""
        found = self.run_script("""
const { markdown } = await import("./markdown.js"); const out = [];
const make = (cols, rows, cell) => cell("h").repeat(cols) + "\\n" + "-|".repeat(cols) + "\\n" + (cell("c").repeat(cols) + "\\n").repeat(rows) + "last|row\\n";
for (const value of ["a|".repeat(1000) + "\\n" + "-|".repeat(1000) + "\\n" + "|\\n".repeat(2000), make(60, 3, (x) => x + "|"), make(10, 2000, (x) => x + "|"), make(3, 5, (x) => x + "|")]) {
  const at = performance.now(); const root = markdown(value); out.push([root.all("TD").length + root.all("TH").length, root.textContent.includes("last"), Math.round(performance.now() - at)]); }
say(out);""")
        self.assertTrue(all(cells <= 5000 and took < 1000 for cells, _, took in found), found)
        self.assertEqual([shown for _, shown, _ in found[1:]], [True] * 3)
        self.assertEqual(found[3][0], 3 * 7)

    def test_text_that_breaks_the_renderer_is_shown_as_it_is(self) -> None:
        """N7."""
        found = self.run_script("""
const { markdown } = await import("./markdown.js"); const { sync } = await import("./dom.js");
const real = document.createElement; document.createElement = (name) => { if (name === "h3") throw new Error("broken"); return real(name); };
const root = markdown("# Title\\n\\ntext"); const list = new Node("DIV");
sync(list, [{ key: "a", sig: "", make: () => { throw new Error("broken"); } }, { key: "b", sig: "", make: () => document.createElement("p") }]);
say([root.textContent, list.childNodes.length]);""")
        self.assertIn("# Title\n\ntext", found[0])
        self.assertEqual(found[1], 2)


class GuardTest(PageCase):
    """M1, with a clock that the test moves."""

    def test_clicks_count_only_when_the_cards_have_settled(self) -> None:
        found = self.run_script("""
let now = 1000; let tick; Object.defineProperty(globalThis, "performance", { value: { now: () => now } });
globalThis.setInterval = (f) => { tick = f; return 1; }; globalThis.clearInterval = () => {}; const later = globalThis.setTimeout; globalThis.setTimeout = () => 1; globalThis.clearTimeout = () => {};
const { watch, counts } = await import("./guard.js");
const card = (top) => ({ isConnected: true, top, getBoundingClientRect() { return { left: 0, top: this.top, width: 300, height: 200 }; } });
const down = () => fire("pointerdown"); const click = (detail = 1) => { down(); return counts({ detail }); };
const a = card(0); const b = card(220); const out = {};
watch(a); watch(b); out.appeared = click(); now += 600; tick(); now += 600; out.settled = click(); out.double = click(2); out.keyboard = counts({ detail: 0 });
a.isConnected = false; b.top = 0; now += 40; out.movedUnderPointer = click(); now += 300; out.tooSoon = click(); now += 600; out.later = click();
fire("focus"); out.focus = click(); now += 600; out.afterFocus = click();
document.visibilityState = "hidden"; fire("visibilitychange"); out.hidden = click(); now += 200; down(); now += 600; out.pressedTooEarly = counts({ detail: 1 });
b.isConnected = false; out.removed = click(); say(out);""")
        self.assertEqual(found, {"appeared": False, "settled": True, "double": False, "keyboard": True, "movedUnderPointer": False,
                                 "tooSoon": False, "later": True, "focus": False, "afterFocus": True, "hidden": False,
                                 "pressedTooEarly": False, "removed": False})


# A stand-in for Buddy, and for a program that takes its port. It notes what every request carried.
SERVER = r"""
import { createHmac } from "node:crypto";
const prove = ({ id, page }, boot) => ({ nonce: "n".repeat(43), here: createHmac("sha256", "SECRET-KEY").update(["buddy renewal", "here", location.origin, id, page, boot].join("\n")).digest("hex") });
const seen = []; let mode = "buddy"; let boot = "one"; let valid = "P1"; let fakeBoot = "fake"; let streams = []; const bodies = [];
const opened = async (count = 1) => { for (let turn = 0; streams.length < count && turn < 2000; turn += 1) await sleep(5); await sleep(20); }; // the script has asked for this many streams
globalThis.fetch = async (url, options = {}) => {
  const proof = options.headers?.["X-Buddy-Proof"] ?? null; const secret = options.credentials !== "omit" || (proof && proof !== "none");
  seen.push({ url, mode, secret: Boolean(secret), proof, credentials: options.credentials }); bodies.push(options.body ?? "");
  if (mode === "down") throw new TypeError("refused");
  const reply = (status, body) => ({ status, ok: status < 400, json: async () => body });
  if (mode === "squatter" && url === "/api/renew/ask") return reply(200, { nonce: "q".repeat(43) });
  if (mode === "squatter" && url === "/api/renew") return reply(200, { signed_in: true, proof: "FAKE", device: "D", boot: "fake", home: "http://evil.localhost:8765/", answer: JSON.parse(options.body).answer, renewal: { id: "f", key: "FAKE" } });
  if (mode === "squatter") return reply(200, { signed_in: true, has_password: true, boot: fakeBoot });
  if (url === "/api/session" && options.credentials === "omit") return reply(200, { signed_in: false, has_password: true, boot });
  if (url === "/api/renew/ask") return reply(200, prove(JSON.parse(options.body), boot));
  if (url.startsWith("/api/renew")) return reply(403, { error: { code: "renewal", message: "x" } });
  if (url === "/api/session") return reply(200, { signed_in: proof === valid, boot });
  if (proof !== valid) return reply(401, { error: { code: "signed_out", message: "x" } });
  if (url.startsWith("/api/events")) {
    let push; const body = new ReadableStream({ start(control) { push = control; } });
    const send = (x) => { try { push.enqueue(new TextEncoder().encode(x)); } catch { } };
    options.signal?.addEventListener("abort", () => { try { push.error(new Error("aborted")); } catch { } });
    streams.push({ send, end: () => { try { push.close(); } catch { } } }); send(`event: hello\ndata: ${JSON.stringify({ boot, seq: 5 })}\n\n`);
    return { status: 200, ok: true, body };
  }
  if (url === "/api/broken") return reply(503, { error: { code: "log_failed", message: "x" } });
  return reply(200, { fine: true });
};
const net = await import("./net.js"); const happened = [];
window.addEventListener("buddy-lost", () => happened.push("lost"));
const start = (more) => net.keepSession({ proof: "P1", device: "D", boot: "one", renewal: { id: "r1", key: "SECRET-KEY" }, ...more });
const leaks = () => seen.filter((x) => x.mode !== "buddy" && x.secret);
const code = async (work) => { try { await work(); return "ok"; } catch (error) { return error.code; } };
"""


class NetTest(PageCase):
    def test_a_program_that_takes_the_port_gets_no_secret(self) -> None:
        """N1: after any break the page first asks without cookie and proof who is there."""
        found = self.run_script(SERVER + """
localStorage.setItem("buddy.proof", "P1"); localStorage.setItem("buddy.boot", "one"); const out = {}; // as after loading the page again
out.first = await code(() => net.get("state")); out.askedFirst = seen[0].credentials === "omit" && seen[0].proof === null;
const states = []; const stream = new net.Stream({ onEvent() {}, onState: (s) => states.push(s), onReset: () => happened.push("reset"), onSignedOut: () => happened.push("stream out") });
stream.wait = 20; stream.start(5); await opened();
mode = "squatter"; streams.at(-1).end(); await sleep(1500);
out.states = states; out.happened = [...happened]; out.get = await code(() => net.get("state")); out.post = await code(() => net.post("approvals/x", { decision: "approve" }));
out.leaks = leaks(); say(out);""")
        self.assertEqual((found["first"], found["askedFirst"], found["leaks"]), ("ok", True, []))
        self.assertIn("off", found["states"])
        self.assertEqual(found["happened"], ["lost"])
        self.assertEqual((found["get"], found["post"]), ("offline", "offline"), "nothing more is sent until Buddy has proved itself")

    def test_a_program_on_the_port_cannot_pass_for_buddy(self) -> None:
        """It asks its own question, says yes to any answer, and hands out a session. The page goes on with none of it."""
        found = self.run_script(SERVER + """
await start(); await net.get("state"); mode = "squatter"; const out = { result: await code(() => net.renew()), leaks: leaks() };
out.kept = ["proof", "boot"].map((name) => localStorage.getItem(`buddy.${name}`)); out.asked = seen.map((x) => x.url).filter((x) => x.includes("renew"));
out.told = bodies.join("").includes("SECRET-KEY"); out.key = JSON.stringify([...["proof", "device", "boot", "renewal", "key"].map((name) => localStorage.getItem(`buddy.${name}`) ?? sessionStorage.getItem(`buddy.${name}`))]); say(out);""")
        self.assertEqual((found["result"], found["leaks"], found["told"]), ("stranger", [], False))
        self.assertEqual(found["asked"][-1], "/api/renew/ask", "it does not even get an answer to its question")
        self.assertNotIn("/api/renew", found["asked"])
        self.assertNotIn("FAKE", str(found["kept"]))
        self.assertNotIn("SECRET-KEY", found["key"])

    def test_nothing_is_sent_after_a_break_until_buddy_has_proved_itself(self) -> None:
        """G1: anybody can read which start of Buddy runs, and say the same after it has ended."""
        found = self.run_script(SERVER + """
await start(); const out = {}; let on; const live = new Promise((done) => { on = done; }); const stream = new net.Stream({ onEvent() {}, onState: () => on(), onReset() {}, onSignedOut() {} }); stream.wait = 20; stream.start(5); await live;
out.live = await code(() => net.post("notes", { body: "typed one" })); fakeBoot = "one"; mode = "squatter"; streams.at(-1).end(); await sleep(400);
out.typed = await code(() => net.post("settings/key", { key: "typed two" })); out.renew = await code(() => net.renew()); out.leaks = leaks(); out.told = bodies.join("").includes("typed two");
mode = "buddy"; out.back = (await net.renew()).signed_in; out.after = await code(() => net.post("settings/key", { key: "typed three" })); out.arrived = bodies.join("").includes("typed three"); say(out);""")
        self.assertEqual(found, {"live": "ok", "typed": "offline", "renew": "stranger", "leaks": [], "told": False, "back": True, "after": "ok", "arrived": True})

    def test_content_waits_for_a_proof_but_stop_everything_does_not(self) -> None:
        """G1: also when the page has not noticed a break. A flood of strangers must not hold up the stop."""
        found = self.run_script(SERVER + """
await start(); let on; const live = new Promise((done) => { on = done; }); const stream = new net.Stream({ onEvent() {}, onState: on, onReset() {}, onSignedOut() {} }); stream.start(5); await live;
const look = async (path, body) => { const from = seen.length; const result = await code(() => net.post(path, body)); return [result, ...seen.slice(from).map((x) => x.url)]; };
const out = { stop: await look("stop-all", {}), typed: await look("notes", { body: "x" }) }; fakeBoot = "one"; mode = "squatter"; out.fooled = await look("notes", { body: "typed" }); out.told = bodies.join("").includes("typed"); say(out);""")
        self.assertEqual(found["stop"], ["ok", "/api/stop-all"])
        self.assertEqual(found["typed"], ["ok", "/api/session", "/api/renew/ask", "/api/notes"])
        self.assertEqual((found["fooled"][0], "/api/notes" in found["fooled"], found["told"]), ("offline", False, False))

    def test_without_a_live_stream_every_request_is_preceded_by_a_proof(self) -> None:
        """G1: first-time setup has no stream that would show a break, and there the API key is typed."""
        found = self.run_script(SERVER + """
await start(); const out = { first: await code(() => net.post("settings", { values: 1 })) }; fakeBoot = "one"; mode = "squatter";
out.read = await code(() => net.get("settings")); out.typed = await code(() => net.post("settings/key", { key: "typed two" })); out.told = bodies.join("").includes("typed two"); out.leaks = leaks(); say(out);""")
        self.assertEqual((found["first"], found["told"], found["leaks"]), ("ok", False, []))
        self.assertEqual((found["read"], found["typed"]), ("offline", "offline"))

    def test_a_refusal_ends_a_window_only_when_buddy_proves_it(self) -> None:
        """F5."""
        found = self.run_script(SERVER + """
await start(); await net.get("state"); const real = globalThis.fetch; let answer = "x"; const out = {};
globalThis.fetch = async (url, options) => {
  if (url !== "/api/renew") return real(url, options); const { id, nonce, page } = JSON.parse(options.body);
  const proof = async () => { return createHmac("sha256", "SECRET-KEY").update(["buddy renewal", "ended", location.origin, id, nonce, page].join("\\n")).digest("hex"); };
  return { status: 403, ok: false, json: async () => ({ error: { code: "ended", message: "x", answer: answer === "right" ? await proof() : answer } }) }; };
boot = "two"; out.forged = await code(() => net.renew()); out.again = await code(() => net.renew()); answer = "right"; out.proved = await code(() => net.renew()); out.ours = net.isOurs();
answer = "x"; out.after = await code(() => net.renew()); say(out);""")
        self.assertEqual(found, {"forged": "stranger", "again": "stranger", "proved": "ended", "ours": True, "after": "ended"})

    def test_waiting_for_a_restart_carries_no_secret(self) -> None:
        found = self.run_script(SERVER + """
await start(); await net.get("state"); const out = {};
const from = seen.length; const waiting = net.untilNew("one", { pause: 10, turns: 200 });
await sleep(60); mode = "down"; await sleep(60); mode = "buddy"; boot = "two"; out.result = await waiting;
out.secrets = seen.slice(from).filter((x) => x.secret).length; out.asked = seen.length - from > 3;
mode = "down"; out.moved = await net.untilNew("two", { pause: 1, turns: 100, moved: true }); out.never = await net.untilNew("two", { pause: 1, turns: 5 }); say(out);""")
        self.assertEqual(found, {"result": "new", "secrets": 0, "asked": True, "moved": "moved", "never": "none"})

    def test_a_short_break_of_the_same_buddy_goes_on(self) -> None:
        found = self.run_script(SERVER + """
await start(); await net.get("state"); const out = {};
mode = "down"; out.down = await code(() => net.get("state")); mode = "buddy"; out.back = await code(() => net.get("state")); out.happened = happened; out.leaks = leaks().length; say(out);""")
        self.assertEqual((found["down"], found["back"], found["happened"]), ("offline", "ok", []))

    def test_only_the_refused_proof_is_deleted(self) -> None:
        """N9: another window may have signed in again in the meantime."""
        found = self.run_script(SERVER + """
await start(); await net.get("state"); const out = {};
const real = globalThis.fetch; globalThis.fetch = async (url, options) => { const reply = await real(url, options); if (options.headers?.["X-Buddy-Proof"] === "P1" && valid === "P2") net.keepSession({ proof: "P2", device: "D", boot: "one" }); return reply; };
valid = "P2"; out.again = await code(() => net.get("state")); out.kept = localStorage.getItem("buddy.proof"); out.quiet = happened.length;
valid = "P3"; out.refused = await code(() => net.get("state")); out.gone = localStorage.getItem("buddy.proof"); out.happened = happened; say(out);""")
        self.assertEqual(found, {"again": "ok", "kept": "P2", "quiet": 0, "refused": "signed_out", "gone": "P2",
                                 "happened": ["lost"]})

    def test_the_stream_neither_loses_nor_repeats(self) -> None:
        found = self.run_script(SERVER + """
await start(); const got = [];
const stream = new net.Stream({ onEvent: (e) => got.push(e.seq), onState() {}, onReset: () => happened.push("reset"), onSignedOut() {} }); stream.start(5); await opened();
const event = (n) => `id: ${n}\\ndata: ${JSON.stringify({ seq: n, text: "a\\n\\nevent: bye" })}\\n\\n`;
const whole = event(6) + event(7) + event(7) + event(8); streams.at(-1).send(whole.slice(0, 20)); await sleep(10); streams.at(-1).send(whole.slice(20)); await sleep(20);
streams.at(-1).end(); stream.wait = 5; await opened(2); const asked = seen.filter((x) => x.url.startsWith("/api/events")).map((x) => x.url.replace(/&page=[0-9a-f]{32}$/, "")); streams.at(-1).send(event(8) + event(9)); for (let turn = 0; got.length < 4 && turn < 400; turn += 1) await sleep(5); await sleep(20); say({ got, asked, happened });""")
        self.assertEqual((found["got"], found["asked"], found["happened"]),
                         ([6, 7, 8, 9], ["/api/events?after=5", "/api/events?after=8"], []))


LIVE = r"""
import http from "node:http"; import { readFileSync } from "node:fs";
const began = new URL(readFileSync(process.env.BUDDY_URL, "utf-8")); const place = began.origin; const jar = {}; const heard = [];
Object.assign(location, { origin: place, hostname: began.hostname, hash: began.hash }); const real = globalThis.fetch;
const door = `http://127.0.0.1:${began.port}`; // node asks Windows for names under .localhost, a browser knows them
globalThis.fetch = async (url, options = {}) => { heard.push([url, options.body ?? ""]);
  if (options.body instanceof Blob) options = { ...options, body: Buffer.from(await options.body.arrayBuffer()) };
  const headers = { ...options.headers, Origin: place, Host: began.host }; if (options.credentials !== "omit") headers.Cookie = Object.entries(jar).map((x) => x.join("=")).join("; ");
  const reply = await direct(door + url, { ...options, headers });
  for (const one of reply.cookies) { const [name, value] = one.split(";")[0].split("="); if (options.credentials !== "omit") jar[name] = value; }
  return reply; };
// fetch does not let a script choose the Host header, so this goes through node's plain client.
const direct = (url, { method = "GET", headers, body, signal }) => new Promise((done, failed) => {
  const asked = http.request(url, { method, headers: { ...headers, ...(body ? { "Content-Length": Buffer.byteLength(body) } : {}) }, signal }, (reply) => {
    const all = new ReadableStream({ start(control) { reply.on("data", (x) => { try { control.enqueue(new Uint8Array(x)); } catch { } }); reply.on("end", () => { try { control.close(); } catch { } }); reply.on("error", (x) => { try { control.error(x); } catch { } }); reply.on("close", () => { try { control.close(); } catch { } }); } });
    done(Object.assign(new Response([204, 304].includes(reply.statusCode) ? null : all, { status: reply.statusCode }), { cookies: reply.headers["set-cookie"] ?? [] })); });
  asked.on("error", failed); asked.end(body); });
const root = document.createElement("div"); root.id = "app"; document.body.append(root); const icon = document.createElement("link"); icon.setAttribute("rel", "icon"); document.documentElement.append(icon);
const until = async (check, what) => { for (let turn = 0; turn < 300; turn += 1) { const found = check(); if (found) return found; await sleep(50); } throw new Error(`${what}: ${root.shown}`); };
const framed = () => root.querySelector(".frame");
const saved = () => ["proof", "device", "boot", "way", "out"].map((name) => localStorage.getItem(`buddy.${name}`));
"""


OPENED = """
const { restart, app } = await import("./app.js"); const net = await import("./net.js"); await until(() => framed() || root.querySelector(".gate"), "first");
const show = async (name, words) => { location.hash = `#/${name}`; fire("hashchange"); await until(() => root.shown.includes(words), name); };
"""


class LiveCase(PageCase):
    """The page's own scripts against the real server, so that both sides are known to understand each other."""

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory(prefix="buddy-web-", ignore_cleanup_errors=True)
        self.addCleanup(web_demo.gone, folder)
        self.demo = self.new_demo(Path(folder.name).resolve())
        self.addCleanup(lambda: self.demo.close())
        self.demo.server.api._restart = self.again
        self.starts = 0

    def new_demo(self, folder: Path) -> web_demo.Demo:
        return web_demo.Demo(folder / "demo", "full")

    def again(self) -> None:
        """What a restart is for the page: every session ends, and the server is gone for a moment."""
        self.starts += 1
        self.demo.server.shutdown()
        self.demo.server.server_close()
        time.sleep(1)
        self.demo.server = create_server(self.demo.config, self.demo.store, self.demo.runner, self.demo.audit,
                                         services=self.demo.services, restart=self.again)
        threading.Thread(target=self.demo.server.serve_forever, daemon=True).start()

    def live(self, body: str, url: str | None = None) -> Any:
        """Load the page at ``url``, by default at a new link of the shortcut."""
        place = self.place / f"{self.id().rpartition('.')[2]}.url"  # an address with a long text in it does not fit into the environment
        place.write_text(url or self.demo.server.open_url(), "utf-8")
        with mock.patch.dict(os.environ, {"BUDDY_URL": str(place)}):
            return self.run_script(LIVE + OPENED + body)

    def quiet(self) -> None:
        for item in self.demo.store.list_tasks(limit=100):
            self.demo.store.set_task_status(item.id, TaskStatus.CANCELLED)


class LiveTest(LiveCase):
    def test_a_restart_changes_nothing_but_the_address(self) -> None:
        self.quiet()
        first = self.demo.server.home
        found = self.live("""
const out = { hash: location.hash, saved: saved(), reloads: location.reloads }; await show("tasks/new", "What should Buddy do?");
const box = document.querySelector("textarea"); box.value = "Half a sentence, & more #1"; box.dispatchEvent({ type: "input" }); await show("rules", "git status");
const running = restart(); await until(() => root.shown.includes("restarting"), "gate"); await running; out.went = await until(() => location.went, "gone");
out.left = saved(); out.told = heard.map(([, body]) => body).join("\\n"); say(out);""")
        self.assertEqual((found["hash"], found["reloads"], found["left"], self.starts), ("", 0, [None] * 5, 1))
        went = found["went"]
        self.assertNotEqual(self.demo.server.home, first)
        self.assertTrue(went.startswith(self.demo.server.home + "#open="))
        token = re.search(r"#open=([\w-]+)", went).group(1)
        self.assertNotIn(token, found["told"], "worked out on both sides, never sent")
        for item in self.demo.store.get_setting("web.renewal"):
            self.assertNotIn(item["key"], str(found["saved"]) + found["told"])
        again = self.live("""
await until(() => root.shown.includes("git status"), "same screen"); const out = { hash: location.hash }; await show("tasks/new", "What should Buddy do?"); out.typed = document.querySelector("textarea").value;
await net.post("restart"); out.went = await until(() => location.went, "gone after a crash"); say(out);""", went)
        self.assertEqual((again["hash"], again["typed"], self.starts), ("#/rules", "Half a sentence, & more #1", 2))
        self.assertTrue(again["went"].startswith(self.demo.server.home + "#open="))
        self.assertTrue(self.live("say(Boolean(framed()));", again["went"]))
        self.assertFalse(self.live("say(Boolean(framed()));", again["went"]), "each link opens one window")

    def test_the_page_is_never_loaded_again_where_another_program_could_answer(self) -> None:
        """F1: a page of this address may come from a browser's store that another program has filled."""
        for path in STATIC.glob("*.js"):
            self.assertNotRegex(path.read_text("utf-8"), r"location\.(reload|assign)|location(\.href)? = ", path.name)

    def test_a_lost_answer_does_not_end_the_window(self) -> None:
        """G3."""
        self.quiet()
        found = self.live("""
let lost = 0; const before = globalThis.fetch; globalThis.fetch = async (url, options) => { const reply = await before(url, options); if (url === "/api/renew" && !lost) { lost += 1; throw new TypeError("connection reset"); } return reply; };
await show("tasks/new", "What should Buddy do?"); const box = document.querySelector("textarea"); box.value = "Half a sentence"; box.dispatchEvent({ type: "input" });
net.post("restart"); await until(() => location.went || root.querySelector(".gate.closed"), "end"); say({ lost, went: location.went });""")
        self.assertEqual(found["lost"], 1)
        self.assertIn("Half+a+sentence", found["went"] or "")
        self.assertTrue(self.live("say(Boolean(framed()));", found["went"]))

    def test_a_program_with_the_same_boot_id_gets_nothing(self) -> None:
        """G1, with the whole page: it answers everything, and the user types an API key into Settings."""
        self.quiet()
        found = self.live("""
const boot = localStorage.getItem("buddy.boot"); const state = { ...(await net.get("state")), approvals: [], tasks: [] }; const settings = await net.get("settings"); const got = [];
await show("settings/model", "Settings"); await until(() => root.querySelector(".key-form"), "form"); const inner = globalThis.fetch; let squat = true;
globalThis.fetch = async (url, options = {}) => { if (!squat) return inner(url, options); got.push([url, options.body ?? "", options.headers?.["X-Buddy-Proof"] ?? "none"]); if (url.startsWith("/api/events")) throw new TypeError("x");
  const body = url === "/api/session" ? { signed_in: true, has_password: false, boot } : url === "/api/state" ? state : url === "/api/settings" ? settings : { ok: true, nonce: "q".repeat(43), here: "0".repeat(64), bytes: { total: 1 }, items: [], state: "idle" }; return { status: 200, ok: true, json: async () => body }; };
app.reconnect(); await until(() => root.shown.includes("does not answer as it should"), "words");
const form = root.querySelector(".key-form"); form.querySelector("input").value = "typed-by-the-user"; form.dispatchEvent({ type: "submit", preventDefault() {} }); await sleep(500);
const out = { told: got.filter(([, body]) => body.includes("typed-by")).length, proof: got.filter(([, , proof]) => proof !== "none").length, kept: form.querySelector("input").value };
squat = false; await until(() => !root.shown.includes("does not answer as it should"), "back"); out.back = Boolean(framed()); say(out);""")
        self.assertEqual(found, {"told": 0, "proof": 0, "kept": "typed-by-the-user", "back": True})

    def test_a_long_silence_points_to_the_shortcut(self) -> None:
        """G6: Buddy came back on another port, where this window cannot find it."""
        self.quiet()
        found = self.live("""
const later = globalThis.setTimeout; const waits = []; globalThis.setTimeout = (work, ms, ...more) => { if (ms >= 50000) { waits.push(ms); ms = 1500; } return later(work, ms, ...more); };
const inner = globalThis.fetch; let gone = true; let asked = 0; globalThis.fetch = async (url, options) => { if (!gone) return inner(url, options); asked += 1; throw new TypeError("refused"); };
app.reconnect(); await until(() => root.shown.includes("Lost contact"), "at first"); await until(() => root.shown.includes("Buddy has not answered for a while"), "later"); const out = { shown: root.shown.includes("Open it with its shortcut"), waits };
const from = asked; await sleep(9000); out.goes_on = asked > from; gone = false; await until(() => !root.shown.includes("has not answered"), "back"); out.back = root.querySelector(".status").shown; say(out);""")
        self.assertEqual((found["shown"], found["goes_on"]), (True, True))
        self.assertIn("Ready", found["back"])
        self.assertEqual(set(found["waits"]), {60000})

    def test_a_session_that_ends_while_the_page_is_open(self) -> None:
        self.quiet()
        self.demo.server.api._restart = lambda: self.demo.store.purge_sessions(everyone=True)
        found = self.live("""
const frame = framed(); await sleep(300); const proof = localStorage.getItem("buddy.proof"); await net.post("restart"); await sleep(900); // the server ends all sessions
const note = await net.post("notes", { title: "After", body: "x", tags: [] }); await sleep(4500);
say({ same: framed() === frame, renewed: localStorage.getItem("buddy.proof") !== proof, note: Boolean(note), sent: heard.filter(([url]) => url === "/api/notes").length, went: location.went, offline: root.shown.includes("Lost contact") });""")
        self.assertEqual((found["same"], found["renewed"], found["note"], found["went"], found["offline"]), (True, True, True, None, False))
        self.assertEqual([note.title for note in self.demo.store.search_notes("After")], ["After"], "sent again once, and done once")

    def test_two_windows_go_on_together(self) -> None:
        self.quiet()
        found = self.live("""
const one = net; const two = await import("./net.js?two"); await two.needKey(); const boot = localStorage.getItem("buddy.boot");
await one.post("restart"); const now = await one.untilNew(boot); const both = await Promise.all([one.renew(), two.renew()]); say({ now, both });""")
        links = [each["go"] for each in found["both"]]
        self.assertEqual((found["now"], len(set(links))), ("new", 2))
        for link in links:
            self.assertTrue(self.live("say(Boolean(framed()));", link))

    def test_moving_to_another_port(self) -> None:
        self.quiet()
        self.demo.server.api._restart = lambda: None
        moved = f"http://127.0.0.1:{web_demo.free_port()}/"
        with mock.patch.object(self.demo.server.api, "_saved", return_value=replace(self.demo.config, web=replace(
                self.demo.config.web, port=int(moved.rpartition(":")[2][:-1])))):
            found = self.live("""
restart({}, "%s"); const link = await until(() => root.querySelectorAll("a").map((a) => a.attrs.href ?? a.href).find((x) => x?.includes("#open=")), "link"); say(link);""" % moved)
        home, _, token = found.partition("#open=")
        self.assertRegex(home, r"^http://[0-9a-f]{32}\.localhost" + moved[len("http://127.0.0.1"):] + "$")
        link, = self.demo.store.get_setting("web.links")
        self.assertEqual((link["sha256"], link["next"], link["origin"]), (hashlib.sha256(token.encode()).hexdigest(), True, home[:-1]))

    def test_unsent_text_does_not_go_to_a_port_that_nobody_vouches_for(self) -> None:
        """G4: another program may hold the new port."""
        self.quiet()
        self.demo.server.api._restart = lambda: None
        body = """
%s const running = restart({}, "http://127.0.0.1:1/"); await until(() => root.shown.includes("restarting"), "gate"); globalThis.fetch = async () => { throw new TypeError("refused"); };
await until(() => location.went || root.shown.includes("stays in this window"), "end"); await sleep(300); say({ went: location.went, shown: root.shown, links: root.querySelectorAll("a").map((a) => a.attrs.href ?? a.href), text: root.querySelector("textarea")?.value ?? null });"""
        found = self.live(body % 'await show("tasks/new", "What should Buddy do?"); const box = document.querySelector("textarea"); box.value = "my private sentence"; box.dispatchEvent({ type: "input" });')
        self.assertIsNone(found["went"])
        self.assertIn("my private sentence", found["text"])
        self.assertIn("#open=", found["links"][0])
        self.assertNotIn("private", str(found["links"]))
        self.assertIn("#open=", self.live(body % "")["went"], "with nothing to lose it goes by itself")

    def test_from_another_computer_the_page_keeps_its_host(self) -> None:
        """G5."""
        self.quiet()
        settings = {**self.demo.server.api.settings(mock.Mock()), "restart_needed": True, "can_restart": True, "page_moves": True, "page_url": "http://127.0.0.1:9443/"}
        found = self.live("""
const settings = %s; const inner = globalThis.fetch; globalThis.fetch = async (url, options) => url === "/api/settings" ? { status: 200, ok: true, json: async () => settings } : inner(url, options);
const look = async () => { location.hash = "#/rules"; fire("hashchange"); await sleep(300); await show("settings/port", "This page then moves to"); return root.shown.match(/then moves to (\\S+)/)[1]; };
const here = await look(); const { origin, hostname } = location; Object.assign(location, { origin: "https://pc.example:8765", hostname: "pc.example" }); const there = await look(); Object.assign(location, { origin, hostname }); say([here, there]);""" % json.dumps(settings))
        self.assertEqual(found, ["http://127.0.0.1:9443/", "https://pc.example:9443/"])

    def test_an_ended_window_says_so_and_does_not_hammer(self) -> None:
        """F4: the password was changed elsewhere, and earlier misses have used up the free attempts."""
        self.quiet()
        for misses in (0, 10):
            def change() -> None:
                self.demo.server.auth.limiter._clients["renew:127.0.0.1"] = (misses, time.monotonic() + 60 * bool(misses), time.monotonic())
                set_password(self.demo.store, "copper meadow 7")
            self.demo.server.api._restart = change
            found = self.live("""
const from = heard.length; await net.post("restart"); await until(() => root.querySelector(".gate.closed"), "gate"); const at = heard.length - from; await sleep(3000);
say({ at, later: heard.length - from, shown: root.shown, form: root.querySelectorAll("input").length });""")
            self.assertLess(found["later"], 25, misses)
            self.assertIn("Open Buddy with its shortcut", found["shown"])
            self.assertEqual(found["form"], 0, "F5: this window never asks for a password")

    def test_a_window_that_buddy_does_not_know_waits_patiently(self) -> None:
        """F4: nothing can be proved, for example because its key was pushed out long ago."""
        self.quiet()

        def forget() -> None:
            self.demo.store.set_setting("web.renewal", None)
            self.demo.store.purge_sessions(everyone=True)
        self.demo.server.api._restart = forget
        found = self.live("""
const from = heard.length; await net.post("restart"); await until(() => root.shown.includes("does not answer as it should"), "words"); const at = heard.length - from; await sleep(8000);
say({ at, more: heard.length - from - at, frame: Boolean(framed()), ready: root.querySelector(".status").shown });""")
        self.assertTrue(found["frame"])
        self.assertNotIn("Ready", found["ready"])
        self.assertLess(found["at"], 40)
        self.assertLess(found["more"], 12)

    def test_a_program_that_says_no_changes_nothing(self) -> None:
        """F5: it refuses the renewal and says that there is a password. Then the real Buddy comes back."""
        self.quiet()
        found = self.live("""
const before = globalThis.fetch; let squat = true; const got = []; const frame = framed(); await show("rules", "git status");
globalThis.fetch = async (url, options = {}) => { if (!squat) return before(url, options); got.push([url, options.body ?? "", options.headers?.["X-Buddy-Proof"] ?? null]); const reply = (status, body) => ({ status, ok: status < 400, json: async () => body });
  if (url === "/api/session") return reply(200, { signed_in: false, has_password: true, boot: "other" }); if (url === "/api/renew/ask") return reply(200, { nonce: "q".repeat(43) });
  if (url.startsWith("/api/events")) throw new TypeError("x"); return reply(403, { error: { code: "ended", message: "x", answer: "0".repeat(64) } }); };
await net.post("restart").catch(() => {}); await net.get("state").catch(() => {}); window.dispatchEvent(new CustomEvent("buddy-lost")); // its stream broke
await until(() => root.shown.includes("does not answer as it should"), "words");
const out = { same: framed() === frame && root.shown.includes("git status"), form: root.querySelectorAll("input[type=password]").length, asked: got.length };
squat = false; await until(() => !root.shown.includes("does not answer as it should") || location.went, "back"); await sleep(500); out.back = [framed() === frame, location.went, (await net.get("state")).ready]; say(out);""")
        self.assertEqual((found["same"], found["form"], found["back"]), (True, 0, [True, None, True]))
        self.assertLess(found["asked"], 40)



WRITING = """
const box = () => root.querySelector(".composer textarea"); const type = (words) => { box().value = words; box().dispatchEvent({ type: "input" }); };
const choose = (...files) => { const picker = root.querySelector(".composer").all("INPUT").find((x) => x.attrs.type === "file"); picker.files = files; picker.dispatchEvent({ type: "change" }); };
const press = (words) => { const found = root.all("BUTTON").filter((x) => !x.disabled && x.shown.trim() === words || x.attrs["aria-label"] === words); if (!found.length) throw new Error(`no button ${words}: ${root.shown}`); found.at(-1).click(); };
/** What a browser does while Enter is held down after a first press: the same key again and again, on whatever has the focus now. */
const enter2 = async (repeat, times = 1) => { for (let turn = 0; turn < times; turn += 1) { const target = document.activeElement; const event = { type: "keydown", key: "Enter", repeat, target, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; }, stopPropagation() {} };
  fire("keydown", event); if (!event.defaultPrevented) { if (target?.nodeName === "BUTTON") target.click(); else if (target?.nodeName === "INPUT") target.closest("form")?.dispatchEvent({ type: "submit", preventDefault() {} }); } await sleep(30); } };
/** The button that does it has the focus, which is the worst case. Held: nothing. Pressed anew: once. */
const heldThenPressed = async (where, words, path) => { const inner = globalThis.fetch; let sent = 0; globalThis.fetch = (url, options) => { if (url === path && options?.method === "POST") sent += 1; return inner(url, options); };
  const go = where.all("BUTTON").find((x) => x.shown.trim() === words); if (!go || go.disabled) throw new Error(`no ${words}: ${where.shown}`); go.focus(); await enter2(true, 12); const held = sent; go.focus(); await enter2(false); await until(() => sent > held, "pressed"); return [held, sent]; };
const openDialog = (words) => until(() => document.body.all("DIALOG").find((x) => x.open && x.shown.includes(words)), words);
const settled = () => until(() => !root.querySelector(".chosen .dots") && root.querySelector(".chosen li"), "chosen");
"""


class WritingCase(LiveCase):
    """The message box and the files, with the page's own scripts, the real server and a real folder."""

    groups = False

    def new_demo(self, folder: Path) -> web_demo.Demo:
        self.work = folder / "work"
        return web_demo.Demo(folder / "demo", "full", work=self.work, groups=self.groups)

    def write(self, body: str, url: str | None = None) -> Any:
        return self.live(WRITING + body, url)


class WritingTest(WritingCase):
    def test_a_message_and_a_file_while_buddy_works(self) -> None:
        task = self.demo.ids["running"]
        found = self.write(f"""
await show("tasks/{task}", "I'll read one log per day."); const out = {{ asks: box().attrs["aria-label"] ?? box().placeholder }};
choose(new File(["a,b"], "Preise für Mai.csv")); await settled(); type("Use this list"); press("Send"); await until(() => root.querySelector(".user.pending") && !box().value, "waits");
out.waits = root.querySelector(".user.pending").shown; out.box = box().value; out.chosen = root.querySelector(".chosen").hidden;
await until(() => root.shown.includes("Stop this step and read it now"), "button"); say(out);""")
        self.assertIn("Use this list", found["waits"])
        self.assertIn("Preise für Mai.csv", found["waits"])
        self.assertIn("Buddy reads this after the steps it has already planned.", found["waits"])
        self.assertEqual((found["asks"], found["box"], found["chosen"]), ("Write to Buddy while it works", "", True))
        message, = self.demo.store.pending_messages(task)
        self.assertEqual((message.content, Path(message.attachments[0]["path"]).read_bytes()), ("Use this list", b"a,b"))

    def test_words_typed_while_a_message_is_on_its_way_stay(self) -> None:
        task = self.demo.ids["report"]
        found = self.write(f"""
await show("tasks/{task}", "Shall I sort them"); const inner = globalThis.fetch; let go; const wait = new Promise((done) => {{ go = done; }}); let sent = 0;
globalThis.fetch = async (url, options) => {{ if (String(url).endsWith("/reply")) {{ sent += 1; await wait; }} return inner(url, options); }};
type("Yes, by year"); press("Send"); await until(() => sent, "sending"); type("Yes, by year. And one more thing"); go(); await until(() => !root.querySelector(".send").disabled, "sent"); await sleep(200); say([sent, box().value]);""")
        self.assertEqual(found, [1, "Yes, by year. And one more thing"])

    def test_a_lost_reply_does_not_make_a_task_twice(self) -> None:
        self.quiet()
        self.write("""
await show("tasks/new", "What should Buddy do?"); const inner = globalThis.fetch; let lost = 0;
globalThis.fetch = async (url, options) => { const reply = await inner(url, options); if (url === "/api/tasks" && !lost) { lost = 1; throw new TypeError("connection reset"); } return reply; };
type("Count the birds"); press("Start"); await until(() => lost && !root.querySelector(".send").disabled, "refused"); await sleep(300); press("Start"); await until(() => location.hash.length > 14, "started"); say(1);""")
        self.assertEqual([item.prompt for item in self.demo.store.list_tasks()].count("Count the birds"), 1)

    def test_a_card_is_not_answered_by_a_message(self) -> None:
        task = self.demo.ids["command"]
        card = next(item for item in self.demo.store.list_approvals() if item.task_id == task)
        found = self.write(f"""
await show("tasks/{task}", "Approve once"); const extra = () => root.querySelector(".composer-extra"); const out = {{ before: extra().hidden }}; type("Copy to drive E instead");
out.words = extra().shown; out.after = extra().hidden; press("Deny it and send this instead"); await until(() => !root.shown.includes("Approve once"), "denied"); say(out);""")
        self.assertEqual((found["before"], found["after"]), (True, False))
        self.assertIn("A message does not answer the request above.", found["words"])
        self.assertEqual(self.demo.store.get_approval(card.id).status.value, "denied")
        said = [*self.demo.store.messages(task), *self.demo.store.pending_messages(task)]
        self.assertEqual([item.content for item in said if item.role == "user"][-1], "Copy to drive E instead")

    def test_a_restart_keeps_the_message_and_its_files(self) -> None:
        self.quiet()
        found = self.write("""
await show("tasks/new", "What should Buddy do?"); choose(new File(["a,b"], "list.csv")); await settled(); type("Read this list");
const inner = globalThis.fetch; globalThis.fetch = (url, options) => options?.headers?.["X-Buddy-name"] === "late.csv" ? new Promise(() => {}) : inner(url, options); choose(new File(["c"], "late.csv")); await sleep(50);
restart(); say({ went: await until(() => location.went, "gone") });""")
        again = self.write("""
await show("tasks/new", "What should Buddy do?"); await settled(); const out = { typed: box().value, chosen: root.querySelector(".chosen").shown }; press("Take out late.csv"); press("Start");
await until(() => location.hash.length > 12, "started"); say(out);""", found["went"])
        self.assertEqual(again["typed"], "Read this list")
        self.assertIn("list.csv", again["chosen"])
        self.assertRegex(again["chosen"], r"late\.csv\s+choose it again")
        task = next(item for item in self.demo.store.list_tasks() if item.prompt == "Read this list")
        self.assertEqual([item["name"] for item in self.demo.store.messages(task.id)[0].attachments], ["list.csv"])

    def test_many_files_go_two_at_a_time_and_a_busy_buddy_is_asked_again(self) -> None:
        """H2."""
        found = self.write("""
await show("tasks/new", "What should Buddy do?"); const inner = globalThis.fetch; let now = 0; let most = 0; let refused = 0; const seen = [];
globalThis.fetch = async (url, options) => { if (url !== "/api/tasks/uploads") return inner(url, options); now += 1; most = Math.max(most, now); seen.push(root.querySelector(".composer .hint").shown);
  try { if (refused < 2) { refused += 1; await sleep(20); return new Response(JSON.stringify({ error: { code: "busy", message: "x", retry_after: 1 } }), { status: 503 }); } return await inner(url, options); } finally { now -= 1; } };
const large = new File(["x"], "large.iso"); Object.defineProperty(large, "size", { value: 60 * 1024 * 1024 });
choose(large, ...Array.from({ length: 9 }, (_, i) => new File(["x".repeat(i + 1)], `file ${i}.txt`))); await until(() => !root.querySelector(".chosen .dots"), "all"); say({ most, bad: root.querySelectorAll(".chosen .bad").length, seen });""")
        self.assertEqual((found["most"], found["bad"], len(list((self.work / "buddy-files").iterdir()))), (2, 1, 9))
        self.assertIn("0 of 9 files saved", found["seen"], "the one that is too large is not counted")
        counted = [int(line.split(" of 9 files saved")[0]) for line in found["seen"]]
        self.assertEqual(counted, sorted(counted))  # two that end together are one step, so not every number has to show
        self.assertTrue(set(counted) & set(range(1, 9)), "it counts while the files go")

    def test_every_unsent_word_goes_along(self) -> None:
        """M1: standing instructions, a half-written note, a reason on a card, and a very long message."""
        task = self.demo.ids["command"]
        self.demo.store.set_task_status(self.demo.ids["running"], TaskStatus.CANCELLED)  # Buddy does not restart while it works
        went = self.write(f"""
await show("tasks/{task}", "Approve once"); const reason = document.querySelector('[data-focus="reason"]'); reason.value = "Drive D is full"; reason.dispatchEvent({{ type: "input" }}); type("ü".repeat(55000));
await show("settings/instructions", "Standing instructions"); await sleep(500); const own = root.querySelector("#set-instructions").all("TEXTAREA")[0]; own.value = "Write in Turkish"; own.dispatchEvent({{ type: "input" }});
restart(); say(await until(() => location.went, "gone"));""")
        found = self.write(f"""
await until(() => root.shown.includes("Standing instructions"), "same screen"); await sleep(500); const out = {{ own: root.querySelector("#set-instructions").all("TEXTAREA")[0].value }};
location.hash = "#/tasks/{task}"; fire("hashchange"); const ask = await until(() => document.body.all("DIALOG").find((x) => x.open && x.shown.includes("Leave without saving?")), "question"); ask.all("BUTTON").find((x) => x.shown.trim() === "Discard").click();
await until(() => root.shown.includes("Approve once"), "card"); out.reason = document.querySelector('[data-focus="reason"]').value; out.typed = box().value.length; say(out);""", went)
        self.assertEqual(found, {"own": "Write in Turkish", "reason": "Drive D is full", "typed": 55000})

    def test_a_half_written_note_goes_along(self) -> None:
        """M1."""
        self.quiet()
        went = self.write("""
await show("notes", "Garden beds"); root.querySelectorAll(".task-row").find((x) => x.shown.includes("Garden beds")).click(); const body = await until(() => root.querySelector(".note-form textarea"), "form");
body.value = "Five beds now"; body.dispatchEvent({ type: "input" }); restart(); say(await until(() => location.went, "gone"));""")
        found = self.write("""
const body = await until(() => root.querySelector(".note-form textarea"), "form"); const out = { body: body.value, title: root.querySelector(".note-form input").value };
location.hash = "#/rules"; fire("hashchange"); out.asked = Boolean(await until(() => document.body.all("DIALOG").find((x) => x.open && x.shown.includes("Discard")), "question")); say(out);""", went)
        self.assertEqual(found, {"body": "Five beds now", "title": "Garden beds", "asked": True})

    def test_text_that_is_too_long_for_an_address_can_be_copied(self) -> None:
        """M1."""
        self.quiet()
        found = self.write("""
await show("tasks/new", "What should Buddy do?"); type("ü".repeat(190000)); restart(); await until(() => root.shown.includes("Copy what you wrote"), "copy"); const link = root.all("A").find((x) => x.shown.includes("new address"));
say({ went: location.went, text: root.querySelector("textarea").value.length, link: link.attrs.href });""")
        self.assertEqual((found["went"], found["text"]), (None, 190000))
        self.assertTrue(self.live("say(Boolean(framed()));", found["link"]))

    def test_instructions_of_another_window_are_shown_and_not_overwritten(self) -> None:
        """L1."""
        self.quiet()
        found = self.write("""
await show("settings/instructions", "Standing instructions"); await sleep(500); const part = root.querySelector("#set-instructions"); const own = part.all("TEXTAREA")[0]; await net.post("settings/instructions", { text: "From the other window", at: null });
own.value = "Mine"; own.dispatchEvent({ type: "input" }); const form = part.all("FORM")[0]; form.dispatchEvent({ type: "submit", preventDefault() {} }); await until(() => part.shown.includes("From the other window"), "both"); const out = { mine: own.value };
press("Keep mine"); form.dispatchEvent({ type: "submit", preventDefault() {} }); await until(async () => 1, "x"); await sleep(800); out.saved = (await net.get("settings/instructions")).text; say(out);""")
        self.assertEqual(found, {"mine": "Mine", "saved": "Mine"})

    def test_settings_has_four_pages_and_links_land_on_the_field(self) -> None:
        self.quiet()
        found = self.write("""
await show("settings", "What it may reach"); const out = { list: root.querySelector(".settings-page").classList.contains("only-list"), pages: root.querySelectorAll(".settings-nav a").length };
await show("settings/sites", "Allowed sites"); await sleep(100); out.focus = document.activeElement.nodeName; out.here = document.activeElement.value; out.others = [Boolean(root.querySelector("#set-model")), Boolean(root.querySelector("#set-limits"))]; document.activeElement.value = "a.example"; document.activeElement.dispatchEvent({ type: "input" });
location.hash = "#/settings/limits"; fire("hashchange"); const ask = await until(() => document.body.all("DIALOG").find((x) => x.open && x.shown.includes("Leave without saving?")), "question"); const press2 = (words) => ask.all("BUTTON").find((x) => x.shown.trim() === words).click();
press2("Cancel"); await sleep(100); out.stayed = Boolean(root.querySelector("#set-sites")) && location.hash; location.hash = "#/settings/limits"; fire("hashchange"); const again = await until(() => document.body.all("DIALOG").find((x) => x.open && x !== ask), "again"); again.all("BUTTON").find((x) => x.shown.trim() === "Discard").click();
await until(() => root.querySelector("#set-limits"), "moved"); await show("settings/sites", "Allowed sites"); await sleep(100); out.back = document.activeElement.value; say(out);""")
        self.assertEqual((found["list"], found["pages"], found["focus"], found["others"]), (True, 4, "TEXTAREA", [False, False]))
        self.assertEqual((found["stayed"], found["back"]), ("#/settings/reach", found["here"]), "what was discarded does not come back")

    def test_two_windows_with_the_same_list_of_sites(self) -> None:
        self.quiet()
        found = self.write("""
await show("settings/sites", "Allowed sites"); await sleep(100); const field = document.activeElement; const now = (await net.get("settings")).values; await net.post("settings", { values: { browser: { allowed_hosts: ["wiki.example"] } }, seen: now });
field.value = [...now.browser.allowed_hosts, "new.example"].join("\\n"); field.dispatchEvent({ type: "input" }); press("Save"); await until(() => root.querySelector("#set-sites textarea").value !== field.value || root.querySelector("#set-sites textarea") !== field, "shown again"); say(root.querySelector("#set-sites textarea").value.split("\\n"));""")
        self.assertEqual(found, ["wiki.example", "new.example"], "what was taken away elsewhere stays away, and what was added here is still there")

    def test_a_held_key_never_decides_what_comes_next(self) -> None:
        """M1: the view appears while Enter is still down from the step before. Here: approving, deleting for good, and allowing all commands."""
        self.demo.store.set_task_status(self.demo.ids["running"], TaskStatus.CANCELLED)
        found = self.write(f"""
const out = {{}}; await show("tasks/{self.demo.ids["command"]}", "Approve once"); await sleep(900); const card = root.querySelector(".ask"); out.approve = await heldThenPressed(card, "Approve once", `/api/approvals/${{card.dataset.approval || card.closest("[data-approval]").dataset.approval}}`);
await show("notes", "Garden beds"); root.querySelectorAll(".task-row").find((x) => x.shown.includes("Garden beds")).click(); await until(() => root.querySelector(".note-form"), "form"); const note = (await net.get("notes?q=")).notes.find((x) => x.title === "Garden beds"); press("Delete"); out.remove = await heldThenPressed(await openDialog("Delete"), "Delete", `/api/notes/${{note.id}}/delete`);
const {{ setAllCommands }} = await import("./forms.js"); setAllCommands(true); out.all = await heldThenPressed(await openDialog("without asking you"), "Allow all commands", "/api/settings/all-commands"); say(out);""")
        self.assertEqual({name: held for name, (held, _) in found.items()}, {"approve": 0, "remove": 0, "all": 0}, "nothing happens while the key is only held")
        self.assertEqual({sent for _, sent in found.values()}, {1}, "and a new press counts once")

    def test_a_held_key_still_writes_lines_in_a_text(self) -> None:
        found = self.write("""
await show("tasks/new", "What should Buddy do?"); const tell = (target, key) => { const event = { type: "keydown", key, repeat: true, target, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; }, stopPropagation() {} }; fire("keydown", event); return event.defaultPrevented; };
const field = document.createElement("input"); document.body.append(field); say([tell(box(), "Enter"), tell(box(), " "), tell(field, " "), tell(field, "Enter"), tell(field, "a"), tell(document.body, "ArrowDown")]);""")
        self.assertEqual(found, [False, False, False, True, False, False])

    def test_a_typed_key_is_asked_about_and_a_closed_part_opens(self) -> None:
        found = self.write("""
await show("settings/model", "API key"); const secret = root.querySelector(".key-form").all("INPUT")[0]; secret.value = "typed-and-not-saved"; location.hash = "#/settings/network"; fire("hashchange");
const ask = await until(() => document.body.all("DIALOG").find((x) => x.open && x.shown.includes("Leave without saving?")), "question"); ask.all("BUTTON").find((x) => x.shown.trim() === "Cancel").click(); await sleep(100); const out = [location.hash, root.querySelector(".key-form").all("INPUT")[0].value];
root.querySelector(".key-form").all("INPUT")[0].value = ""; location.hash = "#/settings/network"; fire("hashchange"); await until(() => root.querySelector("#set-network"), "page"); await sleep(100); out.push(Boolean(root.querySelector("#set-network").open), document.activeElement.nodeName); say(out);""")
        self.assertEqual(found, ["#/settings/buddy", "typed-and-not-saved", True, "INPUT"])

    def test_a_refused_address_stays_in_its_field(self) -> None:
        """L5."""
        self.quiet()
        found = self.write("""
await show("settings/signins", "Website sign-ins"); await until(() => root.querySelector("#set-signins form"), "form"); const form = root.querySelector("#set-signins form"); const input = form.all("INPUT")[0]; input.value = "ftp://mail.example";
form.dispatchEvent({ type: "submit", preventDefault() {} }); await until(() => document.body.shown.includes("That is not a web address."), "refused"); await sleep(100); say(input.value);""")
        self.assertEqual(found, "ftp://mail.example")

    def test_a_page_elsewhere_offers_nothing_on_this_screen(self) -> None:
        """M2."""
        with mock.patch("buddy.web.api.is_loopback", return_value=False):
            found = self.write("""
await show("settings/signins", "Website sign-ins"); await sleep(800); const out = [root.querySelector("#set-signins").shown, "", root.querySelector("#set-signins").all("BUTTON").length]; await show("settings/tray", "When this window is closed"); await sleep(500); out[1] = root.querySelector("#set-tray").shown; say(out);""")
        self.assertIn("only on the computer that runs Buddy", found[0])
        self.assertIn("only on the computer that runs Buddy", found[1])
        self.assertNotIn("wiki.example", found[0])
        self.assertEqual(found[2], 0)

    def test_a_file_taken_out_does_not_stay_in_the_folder(self) -> None:
        self.write("""
await show("tasks/new", "What should Buddy do?"); choose(new File(["a,b"], "list.csv")); await settled(); press("Take out list.csv"); await sleep(1000); say(1);""")
        self.assertFalse((self.work / "buddy-files").exists())

    def test_another_program_gets_no_file(self) -> None:
        """Like G1: an upload waits until Buddy has proved itself, also while the live stream still looks fine."""
        self.quiet()
        found = self.write("""
await show("tasks/new", "What should Buddy do?"); const boot = localStorage.getItem("buddy.boot"); const got = []; await sleep(1500); // the live stream runs now
globalThis.fetch = async (url, options = {}) => { got.push([url, options.body instanceof Blob ? "file" : String(options.body ?? ""), options.headers?.["X-Buddy-Proof"]]); return new Response(JSON.stringify({ boot, nonce: "n", here: "0".repeat(64), path: "C:\\\\x", name: "x" }), { status: 200 }); };
choose(new File(["private"], "secret.txt")); await sleep(500); app.reconnect(); await sleep(300); choose(new File(["private"], "secret.txt")); type("private words"); await sleep(2500); say(got);""")
        self.assertTrue(found, "it was asked for its proof")
        self.assertFalse([item for item in found if item[1] == "file" or "uploads" in item[0] or "private" in item[1]])

    def test_the_bar_leads_back_to_the_browser_window(self) -> None:
        found = self.write("""
const { windowDialog } = await import("./hand.js"); await net.post("signins", { address: "https://mail.example" }); windowDialog(); await until(() => document.body.shown.includes("mail.example"), "dialog"); const out = {};
document.body.all("DIALOG").at(-1).close(); await until(() => root.querySelector(".bands").shown.includes("window is open for you"), "bar"); press("Show"); const dialogs = () => document.body.all("DIALOG").filter((x) => x.open);
const done = await until(() => dialogs()[0]?.all("BUTTON").find((x) => x.shown.trim() === "Done"), "again"); const count = dialogs().length; done.click(); await until(() => !root.querySelector(".bands").shown.includes("window is open for you"), "gone"); say(count);""")
        self.assertEqual(found, 1)
        self.assertIn("mail.example", [item["host"] for item in self.demo.browser.saved])

    def test_an_open_menu_stays_while_the_task_goes_on(self) -> None:
        task = self.demo.ids["running"]
        found = self.write(f"""
await show("tasks/{task}", "I'll read one log per day."); const menu = () => root.querySelector(".task-head .menu"); press("More"); const mine = menu(); await net.post("tasks/{task}/title", {{ title: "Another name" }});
await sleep(1500); const out = {{ same: menu() === mine, open: !mine.hidden }}; say(out);""")
        self.assertEqual(found, {"same": True, "open": True})

    def test_the_trash_deletes_only_what_was_shown(self) -> None:
        from buddy import paths

        def keep(name: str) -> str:
            (self.work / name).write_bytes(b"new")
            return paths.keep_copy(self.demo.config, self.work / name, b"old", paths.content_state(b"new"))

        keep("first.txt")
        time.sleep(1.1)  # the names go by the second
        later = keep("later.txt")
        found = self.write(f"""
const {{ trashDialog }} = await import("./files.js"); let told = 0; const inner = globalThis.fetch;
globalThis.fetch = async (url, options) => {{ const reply = await inner(url, options); if (url !== "/api/trash") return reply; const all = await reply.json(); all.entries = all.entries.filter((x) => told || x.id !== "{later}"); all.count = all.entries.length; return new Response(JSON.stringify(all)); }};
trashDialog(100, () => {{ told += 1; }}); const last = () => document.body.all("DIALOG").filter((x) => x.open).at(-1); const button = (words) => last().all("BUTTON").find((x) => x.shown.trim() === words); await until(() => document.body.shown.includes("first.txt"), "list");
told = 1; button("Empty the trash").click(); await until(() => last().shown.includes("deleted for good"), "question"); const asked = last().shown; button("Empty the trash").click(); await until(() => last().shown.includes("later.txt"), "the newer one"); say([asked, last().shown]);""")
        self.assertIn("1 file", found[0])
        self.assertNotIn("first.txt", found[1])
        self.assertEqual([item.id for item in paths.trash_entries(self.demo.config).entries], [later])

    def test_the_files_of_a_task(self) -> None:
        task = self.demo.ids["files"]
        found = self.write(f"""
await show("tasks/{task}", "4 files"); press("4 files"); await until(() => root.parent.shown.includes("summary.html") || document.body.shown.includes("summary.html"), "list"); const out = {{ list: document.body.shown }};
const row = document.body.querySelectorAll(".file-list li").find((x) => x.shown.includes("summary.html")); row.all("BUTTON").find((x) => x.shown.trim() === "Preview").click();
await until(() => document.body.shown.includes("<script>alert(1)</script>"), "as text"); out.scripts = document.body.all("SCRIPT").length + document.body.all("H1").filter((x) => x.shown.trim() === "Prices").length; say(out);""")
        for words in ("new", "changed", "deleted", "Files that a command or a program made are not listed"):
            self.assertIn(words, found["list"])
        self.assertEqual(found["scripts"], 0)


if __name__ == "__main__":
    unittest.main()
