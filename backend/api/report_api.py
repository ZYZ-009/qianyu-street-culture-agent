"""报告接口：生成、读取、导出（Markdown / CSV / 证据包 JSON）。"""
from __future__ import annotations

import csv
import io
import json
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session as OrmSession

from backend.db.database import get_db
from backend.db.models import AnalysisReport, AnalysisStep, McpCallRecord, POI, Session, StreetSegment
from backend.service.harness_service import HarnessError, HarnessService

router = APIRouter(prefix="/api/session", tags=["report"])


def _get_or_404(db: OrmSession, session_id: str) -> Session:
    session = db.get(Session, session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"会话不存在：{session_id}")
    return session


def _latest_report(db: OrmSession, session_id: str) -> AnalysisReport | None:
    return db.execute(
        select(AnalysisReport)
        .where(AnalysisReport.session_id == session_id)
        .order_by(AnalysisReport.generate_time.desc())
    ).scalars().first()


@router.get("/{session_id}/report", summary="读取报告")
def get_report(session_id: str, db: OrmSession = Depends(get_db)) -> dict[str, Any]:
    session = _get_or_404(db, session_id)
    report = _latest_report(db, session_id)
    if report is None:
        raise HTTPException(
            status_code=404,
            detail=f"报告尚未生成（当前会话状态：{session.status}）。可先跑完第六步，或调用 POST 生成。",
        )
    return report.to_dict()


@router.post("/{session_id}/report", summary="重新生成报告（不重跑 MCP）")
def regenerate_report(session_id: str, db: OrmSession = Depends(get_db)) -> dict[str, Any]:
    _get_or_404(db, session_id)
    service = HarnessService(db)
    try:
        report = service.regenerate_report(session_id)
    except HarnessError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return report.to_dict()


def _build_export(db: OrmSession, session: Session, fmt: str) -> Response | JSONResponse:
    report = _latest_report(db, session.session_id)
    scope = session.scope()
    pois = list(
        db.execute(select(POI).where(POI.session_id == session.session_id)).scalars()
    )
    segments = list(
        db.execute(
            select(StreetSegment)
            .where(StreetSegment.session_id == session.session_id)
            .order_by(StreetSegment.seg_id)
        ).scalars()
    )
    calls = list(
        db.execute(
            select(McpCallRecord)
            .join(AnalysisStep, McpCallRecord.step_id == AnalysisStep.step_id)
            .where(AnalysisStep.session_id == session.session_id)
            .order_by(McpCallRecord.call_time)
        ).scalars()
    )
    stamp = datetime.now().strftime("%Y%m%d%H%M")
    short_id = session.session_id[:8]

    if fmt == "md":
        content = report.report_content if report else "# 报告尚未生成\n"
        return Response(
            content=content,
            media_type="text/markdown; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="qianyu-report-{short_id}-{stamp}.md"'
            },
        )

    if fmt == "csv":
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(
            [
                "poi_id",
                "name",
                "type",
                "category",
                "subcategory",
                "lng",
                "lat",
                "road",
                "is_valid",
                "seg_id",
                "address",
                "invalid_reason",
                "rating",
                "cost",
            ]
        )
        for poi in pois:
            detail = poi.detail()
            writer.writerow(
                [
                    poi.poi_id,
                    poi.name,
                    poi.type,
                    detail.get("category", ""),
                    detail.get("subcategory", ""),
                    poi.lng,
                    poi.lat,
                    poi.road,
                    poi.is_valid,
                    poi.seg_id,
                    detail.get("address", ""),
                    detail.get("invalid_reason") or "",
                    detail.get("rating", ""),
                    detail.get("cost", ""),
                ]
            )
        # UTF-8 BOM，保证 Excel 直接打开不乱码
        content = "\ufeff" + buffer.getvalue()
        return Response(
            content=content,
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="qianyu-pois-{short_id}-{stamp}.csv"'
            },
        )

    payload = {
        "export_version": "1.0",
        "exported_at": datetime.now().isoformat(),
        "session": session.to_dict(include_steps=True),
        "threshold": session.threshold_config.to_dict() if session.threshold_config else {},
        "metrics": scope.get("metrics"),
        "axis": scope.get("axis"),
        "calibration": scope.get("calibration"),
        "collection": scope.get("collection"),
        "warnings": scope.get("warnings") or [],
        "report": report.to_dict() if report else None,
        "segments": [seg.to_dict() for seg in segments],
        "pois": [poi.to_dict() for poi in pois],
        "mcp_calls": [call.to_dict(include_raw=True) for call in calls],
    }
    return JSONResponse(
        content=json.loads(json.dumps(payload, ensure_ascii=False, default=str)),
        headers={
            "Content-Disposition": f'attachment; filename="qianyu-evidence-{short_id}-{stamp}.json"'
        },
    )


@router.get("/{session_id}/export", summary="导出报告 / 点位 / 证据包", response_model=None)
def export_session(
    session_id: str,
    fmt: Literal["md", "csv", "json"] = Query(default="md"),
    db: OrmSession = Depends(get_db),
) -> Response | JSONResponse:
    session = _get_or_404(db, session_id)
    return _build_export(db, session, fmt)
