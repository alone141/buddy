// Talking to Buddy: requests, and the live stream of events.

import { t, has } from "./strings.js";

// Cookies are shared by every program on this computer that serves pages, so the cookie alone is
// worth nothing. The second secret lives in this page's own storage, which other ports cannot read,
// and goes with every request in a header.
const kept = (name) => {
  try { return localStorage.getItem(`buddy.${name}`); } catch { return null; }
};
export const device = () => kept("device");

const random = (count) => Array.from(crypto.getRandomValues(new Uint8Array(count)), (value) => value.toString(16).padStart(2, "0")).join("");

/** A mark that nobody else has, for a message that may have to be sent twice. */
export const randomName = () => random(16);

/** Buddy knows by it which page says that it is in front. */
export const pageName = random(16);

/** A name for this window, which outlives loading it again. It is no secret. */
export function windowName() {
  let name = sessionStorage.getItem("buddy.window");
  if (!name) sessionStorage.setItem("buddy.window", name = random(8));
  return name;
}

export async function keepSession(session) {
  for (const name of ["proof", "device", "boot"]) localStorage.setItem(`buddy.${name}`, session[name]);
  settled();
  await keepKey(session.renewal);
}

// The renewal key lets an open page go on after a restart. It is only here, in this page's memory: not in
// localStorage, sessionStorage or the address. It is never sent, and it cannot be read back out of the browser.
let key = null; // {id, sign}
let hadKey = false;
let lost = false; // whoever answers now has not proved to be Buddy, so nothing is sent until ``renew`` succeeds
const bytes = (text) => new TextEncoder().encode(text);

/** A window that has had a key goes on by itself, or with the shortcut. It never has a reason to ask for a password. */
export const isOurs = () => hadKey;

