// A small Markdown renderer. It builds nodes and never parses HTML, so a tag in the text is
// shown as text. Pictures are not loaded, and links show where they really go.

import { h, clear, reveal, button, toast } from "./dom.js";
import { t } from "./strings.js";

const MAX_CHARS = 400000;
const ITEM = /^(\s*)([-*+]|\d{1,9}[.)])\s+(.*)$/;
const QUOTE = /^ {0,3}> ?(.*)$/;

// The text comes from a model, a page or a file, so every step here takes time in proportion to its
// length. Where a pattern could try the same stretch again and again, there is a small function instead.

function fence(row) {
  const mark = row.match(/^ {0,3}(`{3,}|~{3,})/)?.[1];
  if (!mark) return null;
  const rest = row.slice(row.indexOf(mark) + mark.length);
  if (mark[0] === "`" && rest.includes("`")) return null;
  return { mark, language: rest.trim().match(/^[\w+#.-]*/)[0] };
}

function closes(row, mark) {
  const text = row.trim();
  return text.length >= mark.length && row.indexOf(text) < 4 && sameChar(text, mark[0]);
}

function sameChar(text, char) {
  for (const other of text) if (other !== char) return false;
  return true;
}

function heading(row) {
  const mark = row.match(/^ {0,3}(#{1,6})[ \t]/)?.[1];
  if (!mark) return null;
  let text = row.trim().slice(mark.length).trim();
  let end = text.length;
  while (end > 0 && text[end - 1] === "#") end -= 1;
  if (end === 0 || text[end - 1] === " ") text = text.slice(0, end).trim();
  return text ? { level: mark.length, text } : null;
}

function isRule(row) {
  if (!/^ {0,3}[-*_]/.test(row)) return false;
  const text = row.split(/\s/).join("");
  return text.length > 2 && sameChar(text, text[0]);
}

const isDivider = (row) => row.includes("-") && cells(row).every((cell) => /^:?-+:?$/.test(cell));
const startsBlock = (row) => Boolean(fence(row) || heading(row) || QUOTE.test(row) || ITEM.test(row) || isRule(row));

/** The text as nodes. If anything goes wrong with it, the text as it is. */
export function markdown(text) {
  const source = String(text ?? "");
  const root = h("div", { class: "md", dir: "auto" });
  try {
    blocks(source.slice(0, MAX_CHARS).replace(/\r\n?/g, "\n").split("\n"), root, 0);
  } catch {
    clear(root).append(h("pre", { class: "plain" }, source.slice(0, MAX_CHARS)));
  }
  if (source.length > MAX_CHARS) root.append(h("p", { class: "muted" }, t("text.cut")));
  return root;
}

/** With ``bare``, a first paragraph goes straight into the parent: a tight list item reads better that way. */
function blocks(lines, parent, depth, bare = false) {
  let i = 0;
  for (; i < lines.length; bare = false) {
    const row = lines[i];
    let match;
    if (!row.trim()) {
      i += 1;
    } else if ((match = fence(row))) {
      const body = [];
      i += 1;
      while (i < lines.length && !closes(lines[i], match.mark)) body.push(lines[i++]);
      i += 1;
      parent.append(codeBlock(body.join("\n"), match.language));
    } else if ((match = heading(row))) {
      parent.append(inline(match.text, h(`h${Math.min(6, match.level + 2)}`), 0));
      i += 1;
    } else if (isRule(row)) {
      parent.append(h("hr"));
      i += 1;
    } else if (QUOTE.test(row) && depth < 6) {
      const body = [];
      while (i < lines.length && (match = lines[i].match(QUOTE))) {
        body.push(match[1]);
        i += 1;
      }
      const quote = h("blockquote");
      blocks(body, quote, depth + 1);
      parent.append(quote);
    } else if (ITEM.test(row) && depth < 8) {
      i = list(lines, i, parent, depth);
    } else if (row.includes("|") && i + 1 < lines.length && isDivider(lines[i + 1])) {
      i = table(lines, i, parent);
    } else {
      const body = [row];
      i += 1;
      while (i < lines.length && lines[i].trim() && !startsBlock(lines[i])) body.push(lines[i++]);
      const paragraph = bare ? parent : h("p");
      body.forEach((piece, index) => {
        inline(piece.trim(), paragraph, 0);
        if (index < body.length - 1) paragraph.append((piece.endsWith("  ") || piece.endsWith("\\")) ? h("br") : "\n");
      });
      if (!bare) parent.append(paragraph);
    }
  }
}

function codeBlock(text, language) {
  const copy = button(t("copy"), { icon: "copy", small: true, kind: "quiet", onclick: () => copyText(text) });
  return h("div", { class: "code-block" }, h("div", { class: "code-top" }, h("span", null, language || t("code")), copy),
    h("pre", { tabindex: "0" }, h("code", null, reveal(text))));
}

export async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast(t("copied"));
  } catch {
    toast(t("copy.failed"), "bad");
  }
}

function list(lines, start, parent, depth) {
  const first = lines[start].match(ITEM);
  const indent = first[1].length;
  const ordered = /\d/.test(first[2]);
  const node = h(ordered ? "ol" : "ul");
  if (ordered && parseInt(first[2], 10) !== 1) node.setAttribute("start", String(parseInt(first[2], 10)));
  let i = start;
  let filled = start; // the next line that is not empty; it only moves forward
  while (i < lines.length) {
    const match = lines[i].match(ITEM);
    if (!match || match[1].length < indent || match[1].length > indent + 1 || /\d/.test(match[2]) !== ordered) break;
    const inner = lines[i].length - match[3].length;
    const body = [match[3]];
    i += 1;
    while (i < lines.length) {
      const text = lines[i];
      const spaces = text.search(/\S/);
      if (spaces < 0) {
        filled = Math.max(filled, i);
        while (filled < lines.length && !lines[filled].trim()) filled += 1;
        if (filled === lines.length || lines[filled].search(/\S/) < Math.min(inner, indent + 2)) break;
        body.push("");
      } else if (spaces >= Math.min(inner, indent + 2)) {
        body.push(text.slice(Math.min(inner, spaces)));
      } else if (ITEM.test(text) || !body[body.length - 1] || fence(text) || heading(text) || QUOTE.test(text)) {
        break;
      } else {
        body.push(text.trim());
      }
      i += 1;
    }
    const item = h("li");
    const task = body[0].match(/^\[([ xX])\]\s+(.*)$/);
    if (task) {
      body[0] = task[2];
      item.append(h("input", { type: "checkbox", disabled: true, checked: task[1] !== " " }), " ");
    }
    if (body.length === 1) inline(body[0], item, 0);
    else blocks(body, item, depth + 1, !body.includes(""));
    node.append(item);
    while (i < lines.length && !lines[i].trim() && ITEM.test(lines[i + 1] || "")) i += 1;
  }
  parent.append(node);
  return i;
}

const cells = (row) => row.trim().replace(/^\||\|$/g, "").split(/(?<!\\)\|/).map((cell) => cell.trim().replace(/\\\|/g, "|"));

const MAX_COLUMNS = 50;
const MAX_CELLS = 5000;

/** A table up to a sensible size. What does not fit is shown below it, as it was written. */
function table(lines, start, parent) {
  let end = start + 2;
  while (end < lines.length && lines[end].trim() && lines[end].includes("|")) end += 1;
  const head = cells(lines[start]);
  let shown = start;
  if (head.length <= MAX_COLUMNS) {
    shown = Math.min(end, start + 1 + Math.floor(MAX_CELLS / head.length));
    const sides = cells(lines[start + 1]).map((cell) => (/^:-+:$/.test(cell) ? "mid" : /-:$/.test(cell) ? "end" : ""));
    const row = (tag, values) => h("tr", null, head.map((_, index) => inline(values[index] || "", h(tag, { class: sides[index] || "" }), 0)));
    const body = h("tbody");
    for (let i = start + 2; i < shown; i += 1) body.append(row("td", cells(lines[i])));
    parent.append(h("div", { class: "table-wrap", tabindex: "0" }, h("table", null, h("thead", null, row("th", head)), body)));
  }
  if (shown < end) parent.append(h("p", { class: "muted" }, t("table.rest")), h("pre", { class: "plain" }, reveal(lines.slice(shown, end).join("\n"))));
  return end;
}

const isWord = (char) => char !== undefined && /\w/.test(char);
const isSpace = (char) => char === undefined || /\s/.test(char);
const PUNCTUATION = "!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~";

/** Remembers what comes next in a line, so that no part of the line is searched twice for the same thing. */
class Ahead {
  constructor(text) {
    this.text = text;
    this.found = new Map();
    this.runs = null;
  }

  next(mark, from, fits = () => true) {
    const key = mark + (fits.key || "");
    let at = this.found.get(key) ?? -2;
    if (at === -1 || at >= from) return at;
    at = this.text.indexOf(mark, from);
    while (at >= 0 && !fits(this.text, at)) at = this.text.indexOf(mark, at + 1);
    this.found.set(key, at);
    return at;
  }

  /** The next run of exactly this many backticks. */
  ticks(length, from) {
    if (!this.runs) {
      this.runs = new Map();
      for (const run of this.text.matchAll(/`+/g)) {
        if (!this.runs.has(run[0].length)) this.runs.set(run[0].length, { at: 0, starts: [] });
        this.runs.get(run[0].length).starts.push(run.index);
      }
    }
    const runs = this.runs.get(length);
    while (runs.at < runs.starts.length && runs.starts[runs.at] < from) runs.at += 1;
    return runs.starts[runs.at] ?? -1;
  }
}

