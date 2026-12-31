// Schedules: what starts by itself, and when.

import { h, put, icon, button, iconButton, line, sync, spinner, empty, act, toast, dialog, confirmBox, dayAndTime, ago, shortPaths } from "./dom.js";
import { t } from "./strings.js";
import { get, post, randomName } from "./net.js";
import { deleteSeen, field, saveForm, select, text } from "./forms.js";
import { stateMark } from "./tasks.js";
import { buddyFace } from "./buddies.js";
import { changeFields, triggerRow } from "./triggers.js";
import { app } from "./app.js";

const UNITS = [["minutes", 60], ["hours", 3600], ["days", 86400]];
const two = (value) => String(value).padStart(2, "0");

/** "0 9 * * 1-5" -> {time: "09:00", days: [1,2,3,4,5]}, or null when it is not that simple. */
export function simpleCron(spec) {
  const match = spec.trim().match(/^(\d{1,2}) (\d{1,2}) \* \* (\*|[0-7](?:[-,][0-7])*)$/);
  if (!match || Number(match[1]) > 59 || Number(match[2]) > 23) return null;
  const days = new Set();
  if (match[3] === "*") for (let day = 0; day < 7; day += 1) days.add(day);
  else {
    for (const part of match[3].split(",")) {
      const [from, to = from] = part.split("-").map(Number);
      if (part.split("-").length > 2 || to < from) return null;
      for (let day = from; day <= to; day += 1) days.add(day % 7);
    }
  }
  return { time: `${two(match[2])}:${two(match[1])}`, days: [...days].sort() };
}

function interval(seconds) {
  const [unit, size] = [...UNITS].reverse().find(([, length]) => seconds % length === 0) || UNITS[0];
  return { unit, count: seconds / size };
}

function describe(item) {
  if (item.kind === "once") {
    const when = Date.parse(item.spec) / 1000;
    return t("sched.text.once", { when: Number.isFinite(when) ? dayAndTime(when) : item.spec });
  }
  if (item.kind === "interval") {
    const { unit, count } = interval(Number(item.spec));
    const word = t(`sched.unit.${unit}`);
    return t("sched.text.every", { what: count === 1 ? word.replace(/s$/, "") : `${count} ${word}` });
  }
  const simple = simpleCron(item.spec);
  if (!simple) return t("sched.text.cron", { spec: item.spec });
  if (simple.days.length === 7) return t("sched.text.daily", simple);
  if (simple.days.join() === "1,2,3,4,5") return t("sched.text.weekdays", simple);
  const names = t(simple.days.length > 2 ? "days" : "days.full");
  return t("sched.text.days", { time: simple.time, days: [...simple.days].sort((a, b) => (a || 7) - (b || 7)).map((day) => names[day]).join(", ") });
}

