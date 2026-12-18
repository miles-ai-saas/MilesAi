"""工作台概览视图（``workbench/views/overview.py``）路由分发测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from miles_portal.tenant.workbench.views import overview as views

CTX = object()
DB = object()


@pytest.mark.asyncio
async def test_workbench_overview_delegates(monkeypatch):
    created: list[SimpleNamespace] = []

    class _Service:
        def __init__(self, db, ctx):
            self.overview = AsyncMock(return_value="overview")
            created.append(self)

    monkeypatch.setattr(views, "WorkbenchOverviewService", _Service)

    resp = await views.workbench_overview(ctx=CTX, db=DB)

    assert resp.data == "overview"
    created[0].overview.assert_awaited_once()
