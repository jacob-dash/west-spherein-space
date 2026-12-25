// The page in a real browser, phone size and TV with a remote, with a fake player: reload, resume, next episode, lost
// connection. Needs Node 22 and Playwright's headless shell (or CHROME=<path>); no packages.
//
//     node --test tests/page.test.mjs
//
// The fake player is https://player.test, answered inside the browser. It plays nothing: the test says what it reports.
import { after, before, beforeEach, test } from "node:test";
import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { existsSync, mkdtempSync, readdirSync, rmSync } from "node:fs";
import { homedir, tmpdir } from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const FILM = "/watch/movie/tt0000002", SHOW = "/watch/series/tt0000001";
const WIN = process.platform === "win32";

function chrome() {
    if (process.env.CHROME) return process.env.CHROME;
    const root = path.join(WIN ? process.env.LOCALAPPDATA : path.join(homedir(), ".cache"), "ms-playwright");
    const found = (existsSync(root) ? readdirSync(root) : []).filter((d) => d.startsWith("chromium_headless_shell-"))
        .sort((a, b) => b.split("-")[1] - a.split("-")[1])
        .flatMap((d) => readdirSync(path.join(root, d)).map((s) => path.join(root, d, s)))
        .flatMap((d) => ["chrome-headless-shell", "headless_shell"].map((n) => path.join(d, n + (WIN ? ".exe" : "")))).find(existsSync);
    if (!found) throw new Error("no headless browser: set CHROME");
    return found;
}
const python = process.env.SPHERE_PYTHON || (WIN ? path.join(process.env.LOCALAPPDATA, "Programs/Python/Python313/python.exe") : "python3");
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function until(what, fn, ms = 8000) {
    const end = Date.now() + ms;
    for (let last; ;) {
        try { const v = await fn(); if (v) return v; last = v; } catch (e) { last = e; }
        if (Date.now() > end) throw new Error(`waited for ${what}; last: ${last?.message ?? JSON.stringify(last)}`);
        await sleep(40);
    }
}
const line = (stream, match) => new Promise((ok, no) => {
    let text = "";
    stream.on("data", (d) => { text += d; const m = text.match(match); if (m) ok(m); });
    stream.on("end", () => no(new Error("ended early: " + text)));
});

let web, browser, socket, base, profile, tab;
let calls = 0;
const waiting = new Map(), listeners = new Set();
function cdp(method, params = {}, sessionId) {
    const id = ++calls;
    socket.send(JSON.stringify({ id, method, params, sessionId }));
    return new Promise((ok, no) => waiting.set(id, { ok, no, method }));
}

before(async () => {
    web = spawn(python, [path.join(HERE, "page_server.py")], { stdio: ["ignore", "pipe", "inherit"] });
    base = `http://127.0.0.1:${(await line(web.stdout, /"port": (\d+)/))[1]}`;
    profile = mkdtempSync(path.join(tmpdir(), "west-page-"));
    browser = spawn(chrome(), ["--headless", "--remote-debugging-port=0", `--user-data-dir=${profile}`, "--no-first-run",
        "--disable-gpu", "--disable-site-isolation-trials", "--disable-features=IsolateOrigins,site-per-process", "about:blank"],
        { stdio: ["ignore", "ignore", "pipe"] });
    socket = new WebSocket((await line(browser.stderr, /ws:\/\/\S+/))[0]);
    await new Promise((ok, no) => { socket.onopen = ok; socket.onerror = no; });
    socket.onmessage = (m) => {
        const d = JSON.parse(m.data), w = waiting.get(d.id);
        if (w) { waiting.delete(d.id); d.error ? w.no(new Error(`${w.method}: ${d.error.message}`)) : w.ok(d.result); }
        else for (const f of listeners) f(d);
    };
});
after(async () => {
    try { if (socket?.readyState === 1) await Promise.race([cdp("Browser.close"), sleep(3000)]); } catch {}
    for (const p of [browser, web]) if (p && p.exitCode === null) WIN ? spawnSync("taskkill", ["/T", "/F", "/PID", String(p.pid)]) : p.kill("SIGKILL");
    await sleep(300);
    try { rmSync(profile, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 }); } catch {}
});
beforeEach(async () => { await tab?.close(); tab = null; await fetch(base + "/test/reset", { method: "POST", body: "{}" }); });