export function schedulesScreen() {
  const list = h("div", { class: "rows" });
  const node = h("div", { class: "page" }, h("header", { class: "page-head" },
    h("div", null, h("h1", null, t("sched.title")), h("p", null, t("sched.lead"))),
    button(t("sched.new"), { kind: "primary", icon: "plus", onclick: () => editor(null, load, groups) })), list);
  put(list, spinner());
  let items = null;
  let triggers = [];
  let groups = [];

  async function load() {
    try {
      ({ schedules: items, triggers, groups } = await get("schedules"));
      draw();
    } catch (error) {
      if (!items) put(list, empty("alert", error.message, "", button(t("again"), { onclick: load })));
    }
  }

  function draw() {
    if (!items) return;
    sync(list, items.length + triggers.length ? [...items.map((item) => ({ key: item.id, sig: [item, ago(item.last_run_at || 0)], make: () => row(item) })),
      ...triggers.map((item) => ({ key: `t-${item.id}`, sig: [item, ago(item.last_fired_at || 0)], make: () => triggerRow(item, () => editor(item, load, groups, true), load) }))]
      : [{ key: "none", sig: "", make: () => empty("clock", t("sched.none"), t("sched.none.text")) }]);
  }

  function row(item) {
    const last = item.last_task;
    const next = !item.enabled ? t("sched.off") : item.next_run_at ? `${t("sched.next")} ${dayAndTime(item.next_run_at)}` : t("sched.never");
    const flip = h("input", { type: "checkbox", role: "switch", checked: item.enabled, "aria-label": `${t("sched.on")}: ${item.title}`, "data-focus": "on",
      onchange: () => act(flip, async () => { await post(`schedules/${item.id}/enable`, { enabled: flip.checked }); }, (error) => {
        flip.checked = item.enabled;
        toast(error.message, "bad");
      }).then(load) });
    return h("div", { class: `row-card ${item.enabled ? "" : "dim"}` },
      h("label", { class: "toggle bare" }, flip, h("span", { class: "track", "aria-hidden": "true" })),
      h("div", { class: "row-main" }, h("h2", null, line(item.title)),
        h("p", null, describe(item), h("span", { class: "sep" }), h("span", { class: "muted" }, next)),
        (item.buddy || item.group) && h("div", { class: "small with-face" }, t("sched.for"), item.buddy ? [buddyFace(item.buddy, "small"), line(item.buddy.name)] : h("a", { href: `#/groups/${item.group.id}` }, line(item.group.title))),
        last && h("p", { class: "small" }, h("a", { href: `#/tasks/${last.id}` }, stateMark(last.status), t("sched.last"), " ", t(`state.${last.status}`), ", ", ago(last.finished_at || last.created_at)))),
      h("div", { class: "row-actions" },
        button(t("sched.run"), { small: true, icon: "play", "data-focus": "run", onclick: (event) => act(event.currentTarget, async () => {
          await post(`schedules/${item.id}/run`);
          toast(t("sched.started"));
          load();
        }) }),
        iconButton("edit", t("edit"), () => editor(item, load, groups), { "data-focus": "edit" }),
        iconButton("trash", t("delete"), async () => {
          if (!(await confirmBox(t("sched.delete.title"), t("sched.delete.text"), t("delete")))) return;
          await act(null, () => deleteSeen(`schedules/${item.id}/delete`, item.form, () => {})); // the list shows the newer one
          load();
        })));
  }

  load();
  return { node, tick: draw, event: (event) => ["schedule", "trigger", "task"].includes(event.kind) && load() };
}

/** The item as a form sees it, for example after another window changed it: the newer state with what the user had typed on top. */
const withForm = (item, form, groups) => ({ ...item, ...form, ...(form.when || {}), form, buddy_id: form.who.startsWith("buddy ") ? form.who.slice(6) : null, group_id: form.who.startsWith("group ") ? form.who.slice(6) : null,
  buddy: (app.state.buddies || []).find((buddy) => form.who === `buddy ${buddy.id}`), group: groups.find((group) => form.who === `group ${group.id}`) });

