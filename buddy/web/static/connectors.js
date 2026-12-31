// Connectors: programs and addresses that give Buddy more tools. Adding one takes two looks: what runs, then what it offers.
// Names and descriptions of tools are the connector's own words, so each of them is marked as such.

import { h, put, icon, iconButton, button, line, reveal, codeText, spinner, act, toast, dialog, confirmBox } from "./dom.js";
import { t } from "./strings.js";
import { get, post } from "./net.js";
import { field, text, toggle } from "./forms.js";
import { diffView } from "./diff.js";
import { app } from "./app.js";

const TRY_SECONDS = 150; // a program may need a minute to start
const LOOK = { off: "quiet", ready: "quiet", running: "busy" };

const stateOf = (item) => (!item.on ? "off" : item.problem ? "paused" : item.news.length ? "news" : item.too_big ? "big" : item.running ? "running" : "ready");
const warning = (words) => h("p", { class: "ask-warning" }, icon("alert"), h("span", null, words));

/** What a tool says about itself. Never Buddy's own words, whatever stands in it. */
const claims = (tool) => h("div", { class: "claims" }, h("small", null, t("conn.claims")), tool.description ? h("p", { dir: "auto" }, reveal(tool.description)) : h("p", { class: "muted" }, t("conn.claims.none")),
  h("details", null, h("summary", null, t("conn.arguments")), codeText(JSON.stringify(tool.schema, null, 2))));

/** Tools to tick. ``chosen`` maps a name to the mark of what the user looked at. */
function toolList(tools, chosen, changed) {
  return h("ul", { class: "conn-tools" }, tools.map((tool) => h("li", null, h("label", null, h("input", { type: "checkbox", checked: chosen.get(tool.name) === tool.mark, onchange: (event) => {
    if (event.target.checked) chosen.set(tool.name, tool.mark);
    else chosen.delete(tool.name);
    changed();
  } }), h("strong", null, reveal(tool.name, { strict: true })), "difference" in tool && h("span", { class: "chip needs" }, t(tool.difference ? "conn.tool.changed" : "conn.tool.new"))),
  tool.difference && (tool.difference.startsWith("@@") ? diffView(`--- ${tool.name}\n+++ ${tool.name}\n${tool.difference}`) : h("p", { class: "small" }, tool.difference)), claims(tool))));
}

export function connectorsPart() {
  const body = h("div", { class: "connectors" }, spinner());
  let data = null;
  let waiting = app.state?.connectors || 0;

  async function load() {
    try {
      data = await get("connectors");
      draw();
    } catch (error) {
      put(body, h("p", { class: "problem" }, error.message), button(t("again"), { small: true, onclick: load }));
    }
  }

  const change = (path, values, words) => act(null, async () => {
    await post(path, values);
    if (words) toast(t(words));
  }).then(() => { // also after an error, so that a switch shows what counts
    load();
    app.refresh();
  });

  function draw() {
    if (!data.available) {
      put(body, h("p", { class: "hint" }, t("conn.unavailable")));
      return;
    }
    const all = data.connectors;
    if (!data.here) {
      put(body, h("p", { class: "hint" }, t("conn.elsewhere")), all.length > 0 && h("ul", { class: "file-list" }, all.map((item) => h("li", null, icon("program"), h("div", { class: "file-text" }, h("strong", null, item.id)),
        h("span", { class: `chip ${LOOK[item.state] || (item.state === "waits" ? "quiet" : "needs")}` }, t(`conn.state.${item.state}`))))));
      return;
    }
    put(body, all.length > 0 && toggle(t("conn.on"), data.on, (on) => change("connectors/on", { on }), t(data.on ? "conn.on.hint" : "conn.off.hint")),
      all.length > 0 && h("ul", { class: "file-list" }, all.map((item) => {
        const state = data.on || !item.on ? stateOf(item) : "waits";
        return h("li", null, icon(item.spec.kind === "address" ? "globe" : "program"), h("div", { class: "file-text" }, h("strong", null, item.id),
          h("p", { class: "small muted" }, h("span", { class: `chip ${LOOK[state] || (state === "waits" ? "quiet" : "needs")}` }, t(`conn.state.${state}`)), " ", t("conn.tools", { n: item.tools.length }))),
        h("div", { class: "file-actions" }, button(t("conn.look"), { small: true, "data-focus": `look-${item.id}`, onclick: () => lookAt(item, load, renew) }),
          toggle(h("span", { class: "sr" }, t("conn.use", { name: item.id })), item.on, (on) => change(`connectors/${item.id}/on`, { on, identity: item.identity }))));
      })),
      h("div", null, button(t("conn.add"), { small: true, icon: "plus", onclick: () => addDialog(null, load) })));
  }

  /** Another window changed it. What stands there now is shown, and nothing of the old view counts. */
  async function renew(id, words) {
    await load();
    const item = data?.connectors.find((one) => one.id === id);
    if (item) lookAt(item, load, renew, words);
    else toast(words, "bad");
  }

  load();
  body.update = () => {
    const now = app.state?.connectors || 0;
    if (now === waiting) return;
    waiting = now;
    load();
  };
  return body;
}

