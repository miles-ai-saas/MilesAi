"""知识库检索：query 组装、视觉搜图、命中过滤与日志口径。

两处关键回归：
1. 命中来自外部向量库 payload，``h["document_id"]`` 缺失会 KeyError、
   非 UUID 字符串会 ValueError——都会把整次检索打成 500。
2. 视觉以图搜图没校验 ``object_key``，占位值 ``pending`` 会让下载抛底层异常。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, ForbiddenError, NotFoundError
from miles_core.models.kb import DocumentStatus
from miles_core.tenant import TenantContext
from miles_portal.tenant.kb.schemas.kb import SearchRequest
from miles_portal.tenant.kb.services.kb import search as search_mod
from miles_portal.tenant.kb.services.kb.search import KnowledgeBaseSearchMixin, _as_uuid

TENANT = uuid4()


def make_ctx(*, tenant_id=None) -> TenantContext:
    return TenantContext(
        user_id=uuid4(),
        tenant_id=tenant_id or TENANT,
        username="tester",
        is_superuser=False,
        permissions=frozenset(),
    )


def make_kb(**over) -> SimpleNamespace:
    data = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "retrieval_mode": "vector",
        "rerank_model_config_id": None,
        "rerank_candidate_k": 50,
        "visual_embedding_model_config_id": None,
    }
    data.update(over)
    return SimpleNamespace(**data)


def make_doc(**over) -> SimpleNamespace:
    data = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "kb_id": uuid4(),
        "filename": "图.png",
        "mime_type": "image/png",
        "object_bucket": "bucket",
        "object_key": "k/obj",
        "status": DocumentStatus.READY,
    }
    data.update(over)
    return SimpleNamespace(**data)


class FakeSvc(KnowledgeBaseSearchMixin):
    def __init__(self, ctx: TenantContext | None = None) -> None:
        self.db = AsyncMock()
        self.ctx = ctx or make_ctx()
        self.doc_repo = SimpleNamespace(
            get_by_id_or_raise=AsyncMock(),
            get_by_id=AsyncMock(return_value=None),
        )
        self.chunk_repo = SimpleNamespace(get_by_id=AsyncMock(return_value=None))

    async def _get_kb_or_raise(self, kb_id):  # noqa: ANN001, ARG002
        return make_kb(id=kb_id)


# ── id 解析 ──────────────────────────────────────────────────


@pytest.mark.parametrize("value", [None, "", "not-a-uuid", 42, object()])
def test_as_uuid_invalid(value) -> None:
    assert _as_uuid(value) is None


def test_as_uuid_valid() -> None:
    raw = uuid4()

    assert _as_uuid(str(raw)) == raw
    assert _as_uuid(raw) == raw


# ── query 组装 ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_query_required_without_document() -> None:
    svc = FakeSvc()

    # schema 已挡住空 query；这里直连内部函数，验证服务层自身也有守卫
    with pytest.raises(BadRequestError, match="query 不能为空"):
        await svc._resolve_search_query(uuid4(), SearchRequest.model_construct(query="   "))


@pytest.mark.asyncio
async def test_query_strips_and_keeps_media_types() -> None:
    svc = FakeSvc()

    query, media = await svc._resolve_search_query(uuid4(), SearchRequest(query="  退货政策  ", media_types=["image"]))

    assert query == "退货政策"
    assert media == ["image"]


@pytest.mark.asyncio
async def test_document_query_rejects_other_kb() -> None:
    doc = make_doc()
    svc = FakeSvc()
    svc.doc_repo.get_by_id_or_raise = AsyncMock(return_value=doc)

    with pytest.raises(NotFoundError, match="文档不存在"):
        await svc._resolve_search_query(uuid4(), SearchRequest(query_document_id=doc.id))


@pytest.mark.asyncio
async def test_document_query_requires_ready() -> None:
    doc = make_doc(status=DocumentStatus.PARSING)
    svc = FakeSvc()
    svc.doc_repo.get_by_id_or_raise = AsyncMock(return_value=doc)

    with pytest.raises(BadRequestError, match="须为已就绪"):
        await svc._resolve_search_query(doc.kb_id, SearchRequest(query_document_id=doc.id))


@pytest.mark.asyncio
@pytest.mark.parametrize("key", [None, "pending"])
async def test_document_query_requires_object(key) -> None:
    doc = make_doc(object_key=key)
    svc = FakeSvc()
    svc.doc_repo.get_by_id_or_raise = AsyncMock(return_value=doc)

    with pytest.raises(BadRequestError, match="文档对象尚未就绪"):
        await svc._resolve_search_query(doc.kb_id, SearchRequest(query_document_id=doc.id))


@pytest.mark.asyncio
async def test_document_query_rejects_other_tenant() -> None:
    doc = make_doc(tenant_id=uuid4())
    svc = FakeSvc()
    svc.doc_repo.get_by_id_or_raise = AsyncMock(return_value=doc)

    with pytest.raises(ForbiddenError):
        await svc._resolve_search_query(doc.kb_id, SearchRequest(query_document_id=doc.id))


@pytest.mark.asyncio
async def test_document_query_rejects_unsupported_kind() -> None:
    doc = make_doc(filename="a.pdf", mime_type="application/pdf")
    svc = FakeSvc()
    svc.doc_repo.get_by_id_or_raise = AsyncMock(return_value=doc)

    with (
        patch.object(svc.db, "commit", AsyncMock()),
        patch(
            "miles_portal.tenant.kb.services.kb.search.resolve_object_storage_async",
            AsyncMock(return_value=SimpleNamespace(storage=MagicMock())),
        ),
        patch("miles_portal.tenant.kb.services.kb.search.is_image_file", return_value=False),
        patch("miles_portal.tenant.kb.services.kb.search.is_video_file", return_value=False),
        pytest.raises(BadRequestError, match="仅支持图片或视频"),
    ):
        await svc._resolve_search_query(doc.kb_id, SearchRequest(query_document_id=doc.id))


@pytest.mark.asyncio
async def test_document_query_image_sets_media_type() -> None:
    doc = make_doc()
    svc = FakeSvc()
    svc.doc_repo.get_by_id_or_raise = AsyncMock(return_value=doc)
    storage = SimpleNamespace(storage=SimpleNamespace(download_bytes=MagicMock(return_value=b"img")))

    with (
        patch("miles_portal.tenant.kb.services.kb.search.resolve_object_storage_async", AsyncMock(return_value=storage)),
        patch("miles_portal.tenant.kb.services.kb.search.is_image_file", return_value=True),
        patch("miles_portal.tenant.kb.services.kb.search.parse_image", return_value="图里的文字"),
    ):
        query, media = await svc._resolve_search_query(doc.kb_id, SearchRequest(query_document_id=doc.id))

    assert query == "图里的文字"
    assert media == ["image"]


@pytest.mark.asyncio
async def test_document_query_combines_manual_query() -> None:
    doc = make_doc()
    svc = FakeSvc()
    svc.doc_repo.get_by_id_or_raise = AsyncMock(return_value=doc)
    storage = SimpleNamespace(storage=SimpleNamespace(download_bytes=MagicMock(return_value=b"img")))

    with (
        patch("miles_portal.tenant.kb.services.kb.search.resolve_object_storage_async", AsyncMock(return_value=storage)),
        patch("miles_portal.tenant.kb.services.kb.search.is_image_file", return_value=True),
        patch("miles_portal.tenant.kb.services.kb.search.parse_image", return_value="发票金额"),
    ):
        query, _media = await svc._resolve_search_query(
            doc.kb_id,
            SearchRequest(query="报销", query_document_id=doc.id),
        )

    assert query == "报销\n\n发票金额"


@pytest.mark.asyncio
async def test_document_query_video_sets_media_type() -> None:
    doc = make_doc(filename="v.mp4", mime_type="video/mp4")
    svc = FakeSvc()
    svc.doc_repo.get_by_id_or_raise = AsyncMock(return_value=doc)
    storage = SimpleNamespace(storage=SimpleNamespace(download_bytes=MagicMock(return_value=b"vid")))

    with (
        patch("miles_portal.tenant.kb.services.kb.search.resolve_object_storage_async", AsyncMock(return_value=storage)),
        patch("miles_portal.tenant.kb.services.kb.search.is_image_file", return_value=False),
        patch("miles_portal.tenant.kb.services.kb.search.parse_video", return_value="视频转写"),
    ):
        query, media = await svc._resolve_search_query(doc.kb_id, SearchRequest(query_document_id=doc.id))

    assert query == "视频转写"
    assert media == ["video"]


@pytest.mark.asyncio
async def test_document_query_video_by_mime_without_suffix() -> None:
    doc = make_doc(filename="blob", mime_type="video/quicktime")
    svc = FakeSvc()
    svc.doc_repo.get_by_id_or_raise = AsyncMock(return_value=doc)
    storage = SimpleNamespace(storage=SimpleNamespace(download_bytes=MagicMock(return_value=b"vid")))

    with (
        patch("miles_portal.tenant.kb.services.kb.search.resolve_object_storage_async", AsyncMock(return_value=storage)),
        patch("miles_portal.tenant.kb.services.kb.search.is_image_file", return_value=False),
        patch("miles_portal.tenant.kb.services.kb.search.is_video_file", return_value=False),
        patch("miles_portal.tenant.kb.services.kb.search.parse_video", return_value="转写"),
    ):
        _query, media = await svc._resolve_search_query(doc.kb_id, SearchRequest(query_document_id=doc.id))

    assert media == ["video"]


@pytest.mark.asyncio
@pytest.mark.parametrize("derived", ["", "   ", "[图片 · 无可读文本]", "[视频 · 未安装 ffmpeg]"])
async def test_document_query_rejects_empty_derived(derived) -> None:
    doc = make_doc()
    svc = FakeSvc()
    svc.doc_repo.get_by_id_or_raise = AsyncMock(return_value=doc)
    storage = SimpleNamespace(storage=SimpleNamespace(download_bytes=MagicMock(return_value=b"img")))

    with (
        patch("miles_portal.tenant.kb.services.kb.search.resolve_object_storage_async", AsyncMock(return_value=storage)),
        patch("miles_portal.tenant.kb.services.kb.search.is_image_file", return_value=True),
        patch("miles_portal.tenant.kb.services.kb.search.parse_image", return_value=derived),
        pytest.raises(BadRequestError, match="未能从 query_document_id 提取有效文本"),
    ):
        await svc._resolve_search_query(doc.kb_id, SearchRequest(query_document_id=doc.id))


# ── 视觉检索 ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_visual_requires_clip_model() -> None:
    svc = FakeSvc()

    with pytest.raises(BadRequestError, match="未配置 CLIP"):
        await svc._search_visual(make_kb(), SearchRequest(query="猫", visual_search=True))


@pytest.mark.asyncio
async def test_visual_by_image_requires_image_doc() -> None:
    doc = make_doc(filename="a.pdf", mime_type="application/pdf")
    kb = make_kb(visual_embedding_model_config_id=uuid4())
    doc.kb_id = kb.id
    svc = FakeSvc()
    svc.doc_repo.get_by_id_or_raise = AsyncMock(return_value=doc)

    with pytest.raises(BadRequestError, match="仅支持图片文档"):
        await svc._search_visual(kb, SearchRequest(query_document_id=doc.id, visual_search=True))


@pytest.mark.asyncio
async def test_visual_by_image_requires_object() -> None:
    # 关键回归：此前视觉路径没校验 object_key，占位值会让下载抛底层异常
    doc = make_doc(object_key="pending")
    kb = make_kb(visual_embedding_model_config_id=uuid4())
    doc.kb_id = kb.id
    svc = FakeSvc()
    svc.doc_repo.get_by_id_or_raise = AsyncMock(return_value=doc)

    with pytest.raises(BadRequestError, match="文档对象尚未就绪"):
        await svc._search_visual(kb, SearchRequest(query_document_id=doc.id, visual_search=True))


@pytest.mark.asyncio
async def test_visual_by_image_requires_ready() -> None:
    doc = make_doc(status=DocumentStatus.PARSING)
    kb = make_kb(visual_embedding_model_config_id=uuid4())
    doc.kb_id = kb.id
    svc = FakeSvc()
    svc.doc_repo.get_by_id_or_raise = AsyncMock(return_value=doc)

    with pytest.raises(BadRequestError, match="须为已就绪"):
        await svc._search_visual(kb, SearchRequest(query_document_id=doc.id, visual_search=True))


@pytest.mark.asyncio
async def test_visual_by_image_requires_same_kb() -> None:
    doc = make_doc()
    svc = FakeSvc()
    svc.doc_repo.get_by_id_or_raise = AsyncMock(return_value=doc)

    with pytest.raises(NotFoundError, match="文档不存在"):
        await svc._search_visual(
            make_kb(visual_embedding_model_config_id=uuid4()),
            SearchRequest(query_document_id=doc.id, visual_search=True),
        )


@pytest.mark.asyncio
async def test_visual_by_image_requires_tenant() -> None:
    doc = make_doc(tenant_id=uuid4())
    svc = FakeSvc()
    svc.doc_repo.get_by_id_or_raise = AsyncMock(return_value=doc)
    kb = make_kb(visual_embedding_model_config_id=uuid4())
    doc.kb_id = kb.id

    with pytest.raises(ForbiddenError):
        await svc._search_visual(kb, SearchRequest(query_document_id=doc.id, visual_search=True))


@pytest.mark.asyncio
async def test_visual_by_image_embeds_bytes() -> None:
    doc = make_doc()
    kb = make_kb(visual_embedding_model_config_id=uuid4())
    doc.kb_id = kb.id
    svc = FakeSvc()
    svc.doc_repo.get_by_id_or_raise = AsyncMock(return_value=doc)
    storage = SimpleNamespace(storage=SimpleNamespace(download_bytes=MagicMock(return_value=b"img")))

    with (
        patch("miles_portal.tenant.kb.services.kb.search.resolve_object_storage_async", AsyncMock(return_value=storage)),
        patch(
            "miles_portal.tenant.kb.services.kb.search.embed_image_bytes_async",
            AsyncMock(return_value=[0.1, 0.2]),
        ) as mock_embed,
        patch("miles_portal.tenant.kb.services.kb.search.is_image_file", return_value=True),
    ):
        query, vector, media = await svc._search_visual(kb, SearchRequest(query_document_id=doc.id, visual_search=True))

    assert vector == [0.1, 0.2]
    assert media == ["image"]
    # 未填 query 时用文件名兜底，便于日志定位
    assert "图.png" in query
    mock_embed.assert_awaited_once()


@pytest.mark.asyncio
async def test_visual_text_requires_query() -> None:
    svc = FakeSvc()

    with (
        patch.object(svc.db, "commit", AsyncMock()),
        pytest.raises(BadRequestError, match="需填写 query"),
    ):
        await svc._search_visual(
            make_kb(visual_embedding_model_config_id=uuid4()),
            SearchRequest.model_construct(visual_search=True),
        )


@pytest.mark.asyncio
async def test_visual_text_embeds_query() -> None:
    kb = make_kb(visual_embedding_model_config_id=uuid4())
    svc = FakeSvc()

    with patch(
        "miles_portal.tenant.kb.services.kb.search.embed_query_visual_async",
        AsyncMock(return_value=[0.3]),
    ):
        query, vector, media = await svc._search_visual(kb, SearchRequest(query="一只猫", visual_search=True))

    assert (query, vector, media) == ("一只猫", [0.3], ["image"])


# ── 主检索 ───────────────────────────────────────────────────


@pytest.fixture
def search_env(monkeypatch):
    monkeypatch.setattr(search_mod, "embed_query_for_kb", AsyncMock(return_value=[0.1]))
    monkeypatch.setattr(search_mod, "search_kb_chunks", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        search_mod,
        "filter_hits_by_media_types_async",
        AsyncMock(side_effect=lambda _db, hits, _mt, **_kw: hits),
    )
    monkeypatch.setattr(search_mod, "write_kb_search_log", AsyncMock())
    monkeypatch.setattr(
        search_mod,
        "resolve_retrieval_mode",
        lambda kb, mode: kb.retrieval_mode if mode in (None, "", "default") else mode,
    )
    return search_mod


@pytest.mark.asyncio
async def test_search_returns_empty_when_no_hits(search_env) -> None:
    svc = FakeSvc()

    out = await svc.search(uuid4(), SearchRequest(query="退货"))

    assert out.hits == []
    assert out.mode == "vector"
    search_env.write_kb_search_log.assert_awaited_once()


@pytest.mark.asyncio
async def test_search_skips_corrupt_hits(search_env) -> None:
    # 关键回归：payload 缺 document_id / 非 UUID，此前 KeyError / ValueError → 500
    search_env.search_kb_chunks = AsyncMock(
        return_value=[
            {"chunk_id": "not-a-uuid", "document_id": str(uuid4())},
            {"chunk_id": str(uuid4())},
            {"document_id": str(uuid4())},
        ]
    )
    svc = FakeSvc()

    out = await svc.search(uuid4(), SearchRequest(query="退货"))

    assert out.hits == []
    svc.chunk_repo.get_by_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_search_skips_missing_chunk_or_deleted_doc(search_env) -> None:
    chunk_id, doc_id = uuid4(), uuid4()
    search_env.search_kb_chunks = AsyncMock(return_value=[{"chunk_id": str(chunk_id), "document_id": str(doc_id), "score": 0.9}])
    svc = FakeSvc()
    svc.chunk_repo.get_by_id = AsyncMock(return_value=None)

    out = await svc.search(uuid4(), SearchRequest(query="退货"))

    assert out.hits == []


@pytest.mark.asyncio
async def test_search_builds_hits_with_scores(search_env) -> None:
    chunk_id, doc_id = uuid4(), uuid4()
    search_env.search_kb_chunks = AsyncMock(
        return_value=[
            {
                "chunk_id": str(chunk_id),
                "document_id": str(doc_id),
                "score": "0.87",
                "score_vector": 0.8,
                "score_keyword": 0.2,
                "score_rerank": None,
                "vector_type": "dense",
            }
        ]
    )
    svc = FakeSvc()
    svc.chunk_repo.get_by_id = AsyncMock(return_value=SimpleNamespace(id=chunk_id, document_id=doc_id, content="退货需 7 天"))
    svc.doc_repo.get_by_id = AsyncMock(return_value=make_doc(id=doc_id, filename="政策.pdf", mime_type="text/plain"))

    out = await svc.search(uuid4(), SearchRequest(query="退货", top_k=3))

    hit = out.hits[0]
    assert hit.content == "退货需 7 天"
    assert hit.score == 0.87
    assert hit.filename == "政策.pdf"
    assert hit.vector_type == "dense"


@pytest.mark.asyncio
async def test_search_truncates_to_top_k(search_env) -> None:
    hits = [{"chunk_id": str(uuid4()), "document_id": str(uuid4()), "score": 0.1 * i} for i in range(5)]
    search_env.search_kb_chunks = AsyncMock(return_value=hits)
    svc = FakeSvc()
    svc.chunk_repo.get_by_id = AsyncMock(side_effect=lambda cid: SimpleNamespace(id=cid, document_id=uuid4(), content="x"))
    svc.doc_repo.get_by_id = AsyncMock(return_value=make_doc())

    out = await svc.search(uuid4(), SearchRequest(query="x", top_k=2))

    assert len(out.hits) == 2


@pytest.mark.asyncio
async def test_search_widens_fetch_for_media_filter(search_env) -> None:
    svc = FakeSvc()

    await svc.search(uuid4(), SearchRequest(query="图", media_types=["image"], top_k=5))

    # 媒体过滤会丢命中，召回窗口要放大
    assert search_env.search_kb_chunks.await_args.kwargs["limit"] == 50


@pytest.mark.asyncio
async def test_search_uses_rerank_for_plain_query(search_env) -> None:
    rerank_id = uuid4()
    svc = FakeSvc()
    svc._get_kb_or_raise = AsyncMock(return_value=make_kb(rerank_model_config_id=rerank_id))

    with patch.object(
        search_mod,
        "resolve_rerank_model_by_id",
        AsyncMock(return_value=SimpleNamespace(id=rerank_id)),
    ):
        out = await svc.search(uuid4(), SearchRequest(query="x"))

    assert search_env.search_kb_chunks.await_args.kwargs["rerank_model"] is not None
    assert out.mode.endswith("+rerank")


@pytest.mark.asyncio
async def test_search_applies_rerank_after_media_filter(search_env) -> None:
    rerank_id = uuid4()
    svc = FakeSvc()
    svc._get_kb_or_raise = AsyncMock(return_value=make_kb(rerank_model_config_id=rerank_id))
    hits = [{"chunk_id": str(uuid4()), "document_id": str(uuid4()), "score": 0.5}]
    search_env.filter_hits_by_media_types_async = AsyncMock(return_value=hits)

    with (
        patch.object(
            search_mod,
            "resolve_rerank_model_by_id",
            AsyncMock(return_value=SimpleNamespace(id=rerank_id)),
        ),
        patch("miles_ai.rag.retrieve.rerank.apply_rerank_to_hits", return_value=[]) as mock_rerank,
    ):
        await svc.search(uuid4(), SearchRequest(query="x", media_types=["image"]))

    # 媒体过滤后仍需重排，否则 top_k 里的排名不再可比
    mock_rerank.assert_called_once()
    assert search_env.search_kb_chunks.await_args.kwargs["rerank_model"] is None


@pytest.mark.asyncio
async def test_search_visual_forces_vector_mode(search_env) -> None:
    svc = FakeSvc()
    svc._search_visual = AsyncMock(return_value=("猫", [0.1], ["image"]))

    out = await svc.search(uuid4(), SearchRequest(query="猫", visual_search=True))

    assert out.mode.startswith("visual")
    assert search_env.search_kb_chunks.await_args.kwargs["mode"] == "vector"


@pytest.mark.asyncio
async def test_search_log_contains_media_suffix(search_env) -> None:
    svc = FakeSvc()

    await svc.search(uuid4(), SearchRequest(query="图", media_types=["image", "video"]))

    log_mode = search_env.write_kb_search_log.await_args.kwargs["retrieval_mode"]
    assert log_mode.endswith("+media:image,video")


@pytest.mark.asyncio
async def test_search_log_records_actor(search_env) -> None:
    svc = FakeSvc()

    await svc.search(uuid4(), SearchRequest(query="x"))

    assert search_env.write_kb_search_log.await_args.kwargs["actor_user_id"] == svc.ctx.user_id


@pytest.mark.asyncio
async def test_search_skips_doc_deleted_between_chunk_and_doc(search_env) -> None:
    # 命中落在「分片已就绪但文档刚被删除」的窗口里：跳过，而不是把软删文档的正文返回
    chunk_id, doc_id = uuid4(), uuid4()
    search_env.search_kb_chunks = AsyncMock(return_value=[{"chunk_id": str(chunk_id), "document_id": str(doc_id), "score": 0.9}])
    svc = FakeSvc()
    svc.chunk_repo.get_by_id = AsyncMock(return_value=SimpleNamespace(id=chunk_id, document_id=doc_id, content="正文"))
    svc.doc_repo.get_by_id = AsyncMock(return_value=None)

    out = await svc.search(uuid4(), SearchRequest(query="x"))

    assert out.hits == []
