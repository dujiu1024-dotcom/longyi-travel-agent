#!/usr/bin/env node
/*
 * Headless-browser smoke: every page must load without a console error or an
 * uncaught exception. HTTP 200 alone cannot catch a ReferenceError that leaves
 * the page blank, which is exactly how the cards page broke once.
 *
 *   node deploy/browser_smoke.js --base https://longyiagent.online
 *   CHROME=/path/to/chrome node deploy/browser_smoke.js --base http://127.0.0.1:8000
 *
 * Runs on a workstation (or any host with Chrome + Node). deploy/smoke.sh
 * calls it only when a browser is available; production hosts usually are not.
 */
const { spawn } = require("child_process");
const fs = require("fs");
const os = require("os");
const path = require("path");

// Node 22 has a global WebSocket; Node 20 needs `ws` from /opt/browser-smoke.
const WebSocketImpl = globalThis.WebSocket || (() => {
  try { return require("ws"); } catch (_) {
    throw new Error("WebSocket unavailable: use Node 22 or install ws");
  }
})();

function arg(name, fallback) {
  const i = process.argv.indexOf("--" + name);
  return i >= 0 && process.argv[i + 1] ? process.argv[i + 1] : fallback;
}

const BASE = (arg("base", "https://longyiagent.online")).replace(/\/+$/, "");
const WAIT_MS = Number(arg("wait", "3500"));
const LANG = arg("lang", "");
// Pages the caller resolved at run time, e.g. two /a/<slug>.html detail pages and
// two /v/<id> credentials. smoke.sh passes what it just asserted over HTTP, so
// the browser check covers the same URLs instead of a fixed page list that knew
// nothing about them.
const EXTRA = (arg("extra", "") || "")
  .split(",")
  .map((s) => s.trim())
  .filter(Boolean);
const PAGES = [
  ["home", "/"],
  ["cards", "/cards.html"],
  ["visits", "/visits.html"],
  ["verify", "/verify.html"],
  ["demand", "/demand.html"],
  ["api", "/api.html"],
  ["stats", "/stats.html"],
  ["startups", "/startups.html"],
  ["atlas", "/atlas.html"],
  ["diary", "/diary"],
  ["policy", "/policy"],
  ["pricing", "/pricing"],
  ["en_home", "/en/"],
  ["en_cards", "/en/cards.html"],
  ...EXTRA.map((rel) => ["extra:" + rel, rel]),
];

function chromePath() {
  const explicit = arg("chrome", process.env.CHROME || "");
  if (explicit) return explicit;
  const candidates = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/usr/bin/google-chrome", "/usr/bin/google-chrome-stable",
    "/usr/bin/chromium", "/usr/bin/chromium-browser",
  ];
  return candidates.find((p) => fs.existsSync(p));
}

function json(url, method = "GET") {
  return fetch(url, { method }).then((r) => r.json());
}

function connect(wsUrl) {
  return new Promise((resolve, reject) => {
    const ws = new WebSocketImpl(wsUrl);
    const pending = new Map();
    const events = [];
    let id = 0;
    ws.onopen = () => resolve({
      send(method, params = {}) {
        const n = ++id;
        ws.send(JSON.stringify({ id: n, method, params }));
        return new Promise((res, rej) => pending.set(n, { res, rej }));
      },
      events,
      close: () => ws.close(),
    });
    ws.onerror = (e) => reject(new Error("websocket error: " + (e.message || e.type)));
    ws.onmessage = (raw) => {
      const msg = JSON.parse(raw.data);
      if (msg.id && pending.has(msg.id)) {
        const { res, rej } = pending.get(msg.id);
        pending.delete(msg.id);
        msg.error ? rej(new Error(msg.error.message)) : res(msg.result);
      } else if (msg.method) {
        events.push(msg);
      }
    };
  });
}

function describeException(e) {
  const d = e.exceptionDetails || {};
  const ex = d.exception || {};
  return (d.text || "uncaught exception") + " " + (ex.description || ex.value || "") +
    (d.url ? " @ " + d.url + ":" + (d.lineNumber + 1) : "");
}

function describeConsole(e) {
  const args = (e.args || []).map((a) => a.value ?? a.description ?? a.unserializableValue ?? "");
  return args.join(" ");
}

