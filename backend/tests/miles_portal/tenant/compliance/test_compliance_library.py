"""词库 CRUD：名称唯一、软删同名复活、词条计数与批量组装。

``un_cmp_word_libraries_tenant_name`` 是**不带** ``deleted_at`` 条件的普通唯一约束，
因此这些场景在真机上必然踩到：
- 建同名库 / 改名撞同名 → 以前是 IntegrityError 冒 500；
- 删掉「政策词库」再建同名库 → 同名软删行还占着约束，以前同样 500
  （``ensure_default_library`` 删过默认词库后必踩）；
- 名称 ``"   "`` 能过 ``min_length=1``，strip 后落库就是一条无名词库。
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
from miles_core.models.compliance.models import DEFAULT_WORD_LIBRARY_NAME, WordLibrary
from miles_core.tenant import TenantContext
from miles_portal.tenant.compliance.schemas.compliance import WordLibraryCreate, WordLibraryUpdate
from miles_portal.tenant.compliance.services.compliance import library as library_mod
from miles_portal.tenant.compliance.services.compliance.service import ComplianceService

TENANT = uuid4()


def make_ctx(*, is_superuser: bool = False, tenant_id=None) -> TenantContext:  # noqa: ANN001
    return TenantContext(
        user_id=uuid4(),
        tenant_id=tenant_id or TENANT,
        username="tester",
        is_superuser=is_superuser,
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


@pytest.fixture
def env():  # noqa: ANN001
    db = AsyncMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    db.refresh = AsyncMock()
    db.rollback = AsyncMock()
    return SimpleNamespace(db=db, ctx=make_ctx())


def service(env) -> ComplianceService:  # noqa: ANN001
    return ComplianceService(env.db, env.ctx)


class _Result:
    """模拟 SQLAlchemy Result：既可 ``.scalars()`` 也可直接取单行。"""

    def __init__(self, values: list) -> None:
        self._values = values

    def scalars(self) -> _Result:
        return self

    def all(self) -> list:
        return self._values

    def first(self):
        return self._values[0] if self._values else None

    def scalar_one_or_none(self):
        return self._values[0] if self._values else None


def rows(values: list) -> _Result:
    return _Result(values)


def one(value) -> SimpleNamespace:  # noqa: ANN001
    return SimpleNamespace(scalar_one_or_none=lambda: value)


def unique_violation() -> IntegrityError:
    return IntegrityError("INSERT ...", {}, Exception("duplicate key value violates unique constraint"))


# --------------------------------------------------------------------------- #
# create_library
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_create_library_strips_name_and_scopes_tenant(env) -> None:  # noqa: ANN001
    env.db.execute = AsyncMock(return_value=rows([]))
    env.db.execute.side_effect = [rows([]), rows([])]  # 查重 + _word_counts
    svc = service(env)
    svc.library_out = AsyncMock(return_value="out")

    got = await svc.create_library(WordLibraryCreate(name="  政策词库  "))

    row = env.db.add.call_args.args[0]
    assert row.name == "政策词库"
    assert row.tenant_id == TENANT, "词库必须落在当前租户"
    assert got == "out"


@pytest.mark.asyncio
async def test_create_library_rejects_blank_name(env) -> None:  # noqa: ANN001
    """``"   "`` 能过 ``min_length=1``，但落库就是一条无名词库。"""
    with pytest.raises(BadRequestError, match="词库名称不能为空"):
        await service(env).create_library(WordLibraryCreate(name="   "))

    env.db.add.assert_not_called()


@pytest.mark.asyncio
async def test_create_library_conflicts_on_live_duplicate(env) -> None:  # noqa: ANN001
    env.db.execute = AsyncMock(return_value=rows([fake_lib()]))

    with pytest.raises(ConflictError, match="已存在"):
        await service(env).create_library(WordLibraryCreate(name="政策词库"))


@pytest.mark.asyncio
async def test_create_library_revives_soft_deleted_same_name(env) -> None:  # noqa: ANN001
    """删掉再建同名库必须复活旧行：否则撞唯一约束冒 500。"""
    dead = fake_lib(name="政策词库", deleted_at=datetime(2026, 12, 1, tzinfo=UTC), description="旧")
    env.db.execute = AsyncMock(return_value=rows([dead]))
    svc = service(env)
    svc.library_out = AsyncMock(return_value="out")

    await svc.create_library(WordLibraryCreate(name="政策词库", description="新", is_active=False, sort_order=5))

    assert dead.deleted_at is None
    assert dead.description == "新"
    assert dead.is_active is False
    assert dead.sort_order == 5
    assert dead.id is not None
    env.db.add.assert_not_called(), "复活路径不能再插一行同名库"


@pytest.mark.asyncio
async def test_create_library_maps_race_to_conflict(env) -> None:  # noqa: ANN001
    env.db.execute = AsyncMock(return_value=rows([]))
    env.db.flush = AsyncMock(side_effect=unique_violation())

    with pytest.raises(ConflictError, match="已存在"):
        await service(env).create_library(WordLibraryCreate(name="政策词库"))

    env.db.rollback.assert_awaited()


# --------------------------------------------------------------------------- #
# update_library
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_update_library_ignores_null_non_nullable(env) -> None:  # noqa: ANN001
    lib = fake_lib()
    env.db.get = AsyncMock(return_value=lib)
    svc = service(env)
    svc.library_out = AsyncMock(return_value="out")

    await svc.update_library(lib.id, WordLibraryUpdate(name=None, is_active=None, sort_order=None, description="新描述"))

    assert lib.name == "政策词库"
    assert lib.is_active is True
    assert lib.sort_order == 0
    assert lib.description == "新描述"


@pytest.mark.asyncio
async def test_update_library_rejects_blank_name(env) -> None:  # noqa: ANN001
    lib = fake_lib()
    env.db.get = AsyncMock(return_value=lib)

    with pytest.raises(BadRequestError, match="词库名称不能为空"):
        await service(env).update_library(lib.id, WordLibraryUpdate(name="   "))


@pytest.mark.asyncio
async def test_update_library_conflicts_on_other_live_name(env) -> None:  # noqa: ANN001
    lib = fake_lib(name="旧名")
    env.db.get = AsyncMock(return_value=lib)
    env.db.execute = AsyncMock(return_value=rows([fake_lib(name="新名")]))

    with pytest.raises(ConflictError, match="已存在"):
        await service(env).update_library(lib.id, WordLibraryUpdate(name="新名"))


@pytest.mark.asyncio
async def test_update_library_conflicts_on_soft_deleted_name(env) -> None:  # noqa: ANN001
    lib = fake_lib(name="旧名")
    env.db.get = AsyncMock(return_value=lib)
    env.db.execute = AsyncMock(return_value=rows([fake_lib(name="新名", deleted_at=datetime(2026, 12, 1, tzinfo=UTC))]))

    with pytest.raises(ConflictError, match="已删除的同名词库"):
        await service(env).update_library(lib.id, WordLibraryUpdate(name="新名"))


@pytest.mark.asyncio
async def test_update_library_allows_same_name(env) -> None:  # noqa: ANN001
    """名称没变时不应触发查重（否则每次保存都白查一次）。"""
    lib = fake_lib(name="政策词库")
    env.db.get = AsyncMock(return_value=lib)
    svc = service(env)
    svc.library_out = AsyncMock(return_value="out")

    await svc.update_library(lib.id, WordLibraryUpdate(name=" 政策词库 "))

    env.db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_library_maps_race_to_conflict(env) -> None:  # noqa: ANN001
    lib = fake_lib(name="旧名")
    env.db.get = AsyncMock(return_value=lib)
    env.db.execute = AsyncMock(return_value=rows([]))
    env.db.flush = AsyncMock(side_effect=unique_violation())

    with pytest.raises(ConflictError, match="已存在"):
        await service(env).update_library(lib.id, WordLibraryUpdate(name="新名"))


# --------------------------------------------------------------------------- #
# get / delete / ensure_default
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_get_library_missing_is_404(env) -> None:  # noqa: ANN001
    env.db.get = AsyncMock(return_value=None)

    with pytest.raises(NotFoundError, match="词库不存在"):
        await service(env).get_library(uuid4())


@pytest.mark.asyncio
async def test_get_library_soft_deleted_is_404(env) -> None:  # noqa: ANN001
    env.db.get = AsyncMock(return_value=fake_lib(deleted_at=datetime(2026, 12, 1, tzinfo=UTC)))

    with pytest.raises(NotFoundError, match="词库不存在"):
        await service(env).get_library(uuid4())


@pytest.mark.asyncio
async def test_get_library_blocks_cross_tenant(env) -> None:  # noqa: ANN001
    from miles_common.exceptions import ForbiddenError

    env.db.get = AsyncMock(return_value=fake_lib(tenant_id=uuid4()))

    with pytest.raises(ForbiddenError):
        await service(env).get_library(uuid4())


@pytest.mark.asyncio
async def test_get_library_allows_superuser(env) -> None:  # noqa: ANN001
    env.db.get = AsyncMock(return_value=fake_lib(tenant_id=uuid4()))
    svc = ComplianceService(env.db, make_ctx(is_superuser=True))
    svc.library_out = AsyncMock(return_value="out")

    assert await svc.get_library(uuid4()) == "out"


@pytest.mark.asyncio
async def test_delete_library_soft_deletes_bindings(env) -> None:  # noqa: ANN001
    lib = fake_lib()
    word_bindings = [SimpleNamespace(deleted_at=None, library_id=lib.id)]
    scan_bindings = [SimpleNamespace(deleted_at=None, library_id=lib.id)]
    env.db.get = AsyncMock(return_value=lib)
    env.db.execute = AsyncMock(side_effect=[rows(word_bindings), rows(scan_bindings)])
    svc = service(env)

    await svc.delete_library(lib.id)

    assert lib.deleted_at is not None
    assert all(b.deleted_at is not None for b in word_bindings)
    assert all(b.deleted_at is not None for b in scan_bindings), "解绑扫描词库，否则已删库仍参与扫描"


@pytest.mark.asyncio
async def test_ensure_default_library_returns_existing(env) -> None:  # noqa: ANN001
    existing = fake_lib(name=DEFAULT_WORD_LIBRARY_NAME)
    env.db.execute = AsyncMock(return_value=rows([existing]))
    svc = service(env)
    svc.library_out = AsyncMock(return_value="out")

    assert await svc.ensure_default_library() == "out"
    env.db.add.assert_not_called()


@pytest.mark.asyncio
async def test_ensure_default_library_revives_after_delete(env) -> None:  # noqa: ANN001
    """关键回归：删掉默认词库后再调种子，以前必定撞唯一约束冒 500。"""
    dead = fake_lib(name=DEFAULT_WORD_LIBRARY_NAME, deleted_at=datetime(2026, 12, 1, tzinfo=UTC))
    env.db.execute = AsyncMock(side_effect=[rows([]), rows([dead])])
    svc = service(env)
    svc.library_out = AsyncMock(return_value="out")

    await svc.ensure_default_library()

    assert dead.deleted_at is None
    env.db.add.assert_not_called()


@pytest.mark.asyncio
async def test_ensure_default_library_creates_when_absent(env) -> None:  # noqa: ANN001
    env.db.execute = AsyncMock(side_effect=[rows([]), rows([])])
    svc = service(env)
    svc.library_out = AsyncMock(return_value="out")

    await svc.ensure_default_library()

    assert env.db.add.call_args.args[0].name == DEFAULT_WORD_LIBRARY_NAME


# --------------------------------------------------------------------------- #
# 列表与计数
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_count_words_returns_zero_when_null(env) -> None:  # noqa: ANN001
    env.db.scalar = AsyncMock(return_value=None)

    assert await service(env).count_words_in_library(uuid4()) == 0


@pytest.mark.asyncio
async def test_word_counts_empty_input_skips_query(env) -> None:  # noqa: ANN001
    assert await service(env)._word_counts([]) == {}
    env.db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_word_counts_batches_single_query(env) -> None:  # noqa: ANN001
    a, b = uuid4(), uuid4()
    env.db.execute = AsyncMock(return_value=SimpleNamespace(all=lambda: [(a, 3), (b, 1)]))

    got = await service(env)._word_counts([a, b])

    assert got == {a: 3, b: 1}
    env.db.execute.assert_awaited_once(), "N 个词库只允许一次 GROUP BY"


@pytest.mark.asyncio
async def test_list_libraries_uses_batch_counts(env) -> None:  # noqa: ANN001
    libs = [fake_lib(), fake_lib()]
    env.db.scalar = AsyncMock(return_value=2)
    env.db.execute = AsyncMock(
        side_effect=[
            rows(libs),
            _Result([(libs[0].id, 7)]),
        ]
    )

    page = await service(env).list_libraries(PageParams(page=1, size=10))

    assert page.total == 2
    assert [i.word_count for i in page.items] == [7, 0], "缺计数的词库要落 0 而不是 None"


@pytest.mark.asyncio
async def test_list_libraries_total_none_becomes_zero(env) -> None:  # noqa: ANN001
    env.db.scalar = AsyncMock(return_value=None)
    env.db.execute = AsyncMock(side_effect=[rows([]), _Result([])])

    page = await service(env).list_libraries(PageParams(page=1, size=10))

    assert page.total == 0


@pytest.mark.asyncio
async def test_list_libraries_query_active_only_filter(env) -> None:  # noqa: ANN001
    env.db.execute = AsyncMock(return_value=rows([fake_lib()]))

    await service(env).list_libraries_query(active_only=True)

    stmt = env.db.execute.await_args.args[0]
    assert "is_active" in str(stmt).lower()


@pytest.mark.asyncio
async def test_list_libraries_filters_tenant_for_normal_user(env) -> None:  # noqa: ANN001
    env.db.scalar = AsyncMock(return_value=0)
    env.db.execute = AsyncMock(side_effect=[rows([]), _Result([])])

    await service(env).list_libraries(PageParams(page=1, size=10))

    stmt = env.db.scalar.await_args.args[0]
    assert TENANT in stmt.compile().params.values()


def test_to_out_overrides_word_count() -> None:
    svc = ComplianceService(AsyncMock(), make_ctx())

    out = svc._to_out(fake_lib(), 9)

    assert out.word_count == 9
    assert isinstance(WordLibrary, type)  # 防 import 被优化掉的占位
    assert library_mod.DEFAULT_WORD_LIBRARY_NAME


@pytest.mark.asyncio
async def test_library_out_counts_words(env) -> None:  # noqa: ANN001
    lib = fake_lib()
    env.db.execute = AsyncMock(return_value=_Result([(lib.id, 3)]))

    out = await service(env).library_out(lib)

    assert out.word_count == 3