/** ``newer``: what is stored now, when another window was faster. ``watches``: the item starts when something changes. A schedule stays one, and so does such a trigger. */
function editor(item, done, groups = [], watches = false, newer = null) {
  const now = new Date(Date.now() + 3600000);
  const simple = item?.kind === "cron" ? simpleCron(item.spec) : null;
  const every = item?.kind === "interval" ? interval(Number(item.spec)) : { unit: "hours", count: 1 };
  const once = item?.kind === "once" ? item.spec.replace(" ", "T").split("T") : [`${now.getFullYear()}-${two(now.getMonth() + 1)}-${two(now.getDate())}`, `${two(now.getHours())}:00`];
  const form = {
    mode: watches ? "change" : !item || simple ? "days" : { once: "once", interval: "every", cron: "cron" }[item.kind],
    date: once[0], at: (once[1] || "09:00").slice(0, 5), count: String(every.count), unit: every.unit,
    days: new Set(simple?.days || [1, 2, 3, 4, 5]), time: simple?.time || "09:00", cron: item?.kind === "cron" ? item.spec : "30 8 1 * *",
  };

  function timing() {
    if (form.mode === "once") return { kind: "once", spec: `${form.date}T${form.at}` };
    if (form.mode === "every") return { kind: "interval", spec: String(Math.round(Number(form.count) * UNITS.find(([unit]) => unit === form.unit)[1])) };
    if (form.mode === "cron") return { kind: "cron", spec: form.cron.trim() };
    if (!form.days.size) return null;
    const [hour, minute] = form.time.split(":").map(Number);
    return { kind: "cron", spec: `${minute} ${hour} * * ${form.days.size === 7 ? "*" : [...form.days].sort().join(",")}` };
  }

  const key = randomName(); // so that a lost reply does not make it twice
  let first = "";
  let read = () => "";
  const mayClose = async () => (!newer && read() === first) || confirmBox(t("notes.discard.title"), t("sched.discard.text"), t("notes.discard"));
  dialog(t(item ? "sched.edit" : "sched.new"), (close, leave) => {
    const prompt = h("textarea", { rows: 4, required: true, autofocus: true, value: item?.prompt || "", dir: "auto" });
    const title = text(item?.title || "", () => {}, { maxlength: 200, spellcheck: "true" });
    const folders = [...new Set([...app.state.workspaces, ...(item ? [item.workspace] : [])])];
    const folder = select(shortPaths(folders).map((name, index) => [folders[index], name]), item?.workspace || folders[0], () => {});
    const buddies = app.state.buddies || [];
    const now = item?.group ? `group ${item.group.id}` : item?.buddy && buddies.some((buddy) => buddy.id === item.buddy.id) ? `buddy ${item.buddy.id}` : item?.buddy_id || item?.group_id ? "gone" : "";
    const gone = now === "gone"; // never given to somebody else without the user's word
    const who = (buddies.length > 0 || groups.length > 0 || item?.buddy_id || item?.group_id) && select([["", t("app")], ...buddies.map((buddy) => [`buddy ${buddy.id}`, buddy.name]), ...groups.map((group) => [`group ${group.id}`, t("sched.who.group", { title: group.title })]), ...(gone ? [["gone", t("sched.who.gone")]] : [])], now, () => {
      place.hidden = who.value.startsWith("group "); // a group has its own folder
    });
    const changes = changeFields(watches ? item : null, (words) => put(problem, words));
    const place = field(t("new.folder"), folder);
    place.hidden = now.startsWith("group ");
    const when = h("div", { class: "when" });
    const runs = h("p", { class: "runs", "aria-live": "polite" });
    const problem = h("p", { class: "problem", role: "alert" });
    const go = button(t("save"), { kind: "primary", type: "submit" });
    let timer = 0;
    let asked = 0;

    function preview() {
      clearTimeout(timer);
      asked += 1;
      put(runs);
      if (form.mode === "change") return;
      timer = setTimeout(async () => {
        const value = timing();
        const turn = ++asked;
        if (!value) return put(runs, t("sched.pick.day"));
        try {
          const found = (await post("schedules/preview", value)).runs;
          if (turn === asked) put(runs, found.length ? [t("sched.runs"), " ", found.map(dayAndTime).join("; ")] : t("sched.runs.none"));
        } catch (error) {
          if (turn === asked) put(runs, error.message);
        }
        return undefined;
      }, 250);
    }
    const bind = (name) => (value) => { form[name] = value; preview(); };

    function drawWhen() {
      const time = (name, label) => field(label, h("input", { type: "time", required: true, value: form[name], oninput: (event) => bind(name)(event.target.value) }));
      const parts = {
        once: () => [field(t("sched.date"), h("input", { type: "date", required: true, value: form.date, oninput: (event) => bind("date")(event.target.value) })), time("at", t("sched.time"))],
        every: () => [field(t("sched.every.label"), h("input", { type: "number", min: 1, max: 10000, required: true, value: form.count, oninput: (event) => bind("count")(event.target.value) })),
          h("div", { class: "field" }, select(UNITS.map(([unit]) => [unit, t(`sched.unit.${unit}`)]), form.unit, bind("unit")))],
        days: () => [h("fieldset", { class: "days" }, h("legend", null, t("sched.days")), [1, 2, 3, 4, 5, 6, 0].map((day) => h("label", null,
          h("input", { type: "checkbox", checked: form.days.has(day), "aria-label": t("days.full")[day], onchange: (event) => {
            if (event.target.checked) form.days.add(day);
            else form.days.delete(day);
            preview();
          } }), h("span", { "aria-hidden": "true" }, t("days")[day])))), time("time", t("sched.time"))],
        cron: () => [field(t("sched.cron.label"), text(form.cron, bind("cron"), { class: "mono" }), t("sched.cron.hint"))],
        change: () => [changes.node],
      };
      put(when, !watches && h("div", { class: "segments", role: "radiogroup", "aria-label": t("sched.when") }, ["days", "every", "once", ...(item ? [] : ["change"]), "cron"].map((mode) => h("label", null,
        h("input", { type: "radio", name: "mode", checked: form.mode === mode, onchange: () => {
          form.mode = mode;
          drawWhen();
          when.querySelector("input:checked")?.focus();
        } }), h("span", null, t(`sched.${mode}`))))), h("div", { class: `when-fields when-${form.mode}` }, parts[form.mode]()));
      preview();
    }
    drawWhen();
    read = () => JSON.stringify([prompt.value, title.value, folder.value, who?.value, form.mode === "change" ? changes.read() : timing()]);
    first = read();
    const base = newer || item?.form;
    const untouched = JSON.stringify(timing()); // the fields may write the same time in another way
    const typed = () => ({ title: title.value, prompt: prompt.value, workspace: folder.value, who: who ? who.value : base.who, ...(watches ? { spec: Object.fromEntries(Object.keys(base.spec).map((name) => [name, changes.read().spec[name]])), ignore_loops: changes.read().ignore_loops ?? base.ignore_loops }
      : { when: JSON.stringify(timing()) === untouched ? { kind: item.kind, spec: item.spec } : timing() }) });

    return h("form", { class: "dialog-body", onsubmit: (event) => {
      event.preventDefault();
      const value = form.mode === "change" ? changes.read() : timing();
      if (!value) {
        put(problem, form.mode === "change" ? changes.missing() : t("sched.pick.day"));
        return;
      }
      if (who?.value === "gone") {
        put(problem, t("sched.who.choose"));
        who.focus();
        return;
      }
      act(go, async () => {
        const kind = form.mode === "change" ? "triggers" : "schedules";
        if (item) {
          if (!(await saveForm(`${kind}/${item.id}`, typed(), base, (now, mixed) => {
            close();
            editor(withForm(item, mixed, groups), done, groups, watches, now);
          }))) return;
        } else await post(kind, { ...value, title: title.value, prompt: prompt.value, workspace: folder.value, ...(who ? { buddy: "", group: "", ...(who.value ? { [who.value.split(" ")[0]]: who.value.split(" ")[1] } : {}) } : {}), key });
        toast(t("sched.saved"));
        close();
        done();
      }, (error) => put(problem, error.message));
    } }, newer && h("p", { class: "ask-warning", role: "alert" }, icon("alert"), h("span", null, t("form.newer"))), field(t("sched.what"), prompt), h("div", { class: "field" }, h("span", { class: "label" }, t("sched.when")), when, runs),
    h("div", { class: "pair" }, field(`${t("sched.name")} (${t("sched.name.hint").toLowerCase()})`, title), place), who && field(t("sched.who"), who),
    problem, h("div", { class: "actions end" }, button(t("cancel"), { onclick: leave }), go));
  }, { mayClose, wide: true });
}
