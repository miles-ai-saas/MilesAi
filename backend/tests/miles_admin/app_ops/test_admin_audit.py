"""运营端审计服务与仓储（``services/audit.py``、``repositories/audit.py``）覆盖测试。

加固点：
1. 审计写入按列宽截断超长 ``action`` / ``resource_type`` / ``resource_id`` /
   ``ip_address`` / ``user_agent``，避免超长请求头导致变更成功后的审计落库 500。
2. 审计查询校验日期区间（开始晚于结束映射 400）。
3. 移除仓储里未使用的 ``_build_filters`` 重复实现。
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_admin.app_ops.repositories.audit import AuditLogRepository
from miles_admin.app_ops.services import audit as audit_mod
from miles_admin.app_ops.services.audit import AdminAuditService, write_audit_log
from miles_common.exceptions import BadRequestError
from miles_common.schema import PageParams, PageResult


def _audit_row(**over):
    data = {
        "id": uuid4(),
        "admin_id": uuid4(),
        "tenant_id": None,
        "action": "tenant.create",
        "resource_type": "tenant",
        "resource_id": "abc",
        "ip_address": "127.0.0.1",
        "user_agent": "pytest",
        "detail": {"k": "v"},
        "created_at": datetime.now(UTC),
    }
    data.update(over)
    return SimpleNamespace(**data)


def _scalars_all(rows):
    return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: list(rows)))


# ===================================================================== 服务层


@pytest.mark.asyncio
async def test_write_audit_log_delegates_to_repository(monkeypatch):
    append = AsyncMock()
    monkeypatch.setattr(audit_mod.AuditLogRepository, "append", append)
    db = AsyncMock()
    admin_id = uuid4()
    tenant_id = uuid4()
    request = SimpleNamespace()

    await write_audit_log(
        db,
        admin_id=admin_id,
        action="tenant.create",
        tenant_id=tenant_id,
        resource_type="tenant",
        resource_id="r1",
        request=request,
        detail={"a": 1},
    )

    append.assert_awaited_once_with(
        admin_id=admin_id,
        action="tenant.create",
        tenant_id=tenant_id,
        resource_type="tenant",
        resource_id="r1",
        request=request,
        detail={"a": 1},
    )


@pytest.mark.asyncio
async def test_date_filters_builds_bounds():
    svc = AdminAuditService(AsyncMock())

    filters = svc._date_filters(created_from=date(2026, 1, 1), created_to=date(2026, 1, 31))

    assert len(filters) == 2
    assert svc._date_filters(created_from=None, created_to=None) == []

    only_from = svc._date_filters(created_from=date(2026, 1, 1), created_to=None)
    assert len(only_from) == 1
    only_to = svc._date_filters(created_from=None, created_to=date(2026, 1, 31))
    assert len(only_to) == 1


@pytest.mark.asyncio
async def test_hydrate_usernames_maps_admin_ids():
    svc = AdminAuditService(AsyncMock())
    admin_id = uuid4()
    rows = [_audit_row(admin_id=admin_id), _audit_row(admin_id=None)]
    svc.repo.load_admin_usernames = AsyncMock(return_value={admin_id: "ops1"})

    out = await svc._hydrate_usernames(rows)

    assert out[0].admin_username == "ops1"
    assert out[1].admin_username is None
    svc.repo.load_admin_usernames.assert_awaited_once_with({admin_id})


@pytest.mark.asyncio
async def test_list_audit_logs_with_filters_and_usernames():
    svc = AdminAuditService(AsyncMock())
    admin_id = uuid4()
    tenant_id = uuid4()
    row = _audit_row(admin_id=admin_id, tenant_id=tenant_id)
    page = PageResult(items=[row], total=1, page=1, size=10)
    svc.repo.list_page = AsyncMock(return_value=page)
    svc.repo.load_admin_usernames = AsyncMock(return_value={admin_id: "ops1"})

    out = await svc.list_audit_logs(
        PageParams(page=1, size=10),
        admin_id=admin_id,
        action="tenant.create",
        tenant_id=tenant_id,
        created_from=date(2026, 1, 1),
        created_to=date(2026, 1, 31),
    )

    assert out.total == 1 and out.items[0].admin_username == "ops1"
    filters = svc.repo.list_page.await_args.kwargs["filters"]
    assert len(filters) == 5


@pytest.mark.asyncio
async def test_list_audit_logs_without_filters_passes_none():
    svc = AdminAuditService(AsyncMock())
    svc.repo.list_page = AsyncMock(return_value=PageResult(items=[], total=0, page=1, size=10))
    svc.repo.load_admin_usernames = AsyncMock(return_value={})

    out = await svc.list_audit_logs(PageParams(page=1, size=10))

    assert out.items == []
    assert svc.repo.list_page.await_args.kwargs["filters"] is None


@pytest.mark.asyncio
async def test_list_audit_logs_rejects_inverted_date_range():
    svc = AdminAuditService(AsyncMock())
    svc.repo.list_page = AsyncMock()

    with pytest.raises(BadRequestError, match="开始日期不能晚于结束日期"):
        await svc.list_audit_logs(
            PageParams(page=1, size=10),
            created_from=date(2026, 2, 1),
            created_to=date(2026, 1, 1),
        )

    svc.repo.list_page.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_meta_maps_actions_and_admins():
    svc = AdminAuditService(AsyncMock())
    admin_id = uuid4()
    svc.repo.list_distinct_actions = AsyncMock(return_value=["a.action", "b.action"])
    svc.repo.list_audit_admins = AsyncMock(return_value=[SimpleNamespace(id=admin_id, username="ops1")])

    out = await svc.get_meta()

    assert out.actions == ["a.action", "b.action"]
    assert out.admins[0].id == admin_id and out.admins[0].username == "ops1"


# ===================================================================== 仓储层


@pytest.mark.asyncio
async def test_repo_append_extracts_request_metadata_and_clips():
    db = AsyncMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    repo = AuditLogRepository(db)
    admin_id = uuid4()
    request = SimpleNamespace(
        client=SimpleNamespace(host="1.2.3.4"),
        headers={"user-agent": "u" * 600},
    )

    row = await repo.append(
        admin_id=admin_id,
        action="a" * 200,
        tenant_id=None,
        resource_type="r" * 100,
        resource_id="i" * 100,
        request=request,
        detail=None,
    )

    assert len(row.action) == 128
    assert len(row.resource_type) == 64
    assert len(row.resource_id) == 64
    assert row.ip_address == "1.2.3.4"
    assert len(row.user_agent) == 512
    assert row.detail == {}
    db.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_repo_append_without_request_and_without_client():
    db = AsyncMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    repo = AuditLogRepository(db)

    row = await repo.append(admin_id=None, action="x", detail={"k": 1})
    assert row.ip_address is None and row.user_agent is None
    assert row.detail == {"k": 1}

    request = SimpleNamespace(client=None, headers={})
    row2 = await repo.append(admin_id=None, action="y", request=request)
    assert row2.ip_address is None and row2.user_agent is None


def test_clip_handles_none_and_short():
    from miles_admin.app_ops.repositories.audit import _clip

    assert _clip(None, 10) is None
    assert _clip("abc", 10) == "abc"
    assert _clip("abcdef", 3) == "abc"


@pytest.mark.asyncio
async def test_repo_list_distinct_actions():
    db = AsyncMock()
    db.execute = AsyncMock(return_value=_scalars_all(["a", "b"]))
    repo = AuditLogRepository(db)

    assert await repo.list_distinct_actions() == ["a", "b"]


@pytest.mark.asyncio
async def test_repo_list_audit_admins():
    db = AsyncMock()
    admins = [SimpleNamespace(id=uuid4(), username="ops1")]
    db.execute = AsyncMock(return_value=_scalars_all(admins))
    repo = AuditLogRepository(db)

    assert await repo.list_audit_admins() == admins


@pytest.mark.asyncio
async def test_repo_load_admin_usernames_empty_and_non_empty():
    db = AsyncMock()
    repo = AuditLogRepository(db)

    assert await repo.load_admin_usernames(set()) == {}
    db.execute.assert_not_awaited()

    aid = uuid4()
    db.execute = AsyncMock(return_value=SimpleNamespace(all=lambda: [(aid, "ops1")]))
    assert await repo.load_admin_usernames({aid}) == {aid: "ops1"}
