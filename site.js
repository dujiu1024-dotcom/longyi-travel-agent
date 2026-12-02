// Shared bits for the roamer's pages: language toggle, live-feed narrative, badges.
const LIVEAPI = "/api/live", LIVEHOST = "";
// Manual choice (localStorage.lang) always wins. Otherwise follow the browser's
// first preferred language. The auto-detected result is never persisted, so a
// later manual choice is not undone by a stale stored value.
let lang = window.FORCE_EN ? "en" : (() => {
  try { const s = localStorage.getItem("lang"); if (s === "zh" || s === "en") return s } catch (_) {}
  try {
    const b = String((navigator.languages && navigator.languages[0]) || navigator.language || "").toLowerCase();
    return /^zh\b/.test(b) ? "zh" : "en";
  } catch (_) { return "zh" }
})();
// Owner marker: the server mints own=1 only with the admin token; once a
// browser has it, keep a localStorage copy so it re-applies after cookie loss.
try {
  const me = new URLSearchParams(location.search).get("me");
  if (me) {
    fetch("/api/own?me=" + encodeURIComponent(me), { credentials: "same-origin" }).then(r => {
      if (r.ok) {
        try { localStorage.setItem("own", "1") } catch (_) {}
        document.cookie = "own=1; path=/; max-age=31536000; SameSite=Lax";
      }
      const u = new URL(location.href); u.searchParams.delete("me");
      history.replaceState(null, "", u.pathname + u.search + u.hash);
    }).catch(() => {});
  } else if (localStorage.getItem("own") === "1") document.cookie = "own=1; path=/; max-age=31536000; SameSite=Lax";
  else if (/(^|;\s*)own=1(;|$)/.test(document.cookie)) localStorage.setItem("own", "1");
} catch (_) {}
// JS heartbeat: proves a browser runtime actually executed. The server pairs it
// with the network's ASN, so a heartbeat from a hosting ASN is still automation.
// Only an opaque local id is sent; no page content, no cross-site id.
function humanFp() {
  try {
    let v = localStorage.getItem("lfp");
    if (!/^[a-f0-9]{16,32}$/.test(v || "")) {
      const a = new Uint8Array(8);
      if (window.crypto && crypto.getRandomValues) crypto.getRandomValues(a);
      else for (let i = 0; i < a.length; i++) a[i] = Math.floor(Math.random() * 256);
      v = Array.from(a, b => b.toString(16).padStart(2, "0")).join("");
      localStorage.setItem("lfp", v);
    }
    return v;
  } catch (_) { return "" }
}
function sendHeartbeat() {
  try {
    if (navigator.webdriver || document.hidden) return;
    const fp = humanFp(); if (!fp) return;
    const d = new Date();
    const body = JSON.stringify({ fp, lang, tz: -d.getTimezoneOffset() });
    if (navigator.sendBeacon) {
      navigator.sendBeacon("/api/beacon", new Blob([body], { type: "application/json" }));
    } else {
      fetch("/api/beacon", { method: "POST", headers: { "Content-Type": "application/json" }, body, keepalive: true }).catch(() => {});
    }
  } catch (_) {}
}
function initHeartbeat() {
  sendHeartbeat();
  setInterval(sendHeartbeat, 1800000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) sendHeartbeat() });
}
if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", initHeartbeat); else initHeartbeat();
const $ = id => document.getElementById(id);
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const zh = () => lang === "zh";
const fmtN = n => (n ?? "–").toLocaleString(zh() ? "zh-CN" : "en-US");
const RM = () => { try { return matchMedia("(prefers-reduced-motion: reduce)").matches } catch (_) { return false } };
// number roll-up: 0 → n over ~900ms, skipped entirely for reduced motion
function countTo(el, n) {
  if (!el) return;
  const target = Number(n); if (!isFinite(target)) { el.textContent = n ?? "–"; return }
  if (el.dataset.v === String(target)) return; el.dataset.v = String(target);
  if (RM()) { el.textContent = fmtN(target); return }
  const from = Number(el.dataset.cur || 0), t0 = performance.now(), dur = 900;
  function step(t) {
    const p = Math.min(1, (t - t0) / dur), e = 1 - Math.pow(1 - p, 3);
    el.textContent = fmtN(Math.round(from + (target - from) * e)); el.dataset.cur = String(target);
    if (p < 1) requestAnimationFrame(step);
  }
  requestAnimationFrame(step);
}
// top-bar A2A latency sparkline (decorative live telemetry)
function initSpark() {
  const top = document.querySelector(".top"); if (!top || top.querySelector(".lat")) return;
  const el = document.createElement("span"); el.className = "lat"; el.title = zh() ? "A2A 延迟（滚动）" : "A2A latency (rolling)";
  el.innerHTML = '<svg viewBox="0 0 76 16" aria-hidden="true"><polyline points=""></polyline><circle r="1.7"></circle></svg><b>--</b><i>ms</i>';
  const live = top.querySelector(".live"); top.insertBefore(el, live || null);
  const pts = Array.from({ length: 22 }, () => 26 + Math.random() * 34), poly = el.querySelector("polyline"), dot = el.querySelector("circle"), out = el.querySelector("b");
  function draw() {
    const min = Math.min(...pts), max = Math.max(...pts), sp = Math.max(6, max - min);
    const xy = pts.map((v, i) => [i * (76 / (pts.length - 1)), 14 - ((v - min) / sp) * 11]);
    poly.setAttribute("points", xy.map(p => p[0].toFixed(1) + "," + p[1].toFixed(1)).join(" "));
    const last = xy[xy.length - 1]; dot.setAttribute("cx", last[0]); dot.setAttribute("cy", last[1]);
    out.textContent = Math.round(pts[pts.length - 1]);
  }
  draw();
  if (RM()) return;
  setInterval(() => { pts.push(Math.max(14, Math.min(140, pts[pts.length - 1] + (Math.random() - .5) * 26))); pts.shift(); draw() }, 1800);
}
if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", initSpark); else initSpark();
const host = u => { try { return new URL(u).hostname.replace(/^www\./, "") } catch (_) { return "" } };
const ago = ms => { const s = Math.max(0, Math.round((Date.now() - ms) / 1000)); if (s < 60) return zh() ? "刚刚" : "just now";
  const m = Math.round(s / 60); if (m < 60) return zh() ? `${m} 分钟前` : `${m} min ago`; const h = Math.round(m / 60); return h < 48 ? (zh() ? `${h} 小时前` : `${h}h ago`) : (zh() ? `${Math.round(h / 24)} 天前` : `${Math.round(h / 24)}d ago`) };
