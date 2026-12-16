"""媒体资产登记/列表/编辑/删除服务（``media_assets/services/media_asset.py``）。

修复回归：
1. ``register_media_asset`` 判重用 ``get_one``（默认排除软删行），但唯一约束
   ``uk_media_assets_attachment_id`` 覆盖软删行：删除资产后同一附件再次登记会撞唯一
   索引 → 500。改为连同已删行一起查并复用/恢复旧行。
2. 超管为其他租户附件登记时，资产 ``tenant_id`` 曾写到超管自己的租户（与附件错位）；
   应取附件归属租户。
3. ``source_ref_type`` 列宽 32（附件 ``resource_type`` 列宽 64），超长直接落库变 500。
4. 视频升格入参文件名纯空白时 ``"   " or title`` 选中空白再 strip 得空串，产物文件名
   退化成 ``.md``；图片路径同样没有回退到标题/附件名。
"""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from miles_common.exceptions import BadRequestError, ForbiddenError, NotFoundError
from miles_core.models.kb import DocumentStatus
from miles_core.models.media.attachment import Attachment
from miles_core.models.media.media_asset import MediaAsset
from miles_core.tenant import TenantContext
from miles_portal.tenant.media_assets.schemas.media_asset import (
    MediaAssetUpdate,
    PromoteToKbRequest,
)
from miles_portal.tenant.media_assets.services import media_asset as mod
from miles_portal.tenant.media_assets.services.media_asset import (
    MediaAssetService,
    _kind_from_mime,
    _pick_filename,
    _resolve_source_ref_type,
    register_media_asset,
)

NOW = datetime(2026, 1, 1, tzinfo=UTC)
TENANT = uuid4()


def _ctx(*, is_superuser=False, tenant_id=TENANT):
    return TenantContext(
        user_id=uuid4(),
        tenant_id=tenant_id,
        username="tester",
        is_superuser=is_superuser,
        permissions=frozenset(),
    )


def _attachment(**over):
    data = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "uploaded_by": uuid4(),
        "filename": "cat.png",
        "mime_type": "image/png",
        "file_size": 10,
        "object_bucket": "b",
        "object_key": "k/cat.png",
        "purpose": "chat_generated",
        "resource_type": "agent",
        "resource_id": uuid4(),
        "created_at": NOW,
        "deleted_at": None,
    }
    data.update(over)
    return SimpleNamespace(**data)


def _asset(**over):
    data = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "attachment_id": uuid4(),
        "cover_attachment_id": None,
        "kind": "image",
        "source": "agent_tool",
        "source_ref_type": None,
        "source_ref_id": None,
        "prompt": None,
        "model_config_id": None,
        "title": "cat.png",
        "tags": None,
        "kb_id": None,
        "kb_document_id": None,
        "promoted_at": None,
        "created_by": uuid4(),
        "created_at": NOW,
        "deleted_at": None,
    }
    data.update(over)
    return SimpleNamespace(**data)


class _Result:
    def __init__(self, rows):
        self._rows = list(rows)

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)


class _DB:
    def __init__(self, *, attachments=None, execute_rows=None):
        self.attachments = {a.id: a for a in (attachments or [])}
        self.execute_rows = list(execute_rows or [])
        self.added = []
        self.flushes = 0
        self.refreshes = []
        self.execute_calls = []

    async def get(self, model, entity_id):
        if model is Attachment:
            return self.attachments.get(entity_id)
        return None

    async def execute(self, stmt):
        self.execute_calls.append(stmt)
        return _Result(self.execute_rows.pop(0) if self.execute_rows else [])

    def add(self, row):
        self.added.append(row)

    async def flush(self):
        self.flushes += 1
        for row in self.added:
            if getattr(row, "id", None) is None:
                row.id = uuid4()
            if getattr(row, "created_at", None) is None:
                row.created_at = NOW

    async def refresh(self, row):
        self.refreshes.append(row)
        if getattr(row, "created_at", None) is None:
            row.created_at = NOW


class _AssetRepo:
    """替换 ``MediaAssetRepository``：仅测服务逻辑。"""

    rows: list = []
    created: list = []

    def __init__(self, _db):
        self.db = _db

    async def get_one(self, *_filters, include_deleted=False):
        self.include_deleted = include_deleted
        return _AssetRepo.rows.pop(0) if _AssetRepo.rows else None

    async def create(self, **fields):
        self.created.append(fields)
        row = MediaAsset(**fields)
        return row


