// The files of a task, and looking into one. A picture is painted here, and everything else is text. Nothing is ever run.

import { h, put, icon, button, line, reveal, codeText, dialog, confirmBox, act, toast, spinner, empty, ago } from "./dom.js";
import { t } from "./strings.js";
import { get, post, download } from "./net.js";
import { fileSize } from "./composer.js";

const MOST_TO_SAVE = 300 * 1024 * 1024; // it passes through this page's memory
const SIDE = 4000;

/** Hand a file to the browser's own downloads. */
export async function save(path, name) {
  const blob = await download(path);
  const url = URL.createObjectURL(blob);
  const link = h("a", { href: url, download: name });
  document.body.append(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 60000);
}

/** Paint a picture. An SVG or anything else that is no plain picture cannot be painted, and nothing in it can act. */
export async function picture(path, words) {
  const image = await createImageBitmap(await download(path));
  const scale = Math.min(1, SIDE / Math.max(image.width, image.height));
  const canvas = h("canvas", { width: Math.max(1, Math.round(image.width * scale)), height: Math.max(1, Math.round(image.height * scale)), role: "img", "aria-label": words, class: "shown-picture" });
  canvas.getContext("2d").drawImage(image, 0, 0, canvas.width, canvas.height);
  image.close?.();
  return canvas;
}

/** What a file holds, as far as the page can show it. */
export function preview(taskId, file, kind = "tasks") {
  const body = h("div", { class: "preview" }, spinner());
  const place = placeOf(taskId, file, kind);
  (async () => {
    const found = await get(`${place}/preview`);
    if (found.kind === "picture") put(body, await picture(place, file.name));
    else if (found.kind === "none") put(body, empty("file", t("files.no.preview"), t("files.no.preview.text")));
    else {
      put(body, found.kind === "document" && h("p", { class: "hint" }, t("files.as.text")), codeText(found.text),
        found.cut && h("p", { class: "cut" }, t("files.cut")));
    }
  })().catch((error) => put(body, empty("alert", t("files.no.preview"), error.message)));
  return body;
}

const CHANGES = { created: "good", changed: "", deleted: "quiet", given: "quiet" };
/** In a group, what was made belongs to the task of a Buddy, and what the user gave belongs to the group. */
const placeOf = (source, file, kind = "tasks") => (file.task_id ? `tasks/${file.task_id}/files/${file.id}` : `${kind}/${source}/files/${file.id}`);
const saveIt = (taskId, file, kind) => (event) => act(event.currentTarget, async () => {
  if (file.size > MOST_TO_SAVE) throw new Error(t("files.too.big"));
  await save(placeOf(taskId, file, kind), file.name);
});

/** One file by itself, for example from a message. */
export function lookInto(taskId, file, kind = "tasks") {
  dialog(file.name, () => h("div", { class: "dialog-body" }, preview(taskId, file, kind),
    h("div", { class: "actions end" }, button(t("files.download"), { icon: "save", onclick: saveIt(taskId, file, kind) }))), { wide: true });
}

/** Everything that came with the messages, and what the steps made or changed. */
export function filesDialog(taskId, kind = "tasks") {
  const body = h("div", { class: "dialog-body files" }, spinner());
  let here = false;

  async function load() {
    try {
      const found = await get(`${kind}/${taskId}/files`);
      here = found.here;
      draw(found.files);
    } catch (error) {
      put(body, empty("alert", error.message, "", button(t("again"), { onclick: load })));
    }
  }

  function draw(files) {
    put(body, files.length ? h("ul", { class: "file-list" }, files.map(row)) : empty("file", t("files.none"), t("files.none.text")),
      h("p", { class: "hint" }, t("files.commands")));
  }

  function row(file) {
    const there = file.size !== null;
    const place = placeOf(taskId, file, kind);
    return h("li", null, icon(file.folder ? "folder" : file.kind === "picture" ? "picture" : "file"),
      h("div", { class: "file-text" }, line(file.name, { class: "file-name", title: file.path }),
        h("p", { class: "small muted" }, h("span", { class: `chip ${CHANGES[file.change] || ""}` }, t(`files.${file.change}`)),
          there ? fileSize(file.size) : file.change !== "deleted" && !file.folder && t("files.missing"))),
      h("div", { class: "file-actions" },
        there && button(t("files.preview"), { small: true, onclick: () => one(file) }),
        there && button(t("files.download"), { small: true, onclick: saveIt(taskId, file, kind) }),
        there && here && button(t("files.show"), { small: true, kind: "quiet", onclick: (event) => act(event.currentTarget, () => post(`${place}/show`)) }),
        file.can_put_back && button(t("files.back"), { small: true, kind: "quiet", onclick: (event) => act(event.currentTarget, () => putBack(file, place)) })));
  }

  async function putBack(file, place) {
    try {
      await post(`${place}/back`);
    } catch (error) {
      if (error.code !== "file_changed") throw error;
      if (!(await confirmBox(t("files.back"), t("files.back.changed", { name: file.name }), t("files.back"), "primary"))) return;
      await post(`${place}/back`, { confirmed: true });
    }
    toast(t("files.back.done"));
    await load();
  }

  function one(file) {
    const back = button(t("back"), { icon: "back", small: true, onclick: load });
    put(body, h("div", { class: "file-one" }, back, h("strong", null, reveal(file.name, { strict: true, line: true }))), preview(taskId, file, kind),
      h("div", { class: "actions end" }, button(t("files.download"), { icon: "save", onclick: saveIt(taskId, file, kind) })));
    back.focus();
  }

  load();
  dialog(t("files.title"), () => body, { wide: true });
}

