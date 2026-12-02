"""Chinese display names for the cities and country codes the site shows.

The mapping is seeded into the `geo_names` table so additions are data, not
render-time work. Unknown cities are deliberately left unmapped: callers keep
the original name and can mark it as untranslated.
"""
import threading
import time

import db

CITY_ZH = {
    "Abbeville": "阿布维尔",
    "Amsterdam": "阿姆斯特丹",
    "Anyang-si (Dongan-gu)": "安养市（东安区）",
    "Ashburn": "阿什本",
    "Atlanta (Buckhead)": "亚特兰大（巴克海特）",
    "Atlanta (Peachtree Center)": "亚特兰大（桃树中心）",
    "Bad Abbach": "巴特阿巴赫",
    "Beijing": "北京",
    "Boardman": "博德曼",
    "Boston": "波士顿",
    "Brussels": "布鲁塞尔",
    "Burnaby": "本拿比",
    "Cape Town (Helena Heights)": "开普敦（海伦娜高地）",
    "Charlottesville": "夏洛茨维尔",
    "Chengdu": "成都",
    "Chicago": "芝加哥",
    "City of London": "伦敦城",
    "Clifton": "克利夫顿",
    "Colorado Springs": "科罗拉多斯普林斯",
    "Columbus": "哥伦布",
    "Council Bluffs": "康瑟尔布拉夫斯",
    "Dortmund (Innenstadt Ost)": "多特蒙德（内城东区）",
    "Dubai": "迪拜",
    "Dublin": "都柏林",
    "Falkenstein": "法尔肯施泰因",
    "Frankfurt am Main": "法兰克福",
    "Frankfurt am Main (Innenstadt I)": "法兰克福（内城一区）",
    "Guangzhou": "广州",
    "Gunnison": "甘尼森",
    "Haarlem": "哈勒姆",
    "Helsinki": "赫尔辛基",
    "Hillsboro": "希尔斯伯勒",
    "Hohhot": "呼和浩特",
    "Hong Kong": "香港",
    "Jakarta": "雅加达",
    "Jinan": "济南",
    "Jinrongjie": "金融街",
    "Jinrongjie (Xicheng District)": "金融街（西城区）",
    "Kansas City": "堪萨斯城",
    "Karlsruhe (Nordweststadt)": "卡尔斯鲁厄（西北城）",
    "Kwai Chung": "葵涌",
    "Lansing": "兰辛",
    "London": "伦敦",
    "Los Angeles": "洛杉矶",
    "Montreal": "蒙特利尔",
    "Moscow (Tsentralnyy administrativnyy okrug)": "莫斯科（中央行政区）",
    "Mountain View": "山景城",
    "Munich (Ramersdorf-Perlach)": "慕尼黑（拉默斯多夫-佩拉赫）",
    "Nanjing": "南京",
    "New York": "纽约",
    "Newark": "纽瓦克",
    "North Bergen": "北卑尔根",
    "North Sydney": "北悉尼",
    "Nuremberg": "纽伦堡",
    "Osaka": "大阪",
    "Paris": "巴黎",
    "Phoenix": "凤凰城",
    "Portland": "波特兰",
    "Pratantico-Indicatore": "普拉坦蒂科-因迪卡托雷",
    "Richardson": "理查森",
    "Rosemont–La Petite-Patrie": "罗斯蒙特-小帕特里",
    "Roubaix": "鲁贝",
    "San Francisco": "旧金山",
    "San Francisco (Financial District)": "旧金山（金融区）",
    "San Francisco (South Beach)": "旧金山（南滩）",
    "San Francisco (South of Market)": "旧金山（市场南）",
    "San Jose": "圣何塞",
    "San Jose (Downtown San Jose)": "圣何塞（市中心）",
    "Santa Clara": "圣克拉拉",
    "Seattle": "西雅图",
    "Seattle (Downtown Seattle)": "西雅图（市中心）",
    "Shanghai": "上海",
    "Shenzhen": "深圳",
    "Shibuya City": "涩谷",
    "Singapore": "新加坡",
    "Slough": "斯劳",
    "St Petersburg": "圣彼得堡",
    "Stockholm": "斯德哥尔摩",
    "Sulphur Springs": "硫磺泉",
    "Tai Wai": "大围",
    "Taiyuan": "太原",
    "Tashkent": "塔什干",
    "Tetti Neirotti": "泰蒂内罗蒂",
    "The Dalles": "达尔斯",
    "Toronto": "多伦多",
    "Valenciennes": "瓦朗谢讷",
    "Vilnius": "维尔纽斯",
    "Walnut": "沃尔纳特",
    "Walnut (Valle Lindo)": "沃尔纳特（巴耶林多）",
    "Warrenton": "沃伦顿",
    "Warsaw": "华沙",
    "Washington D.C.": "华盛顿哥伦比亚特区",
    "Westbury": "韦斯特伯里",
    "Worcester": "伍斯特",
    "Zurich": "苏黎世",
}

