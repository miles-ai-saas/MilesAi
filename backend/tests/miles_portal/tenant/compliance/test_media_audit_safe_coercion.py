"""视觉审核 ``safe`` 字段归一 + 入站附图预算与非法 ID 兜底。

回归背景：

1. 模型常把布尔写成字符串（``{"safe": "false"}``）。历史实现 ``bool(parsed["safe"])``
   对 ``"false"`` 求值为 **True** —— 判了违规却放行，这是合规链路上的漏拦截而非显示问题；
2. 判了 ``safe=false`` 却没给 ``category`` 时，历史实现把 ``"none"`` 写进拦截日志，
   运维侧看起来像「无风险」，与实际的拦截动作自相矛盾；
3. 入站附图可能来自 A2A / 脚本拼装的 dict，``attachment_id`` 不是合法 UUID 时
   ``UUID(str(...))`` 抛 ValueError 会漏成 500。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError
from miles_common.schemas.media import MediaRefIn
from miles_core.models.compliance.models import SensitiveAction
from miles_portal.tenant.compliance.services.compliance.intercept import ComplianceInterceptMixin
from miles_portal.tenant.compliance.services.compliance.media_audit import (
    DEFAULT_MAX_MEDIA_AUDIT,
    check_media_safety,
    coerce_safe,
)


class _Svc(ComplianceInterceptMixin):
    def __init__(self) -> None:
        self.db = MagicMock()
        self.ctx = SimpleNamespace(tenant_id=uuid4(), user_id=uuid4())
        self.logged: list[dict] = []

    async def log_intercept(self, **kwargs):  # noqa: ANN003
        self.logged.append(kwargs)


# ── coerce_safe ─────────────────────────────────────────────


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (True, True),
        (False, False),
        (None, True),
        ("false", False),
        ("False", False),
        (" FALSE ", False),
        ("0", False),
        ("no", False),
        ("否", False),
        ("true", True),
        ("yes", True),
        ("", True),
        (0, False),
        (1, True),
        ([], True),
    ],
)
def test_coerce_safe_normalizes_model_output(value, expected):
    assert coerce_safe(value) is expected


def test_coerce_safe_default_override():
    assert coerce_safe(None, default=False) is False


# ── check_media_safety 解析 ──────────────────────────────────


def _stub_audit_deps():
    return (
        patch(
            "miles_portal.tenant.compliance.services.compliance.media_audit.get_attachment_or_raise",
            new_callable=AsyncMock,
            return_value=SimpleNamespace(mime_type="image/png", filename="x.png"),
        ),
        patch(
            "miles_portal.tenant.compliance.services.compliance.media_audit.read_image_bytes",
            new_callable=AsyncMock,
            return_value=(b"\x89PNG", "image/png"),
        ),
        patch(
            "miles_portal.tenant.compliance.services.compliance.media_audit._pick_moderation_model",
            new_callable=AsyncMock,
            return_value=SimpleNamespace(id=uuid4()),
        ),
        patch(
            "miles_portal.tenant.compliance.services.compliance.media_audit.resolve_model_for_invoke",
            new_callable=AsyncMock,
            return_value=SimpleNamespace(id=uuid4()),
        ),
        patch("miles_portal.tenant.compliance.services.compliance.media_audit.ChatUsageSink", return_value=None),
    )


async def _audit_with_reply(reply: str) -> dict:
    aid = uuid4()
    ctx = SimpleNamespace(tenant_id=uuid4())
    get_att, read_img, pick, resolve, sink = _stub_audit_deps()
    with (
        get_att,
        read_img,
        pick,
        resolve,
        sink,
        patch(
            "miles_portal.tenant.compliance.services.compliance.media_audit.ainvoke_chat",
            new_callable=AsyncMock,
            return_value=reply,
        ),
    ):
        return await check_media_safety(aid, MagicMock(), ctx)


@pytest.mark.asyncio
async def test_string_false_is_treated_as_unsafe():
    """``{"safe": "false"}`` 必须判为不安全 —— ``bool("false")`` 才是 True。"""
    out = await _audit_with_reply('{"safe": "false", "category": "暴力", "reason": "含暴力"}')
    assert out["safe"] is False
    assert out["category"] == "暴力"


@pytest.mark.asyncio
async def test_zero_is_treated_as_unsafe():
    out = await _audit_with_reply('{"safe": 0, "category": "色情"}')
    assert out["safe"] is False


@pytest.mark.asyncio
async def test_unsafe_without_category_falls_back_to_generic_label():
    out = await _audit_with_reply('{"safe": false, "category": "", "reason": "命中"}')
    assert out["safe"] is False
    assert out["category"] == "违规"


@pytest.mark.asyncio
async def test_unsafe_with_none_category_falls_back_to_generic_label():
    out = await _audit_with_reply('{"safe": false, "category": null}')
    assert out["category"] == "违规"


@pytest.mark.asyncio
async def test_safe_without_category_stays_none():
    out = await _audit_with_reply('{"safe": true}')
    assert out["safe"] is True
    assert out["category"] == "none"


@pytest.mark.asyncio
async def test_non_object_json_is_parse_error():
    out = await _audit_with_reply("[1, 2, 3]")
    assert out["safe"] is True
    assert out["category"] == "parse_error"


@pytest.mark.asyncio
async def test_object_without_known_fields_defaults_safe():
    """对象但缺 ``safe``：按 fail-open 处理（与「无模型」一致），不误拦。"""
    out = await _audit_with_reply('{"items": [1,2]}')
    assert out["safe"] is True
    assert out["category"] == "none"


@pytest.mark.asyncio
async def test_plain_text_reply_is_parse_error():
    out = await _audit_with_reply("模型拒答")
    assert out["category"] == "parse_error"


@pytest.mark.asyncio
async def test_brace_wrapped_list_is_parse_error():
    """``[{"a": 1}]`` 里 rfind("}") 会切出 ``{"a": 1}``；对象型才接受，列表型降级。"""
    out = await _audit_with_reply('x [{"safe": false}] y')
    assert out["safe"] is False  # 大括号内是对象，正常解析
    out2 = await _audit_with_reply("{1, 2}")
    assert out2["category"] == "parse_error"


# ── check_media_input ───────────────────────────────────────


@pytest.mark.asyncio
async def test_invalid_attachment_id_is_bad_request():
    svc = _Svc()
    bad = SimpleNamespace(attachment_id="not-a-uuid")
    with pytest.raises(BadRequestError, match="附件 ID 格式非法"):
        await svc.check_media_input([bad], module="agent_chat")


@pytest.mark.asyncio
async def test_string_uuid_is_accepted():
    svc = _Svc()
    aid = uuid4()
    with patch(
        "miles_portal.tenant.compliance.services.compliance.intercept.check_media_safety",
        new_callable=AsyncMock,
        return_value={"safe": True, "category": "none", "reason": "ok"},
    ) as chk:
        await svc.check_media_input([SimpleNamespace(attachment_id=str(aid))], module="agent_chat")
    chk.assert_awaited_once()
    assert chk.await_args.args[0] == aid


@pytest.mark.asyncio
async def test_items_without_attachment_id_are_ignored():
    svc = _Svc()
    with patch(
        "miles_portal.tenant.compliance.services.compliance.intercept.check_media_safety",
        new_callable=AsyncMock,
    ) as chk:
        await svc.check_media_input([SimpleNamespace()], module="agent_chat")
    chk.assert_not_awaited()
    assert svc.logged == []


@pytest.mark.asyncio
async def test_non_image_does_not_consume_budget():
    """非图片跳过时不应计入 ``max_images``，否则 5 张附件里混入音频会少审图片。"""
    svc = _Svc()
    ids = [uuid4() for _ in range(3)]
    replies = [
        {"safe": True, "category": "none", "reason": "非图片附件"},
        {"safe": True, "category": "none", "reason": "非图片附件"},
        {"safe": True, "category": "none", "reason": "ok"},
    ]
    with patch(
        "miles_portal.tenant.compliance.services.compliance.intercept.check_media_safety",
        new_callable=AsyncMock,
        side_effect=replies,
    ) as chk:
        await svc.check_media_input(ids, module="agent_chat", max_images=1)
    assert chk.await_count == 3


@pytest.mark.asyncio
async def test_no_model_fail_opens_whole_batch():
    """无可用模型时整批放行，避免对每张图重复探测同一路径。"""
    svc = _Svc()
    ids = [uuid4() for _ in range(3)]
    with patch(
        "miles_portal.tenant.compliance.services.compliance.intercept.check_media_safety",
        new_callable=AsyncMock,
        return_value={"safe": True, "category": "none", "reason": "无可用模型"},
    ) as chk:
        await svc.check_media_input(ids, module="agent_chat")
    assert chk.await_count == 1


@pytest.mark.asyncio
async def test_budget_limits_audited_images():
    svc = _Svc()
    ids = [uuid4() for _ in range(DEFAULT_MAX_MEDIA_AUDIT + 3)]
    with patch(
        "miles_portal.tenant.compliance.services.compliance.intercept.check_media_safety",
        new_callable=AsyncMock,
        return_value={"safe": True, "category": "none", "reason": "ok"},
    ) as chk:
        await svc.check_media_input(ids, module="agent_chat")
    assert chk.await_count == DEFAULT_MAX_MEDIA_AUDIT


@pytest.mark.asyncio
async def test_dirty_budget_falls_back_to_default():
    svc = _Svc()
    ids = [uuid4() for _ in range(DEFAULT_MAX_MEDIA_AUDIT + 1)]
    with patch(
        "miles_portal.tenant.compliance.services.compliance.intercept.check_media_safety",
        new_callable=AsyncMock,
        return_value={"safe": True, "category": "none", "reason": "ok"},
    ) as chk:
        await svc.check_media_input(ids, module="agent_chat", max_images="abc")  # type: ignore[arg-type]
    assert chk.await_count == DEFAULT_MAX_MEDIA_AUDIT


@pytest.mark.asyncio
async def test_zero_budget_skips_all():
    svc = _Svc()
    with patch(
        "miles_portal.tenant.compliance.services.compliance.intercept.check_media_safety",
        new_callable=AsyncMock,
    ) as chk:
        await svc.check_media_input([uuid4()], module="agent_chat", max_images=0)
    chk.assert_not_awaited()


@pytest.mark.asyncio
async def test_block_logs_category_and_raises_with_reason():
    svc = _Svc()
    with patch(
        "miles_portal.tenant.compliance.services.compliance.intercept.check_media_safety",
        new_callable=AsyncMock,
        return_value={"safe": False, "category": "暴力", "reason": "含血腥画面"},
    ):
        with pytest.raises(BadRequestError, match="暴力（含血腥画面）"):
            await svc.check_media_input([MediaRefIn(attachment_id=uuid4())], module="agent_chat")

    logged = svc.logged[0]
    assert logged["action"] == SensitiveAction.BLOCK
    assert logged["matched_word"] == "暴力"
    assert logged["content"].startswith("[media:")


# ── 无模型 / 读图失败 / 调用失败 ─────────────────────────────


@pytest.mark.asyncio
async def test_read_image_failure_fails_open_with_error_category():
    aid = uuid4()
    with (
        patch(
            "miles_portal.tenant.compliance.services.compliance.media_audit.get_attachment_or_raise",
            new_callable=AsyncMock,
            return_value=SimpleNamespace(mime_type="image/png", filename="x.png"),
        ),
        patch(
            "miles_portal.tenant.compliance.services.compliance.media_audit.read_image_bytes",
            new_callable=AsyncMock,
            side_effect=RuntimeError("oss down"),
        ),
    ):
        out = await check_media_safety(aid, MagicMock(), SimpleNamespace(tenant_id=uuid4()))

    assert out["safe"] is True
    assert out["category"] == "error"
    assert "读图失败" in out["reason"]


@pytest.mark.asyncio
async def test_no_moderation_model_fails_open():
    aid = uuid4()
    get_att, read_img, _pick, resolve, sink = _stub_audit_deps()
    with (
        get_att,
        read_img,
        patch(
            "miles_portal.tenant.compliance.services.compliance.media_audit._pick_moderation_model",
            new_callable=AsyncMock,
            return_value=None,
        ),
        resolve,
        sink,
    ):
        out = await check_media_safety(aid, MagicMock(), SimpleNamespace(tenant_id=uuid4()))

    assert out["safe"] is True
    assert out["reason"] == "无可用模型"


@pytest.mark.asyncio
async def test_model_call_failure_fails_open_with_error_category():
    aid = uuid4()
    get_att, read_img, pick, resolve, sink = _stub_audit_deps()
    with (
        get_att,
        read_img,
        pick,
        resolve,
        sink,
        patch(
            "miles_portal.tenant.compliance.services.compliance.media_audit.ainvoke_chat",
            new_callable=AsyncMock,
            side_effect=RuntimeError("timeout"),
        ),
    ):
        out = await check_media_safety(aid, MagicMock(), SimpleNamespace(tenant_id=uuid4()))

    assert out["safe"] is True
    assert out["category"] == "error"


# ── _pick_moderation_model ──────────────────────────────────


def _model(model_type: str, *, sort_order: int = 0):
    return SimpleNamespace(
        id=uuid4(),
        model_type=model_type,
        sort_order=sort_order,
        is_active=True,
        tenant_id=None,
        publish_status="published",
    )


@pytest.mark.asyncio
async def test_pick_prefers_vision_model():
    from miles_portal.tenant.compliance.services.compliance import media_audit as mod

    vision = _model("vision")
    llm = _model("llm")
    calls: list = []

    class _DB:
        async def execute(self, stmt):
            calls.append(list(stmt.compile().params.values()))
            row = vision if len(calls) == 1 else llm
            return SimpleNamespace(scalar_one_or_none=lambda: row)

    out = await mod._pick_moderation_model(_DB(), uuid4())
    assert out is vision
    assert len(calls) == 1
    assert "vision" in calls[0]


@pytest.mark.asyncio
async def test_pick_falls_back_to_llm():
    from miles_portal.tenant.compliance.services.compliance import media_audit as mod

    llm = _model("llm")
    calls: list = []

    class _DB:
        async def execute(self, stmt):
            calls.append(str(stmt))
            return SimpleNamespace(scalar_one_or_none=lambda: llm if len(calls) == 2 else None)

    out = await mod._pick_moderation_model(_DB(), uuid4())
    assert out is llm
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_pick_returns_none_without_candidates():
    from miles_portal.tenant.compliance.services.compliance import media_audit as mod

    class _DB:
        async def execute(self, _stmt):
            return SimpleNamespace(scalar_one_or_none=lambda: None)

    assert await mod._pick_moderation_model(_DB(), uuid4()) is None
