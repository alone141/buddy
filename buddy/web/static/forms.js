// Form parts shared by Settings, first-time setup and the schedule editor.

import { h, put, icon, button, iconButton, reveal, dialog, act, spinner, toast } from "./dom.js";
import { t } from "./strings.js";
import { get, post } from "./net.js";

let counter = 0;
export const newId = (name) => `${name}-${++counter}`;

/** A label, a control and an optional hint, tied together for screen readers. */
export function field(label, control, hint) {
  const id = control.id || newId("f");
  control.id = id;
  const note = hint && h("p", { class: "hint", id: `${id}-hint` }, hint);
  if (note) control.setAttribute("aria-describedby", note.id);
  return h("div", { class: "field" }, h("label", { for: id }, label), control, note);
}

export function toggle(label, checked, onchange, hint) {
  const input = h("input", { type: "checkbox", role: "switch", checked, onchange: () => onchange(input.checked) });
  return h("label", { class: "toggle" }, input, h("span", { class: "track", "aria-hidden": "true" }), h("span", null, label, hint && h("small", null, hint)));
}

export function select(options, value, onchange) {
  const node = h("select", { onchange: () => onchange(node.value) },
    options.map(([key, label]) => h("option", { value: key, selected: key === value }, label)));
  return node;
}

export const text = (value, onchange, props = {}) => {
  const node = h("input", { type: "text", value: value ?? "", spellcheck: "false", autocomplete: "off", ...props, oninput: () => onchange(node.value) });
  return node;
};

/** A list of folders with a picker. onchange gets the new list. */
export function folderList(folders, onchange, { first = false } = {}) {
  const node = h("div", { class: "folders" });
  const change = (next) => {
    folders = next;
    onchange(next);
    draw();
  };
  function draw() {
    put(node, h("ul", null, folders.length ? folders.map((path, index) => h("li", null, icon("folder"),
      h("span", null, h("code", null, reveal(path, { strict: true })), first && index === 0 && folders.length > 1 && h("small", null, t("set.folder.first")),
        /^[A-Za-z]:\\?$/.test(path) && h("small", { class: "warn" }, t("set.folder.drive"))),
      iconButton("close", `${t("folder.remove")} ${path}`, () => change(folders.filter((_, other) => other !== index)))))
      : h("li", { class: "muted" }, t("set.folder.none"))),
    button(t("set.folder.add"), { icon: "plus", small: true, onclick: () => pickFolder((path) => {
      if (!folders.some((other) => other.toLowerCase() === path.toLowerCase())) change([...folders, path]);
    }) }));
  }
  draw();
  return node;
}

export function pickFolder(done) {
  dialog(t("folder.title"), (close) => {
    let here = "";
    let parent = null;
    const path = text("", () => {}, { "aria-label": t("folder.path"), placeholder: "C:\\Work", autofocus: true });
    const list = h("div", { class: "folder-list" });
    const problem = h("p", { class: "problem", role: "alert" });
    const up = iconButton("back", t("folder.up"), () => open(parent));
    const use = button(t("folder.use"), { kind: "primary", onclick: async () => {
      if (path.value.trim() && path.value.trim() !== here && !(await open(path.value))) return;
      if (here) {
        done(here);
        close();
      }
    } });
    async function open(target) {
      put(problem);
      try {
        const data = await get(`folders?path=${encodeURIComponent(target)}`);
        here = data.path;
        parent = data.parent;
        path.value = here;
        up.disabled = parent === null;
        use.disabled = !here;
        put(list, data.folders.length ? data.folders.map((item) => h("button", { type: "button", onclick: () => open(item.path) }, icon("folder"), h("span", null, reveal(item.name))))
          : h("p", { class: "muted" }, t("folder.none")));
        list.scrollTop = 0;
        return true;
      } catch (error) {
        put(problem, error.message);
        return false;
      }
    }
    path.addEventListener("input", () => { use.disabled = !path.value.trim(); });
    put(list, spinner());
    open("");
    return h("form", { class: "dialog-body", onsubmit: (event) => { event.preventDefault(); open(path.value); } },
      h("div", { class: "path-row" }, up, path, button(t("folder.go"), { type: "submit" })), problem, list,
      h("div", { class: "actions end" }, button(t("cancel"), { onclick: close }), use));
  });
}

/** Save settings. When the server says that a change weakens safety, the user first sees why and confirms it. */
export async function saveSettings(values, seen) {
  try {
    return await post("settings", { values, seen });
  } catch (error) {
    if (error.code !== "confirm_needed") throw error;
    return confirmReasons({ title: t("set.confirm.title"), text: t("set.confirm.text"), reasons: error.extra.reasons, action: t("set.confirm.action") },
      () => post("settings", { values, seen, confirmed: true }));
  }
}

