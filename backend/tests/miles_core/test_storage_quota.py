"""租户存储计量（``miles_core.storage_quota``）。

这四件事在下沉前是 ``kb.services.quota`` 的一部分，被 ``attachments``、``generative``、
``media_assets`` 三个域跨域引用 —— 而它们统计的是「知识库文档 + 附件」的全租户存储，
并不是知识库专属。下沉后它成了跨域共用件，故在此独立覆盖，不再依赖某个域的测试目录。

重点守两条容易漂的语义：

1. ``apply_storage_delta`` 用**重算**而非累加 —— 上传失败或删除后再传，累加会漂移；
2. 边界判断用「投影后取整 MB」比较，恰好等于上限时**不许**拒（差一个字节就误拒是全站上传故障）。
"""

from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, ForbiddenError
from miles_core.models.platform.tenant import Tenant
from miles_core.storage_quota import apply_storage_delta, assert_can_upload_bytes

_MB = 1024 * 1024


def _tenant(max_storage_mb: int) -> Tenant:
    return Tenant(id=uuid4(), name="t", max_knowledge_bases=10, max_storage_mb=max_storage_mb)


def _db(tenant: Tenant) -> AsyncMock:
    db = AsyncMock()
    db.get = AsyncMock(return_value=tenant)
    return db


@pytest.mark.asyncio
async def test_empty_file_rejected_before_any_query():
    """空文件必须先拒，且不查库 —— 否则会白读一次租户与存储合计。"""
    db = _db(_tenant(1024))
    with pytest.raises(BadRequestError, match="文件内容为空"):
        await assert_can_upload_bytes(db, uuid4(), 0)
    db.get.assert_not_called()


@pytest.mark.asyncio
async def test_single_file_over_limit_rejected():
    db = _db(_tenant(1024))
    with (
        patch("miles_core.storage_quota.get_max_file_mb", new_callable=AsyncMock, return_value=50),
        patch("miles_core.storage_quota.sum_storage_bytes", new_callable=AsyncMock, return_value=0),
    ):
        with pytest.raises(BadRequestError, match="单文件不能超过 50 MB"):
            await assert_can_upload_bytes(db, uuid4(), 51 * _MB)


@pytest.mark.asyncio
async def test_exactly_at_storage_limit_is_allowed():
    """已用 9MB、上限 10MB、再传 1MB：投影恰好 10MB，必须放行（差一字节误拒即全站上传失败）。"""
    db = _db(_tenant(10))
    with (
        patch("miles_core.storage_quota.get_max_file_mb", new_callable=AsyncMock, return_value=50),
        patch("miles_core.storage_quota.sum_storage_bytes", new_callable=AsyncMock, return_value=9 * _MB),
    ):
        await assert_can_upload_bytes(db, uuid4(), _MB)


@pytest.mark.asyncio
async def test_one_byte_over_storage_limit_is_rejected():
    db = _db(_tenant(10))
    with (
        patch("miles_core.storage_quota.get_max_file_mb", new_callable=AsyncMock, return_value=50),
        patch("miles_core.storage_quota.sum_storage_bytes", new_callable=AsyncMock, return_value=9 * _MB),
    ):
        with pytest.raises(ForbiddenError, match="存储空间不足"):
            await assert_can_upload_bytes(db, uuid4(), _MB + 1)


@pytest.mark.asyncio
async def test_missing_tenant_is_forbidden():
    db = AsyncMock()
    db.get = AsyncMock(return_value=None)
    with (
        patch("miles_core.storage_quota.get_max_file_mb", new_callable=AsyncMock, return_value=50),
        patch("miles_core.storage_quota.sum_storage_bytes", new_callable=AsyncMock, return_value=0),
    ):
        with pytest.raises(ForbiddenError, match="租户不存在"):
            await assert_can_upload_bytes(db, uuid4(), 1024)


@pytest.mark.asyncio
async def test_apply_delta_recomputes_instead_of_accumulating():
    """已写死 ``storage_used_mb=999`` 的脏值必须被实际用量覆盖，而不是在其上累加。"""
    tenant = _tenant(1024)
    tenant.storage_used_mb = 999
    db = _db(tenant)

    with patch("miles_core.storage_quota.sum_storage_bytes", new_callable=AsyncMock, return_value=3 * _MB):
        await apply_storage_delta(db, tenant.id, _MB)

    assert tenant.storage_used_mb == 3
    db.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_apply_delta_zero_still_recomputes():
    """``delta=0`` 是删除路径的传参（内容已删除），必须照样重算。

    早先这里写的是「0 表示内容已删除，请重算」却在开头直接 return ——
    而文档删除、附件删除传的正是 0，于是 ``storage_used_mb`` 永远停在删除前的值，
    腾出的空间再也不会还回去。计量口径既然是全量重算，任何调用都要算。
    """
    tenant = _tenant(1024)
    tenant.storage_used_mb = 999
    db = _db(tenant)

    with patch("miles_core.storage_quota.sum_storage_bytes", new_callable=AsyncMock, return_value=_MB):
        await apply_storage_delta(db, tenant.id, 0)

    assert tenant.storage_used_mb == 1
    db.flush.assert_awaited_once()
