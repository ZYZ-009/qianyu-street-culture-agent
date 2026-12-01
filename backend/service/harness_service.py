"""六步流水线状态机控制器（Harness 核心）。

严格顺序：1 定位 → 2 采集 POI → 3 清洗 → 4 空间分段 → 5 指标计算 → 6 生成报告。
不允许跳步骤：

* 每一步执行前校验上一步状态（成功 / 部分完成）；
* 每一步的完成条件由代码判定，不采信"模型说自己做完了"；
* 工具白名单由 MCP 网关二次拦截，越权调用直接拒绝；
* 任一步出现不可恢复异常 → 会话终止并记录原因；可降级的数据缺失 →
  标记"部分完成"、写入缺失说明，继续后续步骤，宁可降级也不编数据。

空间计算全部委托 `backend/spatial/spatial_calc.py`，本模块只负责编排、
状态流转、数据落库与报告组装。
"""
from __future__ import annotations

import json
import math
import threading
import uuid
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session as OrmSession

from backend.config import DEFAULT_THRESHOLDS, SKILL_PATH, settings
from backend.db.database import session_scope
from backend.db.models import (
    AnalysisReport,
    AnalysisStep,
    McpCallRecord,
    POI,
    Session,
    Skill,
    StreetSegment,
    ThresholdConfig,
    now_local,
)
from backend.mcp_gateway.mcp_client import (
    LOGICAL_TOOLS,
    STEP_ALLOWED_TOOLS,
    McpCallError,
    McpConfigError,
    McpGateway,
    McpGatewayError,
    RateLimitError,
    ToolNotAllowedError,
)
from backend.spatial import spatial_calc as sc

# ----------------------------------------------------------------------
# 六步定义：状态机唯一事实来源
# ----------------------------------------------------------------------
STEP_DEFINITIONS: list[dict[str, Any]] = [
    {
        "step_no": 1,
        "step_name": "定位锚定",
        "goal": "地理编码取得街区中心点，逆地理编码校验行政区划归属",
        "allowed_tools": ["maps_geo", "maps_regeocode"],
        "completion": "已取得锚点经纬度与区县归属",
        "handler": "_step1_locate",
    },
    {
        "step_no": 2,
        "step_name": "业态采集",
        "goal": "沿街多点采样，采集目标业态与至少三类互补业态 POI",
        "allowed_tools": ["maps_around_search", "maps_text_search"],
        "completion": "目标业态 ≥1 条且互补业态 ≥2 类",
        "handler": "_step2_collect",
    },
    {
        "step_no": 3,
        "step_name": "数据清洗",
        "goal": "逐点补全坐标与业态类型，校验边界与误判，写入 is_valid",
        "allowed_tools": ["maps_regeocode", "maps_search_detail"],
        "completion": "全部点位已标记 is_valid 且至少 1 条有效",
        "handler": "_step3_clean",
    },
    {
        "step_no": 4,
        "step_name": "空间分段",
        "goal": "沿街投影排序、按累计距离切分街段、计算密度与间距",
        "allowed_tools": ["maps_distance", "maps_direction_walking"],
        "completion": "已生成街段且每段密度已计算",
        "handler": "_step4_segment",
    },
    {
        "step_no": 5,
        "step_name": "指标计算",
        "goal": "计算目标占比、日常占比、多样度、互补缺口并给街段打标签",
        "allowed_tools": [],
        "completion": "结构指标与街段标签已生成",
        "handler": "_step5_metrics",
    },
    {
        "step_no": 6,
        "step_name": "报告生成",
        "goal": "按 skill 输出模板生成十节报告并落库，附证据链",
        "allowed_tools": [],
        "completion": "ANALYSIS_REPORT 已生成",
        "handler": "_step6_report",
    },
]

STEP_NAMES = {item["step_no"]: item["step_name"] for item in STEP_DEFINITIONS}

SAMPLE_VIEWS = {"治理", "商业", "经营"}


class HarnessError(RuntimeError):
    """状态机异常基类。"""


class AlreadyRunningError(HarnessError):
    pass


class StepOrderError(HarnessError):
    pass


class NeedsConfirmation(HarnessError):
    """地理编码多候选且跨区县，按 skill 要求暂停确认。"""


_RUNNING_LOCK = threading.Lock()
_RUNNING: set[str] = set()


def _new_id(prefix: str = "") -> str:
    raw = uuid.uuid4().hex
    return f"{prefix}{raw}" if prefix else raw


def _round_robin(lists: list[list[Any]], budget: int) -> list[Any]:
    """在若干子类列表之间轮转取样，保证每个子类都有代表。"""
    queues = [list(items) for items in lists if items]
    result: list[Any] = []
    index = 0
    while len(result) < budget and queues:
        queues = [queue for queue in queues if queue]
        if not queues:
            break
        queue = queues[index % len(queues)]
        result.append(queue.pop(0))
        index += 1
    return result