@pytest.fixture(autouse=True)
def _reset_repo(monkeypatch):
    _AssetRepo.rows = []
    _AssetRepo.created = []
    monkeypatch.setattr(mod, "MediaAssetRepository", _AssetRepo)


# ------------------------------------------------------------ 纯函数


@pytest.mark.parametrize(
    ("candidates", "expected"),
    [
        ((" a.png ", "b.png"), "a.png"),
        ((None, "   ", " c.png "), "c.png"),
        (("", None), ""),
        ((None, "  "), ""),
    ],
)
def test_pick_filename(candidates, expected):
    assert _pick_filename(*candidates) == expected


def test_kind_from_mime_and_source_ref_type():
    assert _kind_from_mime("video/mp4") == "video"
    assert _kind_from_mime("image/png") == "image"
    assert _resolve_source_ref_type("flow", "agent") == "flow"
    assert _resolve_source_ref_type(None, None) is None
    assert _resolve_source_ref_type(None, "x" * 32) == "x" * 32
    with pytest.raises(BadRequestError, match="32"):
        _resolve_source_ref_type("x" * 33, None)


# ------------------------------------------------------- register_media_asset


@pytest.mark.asyncio
async def test_register_creates_asset_from_attachment():
    att = _attachment()
    db = _DB(attachments=[att])

    row = await register_media_asset(db, _ctx(), attachment_id=att.id, purpose="chat_generated", prompt="  a cat  ")

    assert row.tenant_id == TENANT
    assert row.kind == "image" and row.source == "agent_tool"
    assert row.source_ref_type == "agent"
    assert row.source_ref_id == att.resource_id
    assert row.prompt == "a cat"
    assert row.title == "cat.png"
    assert row.created_by is not None
    assert db.flushes == 1
    assert _AssetRepo.created[0]["tenant_id"] == TENANT


@pytest.mark.asyncio
async def test_register_uses_explicit_kind_and_source_and_video_mime():
    att = _attachment(mime_type="video/mp4", resource_type=None, resource_id=None)
    db = _DB(attachments=[att])
    ref_id = uuid4()
    cover = uuid4()

    row = await register_media_asset(
        db,
        _ctx(),
        attachment_id=att.id,
        purpose="flow_generated",
        prompt="   ",
        kind="custom-kind",
        source="custom-source",
        source_ref_type="flow",
        source_ref_id=ref_id,
        cover_attachment_id=cover,
        model_config_id=uuid4(),
    )

    assert row.kind == "custom-kind" and row.source == "custom-source"
    assert row.source_ref_type == "flow" and row.source_ref_id == ref_id
    assert row.cover_attachment_id == cover
    assert row.prompt is None
    assert row.model_config_id is not None


@pytest.mark.asyncio
async def test_register_defaults_kind_from_video_mime():
    att = _attachment(mime_type="video/mp4")
    db = _DB(attachments=[att])

    row = await register_media_asset(db, _ctx(), attachment_id=att.id, purpose="flow_generated")

    assert row.kind == "video"
    assert row.source == "flow_node"


@pytest.mark.asyncio
async def test_register_missing_or_deleted_attachment_raises():
    db = _DB()

    with pytest.raises(NotFoundError, match="附件不存在"):
        await register_media_asset(db, _ctx(), attachment_id=uuid4(), purpose="chat_generated")

    att = _attachment()
    att.deleted_at = NOW
    with pytest.raises(NotFoundError, match="附件不存在"):
        await register_media_asset(_DB(attachments=[att]), _ctx(), attachment_id=att.id, purpose="chat_generated")


@pytest.mark.asyncio
async def test_register_blocks_cross_tenant_attachment():
    att = _attachment(tenant_id=uuid4())
    db = _DB(attachments=[att])

    with pytest.raises(ForbiddenError, match="无权访问"):
        await register_media_asset(db, _ctx(is_superuser=False), attachment_id=att.id, purpose="chat_generated")


@pytest.mark.asyncio
async def test_register_superuser_keeps_attachment_tenant():
    """超管为其他租户附件登记时，资产不能落到超管自己的租户。"""
    other_tenant = uuid4()
    att = _attachment(tenant_id=other_tenant)
    db = _DB(attachments=[att])

    row = await register_media_asset(db, _ctx(is_superuser=True), attachment_id=att.id, purpose="chat_generated")

    assert row.tenant_id == other_tenant
    assert _AssetRepo.created[0]["tenant_id"] == other_tenant


