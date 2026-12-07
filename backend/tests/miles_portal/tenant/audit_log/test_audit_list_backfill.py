"""租户审计列表的用户名回填：只查本页实际出现的用户，一次批量取回。

守卫理由有两个方向，都是「静默」的：

- **少了**：不回填用户名，前端只能显示 UUID —— 功能缺失但不报错；
- **多了**：为了回填而逐行查（N+1），或者不限定本页 user_id 而把全租户用户捞一遍，
  在审计页这种「一页 100 行、每行都可能不同人」的场景直接把 DB 打满。

另外 ``list_logs`` 的过滤参数必须原样透传给仓储：漏传 ``action`` 会让「按动作筛选」
静默变成「全部动作」—— 查日志时最怕的就是这个。
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_common.schema import PageParams, PageResult
from miles_core.tenant import TenantContext
from miles_portal.tenant.audit_log.models import TenantAuditLog
from miles_portal.tenant.audit_log.services.audit_log import TenantAuditLogService


def _ctx() -> TenantContext:
    return TenantContext(
        user_id=uuid4(),
        tenant_id=uuid4(),
        username="tester",
        is_superuser=False,
        permissions=frozenset({"audit:read"}),
    )


def _row(user_id):
    """构造一行仍在内存里的 ORM 记录。

    ``id`` / ``created_at`` 是 column default / server_default —— 不 flush 就不会被填，
    而 ``TenantAuditLogOut`` 要求两者非空，故这里显式给值。
    """
    from datetime import UTC, datetime

    return TenantAuditLog(
        id=uuid4(),
        created_at=datetime.now(UTC),
        tenant_id=uuid4(),
        user_id=user_id,
        action="agent.create",
        resource_type="agent",
        resource_id="x",
        ip_address="127.0.0.1",
        user_agent="pytest",
        detail={},
    )


@pytest.mark.asyncio
async def test_usernames_are_filled_in_one_batch():
    """三个不同用户 → 一次 ``execute``、三个用户名都回填。"""
    user_a, user_b, user_c = uuid4(), uuid4(), uuid4()
    page = PageResult(items=[_row(user_a), _row(user_b), _row(user_c)], total=3, page=1, size=10)

    db = AsyncMock()
    db.execute.return_value.all = MagicMock(return_value=[(user_a, "alice"), (user_b, "bob"), (user_c, "carol")])

    service = TenantAuditLogService(db, _ctx())
    service.repo = AsyncMock()
    service.repo.list_by_tenant.return_value = page

    result = await service.list_logs(PageParams(page=1, size=10))

    assert db.execute.await_count == 1, f"回填用户名应只查一次，实际 {db.execute.await_count} 次"
    assert [item.username for item in result.items] == ["alice", "bob", "carol"]
    assert result.total == 3


@pytest.mark.asyncio
async def test_no_user_id_means_no_lookup():
    """整页都没有 user_id（系统动作）时不该发起任何查询。"""
    page = PageResult(items=[_row(None), _row(None)], total=2, page=1, size=10)
    db = AsyncMock()
    service = TenantAuditLogService(db, _ctx())
    service.repo = AsyncMock()
    service.repo.list_by_tenant.return_value = page

    result = await service.list_logs(PageParams(page=1, size=10))

    assert db.execute.await_count == 0, "无 user_id 时不应查用户表"
    assert [item.username for item in result.items] == [None, None]


@pytest.mark.asyncio
async def test_missing_user_leaves_username_empty():
    """用户已被删除（回填查不到）时 username 保持 None，不能让整页报错。"""
    ghost = uuid4()
    page = PageResult(items=[_row(ghost)], total=1, page=1, size=10)
    db = AsyncMock()
    db.execute.return_value.all = MagicMock(return_value=[])
    service = TenantAuditLogService(db, _ctx())
    service.repo = AsyncMock()
    service.repo.list_by_tenant.return_value = page

    result = await service.list_logs(PageParams(page=1, size=10))

    assert result.items[0].username is None


@pytest.mark.asyncio
async def test_filters_are_forwarded_to_repository():
    """三个过滤条件必须原样透传；漏传就等于静默取消筛选。"""
    db = AsyncMock()
    service = TenantAuditLogService(db, _ctx())
    service.repo = AsyncMock()
    service.repo.list_by_tenant.return_value = PageResult(items=[], total=0, page=2, size=20)
    user_id = uuid4()

    await service.list_logs(PageParams(page=2, size=20), user_id=user_id, action="agent.create", resource_type="agent")

    _, kwargs = service.repo.list_by_tenant.await_args
    assert kwargs == {"page": 2, "size": 20, "user_id": user_id, "action": "agent.create", "resource_type": "agent"}
