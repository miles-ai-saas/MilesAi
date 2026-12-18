"""分类视图（``categories/views/categories.py``）domain 校验与权限检查测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from miles_common.exceptions import BadRequestError
from miles_portal.tenant.categories.services.category import CategoryService
from miles_portal.tenant.categories.views import categories as views


@pytest.fixture
def svc(monkeypatch):
    fake = SimpleNamespace(
        get_meta=AsyncMock(return_value="meta"),
        list_categories=AsyncMock(return_value=["c"]),
    )
    monkeypatch.setattr(views, "_svc", lambda db, ctx: fake)
    return fake


class _Ctx:
    def __init__(self):
        self.required: list[str] = []

    def require_permission(self, perm: str) -> None:
        self.required.append(perm)


CTX = _Ctx()
DB = object()


def test_svc_factory_builds_service():
    assert isinstance(views._svc(DB, CTX), CategoryService)


@pytest.mark.asyncio
async def test_meta_uses_default_tenant_context(svc):
    assert (await views.categories_meta(ctx=CTX, db=DB)).data == "meta"
    svc.get_meta.assert_awaited_once()


@pytest.mark.parametrize(
    ("domain", "expected_perm"),
    [
        ("agent", "agent:read"),
        (" AGENT ", "agent:read"),
        ("prompt", "prompt:read"),
        ("skill", "skill:read"),
        ("tool", "tools:read"),
    ],
)
@pytest.mark.asyncio
async def test_list_categories_checks_domain_permission(svc, domain, expected_perm):
    ctx = _Ctx()

    resp = await views.list_categories(domain=domain, ctx=ctx, db=DB)

    assert ctx.required == [expected_perm]
    svc.list_categories.assert_awaited_once_with(domain.strip().lower())
    assert resp.data == ["c"]


@pytest.mark.asyncio
async def test_list_categories_rejects_unknown_domain(svc):
    with pytest.raises(BadRequestError, match="domain 须为"):
        await views.list_categories(domain="unknown", ctx=_Ctx(), db=DB)
    svc.list_categories.assert_not_awaited()
