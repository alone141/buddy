// Skills: reading, editing, history, and files from elsewhere. Reading comes first, because it shows characters that an edit field hides.

import { h, put, icon, iconButton, button, line, reveal, codeText, sync, spinner, empty, act, toast, dialog, confirmBox, moreMenu, dayAndTime, dayName } from "./dom.js";
import { t, has } from "./strings.js";
import { get, post, sendZip } from "./net.js";
import { field, text } from "./forms.js";
import { diffView } from "./diff.js";
import { save as saveFile } from "./files.js";
import { fileSize } from "./composer.js";
import { keep, keptWords, forget } from "./unsent.js";
import { STEPS, stepsView, teachDialog } from "./teaching.js";
import { learnedLink } from "./learning.js";
import { app } from "./app.js";

const NEW = "_new"; // no skill can have this name
const READY = "_ready"; // and none this one
const MAIN = "SKILL.md";
const MOST_ZIP = 2000000;
const LOOK = { approved: "quiet", broken: "bad" };

const hidden = (files) => files.length > 0 && h("p", { class: "ask-warning" }, icon("alert"), h("span", null, t("skills.hidden", { files: files.join(", ") })));

/** What changed, file by file. The text comes from Buddy with hidden characters made visible. */
function changes(list) {
  if (!list.length) return h("p", { class: "muted" }, t("skills.same"));
  return list.map((item) => h("section", null, h("h3", null, h("code", null, reveal(item.file, { strict: true })), " ", h("span", { class: "chip" }, t(`skills.file.${item.change}`))),
    item.text.startsWith("(") ? h("p", { class: "muted" }, reveal(item.text)) : diffView(item.text.replace(/^--- .*\n\+\+\+ .*$/m, () => `--- ${item.file}\n+++ ${item.file}`))));
}

