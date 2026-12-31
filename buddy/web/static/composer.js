// The one box to write in: for a new task, and for a task in any state. Files come by button, drop or paste.

import { h, put, icon, iconButton, line, act, toast } from "./dom.js";
import { t } from "./strings.js";
import { post, upload, randomName } from "./net.js";
import { allWords, keep } from "./unsent.js";
import { app } from "./app.js";

export const MOST_FILES = 20;
const MOST_BYTES = 50 * 1024 * 1024;

// What is typed and chosen, and not sent yet: {text, files, key}. It outlives a change of screen.
const drafts = new Map();

const draftOf = (key) => {
  if (!drafts.has(key)) drafts.set(key, { text: "", files: [], mark: "" });
  return drafts.get(key);
};
export const dropDraft = (key) => drafts.delete(key);
export const setDraft = (key, text) => { draftOf(key).text = text; };
export const draftText = (key) => drafts.get(key)?.text || "";

const AT_ONCE = 2; // Buddy takes three, and another window may be sending as well
let sending = 0;
const queue = [];
const turn = () => (sending < AT_ONCE ? (sending += 1, Promise.resolve()) : new Promise((done) => { queue.push(done); }));
const over = () => { if (queue.length) queue.shift()(); else sending -= 1; };

// Buddy removes copies that no message has after a day. The ones in a message that is still open are kept.
const holdFiles = () => {
  const paths = [...drafts.values()].flatMap((draft) => draft.files.map((file) => file.path)).filter(Boolean);
  if (paths.length) post("tasks/uploads/keep", { paths }).catch(() => {}); // tried again in an hour
};
setInterval(holdFiles, 3600000);

/** To take along when the page changes its address. A file that was still on its way has to be chosen again. */
export const typedWords = () => [...drafts].filter(([, draft]) => draft.text.trim() || draft.files.length)
  .map(([key, draft]) => [key, draft.text, draft.files.filter((file) => file.path).map(({ path, name, size, picture, too_big_to_see: big }) => ({ path, name, size, picture, too_big_to_see: big })),
    draft.files.filter((file) => !file.path).map((file) => file.name)]).concat(allWords().map(([key, text]) => [`=${key}`, text]));

export function typeAgain(saved) {
  try {
    for (const [key, words, files, lost] of JSON.parse(saved || "[]")) {
      if (String(key).startsWith("=")) {
        keep(String(key).slice(1), String(words));
        continue;
      }
      drafts.set(String(key), { text: String(words), mark: "", files: [...(files || []).filter((file) => typeof file.path === "string"), ...(lost || []).map((name) => ({ name: String(name), problem: t("file.again") }))] });
    }
    holdFiles();
  } catch { /* nothing to bring back */ }
}

export const fileSize = (bytes) => {
  if (bytes === null || bytes === undefined) return "";
  const [unit, step] = [["GB", 1e9], ["MB", 1e6], ["KB", 1e3]].find(([, least]) => bytes >= least) || ["B", 1];
  return `${(bytes / step).toLocaleString("en-GB", { maximumFractionDigits: bytes / step < 10 && step > 1 ? 1 : 0 })} ${unit}`;
};

/**
 * ``folder()`` gives the folder that files go to. ``send(text, files, mark, how)`` sends the message. ``mark`` stays the
 * same when the same message is sent again after a lost reply, so that it arrives once.
 */
