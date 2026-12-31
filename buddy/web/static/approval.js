// The card that asks the user. Used inside a task and in the "Needs you" view.

import { h, put, icon, button, iconButton, reveal, line, codeText, dialog, act, toast, ago, fullTime } from "./dom.js";
import { t } from "./strings.js";
import { get, post } from "./net.js";
import { copyText } from "./markdown.js";
import { diffView, testLine, testState } from "./diff.js";
import { app } from "./app.js";
import { watch, counts } from "./guard.js";
import { buddyFace, listed } from "./buddies.js";
import { keep, keptWords, forget } from "./unsent.js";
import { signInCard } from "./signin.js";

const RISK_ICONS = { write: "edit", execute: "program", external: "globe", control: "screen", read: "file" };

// Cards about Buddy's own code, and their titles.
const OWN = { self_propose_update: "ask.self", self_test: "ask.trial" };
const TITLES = { suggest_buddy: "ask.new.buddy", save_skill: "ask.skill", change_skill: "ask.skill", save_note: "ask.note", delete_note: "ask.note.delete" };
const loaded = new Map(); // whole texts that were too long for the overview

/**
 * The card for one request. A long text is loaded on its own, and nothing can be approved
 * before all of it is on the page.
 */
export function approvalCard(item, options = {}) {
  const own = OWN[item.tool] && item.kind === "action";
  if (item.detail !== null && !own) return makeCard(item, options);
  if (loaded.has(item.id)) return makeCard({ ...item, ...loaded.get(item.id), offers: item.offers }, options);
  const holder = h("div", { class: "ask-holder", "data-approval": item.id });
  const load = async () => {
    put(holder, h("section", { class: "ask" }, h("header", null, icon("hand"), h("h3", null, t(own ? OWN[item.tool] : `ask.${item.risk || "other"}`))),
      h("p", { class: "loading", role: "status" }, h("i", { class: "dots" }), t("ask.loading"))));
    try {
      const { detail: text, proposal, preview } = await get(`approvals/${item.id}`);
      loaded.set(item.id, { detail: text, proposal, preview });
      put(holder, makeCard({ ...item, detail: text, proposal, preview }, options));
    } catch (error) {
      put(holder, h("section", { class: "ask" }, h("header", null, icon("alert"), h("h3", null, t("ask.load.failed"))),
        h("p", null, error.message), h("div", { class: "actions" }, button(t("again"), { onclick: load }))));
    }
  };
  load();
  return holder;
}

/** Who asks. The name comes from the user's own Buddies, never from a text of the model. */
const who = (item) => ({ who: item.buddy?.name || "Buddy" });

/** Where the request comes from, when the card does not stand in that place. */
const source = (item) => h("a", { class: "ask-task", href: item.group ? `#/groups/${item.group.id}` : `#/tasks/${item.task_id}` }, t(item.group ? "ask.group" : "ask.task"), ": ", line(item.group ? item.group.title : item.task_title), icon("right"));

