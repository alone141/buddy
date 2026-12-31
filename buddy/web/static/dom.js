// Small helpers that build the page from nodes. Nothing here, or anywhere else, parses HTML text.

import { t } from "./strings.js";

const SVG = "http://www.w3.org/2000/svg";

/** h("button", {class: "primary", onclick: fn}, "Text", node, ...) */
export function h(tag, props, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(props || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (name.startsWith("on")) node.addEventListener(name.slice(2), value);
    else if (name === "class") node.className = value;
    else if (name === "value") node.value = value;
    else if (name === "checked" || name === "selected" || name === "disabled" || name === "open") node[name] = value;
    else node.setAttribute(name, value === true ? "" : String(value));
  }
  add(node, children);
  return node;
}

export function add(node, children) {
  for (const child of children) {
    if (child === null || child === undefined || child === false) continue;
    if (Array.isArray(child)) add(node, child);
    else node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

export const put = (node, ...children) => add(clear(node), children);

export function clear(node) {
  while (node.firstChild) node.firstChild.remove();
  return node;
}

const ICONS = {
  tasks: "M3.5 4.5h13v9h-7l-3.5 3v-3H3.5z",
  group: "M7 9.500a2.700 2.700 0 1 0 0-5.400 2.700 2.700 0 0 0 0 5.400zM2.500 16c0-2.600 2-4.300 4.500-4.300s4.500 1.700 4.500 4.300M13 9.300a2.300 2.300 0 1 0-1-4.400M13.600 11.800c2.200 0 3.900 1.600 3.900 4.200",
  hand: "M10 3a6 6 0 0 0-6 6v3l-1.2 2.2h14.4L16 12V9a6 6 0 0 0-6-6zM8 16.6a2.1 2.1 0 0 0 4 0",
  clock: "M10 3a7 7 0 1 0 0 14 7 7 0 0 0 0-14zM10 6v4.2l2.8 1.7",
  note: "M4.5 3.5h11v9l-4 4h-7zM15.5 12.5h-4v4M7 7h6M7 10h4",
  skill: "M4 4.2c2.3-.6 4.3-.4 6 .9 1.700-1.300 3.700-1.500 6-.9v11c-2.300-.6-4.300-.4-6 .9-1.700-1.300-3.700-1.500-6-.9zM10 5.100v11",
  rule: "M10 2.800 16 5v4.800c0 3.500-2.400 6-6 7.400-3.600-1.400-6-3.900-6-7.400V5zM7.300 9.900l2 2 3.500-3.800",
  program: "M3 4h14v12H3zM6 8l2.200 2L6 12M10.500 12.500h3.500",
  log: "M7 5h10M7 10h10M7 15h10M3.500 5h.01M3.500 10h.01M3.500 15h.01",
  settings: "M3 6h7M14 6h3M3 14h3M10 14h7M12 4v4M8 12v4",
  stop: "M5.500 5.500h9v9h-9z",
  play: "M6.500 4.500v11l9-5.500z",
  plus: "M10 4v12M4 10h12",
  send: "M10 16V4.500M5 9.500l5-5 5 5",
  down: "M5.500 8l4.500 4.500L14.500 8",
  right: "M8 5.500 12.500 10 8 14.500",
  back: "M12 4.500 6.500 10l5.500 5.500",
  check: "M4.500 10.500l3.500 3.500 7.500-8",
  close: "M5 5l10 10M15 5 5 15",
  alert: "M10 3.500 17.500 16.500h-15zM10 8.500v3.500M10 14.200h.01",
  search: "M9 3.500a5.500 5.500 0 1 0 0 11 5.500 5.500 0 0 0 0-11zM13 13l4 4",
  folder: "M2.500 5h5l1.500 2h8.500v8.500h-15z",
  file: "M5 3h6.500L15 6.500V17H5zM11.500 3v3.500H15",
  clip: "M14.500 9.500l-5 5a3 3 0 0 1-4.300-4.300l6-6a2 2 0 0 1 2.900 2.900l-6 6a1 1 0 0 1-1.400-1.400l5-5",
  picture: "M3 4h14v12H3zM3 13.500l4-4 3.500 3.500 2.500-2.500 4 4M13 7.500h.01",
  save: "M10 3.500V13M6 9.500l4 4 4-4M4 16.500h12",
  pin: "M7.500 3.500h5l-.8 5 2.300 2.500H6l2.300-2.500zM10 11v5.500",
  globe: "M10 3a7 7 0 1 0 0 14 7 7 0 0 0 0-14zM3 10h14M10 3c4 4.300 4 9.700 0 14M10 3c-4 4.300-4 9.700 0 14",
  screen: "M3 4h14v9.500H3zM7 17h6M10 13.500V17",
  edit: "M4 16l.8-3.600 8.500-8.500 2.800 2.800-8.500 8.500z",
  trash: "M4 6h12M8 6V4h4v2M5.500 6l.8 10.500h7.400L14.500 6",
  question: "M10 3a7 7 0 1 0 0 14 7 7 0 0 0 0-14zM8 8.200c.2-2.700 4.200-2.500 4 0-.1 1.300-2 1.500-2 3M10 13.800h.01",
  branch: "M6 4v8a3 3 0 0 0 3 3h6M6 8h9M12.500 5.500 15 8l-2.500 2.500M12.500 12.500 15 15l-2.500 2.500",
  more: "M4.500 10h.01M10 10h.01M15.500 10h.01",
  copy: "M7 7h9v9H7zM4 13V4h9",
  expand: "M4 8V4h4M16 12v4h-4M4 4l5 5M16 16l-5-5",
  refresh: "M16 10a6 6 0 1 1-1.800-4.300M16.500 3v3.500H13",
  tool: "M12.800 3.500a4 4 0 0 0-4.300 5.200L3.500 13.700l2.800 2.800 5-5a4 4 0 0 0 5.200-4.300l-2.300 2.300-2.500-.7-.7-2.500z",
  pause: "M7 5v10M13 5v10",
  power: "M10 3v7M6 5.500a6 6 0 1 0 8 0",
  update: "M10 13V3.500M6 7.500l4-4 4 4M4 12v4.500h12V12",
  shield: "M10 2.800 16 5v4.800c0 3.500-2.400 6-6 7.400-3.600-1.400-6-3.900-6-7.400V5z",
};

export function icon(name, className = "") {
  const svg = document.createElementNS(SVG, "svg");
  svg.setAttribute("viewBox", "0 0 20 20");
  svg.setAttribute("class", `icon ${className}`);
  svg.setAttribute("aria-hidden", "true");
  const path = document.createElementNS(SVG, "path");
  path.setAttribute("d", ICONS[name] || ICONS.tool);
  svg.append(path);
  return svg;
}

/** Buddy's face. data-mood on it shows the state: idle, working, needs, paused, off. */
export function face(mood = "idle") {
  const svg = document.createElementNS(SVG, "svg");
  svg.setAttribute("viewBox", "0 0 32 32");
  svg.setAttribute("class", "face");
  svg.setAttribute("aria-hidden", "true");
  svg.dataset.mood = mood;
  const part = (cls, x, y, width, height, rx) => {
    const rect = document.createElementNS(SVG, "rect");
    for (const [name, value] of Object.entries({ class: cls, x, y, width, height, rx })) rect.setAttribute(name, value);
    return rect;
  };
  const eyes = document.createElementNS(SVG, "g");
  eyes.setAttribute("class", "eyes");
  eyes.append(part("eye", 9, 11, 4.5, 9, 2.25), part("eye", 18.5, 11, 4.5, 9, 2.25));
  svg.append(part("skin", 0, 0, 32, 32, 9), eyes);
  return svg;
}

export function button(label, options = {}) {
  const { icon: name, kind = "", onclick, small, title, ...rest } = options;
  return h("button", { type: "button", class: `button ${kind} ${small ? "small" : ""}`, onclick, title, ...rest },
    name && icon(name), label && h("span", null, label));
}

export function iconButton(name, label, onclick, extra = {}) {
  return h("button", { type: "button", class: "icon-button", "aria-label": label, title: label, onclick, ...extra }, icon(name));
}

/** A button with a few more things to do behind it: [{label, icon, run}]. ``opener`` is another button than the three dots. Works with the arrow keys and Escape. */
export function moreMenu(label, items, opener = null) {
  const list = h("div", { class: "menu", role: "menu", hidden: true });
  const toggle = opener || iconButton("more", label, null);
  for (const [name, value] of Object.entries({ "aria-haspopup": "menu", "aria-expanded": "false", "data-focus": opener ? "menu" : "more" })) toggle.setAttribute(name, value);
  toggle.addEventListener("click", () => show(list.hidden));
  const node = h("div", { class: "more-menu" }, toggle, list);
  const outside = (event) => !node.contains(event.target) && show(false);
  function show(on) {
    if (list.hidden === !on) return;
    list.hidden = !on;
    toggle.setAttribute("aria-expanded", String(on));
    document[on ? "addEventListener" : "removeEventListener"]("click", outside, true);
    if (on) list.querySelector("button")?.focus();
  }
  put(list, items.filter(Boolean).map((item) => h("button", { type: "button", role: "menuitem", onclick: () => {
    show(false);
    toggle.focus();
    item.run();
  } }, icon(item.icon), h("span", null, item.label))));
  node.addEventListener("keydown", (event) => {
    const all = [...list.querySelectorAll("button")];
    const step = { ArrowDown: 1, ArrowUp: -1 }[event.key];
    if (event.key === "Escape" && !list.hidden) {
      show(false);
      toggle.focus();
    } else if (step && !list.hidden) all[(all.indexOf(document.activeElement) + step + all.length) % all.length].focus();
    else return;
    event.preventDefault();
    event.stopPropagation();
  });
  return node;
}

// --- Text that cannot disguise itself -------------------------------------------------

// Characters that draw nothing, look like a plain space, or change how others are read or placed.
const HIDDEN = "\\u0600-\\u0605\\u06DD\\u070F\\u0890\\u0891\\u08E2\\u{110BD}\\u{110CD}\\u{13430}-\\u{1343F}\\u{1BCA0}-\\u{1BCA3}" +
  "\\u0000-\\u0008\\u000B-\\u001F\\u007F-\\u00A0\\u00AD\\u034F\\u061C\\u115F\\u1160\\u1680\\u17B4\\u17B5" +
  "\\u180B-\\u180F\\u2000-\\u200F\\u2028-\\u202F\\u205F-\\u206F\\u2800\\u3000\\u3164\\uFE00-\\uFE0F\\uFEFF\\uFFA0" +
  "\\uFFF0-\\uFFFB\\u{1D173}-\\u{1D17A}\\u{E0000}-\\u{E0FFF}";
// In running text, joiners and variation selectors belong to emoji and some scripts.
const HIDDEN_PROSE = "\\u0000-\\u0008\\u000B-\\u001F\\u007F-\\u009F\\u00AD\\u061C\\u115F\\u1160\\u180E\\u200B\\u200E\\u200F" +
  "\\u2028-\\u202E\\u2060-\\u206F\\u3164\\uFEFF\\uFFA0\\uFFF0-\\uFFFB\\u{E0000}-\\u{E0FFF}";
const STRICT = new RegExp(`([${HIDDEN}])\\1*|( {24,})|(\\n(?:[ \\t]*\\n){5,})`, "gu");
const PROSE = new RegExp(`([${HIDDEN_PROSE}])\\1*`, "gu");
// Whole other alphabets made of Latin shapes (full-width, mathematical, Roman numerals, ligatures), signs that
// look like ; / : and !, or a word. The Turkish letters are ordinary Latin ones and are never marked.
const WORDS = new RegExp("([\\uFF01-\\uFF5E\\u{1D400}-\\u{1D7FF}\\u2102\\u210A-\\u2113\\u2115\\u2119-\\u211D\\u2124\\u2128\\u212A-\\u2131" +
  "\\u2133\\u2134\\u2139\\u2145-\\u2149\\u2160-\\u217F\\u24B6-\\u24E9\\uFB00-\\uFB06\\u{1F130}-\\u{1F189}\\u037E\\u2044\\u2215\\u2236\\uA789\\u01C3]+)" +
  "|([\\p{L}\\p{N}\\p{M}]+)", "gu");
const FOREIGN = /[\p{Script=Cyrillic}\p{Script=Greek}]/u;
const LATIN = /[A-Za-z]/;
// Cyrillic and Greek letters with the shape of a Latin one. A word made only of these reads as Latin.
const TWINS = new Set("\u0430\u0432\u0435\u043a\u043c\u043d\u043e\u0440\u0441\u0442\u0443\u0445\u0456\u0457\u0451\u0458\u0455\u04bb\u0501\u051b\u051d\u04cf\u04af\u0433\u043f\u0438\u044c"
  + "\u0410\u0412\u0415\u041a\u041c\u041d\u041e\u0420\u0421\u0422\u0423\u0425\u0406\u0407\u0401\u0408\u0405\u04ae\u051a\u051c\u042c"
  + "\u03b1\u03b2\u03b3\u03b5\u03b7\u03b9\u03ba\u03bd\u03bf\u03c1\u03c4\u03c5\u03c7\u03c9\u03ac\u03ad\u03af\u03cc\u03cd"
  + "\u0391\u0392\u0395\u0396\u0397\u0399\u039a\u039c\u039d\u039f\u03a1\u03a4\u03a5\u03a7");

function looksLatin(word) {
  if (!FOREIGN.test(word)) return false;
  if (LATIN.test(word)) return true;
  for (const char of word) if (!TWINS.has(char) && !(char >= "0" && char <= "9")) return false;
  return true;
}

const PLAIN = /^[\t\n\x20-\x7e]*$/;
const GAP = / {24}|\n[ \t]*\n[ \t]*\n/;

const chip = (text, title) => h("span", { class: "hidden-char", title }, text);

/**
 * Text as nodes, with every hidden character written out. Strict text, used for anything the
 * user is asked to approve, also shows long gaps and letters that imitate Latin ones.
 */
export function reveal(text, { strict = false, line = false } = {}) {
  text = String(text ?? "").replace(/\r\n/g, "\n");
  if (line) text = text.split("\n").map((piece) => piece.trim()).filter(Boolean).join(" ");
  const out = document.createDocumentFragment();
  // Nearly every line is plain ASCII without gaps. Skipping the search there keeps long diffs fast.
  if (PLAIN.test(text) && !GAP.test(text)) {
    out.append(text);
    out.found = 0;
    return out;
  }
  let found = 0;
  const plain = (piece) => {
    if (!strict) return out.append(piece);
    let at = 0;
    for (const match of piece.matchAll(WORDS)) {
      if (match[2] !== undefined && !looksLatin(match[2])) continue;
      out.append(piece.slice(at, match.index), h("span", { class: "mixed", title: t("hidden.mixed") }, match[0]));
      at = match.index + match[0].length;
      found += 1;
    }
    out.append(piece.slice(at));
  };
  let at = 0;
  for (const match of text.matchAll(strict ? STRICT : PROSE)) {
    plain(text.slice(at, match.index));
    at = match.index + match[0].length;
    found += 1;
    if (match[1]) {
      const code = match[1].codePointAt(0).toString(16).toUpperCase().padStart(4, "0");
      const times = match[0].length / match[1].length;
      out.append(chip(times > 1 ? `U+${code} \u00d7 ${times}` : `U+${code}`, t("hidden.char")));
    } else if (match[2]) {
      out.append(chip(t("hidden.spaces", { n: match[2].length }), t("hidden.gap")));
    } else {
      out.append("\n", chip(t("hidden.lines", { n: match[0].split("\n").length - 2 }), t("hidden.gap")), "\n");
    }
  }
  plain(text.slice(at));
  out.found = found;
  return out;
}

/** One line of untrusted text, such as a task title. */
export const line = (text, props = {}) => h("span", { dir: "auto", ...props }, reveal(text, { line: true }));

const DIFF = /^(--- |\+\+\+ |@@ )/m;

const shortPath = (path) => {
  const parts = path.split("\\").filter(Boolean);
  const start = path.startsWith("\\\\") ? `\\\\${parts[0]}` : parts[0];
  return path.length > 32 && parts.length > 2 ? `${start}\\\u2026\\${parts.at(-1)}` : path;
};

/** Names for folders where space is short. The end of a path tells folders apart, so that part stays. */
export function shortPaths(paths) {
  const names = paths.map(shortPath);
  return names.map((name, index) => (names.indexOf(name) === names.lastIndexOf(name) ? name : paths[index]));
}

/** Untrusted monospace text with nothing left out. Diffs get coloured lines. */
export function codeText(text) {
  const pre = h("pre", { class: "code", tabindex: "0" });
  let found = 0;
  const strict = (piece) => {
    const nodes = reveal(piece, { strict: true });
    found += nodes.found;
    return nodes;
  };
  if (DIFF.test(text) && text.length < 400000) {
    for (const row of String(text).replace(/\r\n/g, "\n").split("\n")) {
      const kind = /^(\+\+\+|---|@@)/.test(row) ? "meta" : row[0] === "+" ? "plus" : row[0] === "-" ? "minus" : "";
      pre.append(h("span", { class: `row ${kind}` }, strict(row), "\n"));
    }
  } else {
    pre.append(strict(text));
  }
  pre.found = found;
  return pre;
}

// --- Lists that update in place -------------------------------------------------------

/** One item that cannot be drawn must not take the others with it. */
function made(item) {
  try {
    return item.make();
  } catch (error) {
    return h("p", { class: "problem" }, t("render.failed"), " ", String(error?.message || error));
  }
}

/**
 * Make parent's children match items: [{key, sig, make}]. A child whose key and sig are
 * unchanged keeps its node, so focus, scroll position and half-typed text survive.
 */
export function sync(parent, items) {
  const old = new Map();
  for (const node of parent.children) old.set(node.syncKey, node);
  let place = parent.firstChild;
  for (const item of items) {
    const sig = typeof item.sig === "string" ? item.sig : JSON.stringify(item.sig);
    let node = old.get(item.key);
    old.delete(item.key);
    if (!node || node.syncSig !== sig) {
      const focused = node?.contains(document.activeElement) ? document.activeElement.dataset.focus : null;
      const fresh = made(item);
      fresh.syncKey = item.key;
      fresh.syncSig = sig;
      if (node) {
        if (place === node) place = fresh;
        node.replaceWith(fresh);
        if (focused) fresh.querySelector(`[data-focus="${CSS.escape(focused)}"]`)?.focus();
      }
      node = fresh;
    }
    if (place === node) place = node.nextSibling;
    else parent.insertBefore(node, place);
  }
  for (const node of old.values()) node.remove();
}

// --- Times and sizes ------------------------------------------------------------------

const LOCALE = "en-GB";
const day = (date) => new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime();

export function clockTime(seconds) {
  return new Date(seconds * 1000).toLocaleTimeString(LOCALE, { hour: "2-digit", minute: "2-digit" });
}

export function dayName(seconds) {
  const date = new Date(seconds * 1000);
  const days = Math.round((day(date) - day(new Date())) / 86400000);
  if (days === 0) return t("time.today");
  if (days === -1) return t("time.yesterday");
  if (days === 1) return t("time.tomorrow");
  const sameYear = date.getFullYear() === new Date().getFullYear();
  return date.toLocaleDateString(LOCALE, { weekday: "short", day: "numeric", month: "short", ...(sameYear ? {} : { year: "numeric" }) });
}

export const dayAndTime = (seconds) => `${dayName(seconds)}, ${clockTime(seconds)}`;
export const fullTime = (seconds) => new Date(seconds * 1000).toLocaleString(LOCALE);

export function ago(seconds) {
  const past = Date.now() / 1000 - seconds;
  if (past < 60) return t("time.now");
  if (past < 3600) return t("time.minutes", { n: Math.floor(past / 60) });
  if (past < 12 * 3600 && dayName(seconds) === t("time.today")) return t("time.hours", { n: Math.floor(past / 3600) });
  return dayAndTime(seconds);
}

export function duration(seconds) {
  if (seconds < 1) return t("time.short");
  if (seconds < 60) return t("time.s", { n: Math.round(seconds) });
  if (seconds < 3600) return t("time.m", { n: Math.round(seconds / 60) });
  return t("time.hm", { h: Math.floor(seconds / 3600), m: Math.round((seconds % 3600) / 60) });
}

// --- Messages and dialogs -------------------------------------------------------------

export function toast(text, kind = "") {
  let area = document.getElementById("toasts");
  if (!area) {
    area = h("div", { id: "toasts", role: "status", "aria-live": "polite" });
    document.body.append(area);
  }
  const node = h("div", { class: `toast ${kind}` }, h("span", null, text),
    iconButton("close", t("close"), () => node.remove()));
  area.append(node);
  setTimeout(() => node.remove(), kind === "bad" ? 10000 : 5000);
}

/** A modal dialog. build(close) returns its content. Escape closes it and focus goes back. */
const openDialogs = new Set(); // how to close each of them without a question

/** The page goes away behind them. Whoever waits for their end still hears of it. */
export const closeDialogs = () => [...openDialogs].reverse().forEach((close) => close());

/** ``mayClose`` is asked before Escape, the cross and Cancel close it. ``build`` gets (close, leave): ``close`` asks nothing. */
export function dialog(title, build, { wide = false, mayClose = null } = {}) {
  const before = document.activeElement;
  const node = h("dialog", { class: wide ? "wide" : "", "aria-label": title });
  let allowed = !mayClose;
  let asking = false;
  const close = () => {
    allowed = true;
    node.close();
  };
  const leave = async () => {
    if (asking) return;
    asking = true;
    if (allowed || (await mayClose())) close();
    asking = false;
  };
  node.addEventListener("keydown", (event) => { // a browser may close two dialogs with one Escape
    if (event.key !== "Escape" || event.defaultPrevented || event.isComposing) return;
    event.preventDefault();
    leave();
  });
  node.addEventListener("cancel", (event) => {
    if (allowed || !event.cancelable || (event.target && event.target !== node)) return;
    event.preventDefault();
    leave();
  });
  node.addEventListener("close", (event) => {
    if (event.target && event.target !== node) return;
    if (!allowed && node.isConnected) { // after a second Escape in a row, a browser closes it without asking the page
      node.showModal();
      leave();
      return;
    }
    openDialogs.delete(close);
    node.remove();
    before?.focus?.();
  });
  add(node, [h("header", null, h("h2", null, title), iconButton("close", t("close"), leave)), build(close, leave)]);
  document.body.append(node);
  openDialogs.add(close);
  node.showModal();
  node.querySelector("[autofocus]")?.focus();
  return node;
}

/** Ask before something that cannot be taken back. Resolves to true or false. */
export function confirmBox(title, text, action, kind = "danger") {
  return new Promise((resolve) => {
    const node = dialog(title, (close) => h("div", { class: "dialog-body" }, h("p", null, text),
      h("div", { class: "actions end" }, button(t("cancel"), { autofocus: kind === "danger", onclick: close }),
        button(action, { kind, autofocus: kind !== "danger", onclick: () => { resolve(true); close(); } }))));
    node.addEventListener("close", () => resolve(false)); // no effect after a yes
  });
}

export const spinner = (text = t("loading")) => h("p", { class: "loading", role: "status" }, h("i", { class: "dots" }), text);

export function empty(name, title, text, ...actions) {
  return h("div", { class: "empty" }, icon(name), h("h2", null, title), text && h("p", null, text), actions);
}

/** Run an action from a button: disable it meanwhile and show a refusal in plain words. */
export async function act(node, work, onError) {
  if (node?.disabled) return undefined;
  if (node) {
    node.disabled = true;
    node.setAttribute("aria-busy", "true");
  }
  try {
    return await work();
  } catch (error) {
    if (onError) onError(error);
    else toast(error.message, "bad");
    return undefined;
  } finally {
    if (node) {
      node.disabled = false;
      node.removeAttribute("aria-busy");
    }
  }
}
