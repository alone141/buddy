// What Buddy learned: suggestions from finished work. The user reads the exact text, and only Save keeps it.

import { h, put, icon, button, line, reveal, codeText, sync, spinner, empty, act, toast, confirmBox, ago, fullTime } from "./dom.js";
import { t } from "./strings.js";
import { get, post } from "./net.js";
import { field, saveForm, text, toggle } from "./forms.js";
import { diffView } from "./diff.js";
import { buddyFace } from "./buddies.js";
import { watch, counts } from "./guard.js";
import { app } from "./app.js";

const ICONS = { skill: "skill", fix: "edit", note: "note" };

/** The way to the list. It shows itself only while something is there. ``look`` keeps it up to date. */
export function learnedLink() {
  const node = h("a", { class: "note-bar learned-link", href: "#/learned" });
  node.look = () => {
    const n = app.state?.suggestions || 0;
    node.hidden = !n;
    if (node.count !== n) put(node, icon("skill"), h("span", null, t("learned.link", { n })), icon("right"));
    node.count = n;
  };
  node.look();
  return node;
}

/** The quiet line on a task. */
export const learnedLine = (n) => h("p", { class: "quiet-line" }, icon("skill"), h("a", { href: "#/learned", "data-focus": "learned" }, t("learned.task", { n })));

export function learnedScreen() {
  const list = h("div", { class: "cards" }, spinner());
  const title = h("h1", { tabindex: "-1" }, t("learned.title"));
  const node = h("div", { class: "page narrow learned" }, h("header", { class: "page-head" }, h("div", null, h("a", { class: "crumb", href: "#/skills" }, t("skills.title")), title, h("p", null, t("learned.lead")))), list);
  const open = new Map(); // the cards by id; one that is being edited is left alone
  let shown = null;
  let seen = -1;

  async function load() {
    seen = app.state?.suggestions ?? -1;
    try {
      shown = await get("suggestions");
      draw();
    } catch (error) {
      if (!shown) put(list, empty("alert", error.message, "", button(t("again"), { onclick: load })));
    }
  }

  function draw() {
    const items = shown.suggestions;
    for (const id of open.keys()) if (!items.some((item) => item.id === id)) open.delete(id);
    sync(list, items.length ? items.map((item) => ({ key: item.id, sig: open.get(item.id)?.dirty() ? open.get(item.id).sig : JSON.stringify(item), make: () => {
      const card = suggestionCard(item, done);
      open.set(item.id, card);
      return card.node;
    } })) : [{ key: "none", sig: String(shown.on), make: () => empty("check", t("learned.none"), t(shown.on ? "learned.none.text" : "learned.off"), h("a", { class: "button", href: "#/settings/learning" }, t("learned.settings"))) }]);
  }

  /** After a decision the card is gone. The focus goes to the heading, so that no key decides about the next one. */
  async function done(words) {
    if (words) toast(words);
    await load();
    app.refresh();
    title.focus();
  }

  load();
  return { node, tick: () => shown && draw(), update: () => app.state.suggestions !== seen && load(), event: (event) => ["suggestion", "skill"].includes(event.kind) && load(), async mayLeave() {
    return ![...open.values()].some((card) => card.dirty()) || confirmBox(t("notes.discard.title"), t("learned.discard"), t("notes.discard"));
  } };
}

