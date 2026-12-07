"""密码登录防爆破：按「用户名 + 来源 IP」在 Redis 记账并临时拒绝。

为何用两个维度的组合键：只按用户名锁定会被拿来 DoS 真实用户——攻击者故意输错
即可把目标账号锁死；只按 IP 则挡不住分布式撞库。组合键既能挡住单点撞库，又不影响
同一用户在其它 IP 的正常登录。IP 维度的全局限流另由 ``PlatformRiskMiddleware`` 承担。

计数是纵深防御而非唯一防线，故 Redis 不可用时选择 fail-open：避免把「缓存故障」
升级为「全员无法登录」。相关阈值见 ``settings.login_*``。
"""

from __future__ import annotations

import hashlib

from redis.exceptions import RedisError

from miles_common.exceptions import RateLimitError
from miles_common.redis_keys import RedisKeys
from miles_core.config import get_settings
from miles_core.infra.redis import get_redis
from miles_core.logging import get_logger

logger = get_logger(__name__)


def _digest(username: str, ip: str | None) -> str:
    """把「用户名 + IP」摘要成定长键，避免超长用户名或特殊字符直接进 Redis key。"""
    raw = f"{(username or '').strip().lower()}|{(ip or '').strip()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _failure_key(username: str, ip: str | None) -> str:
    return RedisKeys.auth_login_failure(_digest(username, ip))


async def assert_login_allowed(username: str, ip: str | None) -> None:
    """失败次数已达阈值则抛 ``RateLimitError``（带 ``retry_after``）。"""
    settings = get_settings()
    key = _failure_key(username, ip)
    try:
        redis = get_redis()
        raw = await redis.get(key)
        ttl = await redis.ttl(key)
    except RedisError:
        # 静默可接受：计数是纵深防御（另有 IP 限流），Redis 故障时放行以免全员无法登录。
        logger.warning("login guard redis unavailable; fail-open", exc_info=True)
        return
    try:
        count = int(raw) if raw is not None else 0
    except (TypeError, ValueError):
        # 静默可接受：脏计数按 0 处理，下一次失败会重建该 key。
        count = 0
    if count < max(1, int(settings.login_max_failures)):
        return
    window = max(1, int(settings.login_failure_window_seconds))
    retry_after = int(ttl) if ttl and int(ttl) > 0 else window
    raise RateLimitError("登录失败次数过多，请稍后再试", retry_after=retry_after)


async def record_login_failure(username: str, ip: str | None) -> int:
    """累加一次失败并返回当前计数；首次失败时设置窗口 TTL（不随失败顺延）。"""
    settings = get_settings()
    key = _failure_key(username, ip)
    try:
        redis = get_redis()
        count = int(await redis.incr(key))
        if count == 1:
            await redis.expire(key, max(1, int(settings.login_failure_window_seconds)))
        return count
    except RedisError:
        # 静默可接受：同上，Redis 故障时不阻断登录主流程。
        logger.warning("login guard redis unavailable; skip failure record", exc_info=True)
        return 0


async def clear_login_failures(username: str, ip: str | None) -> None:
    """登录成功后清除失败计数。"""
    try:
        redis = get_redis()
        await redis.delete(_failure_key(username, ip))
    except RedisError:
        # 静默可接受：清理失败只会让计数多留一个窗口，不影响本次登录。
        logger.warning("login guard redis unavailable; skip clear", exc_info=True)