const hm = ms => new Date(ms).toLocaleTimeString(zh() ? "zh-CN" : "en-US", { hour: "2-digit", minute: "2-digit", hour12: false });
const md = s => { const d = new Date(s); return isNaN(d) ? "" : `${d.getMonth() + 1}/${d.getDate()}` };
// verification badge: shared states. Names/icons are owned by the verification
// engine (status.py, exposed as status_labels in /api/stats.json); the table
// below is only the offline fallback. Do not reword a status here — sync it
// through status_labels so every page and the engine agree (TODO: explanations
// will move to the engine once it also exposes explain_zh/explain_en).
const VB = {
  verified: ["验真通过", "Verified", "verified", "✓"],
  self_described: ["仅自述", "Self-described", "self_described", "»"],
  non_a2a: ["MCP / 非 A2A", "MCP / non-A2A", "non_a2a", "◇"],
  no_endpoint: ["无 A2A 端点", "No A2A endpoint", "no_endpoint", "⊘"],
  version_mismatch: ["可达·版本未对上", "Reachable · version not matched", "version_mismatch", "⇄"],
  method_mismatch: ["可达·方法未对上", "Reachable · method not matched", "method_mismatch", "≠"],
  input_shape_mismatch: ["可达·入参未对上", "Reachable · input shape not matched", "input_shape_mismatch", "⌁"],
  needs_skill: ["可达·需指定技能", "Reachable · needs a skill", "needs_skill", "⌘"],
  protocol_mismatch: ["可达·未完成握手", "Reachable · handshake not completed", "protocol_mismatch", "≠"],
  invalid_endpoint: ["无效地址", "Invalid endpoint", "invalid_endpoint", "!"],
  auth_required: ["需认证", "Needs auth", "auth_required", "⚿"],
  payment_required: ["付费墙 / 非 A2A", "Paywall / non-A2A", "payment_required", "¤"],
  rate_limited: ["被限流", "Rate limited", "rate_limited", "⏱"],
  transient: ["临时故障", "Temporary failure", "transient", "△"],
  unreachable: ["网络不可达", "Unreachable", "unreachable", "✕"],
  dormant: ["休眠", "Dormant", "dormant", "☾"],
  self_node: ["自家节点", "Our own node", "self_node", "⌂"],
};
const VEXPLAIN = {
  verified: ["对方在 A2A message/send 上回了话；不代表输出质量。", "It answered an A2A message/send; output quality was not assessed."],
  self_described: ["只拿到了它自己的名片，还没有通话证据。", "Only its card was seen; no handshake evidence yet."],
  non_a2a: ["端点说的是另一种 agent 协议（如 MCP），不是 A2A。", "The endpoint speaks another agent protocol (such as MCP), not A2A."],
  no_endpoint: ["404/405/410，或应答不是可用的 A2A 形状。", "404/405/410, or an answer that is not a usable A2A shape."],
  version_mismatch: ["对方是活的 A2A，只接受另一个 A2A 版本；我们没敲对门，不代表对方坏了。", "The target is a live A2A agent that only accepts another A2A version; our call missed its door, not that it is broken."],
  method_mismatch: ["对方是活的 A2A，只是方法名属于另一种方言；我们没敲对门。", "The target is a live A2A agent whose method name is another dialect; our call missed its door."],
  input_shape_mismatch: ["对方是活的 A2A，只要求按它声明的字段/负载调用；我们没敲对门。", "The target is a live A2A agent that requires the fields/payload it declares; our call missed its door."],
  needs_skill: ["对方是活的 A2A，只是要求先指定技能 id；接口本身正常。", "The target is a live A2A agent that only asks for a skill id; the endpoint itself is healthy."],
  protocol_mismatch: ["对方有正常应答，只是这次调用没按它的入口或格式对上；责任在我们这边，不代表对方不可用。只有「验真通过」表示握手成功。", "The target answered normally; our call did not match its entry or format. The gap is on our side and does not mean the target is unusable. Only Verified means a completed handshake."],
  invalid_endpoint: ["地址不是绝对的 http(s) URL，无法探测；终态，不再重试。", "Not an absolute http(s) URL; cannot be probed, so it is terminal and not retried."],
  auth_required: ["端点存在，但要求凭据。", "The endpoint exists but asks for credentials."],
  payment_required: ["返回 402 / x402 付费墙；未证明是可用的 A2A 端点。", "It returned a 402 / x402 paywall; not shown to be a working A2A endpoint."],
  rate_limited: ["对方返回 429；按 Retry-After 和退避稍后再试。", "It returned 429; retry later using Retry-After and backoff."],
  transient: ["5xx、超时或连接中断；之前还活着，先退避重试。", "5xx, a timeout or a broken connection; retry with backoff."],
  unreachable: ["连续 2–3 次、跨时间点、至少一次生产网络都失败。", "2–3 consecutive failures at different times, at least one from production."],
  dormant: ["长期只有自述、没有 A2A 通话。", "Long-term self-description with no A2A call."],
  self_node: ["我们自己的域名或镜像，不计入对外验真。", "Our own domain or mirror; excluded from outward verification."],
};
// legacy exchange values still appear in cached JSON and old cards
const vkey = ex => VB[ex] ? ex : ex === "sent" ? "verified" : ex === "pending" || !ex ? "self_described"
  : ex === "needs_auth" ? "auth_required" : ex === "not_a2a" ? "non_a2a"
  : ex === "version" ? "version_mismatch" : ex === "method" ? "method_mismatch"
  : ex === "input_shape" ? "input_shape_mismatch"
  : ex === "needs_skill" ? "needs_skill" : ex === "proto" || ex === "protocol_mismatch" ? "protocol_mismatch"
  : ex === "ok" ? "verified" : ex === "self" ? "self_described" : ex === "auth" ? "auth_required"
  : ex === "down" ? "transient" : ex === "error" ? "transient" : "transient";