/** A device: its own cookies and storage (a browser context), a tab, and switches for what it can reach. */
async function device({ tv = false } = {}) {
    const { browserContextId } = await cdp("Target.createBrowserContext");
    const { targetId } = await cdp("Target.createTarget", { url: "about:blank", browserContextId });
    const { sessionId } = await cdp("Target.attachToTarget", { targetId, flatten: true });
    const send = (method, params) => cdp(method, params, sessionId);
    const t = { offline: false, posts: [], errors: [], players: [] };
    const on = async (d) => {
        if (d.sessionId !== sessionId) return;
        if (d.method === "Runtime.exceptionThrown") t.errors.push(d.params.exceptionDetails.exception?.description);
        if (d.method === "Page.javascriptDialogOpening") send("Page.handleJavaScriptDialog", { accept: true });
        if (d.method !== "Fetch.requestPaused") return;
        const { requestId, request } = d.params, url = new URL(request.url);
        const answer = url.host === "player.test"
            ? ["Fetch.fulfillRequest", { requestId, responseCode: 200, responseHeaders: [{ name: "Content-Type", value: "text/html" }], body: btoa("<body>player") }]
            : url.origin !== base ? ["Fetch.failRequest", { requestId, errorReason: "NameNotResolved" }]
            : t.offline && request.method === "POST" ? ["Fetch.failRequest", { requestId, errorReason: "InternetDisconnected" }]
            : ["Fetch.continueRequest", { requestId }];
        if (url.host === "player.test") t.players.push(url.pathname + url.search);
        if (request.method === "POST" && !t.offline) t.posts.push(url.pathname);
        if (url.pathname === t.slow) await sleep(1500);
        await send(...answer).catch(() => {});
    };
    listeners.add(on);
    await send("Page.enable"); await send("Runtime.enable");
    await send("Fetch.enable", { patterns: [{ urlPattern: "*" }] });
    await send("Emulation.setDeviceMetricsOverride", tv ? { width: 1920, height: 1080, deviceScaleFactor: 1, mobile: false } : { width: 390, height: 844, deviceScaleFactor: 2, mobile: true });
    if (tv) await send("Emulation.setUserAgentOverride", { userAgent: "Mozilla/5.0 (Linux; Android 11; AFTKA) SphereTV/1.0 WestTV/2" });
    t.run = async (expression) => {
        const r = await send("Runtime.evaluate", { expression, awaitPromise: true, returnByValue: true });
        if (r.exceptionDetails) throw new Error(r.exceptionDetails.exception?.description || r.exceptionDetails.text);
        return r.result.value;
    };
    t.open = async (url) => { t.players.length = 0; await send("Page.navigate", { url: base + url }); };
    t.reload = async () => { t.players.length = 0; await send("Page.reload"); };
    t.shows = (text) => until(`"${text}" on the page`, () => t.run(`document.body.innerText.includes(${JSON.stringify(text)})`));
    t.click = (selector) => until(selector, () => t.run(`(() => { const e = document.querySelector(${JSON.stringify(selector)}); e?.click(); return !!e; })()`));
    t.key = async (key, code = key) => {
        const vk = { ArrowUp: 38, ArrowDown: 40, ArrowLeft: 37, ArrowRight: 39, Enter: 13, Escape: 27 }[key];
        await send("Input.dispatchKeyEvent", { type: "keyDown", key, code, windowsVirtualKeyCode: vk, ...(key === "Enter" ? { text: "\r" } : {}) });
        await send("Input.dispatchKeyEvent", { type: "keyUp", key, code, windowsVirtualKeyCode: vk });
    };
    /** The start time the page gave the player it opened (0 when it gave none). */
    t.startedAt = async () => { const u = await until("the player", () => t.players.at(-1)); return Number(new URL(u, "https://x").searchParams.get("startAt") || 0); };
    const say = (message) => t.run(`(() => { const f = document.querySelector("#player iframe");
        window.dispatchEvent(new MessageEvent("message", { data: ${JSON.stringify(message)}, source: f.contentWindow })); })()`);
    /** The player reports its position, as VidLink does (or, in the TV app, as the app's frame script does). */
    t.plays = async (time, duration, event = "timeupdate") => {
        await until("the player", () => t.run(`!!document.querySelector("#player iframe") && !!player`));
        await say(tv ? { westtv: "status", t: time, d: duration, paused: event === "pause", ended: event === "ended" }
            : { type: "PLAYER_EVENT", data: { event, currentTime: time, duration } });
    };
    t.close = async () => { listeners.delete(on); await cdp("Target.disposeBrowserContext", { browserContextId }).catch(() => {}); assert.deepEqual(t.errors, []); };
    return t;
}
const kept = async (id) => (await (await fetch(base + "/test/watch")).json())[id];
const film = () => kept("tt0000002");
const place = (doc, unit) => doc?.pos[unit]?.t;

