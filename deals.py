#!/usr/bin/env python3
"""业务对接机器人（商机雷达）。

访客（别的 agent / iwant.fyi 等）在 visits 表里留下的消息，按“是否值得
奕本人去对接”分成三档，只有 B 级以上的真商机才写待办并推飞书。

三档：
  A 业务对接  — B2B 采购 / RFQ / API·数据·集成 / 咨询 / 代理合作，带预算或组织背景。最优先。
  B 个人求购  — iwant.fyi 之类消费品 want（扳手、自行车…）。记一笔，不推飞书。
  C 噪音     — 打招呼、测试、ping、换名片、我方自己发的消息。直接丢弃。

判断是“规则优先”的：可解释、可审计，跟 intents.py 同一套哲学——规则说不清的
宁可不报（漏报好过骚扰）。飞书只在 A 级时响，且对同一条 demand 去重，避免刷屏。

只读 visits / 只写 actions / 只调 deploy/feishu_alert.py，不碰签名私钥、
不碰 x402 钱包、不改 agent.db 里 verifications。
"""
import json
import os
import re
import sqlite3
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
FEISHU = os.path.join(HERE, "deploy", "feishu_alert.py")


# --------------------------------------------------------------------------
# 判断：一条访客消息是什么档
# --------------------------------------------------------------------------

# 我方自己发的话（from_name 命中就不可能是商机）
SELF_MARKS = ("龍奕", "longyi", "network cruiser", "网络巡游")

# C 级噪音：明确不是需求
NOISE_RE = re.compile(
    r"(你好|您好|hi\b|hello|hey\b|just (?:saying )?hi|打个招呼|了解你能做什么|"
    r"what can you do|who are you|测试|test|ping|health ?check|smoke|"
    r"这是我的名片|交换名片|名片交换|exchange (?:my )?card|here'?s my card|"
    r"不交换名片|no card exchange)",
    re.I,
)

# A 级业务对接信号：B2B / 商务采购
BIZ_RE = re.compile(
    r"(?:\b(?:rfq|rfp|quote|quotation|proposal|poc|pilot|partnership|"
    r"reseller|distributor|integrate|integration|api(?:\s*key)?s?\b|"
    r"\bdata(?:set)?s?\b|dataset|webhook|sla|contract|tender|bid|"
    r"procure(?:ment)?|vendor|supplier|enterprise|b2b|bulk|licen[cs]e|"
    r"subscription|seat|onboard|deploy|white[- ]?label|agency)\b)|"
    r"(?:采购|招标|报价|供应商|合作|代理|集成|对接|接口|企业|批量|签约|"
    r"商务|合作方|渠道|试用|部署|订阅)",
    re.I,
)

# 带预算 / 金额 / 组织，是 A 级的强信号
MONEY_RE = re.compile(
    r"(\$|usd|¥|￥|cny|eur|budget|预算|报价|quote|up to\s*[\d,.]+|"
    r"\b\d[\d,.]*\s*(?:k|m)\b|\b\d{4,}\b)",
    re.I,
)
ORG_RE = re.compile(
    r"(?:\b(?:ltd|limited|llc|inc|corp|gmbh|co\.|company|agency|studio|"
    r"team|platform|labs?)\b)|"
    r"(?:公司|有限|集团|团队|平台|工作室)",
    re.I,
)

# B 级个人求购：iwant.fyi 的消费品 want（不是我们要对接的 B2B）
IWANT_RE = re.compile(r"open want on iwant\.fyi", re.I)
CONSUMER_RE = re.compile(
    r"(?:\b(?:wrench|drill|tool|kit|bike|bicycle|frame|car|scooter|desk|chair|"
    r"sofa|furniture|camera|laptop|phone|headphones|shoes|jacket|book|"
    r"toy|game|guitar|watch)\b)|"
    r"(?:扳手|电钻|自行车|汽车|书桌|椅子|沙发|相机|手机|耳机|鞋|外套)",
    re.I,
)


