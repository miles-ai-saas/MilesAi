"""列表接口的查询次数不随行数增长（N+1 防回归）。

这几条断言不看业务值，只看**查询次数**：把同一路径跑 2 行与 30 行，
若两次查询数不同，说明每行又发了一次查询 —— 这正是 N+1 的形态。

之所以必须单独守：服务层测试普遍用 AsyncMock 数据库，N+1 在 mock 下完全不报错，
只有行数上去才会暴露（100 行 = 100+ 次往返）。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from miles_common.schema import PageParams
from miles_core.tenant import TenantContext


def _ctx() -> TenantContext:
    return TenantContext(
        user_id=uuid4(),
        tenant_id=uuid4(),
        username="tester",
        is_superuser=True,
        permissions=frozenset(),
    )


class _Result:
    """SQLAlchemy 结果的替身：``.all()`` / ``.scalars().all()`` 都返回预置行。"""

    def __init__(self, rows: list[object]) -> None:
        self._rows = rows

    def all(self) -> list[object]:
        return self._rows

    def scalars(self) -> _Result:
        return self


class _CountingDb:
    """按预置队列返回结果并累加查询次数的假 session。

    队列按调用顺序消费：``scalar`` 恒返回 ``scalar_value``；``execute`` / ``scalars``
    依次弹出各自队列的元素。队列耗尽后返回空结果。
    """

    def __init__(
        self,
        *,
        scalar_value: object = 0,
        execute_queue: list[list[object]] | None = None,
        scalars_queue: list[list[object]] | None = None,
    ) -> None:
        self.scalar_value = scalar_value
        self._execute = list(execute_queue or [])
        self._scalars = list(scalars_queue or [])
        self.queries = 0

    async def scalar(self, _stmt: object) -> object:
        self.queries += 1
        return self.scalar_value

    async def execute(self, _stmt: object) -> _Result:
        self.queries += 1
        return _Result(self._execute.pop(0) if self._execute else [])

    async def scalars(self, _stmt: object) -> _Result:
        self.queries += 1
        return _Result(self._scalars.pop(0) if self._scalars else [])

    async def flush(self) -> None:  # pragma: no cover - 列表路径不写库
        return None

    def add(self, _obj: object) -> None:  # pragma: no cover
        return None

    async def refresh(self, _obj: object) -> None:  # pragma: no cover
        return None


_NOW = datetime.now(UTC)


async def _noop(*_a: object, **_k: object) -> None:
    return None


# --- chat_sessions.list_sessions -------------------------------------------


@pytest.mark.asyncio
async def test_list_sessions_query_count_is_row_independent(monkeypatch):
    """会话列表的消息数批量取：2 行与 30 行都只发 3 条查询。"""
    from miles_portal.tenant.agents.services.chat_sessions import AgentChatSessionService

    monkeypatch.setattr(AgentChatSessionService, "_ensure_agent", lambda *_a, **_k: _noop())

    observed: dict[int, int] = {}
    for n in (2, 30):
        rows = [SimpleNamespace(id=str(uuid4()), agent_id=uuid4(), title=f"会话{i}", created_at=_NOW, updated_at=_NOW) for i in range(n)]
        db = _CountingDb(
            scalar_value=n,
            scalars_queue=[rows],
            execute_queue=[[(r.id, 3) for r in rows]],
        )
        svc = AgentChatSessionService(db, _ctx())  # type: ignore[arg-type]

        page = await svc.list_sessions(uuid4(), PageParams(page=1, size=n))

        assert len(page.items) == n
        assert all(i.message_count == 3 for i in page.items)
        observed[n] = db.queries

    assert observed == {2: 3, 30: 3}, f"查询数应恒为 3（count + rows + 消息数聚合），实际 {observed}"


# --- compliance.list_libraries ---------------------------------------------


@pytest.mark.asyncio
async def test_list_libraries_query_count_is_row_independent():
    """词库列表的词条数批量取：2 行与 30 行都只发 3 条查询。"""
    from miles_portal.tenant.compliance.services.compliance.service import ComplianceService

    observed: dict[int, int] = {}
    for n in (2, 30):
        libs = [
            SimpleNamespace(
                id=uuid4(),
                tenant_id=uuid4(),
                name=f"词库{i}",
                description=None,
                is_active=True,
                sort_order=0,
                created_at=_NOW,
                updated_at=_NOW,
                deleted_at=None,
            )
            for i in range(n)
        ]
        db = _CountingDb(
            scalar_value=n,
            execute_queue=[libs, [(lib.id, 7) for lib in libs]],
        )
        svc = ComplianceService(db, _ctx())  # type: ignore[arg-type]

        page = await svc.list_libraries(PageParams(page=1, size=n))

        assert len(page.items) == n
        assert all(i.word_count == 7 for i in page.items)
        observed[n] = db.queries

    assert observed == {2: 3, 30: 3}, f"查询数应恒为 3（count + rows + 词条数聚合），实际 {observed}"


# --- media_assets 附件批量取 ------------------------------------------------


@pytest.mark.asyncio
async def test_media_asset_attachments_fetched_in_one_query():
    """一次列表只发一条附件事查询，而不是每条资产两条。"""
    from miles_portal.tenant.media_assets.services.media_asset import MediaAssetService

    rows = [SimpleNamespace(id=uuid4(), attachment_id=uuid4(), cover_attachment_id=uuid4() if i % 2 else None) for i in range(30)]
    svc = MediaAssetService(_CountingDb(), _ctx())  # type: ignore[arg-type]

    ids = svc._attachment_ids(rows)
    assert len(ids) == 30 + 15, "应同时收集附件与封面 ID"

    db = _CountingDb(execute_queue=[[]])
    svc = MediaAssetService(db, _ctx())  # type: ignore[arg-type]
    await svc._attachments_by_id(ids)

    assert db.queries == 1, f"附件应一次取完，实际发了 {db.queries} 条查询"


def test_attachment_ids_ignores_missing_cover() -> None:
    """无封面的资产不应把 None 塞进 ID 集合。"""
    from miles_portal.tenant.media_assets.services.media_asset import MediaAssetService

    att = uuid4()
    ids = MediaAssetService._attachment_ids([SimpleNamespace(attachment_id=att, cover_attachment_id=None)])
    assert ids == {att}
    assert all(isinstance(i, UUID) for i in ids)
