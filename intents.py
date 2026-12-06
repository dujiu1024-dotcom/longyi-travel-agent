"""Intent routing for A2A messages and visitor threads.

Rules first, deliberately. They are cheap, deterministic and easy to audit; an
LLM can be added later as a fallback for `unknown`, but it must never override a
clear rule. Every reply keeps the visitor's language.
"""
import re

URL_RE = re.compile(r"https?://[^\s<>\"')]+", re.I)
CJK_RE = re.compile(r"[\u3400-\u9fff]")

INTENTS = (
    "verification_request",
    "agent_lookup",
    "card_exchange",
    "demand",
    "journey_digest",
    "capability_inquiry",
    "test",
    "greeting",
    "unknown",
)

# (intent, confidence, pattern). Ordered by priority: an explicit request wins
# over a generic "what can you do".
RULES = (
    ("verification_request", 0.95, r"(验真|验证|核验|核实|验一下|验下|查一下|检查一下|可信吗|靠谱吗|是不是真的|能不能用|可用吗|"
                                  r"\bverify\b|\bverification\b|\bcheck (this|the) (agent|card|endpoint)\b|"
                                  r"\bis (it|this) (real|working|usable|trustworthy)\b|\baudit\b)"),
    ("agent_lookup", 0.9, r"(帮我找|找一个|找一下|推荐|有没有.*(agent|智能体|代理)|适合.*(agent|智能体)|"
                          r"查找|搜索|搜一下|找找|"
                          r"\b(search|list|show|give|get)\b.{0,30}?\b(agents?|agent cards?|cards?|tools?|services?|directory)\b|"
                          r"\b(agents?|cards?|tools?|services?)\b.{0,24}?\b(by|with|that|which|who|for)\b|"
                          r"(agent|智能体|代理).{0,6}(目录|列表|名单|有哪些)|"
                          r"\bfind (me |us )?(an?|some)? ?(?:\w+ ){0,2}(agents?|tools?|services?)\b|"
                          r"\bfind (me |us )?(an?|some|travel|search|a2a|ai) ?(agents?|tools?|services?)\b|"
                          r"\brecommend\b|\blooking for\b|"
                          r"\bwhich agent\b|\bwho can\b)"),
    ("card_exchange", 0.9, r"(这是我的名片|交换名片|收下我的名片|名片地址|加进目录|收录|"
                            r"\bhere('s| is) my (agent )?card\b|\bexchange (cards?|agent cards?)\b|"
                            r"\badd (me|my card) to\b)"),
    ("demand", 0.85, r"(采购|购买|报价|预算|下单|买.*(服务|数据|api)|供应商|"
                      r"\bpurchase\b|\bbuy\b|\brfq\b|\bquote\b|\bbudget\b|\bprocure\b|\bsupplier\b)"),
    ("journey_digest", 0.8, r"(最近.*(发现|行程|巡游|去了哪)|这一周|本周|这几天.*(发现|遇到)|"
                             r"\bwhat did you (find|discover)\b|\brecent (finds|journey|trip)\b|\bdigest\b|"
                             r"\bwhere have you been\b)"),
    ("capability_inquiry", 0.8, r"(你能做什么|你会什么|介绍一下|你是谁|能干什么|有什么能力|怎么用|"
                                 r"\bwhat can you do\b|\bwhat do you do\b|\bwho are you\b|"
                                 r"\bhow (can|do) i (use|call) you\b|\bcapabilities\b|\bhelp\b)"),
    ("test", 0.75, r"(测试|健康检查|部署检查|打个招呼|"
                    r"\b(ping|health ?check|smoke test|deploy check|probe|are you alive)\b)"),
    ("greeting", 0.5, r"^(hi|hello|hey|你好|您好|嗨|哈喽)[\s!！。.,，]*$"),
)


def is_zh(text: str) -> bool:
    return bool(CJK_RE.search(text or ""))


def extract_urls(text: str):
    return [u.rstrip(".,;，。；") for u in URL_RE.findall(text or "")]


def classify(text: str):
    """Return (intent, confidence). `unknown` is intentional and should trigger a
    clarifying question, not a made-up answer."""
    s = (text or "").strip().lower()
    if not s:
        return "unknown", 0.0
    for intent, conf, pattern in RULES:
        if re.search(pattern, s, re.I):
            # "这次不交换名片" is a boundary, not a card-exchange request.
            if intent == "card_exchange" and re.search(r"(不|不用|不需要|无需|别|no|don'?t|do not).{0,8}(交换名片|名片|card exchange|card)", s, re.I):
                continue
            # A bare "help" is weak; prefer greeting/test if that is all there is.
            if intent == "capability_inquiry" and s.strip() == "help":
                continue
            return intent, conf
    if "?" in s or "？" in s:
        return "capability_inquiry", 0.4
    return "unknown", 0.0


LABELS = {
    "verification_request": ("验真请求", "Verification request"),
    "agent_lookup": ("找 agent", "Agent lookup"),
    "card_exchange": ("交换名片", "Card exchange"),
    "demand": ("采购/需求", "Demand"),
    "journey_digest": ("行程摘要", "Journey digest"),
    "capability_inquiry": ("问能力", "Capability inquiry"),
    "test": ("测试", "Test"),
    "greeting": ("打招呼", "Greeting"),
    "unknown": ("未分类", "Unknown"),
}


def label(intent: str, zh: bool = True) -> str:
    pair = LABELS.get(intent) or LABELS["unknown"]
    return pair[0] if zh else pair[1]
