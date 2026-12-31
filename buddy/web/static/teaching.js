// Teaching by showing: the user does a job in Buddy's browser window, reads what was written down, and only then hands it to the model.

import { h, put, icon, button, reveal, codeText, spinner, empty, act, toast, dialog, confirmBox } from "./dom.js";
import { t } from "./strings.js";
import { get, post, randomName } from "./net.js";
import { field, text, toggle } from "./forms.js";
import { windowDialog } from "./hand.js";
import { app } from "./app.js";

/** No skill can have this name, so the address is free. */
export const STEPS = "_steps";

/** What the user decided about the one recording. It outlives a look at another screen, like the recording itself. */
let choice = null;

const mine = (steps, recording) => {
  if (choice?.recording !== recording) choice = { recording, drop: new Set(), use: new Set(), names: new Map(), note: "", key: randomName() };
  const known = new Set(steps.map((step) => step.id));
  for (const id of [...choice.drop]) if (!known.has(id)) choice.drop.delete(id);
  return choice;
};

export function teachDialog() {
  let signIn = false;
  dialog(t("teach.title"), (close, leave) => {
    const address = text("", () => {}, { inputmode: "url", placeholder: "example.com", required: true, autofocus: true, class: "mono", maxlength: 2000 });
    const problem = h("p", { class: "problem", role: "alert" });
    const go = button(t("teach.start"), { kind: "primary", type: "submit" });
    return h("form", { class: "dialog-body", onsubmit: (event) => {
      event.preventDefault();
      act(go, async () => {
        const { window: now } = await post("teaching", { address: address.value.trim(), use_sign_in: signIn }, 90);
        close();
        windowDialog(now);
      }, (error) => put(problem, error.message));
    } }, h("p", null, t("teach.lead")), h("ul", { class: "plain-list" }, ["teach.lead.sees", "teach.lead.private", "teach.lead.read"].map((key) => h("li", null, t(key)))),
    field(t("signins.address"), address), toggle(t("teach.signin"), false, (on) => { signIn = on; }, t("teach.signin.hint")), problem,
    h("div", { class: "actions end" }, button(t("cancel"), { onclick: leave }), go));
  });
}

