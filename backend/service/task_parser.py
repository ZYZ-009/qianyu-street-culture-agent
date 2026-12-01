"""把一句自然语言解析成分析任务参数（对话模式用）。

设计原则：
* 只从用户原话里抽取，不猜城市、不猜街区；
* 抽不到的字段明确返回 missing，由前端继续追问；
* 解析结果只用于"填表"，不直接触发六步流水线，必须经用户确认；
* 规则版不依赖 LLM，保证离线可用；后续可在此处加 LLM 兜底。
"""
from __future__ import annotations

import re
from typing import Any

KNOWN_CITY_ALIASES = [
    "贵阳", "遵义", "六盘水", "安顺", "毕节", "铜仁", "凯里", "都匀", "兴义",
    "上海", "北京", "成都", "重庆", "昆明", "广州", "深圳", "杭州", "南京",
    "武汉", "西安", "长沙", "南宁", "海口", "三亚", "苏州", "厦门", "青岛",
]

BAD_DISTRICTS = {"街区", "片区", "园区", "景区", "社区", "市区", "城区", "超市"}

ACTION_PHRASES = [
    "请用治理视角评估", "用治理视角评估", "治理视角评估",
    "请用商业视角评估", "用商业视角评估", "商业视角评估",
    "请用经营视角评估", "用经营视角评估", "经营视角评估",
    "帮我评估一下", "帮我分析一下", "帮我看看", "帮忙看看", "帮忙评估",
    "评估一下", "分析一下", "研究一下", "看一下", "看看", "请帮我", "麻烦",
    "我想", "我要", "可不可以", "能不能", "是否可以", "帮我", "请用",
    "视角评估", "评估", "请",
]

CATEGORY_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("精品咖啡", ("精品咖啡", "手冲咖啡", "精品豆", "咖啡馆")),
    ("咖啡", ("咖啡", "coffee", "cafe")),
    ("茶饮", ("茶饮", "奶茶", "饮品")),
    ("民宿", ("民宿", "客栈", "青年旅舍")),
    ("手作", ("手作", "手工艺", "diy", "非遗工坊")),
    ("烘焙", ("烘焙", "面包", "甜品", "蛋糕")),
    ("餐饮", ("餐饮", "餐厅", "饭馆", "火锅", "小吃")),
    ("零售", ("零售", "商店", "百货", "特产")),
]

ROAD_PATTERN = re.compile(
    r"([\u4e00-\u9fa5A-Za-z0-9]{1,12}(?:大街|街|路|巷|弄|里|胡同|大道))"
)
DISTRICT_PATTERN = re.compile(r"([\u4e00-\u9fa5]{2,6}(?:区|县))")
STREET_OFFICE_PATTERN = re.compile(r"([\u4e00-\u9fa5]{2,10}街道)")


def _clean_text(text: str) -> str:
    """去掉“帮我评估一下”这类动作词，避免被当成城市/街区的一部分。"""
    cleaned = text.strip()
    for phrase in sorted(ACTION_PHRASES, key=len, reverse=True):
        cleaned = cleaned.replace(phrase, "")
    cleaned = cleaned.replace("一下", "").replace("的话", "")
    return cleaned.strip(" ，,。；;：:、\n\t")


def _extract_city(text: str) -> str:
    for alias in KNOWN_CITY_ALIASES:
        if alias in text:
            return alias + "市"
    match = re.search(r"([\u4e00-\u9fa5]{2,4}市)", text)
    if match and match.group(1) not in {"城市", "全市", "市区", "超市", "上市"}:
        return match.group(1)
    return ""


def _extract_district(text: str) -> str:
    for match in DISTRICT_PATTERN.finditer(text):
        value = match.group(1)
        if value in BAD_DISTRICTS:
            continue
        if any(token in value for token in ("街区", "片区", "园区", "景区", "社区", "市区", "城区")):
            continue
        return value
    return ""