async function keepKey(renewal) {
  if (!renewal || !globalThis.crypto?.subtle) return;
  const secret = await crypto.subtle.importKey("raw", bytes(renewal.key), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const sign = async (...parts) => Array.from(new Uint8Array(await crypto.subtle.sign("HMAC", secret, bytes(["buddy renewal", ...parts].join("\n")))),
    (value) => value.toString(16).padStart(2, "0")).join("");
  key = { id: renewal.id, sign };
  hadKey = true;
}

/** After this page was loaded again it has a session, but no key. Buddy gives it a new one. */
export async function needKey() {
  if (!key) await keepKey((await request("POST", "renew/key", { window: windowName() })).renewal);
}

// Windows of one address share the session, so only one at a time gets a new one.
const alone = (work) => (navigator.locks ? navigator.locks.request("buddy-renew", work) : work());

/** Sign in, with a link or a password. */
export const signIn = (path, body) => alone(() => enterWith(path, body));

async function enterWith(path, body) {
  const session = await send("POST", path, { ...body, window: windowName() }, { seconds: 20 });
  await keepSession(session);
  return session;
}

let renewing = null;

/**
 * Get a new session without a question. Gives what "session" answers, or {go}: the address of this start of Buddy with a
 * one-time link. Otherwise it throws: "ended" when this window has to be opened again, "offline" when nobody answers, and
 * "stranger" when somebody does who has not proved to be Buddy. Only what is proved ends anything here.
 */
export function renew() {
  renewing ??= alone(renewNow).finally(() => { renewing = null; });
  return renewing;
}

async function renewNow() {
  const now = await greet();
  if (now.proved && kept("proof") && kept("boot") === now.boot) {
    const found = await send("GET", "session", undefined, { proof: kept("proof") });
    if (found.signed_in) {
      settled();
      return found;
    }
  }
  if (!key) {
    forgetSession();
    throw new Refused(403, "ended", t("error.ended"));
  }
  const { id, sign } = key;
  const stranger = () => new Refused(0, "stranger", t("error.offline"));
  if (!now.proved) throw stranger();
  const { nonce, page } = now;
  const place = [location.origin, id, nonce, page];
  let reply;
  try {
    reply = await send("POST", "renew", { id, nonce, page, answer: await sign("page", ...place) }, { seconds: 20, credentials: "omit" });
  } catch (error) {
    if (error.code === "ended" && error.extra.answer === await sign("ended", ...place)) {
      forgetAll();
      throw error;
    }
    throw error.code === "offline" ? error : stranger();
  }
  if (reply.answer !== await sign("buddy", ...place, reply.home)) throw stranger();
  const token = await sign("link", ...place); // both sides work this out, so nobody in between learns it
  if (new URL(reply.home).origin !== location.origin) return { go: `${reply.home}#open=${token}` };
  return enterWith("open", { token });
}

/** Sign out here, and in every other window of this browser. */
export async function signOut() {
  await request("POST", "sign-out", { renewals: key ? [key.id] : [] });
  forgetAll();
  localStorage.setItem("buddy.out", String(Date.now()));
}

export function forgetAll() {
  key = null;
  forgetSession();
}

/** Forget the secret, unless another window has signed in again since and stored a newer one. */
export function forgetSession(used = kept("proof")) {
  if (kept("proof") === used) localStorage.removeItem("buddy.proof");
}

// After a break, whoever answers on this port may be another program. So the page first asks, without cookie and
// without proof, which start of Buddy is there. Anybody can say the right one, so Buddy also has to prove this window's key,
// for a random value of ours. Until then nothing is sent: no secret, and nothing that somebody typed.
let unsure = true;
let broken = false; // there was a break since this page was loaded
let live = false; // the stream of events shows a break at once. Without it, every request is preceded by a proof.
// "Stop everything" has no content, so with a live stream it goes out directly, whatever else keeps Buddy busy.

function settled() {
  unsure = broken = lost = false;
}

function doubt() {
  unsure = broken = true;
}

/** Who answers, and has it proved to be Buddy? */
async function greet() {
  let now;
  try {
    now = await ask();
  } catch {
    throw new Refused(0, "offline", t("error.offline"));
  }
  // Without a key nothing can be proved. A certificate vouches for Buddy to other computers, and at the start this page's own source does.
  if (!key) return { ...now, proved: !broken || location.protocol === "https:" };
  const { id, sign } = key;
  const page = btoa(String.fromCharCode(...crypto.getRandomValues(new Uint8Array(32)))).replaceAll("+", "-").replaceAll("/", "_").replace("=", "");
  try {
    const { nonce, here } = await send("POST", "renew/ask", { id, page }, { seconds: 10, credentials: "omit" });
    return { ...now, nonce, page, proved: here === await sign("here", location.origin, id, page, now.boot) };
  } catch (error) {
    if (error.code === "offline") throw error;
    return { ...now, proved: false };
  }
}

/** Who answers? Carries nothing that is worth anything. */
export async function ask(seconds = 5) {
  const response = await fetch("/api/session", { credentials: "omit", cache: "no-store", redirect: "error", signal: AbortSignal.timeout(seconds * 1000) });
  if (!response.ok) throw new Error("refused");
  return response.json();
}

/** Tell the app that this window has no session now. ``found`` is what ``renew`` gave, if it was tried already. */
function lose(found) {
  lost = !found;
  window.dispatchEvent(Object.assign(new CustomEvent("buddy-lost"), { found }));
}

/** ``content``: the request carries something that the user typed or chose. That always waits for a fresh proof. */
async function sure(content) {
  if (lost) throw new Refused(0, "offline", t("error.offline"));
  if ((!unsure && live && !content) || !kept("proof")) return;
  const now = await greet();
  if (!now.proved) {
    lose();
    throw new Refused(0, "offline", t("error.offline"));
  }
  if (now.boot !== kept("boot")) {
    lose();
    throw new Refused(0, "restarted", t("error.restarted"));
  }
  settled();
}

/** Wait for another start of Buddy. Gives "new", "moved" (long silence, when it was to move) or "none". */
export async function untilNew(old, { pause = 500, turns = 120, moved = false } = {}) {
  let away = 0;
  for (let turn = 0; turn < turns; turn += 1) {
    await new Promise((done) => { setTimeout(done, pause); });
    try {
      const { boot } = await ask();
      away = 0;
      if (boot && boot !== old) return "new";
    } catch {
      away += 1;
      // With a bad address Buddy comes back here after a few seconds. Silence for longer means that it moved.
      if (moved && away > 20) return "moved";
    }
  }
  return "none";
}

export class Refused extends Error {
  constructor(status, code, message, extra = {}) {
    super(message);
    this.status = status;
    this.code = code;
    this.extra = extra;
  }
}

/**
 * One request, with the secrets it is given and no others. ``file`` sends its bytes instead of a body, with ``names`` as
 * headers, and ``blob`` gives the bytes of the reply.
 */
async function send(method, path, body, { proof = null, seconds = 60, credentials = "same-origin", file = null, names = {}, blob = false, stop = null } = {}) {
  const signal = AbortSignal.timeout(seconds * 1000);
  const options = { method, credentials, cache: "no-store", redirect: "error",
    headers: { "X-Buddy-Proof": proof || "none" }, signal: stop ? AbortSignal.any([signal, stop]) : signal };
  if (file) {
    options.headers["Content-Type"] = "application/octet-stream";
    for (const [name, value] of Object.entries(names)) options.headers[`X-Buddy-${name}`] = encodeURIComponent(value);
    options.body = file;
  } else if (method === "POST") {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body || {});
  }
  let response;
  let data;
  try {
    response = await fetch(`/api/${path}`, options);
    data = await (blob && response.ok ? response.blob() : response.json());
  } catch {
    if (stop?.aborted) throw new Refused(0, "stopped", t("file.stopped"));
    doubt();
    throw new Refused(response?.status || 0, "offline", t("error.offline"));
  }
  if (response.ok) return data;
  const error = data?.error || {};
  const key = `error.${error.code}`;
  throw new Refused(response.status, error.code, has(key) ? t(key, { ...error, n: error.retry_after }) : error.message || t("error.unknown"), error);
}

