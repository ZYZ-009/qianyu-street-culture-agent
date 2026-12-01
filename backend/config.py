"""全局配置。

所有可变参数集中在此处，来源优先级：环境变量 > .env > 默认值。
业务规则（六步顺序、指标口径）不写在这里，它们属于 skill/skill.md 与
spatial_calc / harness_service；本文件只放"部署相关的旋钮"。
"""
from __future__ import annotations

import os
from pathlib import Path

try:  # python-dotenv 为可选依赖：缺失时退化为只读环境变量
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None  # type: ignore[assignment]


ROOT_DIR = Path(__file__).resolve().parent.parent
BACKEND_DIR = Path(__file__).resolve().parent
DATA_DIR = BACKEND_DIR / "data"
SKILL_PATH = ROOT_DIR / "skill" / "skill.md"
FRONTEND_DIR = ROOT_DIR / "frontend"

if load_dotenv is not None:
    load_dotenv(ROOT_DIR / ".env", override=False)


def _env_str(name: str, default: str) -> str:
    value = os.getenv(name)
    return default if value is None or value.strip() == "" else value.strip()


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env_str(name, str(default)))
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(float(_env_str(name, str(default))))
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = _env_str(name, "true" if default else "false").lower()
    return raw in {"1", "true", "yes", "on"}


class Settings:
    """运行期配置单例。"""

    # --- 高德 / 千舆 MCP ---
    amap_mcp_key: str = _env_str("AMAP_MCP_KEY", "")
    amap_mcp_url: str = _env_str("AMAP_MCP_URL", "https://mcp.amap.com/mcp")
    mcp_timeout: float = _env_float("AMAP_MCP_TIMEOUT", 20.0)
    mcp_verify_ssl: bool = _env_bool("AMAP_MCP_VERIFY_SSL", True)
    mcp_max_retry: int = _env_int("AMAP_MCP_MAX_RETRY", 1)
    # 高德个人 Key 通常有 QPS 限制：调用间隔 + 限流重试，避免批量详情被拒
    mcp_min_interval: float = _env_float("AMAP_MCP_MIN_INTERVAL", 0.35)
    mcp_qps_retry: int = _env_int("AMAP_MCP_QPS_RETRY", 2)

    # --- 存储 ---
    database_url: str = _env_str("DATABASE_URL", "")

    # --- 分析默认参数（与 ER 表 THRESHOLD_CONFIG 一一对应）---
    default_radius: float = _env_float("DEFAULT_RADIUS", 300.0)
    default_cluster_dist: float = _env_float("DEFAULT_CLUSTER_DIST", 20.0)
    default_density_multiple: float = _env_float("DEFAULT_DENSITY_MULTIPLE", 1.5)
    default_bus_ratio: float = _env_float("DEFAULT_BUS_RATIO", 0.30)
    default_daily_ratio: float = _env_float("DEFAULT_DAILY_RATIO", 0.15)

    # --- 空间分段 ---
    segment_length: float = _env_float("SEGMENT_LENGTH", 100.0)
    gap_break: float = _env_float("GAP_BREAK", 120.0)
    max_analysis_radius: float = _env_float("MAX_ANALYSIS_RADIUS", 900.0)

    # --- 调用限额 ---
    mcp_max_calls_per_step: int = _env_int("MCP_MAX_CALLS_PER_STEP", 80)
    mcp_max_calls_per_tool_step: int = _env_int("MCP_MAX_CALLS_PER_TOOL_STEP", 10)
    mcp_max_detail_per_step: int = _env_int("MCP_MAX_DETAIL_PER_STEP", 45)
    mcp_max_total_calls: int = _env_int("MCP_MAX_TOTAL_CALLS", 150)

    # --- 状态机 ---
    max_step_attempts: int = _env_int("MAX_STEP_ATTEMPTS", 3)
    segment_tag_pending: str = "待评估"

    # --- 可选 LLM（本版本不依赖）---
    llm_enabled: bool = _env_bool("LLM_ENABLED", False)
    llm_base_url: str = _env_str("LLM_BASE_URL", "")
    llm_api_key: str = _env_str("LLM_API_KEY", "")
    llm_model: str = _env_str("LLM_MODEL", "qwen-plus")

    @property
    def resolved_database_url(self) -> str:
        """把相对 sqlite 路径解析到仓库根，避免受启动目录影响。"""
        url = self.database_url
        if not url:
            return f"sqlite:///{(DATA_DIR / 'qianyu.db').as_posix()}"
        prefix = "sqlite:///"
        if url.startswith(prefix):
            raw = url[len(prefix):]
            if raw.startswith(":memory:") or raw.startswith("file:"):
                return url
            path = Path(raw)
            if not path.is_absolute():
                path = (ROOT_DIR / raw).resolve()
            path.parent.mkdir(parents=True, exist_ok=True)
            return f"sqlite:///{path.as_posix()}"
        return url


settings = Settings()

# 默认阈值快照：写入 THRESHOLD_CONFIG，并由 /api/config 暴露给前端
DEFAULT_THRESHOLDS: dict[str, float] = {
    "radius_default": settings.default_radius,
    "cluster_dist": settings.default_cluster_dist,
    "density_multiple": settings.default_density_multiple,
    "bus_ratio": settings.default_bus_ratio,
    "daily_ratio": settings.default_daily_ratio,
}
