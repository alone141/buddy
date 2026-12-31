// A unified diff grouped by file. Every line of the input is on the page: what the parser does
// not understand is shown as it is, and folded files are listed with their size.

import { h, put, icon, button, reveal } from "./dom.js";
import { t } from "./strings.js";

const HUNK = /^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@/;
const OPEN_BELOW = 600; // lines in total: a diff up to this size starts with every file open
const CHUNK = 150;

const cleanName = (text) => text.replace(/^(---|\+\+\+) /, "").split("\t")[0].replace(/^[ab]\//, "");

const SECTION = /^== (Changed|New|Deleted|Renamed without a change): (.*)$/;
const STATES = { Changed: "", New: "new", Deleted: "gone", "Renamed without a change": "moved" };

/**
 * The format of buddy/selfedit.py: a "== Changed: name" line, two lines about both sides, then the
 * content. Every line of content starts with + - @ or a space, so it can never look like a section.
 */
function parseSections(rows) {
  const files = [];
  let header = 0;
  for (const row of rows) {
    const section = row.match(SECTION);
    if (section) {
      files.push({ name: section[2], state: STATES[section[1]], rows: [], plus: 0, minus: 0 });
      header = 3;
    }
    const file = files.at(-1);
    let kind = header > 0 || row[0] === "@" ? "meta" : "";
    if (!header && row[0] === "+") { kind = "plus"; file.plus += 1; } else if (!header && row[0] === "-") { kind = "minus"; file.minus += 1; }
    if (header) header -= 1;
    file.rows.push([kind, row]);
  }
  return { files, lines: rows.length };
}

/** Split into files by counting the lines that each hunk announces, so content cannot pose as a header. */
export function parseDiff(text) {
  const rows = String(text).replace(/\r\n/g, "\n").replace(/\n$/, "").split("\n");
  if (SECTION.test(rows[0])) return parseSections(rows);
  const files = [];
  let file = null;
  let old = 0;
  let fresh = 0;
  const begin = (name, state = "") => {
    file = { name, state, rows: [], plus: 0, minus: 0 };
    files.push(file);
  };
  rows.forEach((row, index) => {
    if (old > 0 || fresh > 0) {
      const mark = row[0];
      if (mark === "+") { fresh -= 1; file.plus += 1; } else if (mark === "-") { old -= 1; file.minus += 1; } else if (mark !== "\\") { old -= 1; fresh -= 1; }
      file.rows.push([mark === "+" ? "plus" : mark === "-" ? "minus" : "", row]);
      return;
    }
    if (row.startsWith("--- ") && rows[index + 1]?.startsWith("+++ ")) {
      const before = cleanName(row);
      const after = cleanName(rows[index + 1]);
      // Lines such as "new file" can come first and belong to the same file.
      if (!file?.waiting) begin("");
      file.waiting = false;
      file.name = after === "/dev/null" ? before : after;
      file.state = before === "/dev/null" ? "new" : after === "/dev/null" ? "gone" : "";
    } else if (/^diff /.test(row)) {
      begin(row.replace(/^diff (--git )?/, ""));
      file.waiting = true;
    }
    const hunk = row.match(HUNK);
    if (hunk && file) {
      old = Number(hunk[1] ?? 1);
      fresh = Number(hunk[2] ?? 1);
    }
    if (!file) begin(null);
    file.rows.push(["meta", row]);
  });
  return { files: files.filter((item) => item.name !== null || item.rows.some(([, row]) => row.trim())), lines: rows.length };
}

/** onread(left, total) reports how many files have never been open. The node has .found: hidden characters seen so far. */
export function diffView(text, { safety = [], onread } = {}) {
  const { files, lines } = parseDiff(text);
  const risky = (file) => (file.name || "").split(" -> ").some((part) => safety.includes(part));
  files.sort((a, b) => Number(risky(b)) - Number(risky(a)));
  if (!text.trim()) return h("p", { class: "muted" }, t("diff.none"));
  // The whole text is searched at once, so that a folded file cannot hide a warning.
  const root = h("div", { class: "diff" });
  root.found = reveal(text, { strict: true }).found;
  const unread = new Set(files);
  const parts = files.map((file) => {
    const node = h("details", { class: "diff-file" }, h("summary", null, icon("right", "chevron"),
      h("code", null, file.name === null ? t("diff.other") : reveal(file.name, { strict: true, line: true })),
      risky(file) && h("b", { class: "chip touch" }, t("diff.safety")), /(^|\/)tests?\//.test(file.name || "") && h("b", { class: "chip" }, t("diff.test")),
      file.state && h("span", { class: "muted" }, t(`diff.${file.state}`)),
      h("span", { class: "diff-count" }, h("span", { class: "sr" }, t("diff.counts", file)), h("span", { class: "p", "aria-hidden": "true" }, `+${file.plus}`), h("span", { class: "m", "aria-hidden": "true" }, `\u2212${file.minus}`))));
    node.addEventListener("toggle", () => {
      if (!node.open) return;
      if (node.children.length === 1) node.append(body(file.rows));
      if (unread.delete(file)) onread?.(unread.size, files.length);
    });
    return node;
  });
  let turn = 0;
  const all = button(t("diff.open"), { small: true, kind: "quiet", onclick: async () => {
    const open = parts.some((part) => !part.open);
    const mine = ++turn;
    put(all, h("span", null, t(open ? "diff.close" : "diff.open")));
    for (const part of parts) {
      if (mine !== turn) return;
      if (part.open === open) continue;
      part.open = open;
      // One file per frame, so that the page stays usable while a long change opens.
      if (open) await new Promise((done) => { setTimeout(done, 0); });
    }
  } });
  root.append(h("div", { class: "code-top" }, h("span", null, t("ask.detail.change"), h("span", { class: "muted" }, `, ${t("diff.files", { files: files.length, lines: lines.toLocaleString("en-GB") })}`)), files.length > 1 && all), ...parts);
  if (lines <= OPEN_BELOW) {
    parts.forEach((part) => { part.open = true; });
    put(all, h("span", null, t("diff.close")));
  }
  onread?.(lines <= OPEN_BELOW ? 0 : unread.size, files.length);
  return root;
}

/** The two lines about a file end in its checksum. Its start is enough here: the exact text stands below the changes. */
const shorter = (kind, row) => (kind === "meta" ? row.replace(/(sha256 [0-9a-f]{8})[0-9a-f]{56}\)$/, "$1\u2026)") : row);