function makeCard(item, { showTask = false } = {}) {
  if (item.proposal || item.preview) return ownCard(item, showTask);
  if (item.sign_in) return signInCard(item, showTask && source(item));
  const newBuddy = item.tool === "suggest_buddy";
  const question = item.kind === "question";
  const recovery = item.kind === "recovery";
  const heading = question ? t("ask.question", who(item)) : recovery ? t("ask.recovery") : t((item.tool.includes("__") && "ask.connector") || TITLES[item.tool] || OWN[item.tool] || `ask.${item.risk || "other"}`, who(item)) + (item.asked_by?.length ? t("ask.asked.by", { names: listed(item.asked_by) }) : "");
  const strict = (text) => reveal(text, { strict: true });
  const summary = h("p", { class: "ask-summary", dir: "auto" }, question ? reveal(item.question || item.summary) : strict(item.summary));
  const card = h("section", { class: `ask ${item.kind}`, "aria-label": heading, "data-approval": item.id });
  const send = sender(item, card);
  const { again, rest } = askedAgain(item);
  if (again?.found) card.classList.add("suspicious");

  const parts = [
    h("header", null, item.buddy ? buddyFace(item.buddy, "small") : icon(question ? "question" : recovery ? "alert" : (newBuddy ? "group" : RISK_ICONS[item.risk]) || "hand"),
      h("h3", null, heading), h("time", { title: fullTime(item.created_at) }, ago(item.created_at))),
    showTask && source(item),
    again,
    summary,
  ];
  if (recovery) parts.push(h("p", { class: "ask-note" }, t("ask.recovery.text")));
  if (question ? !item.question : item.detail) parts.push(detail(item, card, rest, again?.found));
  if (!question && !newBuddy && item.workspace) {
    parts.push(h("p", { class: "ask-where" }, icon("folder"), h("span", null, t("ask.where"), " ", h("code", null, strict(item.workspace)))));
  }
  if (item.risk === "execute") parts.push(h("p", { class: "ask-note" }, icon("shield"), h("span", null, t("ask.execute.note"))));
  if (app.state?.paused) parts.push(h("p", { class: "ask-note" }, icon("pause"), h("span", null, t("ask.paused"))));
  parts.push(question ? answerForm(item, send) : decisionButtons(item, recovery, send, newBuddy && !recovery ? { approve: t("ask.new.buddy.yes"), done: t("ask.new.buddy.done") } : undefined));
  return put(card, ...parts);
}

/**
 * What stands above a question that Buddy asks again, and the rest of the detail. That it asks again
 * comes from the store. Text from a page stays apart from Buddy's own words, in a box of its own.
 */
function askedAgain(item) {
  if (!item.asked_before) return { again: null, rest: item.detail };
  const known = /^(Buddy asks because|Something changed after)/.test(item.detail) && item.detail.includes("\n\n");
  const end = known ? item.detail.indexOf("\n\n") : 0;
  const changes = item.detail.slice(0, end).split("\n").filter((row) => row.startsWith("  | ")).map((row) => row.slice(4));
  const quoted = changes.length > 0 && codeText(changes.join("\n"));
  const again = h("div", { class: "ask-again" }, h("h4", null, icon("alert"), t("ask.again")), h("p", null, t("ask.again.text")),
    quoted && [h("p", null, t("ask.again.changes")), quoted]);
  again.found = quoted ? quoted.found : 0;
  return { again, rest: known ? item.detail.slice(end + 2) : item.detail };
}

/** Sends a decision for a click, if the click can have been meant for this card. */
function sender(item, card) {
  watch(card);
  return (event, body, done) => {
    if (!counts(event)) return;
    act(event.currentTarget, async () => {
      card.classList.add("busy");
      try {
        await post(`approvals/${item.id}`, body);
        forget(`ask:${item.id}`);
        loaded.delete(item.id);
        toast(done);
        app.refresh();
      } catch (error) {
        if (error.status === 409 || error.status === 404) app.refresh();
        throw error;
      } finally {
        card.classList.remove("busy");
      }
    });
  };
}

/** "What: one; two" as a sentence and a list. Every character of it stays, apart from the marks between. */
function sentence(words) {
  const strict = (text) => reveal(text, { strict: true });
  const at = words.indexOf(": ");
  const items = at < 0 ? [] : words.slice(at + 2).split("; ");
  return items.length < 2 ? strict(words) : [strict(words.slice(0, at + 1)), h("ul", { class: "names" }, items.map((one) => h("li", null, strict(one))))];
}

/** What is wrong, in red, and then calmly what the change reaches. */
function groups({ problems = [], touches = [] }) {
  const part = (title, items, look, name, advice) => items.length > 0 && h("div", { class: look }, h("h4", null, t(title)),
    h("ul", null, items.map((words) => h("li", null, icon(name), h("div", null, sentence(words))))), advice && h("p", null, t(advice)));
  return [part("ask.self.problems", problems, "ask-warnings", "alert", "ask.self.advice"), part("ask.self.touches", touches, "ask-touches", "file")];
}

/**
 * A change to Buddy's own code: to be tested (preview), or to become the next version (proposal).
 * No rule can ever cover either, so there is only this one decision.
 */