export function skillsScreen([name] = []) {
  let items = null;
  let deleted = [];
  let view = null;
  let selected = name || null;
  const body = h("div", { class: "list-body" }, spinner());
  const pane = h("div", { class: "pane" });
  const picker = h("input", { type: "file", accept: ".zip", hidden: true, tabindex: "-1", "aria-hidden": "true", onchange: () => {
    const [file] = picker.files;
    if (file) importZip(file);
    picker.value = "";
  } });
  const learned = learnedLink();
  const ready = h("a", { class: "note-bar plain learned-link", href: `#/skills/${READY}` }, icon("skill"), h("span", null, t("skills.ready")), icon("right"));
  const node = h("div", { class: "tasks-screen notes-screen" }, h("aside", { class: "list", "aria-label": t("skills.title") }, h("div", { class: "list-head" }, h("h1", null, t("skills.title")),
    moreMenu(t("skills.new"), [{ label: t("skills.new.empty"), icon: "edit", run: () => go(NEW) }, { label: t("skills.new.zip"), icon: "file", run: () => picker.click() }, app.state?.here && { label: t("teach.title"), icon: "globe", run: teachDialog },
      { label: t("skills.deleted"), icon: "trash", run: () => deletedSkills(deleted, (made) => { load(); go(made); }) }], button(t("skills.new"), { kind: "primary", small: true, icon: "plus" }))), learned, ready, body, picker), pane);

  /** The address names the skill, so that a link or a restart comes back to it. */
  const go = (to) => {
    if (to) app.go(`skills/${to}`);
    else app.go("skills");
  };

  async function load() {
    try {
      ({ skills: items, deleted } = await get("skills"));
      draw();
      view?.changed?.(items.find((item) => item.name === selected), items);
    } catch (error) {
      if (!items) put(body, empty("alert", error.message, "", button(t("again"), { onclick: load })));
    }
  }

  function draw() {
    if (selected === READY) ready.setAttribute("aria-current", "true");
    else ready.removeAttribute("aria-current");
    if (!items) return;
    sync(body, items.length ? items.map((item) => ({ key: item.name, sig: [item, item.name === selected], make: () => h("a", { class: "task-row", href: `#/skills/${item.name}`, "data-focus": item.name, "aria-current": item.name === selected ? "true" : null },
      h("span", { class: "task-text" }, line(item.name, { class: "task-title" }), h("span", { class: "task-sub" }, item.state !== "approved" && h("span", { class: `chip ${LOOK[item.state] || "needs"}` }, t(item.state === "new" ? "skills.state.new" : `skills.${item.state}`)), item.uses.quiet && h("span", { class: "chip" }, t("skills.quiet.short")), line(item.description || "", { class: "group-last" })))) }))
      : [{ key: "none", sig: "", make: () => h("div", { class: "list-none" }, h("strong", null, t("skills.none")), h("span", null, t("skills.none.text"))) }]);
  }

  async function open(next) {
    selected = next || null;
    node.classList.toggle("has-task", Boolean(next));
    draw();
    view?.leave?.();
    view = !next ? { node: empty("skill", t("skills.pick"), t("skills.lead")) } : next === NEW ? editSkill(null, done) : next === STEPS ? stepsView() : next === READY ? readyView(added) : skillView(next, done);
    put(pane, view.node);
  }

  const done = (to) => {
    load();
    app.refresh();
    if (to === selected) open(to);
    else go(to);
  };

  const added = () => {
    load();
    app.refresh();
  };

  async function importZip(file) {
    if (file.size > MOST_ZIP) {
      toast(t("skills.new.zip.big"), "bad");
      return;
    }
    await act(null, async () => importDialog(await sendZip(file), done));
  }

  const screen = { node, async open([to]) {
    if (to === selected && view) {
      view.again?.(); // a new recording takes the place of the one that is shown
      return;
    }
    if (!(await screen.mayLeave())) {
      history.replaceState(null, "", `#/skills${selected ? `/${selected}` : ""}`);
      return;
    }
    open(to);
  }, async mayLeave() {
    if (view?.dirty?.() && !(await confirmBox(t("notes.discard.title"), t("skills.discard.text"), t("notes.discard")))) return false;
    forget("skill");
    return true;
  }, tick: draw, update: learned.look, event: (event) => ["skill", "call"].includes(event.kind) && load() };

  const typed = keptWords("skill") && JSON.parse(keptWords("skill"));
  load();
  if (typed) {
    selected = typed.old || NEW;
    node.classList.add("has-task");
    view = editSkill(typed.old, done, typed);
    put(pane, view.node);
  } else open(selected);
  return screen;
}

// --- Reading ------------------------------------------------------------------------------

