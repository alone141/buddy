// "@" in a group's message box: who is meant, and a short list to pick from.

import { h, put, icon, line } from "./dom.js";
import { t } from "./strings.js";
import { buddyFace } from "./buddies.js";

const EVERYONE = "everyone";
// The same rules as in buddy/groups.py, which decides: the four kinds of i count as one letter, and a space may be written as _ or -.
const low = (words) => words.replace(/[İIı]/g, "i").toLowerCase();
const joined = /[\p{L}\p{N}_]/u;
const named = (pattern) => new RegExp(`(?<![\\p{L}\\p{N}_])@${pattern}(?![\\p{L}\\p{N}_])`, "gu");

/** The members that a text names with "@", or "everyone". The longest name counts, so "@Ada Lou" is not "Ada". */
export function mentioned(words, members) {
  let rest = low(words);
  if (named("(?:everyone|herkes)").test(rest)) return EVERYONE;
  const found = new Set();
  for (const member of [...members].sort((a, b) => b.name.length - a.name.length)) {
    const parts = low(member.name).split(/[ _-]+/).filter(Boolean);
    const pattern = named(parts.join("[ _-]+"));
    if (parts.length && pattern.test(rest)) {
      found.add(member);
      pattern.lastIndex = 0;
      rest = rest.replace(pattern, " ");
    }
  }
  return members.filter((member) => found.has(member));
}

/** The list above the box. Arrow keys, Enter or Tab, and Escape work in it, while the box keeps the focus. ``done`` runs after a pick. */
export function mentions(box, members, done) {
  const list = h("ul", { class: "mentions", role: "listbox", id: "mentions", "aria-label": t("groups.members"), hidden: true });
  const input = box.box;
  let options = [];
  let chosen = 0;
  let from = -1;
  for (const [name, value] of Object.entries({ role: "combobox", "aria-autocomplete": "list", "aria-controls": "mentions", "aria-expanded": "false" })) input.setAttribute(name, value);

  function close() {
    list.hidden = true;
    options = [];
    input.setAttribute("aria-expanded", "false");
    input.removeAttribute("aria-activedescendant");
  }

  function look() {
    const until = input.selectionStart ?? input.value.length;
    const before = input.value.slice(0, until);
    from = before.lastIndexOf("@");
    const typed = before.slice(from + 1);
    if (from < 0 || (from > 0 && joined.test(before[from - 1])) || typed.length > 30 || typed.includes("\n")) return close();
    options = [...members().map((member) => ({ name: member.name, member })), { name: EVERYONE, member: null }].filter((option) => low(option.name).startsWith(low(typed)));
    if (!options.length || options.some((option) => low(option.name) === low(typed))) return close();
    chosen = Math.min(chosen, options.length - 1);
    return draw();
  }

  function draw() {
    put(list, options.map((option, index) => h("li", { role: "option", id: `mention-${index}`, "aria-selected": String(index === chosen), onmousedown: (event) => {
      event.preventDefault(); // the box keeps the focus
      take(option);
    } }, option.member ? buddyFace(option.member, "small") : icon("group"), line(option.name), option.member?.lead && h("small", null, t("groups.lead")))));
    list.hidden = false;
    list.children[chosen]?.scrollIntoView({ block: "nearest" });
    input.setAttribute("aria-expanded", "true");
    input.setAttribute("aria-activedescendant", `mention-${chosen}`);
  }

  function take(option) {
    const until = input.selectionStart ?? input.value.length;
    const start = `${input.value.slice(0, from)}@${option.name} `;
    box.fill(start + input.value.slice(until).replace(/^ /, ""));
    input.setSelectionRange(start.length, start.length);
    chosen = 0;
    close();
    done();
  }

  input.addEventListener("input", look);
  input.addEventListener("blur", close);
  box.first = (event) => {
    if (list.hidden || event.isComposing) return false;
    const step = { ArrowDown: 1, ArrowUp: -1 }[event.key];
    if (step) {
      chosen = (chosen + step + options.length) % options.length;
      draw();
    } else if (event.key === "Enter" || event.key === "Tab") take(options[chosen]);
    else if (event.key === "Escape") close();
    else return false;
    event.preventDefault();
    return true;
  };
  return list;
}
