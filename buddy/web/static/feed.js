// The frame of a conversation: a head, a feed that keeps its end in view, and a foot with the message box. Tasks and groups share it.

import { h, put, icon } from "./dom.js";
import { t } from "./strings.js";

/** The number of a message in an address. Anything else is none. */
export const messageNumber = (words) => (/^[1-9]\d{0,9}$/.test(words || "") ? Number(words) : 0);

export function feedFrame() {
  let follow = true;
  let ready = false;
  let shownAsk = ""; // the newest request that was scrolled to
  const head = h("header", { class: "task-head" });
  const feed = h("div", { class: "feed" });
  const scroll = h("div", { class: "feed-scroll", tabindex: "-1" }, feed);
  const jump = h("button", { type: "button", class: "jump", hidden: true, onclick: () => bottom(true) });
  const foot = h("footer", { class: "task-foot" });
  const node = h("article", { class: "task" }, head, scroll, jump, foot);

  const nearBottom = () => scroll.scrollHeight - scroll.scrollTop - scroll.clientHeight < 80;
  const bottom = (smooth) => scroll.scrollTo({ top: scroll.scrollHeight,
    behavior: smooth && !matchMedia("(prefers-reduced-motion: reduce)").matches ? "smooth" : "auto" });

  function drawJump() {
    const card = feed.querySelector(".ask");
    const needs = Boolean(card);
    const view = scroll.getBoundingClientRect();
    const place = card?.getBoundingClientRect();
    // Never over a request that is in view: the pill would cover its buttons.
    const seen = needs && place.top < view.bottom - 40 && place.bottom > view.top + 40;
    jump.hidden = nearBottom() || !ready || seen;
    jump.classList.toggle("needs", needs);
    put(jump, icon(needs ? "hand" : "down"), t(needs ? "task.see.request" : "task.latest"));
  }

  /** Show the end of the conversation, or the start of a request that is taller than the view. */
  function settle() {
    const card = feed.querySelector(".ask");
    if (card && card.dataset.approval !== shownAsk) {
      shownAsk = card.dataset.approval;
      if (card.offsetHeight > scroll.clientHeight - 60) {
        follow = false;
        scroll.scrollTop += card.getBoundingClientRect().top - scroll.getBoundingClientRect().top - 16;
        return;
      }
    }
    bottom();
  }

  scroll.addEventListener("scroll", () => {
    follow = nearBottom();
    drawJump();
  }, { passive: true });
  // The conversation keeps its end in view when a part of it changes size, for example a card that opens.
  const watcher = new ResizeObserver(() => { if (follow) bottom(); });
  watcher.observe(feed);
  watcher.observe(scroll);

  return { node, head, feed, foot,
    /** After every drawing. */
    drawn() {
      const first = !ready;
      ready = true;
      if (follow) settle();
      if (first) requestAnimationFrame(() => follow && settle());
      drawJump();
    },
    follow(on) { follow = on; },
    /** Go to one message, or to the last one before it, when that one is not shown by itself. Says whether there was any. */
    reach(number) {
      const places = [...feed.children].filter((one) => /^m-\d+$/.test(one.syncKey || "") && Number(one.syncKey.slice(2)) <= number);
      const place = places.at(-1);
      if (!place) return false;
      follow = false;
      shownAsk = feed.querySelector(".ask")?.dataset.approval || shownAsk; // a request must not pull the view away
      place.scrollIntoView({ block: "center" });
      place.classList.add("landed");
      drawJump();
      return true;
    },
    leave: () => watcher.disconnect() };
}
