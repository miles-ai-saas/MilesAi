"""敏感词解析：扫描词表合并、租户绑定加载、词条去重创建。

回归背景：

1. ``merge_scan_words`` 直接 ``word.strip()``：DB 里若出现 NULL 词面（或调用方传入
   ``None``）会抛 ``AttributeError``，把整条合规扫描链路打成 500；
2. ``get_or_create_entry`` 未拦空白词：``"   "`` 能落库，但扫描侧 ``if not w: continue``
   会静默跳过，留下「永远不生效」的脏词条，且用户在词库页看不到任何报错。
"""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError

from miles_common.exceptions import BadRequestError, ConflictError
from miles_core.models.compliance.constants import SensitiveAction
from miles_portal.tenant.compliance.services.word_resolve import (
    get_or_create_entry,
    load_tenant_scan_words,
    merge_scan_words,
)

TENANT = uuid4()


class _FakeResult:
    def __init__(self, rows: list) -> None:
        self._rows = rows

    def scalars(self) -> _FakeResult:
        return self

    def all(self) -> list:
        return self._rows

    def scalar_one_or_none(self):
        return self._rows[0] if self._rows else None


class _FakeDB:
    def __init__(self, *results: list) -> None:
        self._results = list(results)
        self.executed: list = []
        self.added: list = []
        self.flushed = 0
        self.refreshed: list = []

    async def execute(self, stmt):
        self.executed.append(stmt)
        if self._results:
            return _FakeResult(self._results.pop(0))
        return _FakeResult([])

    def add(self, entity) -> None:
        self.added.append(entity)

    async def flush(self) -> None:
        self.flushed += 1

    async def refresh(self, entity) -> None:
        self.refreshed.append(entity)


# ── merge_scan_words ───────────────────────────────────────────


def test_merge_normalizes_case_and_whitespace():
    out = merge_scan_words([("  退款 ", SensitiveAction.WARN)])
    assert out == [("退款", SensitiveAction.WARN)]


def test_merge_drops_blank_and_null_words():
    out = merge_scan_words([("   ", SensitiveAction.WARN), (None, SensitiveAction.BLOCK), ("ok", SensitiveAction.WARN)])  # type: ignore[list-item]
    assert out == [("ok", SensitiveAction.WARN)]


def test_merge_block_overrides_warn_regardless_of_order():
    assert merge_scan_words([("abc", SensitiveAction.WARN), ("ABC", SensitiveAction.BLOCK)]) == [("abc", SensitiveAction.BLOCK)]
    assert merge_scan_words([("abc", SensitiveAction.BLOCK), ("ABC", SensitiveAction.WARN)]) == [("abc", SensitiveAction.BLOCK)]


def test_merge_keeps_first_seen_order():
    out = merge_scan_words([("b", SensitiveAction.WARN), ("a", SensitiveAction.WARN)])
    assert [w for w, _ in out] == ["b", "a"]


# ── load_tenant_scan_words ─────────────────────────────────────


@pytest.mark.asyncio
async def test_load_returns_empty_when_no_library_bound():
    db = _FakeDB([])
    assert await load_tenant_scan_words(db, TENANT) == []
    assert len(db.executed) == 1  # 未绑定时不再多查一次


@pytest.mark.asyncio
async def test_load_returns_empty_when_bound_library_inactive():
    db = _FakeDB([uuid4()], [])
    assert await load_tenant_scan_words(db, TENANT) == []
    assert len(db.executed) == 2


@pytest.mark.asyncio
async def test_load_merges_words_and_actions():
    db = _FakeDB(
        [uuid4()],
        [uuid4()],
        [("退款", SensitiveAction.WARN), ("欺诈", SensitiveAction.BLOCK), ("退款", SensitiveAction.BLOCK)],
    )
    out = await load_tenant_scan_words(db, TENANT)
    assert dict(out) == {"退款": SensitiveAction.BLOCK, "欺诈": SensitiveAction.BLOCK}


@pytest.mark.asyncio
async def test_load_queries_scope_and_active_flags():
    """扫描词表只能来自「租户级绑定 + 已启用词库 + 已启用绑定」。"""
    db = _FakeDB([uuid4()], [uuid4()], [])
    await load_tenant_scan_words(db, TENANT)
    sql = " ".join(str(stmt) for stmt in db.executed)
    assert "scope" in sql
    assert "is_active" in sql
    assert "deleted_at IS NULL" in sql


# ── get_or_create_entry ────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_or_create_rejects_blank_word():
    db = _FakeDB([])
    with pytest.raises(BadRequestError, match="敏感词不能为空"):
        await get_or_create_entry(db, tenant_id=TENANT, word="   ")
    assert db.added == []


@pytest.mark.asyncio
async def test_get_or_create_rejects_none_word():
    with pytest.raises(BadRequestError):
        await get_or_create_entry(_FakeDB([]), tenant_id=TENANT, word=None)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_get_or_create_returns_existing_entry():
    existing = SimpleNamespace(id=uuid4(), word="退款", tenant_id=TENANT)
    db = _FakeDB([existing])
    out = await get_or_create_entry(db, tenant_id=TENANT, word=" 退款 ")
    assert out is existing
    assert db.added == []
    assert db.flushed == 0


@pytest.mark.asyncio
async def test_get_or_create_inserts_trimmed_word():
    db = _FakeDB([])
    out = await get_or_create_entry(db, tenant_id=TENANT, word="  退款 ")

    assert out.tenant_id == TENANT
    assert out.word == "退款"
    assert db.added == [out]
    assert db.flushed == 1
    assert db.refreshed == [out]


@pytest.mark.asyncio
async def test_get_or_create_revives_soft_deleted_entry():
    """``un_..._tenant_word`` 不含 deleted_at：软删行必须复活，否则插入撞约束。"""
    dead = SimpleNamespace(id=uuid4(), word="退款", tenant_id=TENANT, deleted_at=object())
    db = _FakeDB([dead])

    out = await get_or_create_entry(db, tenant_id=TENANT, word="退款")

    assert out is dead
    assert dead.deleted_at is None
    assert db.added == []
    assert db.flushed == 1, "复活后要 flush，否则下一句查重仍看到已删"


class _FlakyDB(_FakeDB):
    """第一次 insert flush 撞唯一约束，回读时拿到并发方插入的行。"""

    def __init__(self, existing_after_conflict) -> None:  # noqa: ANN001
        super().__init__([], [existing_after_conflict])
        self.rolled_back = 0

    async def flush(self) -> None:
        if not self.added:
            return
        raise IntegrityError("INSERT", "", Exception("duplicate key"))

    async def rollback(self) -> None:
        self.rolled_back += 1


@pytest.mark.asyncio
async def test_get_or_create_recovers_from_concurrent_insert():
    winner = SimpleNamespace(id=uuid4(), word="退款", tenant_id=TENANT, deleted_at=None)
    db = _FlakyDB(winner)

    out = await get_or_create_entry(db, tenant_id=TENANT, word="退款")

    assert out is winner
    assert db.rolled_back == 1


class _DeadFlakyDB(_FlakyDB):
    def __init__(self) -> None:
        super().__init__(None)


@pytest.mark.asyncio
async def test_get_or_create_conflicts_when_row_still_missing():
    """回读也拿不到行（对方已回滚）时给出 409，而不是把 IntegrityError 冒成 500。"""
    with pytest.raises(ConflictError, match="并发"):
        await get_or_create_entry(_DeadFlakyDB(), tenant_id=TENANT, word="退款")
