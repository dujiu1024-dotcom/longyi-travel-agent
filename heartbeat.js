/* Page-view proof for pages that keep their own top-level `lang`.
   Same payload as site.js: an opaque local id, coarse timezone and language.
   No globals, so it can be added next to a page's own inline script. */
(function () {
  function fp() {
    try {
      var v = localStorage.getItem("lfp");
      if (!/^[a-f0-9]{16,32}$/.test(v || "")) {
        var a = new Uint8Array(8);
        if (window.crypto && crypto.getRandomValues) crypto.getRandomValues(a);
        else for (var i = 0; i < a.length; i++) a[i] = Math.floor(Math.random() * 256);
        v = Array.from(a, function (b) { return b.toString(16).padStart(2, "0") }).join("");
        localStorage.setItem("lfp", v);
      }
      return v;
    } catch (_) { return "" }
  }
  function send() {
    try {
      if (navigator.webdriver || document.hidden) return;
      var id = fp(); if (!id) return;
      var body = JSON.stringify({
        fp: id,
        lang: navigator.language || document.documentElement.lang || "",
        tz: -new Date().getTimezoneOffset()
      });
      if (navigator.sendBeacon) {
        navigator.sendBeacon("/api/beacon", new Blob([body], { type: "application/json" }));
      } else {
        fetch("/api/beacon", { method: "POST", headers: { "Content-Type": "application/json" }, body: body, keepalive: true }).catch(function () {});
      }
    } catch (_) {}
  }
  function init() { send(); setInterval(send, 1800000); document.addEventListener("visibilitychange", function () { if (!document.hidden) send() }) }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init); else init();
})();
