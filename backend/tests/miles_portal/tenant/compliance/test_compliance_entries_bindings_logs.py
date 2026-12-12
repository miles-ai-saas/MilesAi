"""词条多库关联、租户扫描绑定与拦截日志查询。

这三个入口都是「全量覆盖」语义：前端传一份完整集合，后端做差量。差量实现里
最容易出错的正是**软删行**——``un_cmp_library_word_bindings_lib_entry`` 与
``un_cmp_compliance_library_bindings_tenant_lib_scope`` 都不含 ``deleted_at``，
取消勾选后再勾回来，插入新行会直接撞唯一约束冒 500。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from miles_common.exceptions import BadRequestError, ConflictError, NotFoundError
from miles_common.schema import PageParams
from miles_core.models.compliance.constants import SensitiveAction
from miles_core.tenant import TenantContext
from miles_portal.tenant.compliance.schemas.compliance import (
    ComplianceScanBindingsUpdate,
    EntryLibrariesUpdate,
)
from miles_portal.tenant.compliance.services.compliance.service import ComplianceService

TENANT = uuid4()


def make_ctx() -> TenantContext:
    return TenantContext(
        user_id=uuid4(),
        tenant_id=TENANT,
        username="tester",
        is_superuser=False,
        permissions=frozenset(),
    )


def fake_lib(**over) -> SimpleNamespace:
    data = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "name": "政策词库",
        "description": None,
        "is_active": True,
        "sort_order": 0,
        "created_at": datetime(2026, 12, 9, tzinfo=UTC),
        "deleted_at": None,
    }
    data.update(over)
    return SimpleNamespace(**data)


def fake_entry(**over) -> SimpleNamespace:
    data = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "word": "退款诈骗",
        "created_at": datetime(2026, 12, 9, tzinfo=UTC),
        "deleted_at": None,
    }
    data.update(over)
    return SimpleNamespace(**data)


def fake_binding(**over) -> SimpleNamespace:
    data = {
        "id": uuid4(),
        "library_id": uuid4(),
        "entry_id": uuid4(),
        "action": SensitiveAction.WARN,
        "is_active": True,
        "created_at": datetime(2026, 12, 9, tzinfo=UTC),
        "deleted_at": None,
    }
    data.update(over)
    return SimpleNamespace(**data)


class _Result:
    def __init__(self, values: list) -> None:
        self._values = values

    def scalars(self) -> _Result:
        return self

    def all(self) -> list:
        return self._values

    def scalar_one_or_none(self):
        return self._values[0] if self._values else None


@pytest.fixture
def env():  # noqa: ANN001
    db = AsyncMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    db.refresh = AsyncMock()
    db.rollback = AsyncMock()
    db.get = AsyncMock()
    return SimpleNamespace(db=db, ctx=make_ctx())


def service(env) -> ComplianceService:  # noqa: ANN001
    return ComplianceService(env.db, env.ctx)


def unique_violation() -> IntegrityError:
    return IntegrityError("INSERT", "", Exception("duplicate key"))


# --------------------------------------------------------------------------- #
# 词条：读取与多库关联
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_get_entry_returns_library_refs(env) -> None:  # noqa: ANN001
    entry = fake_entry()
    lib = fake_lib()
    binding = fake_binding(library_id=lib.id, entry_id=entry.id)
    env.db.get = AsyncMock(return_value=entry)
    env.db.execute = AsyncMock(return_value=_Result([(binding, lib.name)]))
    svc = service(env)

    out = await svc.get_entry(entry.id)

    assert out.word == "退款诈骗"
    assert out.libraries[0].library_name == "政策词库"
    assert out.libraries[0].binding_id == binding.id


@pytest.mark.asyncio
async def test_get_entry_missing_is_404(env) -> None:  # noqa: ANN001
    env.db.get = AsyncMock(return_value=None)

    with pytest.raises(NotFoundError, match="词条不存在"):
        await service(env).get_entry(uuid4())


@pytest.mark.asyncio
async def test_get_entry_blocks_cross_tenant(env) -> None:  # noqa: ANN001
    from miles_common.exceptions import ForbiddenError

    env.db.get = AsyncMock(return_value=fake_entry(tenant_id=uuid4()))

    with pytest.raises(ForbiddenError):
        await service(env).get_entry(uuid4())


@pytest.mark.asyncio
async def test_set_entry_libraries_adds_and_removes(env) -> None:  # noqa: ANN001
    entry = fake_entry()
    keep, drop = fake_lib(), fake_lib()
    keep_binding = fake_binding(library_id=keep.id, entry_id=entry.id)
    drop_binding = fake_binding(library_id=drop.id, entry_id=entry.id)
    env.db.get = AsyncMock(return_value=entry)
    env.db.execute = AsyncMock(side_effect=[_Result([keep.id]), _Result([keep_binding, drop_binding])])
    svc = service(env)
    svc.entry_out = AsyncMock(return_value="out")

    await svc.set_entry_libraries(entry.id, EntryLibrariesUpdate(library_ids=[keep.id], default_action=SensitiveAction.BLOCK))

    assert drop_binding.deleted_at is not None
    assert keep_binding.deleted_at is None
    env.db.add.assert_not_called()


@pytest.mark.asyncio
async def test_set_entry_libraries_revives_soft_deleted_binding(env) -> None:  # noqa: ANN001
    """关键回归：取消勾选词库后再勾回来，以前撞唯一约束冒 500。"""
    entry = fake_entry()
    lib = fake_lib()
    dead = fake_binding(
        library_id=lib.id,
        entry_id=entry.id,
        action=SensitiveAction.WARN,
        is_active=False,
        deleted_at=datetime(2026, 12, 1, tzinfo=UTC),
    )
    env.db.get = AsyncMock(return_value=entry)
    env.db.execute = AsyncMock(side_effect=[_Result([lib.id]), _Result([dead])])
    svc = service(env)
    svc.entry_out = AsyncMock(return_value="out")

    await svc.set_entry_libraries(entry.id, EntryLibrariesUpdate(library_ids=[lib.id], default_action=SensitiveAction.BLOCK))

    assert dead.deleted_at is None
    assert dead.action == SensitiveAction.BLOCK
    assert dead.is_active is True
    env.db.add.assert_not_called()


@pytest.mark.asyncio
async def test_set_entry_libraries_rejects_missing_library(env) -> None:  # noqa: ANN001
    entry = fake_entry()
    env.db.get = AsyncMock(return_value=entry)
    env.db.execute = AsyncMock(return_value=_Result([uuid4()]))

    with pytest.raises(BadRequestError, match="部分词库不存在"):
        await service(env).set_entry_libraries(entry.id, EntryLibrariesUpdate(library_ids=[uuid4(), uuid4()]))


@pytest.mark.asyncio
async def test_set_entry_libraries_maps_race_to_conflict(env) -> None:  # noqa: ANN001
    entry = fake_entry()
    lib_id = uuid4()
    env.db.get = AsyncMock(return_value=entry)
    env.db.execute = AsyncMock(side_effect=[_Result([lib_id]), _Result([])])
    env.db.flush = AsyncMock(side_effect=unique_violation())

    with pytest.raises(ConflictError, match="并发"):
        await service(env).set_entry_libraries(entry.id, EntryLibrariesUpdate(library_ids=[lib_id]))

    env.db.rollback.assert_awaited()


@pytest.mark.asyncio
async def test_set_entry_libraries_empty_clears_all(env) -> None:  # noqa: ANN001
    entry = fake_entry()
    existing = fake_binding(entry_id=entry.id)
    env.db.get = AsyncMock(return_value=entry)
    env.db.execute = AsyncMock(return_value=_Result([existing]))
    svc = service(env)
    svc.entry_out = AsyncMock(return_value="out")

    await svc.set_entry_libraries(entry.id, EntryLibrariesUpdate(library_ids=[]))

    assert existing.deleted_at is not None
    env.db.execute.assert_awaited_once(), "空集合不需要查词库存在性"


# --------------------------------------------------------------------------- #
# 扫描绑定
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_get_scan_bindings_returns_bound_ids_and_counts(env) -> None:  # noqa: ANN001
    lib_a, lib_b = fake_lib(), fake_lib()
    env.db.execute = AsyncMock(side_effect=[[lib_a, lib_b], [lib_a.id]])
    env.db.execute.side_effect = [
        _Result([lib_a, lib_b]),  # list_libraries_query
        _Result([lib_a.id]),  # 已绑定
        _Result([(lib_a.id, 4)]),  # 词条计数
    ]
    svc = service(env)

    out = await svc.get_scan_bindings()

    assert out.library_ids == [lib_a.id]
    assert [lib.word_count for lib in out.libraries] == [4, 0]


@pytest.mark.asyncio
async def test_set_scan_bindings_binds_and_unbinds(env) -> None:  # noqa: ANN001
    keep, drop = fake_lib(), fake_lib()
    keep_row = SimpleNamespace(library_id=keep.id, deleted_at=None)
    drop_row = SimpleNamespace(library_id=drop.id, deleted_at=None)
    env.db.execute = AsyncMock(side_effect=[_Result([keep.id]), _Result([keep_row, drop_row])])
    svc = service(env)
    svc.get_scan_bindings = AsyncMock(return_value="out")

    assert await svc.set_scan_bindings(ComplianceScanBindingsUpdate(library_ids=[keep.id])) == "out"

    assert drop_row.deleted_at is not None
    assert keep_row.deleted_at is None
    env.db.add.assert_not_called()


@pytest.mark.asyncio
async def test_set_scan_bindings_revives_soft_deleted(env) -> None:  # noqa: ANN001
    """关键回归：停用某词库的扫描后再启用，以前撞唯一约束冒 500。"""
    lib = fake_lib()
    dead = SimpleNamespace(library_id=lib.id, deleted_at=datetime(2026, 12, 1, tzinfo=UTC))
    env.db.execute = AsyncMock(side_effect=[_Result([lib.id]), _Result([dead])])
    svc = service(env)
    svc.get_scan_bindings = AsyncMock(return_value="out")

    await svc.set_scan_bindings(ComplianceScanBindingsUpdate(library_ids=[lib.id]))

    assert dead.deleted_at is None
    env.db.add.assert_not_called()


@pytest.mark.asyncio
async def test_set_scan_bindings_rejects_foreign_library(env) -> None:  # noqa: ANN001
    env.db.execute = AsyncMock(return_value=_Result([]))

    with pytest.raises(BadRequestError, match="部分词库不存在或无权访问"):
        await service(env).set_scan_bindings(ComplianceScanBindingsUpdate(library_ids=[uuid4()]))


@pytest.mark.asyncio
async def test_set_scan_bindings_maps_race_to_conflict(env) -> None:  # noqa: ANN001
    lib_id = uuid4()
    env.db.execute = AsyncMock(side_effect=[_Result([lib_id]), _Result([])])
    env.db.flush = AsyncMock(side_effect=unique_violation())

    with pytest.raises(ConflictError, match="并发"):
        await service(env).set_scan_bindings(ComplianceScanBindingsUpdate(library_ids=[lib_id]))

    env.db.rollback.assert_awaited()


@pytest.mark.asyncio
async def test_set_scan_bindings_adds_new_row(env) -> None:  # noqa: ANN001
    lib = fake_lib()
    env.db.execute = AsyncMock(side_effect=[_Result([lib.id]), _Result([])])
    svc = service(env)
    svc.get_scan_bindings = AsyncMock(return_value="out")

    await svc.set_scan_bindings(ComplianceScanBindingsUpdate(library_ids=[lib.id]))

    row = env.db.add.call_args.args[0]
    assert row.library_id == lib.id
    assert row.tenant_id == TENANT
    assert row.scope == "tenant"


# --------------------------------------------------------------------------- #
# 拦截日志
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_list_logs_paginates(env) -> None:  # noqa: ANN001
    log = SimpleNamespace(
        id=uuid4(),
        tenant_id=TENANT,
        user_id=uuid4(),
        module="agent_chat",
        direction="in",
        matched_word="退款",
        action=SensitiveAction.WARN,
        content_snippet=None,
        created_at=datetime(2026, 12, 9, tzinfo=UTC),
    )
    env.db.scalar = AsyncMock(return_value=1)
    env.db.execute = AsyncMock(return_value=_Result([log]))

    page = await service(env).list_logs(PageParams(page=2, size=5))

    assert page.total == 1
    assert page.items[0].matched_word == "退款"


@pytest.mark.asyncio
async def test_list_logs_total_none_becomes_zero(env) -> None:  # noqa: ANN001
    env.db.scalar = AsyncMock(return_value=None)
    env.db.execute = AsyncMock(return_value=_Result([]))

    page = await service(env).list_logs(PageParams(page=1, size=10))

    assert page.total == 0


@pytest.mark.asyncio
async def test_list_logs_filters_tenant(env) -> None:  # noqa: ANN001
    env.db.scalar = AsyncMock(return_value=0)
    env.db.execute = AsyncMock(return_value=_Result([]))

    await service(env).list_logs(PageParams(page=1, size=10))

    stmt = env.db.scalar.await_args.args[0]
    assert TENANT in stmt.compile().params.values(), "日志必须按租户隔离，否则跨租户可读"