/** The recorded steps, to read, to leave out and to put in other words. Nothing has gone anywhere yet. */
export function stepsView() {
  const node = h("div", { class: "skill" }, spinner());
  const back = () => h("a", { class: "icon-button phone-back", href: "#/skills", "aria-label": t("back") }, icon("back"));
  const head = (title) => h("div", { class: "skill-head" }, back(), h("h1", null, title));

  async function load() {
    try {
      const { steps, recording } = await get("teaching");
      if (steps.length) list(steps, mine(steps, recording));
      else put(node, head(t("teach.steps")), empty("globe", t("teach.none"), t("teach.none.text"), button(t("teach.title"), { onclick: teachDialog })));
    } catch (error) {
      put(node, head(t("teach.steps")), empty("alert", error.message, "", button(t("again"), { onclick: load })));
    }
  }

  /** Another window has made a newer recording. It is shown from the beginning, and nothing in it is allowed yet. */
  const newer = (error) => {
    toast(error.message, "bad");
    if (error.code !== "other_recording") return;
    choice = null;
    load();
  };

  function list(steps, decided) {
    const rows = h("ol", { class: "steps-shown" });
    const next = button(t("teach.next"), { kind: "primary", onclick: () => act(next, async () => last(steps, decided, (await post("teaching/text", sent(decided))).text), newer) });

    function draw(focus) {
      next.disabled = steps.every((step) => decided.drop.has(step.id));
      put(rows, steps.map((step) => row(step)));
      if (focus) rows.querySelector(`[data-focus="${focus}"]`)?.focus();
    }

    function row(step) {
      const { id } = step;
      const out = decided.drop.has(id);
      const own = Boolean(step.placeholder); // typed by the user, so it stays here unless he says otherwise
      const use = decided.use.has(id);
      const name = decided.names.get(id);
      const words = step.typed === null ? reveal(use && step.original ? step.original : step.text) : !own ? [reveal(step.before), "\u201c", reveal(step.typed), "\u201d", reveal(step.after)]
        : [reveal(step.before), h("mark", { class: use ? "goes" : "stays" }, reveal(step.typed)), reveal(step.after)];
      const press = (label, key, work) => button(label, { small: true, "aria-label": `${label}: ${step.text}`, "data-focus": `${key}-${id}`, onclick: () => {
        work();
        draw(`${key}-${id}`);
      } });
      return h("li", { class: out ? "out" : step.kind === "private" ? "private" : "" }, h("div", { class: "step-line" }, h("div", null, h("p", { dir: "auto" }, words),
        !own && step.original && !out && !use && h("p", { class: "small muted" }, t("teach.covered"), " ", reveal(step.original)),
        own && !out && h("p", { class: "small muted" }, use ? t("teach.goes") : [t("teach.stays"), " ", h("code", null, reveal(name ? `<${name}>` : step.placeholder, { strict: true }))])),
        h("div", { class: "file-actions" }, (own || step.original) && !out && press(t(own ? (use ? "teach.use.not" : "teach.use") : use ? "teach.line.not" : "teach.line"), "use", () => {
          if (use) decided.use.delete(id);
          else {
            decided.use.add(id);
            decided.names.delete(id);
          }
        }), own && !out && !use && button(t(name ? "teach.name.again" : "teach.name"), { small: true, "data-focus": `name-${id}`, onclick: () => rename(step) }),
        press(t(out ? "teach.put.back" : "teach.leave.out"), "drop", () => {
          if (out) decided.drop.delete(id);
          else decided.drop.add(id);
        }))));
    }

    /** A name says what stands there each time, such as "customer name". Without one it is only a number. */
    function rename(step) {
      dialog(t("teach.name.title"), (close) => {
        const words = text(decided.names.get(step.id) || "", () => {}, { maxlength: 60, autofocus: true, placeholder: t("teach.name.example") });
        return h("form", { class: "dialog-body", onsubmit: (event) => {
          event.preventDefault();
          const name = words.value.replace(/[<>]/g, "").trim();
          if (name) decided.names.set(step.id, name);
          else decided.names.delete(step.id);
          close();
          draw(`name-${step.id}`);
        } }, field(t("teach.name.label"), words, t("teach.name.hint")), h("div", { class: "actions end" }, button(t("cancel"), { onclick: close }), button(t("save"), { kind: "primary", type: "submit" })));
      });
    }

    draw();
    put(node, head(t("teach.steps")), h("p", null, t("teach.steps.lead")), rows, h("div", { class: "actions end sticky" }, button(t("teach.forget"), { icon: "trash", onclick: forget }), next));
  }

  /** The very text that the server will take, so nothing goes along that was not read. */
  function last(steps, decided, words) {
    const note = h("textarea", { rows: 3, dir: "auto", maxlength: 4000, value: decided.note, placeholder: t("teach.note.example"), oninput: () => { decided.note = note.value; } });
    const go = button(t("teach.write"), { kind: "primary", onclick: () => act(go, async () => {
      const { id } = await post("teaching/write", { ...sent(decided), seen: words, note: note.value.trim(), key: decided.key });
      choice = null;
      app.refresh();
      app.go(`tasks/${id}`);
    }, newer) });
    put(node, head(t("teach.last")), h("p", null, t("teach.last.lead")), codeText(words), field(t("teach.note"), note), h("div", { class: "actions end sticky" }, button(t("back"), { icon: "back", onclick: () => list(steps, decided) }), go));
    node.scrollIntoView?.({ block: "start" });
  }

const left = (decided, ids) => [...ids].filter((id) => !decided.drop.has(id));
  const sent = (decided) => ({ recording: decided.recording, drop: [...decided.drop], use: left(decided, decided.use), names: Object.fromEntries(left(decided, decided.names.keys()).map((id) => [id, decided.names.get(id)])) });

  async function forget() {
    if (!(await confirmBox(t("teach.forget.title"), t("teach.forget.text"), t("delete")))) return;
    await act(null, async () => {
      await post("teaching/forget", { recording: choice?.recording });
      choice = null;
      toast(t("teach.forgotten"));
      app.go("skills");
    }, newer);
  }

  load();
  return { node, again: load };
}
