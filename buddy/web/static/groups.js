// Groups: the user and two to six Buddies in one conversation. It works like a task with several speakers.

import { h, put, icon, button, line, reveal, sync, spinner, empty, act, toast, dialog, confirmBox, moreMenu, ago, fullTime, shortPaths } from "./dom.js";
import { t } from "./strings.js";
import { get, post, randomName } from "./net.js";
import { field, saveForm, select, text, toggle } from "./forms.js";
import { markdown } from "./markdown.js";
import { approvalCard } from "./approval.js";
import { composer, dropArea, dropDraft, fileSize } from "./composer.js";
import { feedFrame, messageNumber } from "./feed.js";
import { filesDialog, lookInto } from "./files.js";
import { stepLine } from "./tasks.js";
import { startedBy } from "./triggers.js";
import { buddyFace, listed, names, schedulesOff } from "./buddies.js";
import { mentions, mentioned } from "./mention.js";
import { app } from "./app.js";

const LEAST = 2;
const MOST = 6;
const openSteps = new Set(); // messages whose steps are unfolded

// --- Screen: list and chat --------------------------------------------------------------

export function groupsScreen(args) {
  const list = groupList();
  const pane = h("div", { class: "pane" });
  const node = h("div", { class: "tasks-screen" }, list.node, pane);
  let view = null;
  const screen = {
    node,
    open([id, at]) {
      view?.leave?.();
      node.classList.toggle("has-task", Boolean(id));
      view = id ? chat(id, messageNumber(at)) : { node: empty("group", t("groups.pick"), t("groups.lead.text")) };
      list.select(id);
      put(pane, view.node);
    },
    event(event) {
      if (["group", "approval", "buddy", "task", "schedule"].includes(event.kind)) list.soon();
      view?.event?.(event);
    },
    update: () => view?.update?.(),
    tick() {
      list.draw();
      view?.update?.();
    },
    leave() {
      list.leave();
      view?.leave?.();
    },
  };
  screen.open(args);
  return screen;
}

const stateOf = (group) => (group.needs ? "needs" : group.state === "active" ? (group.working ? "working" : "idle") : group.state);
const CHIPS = { needs: "needs", limit: "needs", short: "needs", working: "busy", stopped: "quiet", idle: "quiet" };

function faces(members, most = 3) {
  return h("span", { class: "face-stack", "aria-hidden": "true" }, members.slice(0, most).map((member) => buddyFace(member, "small")), members.length > most && h("b", null, `+${members.length - most}`));
}

