// What the user does by hand in Buddy's own browser window: signing in to a site, or taking over a page of a task.

import { h, put, icon, button, reveal, dialog, act, toast, spinner, ago, clockTime, confirmBox } from "./dom.js";
import { t } from "./strings.js";
import { get, post } from "./net.js";
import { field, text } from "./forms.js";
import { app } from "./app.js";

let shown = null; // the one dialog about the one window

/** Follows the window until the user is done. Closing this dialog leaves the window open: the bar at the top brings it back. */
export function windowDialog(first = null) {
  if (shown) return;
  const body = h("div", { class: "dialog-body" }, spinner());
  let timer = 0;
  let sig = "";
  shown = dialog(t("hand.title"), () => body);
  shown.addEventListener("close", () => {
    clearTimeout(timer);
    shown = null;
  });

  const end = (save) => (event) => act(event.currentTarget, async () => {
    await post("window/end", { save }, 150); // the page of a task is opened again first
    if (!save || kind !== "teaching") toast(t(!save ? "hand.cancelled" : kind === "signin" ? "hand.saved" : "hand.given.back"));
    shown?.close();
    if (save && kind === "teaching") app.go("skills/_steps");
  });
  let kind = "";

  function draw(now) {
    const next = JSON.stringify(now);
    if (next === sig) return;
    sig = next;
    if (!now) {
      put(body, h("p", null, t("hand.gone")), h("div", { class: "actions end" }, button(t("close"), { onclick: () => shown?.close() })));
      return;
    }
    kind = now.kind;
    const site = h("strong", null, reveal(now.host || "", { strict: true }));
    if (now.closed && kind === "teaching" && now.steps) { // what was shown until then is kept
      put(body, h("p", null, reveal(now.problem || t("hand.gone"))), h("div", { class: "actions end" }, button(t("teach.forget"), { icon: "trash", onclick: end(false) }), button(t("teach.look"), { kind: "primary", onclick: end(true) })));
      return;
    }
    if (now.closed) {
      put(body, h("p", null, reveal(now.problem || t("hand.gone"))), h("div", { class: "actions end" }, button(t("close"), { kind: "primary", onclick: end(false) })));
      return;
    }
    const opening = now.state === "opening";
    put(body, h("p", null, t(`hand.${kind}.where`), " ", site, "."), h("p", null, t(`hand.${kind}.text`)), kind === "takeover" && h("p", { class: "hint" }, t("hand.takeover.hint")),
      kind === "teaching" && h("p", { role: "status" }, h("strong", null, t("teach.count", { n: now.steps })), now.full && [" ", t("teach.full")]),
      now.blocked?.length > 0 && h("div", { class: "note-bar" }, icon("globe"), h("div", null, h("p", null, t("hand.blocked")), h("p", null, now.blocked.map((host, index) => [index > 0 && ", ", h("code", null, reveal(host, { strict: true }))])),
        h("a", { href: "#/settings/sites", onclick: () => shown?.close() }, t("hand.blocked.add")))),
      h("p", { class: "hint", role: "status" }, opening ? [h("i", { class: "dots" }), t("hand.opening")] : t("hand.until", { time: clockTime(now.ends_at) })),
      h("div", { class: "actions end" }, button(t("cancel"), { onclick: end(false) }), button(t(`hand.${kind}.done`), { kind: "primary", icon: "check", disabled: opening, onclick: end(true) })));
  }

  async function look() {
    try {
      draw((await get("window")).window);
    } catch { /* the bar about lost contact says it */ }
    if (shown) timer = setTimeout(look, 1000);
  }
  if (first) draw(first);
  look();
}

/** The bar that stays while the window is open and its dialog is not. */
export const windowBand = () => app.state.hand_window && h("div", { class: "band free", role: "status" }, icon("globe"), h("span", null, t(app.state.hand_window === "closed" ? "hand.band.closed" : "hand.band")), button(t("hand.band.show"), { small: true, onclick: () => windowDialog() }));

export async function takeOver(taskId) {
  const { window: now } = await post(`tasks/${taskId}/take-over`, {}, 90);
  windowDialog(now);
}

/** The part of Settings with the sites where the user stays signed in. */
export function signinsPart() {
  const body = h("div", null, spinner());

  async function load() {
    if (!app.state.here) {
      put(body, h("p", { class: "hint" }, t("signins.elsewhere")));
      return;
    }
    try {
      const { available, signins } = await get("signins");
      put(body, available ? [list(signins), form()] : h("p", { class: "hint" }, t("signins.off")));
    } catch (error) {
      put(body, h("p", { class: "problem" }, error.message));
    }
  }

  const list = (signins) => signins.length > 0 && h("ul", { class: "signins" }, signins.map((item) => {
    const name = item.host || t("signins.unknown");
    const words = !item.readable ? t("signins.unreadable") : [item.run_out ? t("signins.run.out") : t("signins.saved", { when: ago(item.saved_at) }),
      item.last_used_at && !item.run_out && t("signins.used", { when: ago(item.last_used_at) }), item.name != null && (item.name ? [t("signins.password"), " ", reveal(item.name, { strict: true })] : t("signins.password.only"))]
      .filter(Boolean).map((part, index) => [index > 0 && ", ", part]);
    return h("li", null, icon("globe"), h("div", null, h("strong", null, reveal(name, { strict: true })), h("small", { class: item.run_out || !item.readable ? "warn" : "muted" }, words)),
      item.run_out && item.readable && button(t("signins.again"), { small: true, onclick: (event) => begin(item.host, event.currentTarget) }),
      button(t("signins.forget"), { small: true, icon: "trash", onclick: async (event) => {
        const pressed = event.currentTarget;
        if (!(await confirmBox(t("signins.forget.title", { name }), t("signins.forget.text"), t("signins.forget")))) return;
        await act(pressed, async () => {
          await post("signins/forget", { host: item.host || item.id });
          toast(t("signins.forgotten"));
          load();
        });
      } }));
  }));

  const begin = (address, pressed) => act(pressed, async () => {
    const { window: now } = await post("signins", { address });
    windowDialog(now);
    shown?.addEventListener("close", load);
    return true;
  });

  function form() {
    const address = text("", () => {}, { inputmode: "url", placeholder: "example.com", required: true, class: "mono", maxlength: 2000 });
    const go = button(t("signins.add"), { type: "submit" });
    return h("form", { class: "key-form", onsubmit: (event) => {
      event.preventDefault();
      begin(address.value.trim(), go).then((done) => { if (done) address.value = ""; });
    } }, field(t("signins.address"), address), go);
  }

  load();
  return body;
}
