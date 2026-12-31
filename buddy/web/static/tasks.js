// The task list, one task as a conversation, starting a task, and everything that needs the user.

import { h, put, icon, button, line, reveal, codeText, sync, spinner, empty, act, toast, confirmBox, dialog, moreMenu,
  ago, duration, fullTime, shortPaths } from "./dom.js";
import { t, has } from "./strings.js";
import { get, post } from "./net.js";
import { markdown } from "./markdown.js";
import { approvalCard } from "./approval.js";
import { composer, dropArea, dropDraft, draftText, setDraft, fileSize } from "./composer.js";
import { feedFrame, messageNumber } from "./feed.js";
import { startedBy } from "./triggers.js";
import { buddyFace } from "./buddies.js";
import { filesDialog, lookInto, picture, save } from "./files.js";
import { takeOver } from "./hand.js";
import { field } from "./forms.js";
import { learnedLine } from "./learning.js";
import { app } from "./app.js";

const ENDED = ["done", "failed", "cancelled"];
const WAITING = ["waiting_approval", "waiting_input"];
const FOLD_ABOVE = 6;
const KEEP_SHOWN = 3;
const openSteps = new Set();
const openGroups = new Set();

// --- Screen: list and conversation ----------------------------------------------------

export function tasksScreen(args) {
  const list = taskList();
  const pane = h("div", { class: "pane" });
  const node = h("div", { class: "tasks-screen" }, list.node, pane);
  let view = null;
  const screen = {
    node,
    open([id, at]) {
      view?.leave?.();
      node.classList.toggle("has-task", Boolean(id));
      view = !id || id === "new" ? newTask() : conversation(id, messageNumber(at));
      list.select(id);
      put(pane, view.node);
      if (id === "new" || !id) view.focus?.();
    },
    update() {
      list.update();
      view?.update?.();
    },
    event: (event) => view?.event?.(event),
    tick() {
      list.update(true);
      view?.update?.();
    },
    leave: () => view?.leave?.(),
  };
  screen.open(args);
  return screen;
}

/** The task a pending approval belongs to in the list: its top-level ancestor. */
function rootOf(id, byId) {
  let task = byId.get(id);
  while (task?.parent_id && byId.has(task.parent_id)) task = byId.get(task.parent_id);
  return task?.id || id;
}

const LOOK = {
  queued: ["clock", "quiet"], running: ["", "busy"], waiting_approval: ["hand", "needs"], waiting_input: ["question", "needs"],
  waiting_children: ["branch", "busy"], done: ["check", "quiet"], failed: ["alert", "bad"], cancelled: ["close", "quiet"],
};

function stateMark(status) {
  const [name, look] = LOOK[status] || ["tasks", ""];
  return h("span", { class: `mark ${look}` }, name ? icon(name) : h("i", { class: "pulse" }));
}

