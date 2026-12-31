// Updates: the running version, one that waits, and every earlier one.

import { h, put, icon, button, reveal, codeText, line, sync, spinner, empty, act, toast, dialog, confirmBox, dayAndTime, fullTime } from "./dom.js";
import { t } from "./strings.js";
import { get, post } from "./net.js";
import { field } from "./forms.js";
import { testBox } from "./approval.js";
import { diffView, testLine, testState } from "./diff.js";
import { startWith } from "./tasks.js";
import { app } from "./app.js";

const programList = (programs) => h("ul", { class: "programs" }, programs.map((item) =>
  h("li", null, h("code", { class: "wrap" }, reveal(item.command, { strict: true, line: true })))));

/** Why a waiting update has not started yet. */
function waitsFor(reason) {
  if (!reason) return null;
  const { tasks = [], programs = [] } = reason;
  if (!tasks.length && !programs.length) return h("p", null, t("up.waits.soon"));
  const links = tasks.map((id) => app.state?.tasks.find((task) => task.id === id)).filter(Boolean)
    .map((task) => h("a", { class: "waits", href: `#/tasks/${task.id}` }, line(task.title)));
  return h("div", null, tasks.length > 0 && h("p", null, t("up.waits.tasks", { n: tasks.length }), " ", links),
    programs.length > 0 && [h("p", null, t("up.waits.programs", { n: programs.length })), programList(programs)]);
}