// --- One connector ------------------------------------------------------------------------------

function lookAt(item, done, renew, news = "") {
  const chosen = new Map(item.tools.filter((tool) => !item.news.some((other) => other.name === tool.name)).map((tool) => [tool.name, tool.mark]));
  const names = item.spec.kind === "address" ? [item.spec.header].filter(Boolean) : item.spec.variables;
  dialog(item.id, (close) => {
    const save = button(t("conn.tools.save"), { kind: "primary", disabled: !item.news.length, onclick: () => work(save, "tools", { tools: Object.fromEntries(chosen) }, "conn.saved") });
    const work = (pressed, action, values, words) => act(pressed, async () => {
      await post(`connectors/${item.id}/${action}`, { ...values, identity: item.identity });
      toast(t(words));
      close();
      done();
      app.refresh();
    }, (error) => {
      if (error.code !== "connector_changed") toast(error.message, "bad");
      else {
        close();
        renew(item.id, error.message);
      }
    });
    const fresh = new Set(item.news.map((tool) => tool.name));
    const tools = [...item.news, ...item.tools.filter((tool) => !fresh.has(tool.name))];
    const keys = names.map((name) => [name, h("input", { type: "password", autocomplete: "off", maxlength: 10000, "aria-label": name })]);
    return h("div", { class: "dialog-body" }, news && warning(news),
      item.problem && warning(item.problem),
      item.problem && (item.plan_now ? [h("p", { class: "hint" }, t("conn.now")), codeText(item.plan_now.text), item.plan_now.warnings.map(warning),
        h("div", null, button(t("conn.now.yes"), { kind: "primary", onclick: (event) => work(event.currentTarget, "confirm", { mark: item.plan_now.mark }, "conn.saved") }))] : h("p", null, t("conn.now.cannot"))),
      item.too_big && warning(t("conn.big")),
      !item.problem && h("details", null, h("summary", null, t(item.spec.kind === "address" ? "conn.address" : "conn.program")), codeText(item.spec.kind === "address" ? item.spec.url : item.spec.argv.join("\n"))),
      h("h3", null, t("conn.tools.title")), fresh.size > 0 && h("p", { class: "hint" }, t("conn.news")),
      tools.length ? toolList(tools, chosen, () => { save.disabled = false; }) : h("p", { class: "muted" }, t("conn.tools.none")),
      names.length > 0 && h("details", null, h("summary", null, t("conn.keys")), h("p", { class: "hint" }, t("conn.keys.hint")), h("form", { class: "conn-keys", onsubmit: (event) => {
        event.preventDefault();
        const given = Object.fromEntries(keys.map(([name, input]) => [name, input.value]).filter(([, value]) => value));
        if (Object.keys(given).length) work(event.submitter, "keys", { keys: given }, "conn.keys.saved");
      } }, keys.map(([name, input]) => field(h("code", null, name), input, t(item.keys.includes(name) ? "conn.key.there" : "conn.key.missing"))), button(t("conn.keys.save"), { small: true, type: "submit" }))),
      item.log && h("details", null, h("summary", null, t("conn.log")), h("p", { class: "hint" }, t("conn.log.hint")), codeText(item.log)),
      h("div", { class: "actions end sticky" }, button(t("conn.remove"), { icon: "trash", onclick: async (event) => {
        const pressed = event.currentTarget;
        if (await confirmBox(t("conn.remove.title", { name: item.id }), t("conn.remove.text"), t("conn.remove"))) work(pressed, "remove", {}, "conn.removed");
      } }), button(t("conn.change"), { icon: "edit", onclick: () => {
        close();
        addDialog(item, done);
      } }), save));
  }, { wide: true });
}

