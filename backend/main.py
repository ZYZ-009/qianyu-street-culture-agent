"""FastAPI 入口：挂载全部路由、初始化 8 张表、托管前端静态页面。

启动方式（必须在仓库根目录执行，模块路径是 backend.*）：

    uvicorn backend.main:app --reload --port 8000

打开 http://127.0.0.1:8000/ 即前端页面；
接口文档 http://127.0.0.1:8000/docs。
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select, text
from sqlalchemy.orm import Session as OrmSession

from backend.api import map_api, report_api, session_api, step_api
from backend.config import DEFAULT_THRESHOLDS, FRONTEND_DIR, settings
from backend.db.database import SessionLocal, get_db, init_db, session_scope
from backend.db.models import Skill
from backend.mcp_gateway.mcp_client import LOGICAL_TOOLS, STEP_ALLOWED_TOOLS
from backend.service.harness_service import (
    STEP_DEFINITIONS,
    HarnessService,
    recover_stale_runs,
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    with session_scope() as db:
        HarnessService(db).ensure_active_skill()
    try:
        recover_stale_runs()
    except Exception:  # noqa: BLE001 - 恢复失败不应阻止服务启动
        pass
    yield


app = FastAPI(
    title="千舆 · 持久性文旅街区空间治理智能体",
    description=(
        "严格六步流水线的街区业态健康度评估 Agent：定位锚定 → 业态采集 → 数据清洗 → "
        "空间分段 → 指标计算 → 报告生成。对接高德 / 千舆 MCP，空间计算全部由后端完成，"
        "结论附可追溯证据链。"
    ),
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(session_api.router)
app.include_router(step_api.router)
app.include_router(report_api.router)
app.include_router(map_api.router)


@app.get("/api/health", tags=["meta"], summary="健康检查")
def health(db: OrmSession = Depends(get_db)) -> dict[str, Any]:
    db_ok = True
    try:
        db.execute(text("SELECT 1"))
    except Exception:  # noqa: BLE001
        db_ok = False
    skill = db.execute(select(Skill).order_by(Skill.update_time.desc())).scalars().first()
    return {
        "status": "ok" if db_ok else "degraded",
        "database": "ok" if db_ok else "error",
        "mcp_configured": bool(settings.amap_mcp_key),
        "mcp_endpoint": settings.amap_mcp_url,
        "skill": skill.to_dict() if skill else None,
        "version": app.version,
    }


@app.get("/api/config", tags=["meta"], summary="前端可用的默认配置")
def public_config(db: OrmSession = Depends(get_db)) -> dict[str, Any]:
    skill = db.execute(select(Skill).order_by(Skill.update_time.desc())).scalars().first()
    return {
        "default_thresholds": DEFAULT_THRESHOLDS,
        "limits": {
            "radius_min": 100,
            "radius_max": 1000,
            "segment_length": settings.segment_length,
            "gap_break": settings.gap_break,
            "detail_per_step": settings.mcp_max_detail_per_step,
            "calls_per_step": settings.mcp_max_calls_per_step,
            "calls_total": settings.mcp_max_total_calls,
        },
        "views": ["治理", "商业", "经营"],
        "target_presets": ["精品咖啡", "茶饮", "民宿", "手作", "餐饮", "烘焙"],
        "tools": {key: value for key, value in LOGICAL_TOOLS.items()},
        "step_tools": {str(key): sorted(value) for key, value in STEP_ALLOWED_TOOLS.items()},
        "map": {
            "static_proxy": bool(settings.amap_mcp_key),
            "static_endpoint": "/api/map/staticmap",
            "note": "Web 服务 Key 由后端代理，前端无需填写即可显示高德静态底图；JSAPI 交互地图仍需在页面设置中填 Key。",
        },
        "steps": [
            {
                "step_no": item["step_no"],
                "step_name": item["step_name"],
                "goal": item["goal"],
                "allowed_tools": item["allowed_tools"],
                "completion": item["completion"],
            }
            for item in STEP_DEFINITIONS
        ],
        "skill": skill.to_dict() if skill else None,
        "mcp_configured": bool(settings.amap_mcp_key),
    }


@app.get("/api", tags=["meta"], include_in_schema=False)
def api_index() -> JSONResponse:
    return JSONResponse(
        {
            "name": "qianyu-street-culture-agent",
            "docs": "/docs",
            "health": "/api/health",
            "frontend": "/",
        }
    )


# 前端静态页面（最后挂载，避免吞掉 /api 路由）
if FRONTEND_DIR.exists():
    app.mount("/", StaticFiles(directory=str(FRONTEND_DIR), html=True), name="frontend")
