"""L1 kb 向量化装配层（``kb/services/embeddings.py``）。

覆盖各入口的配置/参数校验与委托：
- 未配置视觉向量模型 / 空图片字节 → 400（此前空字节会直落厂商 provider 变 500）
- 视觉 query 去空白后判空
- sync / async 路径均先 resolve 模型再委托 L3
- 检索载体 rerank 解析：未配置返回 None，配置后委托
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError
from miles_portal.tenant.kb.services import embeddings as mod
from miles_portal.tenant.kb.services.embeddings import (
    _embed_image_bytes_sync,
    _ensure_clip,
    _resolve_rerank_async,
    build_kb_retrieval_bindings,
    embed_image_bytes_async,
    embed_image_chunks_vectors_sync,
    embed_query_for_kb,
    embed_query_visual_async,
    embed_texts_for_kb_sync,
)

TENANT = uuid4()


def _kb(**over):
    data = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "embedding_model_config_id": uuid4(),
        "visual_embedding_model_config_id": uuid4(),
        "rerank_model_config_id": None,
    }
    data.update(over)
    return SimpleNamespace(**data)


# ------------------------------------------------------- embed_query_for_kb


@pytest.mark.asyncio
async def test_embed_query_for_kb_delegates(monkeypatch):
    model = object()
    emb = SimpleNamespace(embed_query=MagicMock(return_value=[0.1, 0.2]))
    resolve = AsyncMock(return_value=model)
    monkeypatch.setattr(mod, "resolve_embedding_model_by_id", resolve)
    monkeypatch.setattr(mod, "build_embeddings", lambda m: emb if m is model else None)
    kb = _kb()

    out = await embed_query_for_kb(object(), TENANT, kb, "你好")

    assert out == [0.1, 0.2]
    assert resolve.await_args.args[1:] == (kb.embedding_model_config_id, TENANT)
    emb.embed_query.assert_called_once_with("你好")


# -------------------------------------------------- embed_texts_for_kb_sync


def test_embed_texts_for_kb_sync_commits_and_embeds(monkeypatch):
    order = []
    db = SimpleNamespace(commit=lambda: order.append("commit"))
    emb = SimpleNamespace(embed_documents=lambda texts: (order.append("embed"), [[0.1]] * len(texts))[1])

    def _resolve(_db, _id, _tenant):
        order.append("resolve")
        return SimpleNamespace(name="m")

    monkeypatch.setattr(mod, "resolve_embedding_model_sync", _resolve)
    monkeypatch.setattr(mod, "build_embeddings", lambda _m: emb)
    kb = _kb()

    out = embed_texts_for_kb_sync(db, kb, ["a", "b"])

    assert out == [[0.1], [0.1]]
    assert order == ["resolve", "commit", "embed"]


# ------------------------------------------------------- visual sync / async


def test_embed_image_bytes_sync_requires_visual_model():
    with pytest.raises(BadRequestError, match="未配置视觉向量化模型"):
        _embed_image_bytes_sync(SimpleNamespace(), _kb(visual_embedding_model_config_id=None), b"img")


def test_embed_image_bytes_sync_rejects_empty_bytes():
    with pytest.raises(BadRequestError, match="图片内容为空"):
        _embed_image_bytes_sync(SimpleNamespace(), _kb(), b"")


def test_embed_image_bytes_sync_success(monkeypatch):
    order = []
    db = SimpleNamespace(commit=lambda: order.append("commit"))
    model = SimpleNamespace(name="clip")
    provider = SimpleNamespace(embed_images=lambda m, imgs: (order.append("clip"), [[0.5]])[1])
    monkeypatch.setattr(mod, "resolve_embedding_model_sync", lambda _db, _id, _t: model)
    monkeypatch.setattr(mod, "_ensure_clip", lambda m: order.append(("clip_check", m)))
    monkeypatch.setattr(mod, "get_embedding_provider", lambda mode: (order.append(("provider", mode)), provider)[1])

    vec = _embed_image_bytes_sync(db, _kb(), b"img")

    assert vec == [0.5]
    assert order == [("clip_check", model), "commit", ("provider", "clip"), "clip"]


def test_embed_image_chunks_vectors_sync_requires_visual_model():
    with pytest.raises(BadRequestError, match="未配置视觉向量化模型"):
        embed_image_chunks_vectors_sync(SimpleNamespace(), _kb(visual_embedding_model_config_id=None), b"img", 2)


def test_embed_image_chunks_vectors_sync_replicates_single_vector(monkeypatch):
    monkeypatch.setattr(mod, "_embed_image_bytes_sync", lambda _db, _kb, _raw: [0.1, 0.2])

    out = embed_image_chunks_vectors_sync(SimpleNamespace(), _kb(), b"img", 3)

    assert out == [[0.1, 0.2], [0.1, 0.2], [0.1, 0.2]]
    assert out[0] is not out[1]


def test_ensure_clip_delegates(monkeypatch):
    called = []
    policy = __import__("miles_integrations.embeddings.policy", fromlist=["ensure_clip_model"])
    monkeypatch.setattr(policy, "ensure_clip_model", lambda m: called.append(m))
    model = object()

    _ensure_clip(model)

    assert called == [model]


@pytest.mark.asyncio
async def test_embed_query_visual_async_requires_visual_model():
    with pytest.raises(BadRequestError, match="未配置视觉向量化模型"):
        await embed_query_visual_async(object(), TENANT, _kb(visual_embedding_model_config_id=None), "猫")


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["", "   ", "\n\t"])
async def test_embed_query_visual_async_rejects_blank_query(query):
    with pytest.raises(BadRequestError, match="需填写 query"):
        await embed_query_visual_async(object(), TENANT, _kb(), query)


@pytest.mark.asyncio
async def test_embed_query_visual_async_success(monkeypatch):
    model = SimpleNamespace(name="clip")
    provider = SimpleNamespace(embed_texts=MagicMock(return_value=[[0.3]]))
    resolve = AsyncMock(return_value=model)
    monkeypatch.setattr(mod, "resolve_embedding_model_by_id", resolve)
    monkeypatch.setattr(mod, "_ensure_clip", lambda m: None)
    monkeypatch.setattr(mod, "get_embedding_provider", lambda _mode: provider)
    kb = _kb()

    out = await embed_query_visual_async(object(), TENANT, kb, "  一只猫  ")

    assert out == [0.3]
    assert resolve.await_args.args[1:] == (kb.visual_embedding_model_config_id, TENANT)
    provider.embed_texts.assert_called_once_with(model, ["一只猫"])


@pytest.mark.asyncio
async def test_embed_image_bytes_async_requires_visual_model():
    with pytest.raises(BadRequestError, match="未配置视觉向量化模型"):
        await embed_image_bytes_async(object(), TENANT, _kb(visual_embedding_model_config_id=None), b"img")


@pytest.mark.asyncio
async def test_embed_image_bytes_async_rejects_empty_bytes():
    with pytest.raises(BadRequestError, match="图片内容为空"):
        await embed_image_bytes_async(object(), TENANT, _kb(), b"")


@pytest.mark.asyncio
async def test_embed_image_bytes_async_success(monkeypatch):
    model = SimpleNamespace(name="clip")
    provider = SimpleNamespace(embed_images=MagicMock(return_value=[[0.7]]))
    resolve = AsyncMock(return_value=model)
    monkeypatch.setattr(mod, "resolve_embedding_model_by_id", resolve)
    monkeypatch.setattr(mod, "_ensure_clip", lambda m: None)
    monkeypatch.setattr(mod, "get_embedding_provider", lambda _mode: provider)
    kb = _kb()

    out = await embed_image_bytes_async(object(), TENANT, kb, b"raw")

    assert out == [0.7]
    assert resolve.await_args.args[1:] == (kb.visual_embedding_model_config_id, TENANT)
    provider.embed_images.assert_called_once_with(model, [b"raw"])


# ------------------------------------------------------------- rerank binding


@pytest.mark.asyncio
async def test_resolve_rerank_without_config_returns_none():
    assert await _resolve_rerank_async(object(), _kb(rerank_model_config_id=None), TENANT) is None


@pytest.mark.asyncio
async def test_resolve_rerank_delegates_to_rerank_resolve(monkeypatch):
    kb = _kb(rerank_model_config_id=uuid4())
    resolver = AsyncMock(return_value="rerank-model")
    monkeypatch.setitem(
        __import__(
            "miles_portal.tenant.models.services.rerank_resolve",
            fromlist=["resolve_rerank_model_by_id"],
        ).__dict__,
        "resolve_rerank_model_by_id",
        resolver,
    )
    db = object()

    out = await _resolve_rerank_async(db, kb, TENANT)

    assert out == "rerank-model"
    resolver.assert_awaited_once_with(db, kb.rerank_model_config_id, TENANT)


def test_build_kb_retrieval_bindings_wires_resolver():
    bindings = build_kb_retrieval_bindings()

    assert bindings.embed_query is embed_query_for_kb
    assert bindings.resolve_rerank is _resolve_rerank_async