function skillView(name, done) {
  const node = h("div", { class: "skill" }, spinner());
  let item = null;
  let editor = null;

  async function load() {
    try {
      item = await get(`skills/${name}`);
      draw();
    } catch (error) {
      put(node, h("div", { class: "skill-head" }, back(), h("h1", null, line(name))), empty("alert", t("skills.broken"), error.message, button(t("again"), { onclick: load }), button(t("delete"), { icon: "trash", onclick: () => remove(null) })));
    }
  }

  const back = () => h("a", { class: "icon-button phone-back", href: "#/skills", "aria-label": t("back") }, icon("back"));

  function draw() {
    const fine = item.state === "approved";
    const texts = Object.entries(item.files);
    put(node, h("div", { class: "skill-head" }, back(), h("div", { class: "task-head-text" }, h("h1", null, line(name)), h("p", { class: "facts" }, h("span", { class: `chip ${LOOK[item.state] || "needs"}` }, t(item.state === "new" ? "skills.state.new" : `skills.${item.state}`)), h("span", null, t("skills.files", { n: texts.length })), h("span", null, t("skills.used", { used: item.uses.used, when: item.uses.last && dayName(item.uses.last) })), item.uses.failed > 0 && h("span", null, t("skills.failed", { used: item.uses.used, n: item.uses.failed })))),
      button(t("edit"), { small: true, icon: "edit", disabled: item.locked, onclick: edit }),
      moreMenu(t("task.more"), [{ label: t("skills.history"), icon: "clock", run: () => historyDialog(name, item.sha256, done) }, { label: t("skills.export"), icon: "save", run: exportIt },
        fine && { label: t("skills.revoke"), icon: "close", run: revoke }, { label: t("delete"), icon: "trash", run: () => remove(item.sha256) }])),
    item.description && h("p", { dir: "auto" }, reveal(item.description)),
    item.uses.quiet && h("p", { class: "aside" }, t("skills.quiet")),
    item.locked && h("p", { class: "ask-warning" }, icon("alert"), h("span", null, t("skills.key"))),
    item.state === "changed" && item.approved_version && h("details", { class: "aside" }, h("summary", null, t("skills.since")), sinceApproval()),
    hidden(item.hidden_characters),
    texts.map(([label, content]) => h("section", null, h("h3", null, h("code", null, reveal(label, { strict: true }))), content === null ? h("p", { class: "muted" }, t("skills.not.text")) : codeText(content))),
    !fine && h("div", { class: "actions end sticky" }, button(t("skills.approve"), { kind: "primary", onclick: (event) => act(event.currentTarget, approve, (error) => {
      toast(error.message, "bad");
      load();
    }) })));
  }

  function sinceApproval() {
    const place = h("div", null, spinner());
    get(`skills/${name}/difference?older=${item.approved_version}`).then(({ changes: list }) => put(place, changes(list))).catch((error) => put(place, h("p", { class: "problem" }, error.message)));
    return place;
  }

  async function approve() {
    await post(`skills/${name}/approve`, { sha256: item.sha256 });
    toast(t("skills.done.approve"));
    done(name);
  }
  const revoke = () => act(null, async () => {
    await post(`skills/${name}/revoke`);
    toast(t("skills.done.revoke"));
    done(name);
  });

  async function exportIt() {
    let without = false;
    if (item.known_key) { // one that Buddy uses, so it can be left out for certain
      const chosen = await new Promise((resolve) => {
        const node = dialog(t("skills.export"), (close) => h("div", { class: "dialog-body" }, h("p", null, t("skills.export.known")), h("div", { class: "actions end" }, button(t("cancel"), { onclick: close }),
          button(t("skills.export.with"), { kind: "danger", onclick: () => { resolve("with"); close(); } }), button(t("skills.export.without"), { kind: "primary", autofocus: true, onclick: () => { resolve("without"); close(); } }))));
        node.addEventListener("close", () => resolve("")); // no effect after a choice
      });
      if (!chosen) return;
      without = chosen === "without";
    } else if (item.holds_key && !(await confirmBox(t("skills.export"), t("skills.export.key"), t("skills.export")))) return;
    await act(null, () => saveFile(`skills/${name}/export${without ? "?without_keys=1" : ""}`, `${name}.zip`));
  }

  async function remove(sha256) {
    if (!(await confirmBox(t("skills.delete.title", { name }), t(sha256 ? "skills.delete.text" : "skills.delete.broken"), t("delete")))) return;
    await act(null, async () => {
      await post(`skills/${name}/delete`, { sha256 });
      toast(t("skills.gone"));
      done("");
    });
  }

  function edit() {
    editor = editSkill(name, (to) => {
      editor = null;
      done(to);
    }, null, item, () => {
      editor = null;
      draw();
    });
    put(node, editor.node);
  }

  load();
  return { node, dirty: () => Boolean(editor?.dirty()), changed: (now) => {
    if (item && !editor && now && now.sha256 !== item.sha256) load();
  } };
}

// --- Ready-made ---------------------------------------------------------------------------

