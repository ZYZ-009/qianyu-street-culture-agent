"""SQLAlchemy ORM 实体：严格对应 ER 图的 8 张数据表。

表名与 ER 图保持一致（大写），字段名与 ER 图一致。

    SESSION           会话       —— 一次分析 = 一个 session
    SKILL             技能规范   —— 存 skill.md 全文 + 版本，便于事后追溯
    ANALYSIS_STEP     分析步骤   —— 一 session 固定 6 条，记录状态流转
    THRESHOLD_CONFIG  阈值配置   —— 一 session 一条，存实际生效参数
    MCP_CALL_RECORD   MCP 调用   —— 证据链原料：入参、原始返回、耗时
    POI               点位       —— 清洗只打 is_valid 标记，不物理删除
    STREET_SEGMENT    街段       —— 存经纬度端点，前端才能画线
    ANALYSIS_REPORT   报告       —— evidence_ref 指向 POI/街段/调用记录

ER 连线的落地说明：
* `SESSION.skill_id` 与 `POI.seg_id` 是 ER 图两条连线（"加载一份 skill 规范"、
  "包含多个 POI 点位"）所必需的外键，其余字段与 ER 图逐一对应。
* `POI` 使用 (session_id, poi_id) 联合主键：poi_id 保持高德原始 POI ID，
  同时保证同一点位在不同会话中各自留存一份清洗结果，不互相覆盖。
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Optional

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def now_local() -> datetime:
    """统一使用本机时间（演示与报告里的时间戳可读性更好）。"""
    return datetime.now().replace(microsecond=0)


class Base(DeclarativeBase):
    pass


class Skill(Base):
    """SKILL —— 业务技能规范。"""

    __tablename__ = "SKILL"

    skill_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    skill_name: Mapped[str] = mapped_column(String(128), nullable=False)
    skill_content: Mapped[str] = mapped_column(Text, nullable=False)
    update_time: Mapped[datetime] = mapped_column(DateTime, default=now_local, nullable=False)

    sessions: Mapped[list["Session"]] = relationship(back_populates="skill")

    def to_dict(self, with_content: bool = False) -> dict[str, Any]:
        data = {
            "skill_id": self.skill_id,
            "skill_name": self.skill_name,
            "update_time": self.update_time.isoformat() if self.update_time else None,
            "content_hash": Skill.hash_content(self.skill_content),
            "content_length": len(self.skill_content or ""),
        }
        if with_content:
            data["skill_content"] = self.skill_content
        return data

    @staticmethod
    def hash_content(content: str) -> str:
        import hashlib

        return hashlib.sha256((content or "").encode("utf-8")).hexdigest()[:16]


class Session(Base):
    """SESSION —— 会话。target_scope 存 JSON 文本：分析范围 + 运行期派生信息。"""

    __tablename__ = "SESSION"

    session_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    create_time: Mapped[datetime] = mapped_column(DateTime, default=now_local, nullable=False)
    task_name: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="ready", index=True)
    target_scope: Mapped[str] = mapped_column(String(8192), nullable=False, default="{}")
    skill_id: Mapped[Optional[str]] = mapped_column(
        String(36), ForeignKey("SKILL.skill_id", ondelete="SET NULL"), nullable=True
    )

    skill: Mapped[Optional["Skill"]] = relationship(back_populates="sessions")
    steps: Mapped[list["AnalysisStep"]] = relationship(
        back_populates="session",
        cascade="all, delete-orphan",
        order_by="AnalysisStep.step_no",
    )
    threshold_config: Mapped[Optional["ThresholdConfig"]] = relationship(
        back_populates="session", cascade="all, delete-orphan", uselist=False
    )
    pois: Mapped[list["POI"]] = relationship(
        back_populates="session", cascade="all, delete-orphan"
    )
    segments: Mapped[list["StreetSegment"]] = relationship(
        back_populates="session", cascade="all, delete-orphan"
    )
    reports: Mapped[list["AnalysisReport"]] = relationship(
        back_populates="session", cascade="all, delete-orphan"
    )

    # ---- target_scope 读写 ----
    def scope(self) -> dict[str, Any]:
        try:
            data = json.loads(self.target_scope or "{}")
            return data if isinstance(data, dict) else {}
        except (TypeError, ValueError):
            return {}

    def update_scope(self, **kwargs: Any) -> dict[str, Any]:
        data = self.scope()
        data.update(kwargs)
        self.target_scope = json.dumps(data, ensure_ascii=False)
        return data

    def to_dict(self, include_steps: bool = False) -> dict[str, Any]:
        scope = self.scope()
        data = {
            "session_id": self.session_id,
            "create_time": self.create_time.isoformat() if self.create_time else None,
            "task_name": self.task_name,
            "status": self.status,
            "target_scope": scope,
            "skill_id": self.skill_id,
            "skill": self.skill.to_dict() if self.skill else None,
        }
        if include_steps:
            data["steps"] = [step.to_dict() for step in sorted(self.steps, key=lambda s: s.step_no)]
        return data


class AnalysisStep(Base):
    """ANALYSIS_STEP —— 六步流水线的每一步状态。"""

    __tablename__ = "ANALYSIS_STEP"
    __table_args__ = (UniqueConstraint("session_id", "step_no", name="uq_step_session_no"),)

    step_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("SESSION.session_id", ondelete="CASCADE"), nullable=False, index=True
    )
    step_no: Mapped[int] = mapped_column(Integer, nullable=False)
    step_name: Mapped[str] = mapped_column(String(64), nullable=False)
    step_start: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    step_end: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    # 待执行 / 执行中 / 成功 / 失败 / 部分完成
    step_state: Mapped[str] = mapped_column(String(16), nullable=False, default="待执行")

    session: Mapped["Session"] = relationship(back_populates="steps")
    calls: Mapped[list["McpCallRecord"]] = relationship(
        back_populates="step", cascade="all, delete-orphan"
    )

    def to_dict(self) -> dict[str, Any]:
        duration = None
        if self.step_start and self.step_end:
            duration = round((self.step_end - self.step_start).total_seconds(), 2)
        return {
            "step_id": self.step_id,
            "session_id": self.session_id,
            "step_no": self.step_no,
            "step_name": self.step_name,
            "step_state": self.step_state,
            "step_start": self.step_start.isoformat() if self.step_start else None,
            "step_end": self.step_end.isoformat() if self.step_end else None,
            "duration_sec": duration,
        }


class ThresholdConfig(Base):
    """THRESHOLD_CONFIG —— 一 session 一套实际生效阈值。"""

    __tablename__ = "THRESHOLD_CONFIG"

    cfg_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("SESSION.session_id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )
    radius_default: Mapped[float] = mapped_column(Float, nullable=False, default=300.0)
    cluster_dist: Mapped[float] = mapped_column(Float, nullable=False, default=20.0)
    density_multiple: Mapped[float] = mapped_column(Float, nullable=False, default=1.5)
    bus_ratio: Mapped[float] = mapped_column(Float, nullable=False, default=0.30)
    daily_ratio: Mapped[float] = mapped_column(Float, nullable=False, default=0.15)

    session: Mapped["Session"] = relationship(back_populates="threshold_config")

    def to_dict(self) -> dict[str, float]:
        return {
            "radius_default": self.radius_default,
            "cluster_dist": self.cluster_dist,
            "density_multiple": self.density_multiple,
            "bus_ratio": self.bus_ratio,
            "daily_ratio": self.daily_ratio,
        }


class McpCallRecord(Base):
    """MCP_CALL_RECORD —— 每次 MCP 调用的原始留痕（证据链核心）。"""

    __tablename__ = "MCP_CALL_RECORD"

    call_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    step_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("ANALYSIS_STEP.step_id", ondelete="CASCADE"), nullable=False, index=True
    )
    tool_name: Mapped[str] = mapped_column(String(64), nullable=False)
    input_params: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    raw_result: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    call_time: Mapped[datetime] = mapped_column(DateTime, default=now_local, nullable=False)
    cost_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    step: Mapped["AnalysisStep"] = relationship(back_populates="calls")

    def to_dict(self, include_raw: bool = False) -> dict[str, Any]:
        data = {
            "call_id": self.call_id,
            "step_id": self.step_id,
            "step_no": self.step.step_no if self.step else None,
            "tool_name": self.tool_name,
            "input_params": self.input_params,
            "call_time": self.call_time.isoformat() if self.call_time else None,
            "cost_count": self.cost_count,
            "duration_ms": self.cost_count,
            "ok": not (isinstance(self.raw_result, dict) and self.raw_result.get("error")),
        }
        if include_raw:
            data["raw_result"] = self.raw_result
        return data


class POI(Base):
    """POI —— 高德 POI。清洗只打 is_valid 标记，保留全量以便说明剔除口径。"""

    __tablename__ = "POI"

    session_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("SESSION.session_id", ondelete="CASCADE"), primary_key=True
    )
    poi_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    type: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    lng: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    lat: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    road: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    # 清洗结果：None=未清洗；True=有效；False=剔除
    is_valid: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    poi_detail: Mapped[Optional[str]] = mapped_column(String(4096), nullable=True)
    seg_id: Mapped[Optional[str]] = mapped_column(
        String(48), ForeignKey("STREET_SEGMENT.seg_id", ondelete="SET NULL"), nullable=True
    )

    session: Mapped["Session"] = relationship(back_populates="pois")
    segment: Mapped[Optional["StreetSegment"]] = relationship(back_populates="pois")

    def detail(self) -> dict[str, Any]:
        try:
            data = json.loads(self.poi_detail or "{}")
            return data if isinstance(data, dict) else {}
        except (TypeError, ValueError):
            return {}

    def category(self) -> str:
        return str(self.detail().get("category") or "其他")

    def to_dict(self) -> dict[str, Any]:
        detail = self.detail()
        return {
            "poi_id": self.poi_id,
            "session_id": self.session_id,
            "name": self.name,
            "type": self.type,
            "lng": self.lng,
            "lat": self.lat,
            "road": self.road,
            "is_valid": self.is_valid,
            "seg_id": self.seg_id,
            "category": detail.get("category", "其他"),
            "typecode": detail.get("typecode"),
            "address": detail.get("address"),
            "invalid_reason": detail.get("invalid_reason"),
            "rating": detail.get("rating"),
            "cost": detail.get("cost"),
            "source": detail.get("source"),
            "photo": detail.get("photo"),
        }

    def to_geojson(self) -> dict[str, Any]:
        data = self.to_dict()
        return {
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [self.lng, self.lat]},
            "properties": {
                key: data[key]
                for key in (
                    "poi_id",
                    "name",
                    "type",
                    "category",
                    "road",
                    "is_valid",
                    "seg_id",
                    "invalid_reason",
                    "rating",
                    "cost",
                    "address",
                )
            },
        }


class StreetSegment(Base):
    """STREET_SEGMENT —— 街段。必须存端点坐标，前端才能按 tag 上色画线。"""

    __tablename__ = "STREET_SEGMENT"

    seg_id: Mapped[str] = mapped_column(String(48), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("SESSION.session_id", ondelete="CASCADE"), nullable=False, index=True
    )
    start_lng: Mapped[float] = mapped_column(Float, nullable=False)
    start_lat: Mapped[float] = mapped_column(Float, nullable=False)
    end_lng: Mapped[float] = mapped_column(Float, nullable=False)
    end_lat: Mapped[float] = mapped_column(Float, nullable=False)
    length: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    # 限制段 / 可控段 / 引导段 / 待评估
    seg_tag: Mapped[str] = mapped_column(String(16), nullable=False, default="待评估")
    density: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    avg_gap: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)

    session: Mapped["Session"] = relationship(back_populates="segments")
    pois: Mapped[list["POI"]] = relationship(back_populates="segment")

    def to_dict(self) -> dict[str, Any]:
        return {
            "seg_id": self.seg_id,
            "session_id": self.session_id,
            "start": {"lng": self.start_lng, "lat": self.start_lat},
            "end": {"lng": self.end_lng, "lat": self.end_lat},
            "length": round(self.length, 1),
            "seg_tag": self.seg_tag,
            "density": round(self.density, 2),
            "avg_gap": round(self.avg_gap, 1),
            "count": len(self.pois),
        }


class AnalysisReport(Base):
    """ANALYSIS_REPORT —— 报告正文 + 证据索引。"""

    __tablename__ = "ANALYSIS_REPORT"

    report_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("SESSION.session_id", ondelete="CASCADE"), nullable=False, index=True
    )
    report_content: Mapped[str] = mapped_column(Text, nullable=False)
    evidence_ref: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    generate_time: Mapped[datetime] = mapped_column(DateTime, default=now_local, nullable=False)

    session: Mapped["Session"] = relationship(back_populates="reports")

    def to_dict(self, include_content: bool = True) -> dict[str, Any]:
        data = {
            "report_id": self.report_id,
            "session_id": self.session_id,
            "generate_time": self.generate_time.isoformat() if self.generate_time else None,
            "evidence_ref": self.evidence_ref or {},
        }
        if include_content:
            data["report_content"] = self.report_content
        return data
