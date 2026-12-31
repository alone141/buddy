// Work that starts when something changes: files in a folder, or a part of a web page. A choice in the schedule editor, and rows in its list.

import { h, put, icon, button, iconButton, line, reveal, act, toast, confirmBox, dayAndTime, ago, shortPaths } from "./dom.js";
import { t } from "./strings.js";
import { get, post } from "./net.js";
import { deleteSeen, field, pickFolder, select, text, toggle } from "./forms.js";
import { buddyFace } from "./buddies.js";

const MINUTES = [15, 30, 60, 240, 1440];
export const RUNS_AN_HOUR = 20;

const host = (url) => { try { return new URL(url).hostname; } catch { return url; } };

export const describeTrigger = ({ kind, spec }) => h("span", { title: kind === "files" ? spec.folder : spec.url }, kind === "files" ? [t(spec.changes ? "trig.files.changes" : "trig.files.new"), " ", h("code", { class: "wrap" }, reveal(shortPaths([spec.folder])[0], { strict: true })), spec.pattern !== "*" && [" (", h("code", null, reveal(spec.pattern, { strict: true })), ")"]]
  : [t("trig.page.text"), " ", spec.part_title ? ["\u201c", line(spec.part_title), "\u201d "] : "", t("trig.page.on"), " ", h("strong", null, reveal(host(spec.url), { strict: true }))]);

/** What turning it on again does with what waited. The count looks through the folder, so only a paused row asks for it. */
function waits(item) {
  const kept = ["often", "loop"].includes(item.why) && item.kind === "files";
  const words = h("span", { class: "small muted" }, t(kept ? "trig.waiting" : item.kind === "files" ? "trig.go.on.files" : "trig.go.on.page"));
  if (kept) get(`triggers/${item.id}/waiting`, 30).then(({ n }) => put(words, t("trig.waiting.n", { n }))).catch(() => {}); // without the number it is still true
  return words;
}

/** One row in the list of schedules. A paused one says why, and "Go on" starts from what is there then. */
export function triggerRow(item, edit, done) {
  const paused = !item.enabled && item.why !== "user";
  const change = (work, words) => act(null, async () => {
    await work();
    if (words) toast(t(words));
  }).then(done);
  const flip = h("input", { type: "checkbox", role: "switch", checked: item.enabled, "aria-label": `${t("sched.on")}: ${item.title}`, "data-focus": "on", onchange: () => change(() => post(`triggers/${item.id}`, { enabled: flip.checked })) });
  const often = item.runs_today === undefined ? t("trig.runs.hour", { n: item.runs_last_hour, most: RUNS_AN_HOUR }) : t("trig.runs", { n: item.runs_today, hour: item.runs_last_hour, most: RUNS_AN_HOUR });
  return h("div", { class: `row-card ${item.enabled || paused ? "" : "dim"}` }, h("label", { class: "toggle bare" }, flip, h("span", { class: "track", "aria-hidden": "true" })),
    h("div", { class: "row-main" }, h("h2", null, line(item.title)), h("p", null, describeTrigger(item)),
      paused && h("p", { class: "warn" }, h("span", null, t(`trig.why.${item.why}`), ["problem", "restless"].includes(item.why) && item.problem && [" ", reveal(item.problem)]), waits(item)),
      !paused && item.problem && h("p", { class: "small muted" }, t(item.why === "away" ? "trig.away" : "trig.problem"), " ", reveal(item.problem)), // it is on, and looks again by itself
      item.enabled && item.group && item.group.state !== "active" && h("p", { class: "small muted" }, t(`trig.group.${item.group.state}`)),
      (item.buddy || item.group) && h("div", { class: "small with-face" }, t("sched.for"), item.buddy ? [buddyFace(item.buddy, "small"), line(item.buddy.name)] : h("a", { href: `#/groups/${item.group.id}` }, line(item.group.title))),
      h("p", { class: "small muted" }, item.last_fired_at ? [t("sched.last"), " ", item.last_task_id ? h("a", { href: `#/tasks/${item.last_task_id}` }, ago(item.last_fired_at)) : ago(item.last_fired_at)] : t("trig.never"), h("span", { class: "sep" }), often,
        item.kind === "page" && item.last_checked_at && [h("span", { class: "sep" }), t("trig.looked", { when: dayAndTime(item.last_checked_at) })])),
    h("div", { class: "row-actions" }, paused && button(t("trig.go.on"), { small: true, kind: "primary", "data-focus": "go", onclick: () => change(() => post(`triggers/${item.id}`, { enabled: true }), "trig.goes.on") }),
      paused && item.why === "loop" && button(t("trig.not.mine"), { small: true, "data-focus": "loops", onclick: () => change(() => post(`triggers/${item.id}`, { enabled: true, ignore_loops: true }), "trig.goes.on") }),
      button(t("sched.run"), { small: true, icon: "play", "data-focus": "run", onclick: (event) => act(event.currentTarget, async () => {
        await post(`triggers/${item.id}/run`, {});
        toast(t(item.kind === "page" ? "trig.looks" : "sched.started"));
        done();
      }) }), iconButton("edit", t("edit"), edit, { "data-focus": "edit" }), iconButton("trash", t("delete"), async () => {
        if (await confirmBox(t("trig.delete.title"), t("sched.delete.text"), t("delete"))) change(() => deleteSeen(`triggers/${item.id}/delete`, item.form, () => {}));
      })));
}

