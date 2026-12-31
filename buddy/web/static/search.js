// Search over everything: one field, and each result leads to its place. It opens from the top of every page and with Ctrl+K.

import { h, put, icon, reveal, line, spinner, dialog, ago } from "./dom.js";
import { t, has } from "./strings.js";
import { get } from "./net.js";
import { app } from "./app.js";

const KINDS = [["task", "tasks"], ["group", "groups"], ["note", "notes"]];
let shown = null;

/** The words that were found stand out. The places are counted in characters, and an emoji is one of them. */
function marked(words, spots) {
  const all = Array.from(words);
  const out = [];
  let at = 0;
  for (const [begin, end] of spots) {
    if (begin < at) continue;
    out.push(reveal(all.slice(at, begin).join("")), h("mark", null, reveal(all.slice(begin, end).join(""))));
    at = end;
  }
  out.push(reveal(all.slice(at).join("")));
  return h("span", { dir: "auto" }, out);
}

export function searchDialog() {
  if (shown || document.querySelector("dialog[open]")) return;
  let turn = 0;
  let timer = 0;
  let answered = ""; // the words that the results belong to
  let first = false; // Enter was pressed before their results were there
  const results = h("div", { class: "found", role: "group", "aria-label": t("search.results") });
  const note = h("p", { class: "hint", role: "status" });
  const box = h("input", { type: "search", placeholder: t("search.placeholder"), "aria-label": t("search.title"), autofocus: true, maxlength: 200, dir: "auto", oninput: () => {
    first = false;
    clearTimeout(timer);
    timer = setTimeout(look, 200);
  } });

  const go = (to) => (event) => {
    event?.preventDefault();
    shown?.close();
    if (location.hash === `#/${to}`) history.replaceState(null, "", "#/"); // the same place once more
    app.go(to);
  };
  const link = (to, props, ...rest) => h("a", { href: `#/${to}`, onclick: go(to), ...props }, rest);
  const who = (place, kind) => (kind === "note" ? "" : !place.buddy && has(`search.who.${place.who}`) ? t(`search.who.${place.who}`) : place.who);

  function row(hit) {
    const page = KINDS.find(([kind]) => kind === hit.kind)[1];
    const place = (one) => (hit.kind === "note" ? `notes/${hit.id}` : `${page}/${hit.id}/${one.n}`);
    return h("li", null, link(hit.places.length ? place(hit.places[0]) : `${page}/${hit.id}`, { class: "found-title" }, h("strong", null, marked(hit.title, hit.spots)), h("small", { class: "muted" }, ago(hit.at))),
      hit.places.map((one) => link(place(one), { class: "found-place" }, who(one, hit.kind) && h("small", { class: "muted" }, line(who(one, hit.kind)), ": "), marked(one.text, one.spots))));
  }

  async function look() {
    const words = box.value.trim();
    const mine = ++turn;
    if (!words) {
      put(results);
      put(note, t("search.hint"));
      return;
    }
    if (!results.firstChild) put(results, spinner());
    try {
      const { hits, behind } = await get(`search?q=${encodeURIComponent(words)}`);
      if (mine !== turn) return;
      answered = words;
      put(results, KINDS.map(([kind, page]) => [page, hits.filter((hit) => hit.kind === kind)]).filter(([, some]) => some.length).map(([page, some]) => h("section", null, h("h3", null, icon(page === "groups" ? "group" : page === "notes" ? "note" : "tasks"), t(`nav.${page}`)), h("ul", null, some.map(row)))));
      put(note, [!hits.length && t("search.none"), behind && t("search.behind")].filter(Boolean).join(" "));
      if (first) results.querySelector("a")?.click();
      first = false;
    } catch (error) {
      if (mine !== turn) return;
      put(results);
      put(note, error.message);
    }
  }

  const step = (event) => {
    const links = [...results.querySelectorAll("a")];
    const now = links.indexOf(document.activeElement);
    if (event.key === "Enter" && event.target === box) {
      event.preventDefault();
      if (box.value.trim() === answered) links[0]?.click();
      else { // never a result of the words before
        clearTimeout(timer);
        first = true;
        look();
      }
    } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      const next = now + (event.key === "ArrowDown" ? 1 : -1);
      if (next < 0) box.focus();
      else links[Math.min(next, links.length - 1)]?.focus();
    }
  };
  put(note, t("search.hint"));
  shown = dialog(t("search.title"), () => h("div", { class: "dialog-body", onkeydown: step }, h("label", { class: "search" }, icon("search"), box), note, results), { wide: true });
  shown.addEventListener("close", () => {
    clearTimeout(timer);
    turn += 1;
    shown = null;
  });
}

document.addEventListener("keydown", (event) => {
  if (event.key.toLowerCase() !== "k" || !(event.ctrlKey || event.metaKey) || event.altKey || event.shiftKey || !app.state) return;
  event.preventDefault(); // the browser would go to its own search
  searchDialog();
});
