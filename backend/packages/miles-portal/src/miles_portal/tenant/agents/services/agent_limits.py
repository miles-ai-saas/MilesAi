"""智能体级对话限流与工具调用配额（``config.limits``）。

配置示例::

    {
      "limits": {
        "chat_per_minute": 30,
        "chat_per_day": 500,
        "tool_per_minute": 60,
        "max_tool_iterations": 8
      }
    }

``0`` / 缺省表示不限。Redis 不可用时 **fail-open**（与 A2A 限流一致）。
"""

from __future__ import annotations

import math
import time
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from miles_common.exceptions import RateLimitError
from miles_common.values import as_config, as_int
from miles_core.infra.redis import get_redis
from miles_core.logging import get_logger
from miles_core.models.agent import Agent
from miles_core.tenant import TenantContext

logger = get_logger(__name__)

#: ``limits.max_tool_iterations`` 的硬上界；防止误配把工具循环拉到失控轮次。
MAX_TOOL_ITERATIONS = 20


def _limits_cfg(agent_or_config: Agent | dict | None) -> dict:
    if agent_or_config is None:
        return {}
    cfg = as_config(agent_or_config if isinstance(agent_or_config, dict) else getattr(agent_or_config, "config", None))
    return as_config(cfg.get("limits"))


def _positive_int(value: Any) -> int:
    """非负整数；``None`` / 非数字串 / 容器 / 布尔一律 0（= 不限）。

    ``bool`` 必须排除：``int(True) == 1`` 会让 ``chat_per_minute: true`` 静默变成
    「每分钟只允许 1 次」，而不是按「配置写错」处理。
    """
    return as_int(value, 0, minimum=0)


def agent_chat_per_minute(agent: Agent) -> int:
    return _positive_int(_limits_cfg(agent).get("chat_per_minute"))


def agent_chat_per_day(agent: Agent) -> int:
    return _positive_int(_limits_cfg(agent).get("chat_per_day"))


def agent_tool_per_minute(config: dict | None) -> int:
    return _positive_int(_limits_cfg(config).get("tool_per_minute"))


def resolve_max_tool_iterations(config: dict | None, *, default: int = 5) -> int:
    """读 ``limits.max_tool_iterations``；``0`` / 非正数 / 缺省一律回 ``default``。

    根 ``max_tool_iterations`` 不再读取 —— 迁移 008 已把它搬进 ``limits``。
    上界 ``MAX_TOOL_ITERATIONS`` 必需：配置写错（如 ``8`` 打成 ``800``）会让
    tool_agent 循环跑到真正的超时/费用爆炸才停。
    """
    n = _positive_int(_limits_cfg(config).get("max_tool_iterations"))
    return min(n, MAX_TOOL_ITERATIONS) if n > 0 else default


async def _incr_fixed_window(key: str, *, limit: int, window_sec: int) -> tuple[bool, int]:
    """返回 ``(allowed, retry_after_seconds)``。limit<=0 视为不限。

    每次自增后都确认键上有 TTL，而不是只在 ``count == 1`` 时 EXPIRE：
    ``INCR`` 与 ``EXPIRE`` 不是原子操作，任何一次「已自增但未落地过期」
    （进程被 kill、连接中断、或历史版本留下的无 TTL 脏键）都会留下永不过期的
    计数键 —— 落在日窗口上就是该用户当天配额被**永久**耗尽，且无自愈路径。
    """
    if limit <= 0:
        return True, 0
    try:
        redis = get_redis()
        count = await redis.incr(key)
        ttl = await redis.ttl(key)
        if ttl is None or ttl < 0:
            # 新键 / 脏键（``-1`` 无过期、``-2`` 已消失）：补过期时间，回填窗口值
            ttl = window_sec + 5
            await redis.expire(key, ttl)
        if count > limit:
            retry = ttl if ttl > 0 else window_sec
            return False, max(1, int(retry))
        return True, 0
    except Exception:
        logger.exception("agent limit redis failed key=%s，放行", key)
        return True, 0


async def assert_agent_chat_limits(agent: Agent, ctx: TenantContext) -> None:
    """对话入口限流：按用户 + 智能体分钟/日窗口。"""
    rpm = agent_chat_per_minute(agent)
    rpd = agent_chat_per_day(agent)
    if rpm <= 0 and rpd <= 0:
        return
    uid = ctx.user_id
    aid = agent.id
    now_dt = datetime.now(UTC)
    now = now_dt.timestamp()
    if rpm > 0:
        bucket = int(now // 60)
        key = f"agent_limit:chat_m:{aid}:{uid}:{bucket}"
        ok, retry = await _incr_fixed_window(key, limit=rpm, window_sec=60)
        if not ok:
            raise RateLimitError(
                f"该智能体每分钟对话次数已达上限（{rpm}），请 {retry} 秒后重试",
                retry_after=retry,
            )
    if rpd > 0:
        # 日窗键与窗口长度取自同一个 ``now_dt``：分两次取时间会在 UTC 零点前后
        # 得到「今天的键 + 明天的窗口」，配额跨日不重置或提前重置。
        day = now_dt.strftime("%Y%m%d")
        key = f"agent_limit:chat_d:{aid}:{uid}:{day}"
        # 日窗 TTL：到次日 UTC 0 点的秒数 + 缓冲
        midnight = now_dt.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        window = max(60, math.ceil((midnight - now_dt).total_seconds()))
        ok, retry = await _incr_fixed_window(key, limit=rpd, window_sec=window)
        if not ok:
            raise RateLimitError(
                f"该智能体今日对话次数已达上限（{rpd}），请明日再试",
                retry_after=retry,
            )


async def assert_agent_tool_limits(
    *,
    agent_id: UUID,
    user_id: UUID,
    agent_config: dict | None,
) -> None:
    """工具执行前限流：按用户 + 智能体分钟窗口。"""
    rpm = agent_tool_per_minute(agent_config)
    if rpm <= 0:
        return
    bucket = int(time.time() // 60)
    key = f"agent_limit:tool_m:{agent_id}:{user_id}:{bucket}"
    ok, retry = await _incr_fixed_window(key, limit=rpm, window_sec=60)
    if not ok:
        raise RateLimitError(
            f"该智能体每分钟工具调用次数已达上限（{rpm}），请 {retry} 秒后重试",
            retry_after=retry,
        )
