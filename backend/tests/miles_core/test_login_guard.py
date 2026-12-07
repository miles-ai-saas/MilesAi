"""密码登录防爆破：失败计数、阈值拒绝、成功清除与 IP 隔离。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from miles_common.exceptions import RateLimitError
from miles_core.auth import login_guard


class _FakeRedis:
    """只实现 login_guard 用到的 5 个命令，避免依赖真实 Redis。"""

    def __init__(self) -> None:
        self.store: dict[str, int] = {}
        self.ttls: dict[str, int] = {}
        self.incr = AsyncMock(side_effect=self._incr)
        self.get = AsyncMock(side_effect=self._get)
        self.ttl = AsyncMock(side_effect=lambda key: self.ttls.get(key, -1))
        self.expire = AsyncMock(side_effect=self._expire)
        self.delete = AsyncMock(side_effect=self._delete)

    async def _incr(self, key: str) -> int:
        self.store[key] = self.store.get(key, 0) + 1
        return self.store[key]

    async def _get(self, key: str) -> str | None:
        value = self.store.get(key)
        return None if value is None else str(value)

    async def _expire(self, key: str, ttl: int) -> bool:
        self.ttls[key] = ttl
        return True

    async def _delete(self, key: str) -> int:
        self.store.pop(key, None)
        self.ttls.pop(key, None)
        return 1


@pytest.fixture
def fake_redis(monkeypatch):
    fake = _FakeRedis()
    monkeypatch.setattr(login_guard, "get_redis", lambda: fake)
    monkeypatch.setattr(
        login_guard,
        "get_settings",
        lambda: SimpleNamespace(login_max_failures=3, login_failure_window_seconds=900),
    )
    return fake


async def test_rejects_after_max_failures(fake_redis) -> None:
    for _ in range(3):
        await login_guard.record_login_failure("alice", "1.1.1.1")
    with pytest.raises(RateLimitError):
        await login_guard.assert_login_allowed("alice", "1.1.1.1")


async def test_under_threshold_is_allowed(fake_redis) -> None:
    for _ in range(2):
        await login_guard.record_login_failure("alice", "1.1.1.1")
    await login_guard.assert_login_allowed("alice", "1.1.1.1")


async def test_first_failure_sets_window_ttl(fake_redis) -> None:
    await login_guard.record_login_failure("alice", "1.1.1.1")
    key = login_guard._failure_key("alice", "1.1.1.1")
    assert fake_redis.ttls[key] == 900


async def test_different_ip_not_blocked(fake_redis) -> None:
    """同一账号在另一 IP 上不应被连带拒绝，否则可被用来锁死真实用户。"""
    for _ in range(3):
        await login_guard.record_login_failure("alice", "1.1.1.1")
    await login_guard.assert_login_allowed("alice", "2.2.2.2")


async def test_clear_resets_counter(fake_redis) -> None:
    for _ in range(3):
        await login_guard.record_login_failure("alice", "1.1.1.1")
    await login_guard.clear_login_failures("alice", "1.1.1.1")
    await login_guard.assert_login_allowed("alice", "1.1.1.1")


async def test_username_is_case_insensitive(fake_redis) -> None:
    for _ in range(3):
        await login_guard.record_login_failure("Alice", "1.1.1.1")
    with pytest.raises(RateLimitError):
        await login_guard.assert_login_allowed("alice", "1.1.1.1")


async def test_redis_failure_fails_open(monkeypatch) -> None:
    """Redis 故障应放行登录，而不是把缓存故障升级为全员无法登录。"""
    from redis.exceptions import RedisError

    class _BrokenRedis:
        async def get(self, key):  # noqa: ANN001
            raise RedisError("down")

        async def ttl(self, key):  # noqa: ANN001
            raise RedisError("down")

        async def incr(self, key):  # noqa: ANN001
            raise RedisError("down")

        async def delete(self, key):  # noqa: ANN001
            raise RedisError("down")

    monkeypatch.setattr(login_guard, "get_redis", lambda: _BrokenRedis())

    await login_guard.assert_login_allowed("alice", "1.1.1.1")
    assert await login_guard.record_login_failure("alice", "1.1.1.1") == 0
    await login_guard.clear_login_failures("alice", "1.1.1.1")
