"""Deterministic quality checks for translated visitor messages.

A provider returning 200 only proves it answered.  For demand messages the
translation must keep the money, the place and the thing being asked for.  If
any of those is lost, the row is marked `review` (human eyes) instead of `ok`.
No LLM is used here: every rule is testable and repeatable.
"""
from __future__ import annotations

import re
import urllib.parse

URL_RE = re.compile(r"https?://[^\s<>\"')]+", re.I)
NUM_RE = re.compile(r"(?<!\d)(\d+(?:[.,]\d+)?(?:/\d+)?)(?!\d)")
AMOUNT_RE = re.compile(
    r"(?:\$|US\$|USD)\s*(\d[\d,]*(?:\.\d+)?)|(\d[\d,]*(?:\.\d+)?)\s*(?:USD|dollars?|美元)",
    re.I,
)
LOC_RE = re.compile(r"(?:Location|地点|位置)\s*[:：]\s*([^\n.;,，。；]+)", re.I)
WANT_RE = re.compile(
    r"(?:Open want on|Want on|需求|求购|想要|需要)[^:：]{0,40}[:：]\s*(.+?)\.\s*(?:Budget|预算|Location|地点|位置)",
    re.I | re.S,
)

STOPWORDS = {
    "used", "open", "want", "on", "for", "of", "the", "a", "an", "with", "and",
    "or", "to", "in", "at", "up", "from", "my", "your", "our", "this", "that",
    "please", "can", "you", "we", "i", "is", "are", "be", "it",
}
ITEM_ZH = {
    "road": ("公路",), "bike": ("自行车",), "bicycle": ("自行车",),
    "frame": ("车架",), "torque": ("扭矩",), "wrench": ("扳手",),
    "drive": ("驱动",), "cm": ("厘米",), "inch": ("英寸",), "inches": ("英寸",),
    "set": ("套装",), "pack": ("套装", "包"), "pair": ("双", "副"),
    "new": ("新",), "refurbished": ("翻新",), "electric": ("电动",),
    "phone": ("手机",), "laptop": ("笔记本",), "camera": ("相机",),
}
# Cities seen in demand messages; geo_names in the database can extend this.
CITY_ZH = {
    "denver": "丹佛", "brooklyn": "布鲁克林", "new york": "纽约",
    "san francisco": "旧金山", "los angeles": "洛杉矶", "seattle": "西雅图",
    "chicago": "芝加哥", "boston": "波士顿", "austin": "奥斯汀",
    "miami": "迈阿密", "london": "伦敦", "tokyo": "东京",
    "singapore": "新加坡", "paris": "巴黎", "berlin": "柏林",
}


def is_demand(text: str) -> bool:
    try:
        import intents
        return intents.classify(text or "")[0] == "demand"
    except Exception:
        return bool(re.search(r"\b(budget|buy|purchase|rfq|quote|procure|supplier)\b|预算|采购|求购", text or "", re.I))


def _strip_urls(text: str) -> str:
    return URL_RE.sub(" ", text or "")


def _norm_num(value: str) -> str:
    v = str(value).replace(",", "").strip()
    if v.endswith(".00"):
        v = v[:-3]
    if v.startswith("0") and len(v) > 1 and v[1] != ".":
        v = v.lstrip("0") or "0"
    return v


def _numbers(text: str) -> list:
    return [m.group(1) for m in NUM_RE.finditer(_strip_urls(text))]


def _has_number(text: str, value: str) -> bool:
    want = _norm_num(value)
    return any(_norm_num(n) == want for n in _numbers(text))


def _amounts(text: str) -> list:
    out = []
    for m in AMOUNT_RE.finditer(_strip_urls(text)):
        out.append((m.group(1) or m.group(2) or "").replace(",", ""))
    return out


def _region(text: str) -> str:
    m = LOC_RE.search(text or "")
    return m.group(1).strip(" \t\"'“”") if m else ""


def _want_item(text: str) -> str:
    m = WANT_RE.search(text or "")
    return m.group(1).strip(" \t\"'“”") if m else ""


def _tokens(item: str) -> list:
    return re.findall(r"[A-Za-z]+(?:[-'][A-Za-z]+)?|\d+(?:[.,]\d+)?(?:/\d+)?", item or "")


def _has_city(zh: str, region: str, city_zh: dict) -> bool:
    key = region.lower()
    if key and key in (zh or "").lower():
        return True
    mapped = (city_zh or {}).get(key) or CITY_ZH.get(key)
    return bool(mapped and mapped in (zh or ""))


def check(original: str, zh: str, en: str, city_zh=None) -> dict:
    """Return {ok, demand, issues, amounts, region, items}.

    Non-demand messages only need non-empty translations; their numbers and
    links are still checked so a provider cannot silently drop a price or URL.
    """
    original, zh, en = str(original or ""), str(zh or ""), str(en or "")
    issues = []
    if not zh.strip() or not en.strip():
        issues.append("译文为空")
    demand = is_demand(original)
    amounts = _amounts(original)
    region = _region(original)
    item = _want_item(original)
    items = [t for t in _tokens(item) if t.lower() not in STOPWORDS]

    if original.strip():
        # Every number in the source must survive in both translations.
        for n in _numbers(original):
            if not _has_number(zh, n):
                issues.append("中文译文丢失数字 " + n)
            if not _has_number(en, n):
                issues.append("英文译文丢失数字 " + n)

    if demand:
        for amount in amounts:
            if not _has_number(zh, amount):
                issues.append("中文译文丢失预算金额 " + amount)
            if not _has_number(en, amount):
                issues.append("英文译文丢失预算金额 " + amount)
        if region:
            if region.lower() not in en.lower():
                issues.append("英文译文丢失地区 " + region)
            if not _has_city(zh, region, city_zh or {}):
                issues.append("中文译文丢失地区 " + region)
        for tok in items:
            low = tok.lower()
            if re.fullmatch(r"\d+(?:[.,]\d+)?(?:/\d+)?", tok):
                continue
            mapped = ITEM_ZH.get(low)
            en_ok = low in en.lower() or (mapped and any(m in en for m in mapped))
            zh_ok = low in zh.lower() or (mapped and any(m in zh for m in mapped))
            if mapped and not en_ok:
                issues.append("英文译文丢失物品关键词 " + tok)
            if not zh_ok:
                issues.append("中文译文丢失物品关键词 " + tok)
    return {"ok": not issues, "demand": demand, "issues": issues,
            "amounts": amounts, "region": region, "items": items}


def note(result: dict) -> str:
    return "；".join(result.get("issues") or [])
