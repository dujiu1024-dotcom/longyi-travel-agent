"""Read-only x402 endpoint checker used by the paid /api/paid/x402-check skill.

It probes an endpoint without paying, parses the 402 challenge, checks the
advertised payment terms, optionally scans recent Base USDC transfers to the
declared payTo, and reports suspicious features.  It never signs, never sends a
payment header and never broadcasts a transaction.
"""
import base64
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

import netguard

USDC_BASE = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
RPC_URLS = [
    "https://base-rpc.publicnode.com",
    "https://mainnet.base.org",
    "https://base.llamarpc.com",
]
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
ZERO_ADDR = "0x" + "0" * 40
EPHEMERAL = ("ngrok", "trycloudflare", "sslip.io", "zrok", "localhost", "127.0.0.1", "0.0.0.0")
MAX_BYTES = 131072
USER_AGENT = "longyi-x402-check/1.0"


class CheckError(Exception):
    """The checker could not run.  ``status`` is the HTTP status to charge-free fail with."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def validate_public_url(url):
    """Reuse the service-wide outbound guard; pin the resolved address for the request.

    Loopback, RFC 1918, link-local, CGNAT, metadata and reserved ranges are
    refused before a socket is opened, and the validated IP is pinned so DNS
    cannot be rebound between validation and connect.
    """
    if not netguard.is_public_url(url, pin_address=True):
        raise CheckError(400, "url must be a public http(s) endpoint on port 80 or 443")
    return str(url).strip()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class _HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(netguard.PinnedHTTPConnection, req)


class _HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(netguard.PinnedHTTPSConnection, req, context=self._context)


_OPENER = urllib.request.build_opener(
    urllib.request.ProxyHandler(), _NoRedirect(), _HTTPHandler(), _HTTPSHandler()
)


def _fetch(url, method="GET", timeout=8):
    current = validate_public_url(url)
    started = time.time()
    for _ in range(3):
        req = urllib.request.Request(current, method=method, headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        })
        try:
            resp = _OPENER.open(req, timeout=timeout)
        except urllib.error.HTTPError as e:
            resp = e
        except Exception as e:
            return {"ok": False, "error": "%s: %s" % (type(e).__name__, e),
                    "elapsed_ms": round((time.time() - started) * 1000)}
        status = resp.getcode()
        headers = {k.lower(): v for k, v in resp.headers.items()}
        if status in (301, 302, 303, 307, 308):
            location = headers.get("location")
            try:
                resp.read(1024)
            except Exception:
                pass
            target = netguard.redirect_target(current, location)
            if not target:
                return {"ok": False, "error": "redirect blocked or missing Location",
                        "elapsed_ms": round((time.time() - started) * 1000)}
            current = target
            continue
        raw = resp.read(MAX_BYTES)
        return {
            "ok": True,
            "status": status,
            "headers": headers,
            "content_type": headers.get("content-type", ""),
            "raw": raw,
            "final_url": current,
            "elapsed_ms": round((time.time() - started) * 1000),
        }
    return {"ok": False, "error": "too many redirects",
            "elapsed_ms": round((time.time() - started) * 1000)}


def parse_challenge(resp):
    header_present = "payment-required" in resp.get("headers", {}) \
        or "x-payment-required" in resp.get("headers", {})
    header_doc = None
    header_error = None
    if header_present:
        raw_header = resp["headers"].get("payment-required") \
            or resp["headers"].get("x-payment-required")
        try:
            header_doc = json.loads(base64.b64decode(raw_header))
        except Exception as e:
            header_error = "%s: %s" % (type(e).__name__, e)
    body_doc = None
    body_error = None
    raw = resp.get("raw") or b""
    if raw:
        try:
            body_doc = json.loads(raw)
        except Exception as e:
            body_error = "%s: %s" % (type(e).__name__, e)
    doc, source = None, None
    if isinstance(header_doc, dict) and header_doc.get("accepts"):
        doc, source = header_doc, "PAYMENT-REQUIRED header"
    elif isinstance(body_doc, dict) and body_doc.get("accepts"):
        doc, source = body_doc, "response body"
    return {
        "header_present": header_present,
        "header_decodable": header_doc is not None,
        "header_error": header_error,
        "body_decodable": body_doc is not None,
        "body_error": body_error,
        "doc": doc,
        "source": source,
    }


def walk_facilitator(obj):
    found = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k.lower() == "facilitator" and isinstance(v, str) and v.startswith("http"):
                found.append(v)
            found.extend(walk_facilitator(v))
    elif isinstance(obj, list):
        for v in obj:
            found.extend(walk_facilitator(v))
    return found


def probe_facilitator(url, timeout=6):
    if not url:
        return {"declared": None, "reachable": None, "detail": "not declared in the 402"}
    started = time.time()
    resp = _fetch(url.rstrip("/") + "/supported", "GET", timeout)
    elapsed = round((time.time() - started) * 1000)
    if not resp.get("ok"):
        return {"declared": url, "reachable": False, "error": resp.get("error"),
                "latency_ms": elapsed}
    return {"declared": url, "reachable": True, "status": resp.get("status"),
            "latency_ms": elapsed}


def _rpc(method, params, timeout=4):
    last = None
    for url in RPC_URLS:
        req = urllib.request.Request(
            url, data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method,
                                  "params": params}).encode(),
            headers={"Content-Type": "application/json", "User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                out = json.loads(r.read())
            if "error" in out:
                raise RuntimeError(out["error"])
            return out["result"]
        except Exception as e:
            last = e
    raise last


def recent_transfers(payto, blocks=100000, chunk=5000, budget=6.0):
    """Bounded backwards scan for Base USDC transfers to ``payto``."""
    deadline = time.time() + budget
    try:
        latest = int(_rpc("eth_blockNumber", []), 16)
        logs = []
        cursor = latest
        scanned = 0
        first_block = latest
        while cursor >= 0 and scanned < blocks:
            if time.time() > deadline:
                return {"checked": False, "error": "scan budget exceeded", "window_blocks": scanned}
            start = max(0, cursor - chunk + 1)
            part = None
            for _ in range(2):
                try:
                    part = _rpc("eth_getLogs", [{
                        "fromBlock": hex(start), "toBlock": hex(cursor),
                        "address": USDC_BASE,
                        "topics": [TRANSFER_TOPIC, None, "0x" + "0" * 24 + payto[2:].lower()],
                    }])
                    break
                except Exception:
                    part = None
                    time.sleep(0.3)
            if part is None:
                return {"checked": False, "error": "rpc getLogs failed", "window_blocks": scanned}
            logs.extend(part)
            scanned += cursor - start + 1
            first_block = start
            if part:
                break
            cursor = start - 1
        transfers = []
        for lg in logs:
            try:
                val = int(lg["data"], 16) / 1e6
            except Exception:
                continue
            transfers.append({"tx": lg["transactionHash"], "block": int(lg["blockNumber"], 16),
                              "from": "0x" + lg["topics"][1][-40:], "amount_usdc": val})
        transfers.sort(key=lambda t: t["block"], reverse=True)
        return {
            "checked": True,
            "window_blocks": scanned,
            "from_block": first_block,
            "to_block": latest,
            "count": len(transfers),
            "total_usdc": round(sum(t["amount_usdc"] for t in transfers), 6),
            "latest": transfers[0] if transfers else None,
        }
    except Exception as e:
        return {"checked": False, "error": str(e), "window_blocks": 0}


def check_endpoint(url, method="GET", settlements=False, timeout=8, blocks=100000):
    """Run the read-only check.  Raises CheckError for invalid input only."""
    method = str(method or "GET").upper()
    if method not in ("GET", "HEAD"):
        raise CheckError(400, "read-only checker supports GET or HEAD only")
    resp = _fetch(url, method, timeout)
    return analyze_response(url, method, resp, settlements=settlements, blocks=blocks)


def analyze_response(url, method, resp, settlements=False, blocks=100000):
    """Score one already-fetched response (kept pure for unit tests)."""
    out = {"url": url, "method": method, "checked_at": _now(),
           "probe": {"status": resp.get("status"), "elapsed_ms": resp.get("elapsed_ms"),
                     "content_type": resp.get("content_type"), "error": resp.get("error")},
           "checks": [], "suspicious": [], "score": 0, "compliant": False,
           "challenge": {"source": None, "x402_version": None, "resource": {},
                         "accepts_count": 0, "base_accept": None, "bazaar": False}}
    if not resp.get("ok"):
        out["suspicious"].append({"code": "probe_failed", "severity": "high",
                                  "message": resp.get("error")})
        return out

    challenge = parse_challenge(resp)
    doc = challenge["doc"] or {}
    accepts = doc.get("accepts") if isinstance(doc.get("accepts"), list) else []
    base_accept = next((a for a in accepts
                        if str(a.get("network", "")).lower() in ("base", "eip155:8453")
                        and str(a.get("asset", "")).lower() == USDC_BASE), None)
    if base_accept is None and accepts:
        base_accept = accepts[0]
    amount_raw = str((base_accept or {}).get("amount")
                     or (base_accept or {}).get("maxAmountRequired") or "")
    payto = str((base_accept or {}).get("payTo") or "")
    price = int(amount_raw) / 1e6 if re.fullmatch(r"\d+", amount_raw) else None
    host = urllib.parse.urlparse(url).hostname or ""

    def add(code, ok, detail, severity="medium"):
        out["checks"].append({"code": code, "ok": bool(ok), "detail": detail})
        if not ok:
            out["suspicious"].append({"code": code, "severity": severity, "message": detail})

    add("http_402", resp.get("status") == 402,
        "HTTP %s (expected 402)" % resp.get("status"), "high")
    add("payment_required_header", challenge["header_present"],
        "PAYMENT-REQUIRED header present" if challenge["header_present"]
        else "PAYMENT-REQUIRED header missing")
    add("payment_required_header_decodable", challenge["header_decodable"],
        "header decodes to JSON" if challenge["header_decodable"] else str(challenge["header_error"]))
    add("challenge_parseable", doc.get("accepts") is not None,
        "challenge parsed from %s" % challenge["source"] if challenge["source"]
        else "no parseable accepts[]")
    add("x402_v2", doc.get("x402Version") == 2,
        "x402Version=%r" % doc.get("x402Version"), "high")
    resource = doc.get("resource") if isinstance(doc.get("resource"), dict) else {}
    add("resource_object", bool(resource.get("url")), "resource.url=%r" % resource.get("url"))
    add("accepts_present", bool(accepts), "%d accept option(s)" % len(accepts), "high")
    add("base_accept", base_accept is not None,
        "Base USDC option found" if base_accept else "no Base USDC option", "high")
    add("payto_valid", bool(re.fullmatch(r"0x[0-9a-fA-F]{40}", payto)) and payto.lower() != ZERO_ADDR,
        "payTo=%s" % payto, "high")
    add("amount_atomic", bool(re.fullmatch(r"\d+", amount_raw)),
        "amount=%r (atomic units)" % amount_raw, "high")
    add("amount_positive", bool(price and price > 0), "price=$%s" % price, "high")
    add("asset_usdc_base", str((base_accept or {}).get("asset", "")).lower() == USDC_BASE,
        "asset=%s" % (base_accept or {}).get("asset"), "high")
    add("network_caip2", str((base_accept or {}).get("network", "")) == "eip155:8453",
        "network=%s" % (base_accept or {}).get("network"))
    extra = (base_accept or {}).get("extra") or {}
    add("extra_name", str(extra.get("name", "")).lower() in ("usd coin", "usdc"),
        "extra.name=%r" % extra.get("name"))
    add("extra_version", str(extra.get("version", "")) == "2", "extra.version=%r" % extra.get("version"))
    add("max_timeout", bool((base_accept or {}).get("maxTimeoutSeconds")),
        "maxTimeoutSeconds=%r" % (base_accept or {}).get("maxTimeoutSeconds"))
    bazaar = (doc.get("extensions") or {}).get("bazaar") or {}
    add("bazaar_extension", bool((bazaar.get("schema") or {}).get("properties")),
        "bazaar schema present" if bazaar else "no extensions.bazaar")
    add("output_schema", bool((base_accept or {}).get("outputSchema"))
        or bool((bazaar.get("schema") or {}).get("properties")),
        "output schema present" if ((base_accept or {}).get("outputSchema")
        or (bazaar.get("schema") or {}).get("properties")) else "no output schema")
    if price is not None:
        add("price_sane", 0.000001 <= price <= 100,
            "price=$%s (sane range $0.000001-$100)" % price, "medium")
    paytos = {str(a.get("payTo", "")).lower() for a in accepts if a.get("payTo")}
    add("single_payto", len(paytos) <= 1, "distinct payTo values=%d" % len(paytos), "high")
    if len(accepts) > 1:
        out["checks"].append({"code": "multi_chain_accepts", "ok": True,
                              "detail": "%d payment options advertised" % len(accepts)})
    add("no_ephemeral_host", not any(x in host for x in EPHEMERAL), "host=%s" % host, "high")
    rurl = str(resource.get("url") or "")
    if rurl:
        rhost = urllib.parse.urlparse(rurl).hostname or ""
        add("resource_host_match", rhost == host, "resource host=%s" % rhost)

    facilitator = probe_facilitator((walk_facilitator(doc) or [None])[0])
    out["facilitator"] = facilitator
    if facilitator["declared"] is None:
        out["suspicious"].append({"code": "facilitator_undeclared", "severity": "medium",
                                  "message": "402 does not declare a facilitator URL"})
    elif facilitator.get("reachable") is False:
        out["suspicious"].append({"code": "facilitator_unreachable", "severity": "high",
                                  "message": "%s is unreachable" % facilitator["declared"]})
        out["checks"].append({"code": "facilitator_reachable", "ok": False,
                              "detail": str(facilitator.get("error"))})
    elif facilitator.get("declared"):
        out["checks"].append({"code": "facilitator_reachable", "ok": True,
                              "detail": "HTTP %s in %sms" % (facilitator.get("status"),
                                                             facilitator.get("latency_ms"))})

    if settlements:
        if re.fullmatch(r"0x[0-9a-fA-F]{40}", payto) and payto.lower() != ZERO_ADDR:
            out["settlements"] = recent_transfers(payto, blocks)
        else:
            out["settlements"] = {"checked": False, "error": "no valid payTo"}
        st = out["settlements"]
        if st.get("checked"):
            if st["count"] == 0:
                out["suspicious"].append({"code": "no_recent_settlements", "severity": "low",
                                          "message": "no incoming Base USDC in the last %d blocks"
                                          % blocks})
            out["checks"].append({"code": "settlement_history", "ok": st["count"] > 0,
                                  "detail": "%d transfer(s), total $%s in last %d blocks"
                                  % (st["count"], st["total_usdc"], blocks)})
        else:
            out["checks"].append({"code": "settlement_history", "ok": False,
                                  "detail": "unchecked: %s" % st.get("error")})
    else:
        out["settlements"] = {"checked": False, "reason": "disabled"}

    out["challenge"] = {
        "source": challenge["source"],
        "x402_version": doc.get("x402Version"),
        "resource": resource,
        "accepts_count": len(accepts),
        "base_accept": base_accept,
        "bazaar": bool(bazaar),
    }
    out["price_usdc"] = price
    out["asset"] = (base_accept or {}).get("asset")
    out["network"] = (base_accept or {}).get("network")
    out["pay_to"] = payto or None

    weights = {"high": 35, "medium": 8, "low": 3}
    out["score"] = max(0, 100 - sum(weights.get(x["severity"], 5) for x in out["suspicious"]))
    out["compliant"] = not any(x["severity"] == "high" for x in out["suspicious"])
    return out