async function request(method, path, body, seconds = 60, again = true, more = {}) {
  await sure(Boolean(more.file) || Object.keys(body || {}).length > 0);
  const proof = kept("proof");
  const boot = kept("boot");
  try {
    return await send(method, path, body, { ...more, proof, seconds });
  } catch (error) {
    if (error.code !== "signed_out") throw error;
    // The session ended, for example after its 12 hours. This request was refused, so it can be sent once more.
    let found = null;
    if (again) {
      if (kept("proof") && kept("proof") !== proof && kept("boot") === boot) return request(method, path, body, seconds, false, more);
      found = await renew().catch(() => null);
      if (found && !found.go && kept("boot") === boot) return request(method, path, body, seconds, false, more);
    }
    lose(found);
    throw found ? new Refused(0, "restarted", t("error.restarted")) : error;
  }
}

export const get = (path, seconds) => request("GET", path, undefined, seconds);
export const post = (path, body, seconds) => request("POST", path, body, seconds);

/** A chosen file, straight into the folder. Like everything with content it goes out only after Buddy has proved itself. */
export const upload = (file, name, folder, stop) => request("POST", "tasks/uploads", null, 900, true, { file, names: { name, folder }, stop });

/** A skill as a zip. Buddy only looks at it. */
export const sendZip = (file) => request("POST", "skills/import", null, 60, true, { file, names: { name: file.name } });

/** The bytes of a file or a picture. */
export const download = (path) => request("GET", path, undefined, 900, true, { blob: true });

const SILENCE = 40000; // Buddy sends something at least every 15 seconds

/**
 * Live events. After a break it continues from the last event it saw, so nothing is lost,
 * and an event that was already handled is dropped, so nothing is handled twice.
 * onState gets "on", "off" or "resting": another window has taken this one's place.
 */
export class Stream {
  constructor({ onEvent, onState, onReset, onSignedOut }) {
    Object.assign(this, { onEvent, onState, onReset, onSignedOut });
    this.seq = 0;
    this.boot = null;
    this.control = null;
    this.timer = 0;
    this.wait = 1000;
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible" && this.running && !this.control) this.connect();
    });
    window.addEventListener("online", () => this.running && !this.control && this.connect());
  }

  start(seq) {
    this.stop();
    this.running = true;
    this.boot = null;
    this.seq = seq;
    this.connect();
  }

  stop() {
    this.running = false;
    this.close();
  }

  close() {
    clearTimeout(this.timer);
    clearTimeout(this.silence);
    live = false;
    this.control?.abort();
    this.control = null;
  }

  async connect() {
    this.close();
    const control = new AbortController();
    this.control = control;
    const listen = () => {
      clearTimeout(this.silence);
      this.silence = setTimeout(() => control.abort(), SILENCE);
    };
    let proof = null;
    try {
      listen();
      await sure();
      if (this.control !== control) return;
      proof = kept("proof");
      const response = await fetch(`/api/events?after=${this.seq}&page=${pageName}`, { headers: { "X-Buddy-Proof": proof || "none" }, credentials: "same-origin", cache: "no-store", signal: control.signal });
      if (response.status === 401) {
        if (kept("proof") && kept("proof") !== proof) {
          this.connect();
          return;
        }
        this.close();
        this.onSignedOut();
        return;
      }
      if (!response.ok) throw new Error("refused");
      const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
      let rest = "";
      for (;;) {
        const { value, done } = await reader.read();
        if (done || this.control !== control) break;
        listen();
        const blocks = (rest + value).split("\n\n");
        rest = blocks.pop();
        for (const block of blocks) {
          this.take(block);
          if (this.control !== control) return;
        }
      }
    } catch (error) {
      if (lost) {
        this.stop();
        this.onState("off");
        return;
      }
      // Anything else is handled below, like a stream that just ended.
    }
    if (this.control !== control) return;
    doubt();
    this.close();
    this.onState("off");
    this.timer = setTimeout(() => this.running && !this.control && this.connect(), this.wait);
    this.wait = Math.min(this.wait * 1.6, 10000);
  }

  take(block) {
    let name = "";
    let data = "";
    for (const row of block.split("\n")) {
      if (row.startsWith("event: ")) name = row.slice(7);
      else if (row.startsWith("data: ")) data = row.slice(6);
    }
    if (!data) return;
    const message = JSON.parse(data);
    if (name === "hello") {
      this.wait = 1000;
      live = true;
      const replaced = this.boot !== null && this.boot !== message.boot;
      this.boot = message.boot;
      this.onState("on");
      if (replaced) this.onReset();
    } else if (name === "bye") {
      this.close();
      this.onState("resting");
    } else if (name === "signed_out") {
      this.stop();
      this.onSignedOut();
    } else if (!name && message.seq > this.seq) {
      this.seq = message.seq;
      this.onEvent(message);
    }
  }
}