export function updatesScreen() {
  const improve = button(t("up.improve"), { kind: "primary", icon: "edit", onclick: () => startWith(t("up.starter")) });
  const now = h("div", { class: "up-now" });
  const list = h("div", { class: "rows" });
  const node = h("div", { class: "page" }, h("header", { class: "page-head" },
    h("div", null, h("h1", null, t("up.title")), h("p", null, t("up.lead"))), improve), now, list);
  put(list, spinner());
  let data = null;

  async function load() {
    try {
      data = await get("updates");
      draw();
    } catch (error) {
      if (!data) put(list, empty("alert", error.message, "", button(t("again"), { onclick: load })));
    }
  }

  function draw() {
    improve.disabled = !data.enabled || !data.available;
    const running = data.versions.find((item) => item.state === "running");
    const waiting = data.versions.find((item) => item.state === "waiting");
    put(now,
      !data.enabled && h("p", { class: "note-bar plain" }, icon("settings"), h("span", null, t("up.off")), h("a", { href: "#/settings/self" }, t("new.open.settings"))),
      data.available && !data.can_activate && h("p", { class: "note-bar plain" }, icon("folder"), h("span", null, t("up.source"))),
      waiting && h("section", { class: "up-card waiting" }, h("h2", null, icon("update"), t("up.pending")), h("p", null, reveal(waiting.reason)),
        waitsFor(data.waiting_for),
        h("p", { class: "muted" }, t("up.pending.text"), " ", data.can_restart && t("up.restart.hint")),
        h("div", { class: "actions" }, data.can_restart && button(t("up.restart"), { kind: "primary", icon: "refresh", onclick: (event) => act(event.currentTarget, async () => {
          const programs = data.waiting_for?.programs || [];
          if (programs.length && !(await confirmBox(t("up.restart"), [t("up.restart.ends"), programList(programs)], t("up.restart")))) return;
          await app.restart({ now: true });
        }) }), data.running && button(t("up.cancel"), { onclick: (event) => act(event.currentTarget, async () => {
          data = await post(`updates/${data.running}/return`);
          toast(t("up.cancelled"));
          draw();
          app.refresh();
        }) }))),
      running && h("section", { class: "up-card" }, h("h2", null, icon("check"), t("up.running")), h("p", null, reveal(running.reason)), facts(running)));
    const rest = data.versions.filter((item) => item !== waiting && item !== running);
    sync(list, !data.available ? [{ key: "none", sig: "", make: () => empty("update", t("up.unavailable"), t("up.unavailable.text")) }]
      : !data.versions.length ? [{ key: "none", sig: "", make: () => empty("update", t("up.none"), t("up.none.text")) }]
        : [{ key: "head", sig: String(rest.length), make: () => h("h2", { class: "rows-title" }, rest.length ? t("up.history") : "") },
          ...rest.map((item) => ({ key: item.id, sig: [item, data.can_activate], make: () => row(item) }))]);
  }

  function facts(item) {
    return h("p", { class: "up-facts" }, h("span", null, t("up.version", { id: item.id })), h("span", { title: fullTime(item.created_at) }, dayAndTime(item.approved_at || item.created_at)),
      h("span", null, t(`up.${item.source}`)), item.tests && h("span", { class: testState(item.tests) === "good" ? "" : "warn" }, testLine(item.tests)),
      item.safety_files.length > 0 && h("span", { class: "warn" }, t("diff.safety")),
      item.opened === false && item.state !== "waiting" && h("span", { class: "warn" }, t("up.not.opened")),
      item.parent_id && h("button", { type: "button", class: "link", "data-focus": "changes", onclick: () => changes(item) }, t("up.changes")),
      item.task_id && h("a", { href: `#/tasks/${item.task_id}` }, t("up.task")));
  }

  function row(item) {
    return h("div", { class: "row-card" }, h("div", { class: "row-main" }, h("h2", null, line(item.reason)), facts(item),
      item.state === "failed" && h("p", null, h("span", { class: "chip bad" }, t("up.state.failed")), item.problem && h("span", null, reveal(item.problem))),
      item.last_output && h("details", { class: "raw" }, h("summary", null, t("up.output")), h("p", { class: "muted" }, t(item.can_retry ? "up.output.retry" : "up.output.help")), codeText(item.last_output)),
      item.last_output && data.can_fix && data.enabled && h("p", null, button(t("up.fix"), { small: true, icon: "edit", "data-focus": "fix", onclick: () => fix(item) }))),
    data.can_activate && (item.state === "available" || item.can_retry) && h("div", { class: "row-actions" },
      item.can_retry ? button(t("up.retry"), { small: true, icon: "refresh", "data-focus": "return", onclick: () => choose(item, "retry") })
        : button(t("up.return"), { small: true, "data-focus": "return", onclick: () => choose(item, "return") })));
  }

  async function changes(item) {
    const found = await act(null, () => get(`updates/${item.id}`));
    if (!found) return;
    dialog(t("up.version", { id: item.id }), () => h("div", { class: "dialog-body" }, h("p", { class: "ask-summary" }, reveal(item.reason)),
      testBox(item.tests), diffView(found.diff, { safety: item.safety_files })), { wide: true });
  }

  /** Show the new task's text and the error output before anything starts. */
  async function fix(item) {
    const found = await act(null, () => get(`updates/${item.id}/fix`));
    if (!found) return;
    dialog(t("up.fix"), (close) => {
      const note = h("textarea", { rows: 3, autofocus: true, dir: "auto", maxlength: 20000 });
      const go = button(t("new.start"), { kind: "primary", icon: "play", onclick: () => act(go, async () => {
        const { id } = await post(`updates/${item.id}/fix`, { note: note.value });
        close();
        await app.refresh();
        app.go(`tasks/${id}`);
      }) });
      return h("div", { class: "dialog-body" }, h("p", null, t("up.fix.text")), codeText(found.text), field(t("up.fix.note"), note),
        h("div", null, h("h3", null, t("up.output")), codeText(item.last_output)),
        h("div", { class: "actions end" }, button(t("cancel"), { onclick: close }), go));
    }, { wide: true });
  }

  function choose(item, how) {
    const again = how === "retry";
    dialog(t(again ? "up.retry.title" : "up.return.title"), (close) => {
      const problem = h("p", { class: "problem", role: "alert" });
      const go = button(t(again ? "up.retry" : "up.return"), { kind: "primary", onclick: () => act(go, async () => {
        data = await post(`updates/${item.id}/${how}`, { confirmed: true });
        toast(t("up.returned"));
        close();
        draw();
        app.refresh();
      }, (error) => put(problem, error.message)) });
      return h("div", { class: "dialog-body" }, h("p", null, t("up.return.text", { when: dayAndTime(item.approved_at || item.created_at) }), " ", item.return_effect ? reveal(item.return_effect) : t("up.return.stays")),
      h("p", null, t(again ? "up.retry.text" : "up.return.back")), h("p", { class: "ask-summary" }, reveal(item.reason)),
      problem, h("div", { class: "actions end" }, button(t("cancel"), { autofocus: true, onclick: close }), go));
    });
  }

  load();
  return {
    node,
    event: (event) => ["update", "setting"].includes(event.kind) && load(),
    update() {
      const now = app.state.update.waiting_for;
      if (!data || JSON.stringify(now) === JSON.stringify(data.waiting_for)) return;
      data.waiting_for = now;
      draw();
    },
  };
}