/** The skills that come with Buddy. The whole text stands above "Add", because adding approves it. */
function readyView(added) {
  const list = h("div", { class: "ready-list" }, spinner());
  const node = h("div", { class: "skill" }, h("div", { class: "skill-head" }, h("a", { class: "icon-button phone-back", href: "#/skills", "aria-label": t("back") }, icon("back")), h("h1", null, t("skills.ready"))),
    h("p", null, t("skills.ready.lead")), list);
  let items = null;

  async function load() {
    try {
      ({ skills: items } = await get("ready-skills"));
      draw();
    } catch (error) {
      if (!items) put(list, empty("alert", error.message, "", button(t("again"), { onclick: load })));
    }
  }

  const draw = () => (items.length ? sync(list, items.map((item) => ({ key: item.name, sig: item, make: () => row(item) }))) : put(list, empty("skill", t("skills.ready.none"), "")));

  const row = (item) => h("details", { class: "ready-skill" }, h("summary", { "data-focus": item.name }, icon("right"), h("span", { class: "ready-text" }, h("strong", null, line(item.name)), h("span", { class: "muted" }, reveal(item.description))), item.taken && h("span", { class: "chip" }, t("skills.ready.taken"))),
    codeText(item.text), h("div", { class: "actions end" }, item.taken ? h("a", { class: "button", href: `#/skills/${item.name}` }, t("skills.ready.open"))
      : [h("span", { class: "hint" }, t("skills.ready.hint")), button(t("skills.ready.add"), { kind: "primary", icon: "plus", onclick: (event) => act(event.currentTarget, () => add(item), (error) => {
        toast(error.message, "bad");
        load();
      }) })]));

  async function add(item) {
    await post(`ready-skills/${item.name}`, { sha256: item.sha256 });
    toast(t("skills.ready.added"));
    await load();
    list.querySelector(`[data-focus="${item.name}"]`)?.focus(); // the button is gone, so the keyboard goes on from its row
    added();
  }

  load();
  return { node, changed: (_, all) => { // one was added or deleted in another window, or renamed
    const names = new Set(all.map((item) => item.name));
    if (items?.some((item) => item.taken !== names.has(item.name))) load();
  } };
}

// --- Editing ------------------------------------------------------------------------------

