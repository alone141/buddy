// Protects approvals from clicks that were meant for something else, and the whole page from a key that is still held down. After any card appears, moves
// or goes away, and after the window comes back to the front, clicks count again only after a moment.

const SETTLE = 500;
const LOOK_EVERY = 100;
const cards = new Map(); // node -> its last place, or "" while it is not on the page yet
let quietUntil = 0;
let pressedInTime = false;
let timer = 0;
let fade = 0;

function restart() {
  quietUntil = performance.now() + SETTLE;
  document.documentElement.classList.add("settling");
  clearTimeout(fade);
  fade = setTimeout(() => document.documentElement.classList.remove("settling"), SETTLE);
}

function look() {
  let changed = false;
  for (const [node, before] of cards) {
    if (!node.isConnected) {
      if (before) {
        cards.delete(node);
        changed = true;
      }
      continue;
    }
    const { left, top, width, height } = node.getBoundingClientRect();
    const now = [left, top, width, height].map(Math.round).join();
    if (now !== before) {
      cards.set(node, now);
      changed = true;
    }
  }
  if (changed) restart();
  if (!cards.size) {
    clearInterval(timer);
    timer = 0;
  }
}

export function watch(node) {
  cards.set(node, "");
  restart();
  timer ||= setInterval(look, LOOK_EVERY);
}

/** May this click decide something? The second click of a double click never may. */
export function counts(event) {
  look();
  if (performance.now() < quietUntil || event.detail > 1) return false;
  return event.detail === 0 || pressedInTime;
}

document.addEventListener("pointerdown", () => {
  look();
  pressedInTime = performance.now() >= quietUntil;
}, true);
window.addEventListener("focus", restart);
window.addEventListener("pageshow", restart);
document.addEventListener("visibilitychange", restart);

/**
 * A key that is held down counts once. Otherwise Enter in one step would press the button of the next one, before anybody has
 * read what that shows. Only a text field takes the same key again and again.
 */
document.addEventListener("keydown", (event) => {
  if (!event.repeat || !["Enter", " "].includes(event.key)) return;
  if (event.target?.closest?.(event.key === " " ? "textarea, input, [contenteditable]" : "textarea, [contenteditable]")) return;
  event.preventDefault();
  event.stopPropagation();
}, true);