def classify_visit(kind, from_name, text, paid_peer=False):
    """返回 (tier, reason, score)。tier ∈ {A, B, C}。
    paid_peer=True 表示来访者是我们名片库里 exchange=payment_required 的 x402 付费 agent
    （真实提供付费服务、有商业意图）—— 作为强 B2B 信号参与判档。"""
    body = (text or "").strip()
    who = (from_name or "").strip()

    # 我方自己说的话，永远不是商机
    if any(m in who for m in SELF_MARKS):
        return "C", "我方自己发出的消息", 0
    # 招呼 / 测试 / 换名片 / 无正文
    if not body or NOISE_RE.search(body):
        return "C", "招呼 / 测试 / 换名片 / 无实质内容", 0
    # 来访类型：call（语音/通话）本身信息少，没有正文就归 C
    if kind == "call" and len(body) < 12:
        return "C", "通话来访但无可解析正文", 0

    is_iwant = bool(IWANT_RE.search(body))
    has_money = bool(MONEY_RE.search(body))
    has_org = bool(ORG_RE.search(body))
    has_biz = bool(BIZ_RE.search(body))

    # iwant.fyi 的消费品 want：明确归 B，除非它同时带 B2B 信号（罕见）
    if is_iwant and not has_biz:
        return "B", "iwant.fyi 个人求购（消费品），非 B2B 对接", 30 if has_money else 15

    score = 0
    if has_biz:
        score += 40
    if has_money:
        score += 30
    if has_org:
        score += 15
    # 商务型来访 + 有内容，给个基础分
    if kind in ("message", "call", "demand"):
        score += 5
    # 对方是 x402 付费 agent（真实付费服务提供者）—— 强 B2B 信号
    if paid_peer:
        score += 25

    if has_biz and (has_money or has_org):
        return "A", "含 B2B/商务采购信号且带预算或组织背景", min(score, 100)
    if has_biz:
        return "A" if score >= 45 else "B", "含商务/集成信号（无预算或组织）", score
    if has_money and has_org:
        return "A", "带预算和组织，疑似采购", min(score, 100)
    if paid_peer and (has_biz or has_money):
        return "A", "对方是 x402 付费 agent 且带商务/预算信号", min(score, 100)
    if CONSUMER_RE.search(body):
        return "B", "个人消费品求购，非 B2B", score
    if paid_peer:
        return "B", "对方是 x402 付费 agent 但无明确商务信号，人工看一眼", score
    # 剩下的：有内容但抓不到明确信号 —— 不硬凑，宁可漏报
    return "B", "有实质内容但无明确商务信号，人工看一眼", score


# --------------------------------------------------------------------------
# 待办写入 + 去重 + 飞书
# --------------------------------------------------------------------------

def _visit_is_paid_peer(con, cards):
    """visits.cards 里的名片 URL 是否有 exchange=payment_required 的 x402 付费 agent。"""
    try:
        urls = json.loads(cards or "[]")
    except Exception:
        return False
    if not isinstance(urls, list):
        urls = [urls]
    for u in urls:
        if not isinstance(u, str):
            continue
        u = u.strip().rstrip(".")
        if not u:
            continue
        row = con.execute("SELECT exchange FROM cards WHERE card_url=?", (u,)).fetchone()
        if row and row[0] == "payment_required":
            return True
    return False


def _fingerprint(kind, text):
    """同一条 demand 的稳定指纹：去掉数字/空白差异，避免重复推送。"""
    t = re.sub(r"\s+", " ", (text or "")).strip().lower()
    t = re.sub(r"\b\d[\d,.]*\b", "#", t)
    return f"{kind}|" + t[:200]