/** One form for a new skill and for a change. What stands in it is approved with "Save and approve". ``typed`` came along from before a restart. */
function editSkill(old, done, typed = null, item = null, cancel = () => done(old || "")) {
  const node = h("div", { class: "skill" }, spinner());
  let dirty = false;
  let sha256 = typed ? typed.sha256 : item?.sha256 ?? null;
  let files = []; // {label, start: the text as it came, or null; box; first: the label it had}

  const touch = () => {
    dirty = true;
    keep("skill", JSON.stringify({ old, sha256, name: name.value, files: files.map((file) => ({ label: file.name.value, first: file.first, start: file.start, text: file.box?.value ?? null })) }));
  };
  const name = text(typed?.name ?? old ?? "", touch, { required: true, maxlength: 64, pattern: "[a-z0-9][a-z0-9\\-]*", title: t("skills.name.rule"), class: "mono" });
  const list = h("div", { class: "skill-files" });
  const problem = h("p", { class: "problem", role: "alert" });
  const go = button(t("skills.save"), { kind: "primary", type: "submit" });

  function add(label, start, first = null, words = start) {
    const file = { first, start, name: text(label, touch, { required: true, maxlength: 200, class: "mono", "aria-label": t("skills.file.name"), readonly: label === MAIN || start === null }) };
    if (start !== null) {
      file.box = h("textarea", { rows: label === MAIN ? 18 : 8, dir: "auto", spellcheck: "false", class: "mono", "aria-label": label || t("skills.file.text"), oninput: touch });
      file.box.value = words;
      file.shown = file.box.value; // a text field changes line ends, and that is no change of the user
    }
    files.push(file);
    file.node = h("section", null, h("div", { class: "file-one" }, file.name, label !== MAIN && iconButton("trash", t("skills.file.remove", { name: label || t("skills.file.new") }), () => {
      files = files.filter((one) => one !== file);
      file.node.remove();
      touch();
    })), file.box || h("p", { class: "muted" }, t("skills.not.text.kept")));
    list.append(file.node);
    return file;
  }

  function draw(content) {
    if (typed) for (const file of typed.files) add(file.label, file.start, file.first, file.text ?? file.start);
    else for (const [label, words] of Object.entries(content)) add(label, words, old ? label : null);
    if (typed) dirty = true;
    put(node, h("form", { onsubmit: (event) => {
      event.preventDefault();
      act(go, save, (error) => put(problem, error.message));
    } }, h("div", { class: "skill-head" }, h("h1", null, old ? line(old) : t("skills.new"))), field(t("skills.name"), name, t("skills.name.hint")), hidden(item?.hidden_characters || []), list,
    h("div", null, button(t("skills.file.add"), { small: true, icon: "plus", onclick: () => {
      add("", "").name.focus();
      touch();
    } })), problem, h("div", { class: "actions end sticky" }, h("span", { class: "hint" }, t("skills.save.hint")), button(t("cancel"), { onclick: async () => {
      if (dirty && !(await confirmBox(t("notes.discard.title"), t("skills.discard.text"), t("notes.discard")))) return;
      dirty = false;
      forget("skill");
      cancel();
    } }), go)));
    if (!old) name.focus();
  }

  async function save() {
    const body = {};
    for (const file of files) {
      const label = file.name.value.trim();
      if (Object.hasOwn(body, label)) throw new Error(t("skills.file.twice", { name: label }));
      const same = !file.box || (file.first === label && file.box.value === file.shown && !typed);
      body[label] = same ? null : file.box.value;
    }
    const { name: made } = await post(old ? `skills/${old}/edit` : "skills", { name: name.value.trim(), sha256, files: body });
    dirty = false;
    forget("skill");
    toast(t("skills.saved"));
    done(made);
  }

  if (typed) draw();
  else if (item) draw(item.files);
  else draw({ [MAIN]: t("skills.template") });
  return { node, dirty: () => dirty };
}

// --- History ------------------------------------------------------------------------------

function historyDialog(name, sha256, done) {
  const body = h("div", { class: "dialog-body" }, spinner());
  let versions = [];

  const how = (version) => (has(`skills.how.${version.how}`) ? t(`skills.how.${version.how}`) : version.how);

  async function load() {
    try {
      ({ versions } = await get(`skills/${name}/versions`));
      list();
    } catch (error) {
      put(body, empty("alert", error.message, "", button(t("again"), { onclick: load })));
    }
  }

  function list() {
    put(body, versions.length ? h("ul", { class: "file-list" }, versions.map((version) => h("li", null, icon("clock"), h("div", { class: "file-text" }, h("strong", null, dayAndTime(version.at)),
      h("p", { class: "small muted" }, how(version), ", ", t("skills.files", { n: version.files.length }), ", ", fileSize(version.size))),
    version.sha256 === sha256 ? h("span", { class: "chip quiet" }, t("skills.current")) : h("div", { class: "file-actions" }, button(t("skills.compare"), { small: true, onclick: () => compare(version) })))))
      : empty("clock", t("skills.history.none"), ""));
  }

  async function compare(version) {
    const back = button(t("back"), { icon: "back", small: true, onclick: list });
    const place = h("div", null, spinner());
    const take = button(t("skills.take.back"), { kind: "primary", disabled: true, onclick: (event) => act(event.currentTarget, async () => {
      await post(`skills/${name}/take-back`, { version: version.id, version_sha256: version.sha256, sha256 });
      toast(t("skills.saved"));
      node.close();
      done(name);
    }) });
    put(body, h("div", { class: "file-one" }, back, h("strong", null, dayAndTime(version.at))), h("p", { class: "hint" }, t(sha256 ? "skills.compare.hint" : "skills.compare.deleted")), place, h("div", { class: "actions end sticky" }, take));
    back.focus();
    try {
      put(place, changes((await get(`skills/${name}/difference?older=${sha256 ? "now" : ""}&newer=${version.id}`)).changes));
      take.disabled = false; // only what was shown can be taken back
    } catch (error) {
      put(place, h("p", { class: "problem" }, error.message));
    }
  }

  load();
  const node = dialog(t("skills.history.of", { name }), () => body, { wide: true });
}