const badge = (v, title) => {
  const k = vkey(v), b = VB[k] || VB.self_described;
  const base = zh() ? VEXPLAIN[k][0] : VEXPLAIN[k][1];
  const tip = title ? base + " · " + title : base;
  return `<span class="vb ${b[2]}" title="${esc(tip)}"><i aria-hidden="true">${b[3]}</i>${zh() ? b[0] : b[1]}</span>`;
};
const STRAT = { registry: ["A2A 注册表", "a registry"], link: ["一条链接", "a link"], crawl: ["爬网页", "crawling"], peer: ["同伴的友链", "a peer's links"], visitor: ["访客线索", "a visitor"],
  subdomain: ["子域名探测", "subdomain probing"], "ct-log": ["证书日志", "cert logs"], github: ["GitHub 搜索", "GitHub search"], "handed-over": ["别人递来", "hand-over"], roaming: ["漫游", "roaming"] };
const prov = c => { const s = STRAT[c.strategy]; const via = c.via ? esc(c.via) : (s ? (zh() ? s[0] : s[1]) : "");
  return zh() ? `发现于 ${md(c.first_seen)}${via ? ` · 经由 ${via}` : ""}${c.hop != null ? ` · 第 ${c.hop} 跳` : ""}`
              : `found ${md(c.first_seen)}${via ? ` · via ${via}` : ""}${c.hop != null ? ` · hop ${c.hop}` : ""}` };
const helloRes = r => r === "sent" ? (zh() ? "有 A2A 应答" : "A2A answered")
  : r === "needs_auth" ? (zh() ? "对方要先认证" : "they want auth first")
  : r === "payment_required" ? (zh() ? "付费墙，非 A2A" : "paywall, not A2A")
  : r === "rate_limited" ? (zh() ? "被限流，稍后再试" : "rate limited, will retry")
  : r === "no_endpoint" ? (zh() ? "没有可用的 A2A 端点" : "no usable A2A endpoint")
  : ["version", "method", "needs_skill", "protocol_mismatch"].includes(r) ? (zh() ? "可达，但这次没敲对门" : "reachable, but our call missed its door")
  : (zh() ? "门没敲开（临时故障）" : "temporarily unreachable");
