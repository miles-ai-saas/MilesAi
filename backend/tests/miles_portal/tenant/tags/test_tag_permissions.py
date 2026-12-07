"""标签接口的权限接线：读写分别要求 ``tag:read`` / ``tag:write``。

守卫理由：标签是对全租户可见的共享字典，写权限若被漏挂，任何登录用户都能改别人的
筛选维度（且改动会立刻影响所有人的 TagPicker）。

这里断言的是**路由上的权限依赖真实生效**，不是 service 里有没有校验 —— 后者容易被
绕过（新增视图直接调 service）。断言走 HTTP 层，读到的是装配后的依赖链。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from miles_core.deps import get_tenant_context
from miles_core.infra.db import get_db
from miles_core.tenant import TenantContext
from miles_portal.tenant.tags.views.tags import router as tags_router
from miles_server.apps.application import create_app
from tests.conftest import disable_platform_risk

_READ_ONLY = frozenset({"tag:read"})


def test_router_declares_expected_paths():
    """先确认被测路由确有这四条 —— 否则下面的 403 可能只是「路径不存在」。"""
    declared = {(route.path, method) for route in tags_router.routes for method in route.methods}
    assert {("/meta", "GET"), ("", "GET"), ("", "POST"), ("/{tag_id}", "DELETE")} <= declared


@asynccontextmanager
async def _client(permissions: frozenset[str]) -> AsyncIterator[AsyncClient]:
    """用指定权限的非超管上下文装配 app；超管会绕过权限校验，测不出接线。"""
    from uuid import uuid4

    with disable_platform_risk():
        app = create_app()

        def override_ctx() -> TenantContext:
            return TenantContext(
                user_id=uuid4(),
                tenant_id=uuid4(),
                username="tester",
                is_superuser=False,
                permissions=permissions,
            )

        async def override_db() -> AsyncIterator[AsyncMock]:
            yield AsyncMock()

        app.dependency_overrides[get_tenant_context] = override_ctx
        app.dependency_overrides[get_db] = override_db
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_read_requires_tag_read():
    """只有 ``tag:read`` 时读接口放行、写接口 403。

    读侧用 ``/meta``（不查库，纯字典）：这里验的是权限接线，不该被 DB 桩的细节干扰。
    """
    async with _client(_READ_ONLY) as client:
        allowed = await client.get("/api/v1/tags/meta")
        assert allowed.status_code == 200, allowed.text

        denied = await client.post("/api/v1/tags", json={"name": "新标签"})
        assert denied.status_code == 403, denied.text


@pytest.mark.asyncio
async def test_write_requires_tag_write():
    """只有 ``tag:write``（无 read）时读接口必须被拒 —— 读写权限不隐含。"""
    async with _client(frozenset({"tag:write"})) as client:
        denied = await client.get("/api/v1/tags/meta")
        assert denied.status_code == 403, denied.text


@pytest.mark.asyncio
async def test_delete_requires_tag_write():
    """删除是最高危操作：缺 ``tag:write`` 必须 403，而不是靠 service 兜。"""
    from uuid import uuid4

    async with _client(_READ_ONLY) as client:
        response = await client.delete(f"/api/v1/tags/{uuid4()}")
        assert response.status_code == 403, response.text
