"""知识库元数据：CRUD、模型解析、配额与检索日志。

两处关键回归：
1. ``update_kb`` 把 ``{"name": null}`` 直接 setattr，而 ``kb_bases.name`` 是 NOT NULL
   ——要到 flush 才炸成 500；同理 chunk_size / is_public 等非空列。
2. ``create_kb`` 不过滤空白名：schema 的 ``min_length=1`` 拦不住 ``"   "``。
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, NotFoundError
from miles_common.schema import PageParams
from miles_core.tenant import TenantContext
from miles_portal.tenant.kb.schemas.kb import KnowledgeBaseCreate, KnowledgeBaseUpdate
from miles_portal.tenant.kb.services.kb import KnowledgeBaseService

TENANT = uuid4()


def make_ctx(*, is_superuser: bool = False) -> TenantContext:
    return TenantContext(
        user_id=uuid4(),
        tenant_id=TENANT,
        username="tester",
        is_superuser=is_superuser,
        permissions=frozenset(),
    )


def fake_kb(**over) -> SimpleNamespace:
    now = datetime(2026, 12, 9, tzinfo=UTC)
    data = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "name": "产品库",
        "description": "说明",
        "is_public": False,
        "embedding_model_config_id": uuid4(),
        "embedding_dimension": 768,
        "visual_embedding_model_config_id": None,
        "chunk_size": 500,
        "chunk_overlap": 50,
        "retrieval_mode": "vector",
        "hybrid_alpha": 0.5,
        "rerank_model_config_id": None,
        "rerank_candidate_k": 50,
        "created_at": now,
        "updated_at": now,
    }
    data.update(over)
    return SimpleNamespace(**data)


@pytest.fixture
def env():
    return SimpleNamespace(db=AsyncMock(), ctx=make_ctx())


def service(env, ctx: TenantContext | None = None) -> KnowledgeBaseService:
    svc = KnowledgeBaseService(env.db, ctx or env.ctx)
    svc.kb_repo.create = AsyncMock(return_value=fake_kb())
    svc.kb_repo.update_fields = AsyncMock()
    return svc


def page_of(items: list, total: int | None = None) -> SimpleNamespace:
    return SimpleNamespace(items=items, total=total if total is not None else len(items), page=1, size=20)


# ── meta / 加载 ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_meta_has_no_db_access(env) -> None:
    await service(env).get_meta()

    env.db.execute.assert_not_awaited()
    env.db.scalar.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_kb_or_raise_missing(env) -> None:
    svc = service(env)
    svc.kb_repo.get_by_id = AsyncMock(return_value=None)

    with pytest.raises(NotFoundError, match="知识库不存在"):
        await svc._get_kb_or_raise(uuid4())


@pytest.mark.asyncio
async def test_get_kb_or_raise_deleted(env) -> None:
    svc = service(env)
    svc.kb_repo.get_by_id = AsyncMock(return_value=fake_kb())

    with (
        patch("miles_portal.tenant.kb.services.kb.core.is_marked_deleted", return_value=True),
        pytest.raises(NotFoundError),
    ):
        await svc._get_kb_or_raise(uuid4())


@pytest.mark.asyncio
async def test_get_kb_or_raise_other_tenant(env) -> None:
    svc = service(env)
    svc.kb_repo.get_by_id = AsyncMock(return_value=fake_kb(tenant_id=uuid4()))

    from miles_common.exceptions import ForbiddenError

    with pytest.raises(ForbiddenError):
        await svc._get_kb_or_raise(uuid4())


# ── 序列化 ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_kb_out_resolves_model_names(env) -> None:
    embed_id, rerank_id, visual_id = uuid4(), uuid4(), uuid4()
    kb = fake_kb(
        embedding_model_config_id=embed_id,
        rerank_model_config_id=rerank_id,
        visual_embedding_model_config_id=visual_id,
    )
    env.db.get = AsyncMock(side_effect=[SimpleNamespace(name="BGE"), SimpleNamespace(name="Rerank"), SimpleNamespace(name="CLIP")])

    out = await service(env)._to_kb_out(kb)

    assert out.embedding_model_name == "BGE"
    assert out.rerank_model_name == "Rerank"
    assert out.visual_embedding_model_name == "CLIP"
    assert out.embedding_dimension == 768


@pytest.mark.asyncio
async def test_kb_out_skips_unset_optional_models(env) -> None:
    env.db.get = AsyncMock(return_value=SimpleNamespace(name="BGE"))

    out = await service(env)._to_kb_out(fake_kb())

    assert out.embedding_model_name == "BGE"
    assert out.rerank_model_name is None
    assert out.visual_embedding_model_name is None
    # 只查主 embedding 模型，可选模型未配置时不发查询
    assert env.db.get.await_count == 1


@pytest.mark.asyncio
async def test_model_name_missing_row(env) -> None:
    env.db.get = AsyncMock(return_value=None)

    assert await service(env)._model_name(uuid4()) is None


# ── 列表 ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_kbs(env) -> None:
    svc = service(env)
    svc.kb_repo.list_page = AsyncMock(return_value=page_of([fake_kb()]))
    env.db.get = AsyncMock(return_value=SimpleNamespace(name="BGE"))

    out = await svc.list_kbs(PageParams(page=1, size=20))

    assert len(out.items) == 1


@pytest.mark.asyncio
async def test_list_kbs_filters_tenant(env) -> None:
    svc = service(env)
    svc.kb_repo.list_page = AsyncMock(return_value=page_of([]))
    env.db.get = AsyncMock(return_value=None)

    await svc.list_kbs(PageParams(page=1, size=20))

    filters = svc.kb_repo.list_page.await_args.kwargs["filters"]
    assert len(filters) == 1


# ── 配额 / 检索日志 ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_quota(env) -> None:
    with patch(
        "miles_portal.tenant.kb.services.kb.core.get_kb_quota_out",
        AsyncMock(
            return_value={
                "max_knowledge_bases": 10,
                "used_knowledge_bases": 2,
                "used_storage_mb": 5,
                "max_storage_mb": 100,
                "max_file_mb": 50,
            }
        ),
    ):
        out = await service(env).get_quota()

    assert out.used_knowledge_bases == 2


@pytest.mark.asyncio
async def test_list_search_logs(env) -> None:
    now = datetime(2026, 12, 9, tzinfo=UTC)
    row = SimpleNamespace(
        id=uuid4(),
        tenant_id=TENANT,
        kb_id=uuid4(),
        query="问",
        top_k=5,
        hit_count=2,
        latency_ms=12,
        source="api",
        actor_user_id=None,
        retrieval_mode="vector",
        created_at=now,
    )
    svc = service(env)
    svc._get_kb_or_raise = AsyncMock(return_value=fake_kb())

    with patch("miles_core.pagination.paginate", AsyncMock(return_value=page_of([row]))):
        out = await svc.list_search_logs(uuid4(), PageParams(page=1, size=20))

    assert out.items[0].hit_count == 2


# ── 创建 ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_uses_default_embedding_model(env) -> None:
    model = SimpleNamespace(id=uuid4(), name="BGE")
    svc = service(env)
    env.db.get = AsyncMock(return_value=model)

    with (
        patch("miles_portal.tenant.kb.services.kb.core.assert_can_create_kb", AsyncMock()),
        patch(
            "miles_portal.tenant.kb.services.kb.core.get_default_embedding_model",
            AsyncMock(return_value=model),
        ),
        patch(
            "miles_portal.tenant.kb.services.kb.core.resolve_embedding_model_by_id",
            AsyncMock(return_value=model),
        ) as mock_resolve,
        patch(
            "miles_portal.tenant.kb.services.kb.core.embedding_dimension_from_model",
            return_value=1024,
        ),
    ):
        await svc.create_kb(KnowledgeBaseCreate(name="知识库"))

    mock_resolve.assert_awaited_once_with(env.db, model.id, TENANT)
    assert svc.kb_repo.create.await_args.kwargs["embedding_dimension"] == 1024


@pytest.mark.asyncio
async def test_create_rejects_blank_name(env) -> None:
    with (
        patch("miles_portal.tenant.kb.services.kb.core.assert_can_create_kb", AsyncMock()) as mock_quota,
        pytest.raises(BadRequestError, match="名称不能为空"),
    ):
        await service(env).create_kb(KnowledgeBaseCreate(name="   "))

    # 空白名在配额检查前就拦下，别白跑一次计数
    mock_quota.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_strips_name(env) -> None:
    model = SimpleNamespace(id=uuid4(), name="BGE")
    svc = service(env)
    env.db.get = AsyncMock(return_value=model)

    with (
        patch("miles_portal.tenant.kb.services.kb.core.assert_can_create_kb", AsyncMock()),
        patch(
            "miles_portal.tenant.kb.services.kb.core.resolve_embedding_model_by_id",
            AsyncMock(return_value=model),
        ),
        patch("miles_portal.tenant.kb.services.kb.core.embedding_dimension_from_model", return_value=768),
    ):
        await svc.create_kb(KnowledgeBaseCreate(name="  产品库  ", embedding_model_config_id=model.id))

    assert svc.kb_repo.create.await_args.kwargs["name"] == "产品库"


@pytest.mark.asyncio
async def test_create_validates_rerank_model(env) -> None:
    model = SimpleNamespace(id=uuid4(), name="BGE")
    rerank_id = uuid4()
    svc = service(env)
    env.db.get = AsyncMock(return_value=model)

    with (
        patch("miles_portal.tenant.kb.services.kb.core.assert_can_create_kb", AsyncMock()),
        patch(
            "miles_portal.tenant.kb.services.kb.core.resolve_embedding_model_by_id",
            AsyncMock(return_value=model),
        ),
        patch("miles_portal.tenant.kb.services.kb.core.embedding_dimension_from_model", return_value=768),
        patch(
            "miles_portal.tenant.kb.services.kb.core.resolve_rerank_model_by_id",
            AsyncMock(return_value=SimpleNamespace(id=rerank_id)),
        ) as mock_rerank,
    ):
        await svc.create_kb(KnowledgeBaseCreate(name="库", embedding_model_config_id=model.id, rerank_model_config_id=rerank_id))

    mock_rerank.assert_awaited_once_with(env.db, rerank_id, TENANT)


@pytest.mark.asyncio
async def test_create_enforces_clip_for_visual_model(env) -> None:
    model = SimpleNamespace(id=uuid4(), name="BGE")
    visual_id = uuid4()
    svc = service(env)
    env.db.get = AsyncMock(return_value=model)

    with (
        patch("miles_portal.tenant.kb.services.kb.core.assert_can_create_kb", AsyncMock()),
        patch(
            "miles_portal.tenant.kb.services.kb.core.resolve_embedding_model_by_id",
            AsyncMock(return_value=model),
        ),
        patch("miles_portal.tenant.kb.services.kb.core.embedding_dimension_from_model", return_value=768),
        patch("miles_portal.tenant.kb.services.kb.core.ensure_clip_model") as mock_clip,
    ):
        await svc.create_kb(KnowledgeBaseCreate(name="库", embedding_model_config_id=model.id, visual_embedding_model_config_id=visual_id))

    # 视觉向量必须是 CLIP 系列，否则后续以图搜图静默失效
    mock_clip.assert_called_once()


@pytest.mark.asyncio
async def test_create_skips_visual_check_when_unset(env) -> None:
    model = SimpleNamespace(id=uuid4(), name="BGE")
    svc = service(env)
    env.db.get = AsyncMock(return_value=model)

    with (
        patch("miles_portal.tenant.kb.services.kb.core.assert_can_create_kb", AsyncMock()),
        patch(
            "miles_portal.tenant.kb.services.kb.core.resolve_embedding_model_by_id",
            AsyncMock(return_value=model),
        ),
        patch("miles_portal.tenant.kb.services.kb.core.embedding_dimension_from_model", return_value=768),
        patch("miles_portal.tenant.kb.services.kb.core.ensure_clip_model") as mock_clip,
    ):
        await svc.create_kb(KnowledgeBaseCreate(name="库", embedding_model_config_id=model.id))

    mock_clip.assert_not_called()


# ── 更新 ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_update_applies_fields(env) -> None:
    kb = fake_kb()
    svc = service(env)
    svc._get_kb_or_raise = AsyncMock(return_value=kb)
    env.db.get = AsyncMock(return_value=SimpleNamespace(name="BGE"))

    await svc.update_kb(kb.id, KnowledgeBaseUpdate(name="新名", chunk_size=800))

    data = svc.kb_repo.update_fields.await_args.args[1]
    assert data == {"name": "新名", "chunk_size": 800}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field",
    ["name", "is_public", "chunk_size", "chunk_overlap", "retrieval_mode", "hybrid_alpha", "rerank_candidate_k"],
)
async def test_update_drops_none_for_non_nullable(env, field) -> None:
    # 关键回归：这些列 NOT NULL，透传 None 要到 flush 才炸成 500
    kb = fake_kb()
    svc = service(env)
    svc._get_kb_or_raise = AsyncMock(return_value=kb)
    env.db.get = AsyncMock(return_value=SimpleNamespace(name="BGE"))

    await svc.update_kb(kb.id, KnowledgeBaseUpdate(**{field: None}))

    data = svc.kb_repo.update_fields.await_args.args[1]
    assert field not in data


@pytest.mark.asyncio
async def test_update_allows_clearing_description(env) -> None:
    kb = fake_kb()
    svc = service(env)
    svc._get_kb_or_raise = AsyncMock(return_value=kb)
    env.db.get = AsyncMock(return_value=SimpleNamespace(name="BGE"))

    await svc.update_kb(kb.id, KnowledgeBaseUpdate(description=None))

    # description 可空：显式 null 就是要清空
    assert svc.kb_repo.update_fields.await_args.args[1] == {"description": None}


@pytest.mark.asyncio
async def test_update_rejects_blank_name(env) -> None:
    kb = fake_kb()
    svc = service(env)
    svc._get_kb_or_raise = AsyncMock(return_value=kb)

    with pytest.raises(BadRequestError, match="名称不能为空"):
        await svc.update_kb(kb.id, KnowledgeBaseUpdate(name="  "))

    svc.kb_repo.update_fields.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_strips_name(env) -> None:
    kb = fake_kb()
    svc = service(env)
    svc._get_kb_or_raise = AsyncMock(return_value=kb)
    env.db.get = AsyncMock(return_value=SimpleNamespace(name="BGE"))

    await svc.update_kb(kb.id, KnowledgeBaseUpdate(name="  新名  "))

    assert svc.kb_repo.update_fields.await_args.args[1]["name"] == "新名"


@pytest.mark.asyncio
async def test_update_validates_rerank_model(env) -> None:
    kb = fake_kb()
    rerank_id = uuid4()
    svc = service(env)
    svc._get_kb_or_raise = AsyncMock(return_value=kb)
    env.db.get = AsyncMock(return_value=SimpleNamespace(name="BGE"))

    with patch(
        "miles_portal.tenant.kb.services.kb.core.resolve_rerank_model_by_id",
        AsyncMock(return_value=SimpleNamespace(id=rerank_id)),
    ) as mock_rerank:
        await svc.update_kb(kb.id, KnowledgeBaseUpdate(rerank_model_config_id=rerank_id))

    mock_rerank.assert_awaited_once()


@pytest.mark.asyncio
async def test_update_can_disable_rerank(env) -> None:
    kb = fake_kb(rerank_model_config_id=uuid4())
    svc = service(env)
    svc._get_kb_or_raise = AsyncMock(return_value=kb)
    env.db.get = AsyncMock(return_value=SimpleNamespace(name="BGE"))

    with patch(
        "miles_portal.tenant.kb.services.kb.core.resolve_rerank_model_by_id",
        AsyncMock(),
    ) as mock_rerank:
        await svc.update_kb(kb.id, KnowledgeBaseUpdate(rerank_model_config_id=None))

    # 显式 null = 关闭 rerank，不校验模型
    mock_rerank.assert_not_awaited()
    assert svc.kb_repo.update_fields.await_args.args[1]["rerank_model_config_id"] is None


@pytest.mark.asyncio
async def test_update_enforces_clip_for_visual_model(env) -> None:
    kb = fake_kb()
    visual_id = uuid4()
    svc = service(env)
    svc._get_kb_or_raise = AsyncMock(return_value=kb)
    env.db.get = AsyncMock(return_value=SimpleNamespace(name="BGE"))

    with (
        patch(
            "miles_portal.tenant.kb.services.kb.core.resolve_embedding_model_by_id",
            AsyncMock(return_value=SimpleNamespace(id=visual_id)),
        ),
        patch("miles_portal.tenant.kb.services.kb.core.ensure_clip_model") as mock_clip,
    ):
        await svc.update_kb(kb.id, KnowledgeBaseUpdate(visual_embedding_model_config_id=visual_id))

    mock_clip.assert_called_once()


@pytest.mark.asyncio
async def test_update_can_disable_visual_model(env) -> None:
    kb = fake_kb(visual_embedding_model_config_id=uuid4())
    svc = service(env)
    svc._get_kb_or_raise = AsyncMock(return_value=kb)
    env.db.get = AsyncMock(return_value=SimpleNamespace(name="BGE"))

    with patch(
        "miles_portal.tenant.kb.services.kb.core.resolve_embedding_model_by_id",
        AsyncMock(),
    ) as mock_resolve:
        await svc.update_kb(kb.id, KnowledgeBaseUpdate(visual_embedding_model_config_id=None))

    mock_resolve.assert_not_awaited()
    assert svc.kb_repo.update_fields.await_args.args[1]["visual_embedding_model_config_id"] is None


# ── 删除 ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_delete_kb_cleans_documents_then_soft_deletes(env) -> None:
    kb = fake_kb()
    docs = [SimpleNamespace(id=uuid4()), SimpleNamespace(id=uuid4())]
    svc = service(env)
    svc._get_kb_or_raise = AsyncMock(return_value=kb)
    env.db.execute = AsyncMock(return_value=SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: docs)))
    svc.delete_document = AsyncMock()

    with (
        patch("miles_portal.tenant.kb.services.kb.core.before_delete_kb", AsyncMock()) as mock_before,
        patch("miles_portal.tenant.kb.services.kb.core.mark_deleted", AsyncMock()) as mock_mark,
    ):
        await svc.delete_kb(kb.id)

    # 逐文档清理在先，解绑引用与软删 KB 在后
    assert svc.delete_document.await_count == 2
    mock_before.assert_awaited_once_with(env.db, kb.id)
    mock_mark.assert_awaited_once()


@pytest.mark.asyncio
async def test_delete_kb_without_documents(env) -> None:
    kb = fake_kb()
    svc = service(env)
    svc._get_kb_or_raise = AsyncMock(return_value=kb)
    env.db.execute = AsyncMock(return_value=SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [])))
    svc.delete_document = AsyncMock()

    with (
        patch("miles_portal.tenant.kb.services.kb.core.before_delete_kb", AsyncMock()),
        patch("miles_portal.tenant.kb.services.kb.core.mark_deleted", AsyncMock()) as mock_mark,
    ):
        await svc.delete_kb(kb.id)

    svc.delete_document.assert_not_awaited()
    mock_mark.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_kb_or_raise_returns_kb(env) -> None:
    kb = fake_kb()
    svc = service(env)
    svc.kb_repo.get_by_id = AsyncMock(return_value=kb)

    assert await svc._get_kb_or_raise(kb.id) is kb


@pytest.mark.asyncio
async def test_get_kb_returns_detail(env) -> None:
    kb = fake_kb()
    svc = service(env)
    svc._get_kb_or_raise = AsyncMock(return_value=kb)
    env.db.get = AsyncMock(return_value=SimpleNamespace(name="BGE"))

    out = await svc.get_kb(kb.id)

    assert out.id == kb.id
    assert out.embedding_model_name == "BGE"