function groupList() {
  let groups = null;
  let selected = null;
  let timer = 0;
  let left = false;
  const search = h("input", { type: "search", placeholder: t("groups.search"), "aria-label": t("groups.search"), oninput: () => draw() });
  const body = h("div", { class: "list-body" }, spinner());
  const node = h("aside", { class: "list", "aria-label": t("groups.title") },
    h("div", { class: "list-head" }, h("h1", null, t("groups.title")), h("a", { class: "button small", href: "#/buddies" }, t("buddies.title")),
      button(t("groups.new"), { kind: "primary", small: true, icon: "plus", onclick: () => newGroup() })),
    h("label", { class: "search" }, icon("search"), search), body);

  async function load() {
    clearTimeout(timer);
    timer = 0;
    try {
      groups = (await get("groups")).groups;
      draw();
    } catch (error) {
      if (!groups && !left) put(body, empty("alert", error.message, "", button(t("again"), { onclick: load })));
    }
  }

  function row(group) {
    const state = stateOf(group);
    const last = group.last;
    const from = last?.schedule ? t("groups.by.schedule") : last?.from; // the name of a schedule could look like that of a Buddy
    const words = last ? `${from ? `${from}: ` : ""}${last.text}` : t("groups.no.messages");
    return { key: group.id, sig: [group, group.id === selected, ago(group.updated_at)], make: () => h("a", { class: "task-row group-row", href: `#/groups/${group.id}`, "aria-current": group.id === selected ? "true" : null, "data-focus": group.id, title: group.title },
      h("span", { class: "task-text" }, h("span", { class: "group-top" }, line(group.title, { class: "task-title" }), faces(group.members)),
        h("span", { class: "task-sub" }, ["limit", "stopped", "short"].includes(state) && h("span", { class: "word" }, t(`groups.state.${state}`)), line(words, { class: "group-last" }), h("span", null, ago(group.updated_at))))) };
  }

  function draw() {
    if (!groups) return;
    const words = search.value.toLowerCase().split(/\s+/).filter(Boolean);
    const found = groups.filter((group) => words.every((word) => group.title.toLowerCase().includes(word))).sort((a, b) => b.updated_at - a.updated_at);
    const items = [];
    const section = (key, title, members) => {
      if (!members.length) return;
      items.push({ key: `h-${key}`, sig: title, make: () => h("h2", { class: key === "needs" ? "needs" : "" }, title) }, ...members.map(row));
    };
    const needs = (group) => ["needs", "limit"].includes(stateOf(group));
    section("needs", t("tasks.group.needs"), found.filter(needs));
    section("working", t("tasks.group.working"), found.filter((group) => stateOf(group) === "working"));
    section("earlier", t("tasks.group.earlier"), found.filter((group) => !needs(group) && stateOf(group) !== "working"));
    sync(body, items.length ? items : [{ key: "none", sig: String(words.length > 0), make: () => h("div", { class: "list-none" }, h("strong", null, t(words.length ? "groups.no.match" : "groups.none")), !words.length && h("span", null, t("groups.none.text"))) }]);
  }

  load();
  return { node, draw, soon: () => { if (!timer && !left) timer = setTimeout(load, 200); }, select(id) { selected = id; draw(); }, leave() { left = true; clearTimeout(timer); } };
}

/** The dialog for a new group, or the page of the Buddies when there are too few of them. */
async function newGroup() {
  const found = await act(null, () => get("buddies"));
  if (!found) return;
  if (found.buddies.length >= LEAST) groupEditor(null, found.buddies);
  else {
    toast(t("groups.need.buddies"));
    app.go("buddies");
  }
}

