"""监控告警：配置读写、Webhook 出站校验与两种通知入口。"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError
from miles_core.tenant import TenantContext
from miles_portal.tenant.monitor.schemas.monitor import AlertConfig
from miles_portal.tenant.monitor.services.monitor.alerts import MonitorAlertsMixin
from miles_portal.tenant.monitor.services.monitor.service import MonitorService

TENANT = uuid4()


def make_ctx(tenant_id=None) -> TenantContext:
    return TenantContext(
        user_id=uuid4(),
        tenant_id=tenant_id or TENANT,
        username="tester",
        is_superuser=False,
        permissions=frozenset(),
    )


@pytest.fixture
def env(monkeypatch):
    db = AsyncMock()
    db.add = MagicMock()
    settings = SimpleNamespace(
        smtp_host="smtp.example.com",
        smtp_port=465,
        smtp_from="noreply@example.com",
        smtp_tls=False,
        smtp_user="user",
        smtp_password="pass",
    )
    import miles_portal.tenant.monitor.services.monitor.alerts as mod

    monkeypatch.setattr(mod, "get_settings", lambda: settings)
    return SimpleNamespace(db=db, ctx=make_ctx(), settings=settings, mod=mod)


class FakeClient:
    """``async with httpx.AsyncClient(...)`` 的最小替身；dunder 需在类上。"""

    def __init__(self, post: AsyncMock) -> None:
        self.post = post

    async def __aenter__(self) -> FakeClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


def service(env) -> MonitorService:
    return MonitorService(env.db, env.ctx)


# ── 配置读写 ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_config_default_when_missing(env) -> None:
    env.db.scalar = AsyncMock(return_value=None)

    cfg = await service(env).get_alert_config()

    assert cfg.enabled is False
    assert cfg.webhook_url == ""


@pytest.mark.asyncio
async def test_get_config_default_when_value_empty(env) -> None:
    env.db.scalar = AsyncMock(return_value=SimpleNamespace(value=None))

    assert await service(env).get_alert_config() == AlertConfig()


@pytest.mark.asyncio
async def test_get_config_reads_stored_row(env) -> None:
    env.db.scalar = AsyncMock(return_value=SimpleNamespace(value={"enabled": True, "webhook_url": "https://x.test/h"}))

    cfg = await service(env).get_alert_config()

    assert cfg.enabled is True
    assert cfg.webhook_url == "https://x.test/h"


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ["not-json-object", [1, 2, 3], {"tokens_monthly_warn_percent": 500}])
async def test_get_config_corrupted_falls_back(env, stored) -> None:
    # 关键回归：脏配置此前 model_validate 抛 ValidationError → 监控页 500
    env.db.scalar = AsyncMock(return_value=SimpleNamespace(value=stored))

    cfg = await service(env).get_alert_config()

    assert cfg == AlertConfig()


@pytest.mark.asyncio
async def test_get_config_scoped_by_tenant_key(env) -> None:
    env.db.scalar = AsyncMock(return_value=None)

    await service(env).get_alert_config()

    stmt = env.db.scalar.await_args.args[0]
    assert str(TENANT) in str(stmt.compile().params.values())


@pytest.mark.asyncio
async def test_save_config_updates_existing(env) -> None:
    row = SimpleNamespace(value={})
    env.db.scalar = AsyncMock(return_value=row)
    body = AlertConfig(enabled=True)

    out = await service(env).save_alert_config(body)

    assert out is body
    assert row.value["enabled"] is True
    env.db.add.assert_not_called()
    env.db.flush.assert_awaited_once()


@pytest.mark.asyncio
async def test_save_config_creates_row(env) -> None:
    env.db.scalar = AsyncMock(return_value=None)

    await service(env).save_alert_config(AlertConfig(enabled=True, email_notify_to="a@b.c"))

    env.db.add.assert_called_once()
    row = env.db.add.call_args.args[0]
    assert str(TENANT) in row.key
    assert row.value["email_notify_to"] == "a@b.c"
    env.db.flush.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://x/y", "not-a-url", "  "])
async def test_save_config_rejects_bad_webhook(env, url) -> None:
    # 出站地址统一判据：写入口就拒绝非 http(s)
    with pytest.raises(BadRequestError):
        await service(env).save_alert_config(AlertConfig(webhook_url=url))

    env.db.add.assert_not_called()


@pytest.mark.asyncio
async def test_save_config_accepts_https(env) -> None:
    env.db.scalar = AsyncMock(return_value=None)

    await service(env).save_alert_config(AlertConfig(webhook_url="https://hooks.example.com/x"))

    env.db.add.assert_called_once()


# ── 邮件 ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_email_skipped_without_recipients(env) -> None:
    out = await service(env)._send_alert_email(AlertConfig(), "s", "m")

    assert out["ok"] is False
    assert "未配置" in out["message"]


@pytest.mark.asyncio
async def test_email_skipped_without_smtp(env) -> None:
    env.settings.smtp_host = ""

    out = await service(env)._send_alert_email(AlertConfig(email_notify_to="a@b.c"), "s", "m")

    assert out["ok"] is False


@pytest.mark.asyncio
async def test_email_skipped_when_only_commas(env) -> None:
    out = await service(env)._send_alert_email(AlertConfig(email_notify_to=" , ,"), "s", "m")

    assert out["ok"] is False
    assert "为空" in out["message"]


@pytest.mark.asyncio
async def test_email_uses_ssl_when_tls_disabled(env, monkeypatch) -> None:
    smtp = MagicMock()
    monkeypatch.setattr(env.mod.smtplib, "SMTP_SSL", MagicMock(return_value=smtp))

    out = await service(env)._send_alert_email(AlertConfig(email_notify_to="a@b.c, d@e.f"), "s", "m")

    assert out["ok"] is True
    assert "2 位" in out["message"]
    smtp.login.assert_called_once()
    smtp.send_message.assert_called_once()
    smtp.quit.assert_called_once()


@pytest.mark.asyncio
async def test_email_uses_starttls_when_enabled(env, monkeypatch) -> None:
    env.settings.smtp_tls = True
    env.settings.smtp_user = ""
    smtp = MagicMock()
    monkeypatch.setattr(env.mod.smtplib, "SMTP", MagicMock(return_value=smtp))

    out = await service(env)._send_alert_email(AlertConfig(email_notify_to="a@b.c"), "s", "m")

    assert out["ok"] is True
    smtp.starttls.assert_called_once()
    smtp.login.assert_not_called()


@pytest.mark.asyncio
async def test_email_failure_is_reported(env, monkeypatch) -> None:
    monkeypatch.setattr(env.mod.smtplib, "SMTP_SSL", MagicMock(side_effect=OSError("refused")))

    out = await service(env)._send_alert_email(AlertConfig(email_notify_to="a@b.c"), "s", "m")

    assert out["ok"] is False
    assert "refused" in out["message"]


# ── 告警测试 ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_test_alert_without_webhook(env) -> None:
    out = await service(env).test_alert(AlertConfig())

    assert out["webhook"]["ok"] is False
    assert "未配置" in out["webhook"]["message"]


@pytest.mark.asyncio
async def test_test_alert_skips_email_section_when_unset(env) -> None:
    out = await service(env).test_alert(AlertConfig())

    assert "email" not in out


@pytest.mark.asyncio
async def test_test_alert_posts_webhook(env, monkeypatch) -> None:
    resp = SimpleNamespace(is_success=True, status_code=204)
    client = FakeClient(AsyncMock(return_value=resp))
    monkeypatch.setattr(env.mod.httpx, "AsyncClient", lambda **_: client)

    out = await service(env).test_alert(AlertConfig(webhook_url="https://hooks.example.com/x"))

    assert out["webhook"] == {"ok": True, "status": 204}
    payload = client.post.await_args.kwargs["json"]
    assert payload["event"] == "test"
    assert payload["tenant_id"] == str(TENANT)


@pytest.mark.asyncio
async def test_test_alert_reports_http_error(env, monkeypatch) -> None:
    resp = SimpleNamespace(is_success=False, status_code=502)
    client = FakeClient(AsyncMock(return_value=resp))
    monkeypatch.setattr(env.mod.httpx, "AsyncClient", lambda **_: client)

    out = await service(env).test_alert(AlertConfig(webhook_url="https://hooks.example.com/x"))

    assert out["webhook"]["ok"] is False


@pytest.mark.asyncio
async def test_test_alert_blocks_non_http_scheme(env, monkeypatch) -> None:
    # Webhook 是出站请求：测试通道也必须过统一 URL 判据
    client = FakeClient(AsyncMock())
    monkeypatch.setattr(env.mod.httpx, "AsyncClient", lambda **_: client)

    out = await service(env).test_alert(AlertConfig(webhook_url="file:///etc/passwd"))

    assert out["webhook"]["ok"] is False
    client.post.assert_not_awaited()


@pytest.mark.asyncio
async def test_test_alert_includes_email_result(env) -> None:
    out = await service(env).test_alert(AlertConfig(email_notify_to="a@b.c"))

    assert out["email"]["ok"] is False


# ── 通知入口 ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_notify_task_failed_skips_when_disabled(env, monkeypatch) -> None:
    post = AsyncMock()
    monkeypatch.setattr(MonitorAlertsMixin, "_post_alert_webhook", post)
    env.db.scalar = AsyncMock(return_value=SimpleNamespace(value={"enabled": False, "webhook_url": "https://x.test"}))

    await service(env).notify_task_failed("t", "boom")

    post.assert_not_awaited()


@pytest.mark.asyncio
async def test_notify_task_failed_skips_when_subscription_off(env, monkeypatch) -> None:
    post = AsyncMock()
    monkeypatch.setattr(MonitorAlertsMixin, "_post_alert_webhook", post)
    env.db.scalar = AsyncMock(return_value=SimpleNamespace(value={"enabled": True, "webhook_url": "https://x.test", "notify_on_task_failed": False}))

    await service(env).notify_task_failed("t", "boom")

    post.assert_not_awaited()


@pytest.mark.asyncio
async def test_notify_task_failed_posts_truncated_reason(env, monkeypatch) -> None:
    post = AsyncMock()
    monkeypatch.setattr(MonitorAlertsMixin, "_post_alert_webhook", post)
    env.db.scalar = AsyncMock(return_value=SimpleNamespace(value={"enabled": True, "webhook_url": "https://x.test"}))

    await service(env).notify_task_failed("nightly", "x" * 900)

    payload = post.await_args.args[1]
    assert payload["event"] == "task_failed"
    assert payload["task_name"] == "nightly"
    assert len(payload["fail_reason"]) == 500


@pytest.mark.asyncio
async def test_post_webhook_requires_url(env) -> None:
    out = await service(env)._post_alert_webhook(AlertConfig(), {"event": "x"})

    assert out is None


@pytest.mark.asyncio
async def test_post_webhook_swallows_failure(env, monkeypatch) -> None:
    client = FakeClient(AsyncMock(side_effect=OSError("down")))
    monkeypatch.setattr(env.mod.httpx, "AsyncClient", lambda **_: client)

    # 告警发送不能反向影响业务主路径
    await service(env)._post_alert_webhook(AlertConfig(webhook_url="https://x.test"), {"event": "x"})


@pytest.mark.asyncio
async def test_post_webhook_swallows_invalid_url(env, monkeypatch) -> None:
    client = FakeClient(AsyncMock())
    monkeypatch.setattr(env.mod.httpx, "AsyncClient", lambda **_: client)

    await service(env)._post_alert_webhook(AlertConfig(webhook_url="file:///etc/passwd"), {"event": "x"})

    client.post.assert_not_awaited()


# ── Token 阈值 ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_tokens_threshold_skips_when_disabled(env, monkeypatch) -> None:
    post, mail = AsyncMock(), AsyncMock()
    monkeypatch.setattr(MonitorAlertsMixin, "_post_alert_webhook", post)
    monkeypatch.setattr(MonitorAlertsMixin, "_send_alert_email", mail)

    await service(env).notify_tokens_monthly_threshold(used=10, limit=100, percent=10, warn_percent=80, cfg=AlertConfig(enabled=False))

    post.assert_not_awaited()
    mail.assert_not_awaited()


@pytest.mark.asyncio
async def test_tokens_threshold_skips_without_channels(env, monkeypatch) -> None:
    post = AsyncMock()
    monkeypatch.setattr(MonitorAlertsMixin, "_post_alert_webhook", post)

    await service(env).notify_tokens_monthly_threshold(used=90, limit=100, percent=90, warn_percent=80, cfg=AlertConfig(enabled=True))

    post.assert_not_awaited()


@pytest.mark.asyncio
async def test_tokens_threshold_sends_both_channels(env, monkeypatch) -> None:
    post, mail = AsyncMock(), AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(MonitorAlertsMixin, "_post_alert_webhook", post)
    monkeypatch.setattr(MonitorAlertsMixin, "_send_alert_email", mail)

    await service(env).notify_tokens_monthly_threshold(
        used=90,
        limit=100,
        percent=90,
        warn_percent=80,
        cfg=AlertConfig(enabled=True, webhook_url="https://x.test", email_notify_to="a@b.c"),
    )

    payload = post.await_args.args[1]
    assert payload["event"] == "tokens_monthly_threshold"
    assert payload["percent"] == 90
    assert payload["warn_percent"] == 80
    mail.assert_awaited_once()
    assert "90/100" in mail.await_args.kwargs["message"]


@pytest.mark.asyncio
async def test_tokens_threshold_loads_config_when_absent(env, monkeypatch) -> None:
    env.db.scalar = AsyncMock(return_value=None)
    post = AsyncMock()
    monkeypatch.setattr(MonitorAlertsMixin, "_post_alert_webhook", post)

    await service(env).notify_tokens_monthly_threshold(used=1, limit=2, percent=50, warn_percent=80)

    env.db.scalar.assert_awaited_once()
    post.assert_not_awaited()