test("a reload goes on from where playback had come", async () => {
    tab = await device();
    await tab.open(FILM + "?t=600");
    assert.equal(await tab.startedAt(), 600);
    assert.equal(await tab.run("location.search"), "");
    await tab.plays(610, 6000);
    await tab.plays(1500, 6000);          // moved ahead by hand; the last report was a moment ago, so this one waits
    await tab.reload();
    assert.equal(await tab.startedAt(), 1500);
    await until("the place", async () => place(await film(), "movie") === 1500);
});

test("opening a half-watched film never sets it back", async () => {
    tab = await device();
    await tab.open(FILM);
    await tab.plays(1800, 6000, "pause");
    await until("the place", async () => place(await film(), "movie") === 1800);
    await tab.open("/");
    await tab.click("#hero .btn.primary");
    assert.equal(await tab.startedAt(), 1800);
    // the player starts from the beginning before it seeks
    await tab.plays(0.5, 6000, "play");
    await tab.plays(3, 6000, "pause");
    await tab.reload();
    assert.equal(await tab.startedAt(), 1800);
    assert.equal(place(await film(), "movie"), 1800);
});

test("Start over starts at the beginning, once", async () => {
    tab = await device();
    await tab.open(FILM);
    await tab.plays(1800, 6000, "pause");
    await until("the place", async () => place(await film(), "movie") === 1800);
    await tab.open("/movie/tt0000002");
    await tab.shows("Resume");
    await tab.click('#playBox a[href$="?t=0"]');
    assert.equal(await tab.startedAt(), 0);
    await tab.plays(200, 6000, "pause");
    await until("the new place", async () => place(await film(), "movie") === 200);
    await tab.reload();
    assert.equal(await tab.startedAt(), 200);
});

test("the end offers the next episode and goes there", async () => {
    tab = await device();
    await tab.open(SHOW + "/1/1");
    await tab.plays(2395, 2400);
    await tab.shows("Up next");
    await tab.click("#nowBtn");
    await until("the next episode", () => tab.run(`location.pathname.endsWith("/1/2")`));
    await until("both saved", async () => { const d = await kept("tt0000001"); return d?.seen["1:1"] && d.last.unit === "1:2"; });
    await tab.open("/");
    await tab.shows("S1 · E2");
});

test("Next in the middle finishes the episode, also when watching again", async () => {
    tab = await device();
    const post = (body) => fetch(base + "/api/seen", { method: "POST", body: JSON.stringify({ type: "series", id: "tt0000001", ...body }) });
    await post({ s: 2, e: 3, on: true, upto: true });
    await tab.open(SHOW + "/1/1");
    await tab.plays(700, 2400, "pause");
    await until("the round", async () => (await kept("tt0000001")).again > 0);
    await tab.plays(900, 2400);
    await tab.click("#pNext");
    await until("the next episode", async () => (await kept("tt0000001")).last.unit === "1:2");
    await sleep(200);
    assert.equal(place(await kept("tt0000001"), "1:1"), 0);
    await tab.open("/");
    await tab.shows("S1 · E2");
});

test("a lost connection loses nothing", async () => {
    tab = await device();
    await tab.open(FILM);
    await tab.plays(300, 6000, "pause");
    await until("the place", async () => place(await film(), "movie") === 300);
    tab.offline = true;
    await tab.plays(2000, 6000, "pause");
    await sleep(200);
    assert.equal(place(await film(), "movie"), 300);
    // still offline, reloaded: the browser knows better than the server, also when the page takes its time to load
    tab.slow = "/api/providers";
    await tab.reload();
    assert.equal(await tab.startedAt(), 2000);
    tab.offline = false;
    await tab.run(`dispatchEvent(new Event("online"))`);
    await until("the late report", async () => place(await film(), "movie") === 2000);
    await until("an empty outbox", () => tab.run(`!Object.keys(localStorage).some((k) => k.startsWith("west.out."))`));
});