function taskList() {
  let selected = null;
  let limit = 60;
  const search = h("input", { type: "search", placeholder: t("tasks.search"), "aria-label": t("tasks.search"), oninput: () => draw() });
  const body = h("div", { class: "list-body" });
  const older = button(t("tasks.show.older"), { kind: "quiet", small: true, onclick: () => { limit += 200; draw(); } });
  const clear = button(t("tasks.clear"), { icon: "trash", kind: "quiet", small: true, "data-focus": "clear", onclick: async () => {
    const before = Date.now() / 1000; // a task that ends while the question is open stays
    if (!(await confirmBox(t("tasks.clear.title"), t("tasks.clear.text"), t("delete")))) return;
    await act(clear, async () => {
      const { count } = await post("tasks/delete-finished", { before });
      toast(t("tasks.deleted", { n: count }));
      await app.refresh();
      if (selected && selected !== "new" && !app.state.tasks.some((task) => task.id === selected)) app.go("tasks");
    });
  } });
  const node = h("aside", { class: "list", "aria-label": t("tasks.title") },
    h("div", { class: "list-head" }, h("h1", null, t("tasks.title")),
      h("a", { class: "button primary small", href: "#/tasks/new" }, icon("plus"), h("span", null, t("tasks.new")))),
    h("label", { class: "search" }, icon("search"), search), body, older, clear);

  function row(task, needy, stamp) {
    const status = needy && !WAITING.includes(task.status) ? "waiting_approval" : task.status;
    const word = needy && !WAITING.includes(task.status) ? t("state.child")
      : task.cancel_requested && !ENDED.includes(task.status) ? t("state.cancelling") : t(`state.${task.status}`);
    return { key: task.id, sig: [task.title, status, word, task.id === selected, task.schedule_id, task.pinned, stamp],
      make: () => h("a", { class: "task-row", href: `#/tasks/${task.id}`, "aria-current": task.id === selected ? "true" : null,
        "data-focus": task.id, title: task.title }, stateMark(status),
      h("span", { class: "task-text" }, line(task.title, { class: "task-title" }),
        h("span", { class: "task-sub" }, h("span", { class: "word" }, word),
          h("span", null, ago(task.finished_at || task.created_at)), task.schedule_id && icon("clock", "tiny"), task.pinned && icon("pin", "tiny")))) };
  }

  function draw() {
    const { tasks, approvals } = app.state;
    const byId = new Map(tasks.map((task) => [task.id, task]));
    const needy = new Set(approvals.map((item) => rootOf(item.task_id, byId)));
    const words = search.value.toLowerCase().split(/\s+/).filter(Boolean);
    const roots = tasks.filter((task) => !task.parent_id && !task.group_id && words.every((word) => task.title.toLowerCase().includes(word)))
      .sort((a, b) => b.created_at - a.created_at);
    const groups = { needs: [], working: [], pinned: [], ended: [] };
    for (const task of roots) {
      if (needy.has(task.id) || WAITING.includes(task.status)) groups.needs.push(task);
      else if (!ENDED.includes(task.status)) groups.working.push(task);
      else if (task.pinned) groups.pinned.push(task);
      else groups.ended.push(task);
    }
    groups.ended.sort((a, b) => (b.finished_at || 0) - (a.finished_at || 0));
    const midnight = new Date().setHours(0, 0, 0, 0) / 1000;
    const shown = groups.ended.slice(0, limit);
    const items = [];
    const section = (key, title, members, isNeedy = false) => {
      if (!members.length) return;
      items.push({ key: `h-${key}`, sig: `${title}${members.length}`, make: () => h("h2", { class: isNeedy ? "needs" : "" }, title) });
      for (const task of members) items.push(row(task, isNeedy, ago(task.finished_at || task.created_at)));
    };
    section("needs", t("tasks.group.needs"), groups.needs, true);
    section("working", t("tasks.group.working"), groups.working);
    section("pinned", t("tasks.group.pinned"), groups.pinned);
    section("today", t("time.today"), shown.filter((task) => task.finished_at >= midnight));
    section("earlier", t("tasks.group.earlier"), shown.filter((task) => !(task.finished_at >= midnight)));
    if (!items.length) {
      items.push({ key: "none", sig: String(words.length > 0), make: () => h("div", { class: "list-none" },
        h("strong", null, t(words.length ? "tasks.no.match" : "tasks.none")), !words.length && h("span", null, t("tasks.none.text"))) });
    }
    sync(body, items);
    older.hidden = groups.ended.length <= limit;
    clear.hidden = !groups.ended.length || words.length > 0; // never beside a search: it deletes more than that shows
  }

  draw();
  return { node, update: draw, select(id) { selected = id; draw(); } };
}

// --- Starting a task --------------------------------------------------------------------

