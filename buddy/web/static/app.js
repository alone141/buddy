// The frame around every screen: sign-in, navigation, status, live updates and notifications.

import { h, put, clear, icon, face, button, reveal, toast, act, confirmBox, closeDialogs } from "./dom.js";
import { popUp } from "./signin.js";
import { t } from "./strings.js";
import { get, post, signIn, ask, untilNew, renew, needKey, isOurs, forgetAll, device, pageName, Stream } from "./net.js";
import { tasksScreen, needsScreen } from "./tasks.js";
import { typedWords, typeAgain } from "./composer.js";
import { plainWords } from "./unsent.js";
import { copyText } from "./markdown.js";
import { windowBand } from "./hand.js";
import { schedulesScreen } from "./schedules.js";
import { skillsScreen } from "./skills.js";
import { searchDialog } from "./search.js";
import { notesScreen, rulesScreen, programsScreen, activityScreen } from "./library.js";
import { setAllCommands } from "./forms.js";
import { settingsScreen } from "./settings.js";
import { updatesScreen } from "./updates.js";
import { setupScreen } from "./setup.js";
import { buddiesScreen } from "./buddies.js";
import { groupsScreen } from "./groups.js";
import { learnedScreen } from "./learning.js";

const SCREENS = {
  tasks: { icon: "tasks", make: tasksScreen },
  groups: { icon: "group", make: groupsScreen },
  needs: { icon: "hand", make: needsScreen },
  schedules: { icon: "clock", make: schedulesScreen },
  notes: { icon: "note", make: notesScreen },
  skills: { icon: "skill", make: skillsScreen },
  rules: { icon: "rule", make: rulesScreen },
  programs: { icon: "program", make: programsScreen },
  activity: { icon: "log", make: activityScreen },
  updates: { icon: "update", make: updatesScreen },
  settings: { icon: "settings", make: settingsScreen },
  buddies: { under: "groups", make: buddiesScreen }, // reached from there, without a place of its own in the bar
  learned: { under: "skills", make: learnedScreen },
};
const PLACES = Object.keys(SCREENS).filter((name) => !SCREENS[name].under);
const PHONE_TABS = ["tasks", "groups", "needs", "schedules"];
const root = document.getElementById("app");
const wayBack = [...root.childNodes]; // the words in index.html about returning to the previous Buddy

export const app = {
  state: null, // the last overview from the server
  screen: null, // the open screen: {node, update?, event?, leave?}
  online: true,
  stranger: false, // somebody answers who has not proved to be Buddy
  long: false, // no contact for a minute or more
  resting: false, // another window has taken this one's place in the live stream
  restart,
  refresh,
  signedOut,
  reconnect: () => stream.start(stream.seq),
  go: (path) => { location.hash = `#/${path}`; },
  notifyOn: () => Boolean(app.state?.notify) && globalThis.Notification?.permission === "granted",
};

let frame = null;
let route = { name: "tasks", args: [] };
let known = null; // approvals and running tasks already seen, for notifications
let refreshTimer = 0;
let refreshing = null;
let again = false;
let boot = null; // the start of Buddy that this page shows
let askLater = false; // "Not now" to notifications

const stream = new Stream({
  onEvent(event) {
    app.screen?.event?.(event);
    if (event.kind !== "message") later();
  },
  onState(state) {
    const [online, resting] = [state !== "off", state === "resting"];
    if (online === app.online && resting === app.resting) return;
    app.resting = resting;
    setOnline(online);
    if (state === "on") {
      refresh();
      tellFront(true);
    }
  },
  onReset: () => goOn(),
  onSignedOut: () => goOn(),
});

let front = null;

/** Buddy's icon beside the clock stays quiet while the user looks at this page. ``again``: the stream is new, so Buddy forgot. */
function tellFront(again = false) {
  const now = document.visibilityState === "visible" && document.hasFocus();
  if (!frame || (now === front && !again)) return;
  front = now;
  post("front", { page: pageName, on: now }).catch(() => { front = null; });
}
for (const name of ["focus", "blur"]) window.addEventListener(name, () => setTimeout(tellFront, 0));
document.addEventListener("visibilitychange", () => tellFront());

const LONG = 60000;
let longTimer = 0;

