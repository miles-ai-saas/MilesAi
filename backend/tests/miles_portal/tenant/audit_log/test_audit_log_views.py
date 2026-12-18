"""租户审计视图（``audit_log/views/audit_log.py``）路由分发与分页透传测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_common.schema import PageParams, PageResult
from miles_portal.tenant.audit_log.services.audit_log import TenantAuditLogService
from miles_portal.tenant.audit_log.views import audit_log as views

PAGE = PageParams(page=2, size=5)
CTX = object()
DB = object()


@pytest.fixture
def svc(monkeypatch):
    fake = SimpleNamespace(
        get_meta=AsyncMock(return_value="meta"),
        list_logs=AsyncMock(return_value=PageResult(items=["log"], total=1, page=2, size=5)),
    )
    monkeypatch.setattr(views, "_svc", lambda db, ctx: fake)
    return fake


def test_svc_factory_builds_service():
    assert isinstance(views._svc(DB, CTX), TenantAuditLogService)


@pytest.mark.asyncio
async def test_meta(svc):
    assert (await views.audit_meta(ctx=CTX, db=DB)).data == "meta"
    svc.get_meta.assert_awaited_once()


@pytest.mark.asyncio
async def test_list_passes_filters_and_pagination(svc):
    user_id = uuid4()

    resp = await views.list_audit_logs(
        params=PAGE,
        user_id=user_id,
        action="create",
        resource_type="agent",
        ctx=CTX,
        db=DB,
    )

    svc.list_logs.assert_awaited_once_with(
        PAGE,
        user_id=user_id,
        action="create",
        resource_type="agent",
    )
    assert resp.data.items == ["log"] and resp.data.page == 2 and resp.data.size == 5