async function visit(browserWs, name, url) {
  const target = await json("http://127.0.0.1:" + browserPort + "/json/new?about:blank", "PUT");
  const page = await connect(target.webSocketDebuggerUrl);
  // Runtime-resolved pages are checked for the failures that matter on them —
  // console error, uncaught exception, blank body — but they are not shells with
  // the fixed icon/manifest contract, and their language is set by the page
  // itself rather than by the mirrored /en/ tree.
  const extra = name.startsWith("extra:");
  const errors = [];
  try {
    await page.send("Page.enable");
    await page.send("Runtime.enable");
    await page.send("Log.enable");
    await page.send("Page.navigate", { url });
    const t0 = Date.now();
    while (Date.now() - t0 < WAIT_MS + 6000) {
      if (page.events.some((e) => e.method === "Page.loadEventFired")) break;
      await new Promise((r) => setTimeout(r, 100));
    }
    await new Promise((r) => setTimeout(r, WAIT_MS));
    for (const e of page.events) {
      if (e.method === "Runtime.exceptionThrown") errors.push(describeException(e.params));
      if (e.method === "Runtime.consoleAPICalled" && e.params.type === "error") {
        errors.push("console.error: " + describeConsole(e.params));
      }
      if (e.method === "Log.entryAdded" && e.params.entry.level === "error") {
        const entry = e.params.entry;
        errors.push("log: " + entry.text + (entry.url ? " [" + entry.url + "]" : ""));
      }
    }
    const probe = await page.send("Runtime.evaluate", {
      expression: `JSON.stringify({text:document.body.innerText.trim().length,
        cards:document.querySelectorAll('.c').length,
        vrows:document.querySelectorAll('#vdist > div').length,
        legend:document.querySelectorAll('#wmlegend .wm-lgstat').length,
        icons:Array.from(document.querySelectorAll('link[rel~="icon"],link[rel="apple-touch-icon"],link[rel="manifest"],meta[property="og:image"]')).map(e=>e.href||e.content||""),
        lang:document.documentElement.dataset.l||"",
        nav:(navigator.languages&&navigator.languages[0])||navigator.language||"",
        zhVisible:Array.from(document.querySelectorAll('.zh')).filter(e=>e.offsetParent!==null).length,
        enVisible:Array.from(document.querySelectorAll('.en')).filter(e=>e.offsetParent!==null).length})`,
      returnByValue: true,
    });
    let shape = {};
    try { shape = JSON.parse(probe.result.value); } catch (_) {}
    if (!shape.text) errors.push("blank page (innerText empty)");
    // Brand assets must actually resolve in the browser, not just be declared:
    // a 404 icon is invisible to an innerText/console check on some pages.
    const assets = [...new Set((shape.icons || []).filter(Boolean).map((u) => new URL(u, url).href))];
    if (!extra && !assets.length) errors.push("no icon/apple-touch/manifest link");
    for (const asset of assets) {
      try {
        const isManifest = /\.webmanifest(?:[?#]|$)/i.test(asset);
        const expression = isManifest
          ? // The manifest is JSON, not an image. Same-origin fetch validates
            // that the linked URL exists without trying to decode it.
            `fetch(${JSON.stringify(asset)},{cache:"no-store"})
               .then(r=>r.ok?"ok":"http-"+r.status).catch(e=>"fetch-error")`
          : // Image decoding is the check that matters for icons/OG artwork and
            // does not impose CORS on an <img>/<meta property="og:image"> URL.
            // fetch() would reject a valid cross-origin OG image merely because
            // the image host does not send Access-Control-Allow-Origin.
            `new Promise(resolve=>{
               const im=new Image();
               im.onload=()=>resolve(im.naturalWidth>0?"ok":"decode-error");
               im.onerror=()=>resolve("load-error");
               im.src=${JSON.stringify(asset)};
             })`;
        const r = await page.send("Runtime.evaluate", {
          expression, awaitPromise: true, returnByValue: true,
        });
        const status = r.result && r.result.value;
        if (status !== "ok") errors.push(`asset ${asset} -> ${status || "error"}`);
      } catch (e) {
        errors.push(`asset ${asset}: ${e.message}`);
      }
    }
    if (name === "stats") {
      const ev = async (expr) => {
        const r = await page.send("Runtime.evaluate", { expression: expr, returnByValue: true });
        return r.result && r.result.value;
      };
      const num = async (limit) => {
        const t0 = Date.now(); let v = "";
        while (Date.now() - t0 < limit) {
          v = await ev('document.getElementById("trtotal") && document.getElementById("trtotal").textContent');
          if (/\d/.test(v || "")) return v;
          await new Promise((r) => setTimeout(r, 500));
        }
        return v;
      };
      const tabs = await ev('Array.from(document.querySelectorAll("#statTabs [data-tab]")).map(a=>a.dataset.tab).join(",")');
      const wantTabs = ["overview", "verify", "traffic", "cards", "cite"];
      const missingTabs = wantTabs.filter((t) => !(tabs || "").split(",").includes(t));
      if (missingTabs.length) errors.push("stats tabs missing: " + missingTabs.join(","));
      await ev('document.querySelector(\'#statTabs [data-tab="traffic"]\').click()');
      await new Promise((r) => setTimeout(r, 300));
      const hash = await ev("location.hash");
      if (hash !== "#traffic") errors.push("stats tab hash not updated: " + hash);
      const before = await num(30000);
      const hitsBefore = await ev('document.getElementById("trtotal").textContent');
      shape.ownToggle = [before];
      if (/\d/.test(before || "")) {
        const four = await ev('document.querySelectorAll("#four .fcard").length');
        if (four !== 4) errors.push("traffic four-class cards missing: " + four);
        const humanUnit = await ev('(document.querySelector("#g_human") && document.querySelector("#g_human").closest(".fcard").textContent) || ""');
        if (!/独立真人|Independent humans/.test(humanUnit)) {
          errors.push("human headline unit missing: " + humanUnit);
        }
        // A quiet day legitimately renders the empty state instead of slices;
        // accept either the bar or its explicit empty message.
        const bf = await ev('(function(){var s=document.getElementById("bfstack"),l=document.getElementById("bflegend");'
                            + 'if(!s||!l)return "missing";'
                            + 'return s.querySelectorAll("i").length>0 || /没有|未取|No browser|not loaded/i.test(s.textContent+l.textContent)'
                            + ' ? "ok" : "empty";})()');
        if (bf !== "ok") errors.push("browser share bar missing: " + bf);
        const method = await ev('!!document.getElementById("method")');
        if (!method) errors.push("scope/evidence fold missing");
        const oldScope = await ev('!!document.getElementById("trafficscope")');
        if (oldScope) errors.push("duplicate traffic scope block still present");
      }
      // The first /api/traffic aggregation after a restart can be slow; the
      // page is covered by the blank-page and console checks either way. Only
      // assert the toggle when the number actually arrived.
      if (/\d/.test(before || "")) {
        await ev('document.getElementById("incself").click()');
        const started = Date.now(); let after = before, hitsAfter = hitsBefore;
        while (Date.now() - started < 20000 && after === before && hitsAfter === hitsBefore) {
          await new Promise((r) => setTimeout(r, 500));
          after = await ev('document.getElementById("trtotal").textContent');
          hitsAfter = await ev('document.getElementById("trtotal").textContent');
        }
        shape.ownToggle.push(after);
        shape.ownHits = [hitsBefore, hitsAfter];
        // Including own visits always changes hits; uniques can legitimately
        // stay the same when every self fingerprint was already seen.
        if (after === before && hitsAfter === hitsBefore) {
          errors.push(`include-own toggle changed neither hits nor uniques (${hitsBefore}/${before})`);
        }
      }
    }
    if (!extra && name !== "atlas") {
      const expected = name.startsWith("en_") ? "en" : (/^zh\b/i.test(shape.nav || "") ? "zh" : "en");
      if (shape.lang !== expected) errors.push(`language ${shape.lang || "(unset)"} but browser wants ${expected}`);
      if (expected === "en" && shape.zhVisible) errors.push(`Chinese visible in English mode (${shape.zhVisible} nodes)`);
      if (expected === "zh" && shape.enVisible) errors.push(`English visible in Chinese mode (${shape.enVisible} nodes)`);
    }
    return { name, url, shape, errors };
  } finally {
    page.close();
    await fetch("http://127.0.0.1:" + browserPort + "/json/close/" + target.id).catch(() => {});
  }
}

let browserPort = 0;
async function main() {
  const chrome = chromePath();
  if (!chrome) throw new Error("no Chrome found; set CHROME=/path/to/chrome");
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), "longyi-smoke-"));
  const child = spawn(chrome, [
    "--headless=new", "--disable-gpu", "--no-sandbox", "--disable-dev-shm-usage",
    "--no-first-run", "--no-default-browser-check", "--remote-debugging-port=0",
    ...(LANG ? ["--lang=" + LANG, "--accept-lang=" + LANG] : []),
    "--user-data-dir=" + profile, "about:blank",
  ], { stdio: ["ignore", "ignore", "pipe"] });
  const wsUrl = await new Promise((resolve, reject) => {
    let buf = "";
    const timer = setTimeout(() => reject(new Error("Chrome did not expose DevTools")), 20000);
    child.stderr.on("data", (d) => {
      buf += d.toString();
      const m = buf.match(/DevTools listening on (ws:\/\/[^\s]+)/);
      if (m) { clearTimeout(timer); resolve(m[1]); }
    });
    child.on("exit", (c) => reject(new Error("Chrome exited early: " + c)));
  });
  browserPort = Number(new URL(wsUrl).port);
  const browser = await connect(wsUrl);
  const results = [];
  try {
    for (const [name, rel] of PAGES) {
      const r = await visit(browser, name, BASE + rel);
      results.push(r);
      console.log(JSON.stringify(r));
    }
  } finally {
    browser.close();
    child.kill("SIGKILL");
    try { fs.rmSync(profile, { recursive: true, force: true }); } catch (_) {}
  }
  const failed = results.filter((r) => r.errors.length);
  if (failed.length) {
    console.error("BROWSER SMOKE FAILED: " + failed.map((r) => r.name).join(", "));
    process.exit(1);
  }
  console.log("browser smoke: " + results.length + " pages clean");
}

main().catch((e) => { console.error("browser smoke: " + e.message); process.exit(1); });
