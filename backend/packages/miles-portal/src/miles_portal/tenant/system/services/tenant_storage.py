"""租户 L2 对象存储 BYOK 配置。

连通性探测调用同步存储客户端，故经 ``asyncio.to_thread`` 离线，避免阻塞事件循环
（见 ``tests/test_no_blocking_calls_in_async.py``）。
"""

import asyncio

from sqlalchemy.ext.asyncio import AsyncSession

from miles_common.exceptions import BadRequestError
from miles_core.audit import write_tenant_audit_log
from miles_core.field_crypto import decrypt_secret, encrypt_secret, mask_secret
from miles_core.infra.storage.resolve import resolve_object_storage_async
from miles_core.infra.storage.s3 import S3CompatibleObjectStorage
from miles_core.logging import get_logger
from miles_core.models.storage.tenant_object_storage import TenantObjectStorageConfig
from miles_core.service import BaseService
from miles_core.tenant import TenantContext
from miles_portal.tenant.system.schemas.tenant_storage import (
    TenantObjectStorageOut,
    TenantObjectStorageTestResult,
    TenantObjectStorageUpsert,
)

logger = get_logger(__name__)


def _decrypt_or_none(cipher: str | None, tenant_id: object) -> str | None:
    """解密已存密钥；``SECRET_KEY`` 轮换或密文损坏时返回 None 而不是抛错。

    ``get_config`` 是「对象存储设置页」的唯一读路径：这里抛 ``ValueError`` 会让
    租户连页面都打不开，也就没法重新填一次密钥自救。返回 None 时页面只显示
    「未配置密钥」，用户重填即可恢复。
    """
    if not cipher:
        return None
    try:
        return decrypt_secret(cipher)
    except ValueError:
        # 静默可接受（已记日志）：解密失败等价于「密钥需重填」，由日志留痕。
        logger.warning("租户对象存储密钥解密失败 tenant_id=%s", tenant_id, exc_info=True)
        return None


class TenantObjectStorageService(BaseService):
    """租户自有对象存储（BYOK）配置读写与连通性探测。"""

    def __init__(self, db: AsyncSession, ctx: TenantContext) -> None:
        super().__init__(db, ctx)

    async def get_config(self) -> TenantObjectStorageOut:
        """读取租户对象存储配置；未配置或未启用时 source 为 platform。"""
        row = await self.db.get(TenantObjectStorageConfig, self.ctx.tenant_id)
        if not row:
            return TenantObjectStorageOut(
                tenant_id=self.ctx.tenant_id,
                is_enabled=False,
                source="platform",
            )
        if not row.is_enabled:
            return TenantObjectStorageOut(
                tenant_id=row.tenant_id,
                is_enabled=False,
                endpoint=row.endpoint,
                bucket=row.bucket,
                access_key=row.access_key,
                secret_key_masked=mask_secret(_decrypt_or_none(row.secret_key_encrypted, self.ctx.tenant_id)),
                secure=row.secure,
                region=row.region,
                source="platform",
            )
        secret_plain = _decrypt_or_none(row.secret_key_encrypted, self.ctx.tenant_id) or ""
        return TenantObjectStorageOut(
            tenant_id=row.tenant_id,
            is_enabled=row.is_enabled,
            endpoint=row.endpoint,
            bucket=row.bucket,
            access_key=row.access_key,
            secret_key_masked=mask_secret(secret_plain),
            secure=row.secure,
            region=row.region,
            source="tenant",
        )

    def _validate_upsert(self, body: TenantObjectStorageUpsert, existing: TenantObjectStorageConfig | None) -> None:
        if not body.is_enabled:
            return
        if not body.endpoint.strip():
            raise BadRequestError("启用租户对象存储时必须填写 endpoint")
        if not body.bucket.strip():
            raise BadRequestError("启用租户对象存储时必须填写 bucket")
        if not body.access_key.strip():
            raise BadRequestError("启用租户对象存储时必须填写 Access Key")
        has_secret = bool(body.secret_key and body.secret_key.strip())
        has_stored = bool(existing and existing.secret_key_encrypted)
        if not has_secret and not has_stored:
            raise BadRequestError("启用租户对象存储时必须填写 Secret Key")

    async def upsert_config(self, body: TenantObjectStorageUpsert, *, request=None) -> TenantObjectStorageOut:
        """保存租户对象存储配置（密钥加密存储），并写审计日志。"""
        row = await self.db.get(TenantObjectStorageConfig, self.ctx.tenant_id)
        self._validate_upsert(body, row)

        if row is None:
            row = TenantObjectStorageConfig(tenant_id=self.ctx.tenant_id)
            self.db.add(row)

        row.is_enabled = body.is_enabled
        row.endpoint = body.endpoint.strip()
        row.bucket = body.bucket.strip()
        row.access_key = body.access_key.strip()
        row.secure = body.secure
        row.region = (body.region or "").strip() or None

        if body.secret_key and body.secret_key.strip():
            row.secret_key_encrypted = encrypt_secret(body.secret_key.strip())

        await self.db.flush()
        await write_tenant_audit_log(
            self.db,
            self.ctx,
            action="config.tenant_object_storage.update",
            resource_type="tenant",
            resource_id=str(self.ctx.tenant_id),
            request=request,
            detail={"is_enabled": body.is_enabled, "bucket": row.bucket},
        )
        return await self.get_config()

    async def test_connection(self, body: TenantObjectStorageUpsert | None = None) -> TenantObjectStorageTestResult:
        """用表单或已保存配置探测 bucket 是否可访问。"""
        if body is not None:
            secret = body.secret_key.strip() if body.secret_key else ""
            if not secret:
                row = await self.db.get(TenantObjectStorageConfig, self.ctx.tenant_id)
                if row is not None:
                    secret = _decrypt_or_none(row.secret_key_encrypted, self.ctx.tenant_id) or ""
            if not body.endpoint.strip() or not body.bucket.strip() or not body.access_key.strip() or not secret:
                raise BadRequestError("测试连接需填写 endpoint、bucket、access_key 与 secret_key")
            client = S3CompatibleObjectStorage(
                endpoint=body.endpoint.strip(),
                access_key=body.access_key.strip(),
                secret_key=secret,
                secure=body.secure,
                region=(body.region or "").strip() or None,
                default_bucket=body.bucket.strip(),
            )
        else:
            resolved = await resolve_object_storage_async(self.ctx.tenant_id, self.db)
            if resolved.source != "tenant":
                raise BadRequestError("请先启用并保存租户对象存储配置")
            client = resolved.storage

        try:
            ok = await asyncio.to_thread(client.health_check)
        except Exception as exc:
            return TenantObjectStorageTestResult(ok=False, message=str(exc)[:500])
        if ok:
            return TenantObjectStorageTestResult(ok=True, message="连接成功，存储桶可访问")
        return TenantObjectStorageTestResult(ok=False, message="无法访问存储桶，请检查 endpoint 与凭证")