/** Members, lead, folder and limits. ``group`` is null for a new one. ``typed`` as in the editor for a Buddy. */
function groupEditor(group, buddies, done, typed = null) {
  const base = typed?.base || (group ? { members: group.members.map((member) => member.id), lead: group.members.find((member) => member.lead)?.id || "", handover: group.handover, message_limit: group.message_limit, token_limit: group.token_limit }
    : { members: [], lead: "", handover: true, message_limit: 20, token_limit: 500000 });
  const form = typed?.form || structuredClone(base);
  const key = randomName();
  let changed = Boolean(typed);
  const mayClose = async () => !changed || confirmBox(t("notes.discard.title"), t("groups.discard.text"), t("notes.discard"));
  dialog(t(group ? "groups.members" : "groups.new"), (close, leave) => {
    const title = text("", () => { changed = true; }, { maxlength: 200, spellcheck: "true", autofocus: !group });
    const folders = app.state.workspaces;
    const folder = select(shortPaths(folders).map((name, index) => [folders[index], name]), folders[0], () => {});
    const people = h("ul", { class: "people" });
    const problem = h("p", { class: "problem", role: "alert" });
    const go = button(t("save"), { kind: "primary", type: "submit" });
    function draw(focus) {
      const { members } = form;
      if (!members.includes(form.lead)) form.lead = members[0] || "";
      put(people, buddies.map((buddy) => h("li", null, h("label", null, h("input", { type: "checkbox", checked: members.includes(buddy.id), disabled: members.length >= MOST && !members.includes(buddy.id), "data-focus": `in-${buddy.id}`, onchange: (event) => {
        form.members = event.target.checked ? [...members, buddy.id] : members.filter((one) => one !== buddy.id);
        changed = true;
        draw(`in-${buddy.id}`);
      } }), buddyFace(buddy, "small"), line(buddy.name)), members.includes(buddy.id) && h("label", { class: "leads" }, h("input", { type: "radio", name: "lead", checked: form.lead === buddy.id, onchange: () => {
        form.lead = buddy.id;
        changed = true;
      } }), t("groups.leads")))));
      go.disabled = members.length < LEAST;
      if (focus) people.querySelector(`[data-focus="${focus}"]`)?.focus();
    }
    const number = (name, min, max, step) => h("input", { type: "number", min, max, step, required: true, value: form[name], oninput: (event) => {
      form[name] = Number(event.target.value);
      changed = true;
    } });
    draw();
    return h("form", { class: "dialog-body", onsubmit: (event) => {
      event.preventDefault();
      act(go, async () => {
        const saved = group ? await saveForm(`groups/${group.id}`, form, base, (now, mixed) => {
          close();
          groupEditor(group, buddies, done, { base: now, form: mixed });
        }) : await post("groups", { ...form, title: title.value.trim(), workspace: folder.value, key });
        if (!saved) return;
        close();
        if (group) done();
        else app.go(`groups/${saved.id}`);
      }, (error) => put(problem, error.message)).then(() => { go.disabled = form.members.length < LEAST; });
    } }, typed && h("p", { class: "ask-warning", role: "alert" }, icon("alert"), h("span", null, t("form.newer"))),
    !group && h("div", { class: "pair" }, field(t("groups.name"), title, t("groups.name.hint")), field(t("new.folder"), folder)),
    h("fieldset", { class: "cans" }, h("legend", null, t("groups.members")), h("p", { class: "hint" }, t("groups.members.hint")), people),
    toggle(t("groups.handover"), form.handover, (on) => {
      form.handover = on;
      changed = true;
    }, t("groups.handover.hint")),
    h("details", null, h("summary", null, t("groups.limits")), h("p", { class: "hint" }, t("groups.limits.hint")), h("div", { class: "pair" },
      field(t("groups.limits.messages"), number("message_limit", 1, 100, 1)), field(t("groups.limits.tokens"), number("token_limit", 1000, 100000000, 1000)))),
    problem, h("div", { class: "actions end" }, button(t("cancel"), { onclick: leave }), go));
  }, { mayClose });
}

// --- One group ----------------------------------------------------------------------------