/** ``stranger``: somebody answers, but not as Buddy would. After a minute without contact, the words point to the shortcut. */
function setOnline(online, stranger = false) {
  if (online) {
    clearTimeout(longTimer);
    app.long = false;
  } else if (app.online) {
    longTimer = setTimeout(() => {
      app.long = true;
      drawFrame();
    }, LONG);
  }
  Object.assign(app, { online, stranger });
  drawFrame();
}

function later() {
  // Never postponed again and again: a busy task sends events all the time.
  if (!refreshTimer) refreshTimer = setTimeout(refresh, 200);
}

export async function refresh() {
  clearTimeout(refreshTimer);
  refreshTimer = 0;
  if (!frame || returning) return undefined;
  if (refreshing) {
    again = true;
    return refreshing;
  }
  refreshing = (async () => {
    try {
      app.state = await get("state");
      notify();
      drawFrame();
      popUp();
      app.screen?.update?.();
    } catch (error) {
      // The stream reports lost contact. What this load missed is asked for again.
      if (error.code !== "signed_out" && !refreshTimer) refreshTimer = setTimeout(refresh, 3000);
    } finally {
      refreshing = null;
      if (again) {
        again = false;
        later();
      }
    }
  })();
  return refreshing;
}

// --- Frame ----------------------------------------------------------------------------

function buildFrame() {
  const parts = {};
  const link = (name, extra = "") => {
    const badge = h("b", { class: "badge", hidden: true });
    const node = h("a", { href: `#/${name}`, class: `nav-item ${extra}`, "data-name": name },
      h("span", { class: "nav-icon" }, icon(SCREENS[name].icon), badge), h("span", null, t(`nav.${name}`)));
    node.badge = badge;
    return node;
  };
  parts.links = PLACES.map((name) => link(name, PHONE_TABS.includes(name) ? "" : "wide-only"));
  const more = h("button", { type: "button", class: "nav-item phone-only", "aria-expanded": "false", onclick: () => {
    parts.sheet.hidden = !parts.sheet.hidden;
    more.setAttribute("aria-expanded", String(!parts.sheet.hidden));
  } }, h("span", { class: "nav-icon" }, icon("more")), h("span", null, t("nav.more")));
  parts.more = more;
  parts.sheet = h("div", { class: "sheet", hidden: true },
    PLACES.filter((name) => !PHONE_TABS.includes(name)).map((name) => h("a", { href: `#/${name}` }, icon(SCREENS[name].icon), t(`nav.${name}`))));
  parts.face = face();
  parts.status = h("div", { class: "status", role: "status" });
  parts.stop = h("button", { type: "button", class: "stop", onclick: stopAll }, icon("stop"), h("span", null, t("stop.all")));
  parts.bands = h("div", { class: "bands" });
  parts.main = h("main", { id: "main", tabindex: "-1" });
  parts.quit = h("button", { type: "button", class: "nav-item wide-only", onclick: closeBuddy }, h("span", { class: "nav-icon" }, icon("power")), h("span", null, t("quit.short")));
  parts.sheetQuit = h("button", { type: "button", onclick: closeBuddy }, icon("power"), t("quit.title"));
  parts.sheet.append(parts.sheetQuit);
  const nav = h("nav", { class: "rail", "aria-label": t("nav.label") }, parts.links, parts.quit, more, parts.sheet);
  const node = h("div", { class: "frame" },
    h("a", { class: "skip", href: "#main", onclick: (event) => { event.preventDefault(); parts.main.focus(); } }, t("nav.skip")),
    h("header", { class: "top" }, h("a", { class: "brand", href: "#/tasks" }, parts.face, h("strong", null, t("app"))), parts.status, h("button", { type: "button", class: "find", title: t("search.title"), "aria-label": t("search.title"), onclick: searchDialog }, icon("search"), h("span", null, t("search.button")), h("kbd", null, "Ctrl K")), parts.stop),
    parts.bands, nav, parts.main);
  return { node, ...parts };
}

