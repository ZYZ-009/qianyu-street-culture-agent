"""MCP 网关：千舆 / 高德空间能力的唯一出口。

模型的每一次空间工具调用都必须经过这里，网关负责五件事：

1. 参数校验：半径上限、坐标格式、关键词非空；不合法不消耗配额。
2. 状态白名单：当前处于第几步，只放行该步允许的工具，越权直接拒绝。
3. 限流：单步总次数、单工具次数、单会话总次数，防止跑飞与配额失控。
4. 转发与降级：超时 / 5xx 重试一次，仍失败则抛出可降级的异常。
5. 落库：每次调用写 MCP_CALL_RECORD（工具名、入参、原始返回、耗时），
   这是分析报告"证据链"的原料。

对外暴露的业务动作与真实 MCP 工具名的映射见 `LOGICAL_TOOLS`，
换 MCP 服务端时只需改映射，不动上层流程。
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from typing import Any, Optional

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session as OrmSession

from backend.config import settings
from backend.db.models import AnalysisStep, McpCallRecord

# 业务动作 -> 真实 MCP 工具名
LOGICAL_TOOLS: dict[str, str] = {
    "geo": "maps_geo",
    "regeocode": "maps_regeocode",
    "nearby": "maps_around_search",
    "text": "maps_text_search",
    "detail": "maps_search_detail",
    "distance": "maps_distance",
    "walking": "maps_direction_walking",
}

# 六步状态机的工具白名单：状态决定"允许调什么"
STEP_ALLOWED_TOOLS: dict[int, set[str]] = {
    1: {"geo", "regeocode"},
    2: {"nearby", "text"},
    3: {"regeocode", "detail"},
    4: {"distance", "walking"},
    5: set(),
    6: set(),
}

STEP_NAMES: dict[int, str] = {
    1: "第一步 · 定位锚定",
    2: "第二步 · 业态采集",
    3: "第三步 · 数据清洗",
    4: "第四步 · 空间分段",
    5: "第五步 · 指标计算",
    6: "第六步 · 报告生成",
}


class McpGatewayError(RuntimeError):
    """网关异常基类。"""

    phase = "gateway"
    retryable = False


class ToolNotAllowedError(McpGatewayError):
    phase = "whitelist"


class ParamInvalidError(McpGatewayError):
    phase = "validation"


class RateLimitError(McpGatewayError):
    phase = "ratelimit"


class McpCallError(McpGatewayError):
    phase = "call"
    retryable = True


class McpConfigError(McpGatewayError):
    phase = "config"


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


class McpGateway:
    """一个有状态的 MCP 客户端，一个分析会话复用一个实例。"""

    def __init__(self, db: OrmSession, session_id: str) -> None:
        self.db = db
        self.session_id = session_id
        self._client: Optional[httpx.Client] = None
        self._client_lock = threading.Lock()
        self._mcp_session_id: Optional[str] = None
        self._initialized = False
        self._init_lock = threading.Lock()
        self._rpc_id = 0
        self._pace_lock = threading.Lock()
        self._last_call_ts = 0.0

    # ------------------------------------------------------------------
    # HTTP / JSON-RPC 基础设施
    # ------------------------------------------------------------------
    @property
    def endpoint(self) -> str:
        base = settings.amap_mcp_url
        if "key=" in base or not settings.amap_mcp_key:
            return base
        sep = "&" if "?" in base else "?"
        return f"{base}{sep}key={settings.amap_mcp_key}"

    def _get_client(self) -> httpx.Client:
        if self._client is None:
            with self._client_lock:
                if self._client is None:
                    if not settings.amap_mcp_key:
                        raise McpConfigError(
                            "未配置 AMAP_MCP_KEY：请复制 .env.example 为 .env 并填入高德 Web 服务 Key。"
                        )
                    self._client = httpx.Client(
                        timeout=httpx.Timeout(settings.mcp_timeout),
                        verify=settings.mcp_verify_ssl,
                        follow_redirects=True,
                        headers={
                            "Accept": "application/json, text/event-stream",
                            "Content-Type": "application/json",
                            "User-Agent": "qianyu-street-culture-agent/1.0",
                        },
                    )
        return self._client

    def close(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            finally:
                self._client = None

    def __enter__(self) -> "McpGateway":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def _next_id(self) -> int:
        self._rpc_id += 1
        return self._rpc_id

    def _headers(self) -> dict[str, str]:
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        if self._mcp_session_id:
            headers["Mcp-Session-Id"] = self._mcp_session_id
        return headers

    @staticmethod
    def _parse_body(response: httpx.Response) -> Optional[dict[str, Any]]:
        content_type = response.headers.get("content-type", "")
        text = response.text or ""
        if not text.strip():
            return None
        if "text/event-stream" in content_type:
            # Streamable HTTP 可能用 SSE 回包：取最后一个 data: 事件
            payloads: list[dict[str, Any]] = []
            for line in text.splitlines():
                line = line.strip()
                if not line.startswith("data:"):
                    continue
                chunk = line[len("data:"):].strip()
                if not chunk or chunk == "[DONE]":
                    continue
                try:
                    payloads.append(json.loads(chunk))
                except ValueError:
                    continue
            return payloads[-1] if payloads else None
        try:
            return json.loads(text)
        except ValueError as exc:
            raise McpCallError(f"MCP 返回非法 JSON：{text[:200]}") from exc

    def _rpc(self, payload: dict[str, Any], retries: Optional[int] = None) -> Optional[dict[str, Any]]:
        """发送一次 JSON-RPC 请求，带有限重试。"""
        client = self._get_client()
        attempts = (settings.mcp_max_retry if retries is None else retries) + 1
        last_error: Optional[Exception] = None
        for attempt in range(attempts):
            try:
                response = client.post(self.endpoint, json=payload, headers=self._headers())
                if response.status_code >= 500:
                    raise McpCallError(f"MCP 服务端 HTTP {response.status_code}")
                if response.status_code >= 400:
                    raise McpCallError(
                        f"MCP 请求被拒绝（HTTP {response.status_code}）：{response.text[:200]}"
                    )
                sid = response.headers.get("Mcp-Session-Id") or response.headers.get("mcp-session-id")
                if sid:
                    self._mcp_session_id = sid
                body = self._parse_body(response)
                if body is None:
                    return None
                if "error" in body:
                    err = body.get("error") or {}
                    raise McpCallError(
                        f"MCP 返回错误：{err.get('message') or err}（code={err.get('code')}）"
                    )
                return body
            except (httpx.HTTPError, McpCallError) as exc:
                last_error = exc
                if attempt < attempts - 1:
                    time.sleep(0.6)
                    continue
                raise McpCallError(str(exc)) from exc
        raise McpCallError(str(last_error) if last_error else "MCP 调用失败")

    def _ensure_initialized(self) -> None:
        if self._initialized:
            return
        with self._init_lock:
            if self._initialized:
                return
            body = self._rpc(
                {
                    "jsonrpc": "2.0",
                    "id": self._next_id(),
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "qianyu-street-culture-agent", "version": "1.0.0"},
                    },
                }
            )
            if not body or "result" not in body:
                raise McpCallError("MCP 初始化失败：未返回 result")
            # 协议要求的 initialized 通知；部分服务端不支持，失败不阻断
            try:
                self._rpc(
                    {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
                    retries=0,
                )
            except McpGatewayError:
                pass
            self._initialized = True

    # ------------------------------------------------------------------
    # 校验与限流
    # ------------------------------------------------------------------
    @staticmethod
    def _parse_location(value: Any, field: str = "location") -> tuple[float, float]:
        if not isinstance(value, str) or "," not in value:
            raise ParamInvalidError(f"{field} 必须为 '经度,纬度' 字符串，收到：{value!r}")
        parts = value.split(",")
        if len(parts) != 2:
            raise ParamInvalidError(f"{field} 必须为 '经度,纬度' 字符串，收到：{value!r}")
        try:
            lng, lat = float(parts[0]), float(parts[1])
        except ValueError as exc:
            raise ParamInvalidError(f"{field} 经纬度不是数字：{value!r}") from exc
        if not (-180 <= lng <= 180 and -90 <= lat <= 90):
            raise ParamInvalidError(f"{field} 经纬度超出范围：{value!r}")
        return lng, lat

    def _validate_params(self, tool: str, params: dict[str, Any]) -> dict[str, Any]:
        """返回可能被改写后的参数（例如半径超限被压到 1000m）。"""
        params = dict(params or {})
        if tool == "geo":
            if not str(params.get("address", "")).strip():
                raise ParamInvalidError("maps_geo 的 address 不能为空")
            params["address"] = str(params["address"]).strip()
        elif tool == "regeocode":
            self._parse_location(params.get("location"), "location")
        elif tool == "nearby":
            if not str(params.get("keywords", "")).strip():
                raise ParamInvalidError("maps_around_search 的 keywords 不能为空")
            self._parse_location(params.get("location"), "location")
            raw_radius = params.get("radius", settings.default_radius)
            if isinstance(raw_radius, str):
                raw_radius = raw_radius.strip() or settings.default_radius
            if not _is_number(raw_radius) and not str(raw_radius).replace(".", "", 1).isdigit():
                raise ParamInvalidError(f"radius 必须为数字，收到：{raw_radius!r}")
            radius = float(raw_radius)
            if radius <= 0:
                raise ParamInvalidError("radius 必须大于 0")
            if radius > 1000:
                params["radius"] = "1000"
                params["_radius_clamped_from"] = radius
            else:
                params["radius"] = str(int(radius)) if radius.is_integer() else str(radius)
            params.setdefault("strategy", 0)
        elif tool == "text":
            if not str(params.get("keywords", "")).strip():
                raise ParamInvalidError("maps_text_search 的 keywords 不能为空")
        elif tool == "detail":
            if not str(params.get("id", "")).strip():
                raise ParamInvalidError("maps_search_detail 的 id 不能为空")
        elif tool == "distance":
            self._parse_location(params.get("origins"), "origins")
            self._parse_location(params.get("destination"), "destination")
            params["type"] = str(params.get("type", 0))
            if params["type"] not in {"0", "1", "3"}:
                raise ParamInvalidError("maps_distance 的 type 只能为 0(直线)/1(驾车)/3(步行)")
        elif tool == "walking":
            self._parse_location(params.get("origin"), "origin")
            self._parse_location(params.get("destination"), "destination")
        else:
            raise ParamInvalidError(f"未知工具：{tool}")
        return params

    def _limit_for(self, tool: str) -> int:
        if tool == "detail":
            return settings.mcp_max_detail_per_step
        if tool in {"nearby", "text"}:
            return settings.mcp_max_calls_per_tool_step
        if tool == "geo":
            return 2
        if tool == "regeocode":
            return 2
        if tool in {"distance", "walking"}:
            return settings.mcp_max_calls_per_tool_step + 2
        return settings.mcp_max_calls_per_tool_step

    def _count_calls(self, step_id: str, tool_name: Optional[str] = None) -> int:
        stmt = select(func.count()).select_from(McpCallRecord).where(McpCallRecord.step_id == step_id)
        if tool_name:
            stmt = stmt.where(McpCallRecord.tool_name == tool_name)
        return int(self.db.execute(stmt).scalar_one())

    def _count_session_calls(self) -> int:
        stmt = (
            select(func.count())
            .select_from(McpCallRecord)
            .join(AnalysisStep, McpCallRecord.step_id == AnalysisStep.step_id)
            .where(AnalysisStep.session_id == self.session_id)
        )
        return int(self.db.execute(stmt).scalar_one())

    def _check_limits(self, step: AnalysisStep, tool: str) -> None:
        total_step = self._count_calls(step.step_id)
        if total_step >= settings.mcp_max_calls_per_step:
            raise RateLimitError(
                f"第{step.step_no}步调用次数已达上限（{settings.mcp_max_calls_per_step} 次），"
                "请基于现有数据降级输出。"
            )
        total_session = self._count_session_calls()
        if total_session >= settings.mcp_max_total_calls:
            raise RateLimitError(
                f"本会话 MCP 调用总数已达上限（{settings.mcp_max_total_calls} 次），"
                "请基于现有数据降级输出。"
            )
        used = self._count_calls(step.step_id, LOGICAL_TOOLS[tool])
        limit = self._limit_for(tool)
        if used >= limit:
            raise RateLimitError(
                f"{LOGICAL_TOOLS[tool]} 在第{step.step_no}步已调用 {used} 次（上限 {limit}），"
                "请改用其它工具或基于现有数据继续。"
            )

    # ------------------------------------------------------------------
    # 落库
    # ------------------------------------------------------------------
    def _record(
        self,
        step: AnalysisStep,
        tool: str,
        params: dict[str, Any],
        raw: Optional[dict[str, Any]],
        cost_ms: int,
    ) -> McpCallRecord:
        record = McpCallRecord(
            call_id=str(uuid.uuid4()),
            step_id=step.step_id,
            tool_name=LOGICAL_TOOLS[tool],
            input_params={"logical_tool": tool, **params},
            raw_result=raw,
            cost_count=cost_ms,
        )
        self.db.add(record)
        self.db.commit()
        return record

    # ------------------------------------------------------------------
    # 对外唯一入口
    # ------------------------------------------------------------------
    def _pace(self) -> None:
        """控制调用间隔，避免批量详情触发个人 Key 的 QPS 限制。"""
        interval = max(float(settings.mcp_min_interval), 0.0)
        if interval <= 0:
            return
        with self._pace_lock:
            now = time.monotonic()
            wait = interval - (now - self._last_call_ts)
            if wait > 0:
                time.sleep(wait)
            self._last_call_ts = time.monotonic()

    @staticmethod
    def _is_qps_error(message: str) -> bool:
        upper = (message or "").upper()
        return any(
            key in upper
            for key in (
                "CUQPS",
                "QPS",
                "TOO_FREQUENT",
                "TOO MANY REQUESTS",
                "OVER_LIMIT",
                "LIMIT_EXCEEDED",
            )
        )

    def _execute_tool(
        self, mcp_tool: str, clean_params: dict[str, Any]
    ) -> tuple[dict[str, Any], str, Any]:
        """真正发起 tools/call，并对 QPS 限流做有限退避重试（不重复记日志）。"""
        attempts = max(settings.mcp_qps_retry, 0) + 1
        last_message = ""
        for attempt in range(attempts):
            self._pace()
            try:
                body = self._rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": self._next_id(),
                        "method": "tools/call",
                        "params": {"name": mcp_tool, "arguments": clean_params},
                    }
                )
            except McpCallError as exc:
                last_message = str(exc)
                if self._is_qps_error(last_message) and attempt < attempts - 1:
                    time.sleep(0.8 * (attempt + 1))
                    continue
                raise
            result = (body or {}).get("result") or {}
            texts: list[str] = []
            for item in result.get("content") or []:
                if isinstance(item, dict) and item.get("type") == "text":
                    texts.append(str(item.get("text") or ""))
            text = "\n".join(texts).strip()
            if result.get("isError"):
                last_message = text or "未知错误"
                if self._is_qps_error(last_message) and attempt < attempts - 1:
                    time.sleep(0.8 * (attempt + 1))
                    continue
                raise McpCallError(f"{mcp_tool} 返回错误：{last_message[:300]}")
            data: Any = None
            for candidate in texts:
                try:
                    data = json.loads(candidate)
                    break
                except ValueError:
                    continue
            if data is None and text:
                data = {"text": text}
            return result, text, data
        raise McpCallError(
            f"{mcp_tool} 触发接口限流，已重试 {attempts} 次仍失败：{last_message[:200]}"
        )

    def call(
        self,
        tool: str,
        params: dict[str, Any],
        step: AnalysisStep,
    ) -> dict[str, Any]:
        """调用一个业务工具，返回 {data, text, record_id, cost_ms, ...}。

        失败时抛出 McpGatewayError 子类，由状态机决定是重试、降级还是终止。
        """
        if tool not in LOGICAL_TOOLS:
            raise ParamInvalidError(f"未知业务工具：{tool}")
        allowed = STEP_ALLOWED_TOOLS.get(step.step_no, set())
        if tool not in allowed:
            raise ToolNotAllowedError(
                f"当前处于{STEP_NAMES.get(step.step_no, '未知步骤')}，不允许调用 {LOGICAL_TOOLS[tool]}。"
                f"本步允许：{[LOGICAL_TOOLS[t] for t in sorted(allowed)] or '无（仅用已有数据计算）'}。"
            )

        started = time.perf_counter()
        try:
            clean_params = self._validate_params(tool, params)
        except ParamInvalidError as exc:
            self._record(step, tool, params, {"error": str(exc), "phase": exc.phase}, 0)
            raise

        try:
            self._check_limits(step, tool)
        except RateLimitError as exc:
            self._record(step, tool, clean_params, {"error": str(exc), "phase": exc.phase}, 0)
            raise

        mcp_tool = LOGICAL_TOOLS[tool]
        try:
            self._ensure_initialized()
            _result, text, data = self._execute_tool(mcp_tool, clean_params)
            cost_ms = int((time.perf_counter() - started) * 1000)
            raw = {
                "mcp_tool": mcp_tool,
                "is_error": False,
                "data": data,
            }
            record = self._record(step, tool, clean_params, raw, cost_ms)
            return {
                "tool": tool,
                "mcp_tool": mcp_tool,
                "data": data,
                "text": text,
                "cost_ms": cost_ms,
                "record_id": record.call_id,
                "session_id": self.session_id,
            }
        except McpGatewayError as exc:
            cost_ms = int((time.perf_counter() - started) * 1000)
            self._record(
                step,
                tool,
                clean_params,
                {"mcp_tool": mcp_tool, "is_error": True, "error": str(exc), "phase": exc.phase},
                cost_ms,
            )
            raise

    # ------------------------------------------------------------------
    # 便捷方法（把 MCP 返回结构收敛成上层好用的形状）
    # ------------------------------------------------------------------
    def geocode(self, address: str, city: str, step: AnalysisStep) -> dict[str, Any]:
        result = self.call("geo", {"address": address, "city": city}, step)
        payload = result.get("data") or {}
        results = payload.get("results") if isinstance(payload, dict) else None
        return {"candidates": results or [], "raw": payload, "record_id": result["record_id"]}

    def regeocode(self, lng: float, lat: float, step: AnalysisStep) -> dict[str, Any]:
        result = self.call("regeocode", {"location": f"{lng:.6f},{lat:.6f}"}, step)
        payload = result.get("data") or {}
        return {"regeo": payload if isinstance(payload, dict) else {}, "record_id": result["record_id"]}

    def around_search(
        self, lng: float, lat: float, keywords: str, radius: float, step: AnalysisStep
    ) -> dict[str, Any]:
        result = self.call(
            "nearby",
            {"keywords": keywords, "location": f"{lng:.6f},{lat:.6f}", "radius": radius, "strategy": 0},
            step,
        )
        payload = result.get("data") or {}
        pois = payload.get("pois") if isinstance(payload, dict) else None
        return {"pois": pois or [], "record_id": result["record_id"]}

    def text_search(self, keywords: str, city: str, step: AnalysisStep) -> dict[str, Any]:
        result = self.call(
            "text", {"keywords": keywords, "city": city, "citylimit": True}, step
        )
        payload = result.get("data") or {}
        pois = payload.get("pois") if isinstance(payload, dict) else None
        return {"pois": pois or [], "record_id": result["record_id"]}

    def detail(self, poi_id: str, step: AnalysisStep) -> dict[str, Any]:
        result = self.call("detail", {"id": poi_id}, step)
        payload = result.get("data") or {}
        return {"detail": payload if isinstance(payload, dict) else {}, "record_id": result["record_id"]}

    def walking_distance(
        self, origin: tuple[float, float], destination: tuple[float, float], step: AnalysisStep
    ) -> dict[str, Any]:
        result = self.call(
            "distance",
            {
                "origins": f"{origin[0]:.6f},{origin[1]:.6f}",
                "destination": f"{destination[0]:.6f},{destination[1]:.6f}",
                "type": 3,
            },
            step,
        )
        payload = result.get("data") or {}
        items = payload.get("results") if isinstance(payload, dict) else None
        return {"results": items or [], "record_id": result["record_id"]}

    def walking_route(
        self, origin: tuple[float, float], destination: tuple[float, float], step: AnalysisStep
    ) -> dict[str, Any]:
        result = self.call(
            "walking",
            {
                "origin": f"{origin[0]:.6f},{origin[1]:.6f}",
                "destination": f"{destination[0]:.6f},{destination[1]:.6f}",
            },
            step,
        )
        return {"data": result.get("data"), "record_id": result["record_id"]}
