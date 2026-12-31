// Words that somebody typed and did not send or save yet, apart from messages: an answer or a reason on a card, a note, a skill, the
// standing instructions. They outlive a change of screen, and they go along when the page moves to the address of a new start.

const words = new Map();

export const keep = (key, text) => (text?.trim() ? words.set(key, text) : words.delete(key));
export const keptWords = (key) => words.get(key) || "";
export const forget = (key) => words.delete(key);
export const allWords = () => [...words];

/** As a person would copy them. A note is kept with its parts. */
export function plainWords([key, text]) {
  if (key === "skill") return JSON.parse(text).files.map((file) => `${file.label}\n${file.text ?? ""}`).join("\n\n");
  if (key === "buddy") return [JSON.parse(text).form.name, JSON.parse(text).form.job].filter((part) => part.trim()).join("\n");
  if (key !== "note" && key !== "instructions") return text;
  const { title = "", tags = "", body = "" } = JSON.parse(text);
  return [title, body, tags].filter((part) => part.trim()).join("\n");
}