/** The fields under "When something changes". ``read`` gives {kind, spec}, or null while something is missing. */
export function changeFields(item, tell) {
  const old = item?.spec || {};
  const form = { kind: item?.kind || "files", folder: old.folder || "", pattern: old.pattern || "*", subfolders: Boolean(old.subfolders), changes: Boolean(old.changes), url: old.url || "", part: old.part || "", part_title: old.part_title || "", minutes: old.minutes || 60, ignore_loops: true };
  const node = h("div", { class: "conn-fields" });
  const parts = h("div");

  function files() {
    const folder = text(form.folder, (value) => { form.folder = value; }, { class: "mono", required: true, maxlength: 1000, placeholder: "C:\\Work\\Inbox" });
    return [field(t("trig.folder"), folder, t("trig.folder.hint")), h("div", null, button(t("folder.title"), { small: true, icon: "folder", onclick: () => pickFolder((chosen) => {
      form.folder = chosen;
      folder.value = chosen;
    }) })), field(t("trig.pattern"), text(form.pattern, (value) => { form.pattern = value; }, { class: "mono", maxlength: 200 }), t("trig.pattern.hint")),
    toggle(t("trig.subfolders"), form.subfolders, (on) => { form.subfolders = on; }), toggle(t("trig.changes"), form.changes, (on) => { form.changes = on; }, t("trig.changes.hint")),
    item?.ignore_loops && toggle(t("trig.ignore.loops"), true, (on) => { form.ignore_loops = on; }, t("trig.ignore.loops.hint")), h("p", { class: "hint" }, t("trig.files.own"))];
  }

  function page() {
    const address = text(form.url, (value) => {
      form.url = value;
      form.part = ""; // it belonged to another page
      put(parts);
    }, { type: "url", class: "mono", required: true, maxlength: 2000, placeholder: "https://tools.example/news" });
    const look = button(t("trig.look"), { icon: "globe", onclick: () => act(look, async () => {
      tell("");
      const { parts: found } = await post("triggers/parts", { url: form.url.trim() }, 120);
      if (!found.length) throw new Error(t("trig.no.parts"));
      if (!found.some((part) => part.id === form.part)) {
        const first = found.find((part) => part.steady !== false) || found[0];
        Object.assign(form, { part: first.id, part_title: first.title });
      }
      const restless = h("p", { class: "ask-warning", role: "status" }, icon("alert"), h("span", null, t("trig.restless")));
      const warn = () => { restless.hidden = found.find((part) => part.id === form.part)?.steady !== false; };
      warn();
      put(parts, h("fieldset", { class: "parts" }, h("legend", null, t("trig.part")), found.map((part) => h("label", null, h("input", { type: "radio", name: "page-part", checked: part.id === form.part, onchange: () => {
        Object.assign(form, { part: part.id, part_title: part.title });
        warn();
      } }),
        h("span", null, h("strong", null, line(part.title || t(part.kind === "page" ? "trig.whole" : "trig.unnamed"))), h("small", { class: "muted" }, reveal(part.sample || "")))))), restless);
    }, (error) => tell(error.message)) });
    put(parts, form.part && h("p", null, t("trig.part"), ": ", h("strong", null, line(form.part_title || t("trig.whole")))));
    return [field(t("trig.url"), address, t("trig.url.hint")), h("div", null, look), parts, field(t("trig.minutes"), select(MINUTES.concat(MINUTES.includes(form.minutes) ? [] : [form.minutes]).map((n) => [String(n), t("trig.every", { n })]), String(form.minutes), (value) => { form.minutes = Number(value); })),
      h("p", { class: "hint" }, t("trig.page.counters", { most: RUNS_AN_HOUR }))];
  }

  function draw() {
    put(node, !item && h("div", { class: "segments", role: "radiogroup", "aria-label": t("sched.change") }, ["files", "page"].map((kind) => h("label", null, h("input", { type: "radio", name: "trigger-kind", checked: form.kind === kind, onchange: () => {
      form.kind = kind;
      draw();
      node.querySelector("input:checked")?.focus();
    } }), h("span", null, t(`trig.kind.${kind}`))))), form.kind === "files" ? files() : page());
  }
  draw();

  return { node, read: () => {
    if (form.kind === "files") return { kind: "files", spec: { folder: form.folder.trim(), pattern: form.pattern.trim() || "*", subfolders: form.subfolders, changes: form.changes }, ...(item?.ignore_loops && !form.ignore_loops ? { ignore_loops: false } : {}) };
    return form.part ? { kind: "page", spec: { url: form.url.trim(), part: form.part, part_title: form.part_title, minutes: form.minutes } } : null;
  }, missing: () => t("trig.pick.part") };
}

/** What started a task: foreign text, shown as it is and never as a part of the talk. */
export const startedBy = (words) => h("details", { class: "aside event" }, h("summary", null, t("trig.event")), h("p", { class: "hint" }, t("trig.event.hint")), h("div", { class: "claims" }, h("p", { dir: "auto" }, reveal(words))));