/** Show what a change makes possible, and do it only after a click. Resolves to the result, or null. */
export function confirmReasons({ title, text: words, reasons, action, after }, work) {
  return new Promise((resolve) => {
    const node = dialog(title, (close) => {
      const problem = h("p", { class: "problem", role: "alert" });
      const go = button(action, { kind: "primary", onclick: () => act(go, async () => {
        resolve(await work());
        close();
      }, (error) => put(problem, error.message)) });
      return h("div", { class: "dialog-body" }, h("p", null, words), h("ul", { class: "reasons" }, reasons.map((name) => h("li", null, t(`weaker.${name}`)))),
        after && h("p", null, after), problem, h("div", { class: "actions end" }, button(t("cancel"), { autofocus: true, onclick: close }), go));
    });
    node.addEventListener("close", () => resolve(null)); // no effect once it is saved
  });
}

/** One setting for all tasks: commands run without a question. Resolves to whether it changed. */
export async function setAllCommands(on) {
  if (!on) {
    await post("settings/all-commands", { on: false });
    return true;
  }
  try {
    await post("settings/all-commands", { on: true }); // Buddy refuses this and gives the reasons
    return true;
  } catch (error) {
    if (error.code !== "confirm_needed") throw error;
    const done = await confirmReasons({ title: t("commands.title"), text: t("commands.text"), reasons: error.extra.reasons, after: t("commands.others"), action: t("commands.allow") },
      () => post("settings/all-commands", { on: true, confirmed: true }));
    return Boolean(done);
  }
}

/** The connection check. use(change) applies a suggested setting. */
export function checkPanel({ use, before, auto = false } = {}) {
  const list = h("ul", { class: "checks" });
  const problem = h("p", { class: "problem", role: "alert" });
  const go = button(t("check.run"), { icon: "refresh", onclick: start });
  const node = h("div", { class: "check" }, list, problem, h("div", { class: "actions" }, go));
  const LOOKS = { ok: ["check", "good"], failed: ["close", "bad"], unknown: ["question", "quiet"] };
  let timer = 0;
  let running = false;

  async function start() {
    if (running) {
      await act(go, () => post("settings/check/stop"));
      return;
    }
    if (before && !before()) return;
    put(problem);
    await act(go, async () => {
      show(await post("settings/check"));
    }, (error) => put(problem, error.message));
  }

  function show(state) {
    running = state.state === "running";
    put(list, state.items.map((item) => h("li", null, h("span", { class: `mark ${LOOKS[item.status]?.[1]}` }, icon(LOOKS[item.status]?.[0] || "question")),
      h("div", null, h("strong", null, item.name), h("span", { class: "sr" }, ` ${t(`check.${item.status}`)}`), h("p", { dir: "auto" }, reveal(item.detail)),
        item.change && use && button(t("check.use"), { small: true, onclick: () => use(item.change) })))),
    running && h("li", { class: "muted" }, h("i", { class: "dots" }), t("check.running")));
    put(problem, state.state === "failed" ? `${t("check.broken")} ${state.error || ""}` : state.state === "stopped" ? t("check.stopped") : "");
    put(go, icon(running ? "stop" : "refresh"), h("span", null, t(running ? "check.stop" : state.items.length ? "check.again" : "check.run")));
    clearTimeout(timer);
    if (running) timer = setTimeout(poll, 700);
    node.dispatchEvent(new CustomEvent("check", { detail: state }));
  }

  async function poll() {
    if (!node.isConnected) return;
    try {
      show(await get("settings/check"));
    } catch {
      timer = setTimeout(poll, 2000);
    }
  }

  if (auto) start();
  else get("settings/check").then((state) => state.state !== "idle" && show(state)).catch(() => {});
  return node;
}

// --- Forms that two windows may have open ------------------------------------------------------

const same = (one, other) => JSON.stringify(one) === JSON.stringify(other);

/** Only what the user changed goes to Buddy, together with the state that the form was opened on. */
const changedOnly = (form, base) => ({ ...Object.fromEntries(Object.entries(form).filter(([name, value]) => !same(value, base[name]))), seen: base });

/**
 * Another window has saved something else meanwhile. What the user did not touch takes the newer value. In a list, only what
 * the user added or took out is done again, so that a right which was taken away elsewhere does not come back.
 */
export const onto = (now, form, base) => Object.fromEntries(Object.entries(now).map(([name, value]) => [name, same(form[name], base[name]) ? value
  : Array.isArray(value) ? [...value.filter((item) => form[name].includes(item) || !base[name].includes(item)), ...form[name].filter((item) => !base[name].includes(item) && !value.includes(item))] : form[name]]));

/**
 * The one way in which a form changes something that is stored. ``base`` is the state it was opened on. When another window was
 * faster, nothing is saved: ``renew`` gets what is stored now, and that with the user's own changes on top, to show it again.
 * Gives the reply, or null when it was not saved.
 */
export async function saveForm(path, form, base, renew) {
  try {
    return await post(path, changedOnly(form, base));
  } catch (error) {
    if (error.code !== "changed_elsewhere") throw error;
    const { now } = error.extra;
    renew(now, onto(now, form, base));
    return null;
  }
}

/** Delete (or keep) what the page showed. If it is something else by now, it stays as it is, and ``renew`` gets it. Says whether it was done. */
export async function deleteSeen(path, base, renew, words = "form.newer.delete") {
  try {
    await post(path, { seen: base });
    return true;
  } catch (error) {
    if (error.code !== "changed_elsewhere") throw error;
    toast(t(words), "bad");
    renew(error.extra.now);
    return false;
  }
}
