// Notes, skills, rules, programs and the activity log.

import { h, put, icon, button, line, reveal, codeText, sync, spinner, empty, act, toast, dialog, confirmBox,
  ago, dayName, fullTime } from "./dom.js";
import { t, has } from "./strings.js";
import { get, post } from "./net.js";
import { deleteSeen, field, saveForm, select, text } from "./forms.js";
import { buddyFace } from "./buddies.js";
import { keep, keptWords, forget } from "./unsent.js";
import { app } from "./app.js";

function page(name, ...actions) {
  const body = h("div", { class: "rows" });
  const node = h("div", { class: "page" }, h("header", { class: "page-head" },
    h("div", null, h("h1", null, t(`${name}.title`)), h("p", null, t(`${name}.lead`))), actions), body);
  put(body, spinner());
  return { node, body };
}

const failed = (body, error, load) => put(body, empty("alert", error.message, "", button(t("again"), { onclick: load })));

// --- Notes ----------------------------------------------------------------------------

export function notesScreen([wanted] = []) {
  let notes = null;
  let current = null; // {id, title, body, tags}; id null is a new note
  let dirty = false;
  let timer = 0;
  const search = h("input", { type: "search", placeholder: t("notes.search"), "aria-label": t("notes.search"), oninput: () => {
    clearTimeout(timer);
    timer = setTimeout(load, 200);
  } });
  const list = h("div", { class: "list-body" });
  const pane = h("div", { class: "pane" });
  const node = h("div", { class: "tasks-screen notes-screen" },
    h("aside", { class: "list" }, h("div", { class: "list-head" }, h("h1", null, t("notes.title")),
      button(t("notes.new"), { kind: "primary", small: true, icon: "plus", onclick: () => open({ id: null, title: "", body: "", tags: [] }) })),
    h("label", { class: "search" }, icon("search"), search), list), pane);
  put(list, spinner());

  async function load() {
    try {
      notes = (await get(`notes?q=${encodeURIComponent(search.value)}`)).notes;
      draw();
    } catch (error) {
      if (!notes) failed(list, error, load);
    }
  }

  function draw() {
    if (!notes) return;
    sync(list, notes.length ? notes.map((note) => ({ key: note.id, sig: [note, note.id === current?.id, ago(note.updated_at)],
      make: () => h("button", { type: "button", class: "task-row", "data-focus": note.id, "aria-current": note.id === current?.id ? "true" : null, onclick: () => open(note) },
        h("span", { class: "task-text" }, line(note.title, { class: "task-title" }), h("span", { class: "task-sub" }, !note.looked && h("span", { class: "chip needs" }, t("notes.new.look")), note.buddy && h("span", { class: "with-face" }, buddyFace(note.buddy, "small"), line(note.buddy.name)), ago(note.updated_at),
          note.tags.slice(0, 3).map((tag) => h("span", { class: "tag" }, reveal(tag)))))) }))
      : [{ key: "none", sig: search.value, make: () => h("div", { class: "list-none" }, h("strong", null, t(search.value ? "notes.no.match" : "notes.none")), !search.value && h("span", null, t("notes.none.text"))) }]);
    if (!current) put(pane, empty("note", t("notes.pick"), t("notes.lead")));
  }

  async function mayLeave() {
    if (dirty && !(await confirmBox(t("notes.discard.title"), t("notes.discard.text"), t("notes.discard")))) return false;
    forget("note");
    return true;
  }

  /** ``typed``: what was not saved before the page moved to the address of a new start. */
  async function open(note, typed = null) {
    if (!(await mayLeave())) return;
    current = note;
    dirty = false;
    node.classList.toggle("has-task", Boolean(note));
    draw();
    if (!note) return;
    const base = typed?.base || note.form; // what this window showed, also from before a restart
    const touch = () => {
      dirty = true;
      if (keepIt) keepIt.disabled = true; // saving keeps it as well, with the changes
      keep("note", JSON.stringify({ id: note.id, base, title: title.value, tags: tags.value, body: body.value, owner: owner?.value }));
    };
    const newer = async (now) => {
      dirty = false; // the newer text is there to read
      await load();
      open(notes.find((one) => one.id === note.id) || { ...note, ...now, buddy_id: now.buddy || null, form: now });
    };
    const title = text(typed?.title ?? note.title, touch, { required: true, maxlength: 300, spellcheck: "true" });
    const tags = text(typed?.tags ?? note.tags.join(", "), touch);
    const body = h("textarea", { rows: 16, value: typed?.body ?? note.body, oninput: touch, dir: "auto", maxlength: 200000 });
    const shownBody = body.value; // a text field changes line ends, and that is no change of the user
    const buddies = app.state.buddies || [];
    const gone = note.buddy_id && !buddies.some((buddy) => buddy.id === note.buddy_id);
    const owner = (buddies.length > 0 || note.buddy_id) && select([["", t("notes.for.all")], ...buddies.map((buddy) => [buddy.id, buddy.name]), ...(gone ? [[note.buddy_id, note.buddy?.name || t("notes.for.former")]] : [])], typed?.owner ?? note.buddy_id ?? "", touch);
    const save = button(t("save"), { kind: "primary", type: "submit" });
    const keepIt = note.id && !note.looked && button(t("notes.keep"), { icon: "check", onclick: () => act(keepIt, async () => {
      const kept = await deleteSeen(`notes/${note.id}/keep`, base, newer, "notes.newer.keep");
      if (!kept) return;
      toast(t("notes.kept"));
      app.refresh();
      await load();
      open(notes.find((one) => one.id === note.id) || null);
    }) });
    const who = [[note.made_by, "notes.made.by"], [note.edited_by, "notes.changed.by"]].filter(([task]) => task)
      .map(([task, words]) => h("p", { class: "small muted" }, t(words), " ", h("a", { href: `#/tasks/${task.id}` }, line(task.title))));
    put(pane, h("form", { class: "note-form", onsubmit: (event) => {
      event.preventDefault();
      act(save, async () => {
        const form = { title: title.value.trim(), body: !typed && body.value === shownBody && base ? base.body : body.value, tags: tags.value.split(",").map((tag) => tag.trim()).filter(Boolean), buddy: owner ? owner.value : "" };
        const reply = note.id ? await saveForm(`notes/${note.id}`, form, base, (now, mixed) => {
          dirty = false; // it goes on in the new view
          open({ ...note, ...now, buddy_id: now.buddy || null, form: now }, { ...mixed, tags: mixed.tags.join(", "), owner: mixed.buddy, base: now, newer: true });
        }) : await post("notes", form);
        if (!reply) return;
        const saved = reply.note;
        dirty = false;
        forget("note");
        app.refresh();
        toast(t("notes.saved"));
        await load();
        open(saved);
      });
    } }, h("button", { type: "button", class: "icon-button phone-back", "aria-label": t("back"), onclick: () => open(null) }, icon("back")),
    typed?.newer && h("p", { class: "ask-warning", role: "alert" }, icon("alert"), h("span", null, t("form.newer"))),
    keepIt && h("div", { class: "note-look" }, h("p", null, h("strong", null, t("notes.look"))), h("p", null, t("notes.look.why")),
      note.hidden && [h("p", { class: "ask-warning" }, icon("alert"), h("span", null, t("notes.look.exact"))), codeText([note.title, note.tags.join(", "), note.body].join("\n\n"))],
      h("div", { class: "actions" }, keepIt)),
    field(t("notes.name"), title), field(t("notes.body"), body), field(t("notes.tags"), tags, t("notes.tags.hint")), owner && field(t("notes.for"), owner, t("notes.for.hint")),
    h("div", { class: "actions" }, save, note.id && button(t("delete"), { icon: "trash", kind: "quiet", onclick: async () => {
      if (!(await confirmBox(t("notes.delete.title"), t("notes.delete.text"), t("delete")))) return;
      await act(null, async () => {
        const gone = await deleteSeen(`notes/${note.id}/delete`, base, newer);
        if (!gone) return;
        dirty = false;
        forget("note");
        app.refresh();
        open(null);
      });
      load();
    } }), h("span", { class: "muted small" }, note.updated_at && t("notes.changed", { when: ago(note.updated_at) }))), who));
    if (typed) touch();
    if (!note.id) title.focus();
  }

  load().then(() => {
    const typed = keptWords("note") && JSON.parse(keptWords("note"));
    if (typed) open(notes?.find((note) => note.id === typed.id) || { id: null, title: "", body: "", tags: [] }, typed);
    else lead(wanted);
  });
  /** An address with a note leads to it, for example from a search. Then the address is free for the next one. */
  async function lead(id) {
    if (!id) return;
    history.replaceState(null, "", "#/notes");
    search.value = "";
    await load();
    const note = notes?.find((one) => one.id === id);
    if (note) open(note);
    else toast(t("notes.gone"), "bad");
  }

  return { node, mayLeave, tick: draw, event: (event) => event.kind === "note" && load(), open: ([id]) => lead(id) };
}

