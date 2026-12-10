"""入出站文本扫描与试跑扫描：命中记录、BLOCK 拦截、无词库短路。

回归背景：

- ``check_input`` / ``check_output`` 的区别只是 ``direction``，但拦截判定必须都基于
  ``CompliancePipeline.scan`` 的 ``has_block``（BLOCK 优先于 WARN），不能靠「命中即拦」
  —— 只配了 WARN 词库的租户若被拦，属于误伤；
- 试跑扫描（``scan_text``）要如实反映「是否启用了扫描」（``scanning_enabled``），
  否则运营会以为词库已生效而实际未绑定；
- 拦截日志的 ``content_snippet`` 必须截断，避免把整篇对话正文写进审计表。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError
from miles_core.models.compliance.constants import SensitiveAction
from miles_core.models.compliance.pipeline import CompliancePipeline
from miles_portal.tenant.compliance.services.compliance.intercept import ComplianceInterceptMixin


class _Svc(ComplianceInterceptMixin):
    def __init__(self, words=None) -> None:
        self.db = MagicMock()
        self.db.add = MagicMock()
        self.ctx = SimpleNamespace(tenant_id=uuid4(), user_id=uuid4())
        self._words = words or []
        self.logged: list[dict] = []

    async def compliance_pipeline(self):  # 覆盖 mixin 的取词逻辑，专注扫描行为
        return CompliancePipeline(self._words) if self._words else None

    async def log_intercept(self, **kwargs):  # noqa: ANN003
        self.logged.append(kwargs)


class _RawSvc(ComplianceInterceptMixin):
    """不覆写 ``log_intercept``：用来验证真实落库字段（截断 / None）。"""

    def __init__(self) -> None:
        self.db = MagicMock()
        self.ctx = SimpleNamespace(tenant_id=uuid4(), user_id=uuid4())


# ── 无词库短路 ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_check_input_passthrough_without_words():
    svc = _Svc()
    assert await svc.check_input("任意内容", module="agent_chat") == "任意内容"
    assert svc.logged == []


@pytest.mark.asyncio
async def test_check_output_passthrough_without_words():
    svc = _Svc()
    assert await svc.check_output("任意内容", module="agent_chat") == "任意内容"


@pytest.mark.asyncio
async def test_scan_text_reports_scanning_disabled():
    svc = _Svc()
    out = await svc.scan_text(SimpleNamespace(text="任意", module="compliance"))
    assert out.scanning_enabled is False
    assert out.blocked is False
    assert out.warned is False
    assert out.matches == []
    assert svc.logged == []


# ── BLOCK / WARN ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_check_input_blocks_and_logs():
    svc = _Svc([("退款诈骗", SensitiveAction.BLOCK)])
    with pytest.raises(BadRequestError, match="退款诈骗"):
        await svc.check_input("这是退款诈骗话术", module="agent_chat")

    logged = svc.logged[0]
    assert logged["direction"] == "in"
    assert logged["action"] == SensitiveAction.BLOCK
    assert logged["matched_word"] == "退款诈骗"
    assert logged["module"] == "agent_chat"


@pytest.mark.asyncio
async def test_check_input_warn_does_not_raise_but_logs():
    """只配 WARN 词库的租户不该被拦。"""
    svc = _Svc([("退款", SensitiveAction.WARN)])
    assert await svc.check_input("退款怎么处理", module="agent_chat") == "退款怎么处理"
    assert svc.logged[0]["action"] == SensitiveAction.WARN


@pytest.mark.asyncio
async def test_check_output_direction_is_out():
    svc = _Svc([("内部机密", SensitiveAction.BLOCK)])
    with pytest.raises(BadRequestError, match="输出内容包含敏感词"):
        await svc.check_output("内部机密如下", module="agent_chat")
    assert svc.logged[0]["direction"] == "out"


@pytest.mark.asyncio
async def test_block_wins_over_warn_in_log():
    """同一次扫描里 BLOCK 与 WARN 同时命中：动作必须记 BLOCK。"""
    svc = _Svc([("退款", SensitiveAction.WARN), ("诈骗", SensitiveAction.BLOCK)])
    with pytest.raises(BadRequestError):
        await svc.check_input("退款诈骗", module="agent_chat")
    assert svc.logged[0]["action"] == SensitiveAction.BLOCK


# ── 试跑扫描 ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_scan_text_block_logs_once_and_returns_matches():
    svc = _Svc([("诈骗", SensitiveAction.BLOCK), ("退款", SensitiveAction.WARN)])
    out = await svc.scan_text(SimpleNamespace(text="退款诈骗", module="compliance"))

    assert out.scanning_enabled is True
    assert out.blocked is True
    assert out.warned is True
    assert {m.word for m in out.matches} == {"诈骗", "退款"}
    assert len(svc.logged) == 1
    assert svc.logged[0]["action"] == SensitiveAction.BLOCK


@pytest.mark.asyncio
async def test_scan_text_warn_only_logs_warn():
    svc = _Svc([("退款", SensitiveAction.WARN)])
    out = await svc.scan_text(SimpleNamespace(text="退款", module="compliance"))
    assert out.warned is True
    assert out.blocked is False
    assert svc.logged[0]["action"] == SensitiveAction.WARN


@pytest.mark.asyncio
async def test_scan_text_clean_text_logs_nothing():
    svc = _Svc([("退款", SensitiveAction.WARN)])
    out = await svc.scan_text(SimpleNamespace(text="无关内容", module="compliance"))
    assert out.matches == []
    assert svc.logged == []


# ── 拦截日志落库 ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_log_intercept_truncates_content_to_500_chars():
    from miles_portal.tenant.compliance.services.compliance import intercept as mod

    svc = _RawSvc()
    added: list = []
    with patch.object(mod, "InterceptLog", side_effect=lambda **kw: added.append(kw) or MagicMock()):
        await svc.log_intercept(
            module="agent_chat",
            direction="in",
            matched_word="x",
            action=SensitiveAction.BLOCK,
            content="y" * 1000,
        )

    assert len(added[0]["content_snippet"]) == 500
    assert added[0]["tenant_id"] == svc.ctx.tenant_id
    assert added[0]["user_id"] == svc.ctx.user_id
    svc.db.add.assert_called_once()


@pytest.mark.asyncio
async def test_log_intercept_handles_empty_content():
    from miles_portal.tenant.compliance.services.compliance import intercept as mod

    svc = _RawSvc()
    added: list = []
    with patch.object(mod, "InterceptLog", side_effect=lambda **kw: added.append(kw) or MagicMock()):
        await svc.log_intercept(
            module="agent_chat",
            direction="in",
            matched_word=None,
            action=SensitiveAction.WARN,
            content="",
        )

    assert added[0]["content_snippet"] is None


@pytest.mark.asyncio
async def test_compliance_pipeline_returns_none_when_tenant_has_no_words():
    svc = _Svc()

    class _Real(ComplianceInterceptMixin):
        db = MagicMock()
        ctx = SimpleNamespace(tenant_id=uuid4(), user_id=uuid4())

    with patch(
        "miles_portal.tenant.compliance.services.compliance.intercept.load_tenant_scan_words",
        new_callable=AsyncMock,
        return_value=[],
    ):
        assert await _Real().compliance_pipeline() is None

    with patch(
        "miles_portal.tenant.compliance.services.compliance.intercept.load_tenant_scan_words",
        new_callable=AsyncMock,
        return_value=[("退款", SensitiveAction.WARN)],
    ):
        pipe = await _Real().compliance_pipeline()
    assert isinstance(pipe, CompliancePipeline)
    assert svc.db is not None


@pytest.mark.asyncio
async def test_check_output_warn_returns_text():
    svc = _Svc([("退款", SensitiveAction.WARN)])
    assert await svc.check_output("退款", module="agent_chat") == "退款"
    assert svc.logged[0]["action"] == SensitiveAction.WARN
