"""``generative_model_resolve``：生成模型解析的优先级、软删与脏配置。

这条链路决定「生图/生视频/TTS 到底用哪个模型厂商」：解析错一位就是打到别家
厂商、记到别的租户账上，或调用一个已被删除的配置。三个函数（image/video/tts）
此前是同一段逻辑的三份复制，软删过滤只在其中一处出现过 —— 现在收敛到一处，
本文件按「优先级 → 类型校验 → 软删 → 脏配置」四个维度钉住。
"""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError
from miles_core.models.model import ModelConfig
from miles_core.models.model.catalog import ModelCapabilityType, ModelVendor
from miles_portal.tenant.models.services import generative_model_resolve as gm


def _model(model_type: str, *, vendor: str = ModelVendor.QWEN.value, **overrides: Any) -> ModelConfig:
    payload: dict[str, Any] = {
        "id": uuid4(),
        "tenant_id": None,
        "name": f"{model_type}-{vendor}",
        "provider": vendor,
        "model_name": "m",
        "model_code": "m",
        "vendor": vendor,
        "model_type": model_type,
        "extra": {},
        "is_active": True,
    }
    payload.update(overrides)
    return ModelConfig(**payload)


def _ctx() -> Any:
    return SimpleNamespace(tenant_id=uuid4())


def _db(row: Any = None) -> AsyncMock:
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = row
    db.execute.return_value = result
    return db


@pytest.fixture
def passthrough_resolve(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, Any]]:
    """把 ``resolve_model_for_invoke`` 换成记录器：本文件只测「选了哪个模型」。"""
    seen: list[tuple[Any, Any]] = []

    async def fake(_db: Any, model: ModelConfig, tenant_id: Any) -> ModelConfig:
        seen.append((model, tenant_id))
        return model

    monkeypatch.setattr(gm, "resolve_model_for_invoke", fake)
    return seen


@pytest.fixture
def forbidden_default(monkeypatch: pytest.MonkeyPatch) -> None:
    async def boom(**_kwargs: Any) -> ModelConfig:
        raise AssertionError("显式 id 命中后不应再取默认模型")

    monkeypatch.setattr(gm, "pick_default_generative_model", boom)


# ---------------------------------------------------------------- 脏 agent 配置


@pytest.mark.parametrize("dirty", ["qwen-image", ["x"], {"a": 1}, "万相", 12.5])
async def test_dirty_agent_config_model_id_is_readable_400(dirty: Any):
    """回归：``UUID(str("qwen-image"))`` 曾抛 ValueError → HTTP 500。"""
    with pytest.raises(BadRequestError, match="generative_image_model_id 格式无效"):
        await gm.resolve_image_gen_model(
            _db(),
            _ctx(),
            model_config_id=None,
            agent_config={"generative_image_model_id": dirty},
        )


@pytest.mark.parametrize(
    ("func", "key"),
    [
        (gm.resolve_image_gen_model, "generative_image_model_id"),
        (gm.resolve_video_gen_model, "generative_video_model_id"),
        (gm.resolve_tts_model, "generative_tts_model_id"),
    ],
)
async def test_each_kind_names_its_own_config_key(func: Any, key: str):
    with pytest.raises(BadRequestError, match=key):
        await func(_db(), _ctx(), model_config_id=None, agent_config={key: "not-a-uuid"})


async def test_non_dict_agent_config_is_ignored(passthrough_resolve: list[Any], monkeypatch: pytest.MonkeyPatch):
    """``agent.config`` 可能是数组/字符串：不能让 ``.get`` 抛 AttributeError。"""
    default = _model(ModelCapabilityType.IMAGE_GEN.value)

    async def pick(**_kwargs: Any) -> ModelConfig:
        return default

    monkeypatch.setattr(gm, "pick_default_generative_model", pick)

    out = await gm.resolve_image_gen_model(_db(), _ctx(), model_config_id=None, agent_config=["x"])  # type: ignore[arg-type]

    assert out is default