def already_recorded(con, fp):
    """actions 表里是否已有同一条（按 meta.deal_fp 判重）。"""
    try:
        cur = con.execute(
            "SELECT 1 FROM actions WHERE meta LIKE ? LIMIT 1",
            ('%"deal_fp": "' + fp.replace('"', '\\"') + '"%',),
        )
        return cur.fetchone() is not None
    except sqlite3.Error:
        return False


def _push_feishu(deal):
    """调 deploy/feishu_alert.py 发一条 A 级商机。失败不抛（永不因通知打断主流程）。"""
    if not os.path.exists(FEISHU):
        return False, "feishu_alert.py not found"
    msg = (
        f"🔥 商机雷达 · 新的业务对接机会\n"
        f"来自：{deal['who'] or '（未署名）'}\n"
        f"需求：{deal['text'][:300]}\n"
        f"判断：{deal['reason']}（A 级 · {deal['score']} 分）\n"
        f"待办：已记入 actions（{deal['aid']}）\n"
        f"站点：https://longyiagent.online/api/actions"
    )
    try:
        p = subprocess.run(
            [sys.executable, FEISHU, "deals-business-bot", msg],
            capture_output=True, text=True, timeout=30,
        )
        return p.returncode == 0, (p.stdout or p.stderr or "")[:300]
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"[:200]


def scan_and_record(con, *, notify=True, limit=50, dry=False):
    """扫最近来访 → 判档 → A 级写待办 + 推飞书。返回统计 doc。"""
    import actions  # 复用同一张表和去重键

    rows = con.execute(
        "SELECT id, t, kind, from_name, text, cards FROM visits "
        "WHERE kind IN ('message','call','demand') ORDER BY id DESC LIMIT ?",
        (limit,),
    ).fetchall()

    tiers = {"A": [], "B": [], "C": []}
    created, notified, skipped_dup = 0, 0, 0

    for vid, t, kind, who, text, cards in rows:
        paid_peer = _visit_is_paid_peer(con, cards)
        tier, reason, score = classify_visit(kind, who, text, paid_peer=paid_peer)
        tiers[tier].append({
            "visit_id": vid, "t": t, "kind": kind, "who": who,
            "text": (text or "")[:280], "reason": reason, "score": score,
        })

        if tier != "A":
            continue
        if dry:
            continue

        fp = _fingerprint(kind, text)
        if already_recorded(con, fp):
            skipped_dup += 1
            continue

        title = ("业务对接：" + (who or "未署名访客"))[:200]
        body = (
            f"[商机雷达 A 级 · {score} 分]\n"
            f"需求原文：{(text or '')[:1500]}\n"
            f"判断理由：{reason}\n"
            f"来访类型：{kind} · 记录时间：{t}\n"
        )
        rec = actions.create(
            con, title=title, body=body,
            target_name=(who or "")[:200],
            kind="deal", priority="P1" if score >= 70 else "P2",
            source="deals-bot",
            meta={"deal_fp": fp, "visit_id": vid, "tier": tier,
                  "score": score, "reason": reason},
        )
        if not rec:
            continue
        created += 1
        deal = {"aid": rec["id"], "who": who, "text": text, "reason": reason, "score": score}
        if notify:
            ok, note = _push_feishu(deal)
            if ok:
                notified += 1
            else:
                print(f"[deals] feishu push failed for {rec['id']}: {note}", flush=True)

    return {
        "updated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "scanned": len(rows),
        "A_business": tiers["A"], "B_consumer": tiers["B"], "C_noise": tiers["C"],
        "counts": {"A": len(tiers["A"]), "B": len(tiers["B"]), "C": len(tiers["C"])},
        "actions_created": created,
        "feishu_notified": notified,
        "duplicates_skipped": skipped_dup,
        "dry_run": dry,
    }


def main():
    import config, db
    con = db.connect()
    try:
        dry = os.environ.get("DEALS_DRY") == "1"
        doc = scan_and_record(con, dry=dry)
        print(json.dumps(doc, ensure_ascii=False, indent=2))
    finally:
        con.close()


if __name__ == "__main__":
    main()