function newTask() {
  if (!app.state.ready) {
    return { node: h("div", { class: "new-task" }, empty("settings", t("new.not.ready"), t("new.not.ready.text"),
      h("a", { class: "button primary", href: "#/settings/model" }, t("new.open.settings")))) };
  }
  const folders = app.state.workspaces;
  const folder = h("select", { id: "new-folder", "aria-label": t("new.folder") }, shortPaths(folders).map((name, index) => h("option", { value: folders[index], title: folders[index] }, name)));
  const buddies = app.state.buddies || [];
  const buddy = buddies.length > 0 && h("select", { id: "new-buddy", "aria-label": t("new.buddy") }, h("option", { value: "" }, t("app")), buddies.map((one) => h("option", { value: one.id }, one.name)));
  const box = composer({ key: "new", big: true, placeholder: t("new.placeholder"), action: t("new.start"), folder: () => folder.value,
    changed: (some) => {
      folder.disabled = some; // the chosen files are in this folder already
      folder.title = some ? t("new.folder.files") : folder.value;
    },
    send: async (text, files, key) => {
      const { id } = await post("tasks", { prompt: text, workspace: folder.value, files, key, ...(buddy?.value ? { buddy: buddy.value } : {}) });
      await app.refresh();
      app.go(`tasks/${id}`);
    } });
  box.node.append(h("div", { class: `composer-foot ${buddy ? "two" : ""}` }, box.add, h("label", { for: "new-folder" }, icon("folder"), h("span", null, t("new.folder"))), folder, buddy, box.go));
  const example = (text) => h("button", { type: "button", class: "example", onclick: () => box.fill(text) }, text);
  const node = h("div", { class: "new-task" }, h("div", { class: "new-inner" }, h("h1", null, t("new.title")), box.node,
      h("p", { class: "hint" }, t(app.state.all_commands ? "new.hint.free" : "new.hint")),
      h("h2", null, t("new.examples")), h("div", { class: "examples" }, [1, 2, 3].map((n) => example(t(`new.example.${n}`))))));
  dropArea(node, () => box);
  return {
    node,
    focus: () => {
      if (!matchMedia("(min-width: 720px)").matches) return;
      requestAnimationFrame(() => {
        box.box.focus();
        box.box.setSelectionRange(box.box.value.length, box.box.value.length);
      });
    },
  };
}

// --- One task ------------------------------------------------------------------------

/** Put what changed into what is there. Returns null when pieces are missing and all of it is needed again. */
function merge(old, fresh) {
  if (!old || !fresh.partial) return fresh;
  const calls = new Map(old.calls.map((call) => [call.id, call]));
  for (const call of fresh.calls) calls.set(call.id, call);
  const texts = new Map(old.messages.map((message) => [message.seq, message]));
  for (const message of fresh.messages) texts.set(message.seq, message);
  const messages = fresh.order.map((seq) => texts.get(seq));
  if (calls.size !== fresh.call_count || messages.includes(undefined)) return null;
  return { ...fresh, messages, calls: [...calls.values()].sort((a, b) => a.message_seq - b.message_seq || a.position - b.position) };
}