function ownCard(item, showTask) {
  const { proposal } = item;
  const change = proposal || item.preview;
  const title = t(proposal ? "ask.self" : "ask.trial");
  const card = h("section", { class: "ask own", "aria-label": title, "data-approval": item.id });
  const send = sender(item, card);
  const { again } = askedAgain(item);
  const unread = h("p", { class: "ask-note" });
  const diff = diffView(change.diff, { safety: change.safety_files, onread: (left, total) => {
    unread.hidden = left === 0;
    put(unread, icon("file"), t("diff.unread", { n: left, total }));
  } });
  const raw = h("details", { class: "raw" }, h("summary", null, t("ask.self.raw")));
  raw.addEventListener("toggle", () => raw.open && raw.children.length === 1 && raw.append(codeText(item.detail)), { once: true });
  if (change.problems.length > 0 || diff.found > 0 || again?.found || (proposal && testState(proposal.tests) !== "good")) card.classList.add("suspicious");
  const note = (name, words) => words && h("p", { class: "ask-note" }, icon(name), h("span", null, words));
  return put(card,
    h("header", null, icon(proposal ? "update" : "program"), h("h3", null, title), h("time", { title: fullTime(item.created_at) }, ago(item.created_at))),
    showTask && source(item),
    again,
    !proposal && h("p", { class: "ask-risk" }, icon("shield"), h("span", null, change.risk ? reveal(change.risk, { strict: true }) : t("ask.trial.risk"))),
    groups(change),
    (diff.found > 0 || again?.found > 0) && h("p", { class: "ask-warning" }, icon("alert"), h("span", null, t("hidden.warning"))),
    proposal && [h("div", null, h("h4", null, t("ask.self.why")), h("p", { class: "ask-summary", dir: "auto" }, reveal(proposal.reason, { strict: true }))),
      testBox(proposal.tests, change.problems.join("\n")), proposal.result_note && h("p", { class: "ask-note" }, reveal(proposal.result_note, { strict: true }))],
    diff, raw,
    proposal && [note("shield", t("ask.self.limit")), note("update", t("ask.self.after")),
      note("alert", proposal.replaces && t("ask.self.replaces", { id: proposal.replaces }))],
    unread, decisionButtons({ ...item, offers: [] }, false, send, proposal ? { approve: t("ask.self.approve"), done: t("ask.self.approved") }
      : { approve: t("ask.trial.approve"), done: t("ask.approved") }));
}

const TEST_LOOKS = { good: ["good", "check"], attention: ["attention", "question"], bad: ["bad", "alert"] };

/** The result of a test run. Buddy itself decides how good it is, and only "good" is ever green. ``told``: what stands above it already. */
export function testBox(tests, told = "") {
  const [look, name] = TEST_LOOKS[testState(tests)];
  const words = h("span", { class: `test-line ${look}` }, icon(name), testLine(tests));
  const parts = [tests?.text ? h("details", { class: "raw" }, h("summary", null, words, h("span", { class: "muted" }, ` ${t("tests.output")}`)), codeText(tests.text)) : words];
  const list = (names) => h("ul", { class: "programs" }, names.map((one) => h("li", null, h("code", { class: "wrap" }, reveal(one, { strict: true })))));
  const worse = (tests?.worse || []).filter((one) => !told.split(/[\n;] ?/).some((row) => row === one || row.endsWith(`: ${one}`)));
  if (worse.length) parts.push(h("div", null, h("p", null, t("tests.worse")), list(worse)));
  if (tests?.old_passed != null) {
    // The tests of the running version say more about the change than tests that it brought along.
    const cut = tests.old_complete === false;
    const bad = tests.old_failed || cut;
    parts.push(h("div", null, h("span", { class: `test-line ${bad ? "bad" : look === "good" ? "good" : "attention"}` }, icon(bad ? "alert" : "check"),
      t("tests.old", { passed: tests.old_passed, failed: tests.old_failed || 0 }), cut && `, ${t("tests.cut")}`),
    tests.old_failures?.length > 0 && list(tests.old_failures)));
  }
  return parts.length === 1 ? parts[0] : h("div", { class: "tests" }, parts);
}