/** Old versions and deleted files that Buddy keeps, a hundred at a time. ``size`` is what they need, ``changed`` runs after something left. */
export function trashDialog(size, changed) {
  const body = h("div", { class: "dialog-body files" }, spinner());
  let entries = [];
  let now = null;

  async function load(older = false) {
    try {
      now = await get(`trash${older ? `?before=${encodeURIComponent(now.last)}` : ""}`);
      entries = older ? [...entries, ...now.entries] : now.entries;
      draw();
    } catch (error) {
      put(body, empty("alert", error.message, "", button(t("again"), { onclick: () => load() })));
    }
  }

  function draw() {
    if (!entries.length) {
      put(body, empty("trash", t("trash.none"), t("trash.none.text")));
      return;
    }
    const { count } = now;
    put(body, h("div", { class: "trash-top" }, h("p", null, t("trash.has", { n: count, size: size === null ? "" : fileSize(size) })),
      button(t("trash.empty"), { icon: "trash", small: true, onclick: (event) => remove(event.currentTarget, { newest: entries[0].id }, t("trash.empty"), t("trash.empty.text", { n: count })) })),
    h("ul", { class: "file-list" }, entries.map((item) => {
      const name = item.name || t("trash.unknown");
      return h("li", null, icon(item.folder ? "folder" : "file"), h("div", { class: "file-text" }, line(name, { class: "file-name", title: item.original }), item.place && h("p", { class: "small muted path-line" }, reveal(item.place, { strict: true })),
        h("p", { class: "small muted" }, h("span", { class: "chip" }, t(`trash.${item.change}`)), ago(item.kept_at), ", ", fileSize(item.size))),
      h("div", { class: "file-actions" }, item.name && button(t("trash.back"), { small: true, onclick: (event) => act(event.currentTarget, () => putBack(item)) }),
        button(t("trash.delete"), { small: true, kind: "quiet", onclick: (event) => remove(event.currentTarget, { ids: [item.id] }, t("trash.delete"), t("trash.delete.text", { name })) })));
    })), now.more && button(t("trash.older"), { kind: "quiet", onclick: (event) => act(event.currentTarget, () => load(true)) }));
  }

  async function putBack(item) {
    try {
      await post("trash/back", { id: item.id });
    } catch (error) {
      if (error.code !== "file_changed") throw error;
      if (!(await confirmBox(t("trash.back"), t("files.back.changed", { name: item.name }), t("trash.back"), "primary"))) return;
      await post("trash/back", { id: item.id, confirmed: true });
    }
    toast(t("files.back.done"));
    await left();
  }

  async function left() {
    size = null; // no longer known here; Settings measures it again
    await load();
    changed();
  }

  /** ``what`` names what the user has seen, so nothing goes that came in since. */
  async function remove(pressed, what, action, text) {
    if (!(await confirmBox(`${action}?`, text, action))) return;
    await act(pressed, async () => {
      const done = await post("trash/delete", what, 600);
      toast(done.left ? t("trash.left", { n: done.left }) : t("trash.gone", { n: done.deleted }), done.left ? "bad" : undefined);
      await left();
    });
  }

  load();
  dialog(t("trash.title"), () => body, { wide: true });
}