/** ``goal``: the number of a message that a search led to. */
function conversation(id, goal = 0) {
  let data = null;
  let gone = false;
  let timer = 0;
  let loading = false;
  let missed = false;
  let left = false;
  const frame = feedFrame();
  const { node, head, feed, foot } = frame;
  let box = null;
  let how = ""; // what the box said last about the state of the task
  let asked = null; // the card that waits now
  dropArea(node, () => box || { node: foot, take() {} });
  put(feed, spinner());

  async function load() {
    clearTimeout(timer);
    timer = 0;
    if (loading) {
      missed = true;
      return;
    }
    loading = true;
    try {
      data = merge(data, await get(`tasks/${id}${data ? `?since=${data.seq}` : ""}`)) || await get(`tasks/${id}`);
      draw();
    } catch (error) {
      if ((error.code === "offline" || error.status >= 500) && !left) timer = setTimeout(load, 3000);
      if (error.code === "gone" || data === null) {
        gone = true;
        put(head);
        put(foot);
        put(feed, empty("alert", t("task.gone"), error.message, button(t("again"), { onclick: () => { gone = false; load(); } })));
      }
    } finally {
      loading = false;
      if (missed) {
        missed = false;
        soon();
      }
    }
  }
  const soon = () => { if (!timer) timer = setTimeout(load, 150); };

  function draw() {
    if (!data || gone) return;
    drawHead();
    drawFeed();
    drawFoot();
    frame.drawn();
    if (goal) {
      frame.reach(goal);
      goal = 0;
    }
  }

  function drawHead() {
    const { task, parent } = data;
    const active = !ENDED.includes(task.status);
    const facts = [t("task.steps", { n: data.calls.length }), t("task.time", { time: duration(task.active_seconds) })];
    const tokens = task.tokens_in + task.tokens_out;
    const sig = JSON.stringify([task.pinned, data.file_count, task.title, task.status, task.cancel_requested, parent, task.workspace, facts, tokens, ago(task.created_at), data.approvals.length]);
    if (head.sig === sig || head.querySelector(".menu:not([hidden])")) return; // an open menu stays, and the next look draws
    const held = head.contains(document.activeElement) ? document.activeElement.getAttribute("data-focus") : null;
    head.sig = sig;
    const needs = data.approvals.length > 0;
    put(head,
      h("a", { class: "icon-button phone-back", href: "#/tasks", "aria-label": t("back") }, icon("back")),
      h("div", { class: "task-head-text" },
        parent && h("a", { class: "crumb", href: `#/tasks/${parent.id}` }, t("task.agent"), " ", line(parent.title)),
        h("h1", null, line(task.title)),
        h("p", { class: "facts" },
          h("span", { class: `chip ${needs ? "needs" : (LOOK[task.status] || [])[1]}` },
            needs && !WAITING.includes(task.status) ? t("state.child") : task.cancel_requested && active ? t("state.cancelling") : t(`state.${task.status}`)),
          task.buddy && h("span", { class: "with-face" }, buddyFace(task.buddy, "small"), line(task.buddy.name)),
          h("span", { title: fullTime(task.created_at) }, ago(task.created_at)),
          task.schedule_id && h("span", null, t("task.schedule")),
          data.calls.length > 0 && facts.map((fact, index) => h("span", { class: index ? "extra" : "" }, fact)),
          tokens > 0 && h("span", { class: "extra" }, t("task.tokens", { n: tokens.toLocaleString("en-GB") })),
          h("span", { class: "path", title: task.workspace }, icon("folder"), reveal(shortPaths([task.workspace])[0], { strict: true })),
          data.file_count > 0 && h("button", { type: "button", class: "facts-link", "data-focus": "files", onclick: () => filesDialog(id) }, icon("file"), t("files.count", { n: data.file_count })))),
      active && button(t("task.cancel"), { small: true, icon: "close", "data-focus": "cancel", disabled: task.cancel_requested,
        onclick: (event) => act(event.currentTarget, async () => {
          await post(`tasks/${id}/cancel`);
          toast(t("task.cancelled"));
          soon();
        }) }),
      !active && !parent && button(t("delete"), { small: true, icon: "trash", "data-focus": "delete", onclick: async (event) => {
        const pressed = event.currentTarget;
        if (!(await confirmBox(t("task.delete.title"), t("task.delete.text"), t("delete")))) return;
        await act(pressed, async () => {
          const { count } = await post(`tasks/${id}/delete`);
          dropDraft(id);
          toast(t("tasks.deleted", { n: count }));
          await app.refresh();
          app.go("tasks");
        });
      } }),
      moreMenu(t("task.more"), [
        { label: t("task.rename"), icon: "edit", run: () => rename(task) },
        !parent && { label: t(task.pinned ? "task.unpin" : "task.pin"), icon: "pin", run: () => act(null, async () => {
          await post(`tasks/${id}/pin`, { on: !task.pinned });
          soon();
          app.refresh();
        }) },
        { label: t("files.title"), icon: "file", run: () => filesDialog(id) }]));
    if (held) head.querySelector(`[data-focus="${held}"]`)?.focus();
  }

  function rename(task) {
    dialog(t("task.rename"), (close) => {
      const name = h("input", { type: "text", value: task.title, maxlength: 200, required: true, autofocus: true, dir: "auto" });
      const go = button(t("save"), { kind: "primary", type: "submit" });
      return h("form", { class: "dialog-body", onsubmit: (event) => {
        event.preventDefault();
        act(go, async () => {
          await post(`tasks/${id}/title`, { title: name.value });
          close();
          soon();
          app.refresh();
        });
      } }, field(t("task.name"), name), h("div", { class: "actions end" }, button(t("cancel"), { onclick: close }), go));
    });
  }

  function drawFeed() {
    const { task, messages, calls, approvals, children } = data;
    const bySeq = new Map();
    for (const call of calls) {
      if (!bySeq.has(call.message_seq)) bySeq.set(call.message_seq, []);
      bySeq.get(call.message_seq).push(call);
    }
    const kids = new Map();
    for (const child of children) {
      if (!kids.has(child.parent_call_id)) kids.set(child.parent_call_id, []);
      kids.get(child.parent_call_id).push(child);
    }
    const items = [];
    let steps = null;
    const flush = () => {
      if (!steps) return;
      const group = steps;
      steps = null;
      items.push({ key: `s-${group.key}`, sig: "steps", make: () => h("div", { class: "steps" }), after: (box) => drawSteps(box, group, kids) });
    };
    for (const message of messages) {
      if (message.kind === "assistant") {
        if (message.text.trim()) {
          flush();
          items.push({ key: `m-${message.seq}`, sig: String(message.text.length), make: () => h("div", { class: "agent" }, markdown(message.text)) });
        }
        const mine = bySeq.get(message.seq) || [];
        if (mine.length) {
          steps ??= { key: message.seq, calls: [] };
          steps.calls.push(...mine);
        }
      } else {
        flush();
        if (message.kind === "user") {
          items.push({ key: `m-${message.seq}`, sig: "", make: () => said(message) });
        } else if (message.kind === "event") {
          items.push({ key: `m-${message.seq}`, sig: "", make: () => startedBy(message.text) });
        } else {
          items.push({ key: `m-${message.seq}`, sig: "", make: () => h("details", { class: "aside" },
            h("summary", null, t(message.kind === "summary" ? "task.summary" : "task.note")), markdown(message.text)) });
        }
      }
    }
    flush();
    if (task.status === "failed") {
      items.push({ key: "failed", sig: task.error || "", make: () => h("div", { class: "failed", role: "alert" }, icon("alert"),
        h("div", null, h("strong", null, t("task.failed")), h("p", { dir: "auto" }, reveal(task.error || t("error.unknown"))), h("p", { class: "muted" }, t("task.failed.hint")))) });
    }
    if (task.status === "cancelled") items.push({ key: "cancelled", sig: "", make: () => h("p", { class: "quiet-line" }, t("task.cancelled")) });
    if (task.status === "queued") {
      const text = t(app.state?.paused ? "task.queued.paused" : "task.queued");
      items.push({ key: "queued", sig: text, make: () => h("p", { class: "quiet-line" }, icon("clock"), text) });
    }
    if (task.status === "running") items.push({ key: "working", sig: "", make: () => h("p", { class: "working" }, h("i", { class: "dots" }), t("task.working")) });
    const urgent = task.status === "running";
    (data.pending || []).forEach((message, index, all) => {
      const when = t(`message.waits.${urgent ? "running" : task.status}`);
      const last = index === all.length - 1;
      items.push({ key: `p-${message.id}`, sig: [when, last, task.cancel_requested], make: () => said(message, h("div", { class: "waits" }, icon("clock"), h("span", null, when),
        last && urgent && !task.cancel_requested && button(t("message.read.now"), { small: true, "data-focus": "read-now", onclick: (event) => act(event.currentTarget, async () => {
          const { stopped } = await post(`tasks/${id}/interrupt`);
          toast(t(stopped ? "message.stopped" : "message.soon"));
          soon();
        }) }))) });
    });
    if (data.unanswered) {
      items.push({ key: "unanswered", sig: "", make: () => h("div", { class: "note-bar" }, icon("alert"), h("span", null, t("message.unanswered")),
        button(t("message.answer"), { small: true, "data-focus": "unanswered", onclick: (event) => act(event.currentTarget, async () => {
          await post(`tasks/${id}/answer`);
          soon();
          app.refresh();
        }) })) });
    }
    if (data.suggestions) items.push({ key: "learned", sig: String(data.suggestions), make: () => learnedLine(data.suggestions) });
    if (data.can_take_over) {
      items.push({ key: "hand", sig: "", make: () => h("div", { class: "note-bar" }, icon("globe"), h("span", null, t("hand.offer")),
        button(t("hand.offer.do"), { small: true, "data-focus": "hand", onclick: (event) => act(event.currentTarget, () => takeOver(id)) })) });
    }
    for (const item of approvals) {
      items.push({ key: `a-${item.id}`, sig: String(app.state?.paused), make: () => approvalCard(item, { showTask: item.task_id !== id }) });
    }
    sync(feed, items);
    items.forEach((item, index) => item.after?.(feed.children[index]));
  }

  /** What the user wrote, with its files. ``under`` stands below it, for example that it still waits. */
  const said = (message, under = null) => h("div", { class: `user ${under ? "pending" : ""}`, "aria-label": t("task.you"), role: "group" }, h("div", { dir: "auto" }, reveal(message.text)),
    message.files.length > 0 && h("ul", { class: "given" }, message.files.map((file) => h("li", null, h("button", { type: "button", onclick: () => lookInto(id, file) },
      icon(file.picture ? "picture" : "file"), line(file.name), h("small", null, fileSize(file.size)))))), under);

  function drawSteps(box, group, kids) {
    const quiet = (call) => ["done", "error", "denied"].includes(call.state);
    const folds = group.calls.length > FOLD_ABOVE;
    const key = `${id}-${group.key}`;
    const open = openGroups.has(key);
    const hidden = folds && !open ? group.calls.slice(0, -KEEP_SHOWN).filter(quiet) : [];
    const items = [];
    if (folds) {
      const count = group.calls.slice(0, -KEEP_SHOWN).filter(quiet);
      const bad = count.filter((call) => call.state !== "done").length;
      const label = open ? t("steps.fewer") : t(bad ? "steps.earlier.bad" : "steps.earlier", { n: count.length, bad });
      if (count.length) {
        items.push({ key: "fold", sig: label, make: () => h("button", { type: "button", class: "fold", "aria-expanded": String(open), "data-focus": "fold", onclick: () => {
          if (open) openGroups.delete(key);
          else openGroups.add(key);
          frame.follow(false);
          drawFeed();
        } }, icon(open ? "down" : "right"), label) });
      }
    }
    for (const call of group.calls) {
      if (hidden.includes(call)) continue;
      const mine = kids.get(call.id) || [];
      items.push({ key: call.id, sig: [call.state, call.summary, call.decision, call.allowed_by, call.result?.length, data.kept?.[call.id], mine.map((kid) => [kid.id, kid.status, kid.title])],
        make: () => stepLine(id, call, mine, data.task.workspace, data.kept?.[call.id]) });
    }
    sync(box, items);
  }

  /** One box for every state. While a card waits, what is written does not answer it, and that is said before sending. */
  function drawFoot() {
    const { task } = data;
    const card = data.approvals.find((item) => item.task_id === id);
    const now = ENDED.includes(task.status) ? "reply" : card ? "card" : "working";
    if (!box) {
      box = composer({ key: id, placeholder: "", action: t("task.send"), folder: () => data.task.workspace, send: async (text, files, key, way) => {
        await post(`tasks/${id}/reply`, { text, files, key, ...(way === "deny" ? { how: "deny", approval: asked } : {}) });
        frame.follow(true);
        soon();
        app.refresh();
      } });
      put(foot, box.node);
    }
    const next = `${now}-${card?.id || ""}`;
    if (how === next) return;
    how = next;
    asked = card?.id;
    box.say(t(`task.write.${now}`));
    put(box.extra, now === "card" && [h("p", null, t(card.sign_in ? "message.no.answer.login" : card.kind === "question" ? "message.no.answer.question" : "message.no.answer")),
      h("div", { class: "actions" }, button(t("message.instead"), { small: true, onclick: () => box.submit("deny") }), button(t("message.later"), { small: true, kind: "quiet", onclick: () => box.submit() }))]);
    box.grow();
  }

  load();
  return {
    node,
    event: (event) => {
      // Approvals of subtasks show here too, so any task event below this one matters.
      if (event.task_id === id || event.kind === "approval" || data?.children.some((child) => child.id === event.task_id)) soon();
    },
    update: () => draw(),
    leave: () => {
      left = true;
      clearTimeout(timer);
      frame.leave();
    },
  };
}

