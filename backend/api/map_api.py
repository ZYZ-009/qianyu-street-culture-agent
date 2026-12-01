"""地图底图代理：用服务端 Web 服务 Key 请求高德静态地图。

为什么要代理：
* 前端直接请求高德静态地图，需要把 Web 服务 Key 暴露在浏览器地址里；
* 本项目只有 Web 服务 Key，没有 JSAPI Key，无法用 JSAPI 交互地图；
* 由后端代理后，前端只请求同源 `/api/map/staticmap`，Key 留在服务器环境变量中，
  页面无需手动填写 Key 也能看到真实高德底图。

代理只做参数校验 + 固定上游域名 + 结果缓存，不接受任意 URL，避免 SSRF。
"""
from __future__ import annotations

import re
import threading
from collections import OrderedDict
from typing import Optional

import httpx
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import Response

from backend.config import settings

router = APIRouter(prefix="/api/map", tags=["map"])

AMAP_STATIC_URL = "https://restapi.amap.com/v3/staticmap"
LOCATION_PATTERN = re.compile(r"^-?\d{1,3}(?:\.\d{1,8})?,-?\d{1,2}(?:\.\d{1,8})?$")
SIZE_PATTERN = re.compile(r"^(\d{2,4})\*(\d{2,4})$")

_CACHE: "OrderedDict[str, tuple[bytes, str]]" = OrderedDict()
_CACHE_LOCK = threading.Lock()
_CACHE_MAX = 48


def _cache_get(key: str) -> Optional[tuple[bytes, str]]:
    with _CACHE_LOCK:
        item = _CACHE.get(key)
        if item is None:
            return None
        _CACHE.move_to_end(key)
        return item


def _cache_put(key: str, content: bytes, media_type: str) -> None:
    with _CACHE_LOCK:
        _CACHE[key] = (content, media_type)
        _CACHE.move_to_end(key)
        while len(_CACHE) > _CACHE_MAX:
            _CACHE.popitem(last=False)


@router.get("/staticmap", summary="高德静态底图代理（服务端 Key）", response_model=None)
def static_map(
    location: str = Query(..., description="中心点：经度,纬度"),
    zoom: int = Query(default=16, ge=3, le=17),
    size: str = Query(default="750*500", description="图片尺寸，宽*高"),
    scale: int = Query(default=2, ge=1, le=2),
) -> Response:
    if not LOCATION_PATTERN.match(location.strip()):
        raise HTTPException(status_code=400, detail="location 必须为 '经度,纬度'，例如 106.7147,26.5814")
    match = SIZE_PATTERN.match(size.strip())
    if not match:
        raise HTTPException(status_code=400, detail="size 必须为 '宽*高'，例如 750*500")
    width, height = int(match.group(1)), int(match.group(2))
    if width > 1024 or height > 1024:
        raise HTTPException(status_code=400, detail="size 单边不得超过 1024")

    if not settings.amap_mcp_key:
        raise HTTPException(
            status_code=503,
            detail="未配置 AMAP_MCP_KEY，无法提供服务端静态底图；请在 .env 中填写高德 Web 服务 Key。",
        )

    cache_key = f"{location.strip()}|{zoom}|{width}x{height}|{scale}"
    cached = _cache_get(cache_key)
    if cached is not None:
        content, media_type = cached
        return Response(
            content=content,
            media_type=media_type,
            headers={"Cache-Control": "public, max-age=3600", "X-Map-Source": "amap-static-cache"},
        )

    params = {
        "location": location.strip(),
        "zoom": str(zoom),
        "size": f"{width}*{height}",
        "scale": str(scale),
        "key": settings.amap_mcp_key,
    }
    try:
        with httpx.Client(timeout=15.0, follow_redirects=True) as client:
            upstream = client.get(AMAP_STATIC_URL, params=params)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"高德静态地图请求失败：{exc}") from exc

    media_type = upstream.headers.get("content-type", "")
    if upstream.status_code != 200 or "image" not in media_type:
        detail = upstream.text[:200] if upstream.text else f"HTTP {upstream.status_code}"
        raise HTTPException(status_code=502, detail=f"高德静态地图返回异常：{detail}")

    _cache_put(cache_key, upstream.content, media_type)
    return Response(
        content=upstream.content,
        media_type=media_type,
        headers={"Cache-Control": "public, max-age=3600", "X-Map-Source": "amap-static"},
    )