class HarnessService:
    """六步流水线控制器。一个请求/任务持有一个 SQLAlchemy Session。"""

    def __init__(self, db: OrmSession) -> None:
        self.db = db

    # ==================================================================
    # 技能规范加载
    # ==================================================================
    def ensure_active_skill(self) -> Skill:
        """读取 skill/skill.md，内容哈希作为版本号；同版本复用，改文件即新版本。"""
        content = ""
        try:
            content = SKILL_PATH.read_text(encoding="utf-8")
        except OSError:
            content = "# 六步作业规范缺失\n\n请检查 skill/skill.md。"
        digest = Skill.hash_content(content)
        existing = self.db.execute(
            select(Skill).where(Skill.skill_id == f"skill-{digest}")
        ).scalar_one_or_none()
        if existing:
            return existing
        skill = Skill(
            skill_id=f"skill-{digest}",
            skill_name="持久性文旅街区空间治理智能体 · 六步作业规范",
            skill_content=content,
            update_time=now_local(),
        )
        self.db.add(skill)
        self.db.commit()
        return skill

    # ==================================================================
    # 会话生命周期
    # ==================================================================
    def create_session(
        self,
        *,
        city: str,
        street: str,
        target_category: str,
        view: str = "治理",
        radius: float = 300.0,
        task_name: str = "",
    ) -> Session:
        city = (city or "").strip()
        street = (street or "").strip()
        target_category = (target_category or "").strip()
        view = (view or "治理").strip()
        if not city or not street or not target_category:
            raise ValueError("city / street / target_category 均为必填")
        if view not in SAMPLE_VIEWS:
            view = "治理"
        radius = float(radius or settings.default_radius)
        radius = min(max(radius, 100.0), 1000.0)

        skill = self.ensure_active_skill()
        session = Session(
            session_id=_new_id(),
            create_time=now_local(),
            task_name=task_name.strip() or f"{city}·{street}·{target_category}",
            status="ready",
            target_scope="{}",
            skill_id=skill.skill_id,
        )
        session.update_scope(
            city=city,
            street=street,
            target_category=target_category,
            view=view,
            radius=radius,
            task_name=session.task_name,
            range_description=f"以{street}锚点为圆心、半径 {int(radius)} 米，沿主街方向多点采样",
        )
        self.db.add(session)
        self.db.flush()

        self.db.add(
            ThresholdConfig(
                cfg_id=_new_id(),
                session_id=session.session_id,
                radius_default=radius,
                cluster_dist=settings.default_cluster_dist,
                density_multiple=settings.default_density_multiple,
                bus_ratio=settings.default_bus_ratio,
                daily_ratio=settings.default_daily_ratio,
            )
        )
        for definition in STEP_DEFINITIONS:
            self.db.add(
                AnalysisStep(
                    step_id=_new_id(),
                    session_id=session.session_id,
                    step_no=definition["step_no"],
                    step_name=definition["step_name"],
                    step_state="待执行",
                )
            )
        self.db.commit()
        return session

    def reset_session_data(self, session: Session) -> None:
        """重新分析前清空派生数据（保留会话与阈值）。"""
        sid = session.session_id
        self.db.execute(update(POI).where(POI.session_id == sid).values(seg_id=None))
        self.db.execute(delete(AnalysisReport).where(AnalysisReport.session_id == sid))
        self.db.execute(delete(POI).where(POI.session_id == sid))
        self.db.execute(delete(StreetSegment).where(StreetSegment.session_id == sid))
        for step in session.steps:
            step.step_state = "待执行"
            step.step_start = None
            step.step_end = None
        scope = session.scope()
        for key in (
            "anchor_lng",
            "anchor_lat",
            "district",
            "metrics",
            "axis",
            "calibration",
            "collection",
            "error",
            "report_id",
            "pending",
        ):
            scope.pop(key, None)
        scope["warnings"] = []
        session.target_scope = json.dumps(scope, ensure_ascii=False)
        session.status = "ready"
        self.db.commit()

    # ==================================================================
    # 状态机主循环
    # ==================================================================
    def run(self, session_id: str) -> None:
        session = self.db.get(Session, session_id)
        if session is None:
            raise HarnessError(f"会话不存在：{session_id}")
        if session.status == "running":
            return
        if session.status in {"failed", "partial", "completed"}:
            self.reset_session_data(session)
            session = self.db.get(Session, session_id)

        if session.status != "pending_confirm":
            session.status = "running"
            scope = session.scope()
            scope["error"] = None
            scope.setdefault("warnings", [])
            session.target_scope = json.dumps(scope, ensure_ascii=False)
            self.db.commit()

        gateway = McpGateway(self.db, session_id)
        try:
            for definition in STEP_DEFINITIONS:
                step_no = definition["step_no"]
                step = self._get_step(session, step_no)
                if step.step_state in {"成功", "部分完成"}:
                    continue
                if step_no > 1:
                    previous = self._get_step(session, step_no - 1)
                    if previous.step_state not in {"成功", "部分完成"}:
                        raise StepOrderError(
                            f"第{step_no}步被阻断：第{step_no - 1}步状态为 {previous.step_state}，"
                            "流水线不允许跳步。"
                        )

                step.step_state = "执行中"
                step.step_start = now_local()
                step.step_end = None
                self.db.commit()

                scope = session.scope()
                warnings: list[str] = list(scope.get("warnings") or [])
                handler = getattr(self, definition["handler"])
                try:
                    handler(session, step, gateway, warnings)
                    ok, message = self._check_completion(session, step_no)
                    step.step_state = "成功" if ok else "部分完成"
                    if not ok:
                        warnings.append(f"第{step_no}步降级（{definition['step_name']}）：{message}")
                except NeedsConfirmation as exc:
                    step.step_state = "失败"
                    step.step_end = now_local()
                    session.status = "pending_confirm"
                    session.update_scope(error=str(exc), warnings=warnings)
                    self.db.commit()
                    return
                except (McpConfigError, ToolNotAllowedError, StepOrderError):
                    raise
                except Exception as exc:  # noqa: BLE001 - 记录后终止，避免半成品被当成成功
                    self.db.rollback()
                    session = self.db.get(Session, session_id)
                    step = self._get_step(session, step_no)
                    step.step_state = "失败"
                    step.step_end = now_local()
                    session.status = "failed"
                    session.update_scope(
                        error=f"{type(exc).__name__}: {exc}",
                        warnings=warnings,
                        failed_step=step_no,
                    )
                    self.db.commit()
                    return

                step.step_end = now_local()
                session.update_scope(warnings=warnings)
                self.db.commit()

            session = self.db.get(Session, session_id)
            states = [step.step_state for step in session.steps]
            session.status = "partial" if "部分完成" in states else "completed"
            self.db.commit()
        except McpConfigError as exc:
            self.db.rollback()
            session = self.db.get(Session, session_id)
            session.status = "failed"
            session.update_scope(error=f"配置错误：{exc}")
            self.db.commit()
            raise
        except Exception:
            self.db.rollback()
            session = self.db.get(Session, session_id)
            if session and session.status == "running":
                session.status = "failed"
                session.update_scope(error="流水线异常终止，详见服务端日志")
                self.db.commit()
            raise
        finally:
            gateway.close()

    # ------------------------------------------------------------------
    # 第 1 步：定位锚定
    # ------------------------------------------------------------------
    def _step1_locate(
        self, session: Session, step: AnalysisStep, gateway: McpGateway, warnings: list[str]
    ) -> None:
        scope = session.scope()
        city = scope.get("city", "")
        street = scope.get("street", "")
        if not city or not street:
            raise HarnessError("会话缺少城市或街区信息")

        # 高德地理编码在"address=完整地址 + city=贵阳市"时往往只返回一个点；
        # 去掉城市前缀、city 去掉"市"后缀，更容易拿到沿街多个候选，用于判断主街走向。
        city_param = city[:-1] if city.endswith("市") else city
        address = street.replace(city, "").strip() or street

        def parse_candidates(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
            result: list[dict[str, Any]] = []
            for candidate in raw:
                location = str(candidate.get("location") or "")
                if "," not in location:
                    continue
                lng_s, lat_s = location.split(",")[:2]
                try:
                    lng, lat = float(lng_s), float(lat_s)
                except ValueError:
                    continue
                result.append(
                    {
                        "lng": lng,
                        "lat": lat,
                        "district": candidate.get("district") or "",
                        "city": candidate.get("city") or city,
                        "province": candidate.get("province") or "",
                        "adcode": candidate.get("adcode") or "",
                        "level": candidate.get("level") or "",
                        "formatted": candidate.get("formatted_address")
                        or candidate.get("address")
                        or address,
                    }
                )
            return result

        result = gateway.geocode(address, city_param, step)
        parsed = parse_candidates(result.get("candidates") or [])
        if not parsed and address != street:
            result = gateway.geocode(street, city_param, step)
            parsed = parse_candidates(result.get("candidates") or [])

        # 长街需要多点采样，但"城市+街区"往往只返回一个锚点。
        # 依次尝试去掉区县、去掉街道后缀的短名，取候选点分布作为主街走向提示。
        if len(parsed) < 2:
            district_text = str(
                scope.get("district") or (parsed[0].get("district") if parsed else "")
            )
            fallback_address = street.replace(city, "").replace(district_text, "").strip()
            if fallback_address and fallback_address not in {address, street}:
                try:
                    extra = gateway.geocode(fallback_address, city_param, step)
                    extra_parsed = parse_candidates(extra.get("candidates") or [])
                    for item in extra_parsed:
                        if all(
                            abs(item["lng"] - exist["lng"]) > 1e-6
                            or abs(item["lat"] - exist["lat"]) > 1e-6
                            for exist in parsed
                        ):
                            parsed.append(item)
                except (McpCallError, RateLimitError) as exc:
                    warnings.append(f"主街走向探测失败（不影响主流程）：{exc}")

        if not parsed:
            raise HarnessError(f"地理编码无有效结果：{address}。请检查城市与街区名称。")

        anchored = self._pick_anchor(scope, parsed)
        if anchored is None:
            session.update_scope(
                pending={
                    "candidates": parsed,
                    "message": "地理编码返回多个跨区县候选，请确认后继续。",
                }
            )
            raise NeedsConfirmation(
                "地理编码返回多个分属不同区县的候选结果，按规范需向用户确认，不得自行选择。"
            )
        anchor = anchored
        regeo = gateway.regeocode(anchor["lng"], anchor["lat"], step).get("regeo") or {}
        district = regeo.get("district") or anchor["district"]

        axis_hint = None
        if len(parsed) >= 2:
            first, last = parsed[0], parsed[-1]
            span = sc.haversine_m(first["lng"], first["lat"], last["lng"], last["lat"])
            if 80 <= span <= 1500:
                dx = last["lng"] - first["lng"]
                dy = last["lat"] - first["lat"]
                norm = math.hypot(dx, dy)
                if norm:
                    axis_hint = {
                        "direction": [dx / norm, dy / norm],
                        "span": round(span, 1),
                        "source": "geocode_candidates",
                    }

        session.update_scope(
            anchor_lng=anchor["lng"],
            anchor_lat=anchor["lat"],
            anchor_level=anchor["level"],
            district=district,
            province=regeo.get("province") or anchor["province"],
            city_name=regeo.get("city") or anchor["city"],
            adcode=anchor["adcode"],
            geocode_candidates=parsed,
            axis_hint=axis_hint,
            anchor_resolved_at=now_local().isoformat(),
        )
        if len(parsed) > 1 and not axis_hint:
            warnings.append(f"地理编码返回 {len(parsed)} 个候选，已取第 1 个（{anchor['district']}）。")
        self.db.commit()

    @staticmethod
    def _pick_anchor(scope: dict[str, Any], parsed: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
        """多候选选择规则：

        * 候选跨区县且用户文本未写明区县 → 暂停确认；
        * 用户写明区县 → 取该区县候选；
        * 同区县多个候选 → 取几何中心作为锚点，避免锚在街道一端导致采样偏移。
        """
        street = str(scope.get("street") or "")
        districts = {candidate.get("district") for candidate in parsed if candidate.get("district")}
        if len(districts) > 1:
            mentioned = [
                candidate
                for candidate in parsed
                if candidate.get("district") and candidate["district"] in street
            ]
            if not mentioned:
                return None
            target_district = mentioned[0]["district"]
            filtered = [c for c in parsed if c.get("district") == target_district]
        else:
            filtered = parsed
        if not filtered:
            return None
        if len(filtered) >= 2:
            first, last = filtered[0], filtered[-1]
            span = sc.haversine_m(first["lng"], first["lat"], last["lng"], last["lat"])
            if 60 <= span <= 1500:
                base = dict(first)
                base.update(
                    lng=sum(c["lng"] for c in filtered) / len(filtered),
                    lat=sum(c["lat"] for c in filtered) / len(filtered),
                    level="候选点几何中心",
                )
                return base
        return filtered[0]

    def confirm_anchor(self, session_id: str, index: int) -> Session:
        """多候选确认接口：选中第 index 个候选，标记第 1 步完成，等待继续。"""
        session = self.db.get(Session, session_id)
        if session is None:
            raise HarnessError(f"会话不存在：{session_id}")
        scope = session.scope()
        pending = scope.get("pending") or {}
        candidates = pending.get("candidates") or []
        if not candidates:
            raise HarnessError("当前会话没有待确认的地理编码候选")
        if index < 0 or index >= len(candidates):
            raise HarnessError(f"候选序号越界：{index}（共 {len(candidates)} 个）")
        chosen = candidates[index]
        step1 = self._get_step(session, 1)
        step1.step_state = "成功"
        step1.step_start = step1.step_start or now_local()
        step1.step_end = now_local()
        scope.pop("pending", None)
        session.target_scope = json.dumps(scope, ensure_ascii=False)
        session.update_scope(
            anchor_lng=chosen["lng"],
            anchor_lat=chosen["lat"],
            district=chosen.get("district") or "",
            geocode_candidates=candidates,
        )
        session.status = "ready"
        self.db.commit()
        return session

    # ------------------------------------------------------------------
    # 第 2 步：业态采集
    # ------------------------------------------------------------------
    def _step2_collect(
        self, session: Session, step: AnalysisStep, gateway: McpGateway, warnings: list[str]
    ) -> None:
        scope = session.scope()
        anchor_lng = float(scope.get("anchor_lng"))
        anchor_lat = float(scope.get("anchor_lat"))
        radius = float(scope.get("radius") or settings.default_radius)
        target = str(scope.get("target_category") or "")
        city = str(scope.get("city") or "")
        street = str(scope.get("street") or "")

        direction = (1.0, 0.0)
        hint = scope.get("axis_hint") or {}
        if hint.get("direction"):
            dx, dy = hint["direction"]
            direction = (float(dx), float(dy))
        offsets = [-0.0]
        if hint.get("span", 0) >= 200:
            step_offset = min(160.0, radius * 0.55)
            offsets = [-step_offset, 0.0, step_offset]
        centers = [
            sc.point_at_distance(anchor_lng, anchor_lat, direction, offset) for offset in offsets
        ]

        keyword = self._search_keyword(target)
        collected: list[dict[str, Any]] = []
        sample_log: list[dict[str, Any]] = []
        target_found = 0

        for index, (lng, lat) in enumerate(centers):
            try:
                result = gateway.around_search(lng, lat, keyword, radius, step)
            except (McpCallError, RateLimitError) as exc:
                warnings.append(f"目标业态采样点 {index + 1} 检索失败：{exc}")
                continue
            pois = result.get("pois") or []
            target_found += len(pois)
            sample_log.append(
                {"lng": lng, "lat": lat, "keyword": keyword, "count": len(pois), "kind": "target"}
            )
            for poi in pois:
                collected.append(
                    {"poi": poi, "source": "target", "query": keyword, "subcategory": "目标业态"}
                )

        # 目标业态为 0：按规范先换同义词补检一次，仍为 0 则如实输出
        if target_found == 0:
            aliases = sc.target_keywords(target)
            alternative = next((word for word in aliases if word != keyword), "")
            if alternative:
                try:
                    result = gateway.around_search(anchor_lng, anchor_lat, alternative, radius, step)
                    pois = result.get("pois") or []
                    target_found += len(pois)
                    sample_log.append(
                        {
                            "lng": anchor_lng,
                            "lat": anchor_lat,
                            "keyword": alternative,
                            "count": len(pois),
                            "kind": "target_synonym",
                        }
                    )
                    for poi in pois:
                        collected.append(
                            {
                                "poi": poi,
                                "source": "target",
                                "query": alternative,
                                "subcategory": "目标业态",
                            }
                        )
                except (McpCallError, RateLimitError) as exc:
                    warnings.append(f"目标业态同义词补检失败：{exc}")

        complement_categories = sc.complement_queries(target)
        complement_hits: dict[str, int] = {}
        for category in complement_categories[:3]:
            try:
                result = gateway.around_search(anchor_lng, anchor_lat, category, radius, step)
            except (McpCallError, RateLimitError) as exc:
                warnings.append(f"互补业态「{category}」检索失败：{exc}")
                continue
            pois = result.get("pois") or []
            complement_hits[category] = len(pois)
            sample_log.append(
                {
                    "lng": anchor_lng,
                    "lat": anchor_lat,
                    "keyword": category,
                    "count": len(pois),
                    "kind": "complement",
                }
            )
            for poi in pois:
                collected.append(
                    {
                        "poi": poi,
                        "source": "complement",
                        "query": category,
                        "subcategory": category,
                    }
                )

        # 居民日常业态：不检索就无法计算"日常业态占比"，也看不出生活功能流失
        daily_hits: dict[str, int] = {}
        for daily_keyword in ("便利店", "药店"):
            try:
                result = gateway.around_search(
                    anchor_lng, anchor_lat, daily_keyword, radius, step
                )
            except (McpCallError, RateLimitError) as exc:
                warnings.append(f"日常业态「{daily_keyword}」检索失败：{exc}")
                continue
            pois = result.get("pois") or []
            daily_hits[daily_keyword] = len(pois)
            sample_log.append(
                {
                    "lng": anchor_lng,
                    "lat": anchor_lat,
                    "keyword": daily_keyword,
                    "count": len(pois),
                    "kind": "daily",
                }
            )
            for poi in pois:
                collected.append(
                    {
                        "poi": poi,
                        "source": "daily",
                        "query": daily_keyword,
                        "subcategory": daily_keyword,
                    }
                )

        street_short = self._street_short(street, city, scope.get("district", ""))
        try:
            result = gateway.text_search(f"{street_short} {keyword}", city, step)
            text_pois = result.get("pois") or []
            sample_log.append(
                {
                    "lng": anchor_lng,
                    "lat": anchor_lat,
                    "keyword": f"{street_short} {keyword}",
                    "count": len(text_pois),
                    "kind": "text",
                }
            )
            for poi in text_pois:
                collected.append(
                    {"poi": poi, "source": "text", "query": keyword, "subcategory": "目标业态"}
                )
        except (McpCallError, RateLimitError) as exc:
            warnings.append(f"关键词补漏检索失败：{exc}")

        if target_found == 0:
            warnings.append(f"目标业态「{target}」在检索范围内为 0，按规范终止扩样并如实输出。")

        # 去重 + 入库（此时还没有坐标，is_valid 保持 None，等第 3 步清洗）
        deduped = sc.dedupe_pois([item["poi"] for item in collected])
        meta_by_id: dict[str, dict[str, Any]] = {}
        for item in collected:
            poi = item["poi"]
            key = str(poi.get("id") or f"{poi.get('name')}|{poi.get('address')}")
            meta_by_id.setdefault(
                key,
                {
                    "source": item["source"],
                    "query": item["query"],
                    "subcategory": item["subcategory"],
                },
            )

        for poi in deduped:
            poi_id = str(poi.get("id") or "").strip()
            if not poi_id:
                continue
            meta = meta_by_id.get(poi_id, {})
            address = str(poi.get("address") or "")
            source = meta.get("source")
            if source in {"target", "text"}:
                provisional_category, provisional_sub = "目标业态", "目标业态"
            elif source == "daily":
                provisional_category = "日常业态"
                provisional_sub = str(meta.get("subcategory") or "日常业态")
            else:
                provisional_category = "互补业态"
                provisional_sub = str(meta.get("subcategory") or "互补业态")
            detail = {
                "address": address,
                "typecode": poi.get("typecode"),
                "photo": poi.get("photo"),
                "source": source,
                "query": meta.get("query"),
                "provisional_category": provisional_category,
                "subcategory": provisional_sub,
                "category": provisional_category,
            }
            self.db.add(
                POI(
                    session_id=session.session_id,
                    poi_id=poi_id,
                    name=str(poi.get("name") or poi_id),
                    type=str(poi.get("typecode") or ""),
                    lng=None,
                    lat=None,
                    road=sc.parse_road(address),
                    is_valid=None,
                    poi_detail=json.dumps(detail, ensure_ascii=False),
                )
            )
        self.db.commit()

        collected_ids = {str(p.get("id")) for p in deduped if p.get("id")}
        session.update_scope(
            collection={
                "target_found": target_found,
                "raw_count": len(collected_ids),
                "sample_points": sample_log,
                "sample_centers": [{"lng": lng, "lat": lat} for lng, lat in centers],
                "queries": {
                    "target": keyword,
                    "complements": complement_categories[:3],
                    "daily": ["便利店", "药店"],
                },
                "complement_hits": complement_hits,
                "daily_hits": daily_hits,
            }
        )
        self.db.commit()

    # ------------------------------------------------------------------
    # 第 3 步：数据清洗
    # ------------------------------------------------------------------
    def _step3_clean(
        self, session: Session, step: AnalysisStep, gateway: McpGateway, warnings: list[str]
    ) -> None:
        scope = session.scope()
        anchor_lng = float(scope["anchor_lng"])
        anchor_lat = float(scope["anchor_lat"])
        district = str(scope.get("district") or "")
        city = str(scope.get("city") or "")
        target = str(scope.get("target_category") or "")
        radius = float(scope.get("radius") or settings.default_radius)
        # 多点采样沿街展开后，点到锚点的距离会超过单点半径；
        # 用 2.2 倍半径作为"分析走廊"边界，再叠加绝对上限。
        max_radius = max(radius * 2.2, radius + 250.0, settings.max_analysis_radius * 0.8)

        pois = list(
            self.db.execute(select(POI).where(POI.session_id == session.session_id)).scalars()
        )
        if not pois:
            warnings.append("没有可清洗的点位：第二步未采集到任何 POI。")
            return

        cap = settings.mcp_max_detail_per_step
        ordered = self._select_detail_targets(pois, cap)
        selected_ids = {poi.poi_id for poi in ordered}
        for poi in pois:
            if poi.poi_id not in selected_ids:
                self._mark_invalid(poi, f"超出单步详情核实配额（{cap} 条），未纳入统计")
        failures = 0
        for poi in ordered:
            try:
                payload = gateway.detail(poi.poi_id, step)
            except (McpCallError, RateLimitError) as exc:
                failures += 1
                self._mark_invalid(poi, f"POI 详情获取失败：{exc}")
                continue
            detail = payload.get("detail") or {}
            merged = poi.detail()
            merged.update(
                {
                    "amap_id": poi.poi_id,
                    "address": detail.get("address") or merged.get("address"),
                    "type": detail.get("type") or "",
                    "business_area": detail.get("business_area"),
                    "city": detail.get("city"),
                    "rating": detail.get("rating"),
                    "cost": detail.get("cost"),
                    "open_time": detail.get("open_time"),
                    "typecode": merged.get("typecode"),
                }
            )
            location = str(detail.get("location") or "")
            if "," not in location:
                merged["invalid_reason"] = "详情未返回坐标"
                poi.is_valid = False
                poi.poi_detail = json.dumps(merged, ensure_ascii=False)
                continue
            try:
                lng_s, lat_s = location.split(",")[:2]
                lng, lat = float(lng_s), float(lat_s)
            except ValueError:
                merged["invalid_reason"] = "坐标格式异常"
                poi.is_valid = False
                poi.poi_detail = json.dumps(merged, ensure_ascii=False)
                continue

            address = str(merged.get("address") or "")
            type_text = str(detail.get("type") or "")
            classification = sc.classify_category(poi.name, type_text, target)
            distance = sc.haversine_m(anchor_lng, anchor_lat, lng, lat)
            invalid_reason = ""
            if distance > max_radius:
                invalid_reason = f"距锚点 {int(distance)}m，超出分析半径 {int(max_radius)}m"
            elif not sc.is_within_district(address, district, city):
                invalid_reason = f"地址不属于目标区县（{district}）"
            elif classification["category"] == "其他" and merged.get("source") == "target":
                invalid_reason = "业态类型与目标业态不符"

            poi.lng = lng
            poi.lat = lat
            poi.type = type_text or poi.type
            poi.road = sc.parse_road(address) or poi.road
            poi.is_valid = not invalid_reason
            merged.update(
                {
                    "category": classification["category"],
                    "subcategory": classification["subcategory"],
                    "matched_keyword": classification["matched"],
                    "distance_to_anchor": round(distance, 1),
                    "invalid_reason": invalid_reason or None,
                }
            )
            poi.poi_detail = json.dumps(merged, ensure_ascii=False)

        if failures:
            warnings.append(f"{failures} 条 POI 详情获取失败，已标记剔除并在报告中说明。")
        self.db.commit()

    @staticmethod
    def _mark_invalid(poi: POI, reason: str) -> None:
        detail = poi.detail()
        detail["invalid_reason"] = reason
        detail.setdefault("category", "其他")
        poi.poi_detail = json.dumps(detail, ensure_ascii=False)
        poi.is_valid = False

    @staticmethod
    def _select_detail_targets(pois: list[POI], cap: int) -> list[POI]:
        """在详情配额内按业态分层抽样：目标 25 / 互补 12 / 日常 8，保证结构指标有数据。

        如果某一类不足，剩余配额按目标 → 互补 → 日常顺序补足；互补与日常按子类
        轮转，避免"小吃"挤掉"文创/住宿"，也避免日常业态被整体挤掉导致占比恒为 0。
        """
        groups: dict[str, dict[str, list[POI]]] = {
            "目标业态": {},
            "互补业态": {},
            "日常业态": {},
        }
        for poi in pois:
            category = poi.category()
            if category not in groups:
                category = "互补业态"
            sub = str(poi.detail().get("subcategory") or category)
            groups[category].setdefault(sub, []).append(poi)
        for category in groups:
            for sub in groups[category]:
                groups[category][sub].sort(key=lambda item: item.name)

        budgets = {"目标业态": 25, "互补业态": 12, "日常业态": 8}
        selected: list[POI] = []
        used: set[str] = set()
        for category in ("目标业态", "互补业态", "日常业态"):
            take = _round_robin(list(groups[category].values()), budgets[category])
            for poi in take:
                selected.append(poi)
                used.add(poi.poi_id)

        if len(selected) < cap:
            rest: list[POI] = []
            for category in ("目标业态", "互补业态", "日常业态"):
                for sub in groups[category].values():
                    rest.extend(sub)
            for poi in rest:
                if len(selected) >= cap:
                    break
                if poi.poi_id not in used:
                    selected.append(poi)
                    used.add(poi.poi_id)
        return selected[:cap]

    # ------------------------------------------------------------------
    # 第 4 步：空间分段
    # ------------------------------------------------------------------
    def _step4_segment(
        self, session: Session, step: AnalysisStep, gateway: McpGateway, warnings: list[str]
    ) -> None:
        scope = session.scope()
        anchor_lng = float(scope["anchor_lng"])
        anchor_lat = float(scope["anchor_lat"])
        valid = [
            poi
            for poi in self.db.execute(
                select(POI).where(POI.session_id == session.session_id, POI.is_valid.is_(True))
            ).scalars()
            if poi.lng is not None and poi.lat is not None
        ]
        if not valid:
            warnings.append("没有有效点位，第四步无法生成街段。")
            return

        pois = [self._poi_dict(poi) for poi in valid]
        target_pois = [poi for poi in pois if poi.get("category") == "目标业态"]
        basis = target_pois if target_pois else pois
        # 第四步的密度口径是"目标业态家数/100m"，因此分段基点是目标业态点位；
        # 互补与日常点位随后按投影落段，用于第五步结构分析。
        direction = sc.principal_direction([(p["lng"], p["lat"]) for p in basis])
        hint = scope.get("axis_hint") or {}
        if len(basis) < 3 and hint.get("direction"):
            direction = (float(hint["direction"][0]), float(hint["direction"][1]))

        segments = sc.build_segments(
            basis,
            session.session_id,
            anchor_lng,
            anchor_lat,
            direction,
            seg_length=settings.segment_length,
            gap_break=settings.gap_break,
        )
        if not segments:
            warnings.append("点位无法切分为街段，请检查坐标。")
            return

        # 重新分析时先清空旧街段
        self.db.execute(update(POI).where(POI.session_id == session.session_id).values(seg_id=None))
        self.db.execute(delete(StreetSegment).where(StreetSegment.session_id == session.session_id))
        for seg in segments:
            self.db.add(
                StreetSegment(
                    seg_id=seg["seg_id"],
                    session_id=session.session_id,
                    start_lng=seg["start_lng"],
                    start_lat=seg["start_lat"],
                    end_lng=seg["end_lng"],
                    end_lat=seg["end_lat"],
                    length=seg["length"],
                    seg_tag=settings.segment_tag_pending,
                    density=seg["density"],
                    avg_gap=seg["avg_gap"],
                )
            )
        self.db.flush()

        ordered = sc.order_along_street(pois, anchor_lng, anchor_lat, direction)
        mapping = sc.assign_segment_ids(ordered, segments)
        for poi in valid:
            seg_id = mapping.get(poi.poi_id)
            if seg_id:
                poi.seg_id = seg_id
        self.db.commit()

        calibration = self._calibrate_distance(
            sc.order_along_street(basis, anchor_lng, anchor_lat, direction),
            gateway,
            step,
            warnings,
        )
        session.update_scope(
            axis={
                "direction": [round(direction[0], 6), round(direction[1], 6)],
                "bearing_deg": round(sc.bearing_deg(direction), 1),
                "source": "pca" if len(pois) >= 3 else "geocode_candidates",
                "origin": {"lng": anchor_lng, "lat": anchor_lat},
            },
            segments_count=len(segments),
            calibration=calibration,
        )
        self.db.commit()

    def _calibrate_distance(
        self,
        ordered: list[dict[str, Any]],
        gateway: McpGateway,
        step: AnalysisStep,
        warnings: list[str],
    ) -> dict[str, Any]:
        """抽 3 对紧邻点位，用 walking 距离校验直线投影的偏差。"""
        pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for first, second in zip(ordered, ordered[1:]):
            gap = float(second["s"]) - float(first["s"])
            if 5 <= gap <= 80:
                pairs.append((first, second))
            if len(pairs) >= 3:
                break
        if not pairs:
            return {"pairs": [], "mean_factor": None, "note": "无足够紧邻点位可校验"}
        factors: list[float] = []
        samples: list[dict[str, Any]] = []
        for first, second in pairs:
            straight = sc.haversine_m(first["lng"], first["lat"], second["lng"], second["lat"])
            try:
                result = gateway.walking_distance(
                    (first["lng"], first["lat"]), (second["lng"], second["lat"]), step
                )
                items = result.get("results") or []
                walked = float(items[0].get("distance")) if items else 0.0
            except (McpCallError, RateLimitError):
                continue
            if walked > 0 and straight > 0:
                factor = walked / straight
                factors.append(factor)
                samples.append(
                    {
                        "from": first.get("name"),
                        "to": second.get("name"),
                        "straight_m": round(straight, 1),
                        "walking_m": round(walked, 1),
                        "factor": round(factor, 2),
                    }
                )
        mean_factor = round(sum(factors) / len(factors), 2) if factors else None
        if mean_factor and mean_factor >= 1.8:
            warnings.append(
                f"步行距离约为直线距离的 {mean_factor} 倍，街段密度按直线投影计算，结论需结合路网复核。"
            )
        return {"pairs": samples, "mean_factor": mean_factor}

    # ------------------------------------------------------------------
    # 第 5 步：指标计算与街段标签
    # ------------------------------------------------------------------
    def _step5_metrics(
        self, session: Session, step: AnalysisStep, gateway: McpGateway, warnings: list[str]
    ) -> None:
        metrics = self._compute_and_tag(session, warnings)
        session.update_scope(metrics=metrics)
        self.db.commit()

    def _compute_and_tag(self, session: Session, warnings: list[str]) -> dict[str, Any]:
        scope = session.scope()
        target = str(scope.get("target_category") or "")
        config = session.threshold_config
        thresholds = config.to_dict() if config else dict(DEFAULT_THRESHOLDS)
        pois = list(
            self.db.execute(select(POI).where(POI.session_id == session.session_id)).scalars()
        )
        poi_dicts = [self._poi_dict(poi) for poi in pois]
        axis = scope.get("axis") or {}
        direction = axis.get("direction")
        if isinstance(direction, list) and len(direction) == 2:
            ordered = sc.order_along_street(
                poi_dicts,
                float(scope.get("anchor_lng") or 0),
                float(scope.get("anchor_lat") or 0),
                (float(direction[0]), float(direction[1])),
            )
            s_map = {item["poi_id"]: item.get("s") for item in ordered}
            for item in poi_dicts:
                item["s"] = s_map.get(item["poi_id"])
        segments_models = list(
            self.db.execute(
                select(StreetSegment).where(StreetSegment.session_id == session.session_id)
            ).scalars()
        )
        by_seg: dict[str, list[dict[str, Any]]] = {}
        for poi in poi_dicts:
            if poi.get("seg_id"):
                by_seg.setdefault(poi["seg_id"], []).append(poi)

        segment_stats: list[dict[str, Any]] = []
        for model in segments_models:
            base = model.to_dict()
            base["count"] = len(by_seg.get(model.seg_id, []))
            base["poi_ids"] = [p["poi_id"] for p in by_seg.get(model.seg_id, [])]
            segment_stats.append(
                sc.summarize_segment(base, by_seg.get(model.seg_id, []))
            )

        collection = scope.get("collection") or {}
        sample_points = len(
            collection.get("sample_centers") or collection.get("sample_points") or []
        )
        metrics = sc.compute_metrics(
            poi_dicts,
            segment_stats,
            thresholds,
            sample_points=sample_points,
            call_count=self._count_calls(session.session_id),
            warnings=warnings,
            target=target,
        )
        tagged = sc.assign_tags(segment_stats, thresholds, metrics["target_ratio"])
        tag_by_id = {item["seg_id"]: item["seg_tag"] for item in tagged}
        for model in segments_models:
            model.seg_tag = tag_by_id.get(model.seg_id, settings.segment_tag_pending)
        self.db.flush()
        metrics["segment_tags"] = {
            "限制段": sum(1 for v in tag_by_id.values() if v == "限制段"),
            "可控段": sum(1 for v in tag_by_id.values() if v == "可控段"),
            "引导段": sum(1 for v in tag_by_id.values() if v == "引导段"),
        }
        metrics["segments"] = [
            {
                "seg_id": item["seg_id"],
                "length": item.get("length"),
                "count": item.get("count"),
                "target_count": item.get("target_count"),
                "density": item.get("density"),
                "avg_gap": item.get("avg_gap"),
                "seg_tag": tag_by_id.get(item["seg_id"]),
            }
            for item in segment_stats
        ]
        return metrics

    # ------------------------------------------------------------------
    # 第 6 步：报告生成
    # ------------------------------------------------------------------
    def _step6_report(
        self, session: Session, step: AnalysisStep, gateway: McpGateway, warnings: list[str]
    ) -> None:
        metrics = session.scope().get("metrics") or self._compute_and_tag(session, warnings)
        report_id = self._report_id_for(session)
        report = self.build_report(session, metrics, report_id=report_id)
        self._upsert_report(session, report, metrics, report_id=report_id)
        self.db.commit()

    # ==================================================================
    # 完成度判定（代码判，不靠模型自述）
    # ==================================================================
    def _check_completion(self, session: Session, step_no: int) -> tuple[bool, str]:
        if step_no == 1:
            scope = session.scope()
            if scope.get("anchor_lng") is None:
                return False, "缺少锚点坐标"
            if not scope.get("district"):
                return False, "缺少区县归属"
            return True, ""
        if step_no == 2:
            collection = session.scope().get("collection") or {}
            if int(collection.get("target_found") or 0) < 1:
                return False, "目标业态点位为 0，已按规范降级输出"
            hits = collection.get("complement_hits") or {}
            if sum(1 for value in hits.values() if value > 0) < 2:
                return False, "互补业态有效类别不足 2 类，结构分析降级"
            return True, ""
        if step_no == 3:
            pois = list(
                self.db.execute(select(POI).where(POI.session_id == session.session_id)).scalars()
            )
            if not pois:
                return False, "无可清洗点位"
            if any(poi.is_valid is None for poi in pois):
                return False, "仍有点位未完成清洗"
            valid = sum(1 for poi in pois if poi.is_valid)
            if valid == 0:
                return False, "清洗后无有效点位"
            return True, ""
        if step_no == 4:
            count = self.db.execute(
                select(func.count())
                .select_from(StreetSegment)
                .where(StreetSegment.session_id == session.session_id)
            ).scalar_one()
            if not count:
                return False, "未生成街段"
            return True, ""
        if step_no == 5:
            metrics = session.scope().get("metrics") or {}
            if not metrics:
                return False, "结构指标未生成"
            if metrics.get("segments_count", 0) == 0:
                return False, "无有效街段，空间分布结论缺失"
            return True, ""
        if step_no == 6:
            count = self.db.execute(
                select(func.count())
                .select_from(AnalysisReport)
                .where(AnalysisReport.session_id == session.session_id)
            ).scalar_one()
            if not count:
                return False, "报告未生成"
            return True, ""
        return False, "未知步骤"

    # ==================================================================
    # 报告组装
    # ==================================================================
    def _report_id_for(self, session: Session) -> str:
        existing = self.db.execute(
            select(AnalysisReport).where(AnalysisReport.session_id == session.session_id)
        ).scalars().first()
        return existing.report_id if existing else _new_id()

    def _upsert_report(
        self,
        session: Session,
        content: str,
        metrics: dict[str, Any],
        report_id: str = "",
    ) -> AnalysisReport:
        evidence = self.build_evidence(session, metrics)
        existing = self.db.execute(
            select(AnalysisReport).where(AnalysisReport.session_id == session.session_id)
        ).scalars().first()
        if existing:
            existing.report_content = content
            existing.evidence_ref = evidence
            existing.generate_time = now_local()
            report = existing
        else:
            report = AnalysisReport(
                report_id=report_id or _new_id(),
                session_id=session.session_id,
                report_content=content,
                evidence_ref=evidence,
                generate_time=now_local(),
            )
            self.db.add(report)
        self.db.flush()
        session.update_scope(report_id=report.report_id)
        return report

    def build_evidence(self, session: Session, metrics: dict[str, Any]) -> dict[str, Any]:
        calls = self._calls(session.session_id)
        pois = list(
            self.db.execute(select(POI).where(POI.session_id == session.session_id)).scalars()
        )
        segments = list(
            self.db.execute(
                select(StreetSegment).where(StreetSegment.session_id == session.session_id)
            ).scalars()
        )
        scope = session.scope()
        config = session.threshold_config
        return {
            "session_id": session.session_id,
            "task_name": session.task_name,
            "generated_at": now_local().isoformat(),
            "skill_id": session.skill_id,
            "scope": {
                key: scope.get(key)
                for key in (
                    "city",
                    "street",
                    "target_category",
                    "view",
                    "radius",
                    "district",
                    "anchor_lng",
                    "anchor_lat",
                    "range_description",
                )
            },
            "thresholds": config.to_dict() if config else dict(DEFAULT_THRESHOLDS),
            "metrics": metrics,
            "call_ids": [call.call_id for call in calls],
            "poi_ids": [poi.poi_id for poi in pois],
            "valid_poi_ids": [poi.poi_id for poi in pois if poi.is_valid],
            "seg_ids": [seg.seg_id for seg in segments],
            "calls_by_tool": self._calls_by_tool(calls),
        }

    def build_report(
        self, session: Session, metrics: dict[str, Any], report_id: str = ""
    ) -> str:
        scope = session.scope()
        config = session.threshold_config
        thresholds = config.to_dict() if config else dict(DEFAULT_THRESHOLDS)
        calls = self._calls(session.session_id)
        pois = list(
            self.db.execute(select(POI).where(POI.session_id == session.session_id)).scalars()
        )
        segments = list(
            self.db.execute(
                select(StreetSegment)
                .where(StreetSegment.session_id == session.session_id)
                .order_by(StreetSegment.seg_id)
            ).scalars()
        )
        valid = [poi for poi in pois if poi.is_valid]
        invalid = [poi for poi in pois if poi.is_valid is False]
        target = str(scope.get("target_category") or "")
        view = str(scope.get("view") or "治理")
        warnings = list(scope.get("warnings") or [])
        collection = scope.get("collection") or {}
        calibration = scope.get("calibration") or {}
        generated_at = now_local().strftime("%Y-%m-%d %H:%M:%S")
        report_id = report_id or "待分配"

        invalid_reasons: dict[str, int] = {}
        for poi in invalid:
            reason = str(poi.detail().get("invalid_reason") or "未说明原因")
            key = reason.split("：")[0]
            invalid_reasons[key] = invalid_reasons.get(key, 0) + 1

        category_counts = metrics.get("category_counts") or {}
        target_items = [poi for poi in valid if poi.category() == "目标业态"]
        daily_items = [poi for poi in valid if poi.category() == "日常业态"]
        clues = sc.protection_clues([self._poi_dict(poi) for poi in valid])
        tag_counts = metrics.get("segment_tags") or {}

        lines: list[str] = []
        lines.append("# 持久性文旅街区业态健康度评估报告")
        lines.append("")
        lines.append(f"> 报告编号：`{report_id}`　|　生成时间：{generated_at}")
        lines.append(f"> 技能规范：`{session.skill_id}`　|　会话：`{session.session_id}`")
        lines.append("")
        lines.append("## 一、分析对象")
        lines.append("")
        lines.append(f"- 城市：{scope.get('city', '未提供')}")
        lines.append(f"- 街区：{scope.get('street', '未提供')}")
        lines.append(f"- 目标业态：{target}")
        lines.append(f"- 分析视角：{view}视角")
        lines.append(f"- 分析范围：{scope.get('range_description', '未说明')}")
        anchor_lng_value = scope.get("anchor_lng")
        anchor_lat_value = scope.get("anchor_lat")
        anchor_text = (
            f"({float(anchor_lng_value):.6f}, {float(anchor_lat_value):.6f})"
            if anchor_lng_value is not None and anchor_lat_value is not None
            else "未取得"
        )
        lines.append(
            f"- 锚点：{anchor_text}，"
            f"行政区划：{scope.get('district') or '未取得'}"
        )
        candidates = scope.get("geocode_candidates") or []
        if candidates:
            lines.append(
                f"- 地理编码候选：{len(candidates)} 个；锚点取"
                f"{scope.get('anchor_level') or '第 1 个候选'}（区县：{scope.get('district') or '未取得'}）。"
            )
        lines.append("")
        lines.append("## 二、数据说明")
        lines.append("")
        lines.append("| 项目 | 数值 |")
        lines.append("| --- | --- |")
        lines.append(f"| 检索半径 | {int(thresholds['radius_default'])} 米 |")
        lines.append(f"| 采样点数 | {metrics.get('sample_points', 0)} |")
        lines.append(f"| 检索时间 | {generated_at} |")
        lines.append(f"| 清洗前点位 | {len(pois)} |")
        lines.append(f"| 清洗后点位 | {len(valid)} |")
        lines.append(f"| 剔除点位 | {len(invalid)} |")
        lines.append(f"| MCP 调用次数 | {len(calls)} |")
        lines.append(f"| 阈值来源 | skill.md 第七节默认初值，**未经本地标定，结论仅供参考** |")
        if invalid_reasons:
            lines.append("")
            lines.append("剔除原因：")
            for reason, count in sorted(invalid_reasons.items(), key=lambda kv: -kv[1]):
                lines.append(f"- {reason}：{count} 条")
        if len(pois) and len(invalid) / max(len(pois), 1) > 0.3:
            lines.append(
                f"- 清洗前后数量差异 {len(invalid)}/{len(pois)}，超过 30%，已按规范说明原因；"
                "最终统计口径为清洗后有效点位。"
            )
        if metrics.get("sample_size", 0) < 10:
            lines.append("- **样本不足（<10 条）**：结论降级为趋势提示，不输出分区分级硬建议。")
        if warnings:
            lines.append("")
            lines.append("数据缺失与降级说明：")
            for warning in warnings:
                lines.append(f"- {warning}")
        lines.append("")
        lines.append("## 三、业态结构")
        lines.append("")
        lines.append(
            f"有效点位 {len(valid)} 条，其中目标业态 {metrics.get('target_count', 0)} 条"
            f"（{self._pct(metrics.get('target_ratio', 0))}），"
            f"日常业态 {metrics.get('daily_count', 0)} 条"
            f"（{self._pct(metrics.get('daily_ratio', 0))}），"
            f"互补业态 {metrics.get('complement_count', 0)} 条，"
            f"其他 {metrics.get('other_count', 0)} 条。"
        )
        lines.append("")
        if category_counts:
            lines.append("| 业态类别 | 数量 | 占有效点位 |")
            lines.append("| --- | ---: | ---: |")
            for name, count in sorted(category_counts.items(), key=lambda kv: -kv[1]):
                ratio = count / len(valid) if valid else 0
                lines.append(f"| {name} | {count} | {self._pct(ratio)} |")
            lines.append("")
        lines.append(
            f"- 互补业态类别：{('、'.join(metrics.get('complement_categories') or [])) or '未取得'}"
        )
        lines.append(
            f"- 互补业态缺口：{('、'.join(metrics.get('complement_gaps') or [])) or '无（已覆盖应查类别）'}"
        )
        lines.append(f"- 业态多样度：{metrics.get('diversity', 0)} 类互补业态")
        lines.append("")
        lines.append("## 四、空间分布")
        lines.append("")
        if segments:
            lines.append(
                f"沿主街方向（方位角 {scope.get('axis', {}).get('bearing_deg', '未计算')}°）"
                f"共划分 {len(segments)} 个街段，总长 {metrics.get('total_length', 0)} 米，"
                f"目标业态平均密度 {metrics.get('mean_density', 0)} 家/100m，"
                f"最高 {metrics.get('max_density', 0)} 家/100m。"
            )
            lines.append("")
            lines.append("| 街段 | 长度(m) | 点位数 | 目标业态 | 目标密度(家/100m) | 平均间距(m) | 标签 |")
            lines.append("| --- | ---: | ---: | ---: | ---: | ---: | --- |")
            for seg in metrics.get("segments") or []:
                lines.append(
                    f"| {seg['seg_id'].split('-')[-1]} | {seg.get('length', 0)} | {seg.get('count', 0)} | "
                    f"{seg.get('target_count', 0)} | {seg.get('density', 0)} | {seg.get('avg_gap', 0)} | "
                    f"{seg.get('seg_tag', '待评估')} |"
                )
            lines.append("")
            high = [seg for seg in (metrics.get("segments") or []) if seg.get("seg_tag") == "限制段"]
            if high:
                lines.append(
                    "高密段（限制段）："
                    + "、".join(str(seg["seg_id"].split("-")[-1]) for seg in high)
                    + "。"
                )
            else:
                lines.append("未识别出满足「高密 + 结构单一」条件的限制段。")
            if high and not metrics.get("overload"):
                lines.append(
                    "说明：上述限制段为**单段局部过载**；高密段总长尚未超过街段总长的 1/3，"
                    "因此未判定为结构性过载。"
                )
            if calibration.get("mean_factor"):
                lines.append(
                    f"路网校验：抽样 {len(calibration.get('pairs') or [])} 对紧邻点位，"
                    f"步行距离约为直线距离的 {calibration['mean_factor']} 倍。"
                )
        else:
            lines.append("未生成有效街段，空间分布结论缺失。")
        lines.append("")
        lines.append("## 五、客群与时段")
        lines.append("")
        lines.append(
            "本次未取得分时客流数据（当前 MCP 能力未提供客流/常驻接口），以下为**间接推断**，"
            "不作为承载力硬结论："
        )
        lines.append("")
        lines.append(
            f"- 目标业态占比 {self._pct(metrics.get('target_ratio', 0))}，"
            f"日常业态占比 {self._pct(metrics.get('daily_ratio', 0))}，"
            "日常占比越低，本地复购支撑越弱、游客依赖越强。"
        )
        culture = category_counts.get("文化景点", 0)
        lines.append(
            f"- 周边文旅吸引物（文化景点类）{culture} 处，"
            f"住宿类 {category_counts.get('住宿', 0)} 处；吸引物密度越高，游客型门店的承载空间越大。"
        )
        lines.append("- 周末/工作日、日间/夜间客流比值：**未获取**，需接入分时热力后复核。")
        lines.append("")
        lines.append("## 六、问题判定")
        lines.append("")
        judgments = [
            (
                "结构性过载",
                bool(metrics.get("overload")),
                f"高密段总长 {metrics.get('high_density_length', 0)} 米，"
                f"占街段总长 {metrics.get('total_length', 0)} 米；"
                f"高密阈值 {metrics.get('high_density_threshold', 0)} 家/100m。",
            ),
            (
                "结构单一化",
                bool(metrics.get("structure_single")),
                f"目标业态占比 {self._pct(metrics.get('target_ratio', 0))}"
                f"（阈值 {self._pct(thresholds['bus_ratio'])}），"
                f"日常业态占比 {self._pct(metrics.get('daily_ratio', 0))}"
                f"（阈值 {self._pct(thresholds['daily_ratio'])}）。",
            ),
            (
                "流量依赖型",
                None,
                "缺少分时客流数据，无法判定；仅以日常业态占比作间接提示。",
            ),
            (
                "样本不足",
                not bool(metrics.get("sample_sufficient")),
                f"清洗后有效点位 {metrics.get('sample_size', 0)} 条（阈值 10 条）。",
            ),
            (
                "结构缺口",
                bool(metrics.get("complement_gaps")),
                "未检索到的互补类别："
                + ("、".join(metrics.get("complement_gaps") or []) or "无"),
            ),
        ]
        for name, hit, evidence in judgments:
            mark = "命中" if hit is True else ("未判定" if hit is None else "未命中")
            lines.append(f"- **{name}**：{mark}。依据：{evidence}")
        lines.append("")
        lines.append("## 七、分区建议")
        lines.append("")
        lines.append(
            f"街段标签分布：限制段 {tag_counts.get('限制段', 0)} 段、"
            f"可控段 {tag_counts.get('可控段', 0)} 段、引导段 {tag_counts.get('引导段', 0)} 段。"
            "三类标签使用同一半径、同一阈值口径。"
        )
        lines.append("")
        grouping: dict[str, list[dict[str, Any]]] = {"限制段": [], "可控段": [], "引导段": []}
        for seg in metrics.get("segments") or []:
            grouping.setdefault(str(seg.get("seg_tag")), []).append(seg)
        suggestions = {
            "限制段": "不再新增同类流量型业态，引导存量门店差异化转型，优先补充居民日常业态与公共休憩空间。",
            "可控段": "可有条件新增，但须与现有供给形成差异化；新增前复核同类密度与互补缺口。",
            "引导段": "低密或互补缺口明确，鼓励引入缺失的互补业态与日常服务业态，明确鼓励清单。",
        }
        for tag in ("限制段", "可控段", "引导段"):
            items = grouping.get(tag) or []
            lines.append(f"### {tag}（{len(items)} 段）")
            lines.append("")
            if not items:
                lines.append("- 本街区暂无该类型街段。")
            for seg in items:
                lines.append(
                    f"- 第 {seg['seg_id'].split('-')[-1]} 段：长度 {seg.get('length')} 米，"
                    f"{seg.get('count')} 家门店（目标业态 {seg.get('target_count')} 家），"
                    f"目标密度 {seg.get('density')} 家/100m。建议：{suggestions[tag]}"
                )
            lines.append("")
        lines.append("## 八、保护线索")
        lines.append("")
        if clues:
            lines.append("以下仅为**线索待核**，不得直接作为结论，须由管理部门实地确认经营年限与供应链：")
            lines.append("")
            lines.append("| 名称 | 道路 | 业态 | 信号 |")
            lines.append("| --- | --- | --- | --- |")
            for clue in clues:
                lines.append(
                    f"| {clue['name']} | {clue.get('road') or '未取得'} | {clue.get('type') or '未取得'} | "
                    f"{'、'.join(clue['reasons'])} |"
                )
        else:
            lines.append("本次未形成可用的保护线索（或数据不足以判断），不作推断。")
        lines.append("")
        lines.append("## 九、证据链")
        lines.append("")
        calls_by_tool = self._calls_by_tool(calls)
        lines.append(f"本次分析共发生 {len(calls)} 次 MCP 调用：")
        lines.append("")
        lines.append("| 工具 | 次数 | 失败 | 平均耗时(ms) |")
        lines.append("| --- | ---: | ---: | ---: |")
        for tool, stat in sorted(calls_by_tool.items()):
            lines.append(
                f"| {tool} | {stat['count']} | {stat['failed']} | {stat['avg_cost_ms']} |"
            )
        lines.append("")
        lines.append("主要结论的证据链：")
        lines.append("")
        lines.append("| 结论 | 依据指标 | 数据来源 | 工具 | 参数 |")
        lines.append("| --- | --- | --- | --- | --- |")
        lines.append(
            f"| 目标业态 {metrics.get('target_count', 0)} 条 | 目标业态计数 | POI 有效集 | "
            f"maps_around_search / maps_search_detail | 半径 {int(thresholds['radius_default'])}m，关键词「{target}」 |"
        )
        lines.append(
            f"| 平均密度 {metrics.get('mean_density', 0)} 家/100m | 街段密度 | STREET_SEGMENT | "
            f"maps_distance | 分段长度 {int(settings.segment_length)}m |"
        )
        lines.append(
            f"| 结构性过载：{'是' if metrics.get('overload') else '否'} | 高密段长度占比 | 街段标签 | "
            f"本地空间计算 | 高密阈值 = 均值 × {thresholds['density_multiple']} |"
        )
        lines.append(
            f"| 保护线索 {len(clues)} 条 | 非连锁命名 + 日常业态 | POI 详情 | maps_search_detail | 仅作待核线索 |"
        )
        lines.append("")
        lines.append(
            f"全量证据（{len(calls)} 条调用记录、{len(pois)} 条 POI、{len(segments)} 条街段）"
            "可通过 `GET /api/session/{id}/export?fmt=json` 导出。"
        )
        lines.append("")
        lines.append("## 十、结论边界")
        lines.append("")
        lines.append(
            "本报告不替代实地踏勘、产权与租赁尽调、规划与消防审批，不构成投资建议。"
            "指标阈值为可配置参数，需在目标城市样本中标定后使用；本次未标定，结论仅供参考。"
            "报告中所有点位、数量、坐标均来自高德 MCP 返回，未获取的数据已标注为「未获取」，"
            "间接推断部分已明确标注。"
        )
        lines.append("")
        return "\n".join(lines)

    # ==================================================================
    # 阈值重算（不重跑 MCP）
    # ==================================================================
    def update_thresholds(self, session_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        session = self.db.get(Session, session_id)
        if session is None:
            raise HarnessError(f"会话不存在：{session_id}")
        config = session.threshold_config
        if config is None:
            config = ThresholdConfig(
                cfg_id=_new_id(),
                session_id=session_id,
                **DEFAULT_THRESHOLDS,
            )
            self.db.add(config)
            self.db.flush()

        def clamp(value: Any, low: float, high: float, default: float) -> float:
            try:
                number = float(value)
            except (TypeError, ValueError):
                return default
            return min(max(number, low), high)

        config.radius_default = clamp(
            payload.get("radius_default", config.radius_default), 50, 1000, config.radius_default
        )
        config.cluster_dist = clamp(
            payload.get("cluster_dist", config.cluster_dist), 5, 200, config.cluster_dist
        )
        config.density_multiple = clamp(
            payload.get("density_multiple", config.density_multiple), 0.5, 5, config.density_multiple
        )
        config.bus_ratio = clamp(
            payload.get("bus_ratio", config.bus_ratio), 0.01, 1.0, config.bus_ratio
        )
        config.daily_ratio = clamp(
            payload.get("daily_ratio", config.daily_ratio), 0.01, 1.0, config.daily_ratio
        )
        self.db.commit()

        scope = session.scope()
        warnings = list(scope.get("warnings") or [])
        warnings = [w for w in warnings if "阈值已更新" not in w]
        warnings.append("阈值已更新并重算指标；POI 采集半径未重跑，空间点位沿用当前会话数据。")
        metrics = self._compute_and_tag(session, warnings)
        session.update_scope(metrics=metrics, warnings=warnings)
        self.db.commit()

        report = self.db.execute(
            select(AnalysisReport).where(AnalysisReport.session_id == session_id)
        ).scalars().first()
        if report is not None:
            content = self.build_report(session, metrics, report_id=report.report_id)
            self._upsert_report(session, content, metrics, report_id=report.report_id)
            self.db.commit()
        return {
            "threshold": config.to_dict(),
            "metrics": metrics,
            "segments": [seg.to_dict() for seg in session.segments],
        }

    def regenerate_report(self, session_id: str) -> AnalysisReport:
        session = self.db.get(Session, session_id)
        if session is None:
            raise HarnessError(f"会话不存在：{session_id}")
        scope = session.scope()
        metrics = scope.get("metrics")
        if not metrics:
            warnings = list(scope.get("warnings") or [])
            metrics = self._compute_and_tag(session, warnings)
            session.update_scope(metrics=metrics, warnings=warnings)
            self.db.commit()
        report_id = self._report_id_for(session)
        content = self.build_report(session, metrics, report_id=report_id)
        report = self._upsert_report(session, content, metrics, report_id=report_id)
        self.db.commit()
        return report

    # ==================================================================
    # 查询辅助
    # ==================================================================
    def _get_step(self, session: Session, step_no: int) -> AnalysisStep:
        for step in self.db.execute(
            select(AnalysisStep).where(
                AnalysisStep.session_id == session.session_id, AnalysisStep.step_no == step_no
            )
        ).scalars():
            return step
        raise HarnessError(f"缺少第{step_no}步记录，数据库不完整")

    def _calls(self, session_id: str) -> list[McpCallRecord]:
        return list(
            self.db.execute(
                select(McpCallRecord)
                .join(AnalysisStep, McpCallRecord.step_id == AnalysisStep.step_id)
                .where(AnalysisStep.session_id == session_id)
                .order_by(McpCallRecord.call_time)
            ).scalars()
        )

    def _count_calls(self, session_id: str) -> int:
        return len(self._calls(session_id))

    @staticmethod
    def _calls_by_tool(calls: list[McpCallRecord]) -> dict[str, dict[str, Any]]:
        stats: dict[str, dict[str, Any]] = {}
        for call in calls:
            item = stats.setdefault(
                call.tool_name, {"count": 0, "failed": 0, "cost_total": 0}
            )
            item["count"] += 1
            item["cost_total"] += int(call.cost_count or 0)
            if isinstance(call.raw_result, dict) and call.raw_result.get("error"):
                item["failed"] += 1
        return {
            tool: {
                "count": value["count"],
                "failed": value["failed"],
                "avg_cost_ms": round(value["cost_total"] / value["count"]) if value["count"] else 0,
            }
            for tool, value in stats.items()
        }

    @staticmethod
    def _poi_dict(poi: POI) -> dict[str, Any]:
        detail = poi.detail()
        return {
            "poi_id": poi.poi_id,
            "name": poi.name,
            "lng": poi.lng,
            "lat": poi.lat,
            "type": poi.type,
            "road": poi.road,
            "is_valid": poi.is_valid,
            "category": detail.get("category") or poi.category(),
            "subcategory": detail.get("subcategory") or "其他",
            "rating": detail.get("rating"),
            "cost": detail.get("cost"),
            "seg_id": poi.seg_id,
        }

    @staticmethod
    def _pct(value: Any) -> str:
        try:
            return f"{float(value) * 100:.1f}%"
        except (TypeError, ValueError):
            return "0.0%"

    @staticmethod
    def _street_short(street: str, city: str, district: str) -> str:
        text = street
        for token in (city, district, "街道", "办事处"):
            if token:
                text = text.replace(token, "")
        return text.strip() or street

    @staticmethod
    def _search_keyword(target: str) -> str:
        """把"精品咖啡"收敛成召回更好的"咖啡"，避免关键词过窄导致 0 结果。"""
        for key, aliases in sc.TARGET_ALIASES.items():
            if key in target:
                return key
        return target


# ======================================================================
# 后台执行入口（供 FastAPI 后台线程调用）
# ======================================================================
def start_session_async(session_id: str) -> bool:
    with _RUNNING_LOCK:
        if session_id in _RUNNING:
            raise AlreadyRunningError("该会话正在分析中")
        _RUNNING.add(session_id)

    def _job() -> None:
        try:
            with session_scope() as db:
                service = HarnessService(db)
                service.run(session_id)
        except Exception:  # noqa: BLE001 - 后台任务失败已落库，避免线程异常污染
            try:
                with session_scope() as db:
                    session = db.get(Session, session_id)
                    if session and session.status in {"running", "ready"}:
                        session.status = "failed"
                        session.update_scope(error="后台分析线程异常终止")
            except Exception:
                pass
        finally:
            with _RUNNING_LOCK:
                _RUNNING.discard(session_id)

    thread = threading.Thread(target=_job, name=f"harness-{session_id[:8]}", daemon=True)
    thread.start()
    return True


def recover_stale_runs() -> int:
    """服务重启后把仍处于 running 的会话标记为异常终止，避免前端永久转圈。"""
    count = 0
    with session_scope() as db:
        sessions = list(
            db.execute(select(Session).where(Session.status == "running")).scalars()
        )
        for session in sessions:
            session.status = "failed"
            session.update_scope(error="服务重启，分析运行被中断，请重新开始。")
            count += 1
    return count