function deletedSkills(names, done) {
  const body = h("div", { class: "dialog-body" });
  const draw = () => put(body, names.length ? h("ul", { class: "file-list" }, names.map((name) => h("li", null, icon("skill"), h("div", { class: "file-text" }, line(name, { class: "file-name" })),
    h("div", { class: "file-actions" }, button(t("skills.look"), { small: true, onclick: () => {
      node.close();
      historyDialog(name, null, done);
    } }), button(t("trash.delete"), { small: true, kind: "quiet", onclick: async (event) => {
      const pressed = event.currentTarget;
      if (!(await confirmBox(t("skills.forget.title", { name }), t("skills.forget.text"), t("trash.delete")))) return;
      await act(pressed, async () => {
        await post(`skills/${name}/forget`);
        names = names.filter((one) => one !== name);
        draw();
      });
    } }))))) : empty("trash", t("skills.deleted.none"), ""));
  draw();
  const node = dialog(t("skills.deleted"), () => body);
}

// --- From a file --------------------------------------------------------------------------

/** What a zip holds, before anything of it is saved. */
function importDialog(found, done) {
  const node = dialog(t("skills.import.title"), (close) => {
    const place = h("div", null);
    const problem = h("p", { class: "problem", role: "alert" });
    const go = button(t("skills.import.save"), { kind: "primary", type: "submit", disabled: true });
    let sha256 = null;
    let asked = 0;
    let timer = 0;
    const name = text(found.name, () => {
      go.disabled = true;
      clearTimeout(timer);
      timer = setTimeout(look, 300);
    }, { required: true, maxlength: 64, pattern: "[a-z0-9][a-z0-9\\-]*", title: t("skills.name.rule"), class: "mono" });

    /** A skill of that name may be there already. Then its differences are shown, and saving replaces exactly that one. */
    async function look() {
      const turn = ++asked;
      const wanted = name.value.trim();
      put(problem);
      if (!wanted) {
        put(place);
        return;
      }
      try {
        const now = await get(`skills/import/${found.token}/difference?name=${encodeURIComponent(wanted)}`);
        if (turn !== asked) return;
        sha256 = now.sha256;
        put(place, sha256 ? [h("p", { class: "ask-warning" }, icon("alert"), h("span", null, t("skills.import.replaces", { name: wanted }))), changes(now.changes)]
          : Object.entries(found.files).map(([label, content]) => h("section", null, h("h3", null, h("code", null, reveal(label, { strict: true }))), content === null ? h("p", { class: "muted" }, t("skills.not.text")) : codeText(content))));
        go.disabled = false;
      } catch (error) {
        if (turn === asked) put(problem, error.message);
      }
    }
    look();
    return h("form", { class: "dialog-body", onsubmit: (event) => {
      event.preventDefault();
      if (go.disabled) return;
      act(go, async () => {
        const { name: made } = await post(`skills/import/${found.token}`, { name: name.value.trim(), sha256 });
        close();
        toast(t("skills.imported"));
        done(made);
      }, (error) => put(problem, error.message));
    } }, field(t("skills.name"), name, t("skills.name.hint")), found.notes.length > 0 && h("ul", { class: "plain-list" }, found.notes.map((note) => h("li", null, reveal(note)))), hidden(found.hidden_characters), place, problem,
    h("div", { class: "actions end sticky" }, h("span", { class: "hint" }, t("skills.import.hint")), button(t("cancel"), { onclick: close }), go));
  }, { wide: true });
  return node;
}