COUNTRY_ZH = {
    "AU": "澳大利亚", "BE": "比利时", "BR": "巴西", "CA": "加拿大", "CH": "瑞士",
    "CN": "中国", "CO": "哥伦比亚", "CY": "塞浦路斯", "CZ": "捷克", "DE": "德国",
    "ES": "西班牙", "EU": "欧盟", "FI": "芬兰", "FR": "法国", "GB": "英国",
    "HK": "中国香港", "ID": "印度尼西亚", "IL": "以色列", "IN": "印度", "IS": "冰岛",
    "IT": "意大利", "JP": "日本", "KR": "韩国", "LK": "斯里兰卡", "LT": "立陶宛",
    "MA": "摩洛哥", "NL": "荷兰", "NO": "挪威", "NP": "尼泊尔", "PA": "巴拿马",
    "PE": "秘鲁", "PH": "菲律宾", "PL": "波兰", "PT": "葡萄牙", "RO": "罗马尼亚",
    "RU": "俄罗斯", "SE": "瑞典", "SG": "新加坡", "SI": "斯洛文尼亚", "SK": "斯洛伐克",
    "TH": "泰国", "TR": "土耳其", "US": "美国", "UZ": "乌兹别克斯坦", "VN": "越南",
    "ZA": "南非",
}

SCHEMA = """CREATE TABLE IF NOT EXISTS geo_names (
    city TEXT PRIMARY KEY, zh TEXT NOT NULL, cc TEXT, updated TEXT)"""

_CACHE = {"at": 0.0, "map": {}}
_LOCK = threading.Lock()


def ensure(con):
    """Create the table and seed/refresh the known city mappings (idempotent)."""
    con.execute(SCHEMA)
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    rows = [(city, zh, stamp) for city, zh in CITY_ZH.items()]
    con.executemany(
        "INSERT INTO geo_names(city,zh,updated) VALUES (?,?,?) "
        "ON CONFLICT(city) DO UPDATE SET zh=excluded.zh, updated=excluded.updated "
        "WHERE geo_names.zh<>excluded.zh", rows)
    con.commit()
    with _LOCK:
        _CACHE["at"] = 0.0


def mapping():
    """city -> Chinese name, cached for 5 minutes so renders never query per row."""
    now = time.time()
    hit = _CACHE["map"]
    if _CACHE["at"] > now:
        return hit
    merged = dict(CITY_ZH)
    try:
        con = db.connect()
        try:
            merged.update({c: z for c, z in con.execute("SELECT city, zh FROM geo_names") if z})
        finally:
            con.close()
    except Exception:
        pass
    with _LOCK:
        _CACHE["at"] = now + 300
        _CACHE["map"] = merged
    return merged


def city_zh(city, names=None):
    if not city:
        return None
    return (names if names is not None else mapping()).get(city)


def country_zh(cc):
    return COUNTRY_ZH.get((cc or "").upper()) if cc else None


def enrich(obj, city_key="city", cc_key="cc"):
    """Add city_zh/cc_zh to a dict in place; cc_zh is None for unknown codes."""
    if isinstance(obj, dict):
        obj["city_zh"] = city_zh(obj.get(city_key))
        obj["cc_zh"] = country_zh(obj.get(cc_key))
    return obj
