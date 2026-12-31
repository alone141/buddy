// The Buddies that the user has made: their names, their jobs, and what each may use.

import { h, put, icon, iconButton, button, line, reveal, sync, spinner, empty, act, toast, dialog, confirmBox, face } from "./dom.js";
import { keep, keptWords, forget } from "./unsent.js";
import { t } from "./strings.js";
import { get, post, randomName } from "./net.js";
import { field, saveForm, text, toggle } from "./forms.js";

// Not amber, red or teal: in this page they mean "you are needed", "problem" and Buddy itself.
export const COLOURS = ["blue", "sky", "violet", "pink", "green", "olive", "brown", "grey"];
export const TOOL_GROUPS = ["files", "change_files", "commands", "browser", "desktop", "connectors"];

/** A Buddy's face in its colour. The name always stands beside it, so colour is never the only sign. */
export function buddyFace(buddy, className = "") {
  const node = face("idle");
  node.setAttribute("class", `face ${className}`);
  node.dataset.colour = COLOURS.includes(buddy?.colour) ? buddy.colour : "grey";
  return node;
}

/** Some names as words: "Ada", "Ada and Can", "Ada, Can and Elif". */
export const listed = (all) => (all.length < 2 ? all.join("") : `${all.slice(0, -1).join(", ")} ${t("and")} ${all.at(-1)}`);
export const names = (buddies) => listed(buddies.map((buddy) => buddy.name));

export function buddiesScreen() {
  const list = h("div", { class: "rows" });
  const make = button(t("buddies.new"), { kind: "primary", icon: "plus", onclick: () => editor(null, load) });
  const node = h("div", { class: "page" }, h("header", { class: "page-head" },
    h("div", null, h("a", { class: "crumb", href: "#/groups" }, icon("back"), t("nav.groups")), h("h1", null, t("buddies.title")), h("p", null, t("buddies.lead"))), make), list);
  put(list, spinner());
  let items = null;

  async function load() {
    try {
      items = (await get("buddies")).buddies;
      make.hidden = !items.length; // the examples come first
      sync(list, items.length ? items.map((item) => ({ key: item.id, sig: item, make: () => row(item) })) : [{ key: "none", sig: "", make: first }]);
    } catch (error) {
      if (!items) put(list, empty("alert", error.message, "", button(t("again"), { onclick: load })));
    }
  }

  /** Two examples that only fill in the form. */
  const first = () => h("div", { class: "empty" }, h("div", { class: "faces" }, buddyFace({ colour: "blue" }), buddyFace({ colour: "violet" })), h("h2", null, t("buddies.none")), h("p", null, t("buddies.none.text")),
    h("div", { class: "examples" }, [1, 2].map((n) => h("button", { type: "button", class: "example", onclick: () => editor(null, load, {
      name: t(`buddies.example.${n}.name`), job: t(`buddies.example.${n}.job`), colour: COLOURS[n === 1 ? 0 : 2], can: n === 1 ? ["files", "change_files"] : ["files"] }) },
    h("strong", null, t(`buddies.example.${n}.name`)), " ", t(`buddies.example.${n}.job`))), button(t("buddies.new.empty"), { icon: "plus", onclick: () => editor(null, load) })));

  function row(item) {
    return h("div", { class: "row-card" }, buddyFace(item, "large"), h("div", { class: "row-main" }, h("h2", null, line(item.name)),
      h("div", { class: "clamp", dir: "auto" }, item.job ? reveal(item.job) : h("span", { class: "muted" }, t("buddies.no.job"))),
      h("p", { class: "small muted" }, canWords(item.can)),
      item.groups.length > 0 && h("div", { class: "small" }, t("buddies.in"), " ", item.groups.map((group, index) => [index > 0 && ", ", h("a", { href: `#/groups/${group.id}` }, line(group.title)), group.lead && ` (${t("groups.lead")})`]))),
    h("div", { class: "row-actions" }, iconButton("edit", t("edit"), () => editor(item, load), { "data-focus": "edit" }), iconButton("trash", t("delete"), () => remove(item, load), { "data-focus": "delete" })));
  }

  load().then(() => {
    const typed = keptWords("buddy") && JSON.parse(keptWords("buddy")); // from before the page moved to a new address
    if (typed && !editing) editor(items?.find((item) => item.id === typed.id) || null, load, null, typed);
  });
  return { node, event: (event) => ["buddy", "group", "schedule"].includes(event.kind) && load() };
}