// --- One step -------------------------------------------------------------------------

const STEP_ICONS = [
  [/_document$/, "file"],   [/^(read_file|write_file|edit_file)$/, "file"], [/^(list_folder|move_path|delete_path)$/, "folder"], [/^search/, "search"],
  [/(command|process)/, "program"], [/^ask_user$/, "question"], [/^report_progress$/, "tasks"], [/note/, "note"], [/subtasks/, "branch"],
  [/schedule/, "clock"], [/skill/, "skill"], [/^browser/, "globe"], [/^desktop/, "screen"],
];

function stepWords(call) {
  if (call.summary && call.tool !== "report_progress") return call.summary;
  let args = {};
  try {
    args = JSON.parse(call.arguments.text) || {};
  } catch { /* cut short or not valid */ }
  const values = Object.fromEntries(Object.entries(args).map(([name, value]) => [name, String(value).slice(0, 200)]));
  const key = `tool.${call.tool}`;
  return has(key) ? t(key, values) : t("tool.other", { tool: call.tool });
}

/** A long line is cut at its end, where the file name is. So paths in it start from the folder of the task. */
const fromFolder = (words, folder) => (words.length > 60 && folder.length > 3 ? words.replaceAll(`${folder}\\`, "") : words);

function stepLine(taskId, call, children, folder, kept) {
  const words = stepWords(call);
  const took = call.started_at && call.finished_at ? call.finished_at - call.started_at : 0;
  const note = has(`step.${call.state}`) && call.state !== "done" ? t(`step.${call.state}`) : took >= 1 ? duration(took) : "";
  const body = h("div", { class: "step-body", hidden: true });
  const toggle = h("button", { type: "button", class: `step ${call.state}`, "aria-expanded": "false", "data-focus": `step-${call.id}`, onclick: () => {
    if (openSteps.has(call.id)) openSteps.delete(call.id);
    else openSteps.add(call.id);
    draw();
  } }, icon((STEP_ICONS.find(([test]) => test.test(call.tool)) || [0, "tool"])[1]),
  h("span", { class: "step-text", dir: "auto", title: words }, reveal(fromFolder(words, folder), { line: true, strict: true })),
  note && h("span", { class: "step-note" }, call.state === "running" && h("i", { class: "dots" }), note), icon("right", "chevron"));
  function draw() {
    const open = openSteps.has(call.id);
    toggle.setAttribute("aria-expanded", String(open));
    body.hidden = !open;
    if (open && !body.firstChild) fillStep(body, taskId, call, kept);
  }
  draw();
  const decision = call.decision;
  return h("div", { class: "step-wrap" }, toggle,
    decision && h("p", { class: "step-decision" }, t(`step.you.${decision.status}`),
      decision.answer && h("span", { dir: "auto" }, decision.status === "denied" ? `. ${t("step.reason")} ` : " ", reveal(decision.answer))),
    call.allowed_by === "all_commands" && h("p", { class: "step-decision" }, t("step.all.commands")),
    children.length > 0 && h("div", { class: "kids" }, children.map((child) => h("a", { href: `#/tasks/${child.id}` }, stateMark(child.status), line(child.title), h("span", { class: "muted" }, t(`state.${child.status}`))))),
    body);
}