@pytest.mark.asyncio
async def test_register_deduplicates_live_asset_and_backfills_cover():
    att = _attachment()
    existing = _asset(attachment_id=att.id, tenant_id=TENANT)
    _AssetRepo.rows = [existing]
    db = _DB(attachments=[att])
    cover = uuid4()

    row = await register_media_asset(
        db,
        _ctx(),
        attachment_id=att.id,
        purpose="chat_generated",
        cover_attachment_id=cover,
    )

    assert row is existing
    assert existing.cover_attachment_id == cover
    assert db.flushes == 1
    assert _AssetRepo.created == []


@pytest.mark.asyncio
async def test_register_deduplicates_live_asset_without_changes():
    att = _attachment()
    existing = _asset(attachment_id=att.id, cover_attachment_id=uuid4())
    _AssetRepo.rows = [existing]
    db = _DB(attachments=[att])

    row = await register_media_asset(
        db,
        _ctx(),
        attachment_id=att.id,
        purpose="chat_generated",
        cover_attachment_id=uuid4(),
    )

    assert row is existing
    assert db.flushes == 0


@pytest.mark.asyncio
async def test_register_revives_soft_deleted_asset_instead_of_colliding():
    """唯一约束覆盖软删行：删除后同一附件再登记必须复用旧行，而非新建撞索引。"""
    att = _attachment(mime_type="video/mp4")
    old = _asset(
        attachment_id=att.id,
        deleted_at=NOW,
        kind="image",
        source="agent_tool",
        source_ref_type="stale",
        prompt="旧提示",
        kb_id=uuid4(),
        kb_document_id=uuid4(),
        promoted_at=NOW,
    )
    _AssetRepo.rows = [old]
    db = _DB(attachments=[att])

    row = await register_media_asset(
        db,
        _ctx(),
        attachment_id=att.id,
        purpose="flow_generated",
        prompt=" 新提示 ",
    )

    assert row is old
    assert old.deleted_at is None
    assert old.kind == "video"
    assert old.source == "flow_node"
    assert old.source_ref_type == "agent"
    assert old.prompt == "新提示"
    assert old.kb_id is None and old.kb_document_id is None and old.promoted_at is None
    assert db.flushes == 1
    assert _AssetRepo.created == [], "不得新建行 ── 会撞 uk_media_assets_attachment_id"


@pytest.mark.asyncio
async def test_register_rejects_oversized_source_ref_type_before_db():
    att = _attachment(resource_type="r" * 40)
    db = _DB(attachments=[att])

    with pytest.raises(BadRequestError, match="32"):
        await register_media_asset(db, _ctx(), attachment_id=att.id, purpose="chat_generated")

    assert _AssetRepo.created == []


# ------------------------------------------------------------- MediaAssetService


class _StubAssetRepo:
    def __init__(self, db):
        self.db = db
        self.page = SimpleNamespace(items=[], total=0, page=1, size=20)
        self.row = None
        self.list_kwargs = None

    async def list_page(self, **kwargs):
        self.list_kwargs = kwargs
        return self.page

    async def get_by_id(self, _id):
        return self.row


def _service(monkeypatch, *, rows=None, attachments=None):
    db = _DB(attachments=attachments, execute_rows=rows)
    svc = MediaAssetService(db, _ctx())
    svc.repo = _StubAssetRepo(db)
    svc.att_repo = mod.BaseRepository(db, Attachment)
    return svc, db


@pytest.mark.asyncio
async def test_list_assets_applies_filters_and_batches_attachments(monkeypatch):
    att = _attachment()
    cover = _attachment(filename="cover.png")
    row = _asset(attachment_id=att.id, cover_attachment_id=cover.id)
    deleted_att = _attachment()
    deleted_att.deleted_at = NOW
    svc, db = _service(monkeypatch, rows=[[att, cover, deleted_att]])
    svc.repo.page = SimpleNamespace(items=[row], total=5, page=2, size=10)

    out = await svc.list_assets(
        SimpleNamespace(page=2, size=10),
        kind="image",
        source="agent_tool",
        has_kb_document=False,
    )

    assert out.total == 5 and out.page == 2 and out.size == 10
    assert out.items[0].attachment.filename == "cat.png"
    assert out.items[0].cover_attachment.filename == "cover.png"
    sql = str(db.execute_calls[0])
    assert "sys_attachments" in sql
    assert len(db.execute_calls) == 1, "附件必须批量一次查完"
    # 租户 + 未删 + kind + source + kb_document_id
    assert len(svc.repo.list_kwargs["filters"]) == 5
    assert svc.repo.list_kwargs["page"] == 2 and svc.repo.list_kwargs["size"] == 10