// --- Rules ----------------------------------------------------------------------------

export function rulesScreen() {
  const { node, body } = page("rules");
  let rules = null;

  async function load() {
    try {
      const found = await get("rules");
      rules = found.rules;
      const waiting = found.unconfirmed || [];
      const free = app.state?.all_commands ? [{ key: "commands", sig: "", make: () => h("div", { class: "note-bar" }, icon("program"), h("span", null, t("commands.rules"))) }] : [];
      sync(body, [...free, ...(waiting.length ? [
        { key: "ask", sig: "", make: () => h("div", { class: "note-bar" }, icon("alert"), h("span", null, t("rules.waiting"))) },
        ...waiting.map((rule) => ({ key: `w-${rule.id}`, sig: rule, make: () => row(rule, true) })),
        ...(rules.length ? [{ key: "head", sig: "", make: () => h("h2", { class: "rows-title" }, t("rules.in.force")) }] : []),
        ...rules.map((rule) => ({ key: rule.id, sig: [rule, ago(rule.created_at)], make: () => row(rule) }))] : rules.length ? rules.map((rule) => ({ key: rule.id, sig: [rule, ago(rule.created_at)], make: () => row(rule) }))
        : [{ key: "none", sig: "", make: () => empty("rule", t("rules.none"), t(app.state?.all_commands ? "rules.none.free" : "rules.none.text")) }])]);
    } catch (error) {
      if (!rules) failed(body, error, load);
    }
  }

  const decide = (rule, action, words) => (event) => act(event.currentTarget, async () => {
    await post(`rules/${rule.id}/${action}`);
    toast(t(words));
    load();
    app.refresh();
  });

  function row(rule, waiting = false) {
    const name = has(`tool.${rule.tool}`) ? t(`tool.${rule.tool}`, {}) : rule.tool;
    let value = rule.value;
    let places = null;
    if (rule.match === "tool") [value] = rule.value.split(":"); // the rest is a mark that says nothing to a person
    if (rule.match === "prefix") {
      try {
        const { argv, folder, workspace } = JSON.parse(rule.value);
        value = argv.map((part) => (/^[^\s"]+$/.test(part) ? part : JSON.stringify(part))).join(" ");
        const place = (path) => h("code", { class: "wrap" }, reveal(path, { strict: true }));
        places = [" ", t("rules.run.in"), " ", place(folder), folder !== workspace && [", ", t("rules.for.tasks"), " ", place(workspace)]];
      } catch { /* shown as it is */ }
    }
    return h("div", { class: "row-card" }, h("div", { class: "row-main" }, h("h2", null, rule.match === "tool" ? reveal(rule.tool.split("__").slice(1).join("__") || rule.tool, { strict: true }) : [name, " ", h("code", { class: "muted small" }, rule.tool)]),
      h("p", null, t(`rules.${rule.match}`), rule.match !== "any" && [" ", h("code", { class: "wrap" }, reveal(value, { strict: true })), places]),
      rule.void && h("p", { class: "small warn" }, t("rules.void")),
      h("p", { class: "small muted", title: fullTime(rule.created_at) }, t("rules.since", { when: ago(rule.created_at) }))),
    h("div", { class: "row-actions" }, waiting && button(t("rules.again"), { small: true, kind: "primary", "data-focus": "again", onclick: decide(rule, "confirm", "rules.confirmed") }),
      button(t("rules.remove"), { small: true, icon: "trash", "data-focus": "remove", onclick: decide(rule, waiting ? "drop" : "delete", "rules.removed") })));
  }

  load();
  let shown = Boolean(app.state?.all_commands);
  return { node, event: (event) => event.kind === "rule" && load(), update: () => {
    if (Boolean(app.state?.all_commands) === shown) return;
    shown = !shown;
    load();
  } };
}

// --- Programs -------------------------------------------------------------------------

export function programsScreen() {
  const { node, body } = page("programs");
  let items = null;
  const timer = setInterval(() => load(), 3000);

  async function load() {
    try {
      items = (await get("processes")).processes;
      sync(body, items.length ? items.map((item) => ({ key: item.id, sig: [item, ago(item.started_at)], make: () => row(item) }))
        : [{ key: "none", sig: "", make: () => empty("program", t("programs.none"), t("programs.none.text")) }]);
    } catch (error) {
      if (!items) failed(body, error, load);
    }
  }

  function row(item) {
    return h("div", { class: `row-card ${item.running ? "" : "dim"}` }, h("div", { class: "row-main" },
      h("h2", null, h("code", { class: "wrap" }, reveal(item.command, { strict: true, line: true }))),
      h("p", { class: "small" }, h("span", { class: `chip ${item.running ? "busy" : "quiet"}` }, item.running ? t("programs.running") : t("programs.ended", { code: item.exit_code ?? "?" })),
        h("span", { class: "muted" }, t("programs.started", { when: ago(item.started_at) })), item.task_title && h("a", { href: `#/tasks/${item.task_id}` }, line(item.task_title)))),
    h("div", { class: "row-actions" }, button(t("programs.output"), { small: true, "data-focus": "output", onclick: () => output(item) }),
      item.running && button(t("programs.stop"), { small: true, kind: "danger", icon: "stop", "data-focus": "stop", onclick: (event) => act(event.currentTarget, async () => {
        await post(`processes/${item.id}/stop`);
        toast(t("programs.stopped"));
        load();
        app.refresh();
      }) })));
  }

  function output(item) {
    dialog(t("programs.output"), () => {
      const box = h("div", null, spinner());
      const read = async () => {
        try {
          const { output: found } = await get(`processes/${item.id}`);
          put(box, found ? codeText(found) : h("p", { class: "muted" }, t("programs.no.output")));
        } catch (error) {
          put(box, h("p", { class: "problem" }, error.message));
        }
      };
      read();
      return h("div", { class: "dialog-body" }, h("p", null, h("code", { class: "wrap" }, reveal(item.command, { strict: true }))), box,
        h("div", { class: "actions" }, button(t("again"), { small: true, icon: "refresh", onclick: read })));
    }, { wide: true });
  }

  load();
  return { node, leave: () => clearInterval(timer) };
}

// --- Activity -------------------------------------------------------------------------

const KINDS = { all: "", actions: "tool_start,tool_end", decisions: "approval,rule", model: "llm_request,llm_reply,llm_error", signin: "auth", system: "system,task,schedule" };

export function activityScreen() {
  const verdict = h("p", { class: "verdict", role: "status" });
  const check = button(t("log.check"), { icon: "shield", onclick: () => act(check, async () => {
    const { intact, text: words } = await get("activity/verify");
    verdict.className = `verdict ${intact ? "good" : "bad"}`;
    put(verdict, icon(intact ? "check" : "alert"), words);
  }) });
  const { node, body } = page("log", check);
  const filter = { day: "", kind: "all" };
  const bar = h("div", { class: "filters" });
  const more = button(t("log.older"), { onclick: () => load(true) });
  more.hidden = true;
  body.before(verdict, bar);
  body.after(more);
  body.className = "log";
  let items = [];
  let before = null;

  async function load(older = false) {
    try {
      const data = await get(`activity?day=${filter.day}&kinds=${KINDS[filter.kind]}${older && before ? `&before=${before}` : ""}`);
      items = older ? [...items, ...data.items] : data.items;
      before = data.before;
      const days = data.days.length ? data.days : [data.day];
      put(bar, field(t("log.day"), select(days.map((day) => [day, day ? dayName(new Date(`${day}T12:00`).getTime() / 1000) : "-"]), data.day, (day) => { filter.day = day; load(); })),
        field(t("log.kind"), select(Object.keys(KINDS).map((kind) => [kind, t(`log.kind.${kind}`)]), filter.kind, (kind) => { filter.kind = kind; load(); })));
      more.hidden = !before;
      sync(body, items.length ? items.map((item) => ({ key: `${data.day}-${item.line}`, sig: "", make: () => row(item) }))
        : [{ key: "none", sig: "", make: () => empty("log", t("log.none"), "") }]);
    } catch (error) {
      failed(body, error, () => load());
    }
  }

  function row(item) {
    const words = item.fields;
    const said = [words.action, words.event, words.verdict, words.state, words.decision, words.status, words.tool, words.summary, words.error, words.reason, words.title, words.model]
      .filter((value) => typeof value === "string" && value).filter((value, index, all) => all.indexOf(value) === index);
    const details = h("details", { class: `log-row ${/error|failed|deny|denied/.test(said.join(" ")) || words.ok === false ? "bad" : ""}` },
      h("summary", null, h("time", null, String(item.time).slice(11, 19)), h("strong", null, has(`log.${item.kind}`) ? t(`log.${item.kind}`) : item.kind),
        h("span", { class: "log-text" }, reveal(said.slice(0, 4).join(", ").replaceAll("_", " "), { strict: true, line: true }))));
    details.addEventListener("toggle", () => {
      if (!details.open || details.children.length > 1) return;
      details.append(h("div", { class: "log-detail" }, codeText(item.detail.text), item.detail.length > item.detail.text.length && h("p", { class: "cut" }, t("log.cut")),
        item.task_id && h("a", { href: `#/tasks/${item.task_id}` }, t("log.open.task"))));
    });
    return details;
  }

  load();
  return { node };
}

