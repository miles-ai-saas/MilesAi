"""租户 BYOK 对象存储：配置读写、密钥轮换容错与连通性探测。

关键回归：
1. ``get_config`` 是「对象存储设置页」的唯一读路径；``SECRET_KEY`` 轮换后
   ``decrypt_secret`` 抛 ``ValueError``，原实现让整页 500 —— 用户连重填密钥的
   入口都打不开。
2. 探测时用已存密钥也走同一解密路径，同样不能 500。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError
from miles_core.tenant import TenantContext
from miles_portal.tenant.system.schemas.tenant_storage import TenantObjectStorageUpsert
from miles_portal.tenant.system.services.tenant_storage import TenantObjectStorageService

TENANT = uuid4()


def make_ctx() -> TenantContext:
    return TenantContext(
        user_id=uuid4(),
        tenant_id=TENANT,
        username="tester",
        is_superuser=True,
        permissions=frozenset(),
    )


def make_row(**over) -> SimpleNamespace:
    data = {
        "tenant_id": TENANT,
        "is_enabled": True,
        "endpoint": "minio.local:9000",
        "bucket": "kb",
        "access_key": "AK",
        "secret_key_encrypted": "cipher",
        "secure": True,
        "region": "cn-north-1",
    }
    data.update(over)
    return SimpleNamespace(**data)


@pytest.fixture
def env():
    db = AsyncMock()
    db.get = AsyncMock(return_value=None)
    db.add = MagicMock()
    db.flush = AsyncMock()
    return SimpleNamespace(db=db, ctx=make_ctx())


def service(env) -> TenantObjectStorageService:
    return TenantObjectStorageService(env.db, env.ctx)


def upsert(**over) -> TenantObjectStorageUpsert:
    data = {
        "is_enabled": True,
        "endpoint": "minio.local:9000",
        "bucket": "kb",
        "access_key": "AK",
        "secret_key": "SK",
        "secure": True,
        "region": "cn-north-1",
    }
    data.update(over)
    return TenantObjectStorageUpsert(**data)


# ── 读配置 ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_get_config_without_row_is_platform(env) -> None:
    out = await service(env).get_config()

    assert out.source == "platform"
    assert out.is_enabled is False
    assert out.tenant_id == TENANT


@pytest.mark.asyncio
async def test_get_config_disabled_reports_platform(env) -> None:
    env.db.get = AsyncMock(return_value=make_row(is_enabled=False))

    with patch("miles_portal.tenant.system.services.tenant_storage.decrypt_secret", return_value="SK1234"):
        out = await service(env).get_config()

    # 关闭时仍返回已存字段，方便用户改完再打开
    assert out.source == "platform"
    assert out.endpoint == "minio.local:9000"
    assert out.secret_key_masked == "**1234"


@pytest.mark.asyncio
async def test_get_config_enabled_reports_tenant(env) -> None:
    env.db.get = AsyncMock(return_value=make_row())

    with patch("miles_portal.tenant.system.services.tenant_storage.decrypt_secret", return_value="SK1234"):
        out = await service(env).get_config()

    assert out.source == "tenant"
    assert out.is_enabled is True
    assert out.region == "cn-north-1"


@pytest.mark.asyncio
async def test_get_config_survives_rotated_secret_key(env) -> None:
    # 关键回归：SECRET_KEY 轮换后解密失败不能让设置页 500
    env.db.get = AsyncMock(return_value=make_row())

    with patch(
        "miles_portal.tenant.system.services.tenant_storage.decrypt_secret",
        side_effect=ValueError("密钥解密失败"),
    ):
        out = await service(env).get_config()

    assert out.source == "tenant"
    assert out.secret_key_masked is None
    assert out.endpoint == "minio.local:9000"


@pytest.mark.asyncio
async def test_get_config_without_secret(env) -> None:
    env.db.get = AsyncMock(return_value=make_row(secret_key_encrypted=None))

    out = await service(env).get_config()

    assert out.secret_key_masked is None


@pytest.mark.asyncio
async def test_get_config_masks_short_secret(env) -> None:
    env.db.get = AsyncMock(return_value=make_row())

    with patch("miles_portal.tenant.system.services.tenant_storage.decrypt_secret", return_value="ab"):
        out = await service(env).get_config()

    assert out.secret_key_masked == "**"


# ── 写入校验 ────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "message"),
    [
        ("endpoint", "必须填写 endpoint"),
        ("bucket", "必须填写 bucket"),
        ("access_key", "必须填写 Access Key"),
    ],
)
async def test_upsert_requires_fields_when_enabled(env, field, message) -> None:
    with pytest.raises(BadRequestError, match=message):
        await service(env).upsert_config(upsert(**{field: "   "}))


@pytest.mark.asyncio
async def test_upsert_requires_secret_on_first_enable(env) -> None:
    with pytest.raises(BadRequestError, match="必须填写 Secret Key"):
        await service(env).upsert_config(upsert(secret_key=None))


@pytest.mark.asyncio
async def test_upsert_allows_enable_with_stored_secret(env) -> None:
    env.db.get = AsyncMock(return_value=make_row(is_enabled=False))

    with (
        patch("miles_portal.tenant.system.services.tenant_storage.encrypt_secret") as mock_encrypt,
        patch("miles_portal.tenant.system.services.tenant_storage.write_tenant_audit_log", AsyncMock()),
        patch.object(TenantObjectStorageService, "get_config", AsyncMock(return_value=SimpleNamespace())),
    ):
        await service(env).upsert_config(upsert(secret_key=None))

    # 留空表示沿用已存密钥，不能覆盖成空
    mock_encrypt.assert_not_called()


@pytest.mark.asyncio
async def test_upsert_disabled_skips_validation(env) -> None:
    env.db.get = AsyncMock(return_value=make_row())

    with (
        patch("miles_portal.tenant.system.services.tenant_storage.write_tenant_audit_log", AsyncMock()),
        patch.object(TenantObjectStorageService, "get_config", AsyncMock(return_value=SimpleNamespace())),
    ):
        # 关闭时不强制字段，便于先存空表单再填
        await service(env).upsert_config(upsert(is_enabled=False, endpoint="", bucket="", access_key=""))


@pytest.mark.asyncio
async def test_upsert_creates_row_and_encrypts(env) -> None:
    with (
        patch("miles_portal.tenant.system.services.tenant_storage.encrypt_secret", return_value="enc") as mock_encrypt,
        patch("miles_portal.tenant.system.services.tenant_storage.write_tenant_audit_log", AsyncMock()) as mock_audit,
        patch.object(TenantObjectStorageService, "get_config", AsyncMock(return_value=SimpleNamespace())),
    ):
        await service(env).upsert_config(upsert(endpoint="  minio.local:9000  ", region="  "))

    row = env.db.add.call_args.args[0]
    assert row.is_enabled is True
    assert row.endpoint == "minio.local:9000"
    assert row.region is None
    assert row.secret_key_encrypted == "enc"
    mock_encrypt.assert_called_once_with("SK")
    # 审计只记是否启用与桶名，绝不落密钥
    assert mock_audit.await_args.kwargs["detail"] == {"is_enabled": True, "bucket": "kb"}


@pytest.mark.asyncio
async def test_upsert_keeps_secret_when_blank(env) -> None:
    env.db.get = AsyncMock(return_value=make_row(secret_key_encrypted="old-cipher"))

    with (
        patch("miles_portal.tenant.system.services.tenant_storage.encrypt_secret") as mock_encrypt,
        patch("miles_portal.tenant.system.services.tenant_storage.write_tenant_audit_log", AsyncMock()),
        patch.object(TenantObjectStorageService, "get_config", AsyncMock(return_value=SimpleNamespace())),
    ):
        await service(env).upsert_config(upsert(secret_key="   "))

    row = env.db.get.return_value
    assert row.secret_key_encrypted == "old-cipher"
    mock_encrypt.assert_not_called()


# ── 连通性探测 ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_test_connection_requires_all_fields(env) -> None:
    with pytest.raises(BadRequestError, match="测试连接需填写"):
        await service(env).test_connection(upsert(secret_key=None))


@pytest.mark.asyncio
async def test_test_connection_with_blank_whitespace_fields(env) -> None:
    with pytest.raises(BadRequestError, match="测试连接需填写"):
        await service(env).test_connection(upsert(endpoint="   "))


@pytest.mark.asyncio
async def test_test_connection_uses_form_values(env) -> None:
    fake_client = SimpleNamespace(health_check=MagicMock(return_value=True))

    with patch(
        "miles_portal.tenant.system.services.tenant_storage.S3CompatibleObjectStorage",
        MagicMock(return_value=fake_client),
    ) as mock_cls:
        out = await service(env).test_connection(upsert(region="  cn-north-1  "))

    assert out.ok is True
    assert "连接成功" in out.message
    assert mock_cls.call_args.kwargs["region"] == "cn-north-1"
    fake_client.health_check.assert_called_once()


@pytest.mark.asyncio
async def test_test_connection_falls_back_to_stored_secret(env) -> None:
    env.db.get = AsyncMock(return_value=make_row())
    fake_client = SimpleNamespace(health_check=MagicMock(return_value=True))

    with (
        patch("miles_portal.tenant.system.services.tenant_storage.decrypt_secret", return_value="stored-sk"),
        patch(
            "miles_portal.tenant.system.services.tenant_storage.S3CompatibleObjectStorage",
            MagicMock(return_value=fake_client),
        ) as mock_cls,
    ):
        out = await service(env).test_connection(upsert(secret_key=None))

    assert out.ok is True
    assert mock_cls.call_args.kwargs["secret_key"] == "stored-sk"


@pytest.mark.asyncio
async def test_test_connection_stored_secret_undecryptable(env) -> None:
    # 密钥轮换后探测应提示重填，而不是 500
    env.db.get = AsyncMock(return_value=make_row())

    with (
        patch(
            "miles_portal.tenant.system.services.tenant_storage.decrypt_secret",
            side_effect=ValueError("密钥解密失败"),
        ),
        pytest.raises(BadRequestError, match="测试连接需填写"),
    ):
        await service(env).test_connection(upsert(secret_key=None))


@pytest.mark.asyncio
async def test_test_connection_swallows_client_error(env) -> None:
    fake_client = SimpleNamespace(health_check=MagicMock(side_effect=RuntimeError("connect timeout")))

    with patch(
        "miles_portal.tenant.system.services.tenant_storage.S3CompatibleObjectStorage",
        MagicMock(return_value=fake_client),
    ):
        out = await service(env).test_connection(upsert())

    assert out.ok is False
    assert "connect timeout" in out.message


@pytest.mark.asyncio
async def test_test_connection_truncates_long_error(env) -> None:
    fake_client = SimpleNamespace(health_check=MagicMock(side_effect=RuntimeError("x" * 900)))

    with patch(
        "miles_portal.tenant.system.services.tenant_storage.S3CompatibleObjectStorage",
        MagicMock(return_value=fake_client),
    ):
        out = await service(env).test_connection(upsert())

    assert len(out.message) == 500


@pytest.mark.asyncio
async def test_test_connection_bucket_unreachable(env) -> None:
    fake_client = SimpleNamespace(health_check=MagicMock(return_value=False))

    with patch(
        "miles_portal.tenant.system.services.tenant_storage.S3CompatibleObjectStorage",
        MagicMock(return_value=fake_client),
    ):
        out = await service(env).test_connection(upsert())

    assert out.ok is False
    assert "无法访问存储桶" in out.message


@pytest.mark.asyncio
async def test_test_connection_requires_saved_tenant_config(env) -> None:
    with (
        patch(
            "miles_portal.tenant.system.services.tenant_storage.resolve_object_storage_async",
            AsyncMock(return_value=SimpleNamespace(source="platform")),
        ),
        pytest.raises(BadRequestError, match="请先启用并保存"),
    ):
        await service(env).test_connection(None)


@pytest.mark.asyncio
async def test_test_connection_uses_resolved_tenant_storage(env) -> None:
    client = SimpleNamespace(health_check=MagicMock(return_value=True))

    with patch(
        "miles_portal.tenant.system.services.tenant_storage.resolve_object_storage_async",
        AsyncMock(return_value=SimpleNamespace(source="tenant", storage=client)),
    ):
        out = await service(env).test_connection(None)

    assert out.ok is True
    client.health_check.assert_called_once()