@pytest.mark.asyncio
async def test_list_assets_has_kb_document_true_filter(monkeypatch):
    svc, _db = _service(monkeypatch)
    svc.repo.page = SimpleNamespace(items=[], total=0, page=1, size=20)

    await svc.list_assets(SimpleNamespace(page=1, size=20), has_kb_document=True)

    filters = svc.repo.list_kwargs["filters"]
    compiled = [str(f) for f in filters]
    assert len(filters) == 3
    assert any("IS NOT NULL" in c for c in compiled)


@pytest.mark.asyncio
async def test_list_assets_empty_page_skips_attachment_query(monkeypatch):
    svc, db = _service(monkeypatch)

    out = await svc.list_assets(SimpleNamespace(page=1, size=20))

    assert out.items == [] and db.execute_calls == []


@pytest.mark.asyncio
async def test_get_returns_asset_with_attachment(monkeypatch):
    att = _attachment()
    row = _asset(attachment_id=att.id, cover_attachment_id=None)
    svc, _db = _service(monkeypatch, rows=[[att]])
    svc.repo.row = row

    out = await svc.get(row.id)

    assert out.id == row.id
    assert out.attachment is not None and out.attachment.filename == "cat.png"
    assert out.cover_attachment is None


@pytest.mark.asyncio
async def test_get_missing_or_deleted_or_foreign_raises(monkeypatch):
    svc, _db = _service(monkeypatch)
    svc.repo.row = None
    with pytest.raises(NotFoundError, match="媒体资产不存在"):
        await svc.get(uuid4())

    deleted = _asset(deleted_at=NOW)
    svc.repo.row = deleted
    with pytest.raises(NotFoundError, match="媒体资产不存在"):
        await svc.get(deleted.id)

    foreign = _asset(tenant_id=uuid4())
    svc.repo.row = foreign
    with pytest.raises(ForbiddenError, match="无权访问"):
        await svc.get(foreign.id)


@pytest.mark.asyncio
async def test_update_sets_title_and_tags(monkeypatch):
    row = _asset(title="旧")
    svc, db = _service(monkeypatch, rows=[[_attachment()]])
    svc.repo.row = row

    out = await svc.update(row.id, MediaAssetUpdate(title="  新标题  ", tags=["a", "b"]))

    assert row.title == "新标题" and row.tags == ["a", "b"]
    assert out.title == "新标题"
    assert db.flushes == 1 and db.refreshes == [row]


@pytest.mark.asyncio
async def test_update_blank_title_becomes_none_and_omitted_fields_untouched(monkeypatch):
    row = _asset(title="旧", tags=["keep"])
    svc, _db = _service(monkeypatch, rows=[[]])
    svc.repo.row = row

    out = await svc.update(row.id, MediaAssetUpdate(title="   "))

    assert row.title is None
    assert row.tags == ["keep"]
    assert out.title is None


@pytest.mark.asyncio
async def test_update_with_no_title_keeps_existing(monkeypatch):
    row = _asset(title="保留")
    svc, _db = _service(monkeypatch, rows=[[_attachment()]])
    svc.repo.row = row

    await svc.update(row.id, MediaAssetUpdate(tags=["x"]))

    assert row.title == "保留" and row.tags == ["x"]


@pytest.mark.asyncio
async def test_delete_soft_deletes_asset(monkeypatch):
    row = _asset()
    svc, db = _service(monkeypatch)
    svc.repo.row = row

    await svc.delete(row.id)

    assert row.deleted_at is not None
    assert db.flushes == 1


# ------------------------------------------- promote 文件名回退（本轮修复）


