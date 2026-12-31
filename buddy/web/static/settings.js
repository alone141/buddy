// Settings: everything first-time setup asks for, and more, editable later.

import { h, put, icon, button, reveal, spinner, empty, act, toast, confirmBox } from "./dom.js";
import { t } from "./strings.js";
import { get, post, keepSession, signOut, windowName } from "./net.js";
import { field, toggle, select, text, folderList, onto, saveSettings, setAllCommands, checkPanel } from "./forms.js";
import { app, atPort } from "./app.js";
import { signinsPart } from "./hand.js";
import { connectorsPart } from "./connectors.js";
import { learningToggle } from "./learning.js";
import { keep, keptWords, forget } from "./unsent.js";
import { fileSize } from "./composer.js";
import { trashDialog } from "./files.js";

const NUMBERS = {
  "api.context_tokens": "set.context", "api.max_output_tokens": "set.output", "api.timeout_seconds": "set.timeout",
  "limits.max_steps": "set.max.steps", "limits.max_active_seconds": "set.max.minutes", "limits.max_tokens": "set.max.tokens",
  "limits.command_timeout": "set.max.command", "limits.max_command_timeout": "set.max.command.top",
  "limits.retention_days": "set.retention", "web.session_hours": "set.hours", "web.port": "set.port",
};

/** The effort control: named levels, or a number. */
export function effortField(value, onchange) {
  const isNumber = /^\d+$/.test(String(value));
  const number = h("input", { type: "number", min: 1, max: 100, value: isNumber ? value : 50, "aria-label": t("set.effort.value"), oninput: () => onchange(Number(number.value)) });
  number.hidden = !isNumber;
  const pick = select([...["low", "high", "xhigh", "max"].map((name) => [name, t(`set.effort.${name}`)]), ["number", t("set.effort.number")]],
    isNumber ? "number" : value, (next) => {
      number.hidden = next !== "number";
      onchange(next === "number" ? Number(number.value) : next);
    });
  const node = field(t("set.effort"), pick);
  node.append(number);
  return node;
}

// Four pages, and on which of them each part is. A link such as #/settings/sites lands on exactly that field.
const PAGES = {
  buddy: ["model", "instructions", "learning", "tray"],
  reach: ["access", "folders", "denied", "commands", "browser", "sites", "desktop", "signins", "connectors"],
  page: ["page", "port", "network", "password"],
  advanced: ["limits", "self", "data", "files"],
};
const pageOf = (part) => (PAGES[part] ? part : Object.keys(PAGES).find((name) => PAGES[name].includes(part)));

