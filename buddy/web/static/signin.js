// The pop-up for a page that asks a task to sign in. What the user enters goes to Buddy on this PC, from there into that page, and nowhere else.
// Nothing of it is kept in this page: not in the draft of a message, not in the storage of the browser.

import { h, put, icon, button, dialog, act, toast, ago, fullTime, reveal, spinner } from "./dom.js";
import { t } from "./strings.js";
import { get, post } from "./net.js";
import { field, text, toggle } from "./forms.js";
import { app } from "./app.js";
import { watch, counts } from "./guard.js";
import { windowDialog } from "./hand.js";

const PAUSE = 1500; // after the last key. A pop-up must not catch what is being typed somewhere else.
const SETTLE = 600; // Enter counts only after a moment: it was perhaps meant for what was there before.
const offered = new Set(); // requests that have popped up by themselves in this window
let shown = null; // { id, node, busy }
let typedAt = 0;
let timer = 0;

document.addEventListener("keydown", () => { typedAt = Date.now(); }, true);

/** Opens the pop-up for the next request, and closes one that was settled in another window. Called after every look at Buddy's state. */
export function popUp() {
  clearTimeout(timer);
  const waiting = (app.state?.approvals || []).filter((item) => item.sign_in);
  if (shown && !shown.busy && !waiting.some((item) => item.id === shown.id)) shown.node.close();
  const next = waiting.find((item) => !offered.has(item.id));
  if (shown || !next || !app.state.here || app.state.paused) return;
  const left = PAUSE - (Date.now() - typedAt);
  if (left > 0 || document.visibilityState !== "visible" || document.querySelector("dialog")) {
    timer = setTimeout(popUp, Math.max(left, 500));
    return;
  }
  signInDialog(next);
}

const decide = (item, how) => post(`approvals/${item.id}/sign-in`, { how });

/** The same request as a card in the task, for when the pop-up was closed. */
export function signInCard(item, source) {
  const card = h("section", { class: "ask question", "aria-label": t("login.title"), "data-approval": item.id });
  watch(card);
  const skip = button(t("login.skip"), { icon: "close", onclick: (event) => counts(event) && act(event.currentTarget, async () => {
    await decide(item, "skip");
    app.refresh();
  }) });
  return put(card,
    h("header", null, icon("globe"), h("h3", null, t("login.title")), h("time", { title: fullTime(item.created_at) }, ago(item.created_at))),
    source,
    h("p", { class: "ask-summary", dir: "auto" }, reveal(item.summary, { strict: true })),
    h("p", { class: "ask-note" }, icon("shield"), h("span", null, t(app.state?.here ? "login.card" : "login.elsewhere"))),
    h("div", { class: "actions" }, app.state?.here && button(t("login.open"), { kind: "primary", icon: "globe", onclick: (event) => counts(event) && signInDialog(item) }), skip));
}

export function signInDialog(item) {
  if (shown) return;
  offered.add(item.id);
  const body = h("div", { class: "dialog-body" }, spinner());
  const mine = { id: item.id, busy: false, node: null };
  shown = mine;
  mine.node = dialog(t("login.title"), () => body);
  mine.node.addEventListener("close", () => {
    shown = null;
    popUp();
  });
  const leave = () => mine.node.close();
  let save = true;
  let named = ""; // the name that was entered, for another try

  const end = (how) => (event) => counts(event) && act(event.currentTarget, async () => {
    await decide(item, how);
    leave();
    app.refresh();
  });

  function gone() {
    put(body, h("p", null, t("login.gone")), h("div", { class: "actions end" }, button(t("login.skip"), { onclick: end("skip") }),
      button(t("login.again"), { kind: "primary", icon: "refresh", onclick: end("open") })));
  }

  async function load(said = "") {
    try {
      const { login } = await get(`approvals/${item.id}/sign-in`);
      if (login) draw(login, said || login.problem);
      else gone();
    } catch (error) {
      if (error.status === 404) leave();
      else put(body, h("p", { class: "problem", role: "alert" }, error.message), h("div", { class: "actions end" }, button(t("again"), { onclick: () => load() })));
    }
  }

  function draw(login, said) {
    const code = login.kind === "code";
    const since = Date.now();
    const site = h("strong", null, reveal(login.host, { strict: true }));
    const name = login.has_name && !code && text(named || login.name, () => {}, { required: true, maxlength: 1000, autofocus: !login.saved });
    const secret = h("input", { type: code ? "text" : "password", inputmode: code ? "numeric" : null, autocomplete: "off", spellcheck: "false", maxlength: 1000,
      required: !login.saved || code, placeholder: login.saved && !code ? t("login.saved") : "", autofocus: !name });
    const problem = h("p", { class: "problem", role: "alert" }, said && reveal(said));
    const go = button(t(code ? "login.code.go" : "login.go"), { type: "submit", kind: "primary", icon: "check" });
    const wait = h("p", { class: "hint", role: "status" });
    const others = [button(t("login.skip"), { onclick: end("skip") }), button(t("login.window"), { onclick: (event) => counts(event) && act(event.currentTarget, async () => {
      const { window: now } = await post(`approvals/${item.id}/sign-in`, { how: "window", save }, 90);
      offered.delete(item.id); // if the page still asks after that, so does Buddy
      leave();
      windowDialog(now);
    }) })];

    async function send(event) {
      event.preventDefault();
      if (mine.busy || Date.now() - since < SETTLE) return;
      mine.busy = true;
      put(problem);
      put(wait, h("i", { class: "dots" }), t("login.busy"));
      for (const one of [go, ...others]) one.disabled = true;
      const entered = { how: "enter", host: login.host, turn: login.turn, name: name ? name.value.trim() : "", secret: secret.value, save };
      secret.value = "";
      named = entered.name;
      try {
        const { state, problem: why, saved } = await post(`approvals/${item.id}/sign-in`, entered, 200);
        mine.busy = false;
        if (state === "done") {
          toast(why || t(!save ? "login.done" : saved ? "login.done.saved" : "login.done.unsaved"), why ? "bad" : undefined);
          leave();
          app.refresh();
        } else if (state === "next") load();
        else load(why || t(code ? "login.wrong.code" : "login.wrong"));
      } catch (error) {
        mine.busy = false;
        load(error.message);
      }
    }

    const form = h("form", { class: "sign-in", autocomplete: "off", onsubmit: send },
      h("p", null, t(code ? "login.code" : "login.text"), " ", site, "."),
      h("p", { class: "hint" }, t("login.page"), " ", reveal(login.title || "", { strict: true }), h("br"), t("login.task"), " ", reveal(item.group?.title || item.task_title || "", { strict: true })),
      !login.encrypted && h("div", { class: "note-bar" }, icon("alert"), h("span", null, t("login.open.line"))),
      problem,
      name && field(t("login.name"), name), field(t(code ? "login.code.label" : "login.password"), secret),
      !code && toggle(t("login.save"), save, (on) => { save = on; }, t("login.save.hint")),
      wait, h("div", { class: "actions end" }, others, go));
    put(body, form);
    watch(form);
    (name && !login.saved && !said ? name : secret).focus();
  }

  load();
}