/** The pictures and the whole output that Buddy kept for a step. */
function keptParts(taskId, call, kept) {
  const place = `tasks/${taskId}/calls/${call.id}`;
  const shots = Array.from({ length: kept?.pictures || 0 }, (_, index) => {
    const name = t("step.picture", { n: index + 1 });
    const spot = h("div", { class: "step-picture" }, button(name, { small: true, icon: "picture", onclick: (event) => act(event.currentTarget, async () => {
      const shown = await picture(`${place}/images/${index}`, name);
      put(spot, h("button", { type: "button", class: "thumb", "aria-label": t("step.picture.large"), onclick: () => dialog(name, () => h("div", { class: "dialog-body" }, big(shown)), { wide: true }) }, shown),
        button(t("files.download"), { small: true, kind: "quiet", onclick: (pressed) => act(pressed.currentTarget, () => save(`${place}/images/${index}`, `picture-${call.id}-${index + 1}.png`)) }));
    }) }));
    return spot;
  });
  const big = (canvas) => {
    const copy = h("canvas", { width: canvas.width, height: canvas.height, class: "shown-picture", role: "img", "aria-label": canvas.getAttribute("aria-label") });
    copy.getContext("2d").drawImage(canvas, 0, 0);
    return copy;
  };
  return [shots, kept?.output && h("div", { class: "actions" },
    button(t("step.output"), { small: true, icon: "log", onclick: (event) => act(event.currentTarget, async () => {
      const { text, cut } = await get(`${place}/output`);
      dialog(t("step.output"), () => h("div", { class: "dialog-body" }, codeText(text), cut && h("p", { class: "cut" }, t("files.cut"))), { wide: true });
    }) }),
    button(t("files.download"), { small: true, kind: "quiet", onclick: (event) => act(event.currentTarget, () => save(`${place}/output?save=1`, `output-${call.id}.txt`)) }))];
}