export function settingsScreen([part] = []) {
  const body = h("div", { class: "settings" }, spinner());
  const bar = h("div", { class: "save-bar", hidden: true });
  const nav = h("nav", { class: "settings-nav", "aria-label": t("set.title") });
  const title = h("h1", null, t("set.title"));
  const back = h("a", { class: "icon-button phone-back", href: "#/settings", "aria-label": t("back") }, icon("back"));
  const node = h("div", { class: "page settings-page" }, h("header", { class: "page-head" }, h("div", { class: "settings-title" }, back, title)), nav, body, bar);
  let shown = pageOf(part) || "";
  const narrow = matchMedia("(max-width: 719px)");
  let data = null;
  let draft = null;
  const commands = commandsToggle();
  const learning = learningToggle();
  const own = instructionsPart(); // these four save by themselves, so a redraw must not lose what is typed
  const signins = signinsPart();
  const connectors = connectorsPart();
  const tray = trayPart();

  const dirty = () => data && JSON.stringify(draft) !== JSON.stringify(data.values);
  // A key or a password that was typed and not saved. It is in no draft, so that it goes nowhere by itself.
  const typed = () => [...body.querySelectorAll("input")].some((one) => one.getAttribute("type") === "password" && one.value);
  const drawBar = () => { bar.hidden = !dirty(); };
  const set = (group, name) => (value) => {
    draft[group][name] = value;
    drawBar();
  };

  async function load() {
    try {
      take(await get("settings"));
      land();
    } catch (error) {
      put(body, empty("alert", error.message, "", button(t("again"), { onclick: load })));
    }
  }

  function take(fresh) {
    data = fresh;
    draft = structuredClone(fresh.values);
    draw();
    drawBar();
  }

  /** Go to the part that the address names. A single field gets the focus, too. */
  function land() {
    if (!data) return; // it comes when they are there
    const place = part && !PAGES[part] && body.querySelector(`#set-${CSS.escape(part)}`);
    if (place) {
      if (place.nodeName === "DETAILS") place.open = true;
      place.scrollIntoView({ block: place.nodeName === "SECTION" ? "start" : "center" });
      if (place.nodeName !== "SECTION") place.querySelector("input, textarea, select, button")?.focus();
      place.classList.add("landed");
    }
    part = null;
  }

  function drawNav() {
    const list = narrow.matches && !shown; // a phone shows the four pages as a list first
    node.classList.toggle("only-list", list);
    back.hidden = !shown;
    title.textContent = t(narrow.matches && shown ? `set.page.${shown}` : "set.title");
    const now = shown || (narrow.matches ? "" : "buddy");
    put(nav, Object.keys(PAGES).map((name) => h("a", { href: `#/settings/${name}`, "aria-current": name === now ? "page" : null }, h("strong", null, t(`set.page.${name}`)), h("small", null, t(`set.page.${name}.text`)))));
  }

  /** Another window saved something else in a setting that was changed here. The newer state is shown, with the changes made here on top. */
  function renew(now) {
    draft = Object.fromEntries(Object.entries(now).map(([group, value]) => [group, group === "workers" ? (draft.workers === data.values.workers ? value : draft.workers) : onto(value, draft[group], data.values[group])]));
    data = { ...data, values: now };
    draw();
    drawBar();
    toast(t("form.newer"), "bad");
  }

  /** Only what changed is sent, so a setting edited elsewhere meanwhile is not put back. */
  function changes() {
    const out = {};
    const seen = {}; // what this page showed there
    for (const [group, values] of Object.entries(draft)) {
      if (group === "workers") {
        if (values !== data.values.workers) [out.workers, seen.workers] = [values, data.values.workers];
        continue;
      }
      for (const [name, value] of Object.entries(values)) {
        if (JSON.stringify(value) === JSON.stringify(data.values[group][name])) continue;
        (out[group] ??= {})[name] = value;
        (seen[group] ??= {})[name] = data.values[group][name];
      }
    }
    return [out, seen];
  }

  const save = button(t("save"), { kind: "primary", onclick: () => act(save, async () => {
    for (const [path, label] of Object.entries(NUMBERS)) {
      const [group, name] = path.split(".");
      if (!Number.isInteger(draft[group][name])) throw new Error(t("set.number", { name: t(label) }));
    }
    const saved = await saveSettings(...changes()).catch((error) => {
      if (error.code === "changed_elsewhere") {
        renew(error.extra.now);
        return null;
      }
      if (error.code !== "too_big") throw error;
      const { field: name, largest } = error.extra;
      const shown = name === "limits.max_active_seconds" ? largest / 60 : largest;
      throw new Error(t("set.too.big", { name: t(NUMBERS[name] || "set.workers"), n: shown.toLocaleString("en-GB") }));
    });
    if (!saved) return;
    toast(t("set.saved"));
    take(saved);
    app.refresh();
  }) });
  put(bar, h("span", null, t("set.unsaved")), button(t("set.undo"), { onclick: () => take(data) }), save);

  /** Something that a link can point at. */
  const at = (name, child) => {
    child.id = `set-${name}`;
    return child;
  };
  const here = (name) => (shown || "buddy") === pageOf(name);
  const section = (name, title, ...rest) => here(name) && h("section", { id: `set-${name}` }, h("h2", null, title), rest);

  function number(path, scale = 1) {
    const [group, name] = path.split(".");
    const value = draft[group][name];
    return field(t(NUMBERS[path]), h("input", { type: "number", min: 0, step: 1, value: scale === 1 ? value : Math.round((value / scale) * 10) / 10,
      oninput: (event) => set(group, name)(event.target.value === "" ? NaN : Math.round(Number(event.target.value) * scale)) }));
  }
  const path = (group, name, label, hint) => field(label, text(draft[group][name], (value) => set(group, name)(value.trim() || null), { class: "mono" }), hint);
  const flag = (group, name, label, hint) => toggle(label, draft[group][name], set(group, name), hint);

  function draw() {
    drawNav();
    const sitesHint = h("p", { class: "warn", hidden: !draft.browser.allowed_hosts.includes("*") }, t("set.sites.any"));
    const sites = h("textarea", { rows: 4, class: "mono", spellcheck: "false", value: draft.browser.allowed_hosts.join("\n"), oninput: () => {
      const hosts = sites.value.split(/[\s,]+/).filter(Boolean);
      set("browser", "allowed_hosts")(hosts);
      sitesHint.hidden = !hosts.includes("*");
    } });
    put(body,
      data.problem && h("p", { class: "ask-warning" }, icon("alert"), h("span", null, data.problem)),
      data.restart_needed && restartNote(data),
      section("model", t("set.model"),
        field(t("set.url"), text(draft.api.base_url, set("api", "base_url"), { type: "url", class: "mono" }), t("set.url.hint")),
        h("div", { class: "pair" }, field(t("set.model.name"), text(draft.api.model, set("api", "model"), { class: "mono" })), effortField(draft.api.reasoning_effort, set("api", "reasoning_effort"))),
        keyForm(data, load),
        h("details", null, h("summary", null, t("set.advanced")),
          h("div", { class: "pair" },
            field(t("set.effort.place"), select(["chat_template_kwargs", "top_level", "none"].map((name) => [name, t(`set.place.${name}`)]), draft.api.effort_location, set("api", "effort_location")), t("set.effort.place.hint")),
            field(t("set.tools"), select(["native", "text"].map((name) => [name, t(`set.tools.${name}`)]), draft.api.tool_mode, set("api", "tool_mode")))),
          h("div", { class: "pair three" }, number("api.context_tokens"), number("api.max_output_tokens"), number("api.timeout_seconds")),
          flag("api", "stream", t("set.stream")), flag("api", "images", t("set.images")),
          path("api", "ca_file", t("set.ca"), t("set.ca.hint")), path("api", "proxy", t("set.proxy"), t("set.proxy.hint"))),
        h("h3", null, t("check.title")), h("p", { class: "hint" }, t("check.text")),
        checkPanel({ before: () => {
          if (dirty()) toast(t("check.save.first"), "bad");
          return !dirty();
        }, use: ({ group, name, value }) => {
          set(group, name)(value);
          draw();
          toast(t("check.used"));
        } })),
      section("instructions", t("set.instructions"), own),
      section("learning", t("set.learning"), learning.node, h("p", null, h("a", { href: "#/learned" }, t("learned.title")))),
      section("tray", t("tray.title"), tray, app.state?.tray ? h("p", { class: "hint" }, t("set.notify.tray")) : notifyToggle()),
      section("access", t("set.access"),
        at("folders", h("div", { class: "field" }, h("span", { class: "label" }, t("set.allowed")), h("p", { class: "hint" }, t("set.allowed.hint")), folderList(draft.files.allowed, set("files", "allowed"), { first: true }))),
        at("denied", h("div", { class: "field" }, h("span", { class: "label" }, t("set.denied")), h("p", { class: "hint" }, t("set.denied.hint")), folderList(draft.files.denied, set("files", "denied")))),
        at("commands", h("div", null, flag("shell", "enabled", t("set.shell"), t("set.shell.hint")), commands.node)),
        at("browser", flag("browser", "enabled", t("set.browser"))),
        at("sites", h("div", null, field(t("set.sites"), sites, t("set.sites.hint")), sitesHint)),
        field(t("set.channel"), select(["chromium", "chrome", "msedge"].map((name) => [name, t(`set.channel.${name}`)]), draft.browser.channel, set("browser", "channel"))),
        flag("browser", "headless", t("set.headless")), flag("browser", "downloads", t("set.downloads")),
        at("desktop", flag("desktop", "enabled", t("set.desktop"), t("set.desktop.hint")))),
      section("signins", t("signins.title"), h("p", { class: "hint" }, t("signins.hint")), signins),
      section("connectors", t("conn.title"), h("p", { class: "hint" }, t("conn.hint")), connectors),
      draft.self_edit && section("self", t("set.self"), flag("self_edit", "enabled", t("set.self.enabled"), t("set.self.hint")),
        h("p", null, h("a", { href: "#/updates" }, t("set.self.updates")))),
      section("limits", t("set.limits"), h("div", { class: "pair three" }, number("limits.max_steps"), number("limits.max_active_seconds", 60), number("limits.max_tokens"),
        number("limits.command_timeout"), number("limits.max_command_timeout"),
        field(t("set.workers"), h("input", { type: "number", min: 1, max: 16, value: draft.workers, oninput: (event) => { draft.workers = Math.round(Number(event.target.value)); drawBar(); } })))),
      section("page", t("set.page"),
        h("div", { class: "pair" }, number("web.session_hours"), at("port", number("web.port"))),
        at("network", h("details", null, h("summary", null, t("set.network")), path("web", "host", t("set.host"), t("set.host.hint")),
          path("web", "tls_cert", t("set.cert")), path("web", "tls_key", t("set.certkey")))),
        h("div", { class: "actions" }, button(t("set.shortcut"), { icon: "plus", onclick: (event) => act(event.currentTarget, async () => {
          await post("shortcut");
          toast(t("set.shortcut.done"));
        }) }), button(t("set.signout"), { onclick: async () => {
          await act(null, signOut);
          app.signedOut();
        } }))),
      section("password", t("set.password"), h("p", { class: "hint" }, t("set.password.hint")), h("p", { class: "hint" }, t("set.password.private")), h("p", { class: "hint" }, t("set.password.sees")), passwordForm(data.has_password, load)),
      section("data", t("set.data"), number("limits.retention_days"), h("p", { class: "hint" }, t("set.retention.hint")), dataSize()),
      section("files", t("set.files"), h("dl", null, h("dt", null, t("set.file.config")), h("dd", null, h("code", null, reveal(data.file))),
        h("dt", null, t("set.file.data")), h("dd", null, h("code", null, reveal(data.data_dir))))));
  }

  narrow.addEventListener?.("change", drawNav);
  drawNav();
  load();
  const screen = { node, update: () => {
    commands.look();
    learning.look();
    connectors.update();
  }, async mayLeave() {
    if ((dirty() || own.changed() || typed()) && !(await confirmBox(t("set.leave.title"), t("set.leave.text"), t("notes.discard")))) return false;
    forget("instructions");
    return true;
  }, async open([next]) {
    const page = pageOf(next) || "";
    if (page !== shown) {
      if (!(await screen.mayLeave())) {
        history.replaceState(null, "", `#/settings${shown ? `/${shown}` : ""}`);
        return;
      }
      own.undo();
      shown = page;
      node.parentNode?.scrollTo?.(0, 0);
      if (data) take(data);
    }
    part = next;
    land();
  }, leave: () => narrow.removeEventListener?.("change", drawNav) };
  return screen;
}