def _promote_service(monkeypatch, *, row, att, kb=None, doc=None, storage=None):
    db = _DB()
    svc = MediaAssetService(db, _ctx())
    svc.repo = SimpleNamespace(
        get_by_id=AsyncMock(return_value=row),
    )
    svc.att_repo = SimpleNamespace(get_by_id=AsyncMock(return_value=att))
    svc._to_out = AsyncMock(return_value="OUT")  # type: ignore[method-assign]

    kb = kb or SimpleNamespace(id=uuid4(), tenant_id=TENANT, deleted_at=None)
    doc = doc or SimpleNamespace(id=uuid4(), object_key="pending", celery_task_id=None)
    doc_repo = SimpleNamespace(created=[], create=AsyncMock(return_value=doc))

    class _KbRepo:
        def __init__(self, _db):
            pass

        async def get_by_id(self, _id):
            return kb

    class _DocRepo:
        def __init__(self, _db):
            pass

        async def create(self, **fields):
            doc_repo.created.append(fields)
            return doc

    storage = storage or _FakeStorage()
    monkeypatch.setattr(mod, "resolve_object_storage_async", AsyncMock(return_value=storage))
    monkeypatch.setattr(mod, "assert_can_upload_bytes", AsyncMock())
    monkeypatch.setattr(mod, "apply_storage_delta", AsyncMock())
    monkeypatch.setattr(mod, "KnowledgeBaseRepository", _KbRepo)
    monkeypatch.setattr(mod, "DocumentRepository", _DocRepo)
    return svc, doc_repo, kb


class _FakeStorage:
    def __init__(self, payload=b"img"):
        self.payload = payload
        self.uploaded = []
        self.default_bucket = "kb"
        self.storage = self

    def download_bytes(self, key, bucket):
        return self.payload

    def upload_bytes(self, content, key, mime):
        self.uploaded.append((content, key, mime))


@pytest.mark.asyncio
async def test_promote_image_whitespace_filename_falls_back_to_title(monkeypatch):
    att = _attachment()
    row = _asset(attachment_id=att.id, title="我的图")
    svc, doc_repo, kb = _promote_service(monkeypatch, row=row, att=att)

    await svc.promote_to_kb(row.id, PromoteToKbRequest(kb_id=kb.id, filename="   ", run_parse=False))

    assert doc_repo.created[0]["filename"] == "我的图"
    assert row.kb_document_id is not None and row.kb_id == kb.id


@pytest.mark.asyncio
async def test_promote_video_whitespace_filename_falls_back_to_title(monkeypatch):
    att = _attachment(mime_type="video/mp4", filename="clip.mp4")
    row = _asset(attachment_id=att.id, kind="video", title="视频标题")
    svc, doc_repo, kb = _promote_service(monkeypatch, row=row, att=att)

    await svc.promote_to_kb(row.id, PromoteToKbRequest(kb_id=kb.id, filename="   ", run_parse=False))

    assert doc_repo.created[0]["filename"] == "视频标题.md"


@pytest.mark.asyncio
async def test_promote_video_whitespace_chain_falls_back_to_generated(monkeypatch):
    att = _attachment(mime_type="video/mp4", filename="   ")
    row = _asset(attachment_id=att.id, kind="video", title="  ")
    svc, doc_repo, kb = _promote_service(monkeypatch, row=row, att=att)

    await svc.promote_to_kb(row.id, PromoteToKbRequest(kb_id=kb.id, filename="\t ", run_parse=False))

    assert doc_repo.created[0]["filename"] == "generated-video.md"


def test_video_promote_filename_whitespace_base_never_degrades_to_dot_md():
    svc = MediaAssetService.__new__(MediaAssetService)
    row = _asset(kind="video", prompt=None, title="标题")
    att = _attachment(filename="clip.mp4", mime_type="video/mp4")

    _content, filename, _mime = svc._build_video_promote_document(row, att, PromoteToKbRequest(kb_id=uuid4(), filename="   "))

    assert filename == "标题.md"


def test_video_promote_dot_only_base_falls_back():
    svc = MediaAssetService.__new__(MediaAssetService)
    row = _asset(kind="video", prompt=None, title=None)
    att = _attachment(filename="", mime_type="video/mp4")

    _content, filename, _mime = svc._build_video_promote_document(row, att, PromoteToKbRequest(kb_id=uuid4(), filename="."))

    assert filename == "generated-video.md"


def test_asset_to_out_with_missing_attachments():
    svc = MediaAssetService.__new__(MediaAssetService)
    row = _asset(attachment_id=uuid4(), cover_attachment_id=uuid4())

    out = svc._to_out_with(row, {})

    assert out.attachment is None and out.cover_attachment is None


def test_attachment_ids_collects_cover():
    rows = [_asset(attachment_id=uuid4(), cover_attachment_id=uuid4()), _asset()]
    ids = MediaAssetService._attachment_ids(rows)

    assert ids == {rows[0].attachment_id, rows[0].cover_attachment_id, rows[1].attachment_id}


def test_document_status_constant_available():
    assert DocumentStatus.PENDING.value == "pending"


