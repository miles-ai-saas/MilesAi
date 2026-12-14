"""``rag.pipeline.ingest``：视觉入库分支、向量数校验与清理时机。

入库是「不可重入」的路径：一旦把 PG 分片与向量库写成两套不一致的数据，症状是
「上传成功但部分内容检索不到」，比直接失败难排查得多。这里的用例集中在所有
「写入前必须先拒绝」的分支。
"""

from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest

from miles_ai.rag.chunk import TextChunk
from miles_ai.rag.pipeline.ingest import IngestInput, run_ingest_pipeline
from miles_core.models.kb import DocumentChunk


def _doc() -> MagicMock:
    doc = MagicMock()
    doc.id = uuid4()
    doc.tenant_id = uuid4()
    doc.kb_id = uuid4()
    return doc


def _data(filename: str = "note.txt", mime_type: str = "text/plain") -> IngestInput:
    return IngestInput(
        filename=filename,
        mime_type=mime_type,
        object_key="k/o",
        object_bucket="bkt",
        chunk_size=50,
        chunk_overlap=5,
    )


def _kb(*, visual: bool = False) -> MagicMock:
    kb = MagicMock()
    kb.visual_embedding_model_config_id = uuid4() if visual else None
    return kb


def _db() -> MagicMock:
    db = MagicMock()

    def flush() -> None:
        for call in db.add.call_args_list:
            obj = call.args[0]
            if isinstance(obj, DocumentChunk) and obj.id is None:
                obj.id = uuid4()

    db.flush.side_effect = flush
    return db


def _upsert_ok(items: list) -> list[str]:
    return [f"vec-{i}" for i in range(len(items))]


def test_empty_parse_result_is_rejected_before_writing():
    with pytest.raises(ValueError, match="未能提取有效文本"):
        run_ingest_pipeline(
            _db(),
            doc=_doc(),
            kb=_kb(),
            data=_data(),
            embed_texts=lambda *_a: [],
            chunks=[],
        )


def test_embedding_returning_extra_vectors_is_rejected():
    """向量多于分片同样危险：多出来的向量没有对应分片，直接 zip 会被静默丢弃。"""
    with pytest.raises(ValueError, match="向量数量与分片数量不一致"):
        run_ingest_pipeline(
            _db(),
            doc=_doc(),
            kb=_kb(),
            data=_data(),
            embed_texts=lambda _db, _kb, texts: [[0.1] for _ in range(len(texts) + 1)],
            chunks=[TextChunk(content="a"), TextChunk(content="b")],
        )


def test_vector_store_returning_wrong_id_count_is_rejected():
    """向量库返回 id 个数与分片不一致：写 VectorRef 会错位，必须整批失败。"""
    with (
        patch("miles_ai.rag.pipeline.ingest.upsert_chunk_vectors", side_effect=lambda items: ["only-one"]),
        pytest.raises(ValueError, match="向量写入数量与分片不一致"),
    ):
        run_ingest_pipeline(
            _db(),
            doc=_doc(),
            kb=_kb(),
            data=_data(),
            embed_texts=lambda _db, _kb, texts: [[0.1] for _ in texts],
            chunks=[TextChunk(content="a"), TextChunk(content="b")],
        )


def test_visual_ingest_requires_embed_visual_chunks():
    """图片 KB 没注入 CLIP 回调时不能退回文本 embedding（会写入无语义的向量）。"""
    with pytest.raises(ValueError, match="embed_visual_chunks"):
        run_ingest_pipeline(
            _db(),
            doc=_doc(),
            kb=_kb(visual=True),
            data=_data("cat.png", "image/png"),
            embed_texts=lambda _db, _kb, texts: [[0.1] for _ in texts],
            raw=b"png-bytes",
            chunks=[TextChunk(content="img")],
        )


def test_visual_ingest_uses_visual_vectors_and_text_embedding_is_not_called():
    seen: dict[str, object] = {}
    db = _db()
    doc = _doc()

    def embed_texts(*_a: object) -> list[list[float]]:
        raise AssertionError("图片 KB 不应调用文本 embedding")

    def embed_visual(_db: object, _kb: object, raw: bytes, count: int) -> list[list[float]]:
        seen["raw"] = raw
        seen["count"] = count
        return [[0.9] for _ in range(count)]

    with patch("miles_ai.rag.pipeline.ingest.upsert_chunk_vectors", side_effect=_upsert_ok) as mock_upsert:
        result = run_ingest_pipeline(
            db,
            doc=doc,
            kb=_kb(visual=True),
            data=_data("cat.png", "image/png"),
            embed_texts=embed_texts,
            embed_visual_chunks=embed_visual,
            raw=b"png-bytes",
            chunks=[TextChunk(content="img-1"), TextChunk(content="img-2")],
        )

    assert seen == {"raw": b"png-bytes", "count": 2}
    assert result.chunk_count == 2
    writes = mock_upsert.call_args.args[0]
    assert [w.vector for w in writes] == [[0.9], [0.9]]


