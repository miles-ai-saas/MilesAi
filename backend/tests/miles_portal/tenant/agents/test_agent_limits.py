"""智能体级限流配置解析与 Redis 窗口。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from miles_common.exceptions import RateLimitError
from miles_portal.tenant.agents.services.agent_limits import (
    MAX_TOOL_ITERATIONS,
    _incr_fixed_window,
    _limits_cfg,
    agent_chat_per_day,
    agent_chat_per_minute,
    agent_tool_per_minute,
    assert_agent_chat_limits,
    assert_agent_tool_limits,
    resolve_max_tool_iterations,
)


class _Redis:
    """可控的 Redis 替身：``incr`` 返回给定计数，``ttl`` 返回给定剩余秒数。"""

    def __init__(self, *, count: int = 1, ttl: int = 30, error: Exception | None = None) -> None:
        self.incr = AsyncMock(side_effect=error, return_value=count)
        self.ttl = AsyncMock(return_value=ttl)
        self.expire = AsyncMock()

    @property
    def keys(self) -> list[str]:
        return [call.args[0] for call in self.incr.await_args_list]


def test_resolve_max_tool_iterations_reads_limits_only():
    assert resolve_max_tool_iterations({"limits": {"max_tool_iterations": 8}}) == 8
    # 根键已由迁移 008 搬进 limits，此处不再回退读取
    assert resolve_max_tool_iterations({"max_tool_iterations": 3}) == 5
    assert resolve_max_tool_iterations({"limits": {"max_tool_iterations": 0}}) == 5
    assert resolve_max_tool_iterations({}) == 5


def test_resolve_max_tool_iterations_clamps_runaway_config():
    # 误配 800 轮会把工具循环拉到费用/超时爆炸，必须夹到硬上界
    assert resolve_max_tool_iterations({"limits": {"max_tool_iterations": 800}}) == MAX_TOOL_ITERATIONS


def test_limits_cfg_tolerates_wrong_types():
    assert _limits_cfg(None) == {}
    assert _limits_cfg(SimpleNamespace(config=None)) == {}
    assert _limits_cfg({"limits": []}) == {}
    assert _limits_cfg({"limits": {"chat_per_minute": 3}}) == {"chat_per_minute": 3}
    # config 被写成非映射（历史脏数据）时按「不限」处理，而不是抛 AttributeError
    assert _limits_cfg(SimpleNamespace(config=["not", "a", "dict"])) == {}


def test_limit_readers_reject_bools_and_garbage():
    assert agent_chat_per_minute(SimpleNamespace(id=uuid4(), config={"limits": {"chat_per_minute": "30"}})) == 30
    assert agent_chat_per_minute(SimpleNamespace(id=uuid4(), config={"limits": {"chat_per_minute": True}})) == 0
    assert agent_chat_per_minute(SimpleNamespace(id=uuid4(), config={"limits": {"chat_per_minute": None}})) == 0
    assert agent_chat_per_minute(SimpleNamespace(id=uuid4(), config={"limits": {"chat_per_minute": -5}})) == 0
    assert agent_chat_per_day(SimpleNamespace(id=uuid4(), config={"limits": {"chat_per_day": "很多"}})) == 0
    assert agent_tool_per_minute({"limits": {"tool_per_minute": 60}}) == 60
    assert agent_tool_per_minute(None) == 0


@pytest.mark.asyncio
async def test_assert_chat_limits_noop_when_unlimited():
    agent = SimpleNamespace(id=uuid4(), config={})
    ctx = SimpleNamespace(user_id=uuid4(), tenant_id=uuid4())
    await assert_agent_chat_limits(agent, ctx)


@pytest.mark.asyncio
async def test_assert_chat_limits_blocks_when_over_rpm():
    agent = SimpleNamespace(id=uuid4(), config={"limits": {"chat_per_minute": 2}})
    ctx = SimpleNamespace(user_id=uuid4(), tenant_id=uuid4())
    redis = _Redis(count=3, ttl=40)

    with patch("miles_portal.tenant.agents.services.agent_limits.get_redis", return_value=redis):
        with pytest.raises(RateLimitError, match="每分钟") as ei:
            await assert_agent_chat_limits(agent, ctx)
    assert ei.value.status_code == 429
    assert ei.value.retry_after == 40


@pytest.mark.asyncio
async def test_assert_chat_limits_blocks_when_over_daily():
    agent = SimpleNamespace(id=uuid4(), config={"limits": {"chat_per_day": 5}})
    ctx = SimpleNamespace(user_id=uuid4(), tenant_id=uuid4())
    redis = _Redis(count=6, ttl=3600)

    with patch("miles_portal.tenant.agents.services.agent_limits.get_redis", return_value=redis):
        with pytest.raises(RateLimitError, match="今日") as ei:
            await assert_agent_chat_limits(agent, ctx)
    assert ei.value.retry_after == 3600
    # 日窗口键按 UTC 日期分桶
    assert ":chat_d:" in redis.keys[0]


@pytest.mark.asyncio
async def test_assert_chat_limits_allows_under_limit():
    agent = SimpleNamespace(id=uuid4(), config={"limits": {"chat_per_minute": 5, "chat_per_day": 100}})
    ctx = SimpleNamespace(user_id=uuid4(), tenant_id=uuid4())
    redis = _Redis(count=1, ttl=30)

    with patch("miles_portal.tenant.agents.services.agent_limits.get_redis", return_value=redis):
        await assert_agent_chat_limits(agent, ctx)
    assert len(redis.keys) == 2


@pytest.mark.asyncio
async def test_tool_limits_blocks():
    redis = _Redis(count=5, ttl=12)

    with patch("miles_portal.tenant.agents.services.agent_limits.get_redis", return_value=redis):
        with pytest.raises(RateLimitError, match="工具调用"):
            await assert_agent_tool_limits(
                agent_id=uuid4(),
                user_id=uuid4(),
                agent_config={"limits": {"tool_per_minute": 2}},
            )


@pytest.mark.asyncio
async def test_tool_limits_noop_when_unlimited():
    with patch("miles_portal.tenant.agents.services.agent_limits.get_redis") as get_redis:
        await assert_agent_tool_limits(agent_id=uuid4(), user_id=uuid4(), agent_config=None)
    get_redis.assert_not_called()


@pytest.mark.asyncio
async def test_tool_limits_fail_open_on_redis_error():
    with patch(
        "miles_portal.tenant.agents.services.agent_limits.get_redis",
        side_effect=RuntimeError("redis down"),
    ):
        await assert_agent_tool_limits(
            agent_id=uuid4(),
            user_id=uuid4(),
            agent_config={"limits": {"tool_per_minute": 1}},
        )


@pytest.mark.asyncio
async def test_window_repairs_key_without_ttl():
    """脏键（无 TTL）必须补上过期时间，否则配额会被永久占满。"""
    redis = _Redis(count=2, ttl=-1)

    with patch("miles_portal.tenant.agents.services.agent_limits.get_redis", return_value=redis):
        ok, retry = await _incr_fixed_window("k", limit=5, window_sec=60)
    assert (ok, retry) == (True, 0)
    redis.expire.assert_awaited_once()
    assert redis.expire.await_args.args[1] == 65


@pytest.mark.asyncio
async def test_window_reports_window_when_ttl_missing_on_overflow():
    redis = _Redis(count=9, ttl=-2)

    with patch("miles_portal.tenant.agents.services.agent_limits.get_redis", return_value=redis):
        ok, retry = await _incr_fixed_window("k", limit=5, window_sec=60)
    assert (ok, retry) == (False, 65)


@pytest.mark.asyncio
async def test_window_skips_redis_when_unlimited():
    ok, retry = await _incr_fixed_window("k", limit=0, window_sec=60)
    assert (ok, retry) == (True, 0)


@pytest.mark.asyncio
async def test_window_fail_open_when_incr_raises():
    redis = _Redis(error=RuntimeError("boom"))

    with patch("miles_portal.tenant.agents.services.agent_limits.get_redis", return_value=redis):
        ok, retry = await _incr_fixed_window("k", limit=5, window_sec=60)
    assert (ok, retry) == (True, 0)


@pytest.mark.asyncio
async def test_window_fail_open_when_ttl_unexpected_type():
    """``ttl`` 返回非数字（驱动/替身异常）时不得让限流本身变成 500。"""
    redis = MagicMock()
    redis.incr = AsyncMock(return_value=1)
    redis.ttl = AsyncMock(return_value=MagicMock())
    redis.expire = AsyncMock()

    with patch("miles_portal.tenant.agents.services.agent_limits.get_redis", return_value=redis):
        ok, retry = await _incr_fixed_window("k", limit=5, window_sec=60)
    assert (ok, retry) == (True, 0)