/** One suggestion. ``form`` is exactly what Save keeps, and it goes back with it, so that nothing else can be saved. */
function suggestionCard(first, done) {
  const node = h("section", { class: "ask suggestion", "aria-label": t(`learned.kind.${first.kind}`) });
  const card = { node, sig: JSON.stringify(first), dirty: () => editing };
  let editing = false;
  let item = first;

  const problem = h("p", { class: "problem", role: "alert" });
  const failed = (error) => {
    if (error.code === "suggestion_gone") done(error.message);
    else put(problem, error.message);
  };

  /** ``form``: with the user's changes on top. When something else is stored by now, that is shown, and nothing was saved. */
  async function save(form) {
    const made = await saveForm(`suggestions/${item.id}/save`, form, item.form, () => {});
    if (made) {
      editing = false;
      done(t(made.note ? "learned.saved.note" : "learned.saved.skill"));
      return;
    }
    const now = (await get("suggestions")).suggestions.find((one) => one.id === item.id);
    if (!now) {
      editing = false;
      done(t("learned.gone"));
      return;
    }
    item = now;
    if (editing) edit(form);
    else draw();
    put(problem, t("learned.changed"));
  }

  const decide = (work) => (event) => {
    if (!counts(event)) return; // meant for something that was here a moment ago
    put(problem);
    act(event.currentTarget, work, failed);
  };
  const no = () => button(t("learned.no"), { "data-focus": `no-${item.id}`, onclick: decide(async () => {
    await post(`suggestions/${item.id}/no`);
    editing = false;
    done(t("learned.refused"));
  }) });

  const head = () => [h("header", null, icon(ICONS[item.kind]), h("h3", null, t(`learned.kind.${item.kind}`)), h("time", { title: fullTime(item.at) }, ago(item.at))),
    h("a", { class: "ask-task", href: `#/tasks/${item.task.id}` }, t("ask.task"), ": ", line(item.task.title), icon("right"))];
  const why = () => [h("p", { dir: "auto" }, reveal(item.reason, { strict: true })), item.evidence
    ? h("div", { class: "learned-from" }, h("strong", null, t("learned.from.you")), h("blockquote", { dir: "auto" }, reveal(item.evidence, { strict: true })))
    : h("p", { class: "ask-note" }, icon("alert"), h("span", null, t("learned.from.buddy")))];
  const reader = () => item.kind === "note" && h("p", { class: "small muted" }, item.buddy ? [buddyFace(item.buddy, "small"), " ", t("learned.for.buddy", { name: item.buddy.name })] : t("learned.for.all"));

  function content() {
    const { form, change } = item;
    if (item.kind === "fix") return [h("p", null, t("learned.in"), " ", h("code", null, reveal(`${form.skill}/${form.file}`, { strict: true }))), change
      ? diffView(change.text.replace(/^--- .*\n\+\+\+ .*$/m, () => `--- ${form.file}\n+++ ${form.file}`)) : [codeText(form.old), codeText(form.new)]];
    return [h("p", null, h("strong", { dir: "auto" }, reveal(form.name || form.title, { strict: true }))), codeText(form.text)];
  }

  function draw() {
    editing = false;
    const stuck = item.problem && h("p", { class: "ask-warning" }, icon("alert"), h("span", null, reveal(item.problem)));
    put(node, head(), why(), content(), reader(), stuck, problem, h("div", { class: "actions" },
      button(t("save"), { kind: "primary", disabled: Boolean(item.problem), "data-focus": `save-${item.id}`, onclick: decide(() => save(item.form)) }),
      button(t("edit"), { icon: "edit", disabled: item.kind === "fix" && Boolean(item.problem), "data-focus": `edit-${item.id}`, onclick: () => edit(item.form).focus() }), no()));
  }

  /** What the user may change: the text, and the name of something new. */
  function edit(typed) {
    editing = true;
    const { kind } = item;
    const name = kind === "skill" ? text(typed.name, () => {}, { required: true, maxlength: 64, pattern: "[a-z0-9][a-z0-9\\-]*", title: t("skills.name.rule"), class: "mono" })
      : kind === "note" && text(typed.title, () => {}, { required: true, maxlength: 300, spellcheck: "true" });
    const part = kind === "fix" ? "new" : "text";
    const box = h("textarea", { rows: 10, dir: "auto", value: typed[part], maxlength: 200000, class: kind === "note" ? "" : "mono" });
    const before = box.value; // a text field changes line ends, and that is no change of the user
    const go = button(t("save"), { kind: "primary", type: "submit" });
    put(node, head(), why(), kind === "fix" && [h("p", null, t("learned.in"), " ", h("code", null, reveal(`${item.form.skill}/${item.form.file}`, { strict: true }))), h("p", { class: "label" }, t("learned.old")), codeText(item.form.old)],
      h("form", { onsubmit: (event) => {
        event.preventDefault();
        put(problem);
        act(go, () => save({ ...item.form, ...(name ? { [kind === "note" ? "title" : "name"]: name.value.trim() } : {}), [part]: box.value === before ? typed[part] : box.value }), failed);
      } }, name && field(t(kind === "note" ? "notes.name" : "skills.name"), name, kind === "skill" && t("skills.name.hint")), field(t(kind === "fix" ? "learned.new" : kind === "note" ? "notes.body" : "learned.text"), box), reader(), problem,
      h("div", { class: "actions" }, go, button(t("cancel"), { onclick: () => {
        put(problem);
        draw();
        node.querySelector(`[data-focus="edit-${item.id}"]`)?.focus();
      } }), no())));
    return box;
  }

  draw();
  watch(node);
  return card;
}

/** The switch in Settings. It counts at once, in every window. */
export function learningToggle() {
  const node = toggle(t("learned.switch"), Boolean(app.state?.learning), async (on) => {
    input.disabled = true;
    await act(null, () => post("settings/learning", { on }));
    input.disabled = false;
    await app.refresh();
    look();
  }, t("learned.switch.hint"));
  const input = node.querySelector("input");
  const look = () => { if (!input.disabled) input.checked = Boolean(app.state?.learning); };
  return { node, look };
}