const canWords = (can) => (can.length === TOOL_GROUPS.length ? t("buddies.can.all") : can.length ? `${t("buddies.can")} ${can.map((name) => t(`can.${name}`).toLowerCase()).join(", ")}` : t("buddies.can.none"));

/** The schedules that a delete turns off, by name. */
export const schedulesOff = (titles) => titles.length > 0 && [h("p", null, t("schedules.turned.off")), h("ul", { class: "plain-list" }, titles.map((title) => h("li", null, line(title))))];

/** What happens to its groups is said before the click. ``effect`` comes from Buddy, for each group. */
async function remove(item, done) {
  const lines = item.groups.map((group) => t(`buddies.delete.${group.effect}`, { title: group.title, next: group.next_lead || "" }));
  const yes = await new Promise((resolve) => {
    const node = dialog(t("buddies.delete.title", { name: item.name }), (close) => h("div", { class: "dialog-body" }, h("p", null, t("buddies.delete.text")),
      lines.length > 0 && h("ul", { class: "plain-list" }, lines.map((words) => h("li", null, reveal(words)))), schedulesOff(item.schedules),
      h("div", { class: "actions end" }, button(t("cancel"), { autofocus: true, onclick: close }), button(t("delete"), { kind: "danger", onclick: () => { resolve(true); close(); } }))));
    node.addEventListener("close", () => resolve(false));
  });
  if (!yes) return;
  await act(null, async () => {
    await post(`buddies/${item.id}/delete`, { version: item.version });
    toast(t("buddies.deleted", { name: item.name }));
    done();
  });
}

let editing = false; // one editor at a time, also when the screen behind it is drawn anew
const FIELDS = ["name", "job", "colour", "can", "skills"];
const plain = (buddy) => Object.fromEntries(FIELDS.map((name) => [name, buddy[name]]));

/**
 * One form for a new Buddy and for a change. ``example`` fills in a new one. ``typed`` holds {base, form, key} from before: the page
 * moved to a new address, or another window has saved something else (``typed.newer``).
 */