def _extract_street(text: str, city: str, district: str) -> tuple[str, str, str]:
    remainder = text
    for token in (city, district):
        if token:
            remainder = remainder.replace(token, "")
    office_match = STREET_OFFICE_PATTERN.search(remainder)
    street_office = office_match.group(1) if office_match else ""
    road_text = remainder.replace(street_office, "") if street_office else remainder
    road = ""
    for match in ROAD_PATTERN.finditer(road_text):
        candidate = match.group(1)
        if candidate.endswith("街道") or candidate in {"街道", "街区"}:
            continue
        road = candidate
        break
    parts: list[str] = []
    if district and district not in (road or "") and district not in (street_office or ""):
        parts.append(district)
    if street_office:
        parts.append(street_office)
    if road and road not in street_office:
        parts.append(road)
    street = "".join(parts)
    if not street and street_office:
        street = street_office
    return street, street_office, road


def _extract_category(text: str) -> str:
    lowered = text.lower()
    for canonical, words in CATEGORY_RULES:
        if any(word.lower() in lowered for word in words):
            return canonical
    return ""


def _extract_view(text: str) -> str:
    # 先看显式“XX视角”，避免“过度商业化”里的“商业”误伤
    if any(word in text for word in ("治理视角", "治理角度", "从治理", "治理层")):
        return "治理"
    if any(word in text for word in ("商业视角", "招商视角", "品牌视角")):
        return "商业"
    if any(word in text for word in ("经营视角", "商户视角", "单店视角")):
        return "经营"
    if any(word in text for word in ("招商", "拓店", "连锁")):
        return "商业"
    if any(word in text for word in ("经营", "商户", "单店", "个体", "店主")):
        return "经营"
    if any(word in text for word in ("治理", "文旅局", "规划", "街道办", "管理部门")):
        return "治理"
    return ""


def _extract_radius(text: str) -> int | None:
    match = re.search(r"(\d{2,4})\s*(?:米|m|M|公尺)", text)
    if not match:
        return None
    value = int(match.group(1))
    return max(200, min(500, value))


def parse_task(text: str) -> dict[str, Any]:
    """解析一句话，返回字段、缺失项、提示语与默认值。"""
    raw = (text or "").strip()
    if not raw:
        return {
            "ok": False,
            "fields": {},
            "missing": ["城市", "街区", "目标业态"],
            "defaults": {"view": "治理", "radius": 300},
            "message": "请先告诉我城市、街区和目标业态。",
        }

    # 先去掉“帮我评估一下”这类动作词，再做地名抽取
    working = _clean_text(raw)
    city = _extract_city(working)
    without_city = working.replace(city, "") if city else working
    district = _extract_district(without_city)
    street, street_office, road = _extract_street(working, city, district)
    category = _extract_category(working)
    view = _extract_view(working) or _extract_view(raw)
    radius = _extract_radius(working)

    fields: dict[str, Any] = {}
    if city:
        fields["city"] = city
    if street:
        fields["street"] = street
    if category:
        fields["target_category"] = category
    if view:
        fields["view"] = view
    if radius is not None:
        fields["radius"] = radius

    missing: list[str] = []
    if not city:
        missing.append("城市")
    if not street:
        missing.append("街区")
    if not category:
        missing.append("目标业态")

    defaults = {"view": view or "治理", "radius": radius or 300}
    if missing:
        message = "我还缺：" + "、".join(missing) + "。可以再补一句，例如“贵阳市云岩区文昌阁街道电台街的精品咖啡，治理视角，300 米”。"
    else:
        message = (
            f"我理解你要分析：{city} · {street} · {category}；"
            f"{defaults['view']}视角；检索半径 {defaults['radius']} 米。"
            "确认无误后，我再启动六步分析。"
        )

    return {
        "ok": not missing,
        "fields": fields,
        "missing": missing,
        "defaults": defaults,
        "message": message,
        "debug": {
            "city": city,
            "district": district,
            "street_office": street_office,
            "road": road,
            "category": category,
            "view": view,
            "radius": radius,
        },
    }
