"""工作台概览的按权限计数：无读权限的模块必须保持 0，而不是「照数不误」。

守卫理由：``/api/v1/workbench/overview`` 是首页唯一的聚合接口，一次返回智能体 / 知识库 /
流程 / 提示词 / 模型 / 任务六类计数。它不走 ``require_permissions``，而是**按字段**在
service 里 ``ctx.has_permission(...)`` 判断 —— 漏一个 ``if`` 就等于把该模块的规模泄露给
所有登录用户（数量本身也是信息：看得见「有 312 个智能体」就知道租户规模）。

这里把 ``_scalar_count`` 换成计数器桩，断言「没权限的字段既不查库、也不出现在结果里」，
比断言最终数字更能说明问题：查库次数直接反映越权面。
"""

from __future__ import annotations

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_core.tenant import TenantContext
from miles_portal.tenant.workbench.schemas.overview import WorkbenchOverviewOut
from miles_portal.tenant.workbench.services.overview import WorkbenchOverviewService


def _ctx(permissions: frozenset[str], *, is_superuser: bool = False) -> TenantContext:
    return TenantContext(
        user_id=uuid4(),
        tenant_id=uuid4(),
        username="tester",
        is_superuser=is_superuser,
        permissions=permissions,
    )


class _Counter:
    """替身：记录被查了哪些模型，固定返回 7。"""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def __call__(self, model, *where) -> int:
        self.calls.append(model.__name__)
        return 7


@pytest.mark.asyncio
async def test_fields_without_permission_stay_zero_and_are_not_queried():
    """只有 ``flow:read`` 时：flows 有数，其余五个字段为 0 且一次都没查库。"""
    service = WorkbenchOverviewService(AsyncMock(), _ctx(frozenset({"flow:read"})))
    counter = _Counter()
    service._scalar_count = counter  # type: ignore[method-assign]

    out = await service.overview()

    assert out.flows == 7
    assert counter.calls == ["Flow"], f"只有 flow:read 却查了：{counter.calls}"
    dumped = out.model_dump()
    assert {key: value for key, value in dumped.items() if key != "flows"} == {key: 0 for key in dumped if key != "flows"}


@pytest.mark.asyncio
async def test_no_permission_queries_nothing():
    """零权限用户拿到全 0，且不产生任何查询。"""
    service = WorkbenchOverviewService(AsyncMock(), _ctx(frozenset()))
    counter = _Counter()
    service._scalar_count = counter  # type: ignore[method-assign]

    out = await service.overview()

    assert counter.calls == []
    assert out == WorkbenchOverviewOut()


@pytest.mark.asyncio
async def test_all_read_permissions_query_every_module():
    """六项读权限齐全时六个字段都要有数 —— 防止新增字段时忘了接权限判断。"""
    permissions = frozenset({"agent:read", "kb:read", "flow:read", "prompt:read", "model:read", "task:read"})
    service = WorkbenchOverviewService(AsyncMock(), _ctx(permissions))
    counter = _Counter()
    service._scalar_count = counter  # type: ignore[method-assign]

    out = await service.overview()

    assert out.model_dump() == {"agents": 7, "kbs": 7, "flows": 7, "prompts": 7, "models": 7, "tasks": 7}
    assert sorted(counter.calls) == ["Agent", "CeleryTaskRecord", "Flow", "KnowledgeBase", "ModelConfig", "PromptTemplate"]
