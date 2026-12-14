"""按租户加载 KB：顺序保持、去重、脏 ID 400、缺失 404。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_ai.rag.load.knowledge_bases import _parse_kb_ids, load_kbs_for_tenant
from miles_common.exceptions import BadRequestError, NotFoundError


def _db_with(rows):
    result = MagicMock()
    result.scalars.return_value.all.return_value = rows
    db = MagicMock()
    db.execute = AsyncMock(return_value=result)
    return db


@pytest.mark.asyncio
async def test_empty_ids_returns_empty_without_query():
    db = _db_with([])
    assert await load_kbs_for_tenant(db, uuid4(), []) == []
    db.execute.assert_not_called()


@pytest.mark.asyncio
async def test_preserves_request_order_not_db_order():
    first, second = uuid4(), uuid4()
    # DB 返回顺序与请求相反
    db = _db_with([SimpleNamespace(id=second), SimpleNamespace(id=first)])

    out = await load_kbs_for_tenant(db, uuid4(), [str(first), str(second)])

    assert [kb.id for kb in out] == [first, second]


@pytest.mark.asyncio
async def test_duplicate_ids_are_deduped():
    kb_id = uuid4()
    db = _db_with([SimpleNamespace(id=kb_id)])

    out = await load_kbs_for_tenant(db, uuid4(), [str(kb_id), str(kb_id).upper()])

    assert [kb.id for kb in out] == [kb_id]


@pytest.mark.asyncio
async def test_missing_kb_raises_not_found():
    kb_id, missing = uuid4(), uuid4()
    db = _db_with([SimpleNamespace(id=kb_id)])

    with pytest.raises(NotFoundError, match="部分知识库不存在"):
        await load_kbs_for_tenant(db, uuid4(), [str(kb_id), str(missing)])


@pytest.mark.asyncio
async def test_soft_deleted_kb_is_treated_as_missing():
    """查询条件必须带 deleted_at IS NULL，否则软删 KB 会继续被检索到。"""
    kb_id = uuid4()
    db = _db_with([])

    with pytest.raises(NotFoundError):
        await load_kbs_for_tenant(db, uuid4(), [str(kb_id)])

    stmt = db.execute.call_args.args[0]
    compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    assert "deleted_at IS NULL" in compiled
    assert kb_id.hex in compiled


@pytest.mark.parametrize("bad", ["not-a-uuid", "", "12345", None, 42, {"id": "x"}, " "])
def test_malformed_id_raises_bad_request(bad):
    """画布节点配置里的 kb_id 是任意 JSON，脏值必须是 400 而非 UUID() 的 500。"""
    with pytest.raises(BadRequestError, match="知识库 ID 格式非法"):
        _parse_kb_ids([bad])


@pytest.mark.asyncio
async def test_malformed_id_never_reaches_db():
    db = _db_with([])
    with pytest.raises(BadRequestError):
        await load_kbs_for_tenant(db, uuid4(), ["../../etc/passwd"])
    db.execute.assert_not_called()


def test_ids_are_stripped_before_parsing():
    kb_id = uuid4()
    assert _parse_kb_ids([f"  {kb_id}  "]) == [kb_id]