def test_visual_ingest_loads_bytes_only_when_needed():
    """L1 传入 chunks 且没给 raw 时，视觉分支必须自己取字节；只取一次。"""
    loads: list[tuple[str, str]] = []

    def load_bytes(key: str, bucket: str) -> bytes:
        loads.append((key, bucket))
        return b"bytes"

    with patch("miles_ai.rag.pipeline.ingest.upsert_chunk_vectors", side_effect=_upsert_ok):
        run_ingest_pipeline(
            _db(),
            doc=_doc(),
            kb=_kb(visual=True),
            data=_data("cat.png", "image/png"),
            embed_texts=lambda *_a: [],
            embed_visual_chunks=lambda _db, _kb, raw, count: [[0.1] for _ in range(count)],
            load_bytes=load_bytes,
            chunks=[TextChunk(content="img")],
        )

    assert loads == [("k/o", "bkt")]


def test_visual_ingest_without_any_byte_source_is_rejected():
    with pytest.raises(ValueError, match="视觉入库需要 raw 或 load_bytes"):
        run_ingest_pipeline(
            _db(),
            doc=_doc(),
            kb=_kb(visual=True),
            data=_data("cat.png", "image/png"),
            embed_texts=lambda *_a: [],
            embed_visual_chunks=lambda _db, _kb, raw, count: [[0.1] for _ in range(count)],
            chunks=[TextChunk(content="img")],
        )


def test_page_numbers_are_carried_to_chunks_and_vector_writes():
    db = _db()
    doc = _doc()

    with patch("miles_ai.rag.pipeline.ingest.upsert_chunk_vectors", side_effect=_upsert_ok) as mock_upsert:
        run_ingest_pipeline(
            db,
            doc=doc,
            kb=_kb(),
            data=_data(),
            embed_texts=lambda _db, _kb, texts: [[0.1] for _ in texts],
            chunks=[TextChunk(content="a", page_no=2), TextChunk(content="b", page_no=None)],
        )

    assert [call.args[0].page_no for call in db.add.call_args_list if isinstance(call.args[0], DocumentChunk)] == [
        2,
        None,
    ]
    assert [w.page_no for w in mock_upsert.call_args.args[0]] == [2, None]


def test_vector_refs_are_written_one_per_chunk():
    db = _db()
    doc = _doc()

    with patch("miles_ai.rag.pipeline.ingest.upsert_chunk_vectors", side_effect=_upsert_ok):
        run_ingest_pipeline(
            db,
            doc=doc,
            kb=_kb(),
            data=_data(),
            embed_texts=lambda _db, _kb, texts: [[0.1] for _ in texts],
            chunks=[TextChunk(content="a"), TextChunk(content="b"), TextChunk(content="c")],
        )

    refs = [call.args[0] for call in db.add.call_args_list if type(call.args[0]).__name__ == "VectorRef"]
    assert [ref.vector_id for ref in refs] == ["vec-0", "vec-1", "vec-2"]
    assert all(ref.tenant_id == doc.tenant_id for ref in refs)


def test_on_before_index_runs_after_embedding():
    """顺序保证：embedding 失败时旧数据仍在，检索不出现空窗。"""
    order: list[str] = []

    def embed(*_a: object) -> list[list[float]]:
        order.append("embed")
        return [[0.1]]

    def clear(_db: object, _doc_id: object) -> None:
        order.append("clear")

    with patch("miles_ai.rag.pipeline.ingest.upsert_chunk_vectors", side_effect=_upsert_ok):
        run_ingest_pipeline(
            _db(),
            doc=_doc(),
            kb=_kb(),
            data=_data(),
            embed_texts=embed,
            chunks=[TextChunk(content="a")],
            on_before_index=clear,
        )

    assert order == ["embed", "clear"]


def test_embedding_failure_keeps_old_data():
    def boom(*_a: object) -> list[list[float]]:
        raise RuntimeError("vendor down")

    cleared: list[object] = []
    with pytest.raises(RuntimeError, match="vendor down"):
        run_ingest_pipeline(
            _db(),
            doc=_doc(),
            kb=_kb(),
            data=_data(),
            embed_texts=boom,
            chunks=[TextChunk(content="a")],
            on_before_index=lambda _db, doc_id: cleared.append(doc_id),
        )

    assert cleared == []
