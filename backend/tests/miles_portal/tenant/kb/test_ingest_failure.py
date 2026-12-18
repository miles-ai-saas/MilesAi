"""文档入库失败状态须 commit，避免 rollback 后仍显示处理中。"""

from contextlib import contextmanager
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from miles_core.models.kb import Document, DocumentStatus
from miles_portal.tenant.kb.services.ingest_failure import (
    ensure_document_failure_if_still_processing,
    persist_document_ingest_failure,
)


def _doc(status: DocumentStatus, **over) -> Document:
    data = dict(
        id=uuid4(),
        tenant_id=uuid4(),
        kb_id=uuid4(),
        filename="a.pdf",
        mime_type="application/pdf",
        file_size=1,
        object_bucket="b",
        object_key="k",
        status=status,
    )
    data.update(over)
    return Document(**data)


def test_persist_document_ingest_failure_commits_embed_failed():
    doc = _doc(DocumentStatus.EMBEDDING)
    db = MagicMock()
    persist_document_ingest_failure(
        db,
        doc,
        phase=DocumentStatus.EMBEDDING,
        exc=RuntimeError("向量化失败: batch size"),
    )
    assert doc.status == DocumentStatus.EMBED_FAILED
    assert "向量化失败" in (doc.fail_reason or "")
    db.flush.assert_called_once()
    db.commit.assert_called_once()


def test_persist_document_ingest_failure_parse_phase():
    doc = _doc(DocumentStatus.PARSING)
    db = MagicMock()
    persist_document_ingest_failure(db, doc, phase=DocumentStatus.PARSING, exc=ValueError("未能提取有效文本"))
    assert doc.status == DocumentStatus.PARSE_FAILED
    db.commit.assert_called_once()


def _run_ensure(doc, document_id: str | None = None, *, reason: str = "重试耗尽"):
    """用同步 contextmanager 替身驱动 ``ensure_document_failure_if_still_processing``。"""
    db = MagicMock()
    db.get.return_value = doc
    entered = {"count": 0}

    @contextmanager
    def fake_db():
        entered["count"] += 1
        yield db

    with patch("miles_portal.tenant.kb.services.ingest_failure.get_sync_db", fake_db):
        ensure_document_failure_if_still_processing(document_id or str(doc.id if doc else uuid4()), reason=reason)
    return db, entered


@pytest.mark.parametrize("status", [DocumentStatus.PENDING, DocumentStatus.PARSING, DocumentStatus.EMBEDDING])
def test_ensure_marks_still_processing_doc_as_embed_failed(status):
    doc = _doc(status)

    db, entered = _run_ensure(doc, reason="r" * 3000)

    assert entered["count"] == 1
    assert doc.status == DocumentStatus.EMBED_FAILED
    assert doc.fail_reason == "r" * 2000
    db.flush.assert_called_once()
    db.commit.assert_called_once()


def test_ensure_returns_when_doc_missing_or_deleted():
    db, _ = _run_ensure(None)
    db.commit.assert_not_called()

    deleted = _doc(DocumentStatus.PARSING, deleted_at="2026-01-01")
    db, _ = _run_ensure(deleted)
    assert deleted.status == DocumentStatus.PARSING
    db.commit.assert_not_called()


def test_ensure_skips_terminal_doc():
    ready = _doc(DocumentStatus.READY)

    db, _ = _run_ensure(ready)

    assert ready.status == DocumentStatus.READY
    db.commit.assert_not_called()


def test_ensure_tolerates_malformed_document_id():
    # Celery 参数被写坏时不得在兜底回调里再抛异常
    with patch("miles_portal.tenant.kb.services.ingest_failure.get_sync_db") as get_db:
        ensure_document_failure_if_still_processing("not-a-uuid", reason="x")

    get_db.assert_not_called()