const afterText = (text, at) => !isSpace(text[at - 1]);
const endsWord = (text, at) => !isSpace(text[at - 1]) && !isWord(text[at + 2]);
afterText.key = "after";
endsWord.key = "word";

function inline(text, parent, depth) {
  const ahead = new Ahead(text);
  let done = 0;
  let i = 0;
  while (i < text.length) {
    const hit = "\\`![*_~h".includes(text[i]) ? special(text, i, ahead, depth) : null;
    if (hit?.node) {
      if (i > done) parent.append(reveal(text.slice(done, i)));
      parent.append(hit.node);
      done = hit.end;
    }
    i = hit ? hit.end : i + 1;
  }
  if (done < text.length) parent.append(reveal(text.slice(done)));
  return parent;
}

/** What starts at i: {end, node}, or {end} to pass over plain text, or null. */
function special(text, i, ahead, depth) {
  const char = text[i];
  if (char === "\\") {
    return text[i + 1] && PUNCTUATION.includes(text[i + 1]) ? { end: i + 2, node: document.createTextNode(text[i + 1]) } : null;
  }
  if (char === "`") {
    let length = 1;
    while (text[i + length] === "`") length += 1;
    const end = ahead.ticks(length, i + length);
    if (end < 0) return { end: i + length };
    const code = text.slice(i + length, end);
    return { end: end + length, node: h("code", null, reveal(code.trim() || code)) };
  }
  if (char === "[" || (char === "!" && text[i + 1] === "[")) return linkAt(text, i, ahead);
  if (char === "h") return addressAt(text, i);
  const double = text[i + 1] === char;
  if (char === "~" && !double) return null;
  if (char === "_" && isWord(text[i - 1])) return null;
  const from = i + (double ? 2 : 1);
  if (isSpace(text[from]) || text[from] === char) return null;
  const mark = double ? char + char : char;
  let end;
  if (double && char !== "~") {
    end = ahead.next(mark, from + 1, char === "_" ? endsWord : afterText);
  } else {
    // The very next mark has to be the closing one.
    end = ahead.next(char, from + 1);
    if (end >= 0 && (isSpace(text[end - 1]) || !text.startsWith(mark, end) || (char === "_" && isWord(text[end + 1])))) end = -1;
  }
  if (end < 0) return null;
  const node = h(char === "~" ? "s" : double ? "strong" : "em");
  if (depth < 4) inline(text.slice(from, end), node, depth + 1);
  else node.append(reveal(text.slice(from, end)));
  return { end: end + mark.length, node };
}