/** Rows in blocks that the browser skips while they are out of view, so thousands of lines scroll smoothly. */
function body(rows) {
  const pre = h("div", { class: "code diff-body", tabindex: "0" });
  for (let at = 0; at < rows.length; at += CHUNK) {
    const block = h("div", { class: "chunk" });
    block.style.containIntrinsicSize = `auto ${Math.min(CHUNK, rows.length - at) * 20}px`;
    for (const [kind, row] of rows.slice(at, at + CHUNK)) block.append(h("span", { class: `row ${kind}` }, reveal(shorter(kind, row), { strict: true }), "\n"));
    pre.append(block);
  }
  return pre;
}

/** "good", "attention" or "bad", as Buddy judged it. A result that does not say so is never good. */
export function testState(tests) {
  if (!tests) return "bad";
  if (tests.good === true && tests.state === "good") return "good";
  return tests.state === "bad" || (!tests.state && !tests.ok) ? "bad" : "attention";
}

export function testLine(tests) {
  if (!tests) return t("tests.none");
  const more = [tests.skipped > 0 && t("tests.skipped", tests), tests.complete === false && t("tests.cut")].filter(Boolean);
  return [t({ good: "tests.ok", attention: "tests.attention", bad: "tests.bad" }[testState(tests)], tests), ...more].join(", ");
}