function drawFrame() {
  if (!frame || !app.state) return;
  const { tasks, approvals, paused, skills_to_review: skills, programs, update, log_problem: logProblem, web_fallback: fallback, paused_reason: reason, all_commands: free } = app.state;
  frame.quit.hidden = frame.sheetQuit.hidden = !app.state.can_quit;
  const running = tasks.filter((task) => task.status === "running").length;
  const queued = tasks.filter((task) => task.status === "queued").length;
  const needs = approvals.length;
  const mood = !app.online ? "off" : paused ? "paused" : needs ? "needs" : running ? "working" : "idle";
  if (frame.face.dataset.mood !== mood) frame.face.dataset.mood = mood;

  const words = [];
  if (!app.online) words.push(t("status.off"));
  else {
    if (paused) words.push(t("status.paused"));
    else if (running) words.push(t("status.working", { n: running }));
    else if (queued) words.push(t("status.queued", { n: queued }));
    else if (!needs) words.push(t("status.idle"));
  }
  const text = JSON.stringify([words, needs, app.online, update.pending]);
  if (frame.statusSig !== text) {
    frame.statusSig = text;
    put(frame.status, words.map((word) => h("span", null, word)),
      needs > 0 && h("a", { class: "needs-link", href: "#/needs" }, icon("hand"), t("status.needs", { n: needs })),
      update.pending && h("a", { class: "update-link", href: "#/updates", "aria-label": t("status.update"), title: t("status.update") }, icon("update"), h("span", null, t("status.update"))));
  }

  const bands = [];
  if (!app.online) bands.push(h("div", { class: "band off", role: "alert" }, icon("refresh"), h("span", null, t(app.stranger ? "offline.stranger" : app.long ? "offline.long" : "offline.text"))));
  if (paused) {
    bands.push(h("div", { class: "band paused", role: "alert" }, icon("pause"), h("span", null, t(reason === "restored" ? "paused.restored" : "paused.text"),
      app.state.old_instructions && [" ", t("paused.instructions"), " ", h("a", { href: "#/settings/instructions" }, t("paused.instructions.check")), "."]),
      button(t("paused.resume"), { kind: "primary", icon: "play", small: true, onclick: resume })));
  }
  if (update.notice) bands.push(rollbackBand(update.notice));
  if (app.resting) {
    bands.push(h("div", { class: "band off", role: "alert" }, icon("pause"), h("span", null, t("resting.text")),
      button(t("resting.here"), { small: true, onclick: () => app.reconnect() })));
  }
  if (logProblem) {
    bands.push(h("div", { class: "band off", role: "alert" }, icon("alert"), h("span", null, t("log.problem"), " ", h("small", null, reveal(logProblem, { line: true })))));
  }
  if (fallback) {
    bands.push(h("div", { class: "band rollback", role: "alert" }, icon("alert"), h("span", null, t("fallback.text"), " ", h("small", null, reveal(fallback.error || "", { line: true }))),
      h("a", { class: "button small", href: "#/settings/port" }, t("new.open.settings"))));
  }
  if (free) {
    bands.push(h("div", { class: "band free", role: "status" }, icon("program"), h("span", null, t("commands.band")),
      button(t("commands.turn.off"), { small: true, onclick: (event) => act(event.currentTarget, async () => {
        await setAllCommands(false);
        toast(t("commands.off"));
        refresh();
      }) })));
  }
  const byHand = windowBand();
  if (byHand) bands.push(byHand);
  const wish = app.state.notify && !app.state.tray && !askLater && globalThis.Notification?.permission === "default";
  if (wish) {
    bands.push(h("div", { class: "band free", role: "status" }, icon("hand"), h("span", null, t("notify.band")),
      button(t("notify.allow"), { small: true, onclick: async () => {
        await Notification.requestPermission();
        askLater = true;
        drawFrame();
      } }), button(t("notify.later"), { small: true, kind: "quiet", onclick: () => {
        askLater = true;
        drawFrame();
      } })));
  }
  const bandSig = JSON.stringify([Boolean(free), app.state.hand_window, wish, app.stranger, app.long, app.online, app.resting, paused, reason, app.state.old_instructions, update.notice, logProblem, fallback]);
  if (frame.bandSig !== bandSig) {
    frame.bandSig = bandSig;
    put(frame.bands, bands);
  }

  for (const node of frame.links) {
    const name = node.dataset.name;
    const count = { needs, notes: app.state.notes_to_look_at, groups: app.state.groups_waiting.length, skills: skills + app.state.suggestions, programs, updates: update.pending ? 1 : 0, rules: app.state.rules_to_confirm, settings: app.state.connectors }[name] || 0;
    node.badge.hidden = !count;
    node.badge.textContent = count > 99 ? "99+" : String(count);
    node.setAttribute("aria-label", count ? `${t(`nav.${name}`)}, ${count}` : t(`nav.${name}`));
    node.badge.classList.toggle("loud", name === "needs");
    if (name === (SCREENS[route.name].under || route.name)) node.setAttribute("aria-current", "page");
    else node.removeAttribute("aria-current");
  }
  frame.more.classList.toggle("current", !PHONE_TABS.includes(SCREENS[route.name].under || route.name));
  document.title = `${needs ? `(${needs}) ` : ""}${t("app")}`;
  document.querySelector('link[rel="icon"]').href = needs ? "/static/icon-alert.svg" : "/static/icon.svg";
  if (needs) navigator.setAppBadge?.(needs).catch(() => {});
  else navigator.clearAppBadge?.().catch(() => {});
}

