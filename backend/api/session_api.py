"""会话管理接口：创建、查询、启动、SSE 状态流、阈值调整、候选确认。"""
from __future__ import annotations

import json
import time
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session as OrmSession

from backend.db.database import SessionLocal, get_db
from backend.db.models import Session
from backend.service.harness_service import (
    AlreadyRunningError,
    HarnessService,
    start_session_async,
)
from backend.service.task_parser import parse_task

router = APIRouter(prefix="/api/session", tags=["session"])

TERMINAL_STATUSES = {"completed", "partial", "failed", "pending_confirm"}


class SessionCreate(BaseModel):
    city: str = Field(min_length=1, max_length=64, description="城市，如 贵阳市")
    street: str = Field(min_length=1, max_length=128, description="街区/街道，如 云岩区文昌阁街道电台街")
    target_category: str = Field(min_length=1, max_length=64, description="目标业态，如 精品咖啡")
    view: str = Field(default="治理", description="分析视角：治理 / 商业 / 经营")
    radius: float = Field(default=300, ge=100, le=1000, description="检索半径（米）")
    task_name: str = Field(default="", max_length=255, description="可选任务名")


class ThresholdUpdate(BaseModel):
    radius_default: Optional[float] = Field(default=None, ge=50, le=1000)
    cluster_dist: Optional[float] = Field(default=None, ge=5, le=200)
    density_multiple: Optional[float] = Field(default=None, ge=0.5, le=5)
    bus_ratio: Optional[float] = Field(default=None, ge=0.01, le=1)
    daily_ratio: Optional[float] = Field(default=None, ge=0.01, le=1)


class ConfirmAnchor(BaseModel):
    index: int = Field(ge=0, description="地理编码候选序号（从 0 开始）")


class ParseTaskRequest(BaseModel):
    text: str = Field(min_length=1, max_length=500, description="用户自然语言描述")


def _get_or_404(db: OrmSession, session_id: str) -> Session:
    session = db.get(Session, session_id)
    if session is None:
        raise HTTPException(status_code=404, detail=f"会话不存在：{session_id}")
    return session


@router.post("", summary="创建分析会话")
def create_session(payload: SessionCreate, db: OrmSession = Depends(get_db)) -> dict[str, Any]:
    service = HarnessService(db)
    try:
        session = service.create_session(
            city=payload.city,
            street=payload.street,
            target_category=payload.target_category,
            view=payload.view,
            radius=payload.radius,
            task_name=payload.task_name,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return session.to_dict(include_steps=True)


@router.get("", summary="最近会话列表")
def list_sessions(limit: int = 20, db: OrmSession = Depends(get_db)) -> dict[str, Any]:
    limit = min(max(limit, 1), 100)
    sessions = list(
        db.execute(select(Session).order_by(Session.create_time.desc()).limit(limit)).scalars()
    )
    return {"sessions": [item.to_dict() for item in sessions]}


@router.post("/parse-task", summary="对话模式：把一句话解析成分析参数")
def parse_task_input(payload: ParseTaskRequest) -> dict[str, Any]:
    return parse_task(payload.text)


@router.get("/{session_id}", summary="会话详情")
def get_session(session_id: str, db: OrmSession = Depends(get_db)) -> dict[str, Any]:
    return _get_or_404(db, session_id).to_dict(include_steps=True)


@router.post("/{session_id}/start", summary="启动六步流水线")
def start_session(session_id: str, db: OrmSession = Depends(get_db)) -> dict[str, Any]:
    session = _get_or_404(db, session_id)
    if session.status == "running":
        raise HTTPException(status_code=409, detail="该会话正在分析中")
    try:
        start_session_async(session_id)
    except AlreadyRunningError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"session_id": session_id, "status": "running"}


@router.post("/{session_id}/confirm", summary="多候选地理编码确认")
def confirm_anchor(
    session_id: str, payload: ConfirmAnchor, db: OrmSession = Depends(get_db)
) -> dict[str, Any]:
    service = HarnessService(db)
    try:
        session = service.confirm_anchor(session_id, payload.index)
        db.commit()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        start_session_async(session_id)
    except AlreadyRunningError:
        pass
    return session.to_dict(include_steps=True)


@router.post("/{session_id}/threshold", summary="修改阈值并秒级重算（不重跑 MCP）")
def update_threshold(
    session_id: str, payload: ThresholdUpdate, db: OrmSession = Depends(get_db)
) -> dict[str, Any]:
    _get_or_404(db, session_id)
    service = HarnessService(db)
    try:
        return service.update_thresholds(session_id, payload.model_dump(exclude_none=True))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _sse_payload(session: Session) -> str:
    data = {
        "type": "status",
        "session": session.to_dict(include_steps=True),
    }
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"


@router.get("/{session_id}/stream", summary="SSE：实时推送步骤状态与日志")
def stream_session(session_id: str) -> StreamingResponse:
    def event_generator():
        last_payload: Optional[str] = None
        last_beat = time.time()
        # 先确认会话存在
        with SessionLocal() as db:
            if db.get(Session, session_id) is None:
                yield f"data: {json.dumps({'type': 'error', 'detail': '会话不存在'}, ensure_ascii=False)}\n\n"
                return
        while True:
            with SessionLocal() as db:
                session = db.get(Session, session_id)
                if session is None:
                    yield f"data: {json.dumps({'type': 'error', 'detail': '会话被删除'}, ensure_ascii=False)}\n\n"
                    return
                payload = _sse_payload(session)
                status = session.status
            if payload != last_payload:
                yield payload
                last_payload = payload
            if status in TERMINAL_STATUSES:
                done = {
                    "type": "done",
                    "status": status,
                    "session_id": session_id,
                }
                yield f"data: {json.dumps(done, ensure_ascii=False)}\n\n"
                return
            if time.time() - last_beat > 15:
                yield ": ping\n\n"
                last_beat = time.time()
            time.sleep(0.8)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
