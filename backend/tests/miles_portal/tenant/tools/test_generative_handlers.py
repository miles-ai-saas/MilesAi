"""内置生图/生视频/TTS handler：参数解析、异步开关与返回契约。

这些 handler 的入参来自 **LLM 生成的 tool call**，类型完全不可控：``"fast"`` 语速、
字符串 ``"3"`` 时长、空图片列表都是可预期输入。任一处直接 ``float()``/``[0]``
都会把模型参数错误变成 HTTP 500。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError
from miles_core.tenant import TenantContext
from miles_portal.tenant.tools.handlers import generative as mod

TENANT = uuid4()


def make_ctx() -> TenantContext:
    return TenantContext(
        user_id=uuid4(),
        tenant_id=TENANT,
        username="tester",
        is_superuser=False,
        permissions=frozenset(),
    )


@pytest.fixture
def env(monkeypatch):
    db = AsyncMock()
    db.get = AsyncMock(return_value=None)

    speech = AsyncMock(return_value={"attachment_id": "a1", "mime_type": "audio/wav", "text_length": 2})
    image = AsyncMock(
        return_value=SimpleNamespace(
            attachment_ids=[uuid4()],
            media_asset_ids=[uuid4()],
            mime_type="image/png",
        )
    )
    video = AsyncMock(
        return_value=SimpleNamespace(
            attachment_id=uuid4(),
            media_asset_ids=[],
            mime_type="video/mp4",
            duration_sec=5,
            media_asset_id=None,
        )
    )

    monkeypatch.setattr(mod, "generate_speech_for_model", speech)

    import miles_portal.tenant.generative.services.orchestration as orch

    monkeypatch.setattr(orch, "generate_image_for_model", image)
    monkeypatch.setattr(orch, "generate_video_for_model", video)

    monkeypatch.setattr(mod, "resolve_tts_model", AsyncMock(return_value=SimpleNamespace(id=uuid4())))

    import miles_portal.tenant.models.services.generative_model_resolve as resolve_mod

    monkeypatch.setattr(resolve_mod, "resolve_image_gen_model", AsyncMock(return_value=SimpleNamespace(id=uuid4())))
    monkeypatch.setattr(resolve_mod, "resolve_video_gen_model", AsyncMock(return_value=SimpleNamespace(id=uuid4())))

    import miles_portal.tenant.generative.services.job as job_mod

    service = SimpleNamespace(
        submit_image=AsyncMock(return_value=SimpleNamespace(id=uuid4())),
        submit_video=AsyncMock(return_value=SimpleNamespace(id=uuid4())),
    )
    flags = SimpleNamespace(image=False, video=False)

    class _FakeJobService:
        """handler 内部 `from ... import GenerativeJobService` 后再取静态开关。"""

        def __new__(cls, db, ctx):  # noqa: ANN001, ANN204
            return service

        @staticmethod
        def image_async_enabled() -> bool:
            return flags.image

        @staticmethod
        def video_async_enabled() -> bool:
            return flags.video

    monkeypatch.setattr(job_mod, "GenerativeJobService", _FakeJobService)

    return SimpleNamespace(
        db=db,
        ctx=make_ctx(),
        speech=speech,
        image=image,
        video=video,
        service=service,
        flags=flags,
    )


# ── 参数解析工具 ───────────────────────────────────────────────


@pytest.mark.parametrize("value", [None, "", "not-a-uuid", 12345])
def test_parse_optional_uuid_returns_none(value) -> None:
    assert mod._parse_optional_uuid(value) is None


def test_parse_optional_uuid_accepts_uuid_string() -> None:
    raw = uuid4()

    assert mod._parse_optional_uuid(str(raw)) == raw
    assert mod._parse_optional_uuid(raw) == raw


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, 1.0),
        ("", 1.0),
        ("fast", 1.0),
        ([1], 1.0),
        ("1.5", 1.5),
        (1.0, 1.0),
        (0.1, 0.5),
        (9, 2.0),
    ],
)
def test_parse_speech_rate(value, expected) -> None:
    # LLM 给出的语速不可控：非法值回退 1.0，越界夹取，绝不抛错
    assert mod._parse_speech_rate(value) == expected


# ── 智能体模型上下文 ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_agent_context_without_agent_id(env) -> None:
    model, cfg = await mod._load_agent_model_context(env.db, None)

    assert (model, cfg) == (None, {})
    env.db.get.assert_not_awaited()


@pytest.mark.asyncio
async def test_agent_context_missing_agent(env) -> None:
    env.db.get = AsyncMock(return_value=None)

    assert await mod._load_agent_model_context(env.db, uuid4()) == (None, {})


@pytest.mark.asyncio
async def test_agent_context_non_dict_config(env) -> None:
    agent = SimpleNamespace(config=["bad"], model_config_id=None)
    env.db.get = AsyncMock(return_value=agent)

    model, cfg = await mod._load_agent_model_context(env.db, uuid4())

    assert model is None
    assert cfg == {}


@pytest.mark.asyncio
async def test_agent_context_loads_bound_model(env) -> None:
    model_row = SimpleNamespace(id=uuid4())
    agent = SimpleNamespace(config={"k": "v"}, model_config_id=uuid4())
    env.db.get = AsyncMock(side_effect=[agent, model_row])

    model, cfg = await mod._load_agent_model_context(env.db, uuid4())

    assert model is model_row
    assert cfg == {"k": "v"}


# ── TTS ────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("params", [{}, {"text": "   "}, {"prompt": ""}])
async def test_speech_requires_text(env, params) -> None:
    with pytest.raises(BadRequestError, match="text"):
        await mod.handle_generate_speech(params, db=env.db, ctx=env.ctx, agent_id=None)

    env.speech.assert_not_awaited()


@pytest.mark.asyncio
async def test_speech_accepts_prompt_alias(env) -> None:
    await mod.handle_generate_speech({"prompt": "你好"}, db=env.db, ctx=env.ctx, agent_id=None)

    assert env.speech.await_args.kwargs["text"] == "你好"


@pytest.mark.asyncio
async def test_speech_defaults_voice_and_rate(env) -> None:
    await mod.handle_generate_speech({"text": "你好"}, db=env.db, ctx=env.ctx, agent_id=None)

    assert env.speech.await_args.kwargs["voice"] == "longxiaochun"
    assert env.speech.await_args.kwargs["speech_rate"] == 1.0


@pytest.mark.asyncio
async def test_speech_tolerates_bad_rate(env) -> None:
    # 关键回归：LLM 传 "fast" 不能变成 500
    await mod.handle_generate_speech(
        {"text": "你好", "speech_rate": "fast"},
        db=env.db,
        ctx=env.ctx,
        agent_id=None,
    )

    assert env.speech.await_args.kwargs["speech_rate"] == 1.0


@pytest.mark.asyncio
async def test_speech_passes_resolved_model(env, monkeypatch) -> None:
    model = SimpleNamespace(id=uuid4())
    monkeypatch.setattr(mod, "resolve_tts_model", AsyncMock(return_value=model))

    await mod.handle_generate_speech({"text": "hi"}, db=env.db, ctx=env.ctx, agent_id=None)

    assert env.speech.await_args.args[2] is model


@pytest.mark.asyncio
async def test_speech_forwards_agent_id(env) -> None:
    agent_id = uuid4()

    await mod.handle_generate_speech({"text": "hi"}, db=env.db, ctx=env.ctx, agent_id=agent_id)

    assert env.speech.await_args.kwargs["agent_id"] == agent_id


# ── 生图（同步） ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_image_sync_returns_attachment_ids(env) -> None:
    out = await mod.handle_generate_image({"prompt": "一只猫"}, db=env.db, ctx=env.ctx, agent_id=None)

    assert out["kind"] == "image"
    assert out["attachment_ids"] == [out["attachment_id"]]
    assert out["media_asset_ids"] and out["media_asset_id"] == out["media_asset_ids"][0]
    assert out["mime_type"] == "image/png"
    assert "1 张" in out["message"]


@pytest.mark.asyncio
async def test_image_sync_empty_result_is_400(env) -> None:
    env.image.return_value = SimpleNamespace(attachment_ids=[], media_asset_ids=[], mime_type="image/png")

    # 关键回归：空结果此前 ids[0] → IndexError → 500
    with pytest.raises(BadRequestError, match="未返回任何结果"):
        await mod.handle_generate_image({"prompt": "猫"}, db=env.db, ctx=env.ctx, agent_id=None)


@pytest.mark.asyncio
async def test_image_sync_without_media_assets(env) -> None:
    env.image.return_value = SimpleNamespace(
        attachment_ids=[uuid4(), uuid4()],
        media_asset_ids=None,
        mime_type="image/jpeg",
    )

    out = await mod.handle_generate_image({"prompt": "猫"}, db=env.db, ctx=env.ctx, agent_id=None)

    assert out["media_asset_ids"] == []
    assert out["media_asset_id"] is None
    assert "2 张" in out["message"]


@pytest.mark.asyncio
async def test_image_accepts_description_alias(env) -> None:
    await mod.handle_generate_image({"description": "描述生图"}, db=env.db, ctx=env.ctx, agent_id=None)

    # prompt_guard 会追加「仅一幅画面」约束，故只断言前缀来自 description
    assert env.image.await_args.kwargs["prompt"].startswith("描述生图")


@pytest.mark.asyncio
async def test_image_passes_reference_attachment(env) -> None:
    att = uuid4()

    await mod.handle_generate_image(
        {"prompt": "猫", "image_attachment_id": str(att), "size": "512x512", "n": 2},
        db=env.db,
        ctx=env.ctx,
        agent_id=None,
    )

    kwargs = env.image.await_args.kwargs
    assert kwargs["reference_attachment_id"] == att
    assert kwargs["size"] == "512x512"
    assert kwargs["n"] == 2


@pytest.mark.asyncio
async def test_image_invalid_attachment_uuid_is_ignored(env) -> None:
    await mod.handle_generate_image(
        {"prompt": "猫", "image_attachment_id": "not-a-uuid"},
        db=env.db,
        ctx=env.ctx,
        agent_id=None,
    )

    assert env.image.await_args.kwargs["reference_attachment_id"] is None


@pytest.mark.asyncio
async def test_image_async_submits_job(env) -> None:
    env.flags.image = True

    out = await mod.handle_generate_image({"prompt": "猫", "n": 2}, db=env.db, ctx=env.ctx, agent_id=uuid4())

    assert out["status"] == "pending"
    assert out["kind"] == "image"
    env.image.assert_not_awaited()
    body = env.service.submit_image.await_args.args[0]
    assert body.n == 2
    # 当轮偏好要随任务参数落库：Celery worker 没有 ContextVar
    cfg = env.service.submit_image.await_args.kwargs["agent_config"]
    assert cfg["_generative_image_n"] == 2
    assert "_image_allow_collage" in cfg


@pytest.mark.asyncio
async def test_image_async_records_agent_source(env) -> None:
    env.flags.image = True
    agent_id = uuid4()

    await mod.handle_generate_image({"prompt": "猫"}, db=env.db, ctx=env.ctx, agent_id=agent_id)

    kwargs = env.service.submit_image.await_args.kwargs
    assert kwargs["source"] == "agent_tool"
    assert kwargs["source_ref_type"] == "agent"
    assert kwargs["source_ref_id"] == agent_id
    assert kwargs["agent_id"] == agent_id


@pytest.mark.asyncio
async def test_image_without_agent_leaves_source_ref_empty(env) -> None:
    env.flags.image = True

    await mod.handle_generate_image({"prompt": "猫"}, db=env.db, ctx=env.ctx, agent_id=None)

    kwargs = env.service.submit_image.await_args.kwargs
    assert kwargs["source_ref_type"] is None
    assert kwargs["source_ref_id"] is None


# ── 生视频 ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_video_sync_returns_contract(env) -> None:
    out = await mod.handle_generate_video({"prompt": "海边"}, db=env.db, ctx=env.ctx, agent_id=None)

    assert out["kind"] == "video"
    assert out["duration_sec"] == 5
    assert out["media_asset_id"] is None
    assert out["mime_type"] == "video/mp4"


@pytest.mark.asyncio
async def test_video_default_duration(env) -> None:
    await mod.handle_generate_video({"prompt": "海边"}, db=env.db, ctx=env.ctx, agent_id=None)

    assert env.video.await_args.kwargs["duration"] == 5


@pytest.mark.asyncio
async def test_video_bad_duration_falls_back(env) -> None:
    await mod.handle_generate_video({"prompt": "海边", "duration": "long"}, db=env.db, ctx=env.ctx, agent_id=None)

    assert env.video.await_args.kwargs["duration"] == 5


@pytest.mark.asyncio
async def test_video_numeric_string_duration(env) -> None:
    await mod.handle_generate_video({"prompt": "海边", "duration": "8"}, db=env.db, ctx=env.ctx, agent_id=None)

    assert env.video.await_args.kwargs["duration"] == 8


@pytest.mark.asyncio
async def test_video_user_preset_overrides_llm(env) -> None:
    agent_id = uuid4()
    agent = SimpleNamespace(config={"_generative_video_duration": 12}, model_config_id=None)
    env.db.get = AsyncMock(return_value=agent)

    await mod.handle_generate_video(
        {"prompt": "海边", "duration": 3},
        db=env.db,
        ctx=env.ctx,
        agent_id=agent_id,
    )

    # 用户在输入区显式设置的时长优先于 LLM 推断
    assert env.video.await_args.kwargs["duration"] == 12


@pytest.mark.asyncio
async def test_video_invalid_preset_is_ignored(env) -> None:
    agent = SimpleNamespace(config={"_generative_video_duration": "long"}, model_config_id=None)
    env.db.get = AsyncMock(return_value=agent)

    await mod.handle_generate_video({"prompt": "海边", "duration": 7}, db=env.db, ctx=env.ctx, agent_id=uuid4())

    assert env.video.await_args.kwargs["duration"] == 7


@pytest.mark.asyncio
async def test_video_zero_preset_is_ignored(env) -> None:
    agent = SimpleNamespace(config={"_generative_video_duration": 0}, model_config_id=None)
    env.db.get = AsyncMock(return_value=agent)

    await mod.handle_generate_video({"prompt": "海边", "duration": 7}, db=env.db, ctx=env.ctx, agent_id=uuid4())

    assert env.video.await_args.kwargs["duration"] == 7


@pytest.mark.asyncio
async def test_video_passes_frame_attachments(env) -> None:
    first, last = uuid4(), uuid4()

    await mod.handle_generate_video(
        {"prompt": "海边", "image_attachment_id": str(first), "last_frame_attachment_id": str(last)},
        db=env.db,
        ctx=env.ctx,
        agent_id=None,
    )

    kwargs = env.video.await_args.kwargs
    assert kwargs["image_attachment_id"] == first
    assert kwargs["last_frame_attachment_id"] == last


@pytest.mark.asyncio
async def test_video_async_submits_job(env) -> None:
    env.flags.video = True

    out = await mod.handle_generate_video({"prompt": "海边", "duration": 6}, db=env.db, ctx=env.ctx, agent_id=None)

    assert out["status"] == "pending"
    assert "generative_job_id" in out
    env.video.assert_not_awaited()
    assert env.service.submit_video.await_args.args[0].duration == 6
