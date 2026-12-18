"""``a2a/services/push_store.py`` 全分支测试（含损坏 JSON 容错）。"""

from __future__ import annotations

import json
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError
from miles_portal.tenant.a2a.services import push_store as mod


class _FakeRedisHash:
    def __init__(self) -> None:
        self.store: dict[str, dict[str, str]] = {}
        self.expire_calls: list[tuple[str, int]] = []
        self.deleted: list[str] = []

    async def hlen(self, key: str) -> int:
        return len(self.store.get(key, {}))

    async def hexists(self, key: str, field: str) -> bool:
        return field in self.store.get(key, {})

    async def hset(self, key: str, field: str, value: str) -> int:
        self.store.setdefault(key, {})[field] = value
        return 1

    async def expire(self, key: str, ttl: int) -> bool:
        self.expire_calls.append((key, ttl))
        return key in self.store

    async def hget(self, key: str, field: str) -> str | None:
        return self.store.get(key, {}).get(field)

    async def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.store.get(key, {}))

    async def hdel(self, key: str, field: str) -> int:
        bucket = self.store.get(key)
        if not bucket or field not in bucket:
            return 0
        del bucket[field]
        return 1

    async def delete(self, key: str) -> int:
        self.deleted.append(key)
        return 1 if self.store.pop(key, None) is not None else 0


@pytest.fixture
def redis(monkeypatch):
    fake = _FakeRedisHash()
    monkeypatch.setattr(mod, "get_redis", lambda: fake)
    return fake


# ── normalize_push_config / _normalize_auth ──────────────────


def test_normalize_push_config_minimal_generates_id():
    cfg = mod.normalize_push_config({"url": "https://peer.example/hook"})

    assert cfg["url"] == "https://peer.example/hook"
    assert cfg["id"]
    assert "token" not in cfg
    assert "authentication" not in cfg


def test_normalize_push_config_strips_token_and_keeps_explicit_fields():
    cfg = mod.normalize_push_config(
        {
            "url": "https://peer.example/hook",
            "id": " cfg-1 ",
            "token": "  secret  ",
            "authentication": {"schemes": ["Bearer", "Basic"], "credentials": "abc"},
        }
    )

    assert cfg == {
        "id": "cfg-1",
        "url": "https://peer.example/hook",
        "token": "secret",
        "authentication": {"schemes": ["Bearer", "Basic"], "credentials": "abc"},
    }


def test_normalize_push_config_blank_token_is_omitted():
    cfg = mod.normalize_push_config({"url": "https://peer.example/hook", "token": "   "})

    assert "token" not in cfg


def test_normalize_push_config_config_id_overrides_raw_id():
    cfg = mod.normalize_push_config({"url": "https://peer.example/hook", "id": "old"}, config_id="new")

    assert cfg["id"] == "new"


def test_normalize_push_config_rejects_bad_url():
    with pytest.raises(BadRequestError):
        mod.normalize_push_config({"url": "ftp://bad"})


def test_normalize_auth_rejects_non_dict_and_non_list_schemes():
    with pytest.raises(ValueError, match="authentication 须为对象"):
        mod.normalize_push_config({"url": "https://peer.example/hook", "authentication": "bearer"})
    with pytest.raises(ValueError, match="schemes 须为数组"):
        mod.normalize_push_config({"url": "https://peer.example/hook", "authentication": {"schemes": "bearer"}})


def test_normalize_auth_empty_dict_becomes_none_and_credentials_only_kept():
    empty = mod.normalize_push_config({"url": "https://peer.example/hook", "authentication": {}})
    assert "authentication" not in empty

    creds_only = mod.normalize_push_config({"url": "https://peer.example/hook", "authentication": {"credentials": 123}})
    assert creds_only["authentication"] == {"credentials": "123"}


def test_to_task_push_config_omits_none_fields():
    out = mod.to_task_push_config("t1", {"id": "c1", "url": "https://x/hook", "token": None})

    assert out == {"taskId": "t1", "pushNotificationConfig": {"id": "c1", "url": "https://x/hook"}}


# ── set_config ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_set_config_writes_hash_and_expires(redis):
    tenant_id, task_id = uuid4(), uuid4()

    cfg = await mod.set_config(
        tenant_id=tenant_id,
        task_id=task_id,
        push_config={"url": "https://peer.example/hook", "id": "c1"},
    )

    key = mod._config_key(tenant_id, task_id)
    assert cfg["id"] == "c1"
    assert json.loads(redis.store[key]["c1"])["url"] == "https://peer.example/hook"
    assert redis.expire_calls == [(key, mod.CONFIG_TTL_SEC)]