# ---------------------------------------------------------------- 优先级


async def test_explicit_id_wins_over_agent_model(passthrough_resolve: list[Any], forbidden_default: None):
    explicit = _model(ModelCapabilityType.IMAGE_GEN.value)
    agent_model = _model(ModelCapabilityType.IMAGE_GEN.value, vendor=ModelVendor.DOUBAO.value)
    ctx = _ctx()

    out = await gm.resolve_image_gen_model(_db(explicit), ctx, model_config_id=explicit.id, agent_model=agent_model)

    assert out is explicit
    assert passthrough_resolve == [(explicit, ctx.tenant_id)]


async def test_agent_config_id_beats_agent_model(passthrough_resolve: list[Any], forbidden_default: None):
    cfg_model = _model(ModelCapabilityType.VIDEO_GEN.value)
    agent_model = _model(ModelCapabilityType.VIDEO_GEN.value, vendor=ModelVendor.DOUBAO.value)

    out = await gm.resolve_video_gen_model(
        _db(cfg_model),
        _ctx(),
        model_config_id=None,
        agent_model=agent_model,
        agent_config={"generative_video_model_id": str(cfg_model.id)},
    )

    assert out is cfg_model


async def test_explicit_id_beats_agent_config(monkeypatch: pytest.MonkeyPatch):
    explicit = _model(ModelCapabilityType.TTS.value)
    cfg_model = _model(ModelCapabilityType.TTS.value)
    seen: list[ModelConfig] = []

    async def fake(_db: Any, model: ModelConfig, _tid: Any) -> ModelConfig:
        seen.append(model)
        return model

    monkeypatch.setattr(gm, "resolve_model_for_invoke", fake)

    out = await gm.resolve_tts_model(
        _db(explicit),
        _ctx(),
        model_config_id=explicit.id,
        agent_config={"generative_tts_model_id": str(cfg_model.id)},
    )

    assert out is explicit
    assert seen == [explicit]


async def test_agent_model_used_when_type_matches(passthrough_resolve: list[Any], forbidden_default: None):
    agent_model = _model(ModelCapabilityType.VIDEO_GEN.value)

    out = await gm.resolve_video_gen_model(_db(), _ctx(), model_config_id=None, agent_model=agent_model)

    assert out is agent_model


@pytest.mark.parametrize(
    ("func", "agent_type", "expected_type"),
    [
        (gm.resolve_image_gen_model, ModelCapabilityType.VIDEO_GEN.value, ModelCapabilityType.IMAGE_GEN.value),
        (gm.resolve_video_gen_model, ModelCapabilityType.IMAGE_GEN.value, ModelCapabilityType.VIDEO_GEN.value),
        (gm.resolve_tts_model, ModelCapabilityType.IMAGE_GEN.value, ModelCapabilityType.TTS.value),
    ],
)
async def test_agent_model_with_wrong_type_falls_back_to_default(
    func: Any,
    agent_type: str,
    expected_type: str,
    monkeypatch: pytest.MonkeyPatch,
    passthrough_resolve: list[Any],
):
    agent_model = _model(agent_type)
    default = _model(expected_type)
    asked: list[str] = []

    async def pick(**kwargs: Any) -> ModelConfig:
        asked.append(kwargs["model_type"])
        return default

    monkeypatch.setattr(gm, "pick_default_generative_model", pick)

    out = await func(_db(), _ctx(), model_config_id=None, agent_model=agent_model)

    assert out is default
    assert asked == [expected_type]


# ---------------------------------------------------------------- 错误分支


@pytest.mark.parametrize(
    ("func", "match"),
    [
        (gm.resolve_image_gen_model, "生图模型配置不存在或已禁用"),
        (gm.resolve_video_gen_model, "生视频模型配置不存在或已禁用"),
        (gm.resolve_tts_model, "TTS 模型配置不存在或已禁用"),
    ],
)
async def test_missing_explicit_id_is_readable_400(func: Any, match: str):
    with pytest.raises(BadRequestError, match=match):
        await func(_db(row=None), _ctx(), model_config_id=uuid4())


