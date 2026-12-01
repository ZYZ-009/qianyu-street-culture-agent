"""空间计算模块：所有数学在这里做完，模型/上层只接收结果。

能力清单（与 skill 规范一一对应）：

    POI 去重         按高德 POI ID 合并，缺失时 name + address 兜底
    POI 分类         目标业态 / 日常业态 / 互补业态 / 其他
    沿街排序         经纬度投影到主街方向向量，按投影长度排序
    街段切分         按累计距离每 100–200m 切一段，路网断点处断开
    密度计算         家/100m、相邻平均间距、20m 内紧密相邻对数
    指标计算         目标占比、日常占比、业态多样度、互补缺口
    标签赋值         限制段 / 可控段 / 引导段（同一套阈值口径）

坐标一律使用高德 GCJ-02 经纬度；局部平面投影采用等距圆柱近似
（经度按 cos(lat) 修正），在街区尺度（<2km）误差可忽略。
"""
from __future__ import annotations

import math
import re
from typing import Any, Iterable, Optional

from shapely.geometry import LineString, Point

EARTH_RADIUS = 6371008.8  # 米

# 居民日常业态关键词：判断"街区生活功能是否流失"
DAILY_KEYWORDS = [
    "便利店", "超市", "生鲜", "菜市场", "菜场", "粮油", "水果",
    "药店", "药房", "诊所", "医院", "社区卫生", "早餐", "包子", "馒头",
    "维修", "五金", "洗衣", "干洗", "美发", "理发", "裁缝",
    "银行", "邮政", "快递", "社区服务", "学校", "幼儿园", "文具",
]

# 互补业态库：类别 -> 关键词
COMPLEMENT_LIBRARY: dict[str, list[str]] = {
    "小吃": ["小吃", "快餐", "面馆", "粉店", "米粉", "烧烤", "串串", "炸鸡", "包子", "饺子", "米线", "卷粉"],
    "正餐": ["餐饮", "餐厅", "火锅", "中餐", "西餐", "料理", "酒楼", "饭馆"],
    "零售": ["零售", "商店", "百货", "服饰", "鞋", "烟酒", "茶叶", "特产", "杂货"],
    "文创": ["文创", "手工艺", "礼品", "纪念品", "书店", "艺术", "设计", "非遗", "手作"],
    "住宿": ["民宿", "酒店", "宾馆", "客栈", "青年旅舍", "旅馆"],
    "休闲娱乐": ["休闲", "娱乐", "酒吧", "茶馆", "电影院", "剧场", "KTV", "游戏", "livehouse"],
    "文化景点": ["景点", "文化", "博物馆", "展览", "寺", "庙", "阁", "故居", "遗址", "公园"],
}

# 目标业态别名：用于把用户输入（如"精品咖啡"）展开成检索/判定关键词
TARGET_ALIASES: dict[str, list[str]] = {
    "咖啡": ["咖啡", "coffee", "cafe", "咖啡馆", "精品咖啡"],
    "茶饮": ["茶饮", "奶茶", "饮品", "茶室", "茶馆"],
    "民宿": ["民宿", "客栈", "青年旅舍", "旅馆"],
    "手作": ["手作", "手工艺", "diy", "工坊", "非遗"],
    "餐饮": ["餐饮", "餐厅", "饭馆", "火锅", "小吃", "面馆"],
    "烘焙": ["烘焙", "面包", "甜品", "蛋糕", "糕点"],
    "零售": ["零售", "商店", "百货", "特产", "杂货"],
}

# 第二步为每类目标业态补采的互补业态（至少三类）
COMPLEMENT_BY_TARGET: dict[str, list[str]] = {
    "咖啡": ["小吃", "文创", "住宿"],
    "茶饮": ["小吃", "文创", "零售"],
    "民宿": ["正餐", "文创", "零售"],
    "手作": ["文创", "正餐", "零售"],
    "餐饮": ["小吃", "零售", "住宿"],
    "烘焙": ["小吃", "零售", "文创"],
    "零售": ["小吃", "文创", "正餐"],
}
DEFAULT_COMPLEMENTS = ["小吃", "文创", "零售"]