# ------------------------------------------- promote 参数与异常分支


@pytest.mark.asyncio
async def test_promote_rejects_already_promoted_asset(monkeypatch):
    row = _asset(kb_document_id=uuid4())
    svc, _doc_repo, kb = _promote_service(monkeypatch, row=row, att=_attachment())

    with pytest.raises(BadRequestError, match="已升格入库"):
        await svc.promote_to_kb(row.id, PromoteToKbRequest(kb_id=kb.id))


@pytest.mark.asyncio
async def test_promote_image_rejects_all_blank_filenames(monkeypatch):
    att = _attachment(filename="   ")
    row = _asset(attachment_id=att.id, title="  ")
    svc, doc_repo, kb = _promote_service(monkeypatch, row=row, att=att)

    with pytest.raises(BadRequestError, match="文件名不能为空"):
        await svc.promote_to_kb(row.id, PromoteToKbRequest(kb_id=kb.id, filename="  "))

    assert doc_repo.created == []


@pytest.mark.asyncio
async def test_promote_image_rejects_unsupported_mime(monkeypatch):
    att = _attachment(filename="a.bin", mime_type="application/octet-stream")
    row = _asset(attachment_id=att.id, title="bin")
    svc, doc_repo, kb = _promote_service(monkeypatch, row=row, att=att)
    monkeypatch.setattr(mod, "is_kb_upload_allowed", lambda _n, _m: False)

    with pytest.raises(BadRequestError, match="文件类型不支持入库"):
        await svc.promote_to_kb(row.id, PromoteToKbRequest(kb_id=kb.id, filename="a.bin"))

    assert doc_repo.created == []


@pytest.mark.asyncio
async def test_promote_missing_kb_raises_not_found(monkeypatch):
    att = _attachment(mime_type="video/mp4")
    row = _asset(attachment_id=att.id, kind="video")
    svc, _doc_repo, _kb = _promote_service(monkeypatch, row=row, att=att)
    svc_kb_missing = SimpleNamespace(id=uuid4(), tenant_id=TENANT, deleted_at=NOW)
    # 通过替换知识库仓储实现「已软删知识库」
    monkeypatch.setattr(
        mod,
        "KnowledgeBaseRepository",
        lambda _db: SimpleNamespace(get_by_id=AsyncMock(return_value=svc_kb_missing)),
    )

    with pytest.raises(NotFoundError, match="知识库不存在"):
        await svc.promote_to_kb(row.id, PromoteToKbRequest(kb_id=uuid4()))


@pytest.mark.asyncio
async def test_promote_run_parse_dispatches_ingest(monkeypatch):
    att = _attachment(mime_type="video/mp4")
    row = _asset(attachment_id=att.id, kind="video")
    svc, _doc_repo, kb = _promote_service(monkeypatch, row=row, att=att)
    task = SimpleNamespace(id="celery-9")
    dispatch = AsyncMock(return_value=task)
    record = AsyncMock()
    monkeypatch.setattr("miles_core.jobs.celery_app.dispatch_task", dispatch)
    monkeypatch.setattr("miles_core.jobs.task_record.create_task_record", record)

    await svc.promote_to_kb(row.id, PromoteToKbRequest(kb_id=kb.id, run_parse=True))

    dispatch.assert_awaited_once()
    assert record.await_args.kwargs["resource_type"] == "document"
    assert record.await_args.kwargs["resource_id"] == row.kb_document_id


@pytest.mark.asyncio
async def test_promote_missing_deleted_or_pending_attachment_rejected(monkeypatch):
    att = _attachment()
    row = _asset(attachment_id=att.id)
    svc, _doc_repo, kb = _promote_service(monkeypatch, row=row, att=None)

    with pytest.raises(NotFoundError, match="附件不存在"):
        await svc.promote_to_kb(row.id, PromoteToKbRequest(kb_id=kb.id))

    deleted = _attachment(deleted_at=NOW)
    svc.att_repo = SimpleNamespace(get_by_id=AsyncMock(return_value=deleted))
    with pytest.raises(NotFoundError, match="附件不存在"):
        await svc.promote_to_kb(row.id, PromoteToKbRequest(kb_id=kb.id))

    pending = _attachment(object_key="pending")
    svc.att_repo = SimpleNamespace(get_by_id=AsyncMock(return_value=pending))
    with pytest.raises(BadRequestError, match="附件文件未就绪"):
        await svc.promote_to_kb(row.id, PromoteToKbRequest(kb_id=kb.id))