test("a report that waited does not undo what another device did since", async () => {
    tab = await device();
    await tab.open(FILM);
    tab.offline = true;
    await tab.plays(400, 6000, "pause");
    await sleep(1100);
    await fetch(base + "/api/progress", { method: "POST", body: JSON.stringify({ type: "movie", id: "tt0000002", t: 3300, d: 6000, sid: "tv", n: 1 }) });
    tab.offline = false;
    await tab.open("/");
    await until("an empty outbox", () => tab.run(`!Object.keys(localStorage).some((k) => k.startsWith("west.out."))`));
    assert.equal(place(await film(), "movie"), 3300);
});

test("a place that could not be sent loses to a newer one from another device", async () => {
    tab = await device();
    await tab.open(FILM);
    tab.offline = true;
    await tab.plays(400, 6000, "pause");
    await sleep(300);
    await fetch(base + "/api/progress", { method: "POST", body: JSON.stringify({ type: "movie", id: "tt0000002", t: 3300, d: 6000, sid: "tv", n: 1 }) });
    await tab.reload();
    assert.equal(await tab.startedAt(), 3300);
});

test("a server of the version before gives its place and keeps it", async () => {
    tab = await device();
    await fetch(base + "/api/progress", { method: "POST", body: JSON.stringify({ type: "movie", id: "tt0000002", t: 2000, d: 6000, sid: "tv", n: 1 }) });
    await fetch(base + "/test/old", { method: "POST", body: "{}" });
    await tab.open(FILM);
    assert.equal(await tab.startedAt(), 2000);
    await until("the opening", async () => (await (await fetch(base + "/test/opened")).json()).t === 2000);
});

test("the finish is said once", async () => {
    tab = await device();
    await tab.open(FILM);
    await tab.plays(5950, 6000);
    await until("the finish", async () => !!(await film())?.seen.movie);
    const at = (await film()).seen.movie;
    await tab.plays(5990, 6000);
    await tab.run("player.flush()");
    await sleep(300);
    assert.equal((await film()).seen.movie, at);
});

test("a finish made offline arrives, though the next episode was opened since", async () => {
    tab = await device();
    await tab.open(SHOW + "/1/1");
    await tab.plays(500, 2400, "pause");
    tab.offline = true;
    await tab.plays(2395, 2400);
    await tab.click("#nowBtn");
    await until("the next episode", () => tab.run(`location.pathname.endsWith("/1/2")`));
    await tab.plays(100, 2400, "pause");
    tab.offline = false;
    await tab.run(`dispatchEvent(new Event("online"))`);
    await until("everything", async () => { const d = await kept("tt0000001"); return d.seen["1:1"] && place(d, "1:2") === 100; });
});

test("the title page follows a watched mark", async () => {
    tab = await device();
    await tab.open("/series/tt0000001");
    await tab.shows("Play S1 · E1");
    await tab.click('.check[data-s="1"][data-e="1"]');
    await tab.shows("Watch S1 · E2");
});

test("a description finds the film, nothing found says so", async () => {
    tab = await device();
    await tab.open("/search?q=" + encodeURIComponent("a boy sees dead people"));
    await tab.shows("By the story");
    await tab.shows("The Sixth Sense");
    await tab.shows("CC BY-SA 4.0");
    await tab.open("/search?q=zzqxv");
    await tab.shows("Nothing found");
});

test("More like this comes from the catalogue", async () => {
    tab = await device();
    await tab.open("/movie/tt0107290");   // Jurassic Park (the stand-in source calls every film "A Film")
    await tab.shows("The Lost World: Jurassic Park");
    assert.match(await tab.run(`document.querySelector("#similar").innerText`), /TVmaze.*Wikipedia.*CC BY-SA/s);
});

test("an end without a time does not open the way for the start", async () => {
    tab = await device();
    await tab.open(FILM);
    await tab.plays(1800, 6000, "pause");
    await until("the place", async () => place(await film(), "movie") === 1800);
    await tab.reload();
    await tab.plays(3, 6000);
    await tab.plays(undefined, 6000, "ended");   // an advertisement's end, say
    await tab.plays(4, 6000, "pause");
    await tab.run(`outbox.settle()`);
    await sleep(500);
    assert.equal(place(await film(), "movie"), 1800);
});

