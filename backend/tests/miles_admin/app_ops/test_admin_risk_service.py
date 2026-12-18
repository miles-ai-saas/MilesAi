"""运营端风控服务（``AdminRiskService``）边界与覆盖测试。

加固点：
1. IP 黑名单唯一约束 ``uk_adm_ip_blacklist_ip_address``：新增前查重映射 409，避免 500；
   IP 去空白后非空且不超过 64 字符。
2. 限流规则更新剔除显式 null（NOT NULL 列）并保留可空描述；名称/路径长度、上限
   （1..10000）与 scope 白名单在服务层校验，越界映射 400。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_admin.app_ops.schemas.enums import RiskSeverity
from miles_admin.app_ops.schemas.risk import (
    IpBlacklistCreate,
    RateLimitRuleCreate,
    RateLimitRuleUpdate,
)
from miles_admin.app_ops.services import risk as risk_mod
from miles_admin.app_ops.services.risk import AdminRiskService, _validate_rule_fields
from miles_common.exceptions import BadRequestError, ConflictError, NotFoundError
from miles_common.schema import PageParams, PageResult


def _risk_event(**over):
    data = {
        "id": uuid4(),
        "event_type": "login_failed",
        "severity": RiskSeverity.HIGH,
        "tenant_id": None,
        "user_id": None,
        "ip_address": "1.1.1.1",
        "detail": {},
        "is_resolved": False,
        "created_at": datetime.now(UTC),
        "deleted_at": None,
    }
    data.update(over)
    return SimpleNamespace(**data)


def _ip_row(**over):
    data = {
        "id": uuid4(),
        "ip_address": "1.1.1.1",
        "reason": "abuse",
        "is_active": True,
        "created_at": datetime.now(UTC),
    }
    data.update(over)
    return SimpleNamespace(**data)


def _rule_row(**over):
    data = {
        "id": uuid4(),
        "name": "登录限流",
        "path_pattern": "/api/v1/auth/**",
        "limit_per_minute": 60,
        "scope": "ip",
        "is_active": True,
        "description": None,
    }
    data.update(over)
    return SimpleNamespace(**data)


def _service():
    db = AsyncMock()
    svc = AdminRiskService(db)
    svc.risk_events = AsyncMock()
    svc.ip_blacklist = AsyncMock()
    svc.rate_limits = AsyncMock()
    return svc, db


@pytest.fixture(autouse=True)
def _invalidate(monkeypatch):
    calls = []
    monkeypatch.setattr(risk_mod.platform_risk_enforcer, "invalidate_cache", lambda: calls.append(1))
    return calls


# ------------------------------------------------------------ 风险事件


@pytest.mark.asyncio
async def test_list_risk_events_with_filters():
    svc, _ = _service()
    event = _risk_event()
    svc.risk_events.list_page = AsyncMock(return_value=PageResult(items=[event], total=1, page=1, size=10))

    out = await svc.list_risk_events(PageParams(page=1, size=10), severity=RiskSeverity.HIGH, resolved=False)

    assert out.total == 1 and out.items[0].event_type == "login_failed"
    filters = svc.risk_events.list_page.await_args.kwargs["filters"]
    assert len(filters) == 2


@pytest.mark.asyncio
async def test_list_risk_events_without_filters():
    svc, _ = _service()
    svc.risk_events.list_page = AsyncMock(return_value=PageResult(items=[], total=0, page=1, size=10))

    await svc.list_risk_events(PageParams(page=1, size=10))

    assert svc.risk_events.list_page.await_args.kwargs["filters"] == []


@pytest.mark.asyncio
async def test_resolve_risk_marks_resolved_and_flushes():
    svc, db = _service()
    event = _risk_event()
    svc.risk_events.get_by_id_or_raise = AsyncMock(return_value=event)

    out = await svc.resolve_risk(event.id)

    assert event.is_resolved is True and out.is_resolved is True
    db.flush.assert_awaited_once()
    svc.risk_events.get_by_id_or_raise.assert_awaited_once_with(event.id, label="风险事件不存在")


@pytest.mark.asyncio
async def test_resolve_risk_missing_raises_not_found():
    svc, _ = _service()
    svc.risk_events.get_by_id_or_raise = AsyncMock(side_effect=NotFoundError("风险事件不存在"))

    with pytest.raises(NotFoundError):
        await svc.resolve_risk(uuid4())


# ------------------------------------------------------------ IP 黑名单


@pytest.mark.asyncio
async def test_list_ip_blacklist_maps_page():
    svc, _ = _service()
    row = _ip_row()
    svc.ip_blacklist.list_page = AsyncMock(return_value=PageResult(items=[row], total=1, page=1, size=10))

    out = await svc.list_ip_blacklist(PageParams(page=1, size=10))

    assert out.items[0].ip_address == "1.1.1.1"


@pytest.mark.asyncio
async def test_add_ip_blacklist_normalizes_and_invalidates(_invalidate):
    svc, db = _service()
    db.scalar = AsyncMock(return_value=None)
    admin_id = uuid4()
    created = _ip_row(ip_address="2.2.2.2")
    svc.ip_blacklist.create = AsyncMock(return_value=created)

    out = await svc.add_ip_blacklist(IpBlacklistCreate(ip_address="  2.2.2.2  ", reason="spam"), admin_id)

    assert out.ip_address == "2.2.2.2"
    svc.ip_blacklist.create.assert_awaited_once_with(ip_address="2.2.2.2", reason="spam", created_by=admin_id)
    assert _invalidate == [1]


@pytest.mark.asyncio
async def test_add_ip_blacklist_duplicate_conflicts_before_insert():
    svc, db = _service()
    db.scalar = AsyncMock(return_value=uuid4())
    svc.ip_blacklist.create = AsyncMock()

    with pytest.raises(ConflictError, match="已在黑名单中"):
        await svc.add_ip_blacklist(IpBlacklistCreate(ip_address="1.1.1.1"), uuid4())

    svc.ip_blacklist.create.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw", "match"),
    [("   ", "IP 地址不能为空"), ("x" * 65, "IP 地址不能超过")],
)
async def test_add_ip_blacklist_rejects_invalid_ip(raw, match):
    svc, db = _service()
    db.scalar = AsyncMock()
    body = IpBlacklistCreate.model_construct(ip_address=raw, reason=None)

    with pytest.raises(BadRequestError, match=match):
        await svc.add_ip_blacklist(body, uuid4())

    db.scalar.assert_not_awaited()


@pytest.mark.asyncio
async def test_toggle_ip_updates_and_invalidates(_invalidate):
    svc, db = _service()
    row = _ip_row(is_active=True)
    svc.ip_blacklist.get_by_id_or_raise = AsyncMock(return_value=row)

    out = await svc.toggle_ip(row.id, False)

    assert row.is_active is False and out.is_active is False
    db.flush.assert_awaited_once()
    assert _invalidate == [1]


# ------------------------------------------------------------ 限流规则


@pytest.mark.asyncio
async def test_list_rate_limits_maps_page():
    svc, _ = _service()
    row = _rule_row()
    svc.rate_limits.list_page = AsyncMock(return_value=PageResult(items=[row], total=1, page=1, size=10))

    out = await svc.list_rate_limits(PageParams(page=1, size=10))

    assert out.items[0].name == "登录限流"


@pytest.mark.asyncio
async def test_create_rate_limit_validates_and_invalidates(_invalidate):
    svc, _ = _service()
    created = _rule_row()
    svc.rate_limits.create = AsyncMock(return_value=created)

    out = await svc.create_rate_limit(RateLimitRuleCreate(name=" 登录限流 ", path_pattern=" /api/** ", limit_per_minute=10))

    assert out.id == created.id
    svc.rate_limits.create.assert_awaited_once_with(
        name="登录限流",
        path_pattern="/api/**",
        limit_per_minute=10,
        scope="ip",
        description=None,
    )
    assert _invalidate == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("over", "match"),
    [
        ({"name": "   "}, "规则名称不能为空"),
        ({"name": "x" * 129}, "规则名称不能超过"),
        ({"path_pattern": "   "}, "路径匹配模式不能为空"),
        ({"path_pattern": "x" * 256}, "路径匹配模式不能超过"),
        ({"scope": "user"}, "scope"),
        ({"limit_per_minute": 0}, "1..10000"),
        ({"limit_per_minute": 10001}, "1..10000"),
        ({"limit_per_minute": True}, "1..10000"),
    ],
)
async def test_create_rate_limit_rejects_invalid_fields(over, match):
    svc, _ = _service()
    svc.rate_limits.create = AsyncMock()
    base = {
        "name": "登录限流",
        "path_pattern": "/api/**",
        "limit_per_minute": 60,
        "scope": "ip",
        "description": None,
    }
    base.update(over)
    body = RateLimitRuleCreate.model_construct(**base)

    with pytest.raises(BadRequestError, match=match):
        await svc.create_rate_limit(body)

    svc.rate_limits.create.assert_not_awaited()


def test_validate_rule_fields_rejects_non_int_limit():
    with pytest.raises(BadRequestError, match=r"1\.\.10000"):
        _validate_rule_fields({"limit_per_minute": "60"})


@pytest.mark.asyncio
async def test_update_rate_limit_strips_explicit_nulls_and_keeps_description(_invalidate):
    svc, db = _service()
    row = _rule_row()
    svc.rate_limits.get_by_id_or_raise = AsyncMock(return_value=row)

    await svc.update_rate_limit(
        row.id,
        RateLimitRuleUpdate(name=" 新规则 ", path_pattern=None, limit_per_minute=None, description=None),
    )

    assert row.name == "新规则"
    db.flush.assert_awaited_once()
    assert _invalidate == [1]


@pytest.mark.asyncio
async def test_update_rate_limit_validates_changed_fields():
    svc, _ = _service()
    row = _rule_row()
    svc.rate_limits.get_by_id_or_raise = AsyncMock(return_value=row)

    with pytest.raises(BadRequestError, match="规则名称不能为空"):
        await svc.update_rate_limit(row.id, RateLimitRuleUpdate(name="  "))

    with pytest.raises(BadRequestError, match=r"1\.\.10000"):
        await svc.update_rate_limit(row.id, RateLimitRuleUpdate.model_construct(limit_per_minute=0))


@pytest.mark.asyncio
async def test_update_rate_limit_missing_raises_not_found():
    svc, _ = _service()
    svc.rate_limits.get_by_id_or_raise = AsyncMock(side_effect=NotFoundError("规则不存在"))

    with pytest.raises(NotFoundError):
        await svc.update_rate_limit(uuid4(), RateLimitRuleUpdate(name="x"))