function restartNote(data) {
  return h("div", { class: "note-bar" }, icon("refresh"), h("span", null, t(data.can_restart ? "set.restart.text" : "set.restart.manual"),
    data.page_moves && h("small", null, " ", t("set.restart.moves", { url: atPort(data.page_url) }))),
    data.can_restart && button(t("set.restart"), { small: true, kind: "primary", onclick: (event) => act(event.currentTarget, () => app.restart({}, data.page_moves ? atPort(data.page_url) : null)) }));
}

/** Bytes on disk. Looking them up takes a moment, so it happens once, when this screen opens. */
function dataSize() {
  const box = h("div", null, spinner());
  const load = () => get("settings/data").then(({ bytes }) => {
    const { total, ...parts } = bytes;
    put(box, h("p", null, t("set.data.total"), " ", h("strong", null, fileSize(total))),
      h("dl", { class: "sizes" }, Object.entries(parts).filter(([, value]) => value > 0).sort((a, b) => b[1] - a[1])
        .map(([name, value]) => [h("dt", null, t(`size.${name}`)), h("dd", null, fileSize(value))])),
      parts.trash > 0 && h("div", { class: "actions" }, button(t("trash.show"), { small: true, icon: "trash", onclick: () => trashDialog(parts.trash, load) })));
  }).catch((error) => put(box, h("p", { class: "problem" }, error.message)));
  load();
  return box;
}

