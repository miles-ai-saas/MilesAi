"""库内词条绑定：重复词、软删复活、批量去重与 NOT NULL 列。

真实运维里最高频的两步是「删掉一个词」和「重新加回来」，而
``un_cmp_library_word_bindings_lib_entry`` 不含 ``deleted_at``：
以前删了再加必然撞唯一约束冒 500。批量接口则每个词打 3~4 次库，
200 词的批次接近上千次往返。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from miles_common.exceptions import BadRequestError, NotFoundError
from miles_common.schema import PageParams
from miles_core.models.compliance.constants import SensitiveAction
from miles_core.tenant import TenantContext
from miles_portal.tenant.compliance.schemas.compliance import (
    LibraryWordBatchCreate,
    LibraryWordCreate,
    LibraryWordUpdate,
)
from miles_portal.tenant.compliance.services.compliance import library_words as lw_mod
from miles_portal.tenant.compliance.services.compliance.service import ComplianceService

TENANT = uuid4()


def make_ctx(*, is_superuser: bool = False) -> TenantContext:
    return TenantContext(
        user_id=uuid4(),
        tenant_id=TENANT,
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


def fake_entry(**over) -> SimpleNamespace:
    data = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "word": "退款诈骗",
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
    db.refresh = AsyncMock()
    db.rollback = AsyncMock()
    db.get = AsyncMock()

    async def _flush() -> None:
        # 模拟 DB 默认值：flush 后新行才有 id / created_at
        for call in db.add.call_args_list:
            row = call.args[0]
            if getattr(row, "id", None) is None:
                row.id = uuid4()
            if getattr(row, "created_at", None) is None:
                row.created_at = datetime(2026, 12, 9, tzinfo=UTC)

    db.flush = AsyncMock(side_effect=_flush)
    return SimpleNamespace(db=db, ctx=make_ctx())


def service(env) -> ComplianceService:  # noqa: ANN001
    return ComplianceService(env.db, env.ctx)


# --------------------------------------------------------------------------- #
# list_library_words
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_list_words_paginates(env) -> None:  # noqa: ANN001
    lib = fake_lib()
    binding = fake_binding(library_id=lib.id)
    env.db.get = AsyncMock(return_value=lib)
    env.db.scalar = AsyncMock(return_value=3)
    env.db.execute = AsyncMock(return_value=_Result([(binding, "退款诈骗")]))
    svc = service(env)

    page = await svc.list_library_words(lib.id, PageParams(page=2, size=2))

    assert page.total == 3
    assert page.items[0].word == "退款诈骗"
    assert page.items[0].action == SensitiveAction.WARN


@pytest.mark.asyncio
async def test_list_words_total_none_becomes_zero(env) -> None:  # noqa: ANN001
    env.db.get = AsyncMock(return_value=fake_lib())
    env.db.scalar = AsyncMock(return_value=None)
    env.db.execute = AsyncMock(return_value=_Result([]))

    page = await service(env).list_library_words(uuid4(), PageParams(page=1, size=10))

    assert page.total == 0


# --------------------------------------------------------------------------- #
# add_library_word
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_add_word_creates_entry_and_binding(env, monkeypatch) -> None:  # noqa: ANN001
    lib = fake_lib()
    entry = fake_entry()
    env.db.execute = AsyncMock(return_value=_Result([]))
    monkeypatch.setattr(lw_mod, "get_or_create_entry", AsyncMock(return_value=entry))
    svc = service(env)
    svc.get_library_or_raise = AsyncMock(return_value=lib)

    out = await svc.add_library_word(lib.id, LibraryWordCreate(word="退款诈骗", action=SensitiveAction.BLOCK))

    row = env.db.add.call_args.args[0]
    assert row.entry_id == entry.id
    assert row.action == SensitiveAction.BLOCK
    assert out.word == "退款诈骗"


@pytest.mark.asyncio
async def test_add_word_rejects_live_duplicate(env, monkeypatch) -> None:  # noqa: ANN001
    lib = fake_lib()
    entry = fake_entry()
    env.db.execute = AsyncMock(return_value=_Result([fake_binding(library_id=lib.id, entry_id=entry.id)]))
    monkeypatch.setattr(lw_mod, "get_or_create_entry", AsyncMock(return_value=entry))
    svc = service(env)
    svc.get_library_or_raise = AsyncMock(return_value=lib)

    with pytest.raises(BadRequestError, match="已存在于本词库"):
        await svc.add_library_word(lib.id, LibraryWordCreate(word="退款诈骗"))


@pytest.mark.asyncio
async def test_add_word_revives_soft_deleted_binding(env, monkeypatch) -> None:  # noqa: ANN001
    """关键回归：把词从词库删掉再加回来，以前撞唯一约束冒 500。"""
    lib = fake_lib()
    entry = fake_entry()
    binding = fake_binding(
        library_id=lib.id,
        entry_id=entry.id,
        action=SensitiveAction.WARN,
        is_active=True,
        deleted_at=datetime(2026, 12, 1, tzinfo=UTC),
    )
    env.db.execute = AsyncMock(return_value=_Result([binding]))
    monkeypatch.setattr(lw_mod, "get_or_create_entry", AsyncMock(return_value=entry))
    svc = service(env)
    svc.get_library_or_raise = AsyncMock(return_value=lib)

    out = await svc.add_library_word(lib.id, LibraryWordCreate(word="退款诈骗", action=SensitiveAction.BLOCK, is_active=False))

    assert binding.deleted_at is None
    assert binding.action == SensitiveAction.BLOCK
    assert binding.is_active is False
    assert out.id == binding.id
    env.db.add.assert_not_called(), "复活路径不能再插一行"


@pytest.mark.asyncio
async def test_add_word_maps_race_to_bad_request(env, monkeypatch) -> None:  # noqa: ANN001
    lib = fake_lib()
    entry = fake_entry()
    env.db.execute = AsyncMock(return_value=_Result([]))
    env.db.flush = AsyncMock(side_effect=IntegrityError("INSERT", {}, Exception("dup")))
    monkeypatch.setattr(lw_mod, "get_or_create_entry", AsyncMock(return_value=entry))
    svc = service(env)
    svc.get_library_or_raise = AsyncMock(return_value=lib)

    with pytest.raises(BadRequestError, match="已存在于本词库"):
        await svc.add_library_word(lib.id, LibraryWordCreate(word="退款诈骗"))

    env.db.rollback.assert_awaited()


# --------------------------------------------------------------------------- #
# batch_add_library_words
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_batch_creates_missing_words_in_two_queries(env) -> None:  # noqa: ANN001
    lib = fake_lib()
    env.db.execute = AsyncMock(side_effect=[_Result([]), _Result([])])
    svc = service(env)
    svc.get_library_or_raise = AsyncMock(return_value=lib)

    out = await svc.batch_add_library_words(
        lib.id,
        LibraryWordBatchCreate(words=[LibraryWordCreate(word="a"), LibraryWordCreate(word="b")]),
    )

    assert [o.word for o in out] == ["a", "b"]
    assert all(o.created_at is not None for o in out), "批量路径不 refresh，时间戳必须显式写入"
    # 查 entry + 查绑定 = 2 次；文案里承诺的是「不随词数增长」
    assert env.db.execute.await_count == 2


@pytest.mark.asyncio
async def test_batch_skips_existing_binding(env) -> None:  # noqa: ANN001
    lib = fake_lib()
    entry = fake_entry(word="a")
    binding = fake_binding(library_id=lib.id, entry_id=entry.id)
    env.db.execute = AsyncMock(side_effect=[_Result([entry]), _Result([binding])])
    svc = service(env)
    svc.get_library_or_raise = AsyncMock(return_value=lib)

    out = await svc.batch_add_library_words(lib.id, LibraryWordBatchCreate(words=[LibraryWordCreate(word="a")]))

    assert out == []
    env.db.add.assert_not_called()


@pytest.mark.asyncio
async def test_batch_dedupes_repeated_words(env) -> None:  # noqa: ANN001
    lib = fake_lib()
    env.db.execute = AsyncMock(side_effect=[_Result([]), _Result([])])
    svc = service(env)
    svc.get_library_or_raise = AsyncMock(return_value=lib)

    out = await svc.batch_add_library_words(
        lib.id,
        LibraryWordBatchCreate(words=[LibraryWordCreate(word="a"), LibraryWordCreate(word=" a "), LibraryWordCreate(word="a")]),
    )

    assert [o.word for o in out] == ["a"]


@pytest.mark.asyncio
async def test_batch_drops_blank_words(env) -> None:  # noqa: ANN001
    lib = fake_lib()
    svc = service(env)
    svc.get_library_or_raise = AsyncMock(return_value=lib)

    out = await svc.batch_add_library_words(lib.id, LibraryWordBatchCreate(words=[LibraryWordCreate(word="   ")]))

    assert out == []
    env.db.execute.assert_not_awaited(), "全是空白词时不该白查两次库"


@pytest.mark.asyncio
async def test_batch_revives_soft_deleted_binding(env) -> None:  # noqa: ANN001
    lib = fake_lib()
    entry = fake_entry(word="a")
    binding = fake_binding(
        library_id=lib.id,
        entry_id=entry.id,
        action=SensitiveAction.WARN,
        deleted_at=datetime(2026, 12, 1, tzinfo=UTC),
    )
    env.db.get = AsyncMock(return_value=lib)
    env.db.execute = AsyncMock(side_effect=[_Result([entry]), _Result([binding])])

    out = await service(env).batch_add_library_words(lib.id, LibraryWordBatchCreate(words=[LibraryWordCreate(word="a", action=SensitiveAction.BLOCK)]))

    assert binding.deleted_at is None
    assert binding.action == SensitiveAction.BLOCK
    assert [o.word for o in out] == ["a"]


@pytest.mark.asyncio
async def test_batch_revives_soft_deleted_entry(env) -> None:  # noqa: ANN001
    """软删词条占着 ``un_..._tenant_word``，直接插新行会撞约束。"""
    lib = fake_lib()
    dead = fake_entry(word="a", deleted_at=datetime(2026, 12, 1, tzinfo=UTC))
    env.db.execute = AsyncMock(side_effect=[_Result([dead]), _Result([])])
    svc = service(env)
    svc.get_library_or_raise = AsyncMock(return_value=lib)

    await svc.batch_add_library_words(lib.id, LibraryWordBatchCreate(words=[LibraryWordCreate(word="a")]))

    assert dead.deleted_at is None
    assert env.db.add.call_args.args[0].entry_id == dead.id


# --------------------------------------------------------------------------- #
# update / delete
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_update_word_ignores_null_non_nullable(env) -> None:  # noqa: ANN001
    """``PATCH {"action": null}`` 以前会把 NOT NULL 列写 NULL 冒 500。"""
    lib = fake_lib()
    binding = fake_binding(library_id=lib.id, action=SensitiveAction.BLOCK, is_active=True)
    env.db.get = AsyncMock(return_value=SimpleNamespace(word="退款"))
    svc = service(env)
    svc.get_library_or_raise = AsyncMock(return_value=lib)
    svc.get_binding_or_raise = AsyncMock(return_value=binding)

    out = await svc.update_library_word(lib.id, binding.id, LibraryWordUpdate(action=None, is_active=None))

    assert binding.action == SensitiveAction.BLOCK
    assert binding.is_active is True
    assert out.word == "退款"


@pytest.mark.asyncio
async def test_update_word_applies_changes(env) -> None:  # noqa: ANN001
    lib = fake_lib()
    binding = fake_binding(library_id=lib.id)
    env.db.get = AsyncMock(return_value=SimpleNamespace(word="退款"))
    svc = service(env)
    svc.get_library_or_raise = AsyncMock(return_value=lib)
    svc.get_binding_or_raise = AsyncMock(return_value=binding)

    out = await svc.update_library_word(lib.id, binding.id, LibraryWordUpdate(action=SensitiveAction.BLOCK, is_active=False))

    assert binding.action == SensitiveAction.BLOCK
    assert binding.is_active is False
    assert out.action == SensitiveAction.BLOCK


@pytest.mark.asyncio
async def test_update_word_tolerates_missing_entry(env) -> None:  # noqa: ANN001
    """词条行被硬删（历史脏数据）时不能 500，退化成空词面。"""
    lib = fake_lib()
    binding = fake_binding(library_id=lib.id)
    env.db.get = AsyncMock(return_value=None)
    svc = service(env)
    svc.get_library_or_raise = AsyncMock(return_value=lib)
    svc.get_binding_or_raise = AsyncMock(return_value=binding)

    out = await svc.update_library_word(lib.id, binding.id, LibraryWordUpdate(is_active=False))

    assert out.word == ""


@pytest.mark.asyncio
async def test_delete_word_soft_deletes(env) -> None:  # noqa: ANN001
    lib = fake_lib()
    binding = fake_binding(library_id=lib.id)
    svc = service(env)
    svc.get_library_or_raise = AsyncMock(return_value=lib)
    svc.get_binding_or_raise = AsyncMock(return_value=binding)

    await svc.delete_library_word(lib.id, binding.id)

    assert binding.deleted_at is not None


@pytest.mark.asyncio
async def test_get_binding_rejects_other_library(env) -> None:  # noqa: ANN001
    env.db.get = AsyncMock(return_value=fake_binding(library_id=uuid4()))

    with pytest.raises(NotFoundError, match="词条关联不存在"):
        await service(env).get_binding_or_raise(uuid4(), uuid4())


@pytest.mark.asyncio
async def test_get_binding_rejects_soft_deleted(env) -> None:  # noqa: ANN001
    env.db.get = AsyncMock(return_value=fake_binding(deleted_at=datetime(2026, 12, 1, tzinfo=UTC)))

    with pytest.raises(NotFoundError, match="词条关联不存在"):
        await service(env).get_binding_or_raise(uuid4(), uuid4())


@pytest.mark.asyncio
async def test_get_binding_checks_library_tenant(env) -> None:  # noqa: ANN001
    from miles_common.exceptions import ForbiddenError

    library_id = uuid4()
    env.db.get = AsyncMock(side_effect=[fake_binding(library_id=library_id), fake_lib(tenant_id=uuid4())])

    with pytest.raises(ForbiddenError):
        await service(env).get_binding_or_raise(uuid4(), library_id)


@pytest.mark.asyncio
async def test_get_binding_tolerates_deleted_library_row(env) -> None:  # noqa: ANN001
    library_id = uuid4()
    binding = fake_binding(library_id=library_id)
    env.db.get = AsyncMock(side_effect=[binding, None])

    assert await service(env).get_binding_or_raise(binding.id, library_id) is binding


def test_binding_out_exposes_entry_and_action(env) -> None:  # noqa: ANN001
    binding = fake_binding()
    out = service(env).binding_out(binding, "退款")

    assert (out.id, out.entry_id, out.word, out.action) == (binding.id, binding.entry_id, "退款", binding.action)


@pytest.mark.asyncio
async def test_bindings_by_entry_empty_input_skips_query(env) -> None:  # noqa: ANN001
    assert await service(env)._bindings_by_entry(uuid4(), []) == {}
    env.db.execute.assert_not_awaited()
