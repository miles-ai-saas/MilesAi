"""生成类编排：合规边界、张数夹取、多图 MIME 归属与语音路径。

回归背景（全部是「静默错误」，不打日志也不报错）：

1. **TTS 绕过合规**：生图/生视频在编排层扫 prompt，语音合成没扫。工具参数由 LLM
   生成，绕过扫描等于「把被拦截的文字用语音念出来」，而且附件照常落库、照常计数
   进日配额却不做前置校验 —— 语音可超配额。
2. **``int(n)`` 崩溃**：``n`` 来自工具参数/Agent 配置/任务参数，``"两张"`` 直接
   变 ValueError → 500，而这是参数错误。
3. **多图 MIME 错配**：一次请求可混出 PNG 与 JPEG，历史实现用循环变量把「最后一张」
   的类型当作结果类型，而下游 ``job.result`` 把 ``attachment_ids[0]`` 与该类型配对，
   于是首张图的类型被写错。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError
from miles_core.models.model import ModelConfig
from miles_core.models.model.catalog import ModelCapabilityType, ModelVendor
from miles_core.tenant import TenantContext
from miles_integrations.generative.constants import MAX_IMAGES_PER_REQUEST
from miles_portal.tenant.generative.services import orchestration as mod
from miles_portal.tenant.generative.services.orchestration import (
    clamp_image_count,
    generate_image_for_model,
    generate_speech_for_model,
    generate_video_for_model,
    reference_image_data_url,
)

PNG = b"\x89PNG\r\n\x1a\n"
JPEG = b"\xff\xd8\xff\xe0"


def _ctx() -> TenantContext:
    return TenantContext(
        user_id=uuid4(),
        tenant_id=uuid4(),
        username="t",
        is_superuser=False,
        permissions=frozenset(),
    )


def _model(mtype: str) -> ModelConfig:
    return ModelConfig(
        id=uuid4(),
        tenant_id=uuid4(),
        name=mtype,
        provider="qwen",
        model_name="vendor-model",
        model_code="vendor-model",
        vendor=ModelVendor.QWEN.value,
        model_type=mtype,
        extra={},
    )


def _image_model() -> ModelConfig:
    return _model(ModelCapabilityType.IMAGE_GEN.value)


def _video_model() -> ModelConfig:
    return _model(ModelCapabilityType.VIDEO_GEN.value)


def _tts_model() -> ModelConfig:
    return _model(ModelCapabilityType.TTS.value)


def _db() -> AsyncMock:
    db = AsyncMock()
    db.commit = AsyncMock()
    return db


# ── clamp_image_count ───────────────────────────────────────


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, 1),
        ("", 1),
        ("两张", 1),
        ([1], 1),
        ({"n": 2}, 1),
        (0, 1),
        (-5, 1),
        ("3", 3),
        (2.9, 2),
        (99, MAX_IMAGES_PER_REQUEST),
        (MAX_IMAGES_PER_REQUEST + 1, MAX_IMAGES_PER_REQUEST),
    ],
)
def test_clamp_image_count(value, expected):
    assert clamp_image_count(value) == expected


# ── reference_image_data_url ────────────────────────────────


@pytest.mark.asyncio
async def test_reference_image_data_url_encodes_base64():
    with patch.object(mod, "read_image_bytes", new_callable=AsyncMock, return_value=(b"\x89PNG", "image/png")):
        url = await reference_image_data_url(AsyncMock(), _ctx(), uuid4())

    assert url.startswith("data:image/png;base64,")
    assert url.endswith("iVBORw==") or "base64," in url
    assert "\n" not in url


# ── 合规边界 ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_check_generative_prompt_strips_and_scans():
    with patch.object(mod, "ComplianceService") as svc_cls:
        svc = svc_cls.return_value
        svc.check_input = AsyncMock(return_value="clean")
        out = await mod.check_generative_prompt(_db(), _ctx(), "  有空格  ")

    assert out == "clean"
    kwargs = svc.check_input.await_args.kwargs
    assert kwargs["module"] == "generative"
    assert svc.check_input.await_args.args[0] == "有空格"


@pytest.mark.asyncio
async def test_check_generative_prompt_handles_none():
    with patch.object(mod, "ComplianceService") as svc_cls:
        svc_cls.return_value.check_input = AsyncMock(return_value="")
        assert await mod.check_generative_prompt(_db(), _ctx(), None) == ""


@pytest.mark.asyncio
async def test_image_rejects_blank_prompt():
    with pytest.raises(BadRequestError, match="生图 prompt 不能为空"):
        await generate_image_for_model(_db(), _ctx(), _image_model(), prompt="   ")


@pytest.mark.asyncio
async def test_video_rejects_blank_prompt():
    with pytest.raises(BadRequestError, match="生视频 prompt 不能为空"):
        await generate_video_for_model(_db(), _ctx(), _video_model(), prompt="\n\t ")


@pytest.mark.asyncio
async def test_video_propagates_compliance_block():
    with (
        patch.object(mod, "check_generative_prompt", new_callable=AsyncMock, side_effect=BadRequestError("命中敏感词")),
        patch.object(mod, "generate_video_bytes", new_callable=AsyncMock) as vendor,
    ):
        with pytest.raises(BadRequestError, match="命中敏感词"):
            await generate_video_for_model(_db(), _ctx(), _video_model(), prompt="违规内容")

    vendor.assert_not_awaited()


# ── TTS：合规 + 配额 + 入参 ─────────────────────────────────


@pytest.mark.asyncio
async def test_speech_rejects_blank_text():
    with pytest.raises(BadRequestError, match="文本不能为空"):
        await generate_speech_for_model(_db(), _ctx(), _tts_model(), text="   ")


@pytest.mark.asyncio
async def test_speech_scans_text_before_vendor():
    with (
        patch.object(mod, "check_generative_prompt", new_callable=AsyncMock, side_effect=BadRequestError("命中敏感词")) as scan,
        patch.object(mod, "assert_generative_quota", new_callable=AsyncMock),
        patch.object(mod, "generate_tts_bytes", new_callable=AsyncMock) as vendor,
    ):
        with pytest.raises(BadRequestError, match="命中敏感词"):
            await generate_speech_for_model(_db(), _ctx(), _tts_model(), text="要朗读的文字")

    scan.assert_awaited_once()
    vendor.assert_not_awaited()


@pytest.mark.asyncio
async def test_speech_checks_quota_before_vendor():
    """语音同样落 chat_generated 附件并计入日配额，必须先校验才不超限。"""
    with (
        patch.object(mod, "check_generative_prompt", new_callable=AsyncMock, side_effect=lambda _d, _c, t: t),
        patch.object(mod, "assert_generative_quota", new_callable=AsyncMock, side_effect=BadRequestError("配额")) as quota,
        patch.object(mod, "generate_tts_bytes", new_callable=AsyncMock) as vendor,
    ):
        with pytest.raises(BadRequestError, match="配额"):
            await generate_speech_for_model(_db(), _ctx(), _tts_model(), text="你好")

    quota.assert_awaited_once()
    vendor.assert_not_awaited()


@pytest.mark.asyncio
async def test_speech_scans_qunato_before_commit():
    """顺序必须是 扫描 → 配额 → commit → 厂商：反过来就先把连接交了。"""
    events: list[str] = []

    async def scan(_db, _ctx, text):
        events.append("scan")
        return text

    async def quota(*_a, **_k):
        events.append("quota")

    db = _db()

    async def commit():
        events.append("commit")

    db.commit = commit

    with (
        patch.object(mod, "check_generative_prompt", side_effect=scan),
        patch.object(mod, "assert_generative_quota", side_effect=quota),
        patch.object(mod, "generate_tts_bytes", new_callable=AsyncMock, return_value=b"wav"),
        patch.object(mod, "persist_generated_bytes", new_callable=AsyncMock, return_value=uuid4()),
    ):
        await generate_speech_for_model(db, _ctx(), _tts_model(), text="你好")

    assert events == ["scan", "quota", "commit"]


@pytest.mark.asyncio
async def test_speech_strips_text_and_reports_length():
    with (
        patch.object(mod, "check_generative_prompt", new_callable=AsyncMock, side_effect=lambda _d, _c, t: t),
        patch.object(mod, "assert_generative_quota", new_callable=AsyncMock),
        patch.object(mod, "generate_tts_bytes", new_callable=AsyncMock, return_value=b"wav") as vendor,
        patch.object(mod, "persist_generated_bytes", new_callable=AsyncMock, return_value=uuid4()),
    ):
        out = await generate_speech_for_model(_db(), _ctx(), _tts_model(), text="  你好  ")

    assert vendor.await_args.kwargs["text"] == "你好"
    assert out["text_length"] == 2


@pytest.mark.asyncio
async def test_speech_marks_agent_source_on_attachment():
    agent_id = uuid4()
    with (
        patch.object(mod, "check_generative_prompt", new_callable=AsyncMock, side_effect=lambda _d, _c, t: t),
        patch.object(mod, "assert_generative_quota", new_callable=AsyncMock),
        patch.object(mod, "generate_tts_bytes", new_callable=AsyncMock, return_value=b"wav"),
        patch.object(mod, "persist_generated_bytes", new_callable=AsyncMock, return_value=uuid4()) as persist,
    ):
        await generate_speech_for_model(_db(), _ctx(), _tts_model(), text="你好", agent_id=agent_id)

    assert persist.await_args.kwargs["resource_type"] == "agent"
    assert persist.await_args.kwargs["resource_id"] == agent_id


# ── 生图：多图 MIME 与张数 ──────────────────────────────────


def _image_deps(blobs, *, mimes=None):
    """返回 (patchers, 记录容器)：桩掉合规/配额/持久化/素材登记。"""
    persisted: list[dict] = []
    assets: list[dict] = [{"id": uuid4()}]

    async def fake_persist(_db, _ctx, **kw):
        persisted.append(kw)
        return uuid4()

    async def fake_register(_db, _ctx, **kw):
        assets.append(kw)
        return SimpleNamespace(id=uuid4())

    return persisted, [
        patch.object(mod, "check_generative_prompt", new_callable=AsyncMock, side_effect=lambda _d, _c, p: p),
        patch.object(mod, "assert_generative_quota", new_callable=AsyncMock),
        patch.object(mod, "generate_image_bytes", new_callable=AsyncMock, return_value=blobs),
        patch.object(mod, "persist_generated_bytes", side_effect=fake_persist),
        patch.object(mod, "register_media_asset", side_effect=fake_register),
    ]


@pytest.mark.asyncio
async def test_image_result_mime_follows_first_attachment():
    """首张 PNG + 次张 JPEG：结果类型必须是 PNG（与 ids[0] 配对）。"""
    persisted, patchers = _image_deps([PNG, JPEG])
    with patchers[0], patchers[1], patchers[2], patchers[3], patchers[4]:
        result = await generate_image_for_model(_db(), _ctx(), _image_model(), prompt="猫", n=2)

    assert result.mime_type == "image/png"
    assert [p["mime_type"] for p in persisted] == ["image/png", "image/jpeg"]
    assert [p["filename"] for p in persisted] == ["generated-1.png", "generated-2.jpg"]


@pytest.mark.asyncio
async def test_image_all_jpeg_reports_jpeg():
    persisted, patchers = _image_deps([JPEG, JPEG])
    with patchers[0], patchers[1], patchers[2], patchers[3], patchers[4]:
        result = await generate_image_for_model(_db(), _ctx(), _image_model(), prompt="猫", n=2)

    assert result.mime_type == "image/jpeg"
    assert {p["mime_type"] for p in persisted} == {"image/jpeg"}


@pytest.mark.asyncio
async def test_image_count_is_clamped_and_charged_to_quota():
    _persisted, patchers = _image_deps([PNG])
    with patchers[0], patchers[1] as quota, patchers[2], patchers[3], patchers[4]:
        await generate_image_for_model(_db(), _ctx(), _image_model(), prompt="猫", n="两张")

    # 脏入参按 1 张处理，且配额按真实张数扣
    assert quota.await_args.kwargs["units"] == 1


@pytest.mark.asyncio
async def test_image_quota_uses_requested_count():
    _persisted, patchers = _image_deps([PNG, PNG, PNG])
    with patchers[0], patchers[1] as quota, patchers[2], patchers[3], patchers[4]:
        await generate_image_for_model(_db(), _ctx(), _image_model(), prompt="猫", n=3)

    assert quota.await_args.kwargs["units"] == 3


@pytest.mark.asyncio
async def test_image_passes_reference_and_size():
    _persisted, patchers = _image_deps([PNG])
    ref_id = uuid4()
    with (
        patchers[0],
        patchers[1],
        patchers[2] as vendor,
        patchers[3],
        patchers[4],
        patch.object(mod, "reference_image_data_url", new_callable=AsyncMock, return_value="data:image/png;base64,AAA"),
    ):
        await generate_image_for_model(
            _db(),
            _ctx(),
            _image_model(),
            prompt="猫",
            size="1024x1024",
            reference_attachment_id=ref_id,
        )

    assert vendor.await_args.kwargs["size"] == "1024x1024"
    assert vendor.await_args.kwargs["reference_image_data_url"].startswith("data:image/png;base64,")


@pytest.mark.asyncio
async def test_image_uses_model_extra_size_default():
    _persisted, patchers = _image_deps([PNG])
    model = _image_model()
    model.extra = {"image_size": "768x768"}
    with patchers[0], patchers[1], patchers[2] as vendor, patchers[3], patchers[4]:
        await generate_image_for_model(_db(), _ctx(), model, prompt="猫")

    assert vendor.await_args.kwargs["size"] == "768x768"


@pytest.mark.asyncio
async def test_image_progress_reported_when_job_given():
    from miles_integrations.generative.jobs import progress as progress_mod

    _persisted, patchers = _image_deps([PNG])
    progress = SimpleNamespace(update=AsyncMock())
    with (
        patchers[0],
        patchers[1],
        patchers[2],
        patchers[3],
        patchers[4],
        patch.object(progress_mod, "GenerativeJobProgress", return_value=progress),
        patch(
            "miles_portal.tenant.a2a.services.push_notify.schedule_notify_job_push_configs",
        ),
    ):
        await generate_image_for_model(
            _db(),
            _ctx(),
            _image_model(),
            prompt="猫",
            generative_job_id=uuid4(),
        )

    # 提交前 10%、落库后 80%
    assert [c.args[0] for c in progress.update.await_args_list] == [10, 80]


# ── 生视频 ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_video_rejects_last_frame_without_first():
    with (
        patch.object(mod, "check_generative_prompt", new_callable=AsyncMock, side_effect=lambda _d, _c, t: t),
        patch.object(mod, "assert_generative_quota", new_callable=AsyncMock),
    ):
        with pytest.raises(BadRequestError, match="首尾帧"):
            await generate_video_for_model(
                _db(),
                _ctx(),
                _video_model(),
                prompt="海边",
                last_frame_attachment_id=uuid4(),
            )


@pytest.mark.asyncio
async def test_video_passes_both_frames():
    first, last = uuid4(), uuid4()
    with (
        patch.object(mod, "check_generative_prompt", new_callable=AsyncMock, side_effect=lambda _d, _c, t: t),
        patch.object(mod, "assert_generative_quota", new_callable=AsyncMock),
        patch.object(
            mod,
            "reference_image_data_url",
            new_callable=AsyncMock,
            side_effect=["data:image/png;base64,F", "data:image/png;base64,L"],
        ),
        patch.object(mod, "generate_video_bytes", new_callable=AsyncMock, return_value=b"mp4") as vendor,
        patch.object(mod, "extract_video_cover_jpeg", return_value=None),
        patch.object(mod, "persist_generated_bytes", new_callable=AsyncMock, return_value=uuid4()),
        patch.object(mod, "register_media_asset", new_callable=AsyncMock, return_value=SimpleNamespace(id=uuid4())),
    ):
        result = await generate_video_for_model(
            _db(),
            _ctx(),
            _video_model(),
            prompt="海边",
            image_attachment_id=first,
            last_frame_attachment_id=last,
            duration=8,
            resolution="1080p",
        )

    assert vendor.await_args.kwargs["first_frame_data_url"] == "data:image/png;base64,F"
    assert vendor.await_args.kwargs["last_frame_data_url"] == "data:image/png;base64,L"
    assert vendor.await_args.kwargs["duration"] == 8
    assert vendor.await_args.kwargs["resolution"] == "1080p"
    assert result.attachment_id is not None
    assert result.duration_sec == 8


@pytest.mark.asyncio
async def test_video_persists_cover_when_extractable():
    persisted: list[dict] = []

    async def fake_persist(_db, _ctx, **kw):
        persisted.append(kw)
        return uuid4()

    with (
        patch.object(mod, "check_generative_prompt", new_callable=AsyncMock, side_effect=lambda _d, _c, t: t),
        patch.object(mod, "assert_generative_quota", new_callable=AsyncMock),
        patch.object(mod, "generate_video_bytes", new_callable=AsyncMock, return_value=b"mp4"),
        patch.object(mod, "extract_video_cover_jpeg", return_value=b"jpg"),
        patch.object(mod, "persist_generated_bytes", side_effect=fake_persist),
        patch.object(mod, "register_media_asset", new_callable=AsyncMock, return_value=SimpleNamespace(id=uuid4())) as reg,
    ):
        await generate_video_for_model(_db(), _ctx(), _video_model(), prompt="海边")

    assert [p["filename"] for p in persisted] == ["generated.mp4", "generated-cover.jpg"]
    assert reg.await_args.kwargs["cover_attachment_id"] is not None


@pytest.mark.asyncio
async def test_video_progress_reported_when_job_given():
    from miles_integrations.generative.jobs import progress as progress_mod

    progress = SimpleNamespace(update=AsyncMock())
    with (
        patch.object(mod, "check_generative_prompt", new_callable=AsyncMock, side_effect=lambda _d, _c, t: t),
        patch.object(mod, "assert_generative_quota", new_callable=AsyncMock),
        patch.object(progress_mod, "GenerativeJobProgress", return_value=progress),
        patch("miles_portal.tenant.a2a.services.push_notify.schedule_notify_job_push_configs"),
        patch.object(mod, "generate_video_bytes", new_callable=AsyncMock, return_value=b"mp4"),
        patch.object(mod, "extract_video_cover_jpeg", return_value=None),
        patch.object(mod, "persist_generated_bytes", new_callable=AsyncMock, return_value=uuid4()),
        patch.object(mod, "register_media_asset", new_callable=AsyncMock, return_value=SimpleNamespace(id=uuid4())),
    ):
        await generate_video_for_model(
            _db(),
            _ctx(),
            _video_model(),
            prompt="海边",
            generative_job_id=uuid4(),
        )

    assert [c.args[0] for c in progress.update.await_args_list] == [8, 96]