@pytest.mark.parametrize(
    ("func", "row_type", "expected_type"),
    [
        (gm.resolve_image_gen_model, ModelCapabilityType.TTS.value, "image_gen"),
        (gm.resolve_video_gen_model, ModelCapabilityType.TTS.value, "video_gen"),
        (gm.resolve_tts_model, ModelCapabilityType.VIDEO_GEN.value, "tts"),
    ],
)
async def test_wrong_type_explicit_id_is_readable_400(func: Any, row_type: str, expected_type: str):
    row = _model(row_type)

    with pytest.raises(BadRequestError, match=f"不是 {expected_type} 类型"):
        await func(_db(row=row), _ctx(), model_config_id=row.id)


@pytest.mark.parametrize(
    ("func", "message"),
    [
        (gm.resolve_image_gen_model, "未找到可用的 image_gen 模型"),
        (gm.resolve_video_gen_model, "未找到可用的 video_gen 模型"),
        (gm.resolve_tts_model, "未找到可用的 tts 模型"),
    ],
)
async def test_no_default_available_is_readable_400(func: Any, message: str, monkeypatch: pytest.MonkeyPatch):
    async def pick(**_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(gm, "pick_default_generative_model", pick)

    with pytest.raises(BadRequestError, match=message):
        await func(_db(), _ctx(), model_config_id=None)


# ---------------------------------------------------------------- 默认选取 SQL


def _captured_where(db: AsyncMock) -> str:
    stmt = db.execute.call_args.args[0]
    return str(stmt)


async def test_default_lookup_excludes_deleted_and_unpublished_platform_models():
    """回归：软删只写 deleted_at，曾让「已删除的模型」继续被选为租户默认。

    平台级默认还要求 ``publish_status=published``：下架模型不该被自动选中，
    否则整条链路报「内置模型未发布」，而本可回落到下一家厂商。
    """
    db = _db(row=None)

    assert await gm.pick_default_generative_model(db=db, model_type=ModelCapabilityType.IMAGE_GEN.value, tenant_id=uuid4()) is None

    assert db.execute.await_count == 2  # 先租户级，再平台级
    for call in db.execute.await_args_list:
        sql = str(call.args[0])
        assert "deleted_at IS NULL" in sql
    platform_where = str(db.execute.await_args_list[1].args[0])
    assert "agt_model_configs.publish_status = :" in platform_where
    tenant_where = str(db.execute.await_args_list[0].args[0])
    assert "agt_model_configs.publish_status = :" not in tenant_where  # 自定义模型的发布态无意义


async def test_default_lookup_prefers_tenant_then_platform(monkeypatch: pytest.MonkeyPatch):
    tenant_row = _model(ModelCapabilityType.IMAGE_GEN.value, tenant_id=uuid4())

    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = tenant_row
    db.execute.return_value = result

    out = await gm.pick_default_generative_model(
        db=db,
        model_type=ModelCapabilityType.IMAGE_GEN.value,
        tenant_id=tenant_row.tenant_id,
    )

    assert out is tenant_row
    assert db.execute.await_count == 1  # 租户级命中即止


async def test_explicit_lookup_filters_deleted_rows():
    db = _db(row=None)

    with pytest.raises(BadRequestError, match="不存在或已禁用"):
        await gm.resolve_image_gen_model(db, _ctx(), model_config_id=uuid4())

    assert "deleted_at IS NULL" in _captured_where(db)


async def test_vendor_priority_orders_qwen_then_doubao():
    """默认模型排序：万相 → 豆包 → 其它（``case`` 由 SQL 求值，这里只钉结构）。"""
    db = _db(row=None)

    await gm.pick_default_generative_model(db=db, model_type=ModelCapabilityType.IMAGE_GEN.value, tenant_id=uuid4())

    sql = str(db.execute.await_args_list[0].args[0])
    assert "ORDER BY" in sql.upper()