function detail(item, card, shown, foundAbove = 0) {
  const code = codeText(shown);
  const label = t(item.risk === "execute" ? "ask.detail.command" : code.querySelector(".row") ? "ask.detail.change" : "ask.detail.other");
  const lines = shown.replace(/\n$/, "").split("\n").length;
  const more = h("span", { class: "ask-scroll", hidden: true }, t("ask.scroll"), icon("down"));
  const measure = () => { more.hidden = code.scrollHeight - code.scrollTop - code.clientHeight < 8; };
  code.addEventListener("scroll", measure, { passive: true });
  new ResizeObserver(measure).observe(code);
  const full = () => dialog(label, () => h("div", { class: "dialog-body" }, codeText(item.detail)), { wide: true });
  const found = code.found + foundAbove;
  if (found) card.classList.add("suspicious");
  return h("div", { class: "ask-detail" },
    found > 0 && h("p", { class: "ask-warning" }, icon("alert"), h("span", null, t("hidden.warning"))),
    h("div", { class: "code-top" }, h("span", null, label, h("span", { class: "muted" }, `, ${t("ask.detail.lines", { n: lines })}`)), more,
      iconButton("copy", t("copy"), () => copyText(item.detail)), iconButton("expand", t("ask.expand"), full)),
    code);
}

function decisionButtons(item, recovery, send, words = {}) {
  const reason = h("textarea", { rows: 2, "aria-label": t("ask.reason"), placeholder: t("ask.reason"), maxlength: 4000,
    "data-focus": "reason", value: keptWords(`ask:${item.id}`) });
  reason.addEventListener("input", () => keep(`ask:${item.id}`, reason.value));
  const deny = (event) => send(event, { decision: "deny", answer: reason.value.trim() }, t("ask.denied"));
  const reasonBox = h("div", { class: "ask-reason", hidden: !keptWords(`ask:${item.id}`) }, reason);
  const openReason = button(t("ask.deny.reason"), { kind: "quiet", onclick: () => {
    reasonBox.hidden = !reasonBox.hidden;
    if (!reasonBox.hidden) reason.focus();
  } });
  const offers = item.offers.length > 0 && h("div", { class: "ask-offers" },
    h("h4", null, t("ask.offers")), h("p", null, t("ask.offers.text")),
    item.offers.map((label, index) => h("button", { type: "button", class: "offer", onclick: (event) =>
      send(event, { decision: "approve", offer: index }, t("ask.ruled")) }, icon("rule"), h("span", null, reveal(label, { strict: true })))));
  return h("div", null, reasonBox,
    h("div", { class: "actions" },
      button(words.approve || t(recovery ? "ask.approve.again" : "ask.approve"), { kind: "primary", icon: "check",
        onclick: (event) => send(event, { decision: "approve" }, words.done || t("ask.approved")) }),
      button(t(recovery ? "ask.deny.again" : "ask.deny"), { icon: "close", onclick: deny }), openReason),
    offers);
}

function answerForm(item, send) {
  const box = h("textarea", { rows: 3, "aria-label": t("ask.answer"), placeholder: t("ask.answer"), "data-focus": "answer",
    value: keptWords(`ask:${item.id}`) });
  const go = button(t("ask.answer.send"), { kind: "primary", icon: "send", onclick: (event) => {
    if (!box.value.trim()) return box.focus();
    return send(event, { decision: "answer", answer: box.value }, t("ask.answered"));
  } });
  box.addEventListener("input", () => keep(`ask:${item.id}`, box.value));
  box.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      go.click();
    }
  });
  const choices = item.choices.length > 0 && h("div", { class: "choices" }, item.choices.map((choice) => h("button", { type: "button", class: "choice", dir: "auto",
    onclick: (event) => send(event, { decision: "answer", answer: choice }, t("ask.answered")) }, reveal(choice, { strict: true }))));
  return h("div", null, choices, box, h("div", { class: "actions" }, go,
    button(t("ask.skip"), { kind: "quiet", onclick: (event) => send(event, { decision: "deny" }, t("ask.answered")) })));
}