const NOTICES = { failed: "notice.title", database: "notice.database", stopped: "notice.stopped" };

/** Without a kind, only what the notice itself shows is claimed. An older database always leaves kept work. */
function noticeKind(notice) {
  if (Object.hasOwn(NOTICES, notice.kind || "")) return notice.kind;
  return notice.failed_version ? "failed" : notice.kept_work ? "database" : "stopped";
}

function rollbackBand(notice) {
  return h("div", { class: "band rollback", role: "alert" }, icon("alert"),
    h("span", null, t(NOTICES[noticeKind(notice)], { failed: notice.failed_version, running: notice.running_version }), " ", h("small", null, reveal(notice.reason, { line: true }),
      notice.kept_work && [" ", t("notice.work"), " ", h("code", null, reveal(notice.kept_work, { strict: true })), "."], notice.advice && [" ", reveal(notice.advice, { line: true })])),
    h("a", { class: "button small", href: "#/updates" }, t("notice.see")),
    button(t("notice.dismiss"), { small: true, onclick: (event) => act(event.currentTarget, async () => {
      await post("updates/notice/dismiss");
      refresh();
    }) }));
}

async function stopAll(event) {
  // No question first: this has to work at once, and a stopped task can be continued.
  await act(event.currentTarget, async () => {
    await post("stop-all", {}, 30);
    toast(t("stop.done"));
  }, (error) => toast(t("stop.failed", { why: error.message }), "bad"));
  refresh();
}

async function closeBuddy(event) {
  await act(event?.currentTarget || null, async () => {
    try {
      await post("quit");
    } catch (error) {
      if (error.code !== "still_busy") throw error;
      if (!(await confirmBox(t("quit.title"), t("quit.busy", { n: error.extra.running }), t("quit.title")))) return;
      await post("quit", { confirmed: true });
    }
    leave();
    put(root, gate(t("quit.done"), t("quit.done.text"), "paused"));
    // Somebody may start Buddy again while this window is still open.
    untilNew(boot, { pause: 3000, turns: Infinity }).then(() => goOn());
  });
}

/**
 * Restart Buddy and wait for the new one. ``moved`` is the page's new address, when it changes.
 * Nothing secret is sent while waiting: another program could hold the port in between.
 */
export async function restart(body = {}, moved = null) {
  // On another port this page cannot ask first, so it takes a one-time link along. Buddy gets only the hash.
  const token = moved && isHere() && globalThis.crypto?.subtle ? hex(crypto.getRandomValues(new Uint8Array(32))) : null;
  if (token) body = { ...body, link: hex(new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(token)))) };
  const { home } = await post("restart", body);
  leave();
  await waitForStart(moved, token && home ? `${home}#open=${token}` : moved);
}

async function waitForStart(moved, link) {
  put(root, gate(t("restart.title"), h("span", { role: "status" }, h("i", { class: "dots" }), t("restart.text")), "working",
    moved && h("p", null, t("restart.moved"), " ", h("a", { href: link }, moved))));
  const found = await untilNew(boot, { moved: Boolean(moved) });
  if (found === "new") goOn();
  else if (found === "moved") moveOn(link);
  // Never by loading this page again: while Buddy is away, another program could answer that.
  else put(root, gate(t("restart.failed"), t("restart.failed.text"), "off", button(t("again"), { kind: "primary", onclick: () => waitForStart(moved, link) })));
}

const unsentText = () => typedWords().map(([key, text]) => plainWords([key.replace(/^=/, ""), text])).filter((text) => text.trim()).join("\n\n");