const health = (h) => fetch(base + "/test/health", { method: "POST", body: JSON.stringify(h) });
/** The last player opened is this one: "silent", or "movie" and "tv" of the other (one just left can still ask late). */
const opened = (want) => until(`${want} opened`, () => tab.players.at(-1)?.split("/")[1] === want);
const pick = async (id) => { tab.players.length = 0; await tab.click("#srvBtn"); await tab.click(`button.prov[data-id="${id}"]`); };
const keptServer = (id, want) => until(`${want} kept`, async () => (await kept(id))?.server?.id === want);

test("a picked server is kept for that title only, on every device and episode", async () => {
    tab = await device();
    await tab.open(SHOW + "/1/1");
    await opened("tv");
    await pick("silent");
    await opened("silent");
    await tab.shows("cannot keep your place");
    await keptServer("tt0000001", "silent");
    tab.players.length = 0;
    await tab.click("#pNext");
    await opened("silent");
    await tab.open(FILM);
    await opened("movie");
    await tab.close();
    tab = await device({ tv: true });
    await tab.open(SHOW + "/2/1");
    await opened("silent");
    await tab.open(FILM);
    await opened("movie");
});

test("TV app: a silent server is picked without the warning, for the app reports the place", async () => {
    tab = await device({ tv: true });
    await tab.open(FILM);
    await pick("silent");
    await opened("silent");
    await keptServer("tt0000002", "silent");
    assert.equal(await tab.run(`document.body.innerText.includes("cannot keep your place")`), false);
    assert.equal(await tab.run(`!!document.querySelector(".toast")`), false);
});

test("opening a title on a silent server picked elsewhere says so, once", async () => {
    const post = { method: "POST", body: JSON.stringify({ type: "series", id: "tt0000001", server: "silent", sid: "tv", n: 1 }) };
    await fetch(base + "/api/server", post);
    tab = await device();
    await tab.open(SHOW + "/1/1");
    await opened("silent");
    await tab.shows("cannot keep your place");
    tab.players.length = 0;
    await tab.click("#pNext");
    await opened("silent");
    await sleep(200);
    assert.equal(await tab.run(`!!document.querySelector(".toast")`), false);
});

test("a pick the version before does not know waits for the next one", async () => {
    const before = (on) => fetch(base + "/test/before", { method: "POST", body: JSON.stringify({ on }) });
    tab = await device();
    await before(true);
    await tab.open(FILM);
    await pick("silent");
    await until("the refusal", () => tab.posts.includes("/api/server"));
    await sleep(300);
    await before(false);
    await tab.run(`dispatchEvent(new Event("online"))`);
    await keptServer("tt0000002", "silent");
});

test("a server picked before the check knew it is kept", async () => {
    tab = await device();
    await tab.open(FILM);
    await pick("silent");
    await keptServer("tt0000002", "silent");
    await health({ fake: true, silent: false });
    await tab.reload();
    await opened("silent");
});

test("a pick made offline counts at once, arrives later and costs no place", async () => {
    tab = await device();
    await tab.open(FILM);
    await until("the opening", film);
    tab.offline = true;
    await tab.plays(700, 6000, "pause");
    await pick("silent");
    await tab.reload();
    await opened("silent");
    assert.equal((await film()).server, undefined);
    tab.offline = false;
    await tab.run(`dispatchEvent(new Event("online"))`);
    await keptServer("tt0000002", "silent");
    await until("the place", async () => place(await film(), "movie") === 700);
});

test("a kept server that is down gives way, and is back when it works again", async () => {
    tab = await device();
    await health({ fake: true, silent: true });
    await tab.open(FILM);
    await pick("silent");
    await keptServer("tt0000002", "silent");
    await health({ silent: false });
    await tab.reload();
    await opened("movie");
    await tab.click("#srvBtn");
    await tab.shows("Silent is remembered for this title, but looks down right now");
    await health({ fake: false });   // everything looks down: then it is the check that fails
    await tab.reload();
    await opened("silent");
    await health({ fake: true, silent: true });
    await tab.reload();
    await opened("silent");
});