export function editor(item, done, example = null, typed = null) {
  const start = { name: "", job: "", colour: COLOURS[0], can: TOOL_GROUPS, skills: [], ...example };
  const base = typed?.base || plain(item || start);
  const form = typed?.form || structuredClone(base);
  const key = typed?.key || randomName(); // so that a lost reply does not make it twice
  let changed = Boolean(typed);
  const touch = () => {
    changed = true;
    keep("buddy", JSON.stringify({ id: item?.id || null, base, form, key }));
  };
  const mayClose = async () => {
    if (changed && !(await confirmBox(t("notes.discard.title"), t("buddies.discard.text"), t("notes.discard")))) return false;
    forget("buddy");
    return true;
  };
  editing = true;
  const node = dialog(t(item ? "buddies.edit" : "buddies.new"), (close, leave) => {
    const picture = h("div", { class: "editor-face" });
    const drawFace = () => put(picture, buddyFace(form, "large"));
    const typing = (name) => (value) => {
      form[name] = value;
      touch();
    };
    const name = text(form.name, typing("name"), { required: true, maxlength: 30, autofocus: true, pattern: "[A-Za-zÇĞİÖŞÜçğıöşü0-9 _\\-]{1,30}", title: t("buddies.name.rule") });
    const job = h("textarea", { rows: 5, value: form.job, dir: "auto", maxlength: 8000, spellcheck: "true", placeholder: t("buddies.job.example"), oninput: () => typing("job")(job.value) });
    const note = h("p", { class: "ask-warning", role: "status" }, icon("alert"), h("span", null, t("can.commands.note")));
    const look = () => { note.hidden = !form.can.includes("commands") || form.can.includes("change_files"); };
    const flip = (list, one) => (on) => {
      form[list] = on ? [...form[list], one] : form[list].filter((other) => other !== one);
      if (list === "can") form.can = TOOL_GROUPS.filter((group) => form.can.includes(group));
      touch();
      look();
    };
    const colours = h("fieldset", { class: "colours" }, h("legend", null, t("buddies.colour")), COLOURS.map((colour) => h("label", { title: t(`colour.${colour}`) },
      h("input", { type: "radio", name: "colour", checked: form.colour === colour, "aria-label": t(`colour.${colour}`), onchange: () => {
        typing("colour")(colour);
        drawFace();
      } }), h("span", { class: "swatch", "data-colour": colour, "aria-hidden": "true" }))));
    const skills = h("div", null, spinner());
    const problem = h("p", { class: "problem", role: "alert" });
    const go = button(t("save"), { kind: "primary", type: "submit" });
    get("skills").then(({ skills: all }) => {
      const known = [...new Set([...all.filter((skill) => skill.state === "approved").map((skill) => skill.name), ...form.skills])];
      put(skills, known.length ? known.map((skill) => toggle(skill, form.skills.includes(skill), flip("skills", skill))) : h("p", { class: "hint" }, t("buddies.skills.none")));
    }).catch((error) => put(skills, h("p", { class: "problem" }, error.message)));
    drawFace();
    look();
    return h("form", { class: "dialog-body", onsubmit: (event) => {
      event.preventDefault();
      form.name = form.name.trim();
      act(go, async () => {
        if (!item) await post("buddies", { ...form, key });
        else if (!(await saveForm(`buddies/${item.id}`, form, base, (now, mixed) => {
          close();
          editor({ ...item, ...now }, done, null, { base: now, form: mixed, key, newer: true });
        }))) return;
        forget("buddy");
        toast(t("buddies.saved"));
        close();
        done();
      }, (error) => put(problem, error.message));
    } }, typed?.newer && h("p", { class: "ask-warning", role: "alert" }, icon("alert"), h("span", null, t("form.newer"))),
    h("div", { class: "editor-top" }, picture, field(t("buddies.name"), name)), colours, field(t("buddies.job"), job, t("buddies.job.hint")),
    h("fieldset", { class: "cans" }, h("legend", null, t("buddies.may.use")), h("p", { class: "hint" }, t("buddies.may.use.hint")), TOOL_GROUPS.map((group) => toggle(t(`can.${group}`), form.can.includes(group), flip("can", group), t(`can.${group}.hint`))), note),
    h("details", null, h("summary", null, t("buddies.skills")), h("p", { class: "hint" }, t("buddies.skills.hint")), skills),
    item && h("details", null, h("summary", null, t("buddies.notes")), notesOf(item, close)),
    problem, h("div", { class: "actions end sticky" }, button(t("cancel"), { onclick: leave }), go));
  }, { wide: true, mayClose });
  node.addEventListener("close", () => { editing = false; });
}

/** Its own notes, to read. They are changed under Notes, like all others. */
function notesOf(item, close) {
  const body = h("div", null, spinner());
  get(`notes?buddy=${item.id}`).then(({ notes }) => put(body, notes.length ? h("ul", { class: "plain-list" }, notes.map((note) => h("li", null, line(note.title)))) : h("p", { class: "hint" }, t("buddies.notes.none")),
    h("p", null, h("a", { href: "#/notes", onclick: close }, t("buddies.notes.open"))))).catch((error) => put(body, h("p", { class: "problem" }, error.message)));
  return body;
}