export function composer({ key, placeholder, action, send, folder, big = false, changed, most = 200000 }) {
  const draft = draftOf(key);
  const box = h("textarea", { rows: big ? 4 : 1, placeholder, "aria-label": placeholder, value: draft.text, maxlength: most, dir: "auto" });
  const picker = h("input", { type: "file", multiple: true, hidden: true, tabindex: "-1", "aria-hidden": "true", onchange: () => {
    take(picker.files);
    picker.value = "";
  } });
  const add = iconButton("clip", t("file.add"), () => picker.click());
  const go = h("button", { type: "button", class: "send", title: action, "aria-label": action, onclick: () => submit() }, icon(big ? "play" : "send"), big && h("span", null, action));
  const chips = h("ul", { class: "chosen", "aria-label": t("file.chosen"), hidden: true });
  const hint = h("p", { class: "hint", role: "status", hidden: true });
  const extra = h("div", { class: "composer-extra", hidden: true });
  const row = h("div", { class: "composer-row" }, add, box, go);
  const node = h("div", { class: `composer ${big ? "big" : ""}` }, row, chips, hint, extra, picker);

  function grow() {
    box.style.height = "auto";
    box.style.height = `${Math.min(box.scrollHeight + 2, window.innerHeight * 0.4)}px`;
    go.classList.toggle("ready", ready());
    extra.hidden = !extra.firstChild || !box.value.trim();
  }
  const busy = () => draft.files.some((file) => file.loading);
  const ready = () => Boolean(box.value.trim()) && !busy() && !draft.files.some((file) => file.problem);

  function draw() {
    chips.hidden = !draft.files.length;
    put(chips, draft.files.map((file) => h("li", { class: file.problem ? "bad" : "" }, file.loading ? h("i", { class: "dots" }) : icon(file.picture ? "picture" : "file"),
      line(file.name, { class: "chosen-name", title: file.name }), h("small", null, file.problem || (file.loading ? t("file.loading") : fileSize(file.size))),
      iconButton("close", t("file.remove", { name: file.name }), () => remove(file)))));
    const seen = draft.files.filter((file) => file.picture);
    const good = draft.files.filter((file) => !file.problem);
    const words = busy() && good.length > 1 ? t("file.progress", { done: good.filter((file) => file.path).length, n: good.length }) : seen.length && !app.state.images ? t("file.blind") : seen.some((file) => file.too_big_to_see) ? t("file.big.picture") : "";
    hint.hidden = !words;
    put(hint, words);
    grow();
    changed?.(draft.files.length > 0);
  }

  function take(list) {
    const files = [...list].filter((file) => file instanceof File);
    if (!files.length) return;
    if (draft.files.length + files.length > MOST_FILES) {
      toast(t("file.too.many", { n: MOST_FILES }), "bad");
      return;
    }
    draft.mark = "";
    for (const file of files) load(file);
    draw();
    box.focus();
  }

  async function load(file) {
    const entry = { name: file.name || t("file.pasted"), size: file.size, picture: false, loading: true, stop: new AbortController() };
    draft.files.push(entry);
    if (file.size > MOST_BYTES) {
      Object.assign(entry, { loading: false, problem: t("file.too.big") });
      return;
    }
    const place = folder();
    await turn();
    try {
      for (let pause = 1000; ; pause = Math.min(pause * 1.5, 10000)) {
        if (entry.stop.signal.aborted) break;
        try {
          Object.assign(entry, await upload(file, entry.name, place, entry.stop.signal));
          break;
        } catch (error) {
          if (error.code !== "busy") throw error;
          await new Promise((done) => { setTimeout(done, pause); }); // other windows send files as well
        }
      }
    } catch (error) {
      entry.problem = error.message;
    } finally {
      over();
    }
    entry.loading = false;
    if (draft.files.includes(entry)) draw();
    else if (entry.path) forget(entry); // taken out again while it was on its way
  }

  const forget = (file) => post("tasks/uploads/remove", { path: file.path }).catch(() => {}); // Buddy also cleans up by itself

  function remove(file) {
    const at = draft.files.indexOf(file);
    draft.files.splice(at, 1);
    draft.mark = "";
    file.stop?.abort();
    if (file.path) forget(file);
    draw();
    (chips.children[Math.min(at, draft.files.length - 1)]?.querySelector("button") || box).focus();
  }

  async function submit(how = null) {
    const text = box.value.trim();
    if (!text || !ready()) {
      if (draft.files.length && !text) toast(t("file.needs.words"));
      box.focus();
      return;
    }
    draft.mark ||= randomName();
    const sent = [...draft.files];
    await act(go, async () => {
      await send(text, sent.map((file) => file.path), draft.mark, how);
      // What was written or chosen in the meantime belongs to the next message.
      draft.files = draft.files.filter((file) => !sent.includes(file));
      draft.mark = "";
      if (box.value.trim() === text) draft.text = box.value = "";
      draw();
    });
  }

  box.addEventListener("input", () => {
    Object.assign(draft, { text: box.value, mark: "" });
    grow();
  });
  box.addEventListener("keydown", (event) => {
    if (made.first?.(event)) return; // for example the list of names, where Enter picks one
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      submit();
    }
  });
  box.addEventListener("paste", (event) => {
    if (!event.clipboardData?.files.length) return;
    event.preventDefault();
    take(event.clipboardData.files);
  });
  const refit = new ResizeObserver(() => grow()); // for example when a phone is turned
  refit.observe(node);
  requestAnimationFrame(draw);
  const made = { node, row, box, go, add, submit, take, grow, draw, extra, first: null,
    /** Other words, for example because a card waits now. What is typed stays. */
    say(words) { box.placeholder = words; box.setAttribute("aria-label", words); },
    fill(text) { Object.assign(draft, { text, mark: "" }); box.value = text; grow(); box.focus(); } };
  return made;
}

/** Files may be dropped anywhere on ``area``. Only the box shows it. */
export function dropArea(area, target) {
  let depth = 0;
  const carries = (event) => [...(event.dataTransfer?.types || [])].includes("Files");
  const mark = (on) => target().node.classList.toggle("drop", on);
  area.addEventListener("dragenter", (event) => {
    if (!carries(event)) return;
    depth += 1;
    mark(true);
  });
  area.addEventListener("dragleave", (event) => {
    if (!carries(event)) return;
    depth = Math.max(0, depth - 1);
    if (!depth) mark(false);
  });
  area.addEventListener("dragover", (event) => carries(event) && event.preventDefault());
  area.addEventListener("drop", (event) => {
    if (!carries(event)) return;
    event.preventDefault();
    depth = 0;
    mark(false);
    target().take(event.dataTransfer.files);
  });
}