const SHORT_KEY = 12; // the same limit as in buddy/audit.py

/** A warning for a key that is too short to be hidden: masking it would also hide ordinary words. */
export function keyNote(input, saved = false) {
  const note = h("p", { class: "ask-warning key-note", role: "status" }, icon("alert"), h("span", null, t("set.key.short")));
  const look = () => { note.hidden = input.value.trim() ? input.value.trim().length >= SHORT_KEY : !saved; };
  input.addEventListener("input", look);
  look();
  return note;
}

function keyForm(data, load) {
  const input = h("input", { type: "password", autocomplete: "off", spellcheck: "false" });
  const save = button(t("set.key.save"), { type: "submit" });
  return h("form", { class: "key-form", onsubmit: (event) => {
    event.preventDefault();
    if (!input.value.trim()) return input.focus();
    return act(save, async () => {
      await post("settings/key", { key: input.value });
      input.value = "";
      toast(t("set.key.done"));
      load();
    });
  } }, field(`${t("set.key")}`, input, t(`set.key.${data.key || "none"}`, { name: data.key_env })), save, keyNote(input, data.key_unprotected));
}

function notifyToggle() {
  const node = toggle(t("set.notify"), Boolean(app.state?.notify), async (on) => {
    const input = node.querySelector("input");
    if (on && globalThis.Notification?.permission !== "granted") {
      const answer = await globalThis.Notification?.requestPermission();
      if (answer !== "granted") {
        input.checked = false;
        toast(t("set.notify.blocked"), "bad");
        return;
      }
    }
    await act(null, () => post("settings/notify", { on }));
    app.refresh();
  });
  return node;
}