const MAX_ADDRESS = 2000;

function linkAt(text, i, ahead) {
  const picture = text[i] === "!";
  const from = i + (picture ? 2 : 1);
  const close = ahead.next("]", from);
  const inner = ahead.next("[", from);
  if (close < 0 || (inner >= 0 && inner < close) || text[close + 1] !== "(") return null;
  let at = close + 2;
  if (text[at] === "<") at += 1;
  const start = at;
  for (let open = 0; at < text.length && at - start <= MAX_ADDRESS; at += 1) {
    const char = text[at];
    if (isSpace(char) || "<>[".includes(char)) break;
    if (char === "(") open += 1;
    else if (char === ")" && --open < 0) break;
  }
  const target = text.slice(start, at);
  if (text[at] === ">") at += 1;
  if (text[at] === " " && text[at + 1] === "\"") {
    const quote = ahead.next("\"", at + 2);
    if (quote > 0) at = quote + 1;
  }
  if (!target || text[at] !== ")") return null;
  return { end: at + 1, node: link(text.slice(from, close), target, picture) };
}

function addressAt(text, i) {
  if (isWord(text[i - 1]) || !(text.startsWith("http://", i) || text.startsWith("https://", i))) return null;
  let end = i;
  while (end < text.length && !isSpace(text[end]) && !"<>\"'`".includes(text[end])) end += 1;
  while (end > i && ".,;:!?)]*_".includes(text[end - 1])) end -= 1;
  const url = text.slice(i, end);
  return url.length > MAX_ADDRESS ? { end } : { end, node: link(url, url, false) };
}