@pytest.mark.asyncio
async def test_set_config_enforces_max_and_allows_overwrite_existing(redis):
    tenant_id, task_id = uuid4(), uuid4()
    for i in range(mod.MAX_CONFIGS_PER_TASK):
        await mod.set_config(
            tenant_id=tenant_id,
            task_id=task_id,
            push_config={"url": f"https://peer.example/hook/{i}", "id": f"c{i}"},
        )

    with pytest.raises(ValueError, match="每任务最多"):
        await mod.set_config(
            tenant_id=tenant_id,
            task_id=task_id,
            push_config={"url": "https://peer.example/new", "id": "overflow"},
        )

    updated = await mod.set_config(
        tenant_id=tenant_id,
        task_id=task_id,
        push_config={"url": "https://peer.example/updated", "id": "c0"},
    )
    assert updated["url"] == "https://peer.example/updated"


# ── get_config ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_config_by_id_and_corrupt_values(redis):
    tenant_id, task_id = uuid4(), uuid4()
    key = mod._config_key(tenant_id, task_id)
    redis.store[key] = {
        "good": json.dumps({"id": "good", "url": "https://peer.example/hook"}),
        "bad": "{not json",
        "list": "[1, 2]",
    }

    assert (await mod.get_config(tenant_id=tenant_id, task_id=task_id, config_id=" good "))["id"] == "good"
    assert await mod.get_config(tenant_id=tenant_id, task_id=task_id, config_id="missing") is None
    assert await mod.get_config(tenant_id=tenant_id, task_id=task_id, config_id="bad") is None
    assert await mod.get_config(tenant_id=tenant_id, task_id=task_id, config_id="list") is None


@pytest.mark.asyncio
async def test_get_config_without_id_returns_single_only(redis):
    tenant_id, task_id = uuid4(), uuid4()
    key = mod._config_key(tenant_id, task_id)

    assert await mod.get_config(tenant_id=tenant_id, task_id=task_id, config_id=None) is None

    redis.store[key] = {"only": json.dumps({"id": "only", "url": "https://peer.example/hook"})}
    got = await mod.get_config(tenant_id=tenant_id, task_id=task_id, config_id=None)
    assert got is not None and got["id"] == "only"

    redis.store[key]["second"] = json.dumps({"id": "second", "url": "https://peer.example/hook2"})
    assert await mod.get_config(tenant_id=tenant_id, task_id=task_id, config_id=None) is None


@pytest.mark.asyncio
async def test_get_config_single_corrupt_returns_none(redis):
    tenant_id, task_id = uuid4(), uuid4()
    redis.store[mod._config_key(tenant_id, task_id)] = {"only": "not-json"}

    assert await mod.get_config(tenant_id=tenant_id, task_id=task_id, config_id=None) is None


# ── list_configs / delete_config ─────────────────────────────


@pytest.mark.asyncio
async def test_list_configs_skips_corrupt_and_sorts_by_id(redis):
    tenant_id, task_id = uuid4(), uuid4()
    key = mod._config_key(tenant_id, task_id)
    redis.store[key] = {
        "b": json.dumps({"id": "b", "url": "https://b/hook"}),
        "a": json.dumps({"id": "a", "url": "https://a/hook"}),
        "corrupt": "{oops",
        "non_dict": "123",
        "no_id": json.dumps({"url": "https://c/hook"}),
    }

    out = await mod.list_configs(tenant_id=tenant_id, task_id=task_id)

    assert [c.get("id") for c in out] == [None, "a", "b"]


@pytest.mark.asyncio
async def test_delete_config_is_idempotent_and_cleans_empty_key(redis):
    tenant_id, task_id = uuid4(), uuid4()
    key = mod._config_key(tenant_id, task_id)
    redis.store[key] = {
        "c1": json.dumps({"id": "c1", "url": "https://a/hook"}),
        "c2": json.dumps({"id": "c2", "url": "https://b/hook"}),
    }

    assert await mod.delete_config(tenant_id=tenant_id, task_id=task_id, config_id=" c1 ") is True
    assert redis.deleted == []

    assert await mod.delete_config(tenant_id=tenant_id, task_id=task_id, config_id="c2") is True
    assert redis.deleted == [key]
    assert key not in redis.store

    assert await mod.delete_config(tenant_id=tenant_id, task_id=task_id, config_id="missing") is False