# ----------------------------------------------------------------------
# 基础几何
# ----------------------------------------------------------------------
def haversine_m(lng1: float, lat1: float, lng2: float, lat2: float) -> float:
    """两点球面距离（米）。"""
    lon1, la1, lon2, la2 = map(math.radians, (lng1, lat1, lng2, lat2))
    dlon = lon2 - lon1
    dlat = la2 - la1
    a = math.sin(dlat / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin(dlon / 2) ** 2
    return 2 * EARTH_RADIUS * math.asin(min(1.0, math.sqrt(a)))


def local_xy(lng: float, lat: float, origin_lng: float, origin_lat: float) -> tuple[float, float]:
    """经纬度 -> 以 origin 为原点的局部米制平面坐标（等距圆柱近似）。"""
    x = math.radians(lng - origin_lng) * EARTH_RADIUS * math.cos(math.radians(origin_lat))
    y = math.radians(lat - origin_lat) * EARTH_RADIUS
    return x, y


def from_local_xy(x: float, y: float, origin_lng: float, origin_lat: float) -> tuple[float, float]:
    """局部米制平面坐标 -> 经纬度。"""
    lng = origin_lng + math.degrees(x / (EARTH_RADIUS * math.cos(math.radians(origin_lat))))
    lat = origin_lat + math.degrees(y / EARTH_RADIUS)
    return lng, lat


def point_at_distance(
    origin_lng: float,
    origin_lat: float,
    direction: tuple[float, float],
    distance_m: float,
) -> tuple[float, float]:
    """沿方向向量 direction 前进 distance_m 米后的经纬度。"""
    dx, dy = direction
    return from_local_xy(dx * distance_m, dy * distance_m, origin_lng, origin_lat)


def principal_direction(points: Iterable[tuple[float, float]]) -> tuple[float, float]:
    """PCA 主方向：把点位投到主街方向上，才能算"相邻间距"。

    返回单位向量 (dx, dy)。点太少或各向同性时退化为东西向。
    """
    pts = list(points)
    if len(pts) < 3:
        return (1.0, 0.0)
    lng0 = sum(p[0] for p in pts) / len(pts)
    lat0 = sum(p[1] for p in pts) / len(pts)
    xs, ys = [], []
    for lng, lat in pts:
        x, y = local_xy(lng, lat, lng0, lat0)
        xs.append(x)
        ys.append(y)
    n = len(pts)
    sxx = sum(x * x for x in xs) / n - (sum(xs) / n) ** 2
    syy = sum(y * y for y in ys) / n - (sum(ys) / n) ** 2
    sxy = sum(x * y for x, y in zip(xs, ys)) / n - (sum(xs) / n) * (sum(ys) / n)
    if abs(sxy) < 1e-9 and abs(sxx - syy) < 1e-9:
        return (1.0, 0.0)
    theta = 0.5 * math.atan2(2 * sxy, sxx - syy)
    dx, dy = math.cos(theta), math.sin(theta)
    if dx < 0 or (abs(dx) < 1e-9 and dy < 0):  # 方向取正，保证结果稳定
        dx, dy = -dx, -dy
    length = math.hypot(dx, dy) or 1.0
    return (dx / length, dy / length)


def bearing_deg(direction: tuple[float, float]) -> float:
    """方向向量 -> 方位角（0=正东，逆时针为正）。"""
    return math.degrees(math.atan2(direction[1], direction[0]))


def project_point(
    lng: float,
    lat: float,
    origin_lng: float,
    origin_lat: float,
    direction: tuple[float, float],
) -> tuple[float, float]:
    """返回 (沿街投影 s, 垂直偏移 t)，单位米。"""
    x, y = local_xy(lng, lat, origin_lng, origin_lat)
    s = x * direction[0] + y * direction[1]
    t = -x * direction[1] + y * direction[0]
    return s, t


# ----------------------------------------------------------------------
# 分类与清洗
# ----------------------------------------------------------------------
def target_keywords(target: str) -> list[str]:
    """把用户输入的目标业态展开成别名列表。"""
    raw = (target or "").strip()
    if not raw:
        return []
    for key, aliases in TARGET_ALIASES.items():
        if key in raw:
            return list(dict.fromkeys([raw, *aliases]))
    return [raw]


def complement_queries(target: str) -> list[str]:
    """第二步需要补采的互补业态类别（默认三类）。"""
    raw = (target or "").strip()
    for key, values in COMPLEMENT_BY_TARGET.items():
        if key in raw:
            return list(values)
    return list(DEFAULT_COMPLEMENTS)


def _contains_any(text: str, words: Iterable[str]) -> Optional[str]:
    lowered = (text or "").lower()
    for word in words:
        if word and word.lower() in lowered:
            return word
    return None


def classify_category(name: str, type_text: str, target: str) -> dict[str, str]:
    """按名称 + 高德业态类型判定四分类，并给出互补子类。"""
    text = f"{name or ''} {type_text or ''}"
    target_words = target_keywords(target)
    hit = _contains_any(text, target_words)
    if hit:
        return {"category": "目标业态", "subcategory": "目标业态", "matched": hit}
    daily_hit = _contains_any(text, DAILY_KEYWORDS)
    if daily_hit:
        return {"category": "日常业态", "subcategory": "日常业态", "matched": daily_hit}
    for sub, words in COMPLEMENT_LIBRARY.items():
        comp_hit = _contains_any(text, words)
        if comp_hit:
            return {"category": "互补业态", "subcategory": sub, "matched": comp_hit}
    return {"category": "其他", "subcategory": "其他", "matched": ""}


ROAD_PATTERN = re.compile(r"([\u4e00-\u9fa5A-Za-z0-9]{1,10}?(?:大道|大街|路|街|巷|弄|胡同|道))")
ROAD_PREFIX_NOISE = re.compile(r"[\u4e00-\u9fa5]{1,10}(?:街道|社区服务中心|社区|办事处)")


def parse_road(address: str, fallback: str = "") -> str:
    """从高德地址串里提取道路名，用于 POI.road 与边界校核。"""
    if not address:
        return fallback
    cleaned = ROAD_PREFIX_NOISE.sub("", address)
    match = ROAD_PATTERN.search(cleaned)
    if match:
        road = match.group(1)
        # 去掉"贵州省贵阳市云岩区"这类行政区前缀残留
        for prefix in ("贵州省", "贵阳市", "云岩区", "南明区"):
            road = road.replace(prefix, "")
        return road or fallback
    return fallback


def dedupe_pois(items: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """按 POI ID 去重；缺失 ID 时按 name + address 兜底。"""
    seen: set[str] = set()
    result: list[dict[str, Any]] = []
    for item in items:
        poi_id = str(item.get("id") or item.get("poi_id") or "").strip()
        key = poi_id or f"{item.get('name', '')}|{item.get('address', '')}"
        if not key or key in seen:
            continue
        seen.add(key)
        result.append(item)
    return result


def is_within_district(address: str, district: str, city: str = "") -> bool:
    """地址里出现其它"XX区"时判定为溢出点；无法判断时放行。"""
    if not district:
        return True
    for name in re.findall(r"([\u4e00-\u9fa5]{2,8}区)", address or ""):
        if name != district:
            return False
    return True


def compact_name(name: str) -> str:
    """用于保护线索去重/展示的清洗名称。"""
    return re.sub(r"\s+", "", name or "")


# ----------------------------------------------------------------------
# 沿街排序与街段切分
# ----------------------------------------------------------------------
def order_along_street(
    pois: list[dict[str, Any]],
    origin_lng: float,
    origin_lat: float,
    direction: tuple[float, float],
) -> list[dict[str, Any]]:
    """按沿街投影坐标排序，返回带 `s`、`t` 字段的副本列表。"""
    ordered: list[dict[str, Any]] = []
    for poi in pois:
        lng, lat = poi.get("lng"), poi.get("lat")
        if lng is None or lat is None:
            continue
        s, t = project_point(float(lng), float(lat), origin_lng, origin_lat, direction)
        item = dict(poi)
        item["s"] = s
        item["t"] = t
        ordered.append(item)
    ordered.sort(key=lambda p: p["s"])
    return ordered


def split_runs(ordered: list[dict[str, Any]], gap_break: float) -> list[list[dict[str, Any]]]:
    """沿街点序列在"大间隔"处断开：间隔超过 gap_break 视为跨街区。"""
    runs: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    last_s: Optional[float] = None
    for item in ordered:
        s = float(item["s"])
        if last_s is not None and s - last_s > gap_break:
            if current:
                runs.append(current)
            current = []
        current.append(item)
        last_s = s
    if current:
        runs.append(current)
    return runs


def build_segments(
    pois: list[dict[str, Any]],
    session_id: str,
    origin_lng: float,
    origin_lat: float,
    direction: tuple[float, float],
    seg_length: float = 150.0,
    gap_break: float = 120.0,
    pad: float = 25.0,
) -> list[dict[str, Any]]:
    """把有序点位切成街段，返回街段字典列表（可直接落 STREET_SEGMENT）。

    每段保存起终点经纬度（前端画线必需）、长度、密度（家/100m）、
    平均间距、点数、目标业态数，以及段内 POI 主键集合。
    """
    ordered = order_along_street(pois, origin_lng, origin_lat, direction)
    runs = split_runs(ordered, gap_break)
    segments: list[dict[str, Any]] = []
    index = 0
    for run in runs:
        if not run:
            continue
        first_s = float(run[0]["s"]) - pad
        last_s = float(run[-1]["s"]) + pad
        span = max(last_s - first_s, 1.0)
        n = max(1, min(len(run), round(span / max(seg_length, 1.0))))
        chunk = span / n
        for i in range(n):
            start_s = first_s + i * chunk
            end_s = first_s + (i + 1) * chunk
            members = [p for p in run if start_s <= float(p["s"]) < end_s or (i == n - 1 and float(p["s"]) >= end_s)]
            if not members:
                continue
            start_lng, start_lat = point_at_distance(origin_lng, origin_lat, direction, start_s)
            end_lng, end_lat = point_at_distance(origin_lng, origin_lat, direction, end_s)
            # Shapely 校验：真实端点距离（度 -> 米用 haversine，LineString 仅做几何校验）
            line = LineString(
                [
                    local_xy(start_lng, start_lat, origin_lng, origin_lat),
                    local_xy(end_lng, end_lat, origin_lng, origin_lat),
                ]
            )
            length = max(float(line.length), 1.0)
            if abs(length - chunk) > max(5.0, chunk * 0.2):
                length = max(haversine_m(start_lng, start_lat, end_lng, end_lat), 1.0)
            count = len(members)
            density = count / length * 100.0
            if count >= 2:
                avg_gap = (float(members[-1]["s"]) - float(members[0]["s"])) / (count - 1)
            else:
                avg_gap = 0.0
            segments.append(
                {
                    "seg_id": f"{session_id[:8]}-SEG-{index + 1:02d}",
                    "session_id": session_id,
                    "start_lng": start_lng,
                    "start_lat": start_lat,
                    "end_lng": end_lng,
                    "end_lat": end_lat,
                    "length": round(length, 1),
                    "seg_tag": "待评估",
                    "density": round(density, 2),
                    "avg_gap": round(avg_gap, 1),
                    "count": count,
                    "poi_ids": [p["poi_id"] for p in members if p.get("poi_id")],
                    "s_start": round(start_s, 1),
                    "s_end": round(end_s, 1),
                }
            )
            index += 1
    return segments


def assign_segment_ids(
    pois: list[dict[str, Any]], segments: list[dict[str, Any]]
) -> dict[str, str]:
    """按投影区间把 POI 分配到街段，返回 {poi_id: seg_id}。

    区间落在段与段边界时用 Shapely 点到线段距离兜底，保证不漏点。
    """
    mapping: dict[str, str] = {}
    for poi in pois:
        poi_id = poi.get("poi_id")
        if not poi_id or poi.get("lng") is None:
            continue
        s = float(poi.get("s", 0.0))
        assigned = None
        for seg in segments:
            if seg["s_start"] <= s <= seg["s_end"]:
                assigned = seg["seg_id"]
                break
        if assigned is None and segments:
            point = Point(float(poi["lng"]), float(poi["lat"]))
            best, best_dist = segments[0]["seg_id"], float("inf")
            for seg in segments:
                line = LineString(
                    [(seg["start_lng"], seg["start_lat"]), (seg["end_lng"], seg["end_lat"])]
                )
                dist = point.distance(line)
                if dist < best_dist:
                    best, best_dist = seg["seg_id"], dist
            assigned = best
        if assigned:
            mapping[str(poi_id)] = assigned
    return mapping


def count_cluster_pairs(ordered: list[dict[str, Any]], cluster_dist: float) -> int:
    """统计沿街相邻且间距 ≤ cluster_dist 的成对门店数。"""
    pairs = 0
    for prev, curr in zip(ordered, ordered[1:]):
        if 0 < float(curr["s"]) - float(prev["s"]) <= cluster_dist:
            pairs += 1
    return pairs


def count_cluster_pairs_within(
    pois: list[dict[str, Any]], cluster_dist: float
) -> int:
    """按球面距离统计任意两点是否 ≤ cluster_dist（不依赖排序）。"""
    pairs = 0
    for i in range(len(pois)):
        for j in range(i + 1, len(pois)):
            a, b = pois[i], pois[j]
            if a.get("lng") is None or b.get("lng") is None:
                continue
            if haversine_m(a["lng"], a["lat"], b["lng"], b["lat"]) <= cluster_dist:
                pairs += 1
    return pairs


# ----------------------------------------------------------------------
# 指标与标签
# ----------------------------------------------------------------------
def summarize_segment(seg: dict[str, Any], pois: list[dict[str, Any]]) -> dict[str, Any]:
    """把段内 POI 的分类结果汇总到段上。"""
    target = sum(1 for p in pois if p.get("category") == "目标业态")
    daily = sum(1 for p in pois if p.get("category") == "日常业态")
    complement = sum(1 for p in pois if p.get("category") == "互补业态")
    count = len(pois)
    return {
        **seg,
        "count": count,
        "target_count": target,
        "daily_count": daily,
        "complement_count": complement,
        "target_ratio": round(target / count, 4) if count else 0.0,
        "daily_ratio": round(daily / count, 4) if count else 0.0,
    }


def assign_tags(
    segments: list[dict[str, Any]],
    thresholds: dict[str, float],
    overall_target_ratio: float,
) -> list[dict[str, Any]]:
    """按同一套口径给街段打「限制段 / 可控段 / 引导段」。

    判定（与 skill.md 一致，阈值可配置）：

    * 高密段：段密度 ≥ 全街段平均密度 × density_multiple
    * 限制段：高密 且 段内目标业态占比 ≥ bus_ratio
    * 可控段：密度 ≥ 平均密度 × 0.6（结构尚可，可有条件新增）
    * 引导段：其余（低密 / 日常业态不足 / 互补缺口明确）

    注意：客流数据缺失时，"流量依赖型"不参与硬判定，只在报告中作为
    间接推断提示，避免用推测代替证据。
    """
    densities = [float(s.get("density", 0.0)) for s in segments]
    mean_density = sum(densities) / len(densities) if densities else 0.0
    multiple = max(float(thresholds.get("density_multiple", 1.5)), 0.1)
    bus_ratio = float(thresholds.get("bus_ratio", 0.30))
    high_threshold = mean_density * multiple

    result: list[dict[str, Any]] = []
    for seg in segments:
        density = float(seg.get("density", 0.0))
        seg_target_ratio = float(
            seg.get("target_ratio")
            if seg.get("target_ratio") is not None
            else (seg.get("target_count", 0) / seg["count"] if seg.get("count") else 0.0)
        )
        high = mean_density > 0 and density >= high_threshold and density > 0
        if high and seg_target_ratio >= bus_ratio:
            tag = "限制段"
        elif density >= mean_density * 0.6 and density > 0:
            tag = "可控段"
        else:
            tag = "引导段"
        result.append(
            {
                **seg,
                "seg_tag": tag,
                "high_density": high,
                "seg_target_ratio": round(seg_target_ratio, 4),
                "density_vs_mean": round(density / mean_density, 2) if mean_density else 0.0,
            }
        )
    return result


def compute_metrics(
    pois: list[dict[str, Any]],
    segments: list[dict[str, Any]],
    thresholds: dict[str, float],
    *,
    sample_points: int = 0,
    call_count: int = 0,
    warnings: Optional[list[str]] = None,
    target: str = "",
) -> dict[str, Any]:
    """全局结构指标：目标占比、日常占比、多样度、互补缺口、过载判定。"""
    valid = [p for p in pois if p.get("is_valid") is True]
    total = len(valid)
    target_items = [p for p in valid if p.get("category") == "目标业态"]
    daily_items = [p for p in valid if p.get("category") == "日常业态"]
    complement_items = [p for p in valid if p.get("category") == "互补业态"]
    other_items = [p for p in valid if p.get("category") not in {"目标业态", "日常业态", "互补业态"}]

    category_counts: dict[str, int] = {}
    for item in valid:
        sub = item.get("subcategory") or item.get("category") or "其他"
        category_counts[sub] = category_counts.get(sub, 0) + 1

    expected_complements = complement_queries(target)
    present_complements = sorted({p.get("subcategory") for p in complement_items if p.get("subcategory")})
    gaps = [c for c in expected_complements if c not in present_complements]

    densities = [float(s.get("density", 0.0)) for s in segments if s.get("count")]
    mean_density = sum(densities) / len(densities) if densities else 0.0
    max_density = max(densities) if densities else 0.0
    high_threshold = mean_density * float(thresholds.get("density_multiple", 1.5))
    total_length = sum(float(s.get("length", 0.0)) for s in segments)

    # 结构性过载：高密段连续出现且总长超过街区长度 1/3
    high_length = 0.0
    for seg in segments:
        density = float(seg.get("density", 0.0))
        if mean_density > 0 and density >= high_threshold and density > 0:
            high_length += float(seg.get("length", 0.0))
    overload = total_length > 0 and (high_length / total_length) >= (1 / 3)

    target_ratio = len(target_items) / total if total else 0.0
    daily_ratio = len(daily_items) / total if total else 0.0
    structure_single = (
        total > 0
        and target_ratio >= float(thresholds.get("bus_ratio", 0.30))
        and daily_ratio < float(thresholds.get("daily_ratio", 0.15))
    )

    ordered_all = sorted(
        [
            p
            for p in valid
            if p.get("s") is not None and p.get("category") == "目标业态"
        ],
        key=lambda p: float(p["s"]),
    )
    gaps_between = [
        float(b["s"]) - float(a["s"])
        for a, b in zip(ordered_all, ordered_all[1:])
        if float(b["s"]) > float(a["s"])
    ]
    avg_gap = sum(gaps_between) / len(gaps_between) if gaps_between else 0.0
    cluster_pairs = sum(
        1 for gap in gaps_between if gap <= float(thresholds.get("cluster_dist", 20.0))
    )

    notes: list[str] = []
    if total < 10:
        notes.append("清洗后样本量不足 10 条，按 skill 规范降级为趋势提示，不给出分区分级硬建议。")
    if not densities:
        notes.append("未能生成有效街段，空间分布结论缺失。")
    if total and not complement_items:
        notes.append("互补业态检索为 0，本身即为结构缺口结论。")
    notes.append("未取得分时客流数据，客群与时段判断采用业态组合、文旅吸引物与居住载体的间接推断。")
    notes.extend(warnings or [])

    return {
        "sample_size": total,
        "invalid_count": sum(1 for p in pois if p.get("is_valid") is False),
        "target_count": len(target_items),
        "target_ratio": round(target_ratio, 4),
        "daily_count": len(daily_items),
        "daily_ratio": round(daily_ratio, 4),
        "complement_count": len(complement_items),
        "other_count": len(other_items),
        "category_counts": category_counts,
        "complement_categories": present_complements,
        "complement_gaps": gaps,
        "diversity": len(present_complements),
        "segments_count": len(segments),
        "total_length": round(total_length, 1),
        "mean_density": round(mean_density, 2),
        "max_density": round(max_density, 2),
        "high_density_threshold": round(high_threshold, 2),
        "high_density_length": round(high_length, 1),
        "overload": bool(overload),
        "structure_single": bool(structure_single),
        "traffic_dependence": None,
        "sample_sufficient": total >= 10,
        "avg_gap": round(avg_gap, 1),
        "cluster_pairs": cluster_pairs,
        "sample_points": sample_points,
        "call_count": call_count,
        "thresholds": dict(thresholds),
        "notes": notes,
    }


def protection_clues(pois: list[dict[str, Any]], limit: int = 8) -> list[dict[str, Any]]:
    """保护线索：只给"待核"线索，不做经营好坏评价。

    判断信号（全部来自 MCP 返回）：本地语义名称、非连锁命名、评分与人均
    稳定、业态属于居民日常。经营年限/供应链无法取得，标注为待实地核实。
    """
    chain_markers = [
        "瑞幸", "库迪", "星巴克", "manner", "m stand", "cotti", "幸运咖",
        "蜜雪冰城", "茶百道", "古茗", "喜茶", "奈雪", "霸王茶姬",
        "麦当劳", "肯德基", "华莱士", "全家", "罗森", "7-11", "美宜佳",
    ]
    candidates: list[dict[str, Any]] = []
    for poi in pois:
        if poi.get("is_valid") is not True:
            continue
        name = str(poi.get("name") or "")
        lowered = name.lower()
        is_chain = any(marker in lowered for marker in chain_markers)
        category = poi.get("category")
        rating = poi.get("rating")
        try:
            rating_value = float(rating) if rating not in (None, "") else None
        except (TypeError, ValueError):
            rating_value = None
        score = 0.0
        reasons: list[str] = []
        if not is_chain:
            score += 1.0
            reasons.append("非连锁命名")
        if category == "日常业态":
            score += 1.0
            reasons.append("居民日常业态")
        if rating_value is not None and rating_value >= 4.0:
            score += 0.5
            reasons.append(f"公开评分 {rating_value}")
        if poi.get("road"):
            reasons.append(f"沿{poi['road']}")
        if score >= 1.0:
            candidates.append(
                {
                    "poi_id": poi.get("poi_id"),
                    "name": name,
                    "road": poi.get("road"),
                    "type": poi.get("type"),
                    "category": category,
                    "score": round(score, 2),
                    "reasons": reasons,
                    "status": "线索待核",
                }
            )
    candidates.sort(key=lambda item: item["score"], reverse=True)
    return candidates[:limit]