test("a server picked while the check called it down is kept all the same", async () => {
    tab = await device();
    await health({ fake: true, silent: false });
    await tab.open(FILM);
    await pick("silent");
    await keptServer("tt0000002", "silent");
    await tab.reload();
    await opened("silent");
});

test("the server for other titles has its own switch", async () => {
    tab = await device();
    await tab.open(FILM);
    await pick("silent");
    await tab.click("#srvBtn");
    await tab.click("#usualChk");
    await tab.open(SHOW + "/1/1");
    await opened("silent");
    await tab.click("#srvBtn");
    await tab.click("#usualChk");
    await tab.reload();
    await opened("tv");
});

test("a watch party stays on its server for the next episode", async () => {
    tab = await device();
    await health({ fake: true, silent: true });
    await tab.open(SHOW + "/1/1");
    await pick("silent");
    await keptServer("tt0000001", "silent");
    await tab.run(`Object.defineProperty(Party, "on", { get: () => true }); Party.attach = (src) => { window.src = src; }; providersCache = null`);
    // meanwhile another device picks another server, and the check calls this one down
    await fetch(base + "/api/server", { method: "POST", body: JSON.stringify({ type: "series", id: "tt0000001", server: "fake", sid: "tv", n: 1 }) });
    await keptServer("tt0000001", "fake");
    await health({ silent: false });
    tab.players.length = 0;
    await tab.click("#pNext");
    await opened("silent");
    await until("the party's question", () => tab.run(`!!window.src?.media()`));
    await tab.reload();                          // the party is taken up again only after the player has opened
    await opened("silent");
    await tab.run(`outbox.settle()`);
    await tab.open(SHOW + "/1/2");               // no party any more (this page has the real Party)
    await opened("tv");
});

test("\"this PC\" opens a title on its server", async () => {
    tab = await device();
    await fetch(base + "/api/server", { method: "POST", body: JSON.stringify({ type: "movie", id: "tt0000002", server: "silent", sid: "tv", n: 1 }) });
    await fetch(base + "/test/local", { method: "POST", body: "{}" });
    await tab.open(FILM);
    await opened("silent");
});

test("a guest's pick stays in the guest's browser", async () => {
    tab = await device();
    await fetch(base + "/test/guest", { method: "POST", body: "{}" });
    await tab.open(SHOW + "/1/1");
    await pick("silent");
    tab.players.length = 0;
    await tab.click("#pNext");
    await opened("silent");
    await tab.open(FILM);
    await opened("movie");
    assert.equal(await kept("tt0000001"), undefined);
});

test("TV remote: resume from Continue, and the player is taken to the place", async () => {
    tab = await device({ tv: true });
    await tab.open(FILM);
    await tab.plays(1800, 6000, "pause");
    await until("the place", async () => place(await film(), "movie") === 1800);
    await tab.open("/");
    await tab.shows("1h 10m left");
    await until("focus", () => tab.run(`document.activeElement.matches("a,button")`));
    for (let i = 0; i < 6 && !await tab.run(`!!document.activeElement.closest("#cont")`); i++) { await tab.key("ArrowDown"); await sleep(150); }
    assert.ok(await tab.run(`!!document.activeElement.closest("#cont")`), "Down reaches Continue watching");
    await tab.key("Enter");
    assert.equal(await tab.startedAt(), 1800);
    // This player ignores the start time and plays from 0: the page must seek it, and save nothing until it is there.
    await tab.run(`window.said = []; window.prompt = (m) => { said.push(m); return ""; };`);
    await tab.plays(2, 6000);
    await tab.plays(4, 6000);
    await tab.plays(1801, 6000);
    await tab.plays(1830, 6000, "pause");
    await tab.key("Escape");
    await until("the place", async () => place(await film(), "movie") >= 1801);
});

test("TV remote: OK on the up-next card plays the next episode", async () => {
    tab = await device({ tv: true });
    await tab.open(SHOW + "/1/1");
    await tab.plays(2395, 2400);
    await tab.shows("Up next");
    await until("focus on the card", () => tab.run(`document.activeElement.id === "nowBtn"`));
    await tab.key("Enter");
    await until("the next episode", () => tab.run(`location.pathname.endsWith("/1/2")`));
    await until("the finish", async () => !!(await kept("tt0000001"))?.seen["1:1"]);
});