/** Nobody has vouched for the program at the new port. So what is typed and not sent stays here, for the user to copy. */
function moveOn(link) {
  const words = unsentText();
  if (!words) {
    leaveFor(link, false);
    return;
  }
  put(root, gate(t("moved.title"), t("moved.text"), "off", h("textarea", { rows: 6, readonly: true, "aria-label": t("moved.words"), value: words }),
    h("a", { class: "button primary", href: link }, t("moved.go"))));
}

/** The page's address at another port. From another computer it keeps its host. */
export function atPort(url) {
  if (isHere()) return url;
  const there = new URL(location.origin);
  there.port = new URL(url).port;
  return `${there.origin}/`;
}

const hex = (values) => Array.from(values, (value) => value.toString(16).padStart(2, "0")).join("");
const isHere = () => /^(127\.0\.0\.1|\[::1\]|(.+\.)?localhost)$/.test(location.hostname);

const MOST_IN_ADDRESS = 900000; // a browser cuts off or refuses an address of about a million characters

/** More was typed than an address can hold. It stays here to be copied, and the user goes on by hand. */
function tooLong(link) {
  const words = unsentText();
  put(root, gate(t("long.title"), t("long.text"), "off", h("textarea", { rows: 8, readonly: true, "aria-label": t("moved.words"), value: words }),
    h("div", { class: "actions" }, button(t("copy"), { kind: "primary", icon: "copy", onclick: () => copyText(words) }), h("a", { class: "button", href: link, onclick: () => localStorage.clear() }, t("moved.go")))));
}

/** Go to the address of this start of Buddy. The screen and what is typed so far come along, in the part that is never sent. */
function leaveFor(link, withWords = true) {
  const more = new URLSearchParams();
  if (location.hash.startsWith("#/")) more.set("to", location.hash.slice(1));
  const words = JSON.stringify(typedWords());
  if (withWords && words !== "[]") {
    const before = String(more);
    more.set("text", words);
    if (String(more).length > MOST_IN_ADDRESS) {
      tooLong(before ? `${link}&${before}` : link);
      return;
    }
  }
  if (link.includes("#open=")) localStorage.clear(); // this address is never used again
  location.replace(link.includes("#open=") ? `${link}&${more}` : link);
}

let returning = null;

/**
 * The session is gone: Buddy started again, or its time was over. Get a new one and go on, without a question.
 * Whoever answers may be another program. So everything here stays as it is until Buddy has proved itself, and
 * this page goes on asking, less and less often.
 */
function goOn(found = null) {
  returning ??= comeBack(found).finally(() => { returning = null; });
  return returning;
}

async function comeBack(found) {
  stream.stop();
  const began = Date.now();
  let refusals = 0;
  for (let pause = 1000; !found; pause = Math.min(pause * 1.7, 20000)) {
    try {
      found = await renew();
    } catch (error) {
      if (error.code === "ended") {
        signedOut(true);
        return;
      }
      if (error.code !== "offline") refusals += 1;
      const stranger = refusals >= 3;
      if (frame) setOnline(false, stranger);
      else if ((stranger || Date.now() - began > LONG) && !closed()) put(root, closedGate());
      await new Promise((done) => { setTimeout(done, pause * (0.8 + Math.random() * 0.4)); });
    }
  }
  app.stranger = false;
  if (found.go) leaveFor(found.go);
  else if (frame && found.boot === boot) {
    app.reconnect();
    setTimeout(refresh, 0);
  } else await enter(found);
}

async function resume(event) {
  await act(event.currentTarget, async () => {
    await post("resume");
    toast(t("paused.resumed"));
  });
  refresh();
}

// --- Notifications --------------------------------------------------------------------