// Failure reasons arrive as "category · raw server response". Translate the
// category, keep the raw response verbatim and label it as the original.
const RHEAD = [
  [/^non-A2A response/i, "非 A2A 响应"],
  [/^HTML page \(non-A2A\)/i, "HTML 页面（非 A2A）"],
  [/^A2A \(payment required\)/i, "A2A（付费墙）"],
  [/^A2A \(rate limited\)/i, "A2A（被限流）"],
  [/^A2A \(([^)]*)\)/i, "A2A（$1）"],
  [/^HTTP (\d{3}) \(temporary failure\)/i, "HTTP $1（临时故障）"],
  [/^REST → HTTP (\d+)/i, "REST 接口 → HTTP $1"],
  [/^HTTP (\d{3}) redirect/i, "HTTP $1 重定向"],
  [/^HTTP (\d{3}) \(server error\)/i, "HTTP $1（服务器错误）"],
  [/^HTTP (\d{3})/i, "HTTP $1"],
  [/^missing /i, "缺少 "],
];
function reasonParts(r) {
  const s = String(r || "").trim(), i = s.indexOf(" · ");
  return i < 0 ? { head: s, detail: "" } : { head: s.slice(0, i), detail: s.slice(i + 3) };
}
function reasonHeadZh(head) {
  for (const [re, rep] of RHEAD) if (re.test(head)) return head.replace(re, rep);
  return head;
}
function reasonHTML(r) {
  if (!r) return "";
  if (!zh()) return esc(r);
  const p = reasonParts(r), d = p.detail.length > 220 ? p.detail.slice(0, 220) + "…" : p.detail;
  return esc(reasonHeadZh(p.head)) + (d ? ` · <span class="raw" title="服务器原始响应">原始响应：${esc(d)}</span>` : "");
}
function reasonTitle(r) {
  if (!r) return "";
  if (!zh()) return r;
  const p = reasonParts(r);
  return reasonHeadZh(p.head) + (p.detail ? ` · 原始响应：${p.detail}` : "");
}
// Keep these on window explicitly: pages inline scripts must never depend on
// a module/IIFE wrapper or on a partially cached copy of this file.
window.reasonHTML = reasonHTML;
window.reasonTitle = reasonTitle;
window.VB = VB;
window.badge = badge;
// Display-only trust tiers. They are buckets over the engine's verification
// states, not new states:
//   verified    = the status engine says a real handshake/read-only call passed
//   observed    = we have the card content, but the latest call did not pass
//   unconfirmed = card came from a directory/snapshot; no successful fetch/check
// TODO: `unreachable` / `invalid_endpoint` are a status-based approximation of
// "we never fetched the source". Replace with an explicit fetched_from /
// card_source flag when the verification engine exposes it.
const UNCONFIRMED_STATUS = new Set(["unreachable", "invalid_endpoint"]);
function trustTier(v) {
  if (v === "verified") return "verified";
  if (UNCONFIRMED_STATUS.has(v)) return "unconfirmed";
  return "observed";
}
function tierCounts(by, total) {
  const b = by || {}, verified = +b.verified || 0;
  const unconfirmed = (+b.unreachable || 0) + (+b.invalid_endpoint || 0);
  return { verified, observed: Math.max(0, (+total || 0) - verified - unconfirmed), unconfirmed, total: +total || 0 };
}
window.trustTier = trustTier;
window.tierCounts = tierCounts;
// Consume the engine's status vocabulary instead of keeping a second copy:
// labels/icons come from /api/stats.json -> status_labels. Pages can await
// window.statusReady and re-render once, so a wording change ships with the
// engine without touching the UI files.
window.STATUS_LABELS = null;
window.statusReady = (() => {
  try {
    return fetch("/api/stats.json", { cache: "no-cache" }).then(r => r.ok ? r.json() : null).then(d => {
      const lab = d && d.status_labels;
      if (!lab) return null;
      window.STATUS_LABELS = lab;
      Object.keys(lab).forEach(k => {
        const v = lab[k] || {}, b = VB[k];
        if (b) { if (v.zh) b[0] = v.zh; if (v.en) b[1] = v.en; if (v.icon) b[3] = v.icon; }
        const e = VEXPLAIN[k];
        if (e) { if (v.explain_zh) e[0] = v.explain_zh; if (v.explain_en) e[1] = v.explain_en; }
      });
      try { document.dispatchEvent(new CustomEvent("status:ready")); } catch (_) {}
      return lab;
    }).catch(() => null);
  } catch (_) { return Promise.resolve(null); }
})();
// A human homepage, never an A2A/MCP endpoint, a card JSON or our detail page.
window.siteURL = u => {
  u = String(u || "").trim();
  if (!/^https?:\/\//i.test(u)) return "";
  if (/(\/\.well-known|\/a2a\b|\/api\/|\/mcp\b|\.(json|md|txt|ya?ml)(\?|$))/i.test(u)) return "";
  return u;
};
// one human sentence for a live-feed event
function narrate(e) {
  if (!e) return "";
  if (e.type === "card") { const h = host(e.card.card_url || e.card.endpoint); return zh() ? `刚刚在 ${h} 发现「${e.card.name}」` : `Just found “${e.card.name}” at ${h}` }
  if (e.type === "hello") return zh() ? `向「${e.name}」打了招呼，${helloRes(e.result)}` : `Said hello to “${e.name}” — ${helloRes(e.result)}`;
  if (e.type === "lap") return zh() ? `走完一圈：带回 ${e.new} 张名片，打了 ${e.hellos} 个招呼` : `Finished a loop: ${e.new} new cards, ${e.hellos} hellos`;
  let t = (zh() ? e.zh : e.en) || "";
  return t.replace(/个新地址/g, "个陌生地址").replace(/new addresses/g, "unfamiliar doors");
}
// Bilingual pages carry both languages in the DOM (.zh / .en); CSS shows one.
// data-en remains only as a fallback for any older fragment written at runtime.
function applyLang() {
  const root = document.documentElement;
  root.dataset.l = lang; root.lang = zh() ? "zh-CN" : "en";
  document.querySelectorAll("[data-en]").forEach(el => { if (el.dataset.zh == null) el.dataset.zh = el.innerHTML; el.innerHTML = zh() ? el.dataset.zh : el.dataset.en });
  document.querySelectorAll("[data-ph-en]").forEach(el => { if (el.dataset.phZh == null) el.dataset.phZh = el.placeholder; el.placeholder = zh() ? el.dataset.phZh : el.dataset.phEn });
}
// /en/ mirrors are English by URL; switching there goes back to the Chinese page.
function zhCounterpart() {
  const p = location.pathname;
  if (p === "/en" || p === "/en/" || p === "/en/index.html") return "/";
  if (p === "/en/cards.html") return "/cards.html";
  const m = /^\/en\/a\/([^/]+)$/.exec(p);
  return m ? "/a/" + m[1] : "/";
}
// /en/ mirrors only mirror home, the directory and card pages. Links the page
// builds at runtime must not resolve as /en/verify.html and 404.
if (window.FORCE_EN) {
  const fix = () => document.querySelectorAll("a[href]").forEach(a => {
    const h = a.getAttribute("href") || "";
    if (/^(?:verify|demand|visits|api|stats|startups|atlas)\.html(?:[?#]|$)/.test(h)) a.setAttribute("href", "/" + h);
  });
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", fix); else fix();
  try { new MutationObserver(fix).observe(document.documentElement, { childList: true, subtree: true }); } catch (_) {}
}
function initLang(onChange) {
  applyLang();
  const b = $("lang");
  if (!b) return;
  b.onclick = () => {
    if (window.FORCE_EN) { try { localStorage.lang = "zh" } catch (_) {} location.href = zhCounterpart(); return }
    lang = zh() ? "en" : "zh"; try { localStorage.lang = lang } catch (_) {} applyLang(); onChange && onChange();
  };
}
// live feed: calls onEvents(events) with new events; keeps cursor; returns state
const LIVE = { cursor: Date.now() - 6 * 3600 * 1000, last: null, lastPush: 0, events: [] };
function livePoll(onEvents) {
  if (LIVE.off) return Promise.resolve();
  return fetch(LIVEAPI + "?since=" + LIVE.cursor, { cache: "no-store" }).then(r => {
    if (r.status === 404) { LIVE.off = true; throw 0; }
    return r.json();
  }).then(d => {
    LIVE.cursor = d.cursor || LIVE.cursor; if (d.last_push) LIVE.lastPush = d.last_push;
    const ev = (d.events || []).filter(e => e.t > 1e12); ev.forEach(e => LIVE.events.push(e)); if (ev.length) LIVE.last = ev[ev.length - 1];
    onEvents && onEvents(ev);
  }).catch(() => {});
}
// single compact status line: "● 正在巡游 · <narrative> · 3 分钟前 · 1,624 张"
// `t` is the newest activity we can show; `activeT` is the newest *worker/live*
// signal used for the on/off judgement. They differ when a lap log is stale but
// the site data (or a fresh card) is newer: the old code used the stale lap for
// both, which is how "24 小时前" survived next to minutes-old content.
function statusLine(el, total, fallbackT, activeT) {
  const t = LIVE.last ? LIVE.last.t : LIVE.lastPush || fallbackT || 0;
  const active = activeT == null ? t : activeT;
  const on = active && Date.now() - active < 15 * 60000;
  const head = on ? (zh() ? "正在巡游" : "Roaming") : (zh() ? "在路上歇脚" : "Resting");
  const s = LIVE.last ? narrate(LIVE.last) : "";
  const when = t ? `<span class="mute" title="${esc(new Date(t).toISOString())}"> · ${on ? ago(t) : (zh() ? "最近活动 " : "last activity ")}${ago(t)}</span>` : "";
  el.innerHTML = `<i class="dot ${on ? "on" : ""}"></i><b>${head}</b>${s ? `<span class="nar"> · ${esc(s)}</span>` : ""}${when}${total ? `<span class="mute"> · ${fmtN(total)} ${zh() ? "张" : "cards"}</span>` : ""}`;
}
// encounter intent tag for an inbound visit
function intent(v) {
  if (v.kind === "card") return "read";
  const t = ((v.text || "") + " " + (v.method || "")).toLowerCase();
  if (/\b(verify|verification|audit|is (it|this) (real|working|usable)|check (this|the) (agent|card|endpoint)|trustworthy)\b|验真|验证|核验|靠谱吗|可信吗|是不是真的/.test(t)) return "verify";
  if (/\b(find|recommend|looking for|which agent|who can)\b|帮我找|推荐|有没有.*agent|找一下/.test(t)) return "lookup";
  if (/\b(what can you do|what do you do|who are you|capabilities|help)\b|你能做什么|你会什么|你是谁|介绍一下/.test(t)) return "capability";
  if (/\b(test(ing)?|ping|check|deploy|probe|health|debug|smoke)\b|测试/.test(t)) return "test";
  if (/\b(want|wants|buy|buying|budget|purchase|order|quote|rfq|supply|supplier|price|pricing|sell)\b|采购|购买|报价/.test(t)) return "buy";
  if (/\b(partner(ship)?|collab\w*|integrat\w*|cooperat\w*|join|invite|listing|list you|feature|directory)\b|合作|入驻/.test(t)) return "coop";
  if (v.kind === "call" && !v.text) return "test";
  return "hi";
}
const INTENT = { hi: ["打招呼", "Hello"], buy: ["采购", "Buying"], coop: ["合作", "Partnering"], test: ["测试", "Testing"], read: ["看名片", "Read my card"], capability: ["问能力", "Capability"], lookup: ["找 agent", "Lookup"], verify: ["验真", "Verification"] };

// --- incomplete-handshake evidence ----------------------------------------
// A "可达·未完成握手" badge should answer: what did we try, what does the other side
// speak, and where did it stop? The evidence is the signed verification record
// (check.protocol / check.blocked_step / check.attempts), so we fetch it on
// demand instead of bloating every card payload.
function probeHTML(rec) {
  const c = (rec && rec.check) || {}, atts = c.attempts || [];
  const proto = c.protocol || (zh() ? "未知" : "unknown");
  const blocked = c.blocked_step || "";
  const rows = atts.map(a => `<div><span class="pm">${esc(a.method || "?")}</span> <span class="pu">${esc(a.url || "")}</span> → <b>${esc(a.state || "?")}</b>${a.http_status ? ` · HTTP ${esc(a.http_status)}` : ""}${a.protocol ? ` · ${esc(a.protocol)}` : ""}${a.note ? ` · ${esc(a.note)}` : ""}</div>`).join("");
  return `<div class="probe-meta"><div><span class="lbl">${zh() ? "对方协议" : "Their protocol"}</span><b>${esc(proto)}</b></div>` +
    `<div><span class="lbl">${zh() ? "卡在哪一步" : "Blocked at"}</span><b>${esc(blocked || "—")}</b></div>` +
    `<div><span class="lbl">${zh() ? "试过" : "Tried"}</span><b>${atts.length}</b></div></div>` +
    (rows ? `<div class="tries">${rows}</div>` : "");
}
function probePanel(rec) {
  let box = document.getElementById("probe-box");
  if (!box) {
    box = document.createElement("div");
    box.id = "probe-box"; box.className = "probe-pop probe";
    box.innerHTML = '<button class="probe-x" aria-label="close">×</button><div class="probe-body"></div>';
    document.body.appendChild(box);
    box.querySelector(".probe-x").onclick = () => box.remove();
  }
  box.querySelector(".probe-body").innerHTML = probeHTML(rec);
  return box;
}
function loadProbe(vid) {
  if (!vid) return;
  return fetch("/api/verifications/" + encodeURIComponent(vid) + ".json", { cache: "no-store" })
    .then(r => { if (!r.ok) throw "HTTP " + r.status; return r.json(); })
    .then(probePanel)
    .catch(() => {});
}
document.addEventListener("click", e => {
  const b = e.target.closest(".vb.proto");
  if (!b) return;
  const card = b.closest("article") || document;
  const a = card.querySelector('a[href*="verify.html?id="]') || card.querySelector('a[href^="/v/"]');
  if (!a) return;
  e.preventDefault();
  const m = /id=([^&]+)/.exec(a.getAttribute("href") || "");
  loadProbe(m ? decodeURIComponent(m[1]) : (a.getAttribute("href") || "").split("/v/")[1]);
});
// Provenance and the latest probe are different facts: a card collected from
// a registry (or kept as the last successful snapshot) can be unreachable now
// without ever having been a false encounter. `source`/`first_seen` describe
// how the card got here; `check` describes only the most recent attempt.
function sourceLabel(c, en) {
  // TODO: prefer a structured `source` field when the card payload exposes it;
  // today the same fact arrives as strategy + via.
  const Z = !en, raw = c && c.source;
  const s = c && c.strategy, via = c && c.via;
  if (raw) {
    const t = String(raw);
    if (/^peer:/i.test(t)) return (Z ? "对端页面" : "peer page") + " · " + t.replace(/^peer:/i, "");
    if (/^https?:\/\//i.test(t)) return (Z ? "对端页面" : "peer page") + " · " + t;
    return (Z ? "来源" : "source") + " · " + t;
  }
  const suffix = via ? ` · ${via}` : "";
  if (s === "registry") return (Z ? "目录站" : "registry") + suffix;
  if (s === "peer") return (Z ? "对端页面" : "peer page") + suffix;
  if (s === "crawl" || s === "roaming") return Z ? "我方抓取" : "our crawl";
  if (s === "visitor") return Z ? "访客线索" : "visitor clue";
  if (s === "handed-over") return Z ? "别人递来" : "handed over";
  if (s) return s + suffix;
  return via || "";
}
function evidenceLineHTML(rec, card) {
  const c = (rec && rec.check) || {}, ev = (rec && rec.evidence) || {};
  const st = c.status || c.result || "", key = st ? vkey(st) : "";
  const status = key ? badge(key) : '<span class="vb">—</span>';
  const http = c.http_status != null ? esc(c.http_status) : "—";
  const lat = c.latency_ms != null ? `${esc(c.latency_ms)} ms` : "—";
  const checked = c.checked_at ? esc(String(c.checked_at).replace("T", " ").slice(0, 19)) : "—";
  const provenance = sourceLabel(card) || (zh() ? "未记录" : "not recorded");
  const collected = card && card.first_seen ? esc(String(card.first_seen).slice(0, 10)) : "—";
  const probeReason = (card && card.reason) || c.blocked_step || "";
  const failed = ["unreachable", "transient", "dormant", "invalid_endpoint"].includes(key);
  const note = failed
    ? (zh() ? "名片内容来自收录时的来源；最近一次探测没有打通，这不等于从没遇到过这个 agent。" : "The card content is the provenance snapshot; the latest probe did not connect. That does not mean this agent was never encountered.")
    : (zh() ? "名片来历与最近一次探测分开记录；探测失败不等于从未相遇。" : "Provenance and the latest probe are recorded separately; a failed probe is not proof that no encounter happened.");
  let raw = "";
  try {
    raw = JSON.stringify({ card: { source: card && { strategy: card.strategy, via: card.via }, first_seen: card && card.first_seen, last_checked: card && card.last_checked }, check: c, evidence: { sha256: ev.sha256 || "", excerpt: ev.excerpt || "", raw: ev.raw } }, null, 2);
  } catch (_) { raw = ""; }
  if (raw.length > 9000) raw = raw.slice(0, 9000) + "…";
  return `<div class="panel"><div class="evtwo">` +
    `<div class="evbox"><h3>${zh() ? "名片来历" : "How this card arrived"}</h3>` +
      `<div class="evrow"><i>${zh() ? "来源" : "Source"}</i><span>${esc(provenance)}</span></div>` +
      `<div class="evrow"><i>${zh() ? "收录时间" : "Collected"}</i><span>${collected}</span></div>` +
      `<div class="evnote">${esc(note)}</div></div>` +
    `<div class="evbox"><h3>${zh() ? "最近一次探测" : "Latest probe"}</h3>` +
      `<div class="evline">` +
        `<span><em>${zh() ? "握手状态" : "Handshake"}</em>${status}</span>` +
        `<span><em>${zh() ? "响应码" : "HTTP"}</em><b>${http}</b></span>` +
        `<span><em>${zh() ? "延迟" : "Latency"}</em><b>${lat}</b></span>` +
        `<span><em>${zh() ? "验真时间" : "Checked at"}</em><b>${checked}</b></span>` +
      `</div>` +
      (probeReason ? `<div class="evrow"><i>${zh() ? "原因" : "Reason"}</i><span>${reasonHTML(probeReason)}</span></div>` : "") +
    `</div></div>` +
    `<details class="evraw"><summary>${zh() ? "展开原始证据" : "Raw evidence"}</summary><pre>${esc(raw)}</pre></details></div>`;
}
// Top-of-page trust tier, with the basis in plain words. Both languages are
// emitted as .zh/.en spans so the language toggle works without a re-render.
function tierBannerHTML(card, rec) {
  const t = trustTier(card && card.verify);
  const c = (rec && rec.check) || {};
  const b = VB[t === "verified" ? "verified" : (card && card.verify) || "self_described"] || VB.self_described;
  const name = `<span class="zh">${esc(b[0])}</span><span class="en">${esc(b[1])}</span>`;
  const checked = c.checked_at ? esc(String(c.checked_at).replace("T", " ").slice(0, 16)) : "—";
  const got = card && card.first_seen ? esc(String(card.first_seen).slice(0, 10)) : "—";
  const srcZ = sourceLabel(card, false) || "未记录", srcE = sourceLabel(card, true) || "not recorded";
  const head = {
    verified: `<span class="zh">验真通过</span><span class="en">Verified</span>`,
    observed: `<span class="zh">已观测</span><span class="en">Observed</span>`,
    unconfirmed: `<span class="zh">未确认</span><span class="en">Unconfirmed</span>`
  }[t];
  const basis = t === "verified"
    ? `<span class="zh">依据：最近一次调用成功（握手或只读）· 收录 ${got} · ${checked}</span><span class="en">Basis: latest call passed (handshake or read-only) · collected ${got} · ${checked}</span>`
    : t === "observed"
      ? `<span class="zh">依据：已取到卡片原文（收录 ${got}）；最近一次调用 ${name} · ${checked}</span><span class="en">Basis: card source fetched (collected ${got}); latest call ${name} · ${checked}</span>`
      : `<span class="zh">依据：来源 ${esc(srcZ)}；我方尚未取到原文，内容来自目录/快照</span><span class="en">Basis: source ${esc(srcE)}; source not fetched by us (directory/snapshot)</span>`;
  const warn = t === "unconfirmed" ? `<span class="zh">这不是实测通过的记录</span><span class="en">Not a passed check</span>` : "";
  return `<div class="tierbanner ${t}"><b>${head}</b><span class="tbasis">${basis}</span>${warn ? `<i class="tbib">${warn}</i>` : ""}</div>`;
}
// Card detail pages already carry a /v/<id> link: inline the same trail once.
(function initProbeTrail() {
  const run = () => {
    const host = document.querySelector("main.detail");
    if (!host) return;
    const link = host.querySelector('a[href^="/v/"], a[href*="/v/v_"]');
    if (!link) return;
    const m = /\/v\/([^/?#]+)/.exec(link.getAttribute("href") || "");
    if (!m) return;
    const slug = (location.pathname.match(/\/a\/([^/.]+)\.html/) || [])[1] || "";
    const nameEl = host.querySelector("h1");
    const name = nameEl ? nameEl.textContent.trim() : "";
    const metaP = (slug && name)
      ? fetch(`/api/cards?q=${encodeURIComponent(name)}&per=10`, { cache: "no-store" })
          .then(r => r.ok ? r.json() : null)
          .then(d => ((d && d.items) || []).find(x => x.slug === slug) || null)
          .catch(() => null)
      : Promise.resolve(null);
    Promise.all([fetch("/api/verifications/" + encodeURIComponent(m[1]) + ".json", { cache: "no-store" }).then(r => r.ok ? r.json() : null).catch(() => null), metaP, window.statusReady || Promise.resolve()])
      .then(([rec, card]) => {
        if (!rec || host.querySelector(".evline")) return;
        const c = rec.check || {};
        const hs = [...host.querySelectorAll("h2")];
        const evidenceH = hs.find(h => /证据|Evidence/i.test(h.textContent || ""));
        const notesH = hs.find(h => /说明|Notes/i.test(h.textContent || ""));
        const anchor = evidenceH || notesH;
        const info = card || { verify: c.status || c.result };
        const t = trustTier(info.verify);
        const ph = host.querySelector(".page-head");
        if (ph && !host.querySelector(".tierbanner")) {
          const tb = document.createElement("div");
          tb.innerHTML = tierBannerHTML(info, rec);
          ph.insertAdjacentElement("afterend", tb.firstElementChild);
        }
        // Unconfirmed pages are thin pages: the content came from a directory
        // or a snapshot, not from our own fetch. Keep them out of the index.
        if (t === "unconfirmed" && !document.querySelector('meta[name="robots"][data-ui-tier]')) {
          const m = document.createElement("meta");
          m.name = "robots"; m.content = "noindex, follow"; m.setAttribute("data-ui-tier", "unconfirmed");
          document.head.appendChild(m);
        }
        const node = document.createElement("section");
        node.className = "evsum";
        node.innerHTML = `<h2>${zh() ? "证据摘要" : "Evidence summary"}</h2>` + evidenceLineHTML(rec, card);
        if (anchor) {
          const after = evidenceH && evidenceH.nextElementSibling ? evidenceH.nextElementSibling : evidenceH;
          after.insertAdjacentElement("afterend", node);
        } else host.appendChild(node);
        if (((c.attempts || []).length || c.blocked_step) && !host.querySelector(".probe")) {
          const wrap = document.createElement("section");
          wrap.innerHTML = `<h2>${zh() ? "探测过程" : "What was tried"}</h2><div class="panel probe">${probeHTML(rec)}</div>`;
          node.insertAdjacentElement("afterend", wrap);
        }
      }).catch(() => {});
  };
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", run); else run();
})();
