"""步骤状态与空间结果查询接口。

对应前端的三块数据：六步时间线、地图图层（POI / 街段）、证据链（MCP 调用）。
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session as OrmSession

from backend.db.database import get_db
from backend.db.models import AnalysisStep, McpCallRecord, POI, Session, StreetSegment

router = APIRouter(prefix="/api/session", tags=["step"])


def _get_or_404(db: OrmSession, session_id: str) -> Session:
    session = db.get(Session, session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"会话不存在：{session_id}")
    return session


@router.get("/{session_id}/steps", summary="六步状态列表")
def list_steps(session_id: str, db: OrmSession = Depends(get_db)) -> dict[str, Any]:
    session = _get_or_404(db, session_id)
    steps = list(
        db.execute(
            select(AnalysisStep)
            .where(AnalysisStep.session_id == session_id)
            .order_by(AnalysisStep.step_no)
        ).scalars()
    )
    return {"session_id": session_id, "status": session.status, "steps": [s.to_dict() for s in steps]}


@router.get("/{session_id}/steps/{step_no}", summary="单步详情")
def get_step(session_id: str, step_no: int, db: OrmSession = Depends(get_db)) -> dict[str, Any]:
    _get_or_404(db, session_id)
    step = db.execute(
        select(AnalysisStep).where(
            AnalysisStep.session_id == session_id, AnalysisStep.step_no == step_no
        )
    ).scalars().first()
    if step is None:
        raise HTTPException(status_code=404, detail=f"第 {step_no} 步不存在")
    calls = list(
        db.execute(
            select(McpCallRecord)
            .where(McpCallRecord.step_id == step.step_id)
            .order_by(McpCallRecord.call_time)
        ).scalars()
    )
    return {"step": step.to_dict(), "calls": [c.to_dict() for c in calls]}


@router.get("/{session_id}/calls", summary="MCP 调用记录（证据链）")
def list_calls(
    session_id: str,
    include_raw: bool = Query(default=False, description="是否返回原始 JSON"),
    limit: int = Query(default=200, ge=1, le=1000),
    db: OrmSession = Depends(get_db),
) -> dict[str, Any]:
    _get_or_404(db, session_id)
    calls = list(
        db.execute(
            select(McpCallRecord)
            .join(AnalysisStep, McpCallRecord.step_id == AnalysisStep.step_id)
            .where(AnalysisStep.session_id == session_id)
            .order_by(McpCallRecord.call_time)
            .limit(limit)
        ).scalars()
    )
    return {"session_id": session_id, "calls": [c.to_dict(include_raw=include_raw) for c in calls]}


@router.get("/{session_id}/pois", summary="POI 图层（GeoJSON）")
def list_pois(
    session_id: str,
    valid_only: bool = Query(default=False),
    db: OrmSession = Depends(get_db),
) -> dict[str, Any]:
    session = _get_or_404(db, session_id)
    query = select(POI).where(POI.session_id == session_id)
    if valid_only:
        query = query.where(POI.is_valid.is_(True))
    pois = list(db.execute(query).scalars())
    features = [poi.to_geojson() for poi in pois if poi.lng is not None and poi.lat is not None]
    counts = {
        "total": len(pois),
        "valid": sum(1 for poi in pois if poi.is_valid is True),
        "invalid": sum(1 for poi in pois if poi.is_valid is False),
        "pending": sum(1 for poi in pois if poi.is_valid is None),
    }
    return {
        "type": "FeatureCollection",
        "session_id": session_id,
        "status": session.status,
        "counts": counts,
        "features": features,
    }


@router.get("/{session_id}/segments", summary="街段图层（含三色标签）")
def list_segments(session_id: str, db: OrmSession = Depends(get_db)) -> dict[str, Any]:
    session = _get_or_404(db, session_id)
    models = list(
        db.execute(
            select(StreetSegment)
            .where(StreetSegment.session_id == session_id)
            .order_by(StreetSegment.seg_id)
        ).scalars()
    )
    pois = list(
        db.execute(select(POI).where(POI.session_id == session_id, POI.is_valid.is_(True))).scalars()
    )
    stats: dict[str, dict[str, int]] = defaultdict(lambda: {"count": 0, "target": 0, "daily": 0})
    for poi in pois:
        if not poi.seg_id:
            continue
        stats[poi.seg_id]["count"] += 1
        category = poi.category()
        if category == "目标业态":
            stats[poi.seg_id]["target"] += 1
        elif category == "日常业态":
            stats[poi.seg_id]["daily"] += 1

    metrics = session.scope().get("metrics") or {}
    by_id = {item.get("seg_id"): item for item in metrics.get("segments") or []}
    segments: list[dict[str, Any]] = []
    for model in models:
        data = model.to_dict()
        stat = stats[model.seg_id]
        data.update(
            {
                "count": stat["count"],
                "target_count": stat["target"],
                "daily_count": stat["daily"],
                "target_ratio": round(stat["target"] / stat["count"], 4) if stat["count"] else 0.0,
                "density_vs_mean": by_id.get(model.seg_id, {}).get("density_vs_mean"),
            }
        )
        segments.append(data)

    tags = {"限制段": 0, "可控段": 0, "引导段": 0, "待评估": 0}
    for seg in segments:
        tags[seg["seg_tag"]] = tags.get(seg["seg_tag"], 0) + 1
    return {
        "session_id": session_id,
        "status": session.status,
        "axis": session.scope().get("axis"),
        "tag_counts": tags,
        "segments": segments,
    }


@router.get("/{session_id}/metrics", summary="结构指标")
def get_metrics(session_id: str, db: OrmSession = Depends(get_db)) -> dict[str, Any]:
    session = _get_or_404(db, session_id)
    scope = session.scope()
    metrics = scope.get("metrics")
    threshold = session.threshold_config.to_dict() if session.threshold_config else {}
    if metrics is None:
        return {
            "session_id": session_id,
            "status": session.status,
            "metrics": None,
            "threshold": threshold,
            "message": "指标尚未生成：请先跑完第五步，或调用阈值重算接口。",
        }
    return {
        "session_id": session_id,
        "status": session.status,
        "metrics": metrics,
        "threshold": threshold,
        "warnings": scope.get("warnings") or [],
    }