function notify() {
  const approvals = new Map(app.state.approvals.map((item) => [item.id, item]));
  const open = new Map(app.state.tasks.filter((task) => !task.parent_id && !task.group_id).map((task) => [task.id, task]));
  const first = known === null;
  const before = known || { approvals: new Set(), active: new Set(), full: new Set() };
  known = {
    approvals: new Set(approvals.keys()),
    full: new Set(app.state.groups_waiting.map((group) => group.id)),
    active: new Set([...open.values()].filter((task) => !["done", "failed", "cancelled"].includes(task.status)).map((task) => task.id)),
  };
  if (first || app.state.tray || !app.notifyOn() || document.hasFocus()) return;
  const show = (title, body, tag, path) => {
    const note = new Notification(title, { body, tag, icon: "/static/icon.svg" });
    note.onclick = () => {
      window.focus();
      app.go(path);
      note.close();
    };
  };
  for (const item of approvals.values()) {
    if (!before.approvals.has(item.id)) show(t("notify.needs"), item.group?.title || item.task_title, `ask-${item.id}`, item.group ? `groups/${item.group.id}` : `tasks/${item.task_id}`);
  }
  for (const group of app.state.groups_waiting) {
    if (!before.full.has(group.id)) show(t("notify.needs"), group.title, `group-${group.id}`, `groups/${group.id}`);
  }
  for (const id of before.active) {
    const task = open.get(id);
    if (task && (task.status === "done" || task.status === "failed")) show(t(`notify.${task.status}`), task.title, `task-${id}`, `tasks/${id}`);
  }
}

// --- Screens --------------------------------------------------------------------------

function readRoute() {
  const [name, ...args] = location.hash.replace(/^#\/?/, "").split("/").map((part) => {
    try { return decodeURIComponent(part); } catch { return ""; }
  });
  return Object.hasOwn(SCREENS, name) ? { name, args } : { name: "tasks", args: [] };
}

let shownHash = "";

async function show() {
  if (!frame) return;
  const next = readRoute();
  if (app.screen?.name === next.name && app.screen.open) {
    route = next;
    await app.screen.open(next.args); // it may ask first, and stay where it is
    shownHash = location.hash;
  } else {
    if (app.screen?.mayLeave && !(await app.screen.mayLeave())) {
      history.replaceState(null, "", shownHash || "#/tasks");
      return;
    }
    shownHash = location.hash;
    app.screen?.leave?.();
    route = next;
    app.screen = SCREENS[next.name].make(next.args);
    app.screen.name = next.name;
    put(frame.main, app.screen.node);
    frame.main.scrollTop = 0;
  }
  frame.sheet.hidden = true;
  frame.more.setAttribute("aria-expanded", "false");
  drawFrame();
}

window.addEventListener("hashchange", () => {
  if (LINK.test(location.hash)) start(); // a new link opened in a window that already shows this page
  else show();
});
window.addEventListener("buddy-lost", (event) => goOn(event.found));
window.addEventListener("storage", (event) => {
  if (event.key === "buddy.out") {
    forgetAll();
    signedOut(true);
  } else if (event.key === "buddy.proof" && event.newValue && closed()) start(); // another window was opened
});
document.addEventListener("click", (event) => {
  if (frame && !frame.sheet.hidden && !event.target.closest(".rail")) frame.sheet.hidden = true;
});

// --- Starting -------------------------------------------------------------------------

export async function enter(session) {
  boot = session.boot;
  needKey().catch(() => {}); // without one, this page only has to be opened again after a restart
  if (session.setup) {
    leave();
    put(root, setupScreen({ done: () => enter({ ...session, setup: false }) }));
    return;
  }
  let state;
  put(root, h("p", { class: "boot" }, t("loading")));
  try {
    state = await get("state");
  } catch (error) {
    if (error.code !== "signed_out") troubled(error);
    return;
  }
  leave(); // after a crash the screens from before are still there
  app.state = state;
  frame = buildFrame();
  known = null;
  notify();
  popUp();
  put(root, frame.node);
  clearTimeout(longTimer);
  Object.assign(app, { online: true, long: false, stranger: false, resting: false });
  show();
  stream.start(app.state.seq);
}

function leave() {
  stream.stop();
  app.screen?.leave?.();
  app.screen = null;
  app.state = null;
  frame = null;
  document.title = t("app");
}

/** The page cannot go on by itself. ``always``: also when it shows something like "Buddy is restarting". */
function signedOut(always = false) {
  if (!always && !frame && root.querySelector(".gate")) return;
  leave();
  closeDialogs();
  put(root, closedGate());
  ask().then((now) => closed() && put(root, closedGate(now))).catch(() => {});
}

const closed = () => root.querySelector(".gate.closed");

function gate(title, text, mood, ...rest) {
  return h("div", { class: "gate" }, h("div", { class: "gate-card" }, face(mood), h("h1", null, title), h("p", null, text), rest));
}

/**
 * What somebody sees who opens the page without its link. On this computer the shortcut is the way in, and the
 * password, if there is one, is for the page of another Windows account.
 */