/** One text for every task. Only the user writes it, here. What is typed goes along when the page moves to a new address. */
function instructionsPart() {
  const box = h("textarea", { rows: 6, dir: "auto", spellcheck: "true", placeholder: t("set.instructions.example") });
  const count = h("span", { class: "muted small" });
  const save = button(t("set.instructions.save"), { type: "submit", disabled: true });
  const old = h("p", { class: "warn", hidden: true }, t("set.instructions.old"));
  const other = h("div", { class: "note-bar", role: "alert", hidden: true });
  let saved = "";
  let at = null; // when the text was saved that this window knows
  const look = () => {
    save.disabled = box.value === saved && old.hidden;
    count.textContent = box.value.length > box.maxLength * 0.8 ? t("set.instructions.left", { n: (box.maxLength - box.value.length).toLocaleString("en-GB") }) : "";
  };
  const typed = () => {
    if (box.value === saved) forget("instructions");
    else keep("instructions", JSON.stringify({ body: box.value, at }));
    look();
  };
  /** Another window has saved another text. Both are shown, and nothing is lost. */
  function clash(text, when) {
    other.hidden = false;
    put(other, icon("alert"), h("div", null, h("p", null, t("set.instructions.clash")), h("pre", { class: "wrap" }, reveal(text || t("set.instructions.empty"))),
      h("div", { class: "actions" }, button(t("set.instructions.mine"), { small: true, onclick: () => {
        at = when;
        saved = text;
        other.hidden = true;
        typed();
        save.focus();
      } }), button(t("set.instructions.theirs"), { small: true, onclick: () => {
        at = when;
        saved = box.value = text;
        other.hidden = true;
        typed();
        box.focus();
      } }))));
  }
  function take(found, mine = null) {
    [saved, at] = [found.text, found.at];
    old.hidden = !found.from_copy;
    box.maxLength = found.limit;
    box.value = mine ? mine.body : saved;
    if (mine && mine.at !== at && mine.body !== saved) clash(saved, at);
    typed();
  }
  box.addEventListener("input", typed);
  get("settings/instructions").then((found) => take(found, keptWords("instructions") && JSON.parse(keptWords("instructions")))).catch((error) => { count.textContent = error.message; });
  const node = h("form", { onsubmit: (event) => {
    event.preventDefault();
    act(save, async () => {
      take(await post("settings/instructions", { text: box.value, at }));
      toast(t("set.instructions.saved"));
      app.refresh();
    }, (error) => {
      if (error.code === "instructions_changed") clash(error.extra.text, error.extra.at);
      else toast(error.message, "bad");
    }).then(look);
  } }, old, other, field(t("set.instructions.label"), box, t("set.instructions.hint")), h("div", { class: "actions" }, save, count));
  node.changed = () => box.value !== saved;
  node.undo = () => {
    box.value = saved;
    typed();
  };
  return node;
}