async function fillStep(body, taskId, call, kept, all = false) {
  const part = (title, piece) => {
    if (!piece || piece.length === 0) return h("div", null, h("h4", null, title), h("p", { class: "muted" }, t("step.no.result")));
    const cut = piece.length > piece.text.length;
    return h("div", null, h("h4", null, title), codeText(piece.text),
      cut && h("p", { class: "cut" }, t("step.partial", { shown: piece.text.length.toLocaleString("en-GB"), n: piece.length.toLocaleString("en-GB") }), " ",
        !all && button(t("step.more", { n: piece.length.toLocaleString("en-GB") }), { small: true, kind: "quiet", onclick: () => fillStep(body, taskId, call, kept, true) })));
  };
  if (!body.firstChild) put(body, spinner());
  try {
    const full = await get(`tasks/${taskId}/calls/${call.id}${all ? "?all=1" : ""}`);
    put(body, h("p", { class: "tool-name" }, h("code", null, call.tool)),
      full.arguments?.text.trim() !== "{}" && part(t("step.asked"), pretty(full.arguments)), part(t("step.result"), full.result), keptParts(taskId, call, kept));
  } catch (error) {
    put(body, h("p", { class: "problem" }, error.message), button(t("again"), { small: true, onclick: () => fillStep(body, taskId, call, kept, all) }));
  }
}