function closedGate(now = {}, why = "") {
  const usual = localStorage.getItem("buddy.way") === "password";
  const form = now.has_password && !isOurs(); // somebody else can say that there is a password, to get it
  let card;
  if (!isHere()) {
    card = form ? gate(t("sign.title"), t("sign.text"), "idle", passwordForm(), h("p", { class: "small muted" }, t("sign.forgot")))
      : gate(t("gate.far"), t("gate.far.text"), "idle");
  } else {
    card = gate(t("gate.title"), why || t("gate.text"), "idle",
      form ? h("details", { open: usual }, h("summary", null, t("gate.password")), passwordForm())
        : !isOurs() && h("p", { class: "small muted" }, t("gate.account")));
  }
  card.classList.add("closed");
  return card;
}

function passwordForm() {
  const input = h("input", { type: "password", id: "password", autocomplete: "current-password", required: true, maxlength: 1024 });
  const problem = h("p", { class: "problem", role: "alert" });
  const go = button(t("sign.in"), { kind: "primary", type: "submit" });
  let timer = 0;
  const wait = (seconds) => {
    clearInterval(timer);
    go.disabled = seconds > 0;
    if (seconds <= 0) return put(problem);
    put(problem, t("sign.wait", { n: seconds }));
    timer = setInterval(() => {
      seconds -= 1;
      if (seconds > 0) put(problem, t("sign.wait", { n: seconds }));
      else wait(0);
    }, 1000);
    return undefined;
  };
  return h("form", { onsubmit: async (event) => {
    event.preventDefault();
    if (go.disabled) return;
    let pause = 0;
    await act(go, async () => {
      const session = await signIn("sign-in", { password: input.value, device: device() });
      input.value = "";
      localStorage.setItem("buddy.way", "password");
      await enter(session);
    }, (error) => {
      put(problem, error.message);
      input.select();
      pause = error.code === "too_many" ? error.extra.retry_after : 0;
    });
    if (pause) wait(pause);
  } }, h("label", { for: "password" }, t("sign.password")), input, problem, go);
}

function troubled(error) {
  put(root, gate(t("status.off"), error.message, "off", button(t("again"), { kind: "primary", onclick: start })));
}

/** Draw the first screen. If that fails, the way back to the previous Buddy comes into view again. */
async function start() {
  try {
    await firstScreen();
  } catch (error) {
    put(root, wayBack);
    throw error;
  }
  if (!root.contains(wayBack[0])) reportStart();
}

let reported = false;

/** Tell Buddy once that its page works. Carries no secret and says nothing else. */
function reportStart() {
  if (reported) return;
  reported = true;
  fetch("/api/page-started", { method: "POST", credentials: "omit", headers: { "Content-Type": "application/json", "X-Buddy-Proof": "none" }, body: "{}" }).catch(() => {});
}

const LINK = /^#(open|password)=([\w-]{20,100})(?:&(.*))?$/;

async function firstScreen() {
  // One-time links carry their token after the #, which is never sent in a request line.
  const [, part, token, rest] = location.hash.match(LINK) || [];
  let why = "";
  if (token) {
    const more = new URLSearchParams(rest);
    const to = part === "password" ? "/settings/password" : more.get("to");
    history.replaceState(null, "", /^\/[\w./%-]*$/.test(to || "") ? `/#${to}` : "/");
    leave();
    try {
      const session = await signIn("open", { token });
      localStorage.removeItem("buddy.way");
      typeAgain(more.get("text"));
      await enter(session);
      if (to === "/quit") { // "Close Buddy" beside the clock, while tasks run
        app.go("tasks");
        closeBuddy();
      }
      return;
    } catch (error) {
      if (error.code !== "link") {
        troubled(error);
        return;
      }
      why = error.message;
    }
  }
  let now;
  let session = null;
  try {
    // First without any secret. ``renew`` then sends them only to the start of Buddy that they belong to.
    now = await ask();
    session = await renew();
  } catch (error) {
    if (error.code === "ended") put(root, closedGate(now, why));
    else troubled(error.code ? error : new Error(t("error.offline")));
    return;
  }
  if (session.go) leaveFor(session.go);
  else await enter(session);
}

// Relative times such as "5 min ago" get old while nothing else changes.
setInterval(() => {
  app.screen?.tick?.();
  if (app.state?.hand_window) refresh(); // it also closes by itself
}, 30000);

start();