// --- Adding and changing ------------------------------------------------------------------------

/** Three steps: what to start, exactly that once more to confirm, and the tools it offers. Nothing runs before the second. */
function addDialog(item, done) {
  const old = item?.spec;
  const identity = item?.identity || ""; // empty: this window saw none with that name
  const form = { id: old?.id || "", kind: old?.kind || "program", program: old?.argv[0] || "", rest: (old?.argv || []).slice(1).join("\n"), folder: old?.folder || "", url: old?.url || "",
    header: old?.header || "", seconds: old?.seconds || 120, keys: (old?.kind === "program" ? old.variables : []).map((name) => [name, ""]), secret: "" };
  let touched = false;
  let trying = false;
  const spec = () => ({ id: form.id.trim(), kind: form.kind, seconds: form.seconds, ...(form.kind === "address" ? { url: form.url.trim(), header: form.header.trim() }
    : { argv: [form.program.trim(), ...form.rest.split("\n").map((part) => part.replace(/\r$/, "")).filter((part) => part !== "")], folder: form.folder.trim(), variables: form.keys.map(([name]) => name.trim()).filter(Boolean) }) });
  const keys = () => Object.fromEntries((form.kind === "address" ? [[form.header.trim(), form.secret]] : form.keys.map(([name, value]) => [name.trim(), value])).filter(([name, value]) => name && value));

  const node = dialog(t(item ? "conn.change.title" : "conn.add.title"), (close, leave) => {
    const body = h("div", { class: "dialog-body" });
    const problem = h("p", { class: "problem", role: "alert" });
    const tell = (error) => put(problem, error.message);
    const set = (name) => (value) => {
      form[name] = value;
      touched = true;
    };

    function first() {
      put(problem);
      const fields = h("div", { class: "conn-fields" });
      const go = button(t("conn.next"), { kind: "primary", type: "submit" });

      function draw() {
        const keyRows = h("div", { class: "conn-keys" });
        const drawKeys = () => put(keyRows, form.keys.map((pair, index) => h("div", { class: "conn-key" }, text(pair[0], (value) => {
          pair[0] = value;
          touched = true;
        }, { class: "mono", placeholder: "API_TOKEN", maxlength: 100, "aria-label": t("conn.key.name") }), h("input", { type: "password", autocomplete: "off", maxlength: 10000, value: pair[1], placeholder: t("conn.key.value"), "aria-label": t("conn.key.value"), oninput: (event) => {
          pair[1] = event.target.value;
          touched = true;
        } }), iconButton("trash", t("conn.key.remove", { name: pair[0] || t("conn.key") }), () => {
          form.keys.splice(index, 1);
          touched = true;
          drawKeys();
        }))), button(t("conn.key.add"), { small: true, icon: "plus", onclick: () => {
          form.keys.push(["", ""]);
          drawKeys();
          [...keyRows.querySelectorAll("input")].at(-2).focus();
        } }));
        drawKeys();
        put(fields, form.kind === "address" ? [
          field(t("conn.url"), text(form.url, set("url"), { type: "url", required: true, class: "mono", maxlength: 2000, placeholder: "https://tools.example/mcp" })),
          h("div", { class: "pair" }, field(t("conn.header"), text(form.header, set("header"), { class: "mono", maxlength: 100, placeholder: "Authorization" }), t("conn.header.hint")),
            field(t("conn.key.value"), h("input", { type: "password", autocomplete: "off", maxlength: 10000, value: form.secret, oninput: (event) => set("secret")(event.target.value) }), t("conn.key.bearer")))]
          : [field(t("conn.program"), text(form.program, set("program"), { required: true, class: "mono", maxlength: 2000, placeholder: "C:\\Connectors\\python.exe" }), t("conn.program.hint")),
            field(t("conn.args"), h("textarea", { rows: 3, class: "mono", spellcheck: "false", value: form.rest, oninput: (event) => set("rest")(event.target.value) }), t("conn.args.hint")),
            h("div", { class: "field" }, h("span", { class: "label" }, t("conn.keys")), h("p", { class: "hint" }, t("conn.keys.why")), keyRows)],
        h("details", null, h("summary", null, t(form.kind === "program" ? "conn.more" : "conn.more.time")), h("div", { class: "pair" }, form.kind === "program" && field(t("conn.folder"), text(form.folder, set("folder"), { class: "mono", maxlength: 1000 }), t("conn.folder.hint")),
          field(t("conn.seconds"), h("input", { type: "number", min: 1, max: 3600, step: 1, required: true, value: form.seconds, oninput: (event) => set("seconds")(Number(event.target.value)) })))));
      }

      draw();
      put(body, h("form", { class: "conn-form", onsubmit: (event) => {
        event.preventDefault();
        act(go, async () => second(await post("connectors/plan", { spec: spec(), identity })), tell);
      } }, !item && h("p", { class: "hint" }, t("conn.add.lead")),
      field(t("conn.name"), text(form.id, set("id"), { required: true, maxlength: 20, pattern: "[a-z0-9]([a-z0-9\\-]{0,18}[a-z0-9])?", title: t("conn.name.hint"), readonly: Boolean(item), autofocus: !item }), t("conn.name.hint")),
      h("div", { class: "segments", role: "radiogroup", "aria-label": t("conn.kind") }, ["program", "address"].map((kind) => h("label", null, h("input", { type: "radio", name: "conn-kind", checked: form.kind === kind, onchange: () => {
        set("kind")(kind);
        draw();
      } }), h("span", null, t(`conn.kind.${kind}`))))), fields, problem, h("div", { class: "actions end sticky" }, button(t("cancel"), { onclick: leave }), go)));
      if (!item) body.querySelector("input").focus();
    }

    function second(plan) {
      put(problem);
      const go = button(t("conn.try"), { kind: "primary", onclick: () => {
        trying = true;
        put(wait, spinner(t("conn.trying")));
        act(go, async () => third(plan, await post("connectors/try", { spec: spec(), keys: keys(), mark: plan.mark }, TRY_SECONDS)), tell).then(() => {
          trying = false;
          put(wait);
        });
      } });
      const wait = h("div");
      const lead = h("p", { tabindex: "-1" }, t(form.kind === "address" ? "conn.look.address" : "conn.look.program"));
      put(body, lead, codeText(plan.text), plan.warnings.map(warning), item && warning(t(plan.same ? "conn.changed.rules" : "conn.changed.means")),
        problem, wait, h("div", { class: "actions end sticky" }, button(t("back"), { icon: "back", onclick: () => {
          if (trying) post("connectors/try/stop", {}).catch(() => {});
          first();
        } }), go));
      lead.focus(); // to read first, and not on the button
    }

    function third(plan, { tools, notes }) {
      put(problem);
      const chosen = new Map(tools.filter((tool) => item?.tools.some((other) => other.name === tool.name && other.mark === tool.mark)).map((tool) => [tool.name, tool.mark]));
      const count = h("span", { class: "hint", role: "status" });
      const list = h("div");
      const changed = () => {
        put(count, t("conn.chosen", { n: chosen.size }));
        go.disabled = !chosen.size;
      };
      const go = button(t("save"), { kind: "primary", onclick: () => act(go, async () => {
        const { on } = await post("connectors", { spec: spec(), keys: keys(), mark: plan.mark, tools: Object.fromEntries(chosen), identity });
        close();
        toast(t(on ? "conn.saved" : "conn.saved.off"));
        done();
        app.refresh();
      }, tell) });
      const draw = () => {
        put(list, tools.length ? toolList(tools, chosen, changed) : h("p", null, t("conn.tools.nothing")));
        changed();
      };
      draw();
      put(body, h("p", null, t("conn.choose")), notes && h("p", { class: "hint" }, reveal(notes)), tools.length > 1 && h("div", null, button(t("conn.choose.all"), { small: true, onclick: () => {
        for (const tool of tools) chosen.set(tool.name, tool.mark);
        draw();
      } })), list, item && warning(t(plan.same ? "conn.changed.rules" : "conn.changed.means")), problem, h("div", { class: "actions end sticky" }, count, button(t("back"), { icon: "back", onclick: first }), go));
    }

    first();
    return body;
  }, { wide: true, mayClose: async () => !touched || confirmBox(t("notes.discard.title"), t("conn.discard"), t("notes.discard")) });
  node.addEventListener("close", () => {
    if (trying && !node.isConnected) post("connectors/try/stop", {}).catch(() => {});
  });
}