/**
 * A link to this computer would send Buddy's cookie to whatever listens there, so it stays text.
 * new URL() has already turned spellings such as 2130706433 or 0x7f.1 into 127.0.0.1.
 */
function isThisComputer(host) {
  const name = host.toLowerCase().replace("[", "").replace("]", "");
  const plain = name.endsWith(".") ? name.slice(0, -1) : name;
  return plain === "localhost" || plain.endsWith(".localhost") || plain.startsWith("127.") || plain === "0.0.0.0"
    || plain === "::1" || plain === "::" || plain.startsWith("::ffff:7f") || plain === "::ffff:0:0" || plain === location.hostname;
}

/** Only web and mail links work. When the label is not the address, the real host is shown too. */
function link(label, target, picture) {
  let url;
  try {
    url = new URL(target);
  } catch {
    url = null;
  }
  const shown = label || target;
  if (!url || !["http:", "https:", "mailto:"].includes(url.protocol) || (url.protocol !== "mailto:" && isThisComputer(url.hostname))) {
    return h("span", null, reveal(shown), label && label !== target ? h("span", { class: "muted" }, " (", reveal(target), ")") : null);
  }
  const place = url.protocol === "mailto:" ? url.pathname : url.host;
  // In an address, what stands before an @ is a user name. It can look like a host, but leads nowhere.
  const honest = !url.username && !url.password && (label.trim() === target || label.trim() === place);
  return h("span", null, picture && `${t("picture")} `,
    h("a", { href: url.href, target: "_blank", rel: "noopener noreferrer", title: url.href }, reveal(shown)),
    !honest && h("span", { class: "muted" }, " (", reveal(place), ")"));
}