/** The icon beside the clock, and starting with Windows. Both work at once and are off until the user wants them. */
export function trayPart() {
  const body = h("div", null, spinner());
  function draw(now) {
    if (!now.available) return put(body, h("p", { class: "hint" }, t("tray.none")));
    const part = (name) => {
      const node = toggle(t(`tray.${name}`), now[name], async (on) => {
        const input = node.querySelector("input");
        input.disabled = true;
        const done = await act(null, () => post("settings/tray", { [name]: on }));
        draw(done || now);
        body.querySelector(`[data-focus="${name}"]`)?.focus(); // for somebody who works with the keyboard
      }, t(`tray.${name}.hint`));
      node.querySelector("input").setAttribute("data-focus", name);
      return node;
    };
    return put(body, part("icon"), now.icon && part("words"), part("startup"), now.startup && !now.icon && h("p", { class: "warn" }, t("tray.unseen")));
  }
  if (app.state && !app.state.here) put(body, h("p", { class: "hint" }, t("error.link_local")));
  else get("settings/tray").then(draw).catch((error) => put(body, h("p", { class: "problem" }, error.message)));
  return body;
}

/** This one is not part of the draft: it takes effect at once, in every window. */
function commandsToggle() {
  const node = toggle(t("commands.label"), Boolean(app.state?.all_commands), async (on) => {
    input.disabled = true;
    const done = await act(null, () => setAllCommands(on));
    input.disabled = false;
    if (done) toast(t(on ? "commands.on" : "commands.off"));
    await app.refresh();
    look();
  }, t("commands.hint"));
  const input = node.querySelector("input");
  const look = () => { if (!input.disabled) input.checked = Boolean(app.state?.all_commands); };
  return { node, look };
}

/** The optional password. Whoever is signed in can do everything already, so the current one is not asked for. */
function passwordForm(exists, load) {
  const make = () => h("input", { type: "password", autocomplete: "new-password", required: true, maxlength: 1024 });
  const [fresh, repeat] = [make(), make()];
  const problem = h("p", { class: "problem", role: "alert" });
  const go = button(t(exists ? "set.password.change" : "set.password.set"), { type: "submit" });
  const saved = async (session, words) => {
    await keepSession(session);
    toast(t(words));
    app.reconnect();
    load();
  };
  const remove = exists && button(t("set.password.remove"), { onclick: async () => {
    if (!(await confirmBox(t("set.password.remove.title"), t("set.password.remove.text"), t("set.password.remove")))) return;
    await act(remove, async () => saved(await post("settings/password/remove", { window: windowName() }), "set.password.removed"));
  } });
  return h("form", { onsubmit: (event) => {
    event.preventDefault();
    if (fresh.value !== repeat.value) return put(problem, t("set.password.differ"));
    return act(go, async () => saved(await post("settings/password", { new: fresh.value, window: windowName() }), "set.password.done"), (error) => put(problem, error.message));
  } }, h("p", null, t(exists ? "set.password.is" : "set.password.none")),
  h("div", { class: "pair" }, field(t("set.password.new"), fresh, t("set.password.rule")), field(t("set.password.repeat"), repeat)), problem, h("div", { class: "actions" }, go, remove));
}
