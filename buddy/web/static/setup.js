// First-time setup: model, access, connection check, done. The link that opened the page has signed in already.

import { h, put, face, button, act } from "./dom.js";
import { t } from "./strings.js";
import { get, post } from "./net.js";
import { field, text, toggle, folderList, saveSettings, checkPanel } from "./forms.js";
import { effortField, keyNote, trayPart } from "./settings.js";
import { app } from "./app.js";

export function setupScreen({ done }) {
  const card = h("div", { class: "gate-card setup" });
  const node = h("div", { class: "gate" }, card);
  const form = { base_url: "", model: "", reasoning_effort: "high", key: "", allowed: [], allowed_hosts: [], shortcut: true };
  let step = 0;
  let keySaved = false;

  function draw(title, words, ...rest) {
    put(card, h("div", { class: "setup-top" }, face(), h("div", { class: "progress", role: "img", "aria-label": t("setup.step", { n: step + 1, total: steps.length }) },
      steps.map((_, index) => h("i", { class: index < step ? "past" : index === step ? "now" : "" })))),
    h("h1", { tabindex: "-1" }, title), h("p", { class: "lead" }, words), rest);
    // The first step is drawn before the card is on the page, where nothing can take the focus yet.
    requestAnimationFrame(() => (card.querySelector("input:not([type=checkbox])") || card.querySelector("h1"))?.focus());
  }

  const go = (next) => {
    step = next;
    steps[step]();
  };

  /** A step with a form. work() may throw an error with words for the user. */
  function stepForm(label, work, parts, back = true) {
    const problem = h("p", { class: "problem", role: "alert" });
    const next = button(label, { kind: "primary", type: "submit" });
    return h("form", { onsubmit: (event) => {
      event.preventDefault();
      act(next, work, (error) => put(problem, error.message));
    } }, parts, problem, h("div", { class: "actions end" }, back && button(t("back"), { onclick: () => go(step - 1) }), next));
  }

  async function begin() {
    const { values, key } = await get("settings");
    for (const name of ["base_url", "model", "reasoning_effort"]) form[name] = values.api[name] || form[name];
    form.allowed = values.files.allowed;
    form.allowed_hosts = values.browser.allowed_hosts;
    keySaved = Boolean(key) && key !== "unreadable";
    go(0);
  }

  function model() {
    const keyInput = h("input", { type: "password", autocomplete: "off", spellcheck: "false", placeholder: keySaved ? t("set.key.saved") : "", oninput: () => { form.key = keyInput.value; } });
    draw(t("setup.hello"), t("setup.hello.text"), h("h2", null, t("setup.model")), h("p", { class: "hint" }, t("setup.model.text")), stepForm(t("setup.next"), async () => {
      if (form.key.trim()) {
        await post("settings/key", { key: form.key });
        form.key = "";
        keySaved = true;
      }
      await saveSettings({ api: { base_url: form.base_url, model: form.model, reasoning_effort: form.reasoning_effort } });
      go(1);
    }, [
      field(t("set.url"), text(form.base_url, (value) => { form.base_url = value; }, { type: "url", required: true, class: "mono" }), t("set.url.hint")),
      field(t("set.model.name"), text(form.model, (value) => { form.model = value; }, { required: true, class: "mono" })),
      field(t("set.key"), keyInput, t("setup.key.hint")), keyNote(keyInput),
      effortField(form.reasoning_effort, (value) => { form.reasoning_effort = value; }),
    ], false));
  }

  function access() {
    const sites = h("textarea", { rows: 3, class: "mono", spellcheck: "false", value: form.allowed_hosts.join("\n"), oninput: () => { form.allowed_hosts = sites.value.split(/[\s,]+/).filter(Boolean); } });
    draw(t("setup.access"), t("setup.access.text"), stepForm(t("setup.next"), async () => {
      if (!form.allowed.length) throw new Error(t("setup.need.folder"));
      await saveSettings({ files: { allowed: form.allowed }, browser: { allowed_hosts: form.allowed_hosts } });
      go(2);
    }, [h("div", { class: "field" }, h("span", { class: "label" }, t("set.allowed")), folderList(form.allowed, (next) => { form.allowed = next; }, { first: true }), h("p", { class: "hint" }, t("set.allowed.hint"))),
      field(t("setup.sites"), sites, t("set.sites.hint"))]));
  }

  function check() {
    const next = button(t("setup.skip"), { onclick: () => go(3) });
    const panel = checkPanel({ use: (change) => act(null, async () => {
      await saveSettings({ [change.group]: { [change.name]: change.value } });
      go(2);
    }), auto: true });
    panel.addEventListener("check", (event) => {
      const { state, items } = event.detail;
      const fine = state === "done" && items[0]?.status === "ok";
      next.classList.toggle("primary", fine);
      next.querySelector("span").textContent = t(fine ? "setup.next" : "setup.skip");
    });
    draw(t("setup.check"), t("setup.check.text"), panel, h("div", { class: "actions end" }, button(t("back"), { onclick: () => go(1) }), next));
  }

  function finish() {
    draw(t("setup.done"), t("setup.done.text"), stepForm(t("setup.finish"), async () => {
      const result = await post("setup/finish", { shortcut: form.shortcut });
      if (!result.can_restart) {
        put(card, face(), h("h1", null, t("setup.done")), h("p", { class: "lead" }, t("setup.manual")));
        return;
      }
      await app.restart();
    }, [toggle(t("setup.shortcut"), form.shortcut, (on) => { form.shortcut = on; }), h("details", null, h("summary", null, t("tray.title")), trayPart())]));
  }

  const steps = [model, access, check, finish];
  begin().catch((error) => draw(t("setup.hello"), error.message, h("div", { class: "actions end" }, button(t("again"), { onclick: done }))));
  return node;
}
