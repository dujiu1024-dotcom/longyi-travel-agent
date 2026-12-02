#!/usr/bin/env python3
"""Send one plain-text alert to the Feishu alert group.

Reads the app credentials from the environment:
  FEISHU_APP_ID
  FEISHU_APP_SECRET
  FEISHU_ALERT_CHAT_ID

Usage:
  feishu_alert.py "message text"
  printf 'message text' | feishu_alert.py

Prints a JSON result with the message_id on success and returns non-zero on
failure so callers (self-check / self-heal jobs) can react.
"""
import json
import os
import sys
import urllib.request

BASE = "https://open.feishu.cn/open-apis"


def post(url, payload, token=None, timeout=10):
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    if token:
        req.add_header("Authorization", "Bearer " + token)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def main():
    app_id = (os.environ.get("FEISHU_APP_ID") or "").strip()
    app_secret = (os.environ.get("FEISHU_APP_SECRET") or "").strip()
    chat_id = (os.environ.get("FEISHU_ALERT_CHAT_ID") or "").strip()
    if not (app_id and app_secret and chat_id):
        print("missing FEISHU_APP_ID / FEISHU_APP_SECRET / FEISHU_ALERT_CHAT_ID", file=sys.stderr)
        return 2

    text = " ".join(sys.argv[1:]).strip()
    if not text and not sys.stdin.isatty():
        text = sys.stdin.read().strip()
    if not text:
        print("empty alert text", file=sys.stderr)
        return 2

    try:
        token_res = post(
            BASE + "/auth/v3/tenant_access_token/internal",
            {"app_id": app_id, "app_secret": app_secret},
        )
        if token_res.get("code") != 0:
            print("tenant_access_token failed: %s %s" % (token_res.get("code"), token_res.get("msg")), file=sys.stderr)
            return 1
        token = token_res["tenant_access_token"]

        send_res = post(
            BASE + "/im/v1/messages?receive_id_type=chat_id",
            {
                "receive_id": chat_id,
                "msg_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False),
            },
            token,
        )
    except Exception as exc:  # network / HTTP errors
        print("request failed: %s" % exc, file=sys.stderr)
        return 1

    ok = send_res.get("code") == 0
    data = send_res.get("data") or {}
    print(json.dumps({
        "ok": ok,
        "message_id": data.get("message_id"),
        "chat_id": data.get("chat_id"),
        "code": send_res.get("code"),
        "msg": send_res.get("msg"),
    }, ensure_ascii=False))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
