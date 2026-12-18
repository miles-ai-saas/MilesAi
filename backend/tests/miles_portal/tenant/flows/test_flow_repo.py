"""``flows/repositories/flow.py`` 仓储分支测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_portal.tenant.flows.repositories.flow import FlowRepository, FlowVersionRepository


def _result(*, scalar_one=None, scalars_rows=None):
    return SimpleNamespace(
        scalar_one_or_none=lambda: scalar_one,
        scalars=lambda: SimpleNamespace(all=lambda: list(scalars_rows or [])),
    )


@pytest.mark.asyncio
async def test_flow_repository_queries_and_sql():
    db = AsyncMock()
    repo = FlowRepository(db)
    flow = SimpleNamespace(id=uuid4())
    version = SimpleNamespace(id=uuid4(), version=2)
    captured: list[str] = []

    async def fake_execute(stmt):
        captured.append(" ".join(str(stmt).split()))
        if len(captured) == 1:
            return _result(scalar_one=flow)
        if len(captured) == 2:
            return _result(scalar_one=version)
        return _result(scalars_rows=[version])

    db.execute = fake_execute

    assert await repo.get_with_versions(flow.id) is flow
    assert await repo.get_version(flow.id, 2) is version
    assert await repo.list_versions(flow.id) == [version]

    assert "flow_flows.id = " in captured[0]
    assert "flow_versions.deleted_at IS NULL" in captured[1]
    assert "flow_versions.version = " in captured[1]
    assert "flow_versions.deleted_at IS NULL" in captured[2]
    assert "ORDER BY flow_versions.version DESC" in captured[2]


def test_flow_version_repository_binds_model():
    db = object()
    assert FlowVersionRepository(db).model.__name__ == "FlowVersion"