function pretty(piece) {
  if (piece.length > piece.text.length) return piece;
  try {
    const value = JSON.parse(piece.text);
    const text = value && typeof value === "object" && !Array.isArray(value)
      ? Object.entries(value).map(([name, item]) => `${name}: ${typeof item === "string" ? item : JSON.stringify(item, null, 2)}`).join("\n")
      : piece.text;
    return { text, length: text.length };
  } catch {
    return piece;
  }
}

// --- Everything that needs the user ----------------------------------------------------

export function needsScreen() {
  const list = h("div", { class: "cards" });
  const node = h("div", { class: "page narrow" }, h("header", { class: "page-head" }, h("h1", null, t("needs.title"))), list);
  const update = () => sync(list, app.state.approvals.length
    ? app.state.approvals.map((item) => ({ key: item.id, sig: String(app.state.paused), make: () => approvalCard(item, { showTask: true }) }))
    : [{ key: "none", sig: "", make: () => empty("check", t("needs.none"), t("needs.none.text")) }]);
  update();
  return { node, update };
}

/** Open the message box with a first few words in it. Something already typed there is kept. */
export function startWith(text) {
  const typed = draftText("new");
  if (!typed.startsWith(text)) setDraft("new", text + typed);
  app.go("tasks/new");
}

export { stateMark, stepLine };
