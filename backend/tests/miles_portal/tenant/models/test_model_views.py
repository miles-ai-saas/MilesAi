"""模型配置视图（``models/views/models.py``）路由分发测试。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_portal.tenant.models.schemas.model import (
    ModelBuiltinCredentialsIn,
    ModelConfigCreate,
    ModelConfigUpdate,
)
from miles_portal.tenant.models.services.model import ModelService
from miles_portal.tenant.models.views import models as views

CTX = object()
DB = object()


@pytest.fixture
def svc(monkeypatch):
    fake = SimpleNamespace(
        catalog_meta=AsyncMock(return_value="meta"),
        create_config=AsyncMock(return_value="created"),
        list_configs=AsyncMock(return_value=["cfg"]),
        get_config=AsyncMock(return_value="cfg-1"),
        update_config=AsyncMock(return_value="updated"),
        delete_config=AsyncMock(),
        upsert_builtin_credentials=AsyncMock(return_value="creds-set"),
        delete_builtin_credentials=AsyncMock(return_value="creds-cleared"),
    )
    monkeypatch.setattr(views, "_svc", lambda db, ctx: fake)
    return fake


def test_svc_factory_builds_service():
    assert isinstance(views._svc(DB, CTX), ModelService)


@pytest.mark.asyncio
async def test_meta(svc):
    assert (await views.model_catalog_meta(ctx=CTX, db=DB)).data == "meta"
    svc.catalog_meta.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_and_list_passes_filters(svc):
    create = ModelConfigCreate(name="gpt", model_name="GPT-4")

    assert (await views.create_model_config(create, ctx=CTX, db=DB)).data == "created"
    svc.create_config.assert_awaited_once_with(create)

    resp = await views.list_model_configs(vendor="openai", model_type="llm", source="builtin", q="gpt", ctx=CTX, db=DB)
    svc.list_configs.assert_awaited_once_with(vendor="openai", model_type="llm", source="builtin", q="gpt")
    assert resp.data == ["cfg"]


@pytest.mark.asyncio
async def test_get_update_delete(svc):
    cfg_id = uuid4()
    update = ModelConfigUpdate(name="新名")

    assert (await views.get_model_config(cfg_id, ctx=CTX, db=DB)).data == "cfg-1"
    svc.get_config.assert_awaited_once_with(cfg_id)

    assert (await views.update_model_config(cfg_id, update, ctx=CTX, db=DB)).data == "updated"
    svc.update_config.assert_awaited_once_with(cfg_id, update)

    resp = await views.delete_model_config(cfg_id, ctx=CTX, db=DB)
    svc.delete_config.assert_awaited_once_with(cfg_id)
    assert resp.message == "已删除"


@pytest.mark.asyncio
async def test_builtin_credentials_upsert_and_delete(svc):
    cfg_id = uuid4()
    body = ModelBuiltinCredentialsIn(api_key="sk-1")

    assert (await views.upsert_builtin_credentials(cfg_id, body, ctx=CTX, db=DB)).data == "creds-set"
    svc.upsert_builtin_credentials.assert_awaited_once_with(cfg_id, body)

    assert (await views.delete_builtin_credentials(cfg_id, ctx=CTX, db=DB)).data == "creds-cleared"
    svc.delete_builtin_credentials.assert_awaited_once_with(cfg_id)
