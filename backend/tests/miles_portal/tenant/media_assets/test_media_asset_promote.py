"""媒体资产升格入库：校验、图片/视频两条入库路径、配额与解析派发。

这条链路横跨 media_assets → 对象存储 → kb，出错的表现是「素材升格成功但知识库里
没有内容」或「升格了但没触发解析」，都不会报错，故逐条锁定。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest

from miles_common.exceptions import BadRequestError, ForbiddenError, NotFoundError
from miles_core.models.media.attachment import Attachment
from miles_core.models.media.media_asset import MediaAsset
from miles_core.tenant import TenantContext
from miles_portal.tenant.media_assets.schemas.media_asset import PromoteToKbRequest
from miles_portal.tenant.media_assets.services import media_asset as mod
from miles_portal.tenant.media_assets.services.media_asset import MediaAssetService

TENANT = uuid4()


class FakeStorage:
    """``resolve_object_storage_async`` 的返回值：同步 storage + 默认桶。"""

    def __init__(self, payload: bytes = b"image-bytes") -> None:
        self.payload = payload
        self.downloaded: list[tuple[str, str]] = []
        self.uploaded: list[tuple[bytes, str, str]] = []
        self.default_bucket = "kb-bucket"
        self.storage = self

    def download_bytes(self, key: str, bucket: str) -> bytes:
        self.downloaded.append((key, bucket))
        return self.payload

    def upload_bytes(self, content: bytes, key: str, mime: str) -> None:
        self.uploaded.append((content, key, mime))


def make_ctx(tenant_id: UUID = TENANT) -> TenantContext:
    return TenantContext(
        user_id=uuid4(),
        tenant_id=tenant_id,
        username="tester",
        is_superuser=False,
        permissions=frozenset(),
    )


def make_asset(**kw) -> MediaAsset:
    defaults = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "attachment_id": uuid4(),
        "kind": "image",
        "source": "agent_tool",
        "prompt": "一只猫",
        "created_by": uuid4(),
        "kb_document_id": None,
        "kb_id": None,
        "promoted_at": None,
    }
    return MediaAsset(**{**defaults, **kw})


def make_attachment(**kw) -> Attachment:
    defaults = {
        "id": uuid4(),
        "tenant_id": TENANT,
        "uploaded_by": uuid4(),
        "filename": "cat.png",
        "mime_type": "image/png",
        "file_size": 10,
        "object_bucket": "chat-bucket",
        "object_key": "chat/cat.png",
        "purpose": "chat_generated",
    }
    return Attachment(**{**defaults, **kw})


class FakeKbRepo:
    def __init__(self, kb: object) -> None:
        self._kb = kb
        self.requested: list[UUID] = []

    async def get_by_id(self, kb_id: UUID) -> object:
        self.requested.append(kb_id)
        return self._kb


class FakeDocRepo:
    def __init__(self, doc: object) -> None:
        self._doc = doc
        self.created: list[dict] = []

    async def create(self, **fields: object) -> object:
        self.created.append(fields)
        return self._doc


BASE_PATCHES = ("resolve_object_storage_async", "assert_can_upload_bytes", "apply_storage_delta")


@pytest.fixture
def harness():
    """组装 service + 各类替身，返回可改写的上下文。"""
    db = AsyncMock()
    db.add = MagicMock()
    svc = MediaAssetService(db, make_ctx())
    svc._to_out = AsyncMock(return_value="OUT")  # type: ignore[method-assign]

    storage = FakeStorage()
    doc = SimpleNamespace(id=uuid4(), object_key="pending", celery_task_id=None)
    kb = SimpleNamespace(id=uuid4(), tenant_id=TENANT)
    kb_repo = FakeKbRepo(kb)
    doc_repo = FakeDocRepo(doc)

    state = SimpleNamespace(
        db=db,
        svc=svc,
        storage=storage,
        doc=doc,
        kb=kb,
        kb_repo=kb_repo,
        doc_repo=doc_repo,
        can_upload=AsyncMock(),
        storage_delta=AsyncMock(),
    )

    with (
        patch.object(mod, "resolve_object_storage_async", AsyncMock(side_effect=lambda *a, **k: storage)),
        patch.object(mod, "assert_can_upload_bytes", state.can_upload),
        patch.object(mod, "apply_storage_delta", state.storage_delta),
        patch.object(mod, "KnowledgeBaseRepository", lambda _db: kb_repo),
        patch.object(mod, "DocumentRepository", lambda _db: doc_repo),
    ):
        yield state


def _wire(state, *, asset=None, attachment=None) -> None:
    state.svc.repo.get_by_id = AsyncMock(return_value=asset)
    state.svc.att_repo.get_by_id = AsyncMock(return_value=attachment)


@pytest.mark.asyncio
async def test_already_promoted_asset_is_rejected(harness) -> None:
    _wire(harness, asset=make_asset(kb_document_id=uuid4()))

    with pytest.raises(BadRequestError, match="已升格入库"):
        await harness.svc.promote_to_kb(uuid4(), PromoteToKbRequest(kb_id=uuid4()))

    harness.svc.att_repo.get_by_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_missing_asset_raises_not_found(harness) -> None:
    _wire(harness, asset=None)

    with pytest.raises(NotFoundError):
        await harness.svc.promote_to_kb(uuid4(), PromoteToKbRequest(kb_id=uuid4()))


@pytest.mark.asyncio
async def test_foreign_tenant_asset_is_forbidden(harness) -> None:
    _wire(harness, asset=make_asset(tenant_id=uuid4()))

    with pytest.raises(ForbiddenError):
        await harness.svc.promote_to_kb(uuid4(), PromoteToKbRequest(kb_id=uuid4()))


@pytest.mark.asyncio
async def test_pending_attachment_is_rejected(harness) -> None:
    asset = make_asset()
    _wire(harness, asset=asset, attachment=make_attachment(id=asset.attachment_id, object_key="pending"))

    with pytest.raises(BadRequestError, match="未就绪"):
        await harness.svc.promote_to_kb(asset.id, PromoteToKbRequest(kb_id=uuid4()))


@pytest.mark.asyncio
async def test_image_path_downloads_and_uploads_bytes(harness) -> None:
    asset = make_asset(title="猫咪")
    att = make_attachment(id=asset.attachment_id)
    _wire(harness, asset=asset, attachment=att)

    result = await harness.svc.promote_to_kb(asset.id, PromoteToKbRequest(kb_id=harness.kb.id))

    assert result == "OUT"
    assert harness.storage.downloaded == [(att.object_key, att.object_bucket)]
    ((content, key, mime),) = harness.storage.uploaded
    assert content == b"image-bytes"
    assert mime == "image/png"
    assert key.startswith(f"{TENANT}/{harness.kb.id}/")
    assert key.endswith("猫咪")

    created = harness.doc_repo.created[0]
    assert created["tenant_id"] == harness.kb.tenant_id
    assert created["filename"] == "猫咪"
    assert created["file_size"] == len(b"image-bytes")
    assert created["object_key"] == "pending"
    assert harness.doc.object_key == key

    assert asset.kb_id == harness.kb.id
    assert asset.kb_document_id == harness.doc.id
    assert asset.promoted_at is not None
    harness.storage_delta.assert_awaited_once_with(harness.db, harness.kb.tenant_id, len(b"image-bytes"))


@pytest.mark.asyncio
async def test_image_filename_falls_back_to_attachment_filename(harness) -> None:
    asset = make_asset(title=None)
    att = make_attachment(id=asset.attachment_id, filename="origin.png")
    _wire(harness, asset=asset, attachment=att)

    await harness.svc.promote_to_kb(asset.id, PromoteToKbRequest(kb_id=harness.kb.id))

    assert harness.doc_repo.created[0]["filename"] == "origin.png"


@pytest.mark.asyncio
async def test_empty_filename_is_rejected(harness) -> None:
    asset = make_asset(title="   ")
    att = make_attachment(id=asset.attachment_id, filename="")
    _wire(harness, asset=asset, attachment=att)

    with pytest.raises(BadRequestError, match="文件名不能为空"):
        await harness.svc.promote_to_kb(asset.id, PromoteToKbRequest(kb_id=harness.kb.id, filename="  "))

    assert harness.doc_repo.created == []


@pytest.mark.asyncio
async def test_unsupported_mime_is_rejected(harness) -> None:
    asset = make_asset(title="bin")
    att = make_attachment(id=asset.attachment_id, filename="a.bin", mime_type="application/octet-stream")
    _wire(harness, asset=asset, attachment=att)

    with (
        patch.object(mod, "is_kb_upload_allowed", lambda _name, _mime: False),
        pytest.raises(BadRequestError, match="文件类型不支持入库"),
    ):
        await harness.svc.promote_to_kb(asset.id, PromoteToKbRequest(kb_id=harness.kb.id))

    assert harness.doc_repo.created == []


@pytest.mark.asyncio
async def test_video_path_uploads_markdown_instead_of_downloading(harness) -> None:
    asset = make_asset(kind="video", prompt="海浪慢镜头", title="clip")
    att = make_attachment(id=asset.attachment_id, filename="clip.mp4", mime_type="video/mp4")
    _wire(harness, asset=asset, attachment=att)

    await harness.svc.promote_to_kb(asset.id, PromoteToKbRequest(kb_id=harness.kb.id))

    assert harness.storage.downloaded == []
    ((content, _key, mime),) = harness.storage.uploaded
    assert mime == "text/markdown"
    assert "海浪慢镜头".encode() in content
    assert harness.doc_repo.created[0]["filename"] == "clip.md"
    assert harness.doc_repo.created[0]["mime_type"] == "text/markdown"


@pytest.mark.asyncio
async def test_video_kind_overrides_image_mime(harness) -> None:
    """kind=video 时即使附件 MIME 是图片也走 Markdown 分支。"""
    asset = make_asset(kind="video")
    att = make_attachment(id=asset.attachment_id, mime_type="image/png")
    _wire(harness, asset=asset, attachment=att)

    await harness.svc.promote_to_kb(asset.id, PromoteToKbRequest(kb_id=harness.kb.id))

    assert harness.storage.downloaded == []
    assert harness.storage.uploaded[0][2] == "text/markdown"


@pytest.mark.asyncio
async def test_missing_kb_raises_not_found(harness) -> None:
    asset = make_asset()
    _wire(harness, asset=asset, attachment=make_attachment(id=asset.attachment_id))
    harness.kb_repo._kb = None

    with pytest.raises(NotFoundError, match="知识库不存在"):
        await harness.svc.promote_to_kb(asset.id, PromoteToKbRequest(kb_id=uuid4()))


@pytest.mark.asyncio
async def test_soft_deleted_kb_is_treated_as_missing(harness) -> None:
    asset = make_asset()
    _wire(harness, asset=asset, attachment=make_attachment(id=asset.attachment_id))
    harness.kb_repo._kb = SimpleNamespace(id=uuid4(), tenant_id=TENANT, deleted_at=object())

    with pytest.raises(NotFoundError, match="知识库不存在"):
        await harness.svc.promote_to_kb(asset.id, PromoteToKbRequest(kb_id=uuid4()))


@pytest.mark.asyncio
async def test_foreign_tenant_kb_is_forbidden(harness) -> None:
    asset = make_asset()
    _wire(harness, asset=asset, attachment=make_attachment(id=asset.attachment_id))
    harness.kb_repo._kb = SimpleNamespace(id=uuid4(), tenant_id=uuid4())

    with pytest.raises(ForbiddenError):
        await harness.svc.promote_to_kb(asset.id, PromoteToKbRequest(kb_id=uuid4()))


@pytest.mark.asyncio
async def test_quota_rejection_happens_before_document_is_created(harness) -> None:
    asset = make_asset()
    _wire(harness, asset=asset, attachment=make_attachment(id=asset.attachment_id))
    harness.can_upload.side_effect = ForbiddenError("存储配额已满")

    with pytest.raises(ForbiddenError, match="存储配额已满"):
        await harness.svc.promote_to_kb(asset.id, PromoteToKbRequest(kb_id=harness.kb.id))

    assert harness.doc_repo.created == []
    assert harness.storage.uploaded == []


@pytest.mark.asyncio
async def test_run_parse_dispatches_ingest_and_records_task(harness) -> None:
    asset = make_asset()
    _wire(harness, asset=asset, attachment=make_attachment(id=asset.attachment_id))
    task = SimpleNamespace(id="celery-1")
    dispatch = AsyncMock(return_value=task)
    record = AsyncMock()

    with (
        patch("miles_core.jobs.celery_app.dispatch_task", dispatch),
        patch("miles_core.jobs.task_record.create_task_record", record),
    ):
        await harness.svc.promote_to_kb(asset.id, PromoteToKbRequest(kb_id=harness.kb.id, run_parse=True))

    dispatch.assert_awaited_once()
    assert dispatch.await_args.kwargs["args"] == [str(harness.doc.id)]
    assert harness.doc.celery_task_id == "celery-1"
    record.assert_awaited_once()
    assert record.await_args.kwargs["resource_type"] == "document"
    assert record.await_args.kwargs["resource_id"] == harness.doc.id


@pytest.mark.asyncio
async def test_run_parse_false_does_not_dispatch(harness) -> None:
    asset = make_asset()
    _wire(harness, asset=asset, attachment=make_attachment(id=asset.attachment_id))
    dispatch = AsyncMock()

    with patch("miles_core.jobs.celery_app.dispatch_task", dispatch):
        await harness.svc.promote_to_kb(asset.id, PromoteToKbRequest(kb_id=harness.kb.id, run_parse=False))

    dispatch.assert_not_awaited()
    assert harness.doc.celery_task_id is None


@pytest.mark.asyncio
async def test_explicit_filename_wins_over_title(harness) -> None:
    asset = make_asset(title="标题名")
    _wire(harness, asset=asset, attachment=make_attachment(id=asset.attachment_id))

    await harness.svc.promote_to_kb(asset.id, PromoteToKbRequest(kb_id=harness.kb.id, filename="显式名"))

    assert harness.doc_repo.created[0]["filename"] == "显式名"


@pytest.mark.parametrize(
    ("base", "title", "att_name", "expected"),
    [
        ("a.mp4", None, "x.mp4", "a.md"),
        ("a", None, "x.mp4", "a.md"),
        ("a.md", None, "x.mp4", "a.md"),
        (None, "我的视频", "x.mp4", "我的视频.md"),
        (None, None, "raw.mp4", "raw.md"),
        (None, None, "", "generated-video.md"),
    ],
)
def test_video_promote_filename_normalisation(base, title, att_name, expected) -> None:
    svc = MediaAssetService.__new__(MediaAssetService)
    asset = make_asset(kind="video", prompt=None)
    asset.title = title
    att = make_attachment(filename=att_name, mime_type="video/mp4")

    _content, filename, mime = svc._build_video_promote_document(asset, att, PromoteToKbRequest(kb_id=uuid4(), filename=base))

    assert filename == expected
    assert mime == "text/markdown"