/** ``goal``: the number of a message that a search led to. */
function chat(id, goal = 0) {
  let data = null;
  let timer = 0;
  let loading = false;
  let missed = false;
  let left = false;
  const frame = feedFrame();
  const { node, head, feed, foot } = frame;
  const narrow = matchMedia("(max-width: 719px)");
  const steps = new Map(); // the steps of a message, once they were asked for
  let box = null;
  let goes = null;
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
      const last = data?.messages.at(-1)?.n;
      const fresh = await get(`groups/${id}${last ? `?after=${last}` : ""}`);
      data = last ? { ...fresh, former: { ...data.former, ...fresh.former }, messages: [...data.messages, ...fresh.messages.filter((message) => message.n > last)] } : fresh;
      if (last && fresh.more) missed = true; // this window was away for long, and the newest are still to come
      draw();
    } catch (error) {
      if ((error.code === "offline" || error.status >= 500) && !left) timer = setTimeout(load, 3000);
      if (error.code === "gone" || !data) {
        data = null;
        put(head);
        put(foot);
        box = null;
        put(feed, empty("alert", t("groups.gone"), error.message, button(t("again"), { onclick: load })));
      }
    } finally {
      loading = false;
      if (missed) {
        missed = false;
        soon();
      }
    }
  }
  const soon = () => { if (!timer && !left) timer = setTimeout(load, 200); };
  const buddy = (key) => data.group.members.find((member) => member.id === key) || data.former[key] || { name: t("groups.former"), colour: "grey" };

  function draw() {
    if (!data) return;
    drawHead();
    drawFeed();
    drawFoot();
    frame.drawn();
    if (goal) reach();
  }

  /** The message may be older than what is shown, so the older ones are read first. */
  async function reach() {
    const wanted = goal;
    goal = 0;
    try {
      for (let top = Infinity; data.messages[0]?.n > wanted && data.messages[0].n < top && !left;) {
        top = data.messages[0].n;
        await older();
      }
      if (!left) frame.reach(wanted);
    } catch { /* the chat is there, and its button for older messages tries again */ }
  }

  const change = () => act(null, () => get("buddies")).then((found) => found && data && groupEditor(data.group, found.buddies, soon));

  function drawHead() {
    const { group } = data;
    const state = stateOf({ ...group, needs: data.approvals.length, working: group.members.some((member) => member.state !== "idle") });
    const busy = ["needs", "working"].includes(state) && group.state === "active";
    const sig = JSON.stringify([group.title, state, group.workspace, group.tokens, group.file_count, group.members.map(({ id: key, name, colour, lead }) => [key, name, colour, lead])]);
    if (head.sig === sig || head.querySelector(".menu:not([hidden])")) return;
    const held = head.contains(document.activeElement) ? document.activeElement.getAttribute("data-focus") : null;
    head.sig = sig;
    put(head, h("a", { class: "icon-button phone-back", href: "#/groups", "aria-label": t("back") }, icon("back")),
      h("div", { class: "task-head-text" }, h("h1", null, line(group.title)), h("p", { class: "facts" }, h("span", { class: `chip ${CHIPS[state]}` }, t(`groups.state.${state}`)),
        h("button", { type: "button", class: "facts-link", "data-focus": "members", title: names(group.members), onclick: change }, faces(group.members, MOST), t("groups.count", { n: group.members.length })),
        group.file_count > 0 && h("button", { type: "button", class: "facts-link", "data-focus": "files", onclick: () => filesDialog(id, "groups") }, icon("file"), t("files.count", { n: group.file_count })),
        group.tokens > 0 && h("span", { class: "extra", title: t("groups.tokens.since") }, t("task.tokens", { n: group.tokens.toLocaleString("en-GB") })),
        h("span", { class: "path", title: group.workspace }, icon("folder"), reveal(shortPaths([group.workspace])[0], { strict: true })))),
      busy && button(t("groups.stop"), { small: true, icon: "stop", "data-focus": "stop", onclick: (event) => act(event.currentTarget, async () => {
        await post(`groups/${id}/stop`);
        toast(t("groups.stopped"));
        soon();
      }) }),
      moreMenu(t("task.more"), [{ label: t("task.rename"), icon: "edit", run: rename }, { label: t("groups.members"), icon: "group", run: change }, { label: t("files.title"), icon: "file", run: () => filesDialog(id, "groups") }, { label: t("delete"), icon: "trash", run: remove }]));
    if (held) head.querySelector(`[data-focus="${held}"]`)?.focus();
  }

  function rename() {
    dialog(t("task.rename"), (close) => {
      const name = text(data.group.title, () => {}, { maxlength: 200, required: true, autofocus: true, dir: "auto", spellcheck: "true" });
      const go = button(t("save"), { kind: "primary", type: "submit" });
      return h("form", { class: "dialog-body", onsubmit: (event) => {
        event.preventDefault();
        act(go, async () => {
          await post(`groups/${id}/title`, { title: name.value });
          close();
          soon();
        });
      } }, field(t("task.name"), name), h("div", { class: "actions end" }, button(t("cancel"), { onclick: close }), go));
    });
  }

  async function remove() {
    const yes = await new Promise((resolve) => {
      const node = dialog(t("groups.delete.title"), (close) => h("div", { class: "dialog-body" }, h("p", null, t("groups.delete.text")), schedulesOff(data.group.schedules),
        h("div", { class: "actions end" }, button(t("cancel"), { autofocus: true, onclick: close }), button(t("delete"), { kind: "danger", onclick: () => { resolve(true); close(); } }))));
      node.addEventListener("close", () => resolve(false));
    });
    if (!yes) return;
    await act(null, async () => {
      await post(`groups/${id}/delete`, { version: data.group.version });
      dropDraft(`g-${id}`);
      app.go("groups");
    });
  }

  function drawFeed() {
    const { group, messages, approvals } = data;
    const items = messages[0]?.n > 1 ? [{ key: "older", sig: messages[0].n, make: () => button(t("groups.older"), { kind: "quiet", small: true, "data-focus": "older", onclick: (event) => act(event.currentTarget, older) }) }] : [];
    items.push(...messages.map((message) => (["user", "schedule"].includes(message.from) ? { key: `m-${message.n}`, sig: "", make: () => said(message) }
      : message.from === "system" ? { key: `m-${message.n}`, sig: "", make: () => h("p", { class: "quiet-line" }, icon("alert"), h("span", null, reveal(message.text))) }
      : { key: `m-${message.n}`, sig: [buddy(message.from), message.steps], make: () => spoken(message), after: (place) => drawSteps(place.querySelector(".steps"), message) })));
    if (!messages.length) items.push({ key: "none", sig: "", make: () => h("p", { class: "quiet-line" }, t("groups.start")) });
    // A card names the Buddy from the user's own list. The model has no say in it.
    for (const item of approvals) items.push({ key: `a-${item.id}`, sig: String(app.state?.paused), make: () => approvalCard(item) });
    const active = group.members.filter((member) => !["idle", "card", "question"].includes(member.state));
    if (active.length && group.state === "active") items.push({ key: "working", sig: [active, narrow.matches], make: () => working(active) });
    if (group.state === "limit") {
      items.push({ key: "limit", sig: group.limit, make: () => h("div", { class: "note-bar", role: "status" }, icon("hand"), h("span", null, t(`groups.limit.${group.limit.kind}`, { n: group.limit.n.toLocaleString("en-GB") })),
        h("div", { class: "actions" }, button(t("groups.go.on"), { small: true, kind: "primary", "data-focus": "go-on", onclick: (event) => send(event, "continue") }), button(t("groups.stop.here"), { small: true, onclick: (event) => send(event, "stop") }))) });
    }
    if (group.state === "stopped") items.push({ key: "stopped", sig: "", make: () => h("p", { class: "quiet-line" }, t("groups.stopped.line")) });
    if (group.state === "short") items.push({ key: "short", sig: "", make: () => h("div", { class: "note-bar" }, icon("group"), h("span", null, t("groups.short")), button(t("groups.members"), { small: true, onclick: change })) });
    sync(feed, items);
    items.forEach((item, index) => item.after?.(feed.children[index]));
  }

  async function older() {
    const found = await get(`groups/${id}?before=${data.messages[0].n}`);
    frame.follow(false);
    data = { ...data, former: { ...data.former, ...found.former }, messages: [...found.messages, ...data.messages] };
    draw();
  }

  const send = (event, what) => act(event.currentTarget, async () => {
    await post(`groups/${id}/${what}`);
    soon();
  });

  const toWords = (message) => (message.to.length > 1 && message.to.length === data.group.members.length - 1 ? t("groups.to.all") : message.to.length ? t("groups.to", { names: names(message.to.map(buddy)) }) : "");

  const given = (message) => message.files?.length > 0 && h("ul", { class: "given" }, message.files.map((file) => h("li", null, h("button", { type: "button", onclick: () => lookInto(id, file, "groups") },
    icon(file.picture ? "picture" : "file"), line(file.name), h("small", null, fileSize(file.size))))));

  const said = (message) => h("div", { class: "user", role: "group", "aria-label": t("task.you"), title: fullTime(message.at) },
    message.from === "schedule" && h("p", { class: "small muted with-face" }, icon("clock"), h("span", null, t("groups.by.schedule"), " ", line(message.name))), h("div", { dir: "auto" }, reveal(message.text)), given(message), message.event && startedBy(message.event));

  function spoken(message) {
    const who = buddy(message.from);
    const to = toWords(message);
    return h("section", { class: "spoken", "aria-label": who.name }, h("header", null, buddyFace(who, "small"), h("strong", null, line(who.name)), to && h("span", { class: "to" }, to), h("time", { title: fullTime(message.at) }, ago(message.at))),
      message.text.trim() && h("div", { class: "agent" }, markdown(message.text)), given(message), h("div", { class: "steps" }));
  }

  /** One quiet line under a message, which opens to the same step lines that a task has. */
  function drawSteps(place, message) {
    const { count = 0, bad = 0 } = message.steps || {};
    if (!count) {
      place.hidden = true;
      return;
    }
    const key = `${id}-${message.n}`;
    const open = openSteps.has(key);
    const label = t(bad ? "groups.steps.bad" : "groups.steps", { n: count, bad });
    const found = steps.get(message.n);
    const items = [{ key: "fold", sig: [label, open], make: () => h("button", { type: "button", class: "fold", "aria-expanded": String(open), "data-focus": "fold", onclick: () => {
      if (open) openSteps.delete(key);
      else openSteps.add(key);
      frame.follow(false);
      drawFeed();
    } }, icon(open ? "down" : "right"), label) }];
    if (open && !found) {
      items.push({ key: "wait", sig: "", make: () => spinner() });
      get(`groups/${id}/messages/${message.n}/steps`).then((loaded) => {
        steps.set(message.n, loaded);
        if (data) drawFeed();
      }).catch((error) => {
        openSteps.delete(key);
        toast(error.message, "bad");
        if (data) drawFeed();
      });
    }
    if (open && found) for (const call of found.calls) items.push({ key: call.id, sig: [call.state, call.summary], make: () => stepLine(found.task_id, call, [], data.group.workspace, found.kept?.[call.id]) });
    sync(place, items);
  }

  const doing = ({ name, state, step, waits_for: others }) => (state === "asked" ? t("groups.waits.for", { name, other: listed(others) }) : state === "working" && step ? `${name}: ${step}`
    : t(`groups.member.${state}`, { name }));

  /** Who is at work now. On a phone several of them share one line, which opens. */
  function working(active) {
    const lines = active.map((member) => h("p", { class: "working" }, buddyFace(member, "small"), member.state === "working" && h("i", { class: "dots" }), h("span", { class: "step-text", title: doing(member) }, reveal(doing(member), { line: true, strict: true }))));
    if (!narrow.matches || active.length < 2) return h("div", { class: "at-work" }, lines);
    const busy = active.filter((member) => ["working", "subtasks"].includes(member.state));
    return h("details", { class: "at-work" }, h("summary", null, busy.length > 0 && h("i", { class: "dots" }), busy.length ? t("groups.working", { names: names(busy), n: busy.length }) : t("groups.waiting", { n: active.length })), lines);
  }

  function drawFoot() {
    if (!box) {
      box = composer({ key: `g-${id}`, most: 50000, placeholder: t("groups.write"), action: t("task.send"), folder: () => data.group.workspace, send: async (words, files, key) => {
        await post(`groups/${id}/say`, { text: words, files, key });
        frame.follow(true);
        soon();
      } });
      goes = h("p", { class: "goes-to", role: "status" });
      const pick = mentions(box, () => data?.group.members || [], drawGoes);
      box.box.addEventListener("input", drawGoes);
      put(foot, pick, box.node, goes);
    }
    drawGoes();
  }

  function drawGoes() {
    const { members } = data.group;
    const found = mentioned(box.box.value, members);
    const lead = members.find((member) => member.lead);
    const words = found === "everyone" ? t("groups.goes.all") : found.length ? t("groups.goes", { names: names(found) }) : lead ? t("groups.goes.lead", { name: lead.name }) : "";
    const more = data.approvals.length && box.box.value.trim() ? ` ${t("message.no.answer")}` : "";
    if (goes.textContent !== words + more) goes.textContent = words + more;
  }

  narrow.addEventListener?.("change", draw);
  load();
  return { node, update: draw, event: (event) => {
    if (event.payload?.group_id === id || event.kind === "approval" || data?.group.members.some((member) => member.task_id === event.task_id)) soon();
  }, leave() {
    left = true;
    clearTimeout(timer);
    narrow.removeEventListener?.("change", draw);
    frame.leave();
  } };
}
