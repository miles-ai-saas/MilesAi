"""知识库向量化：ModelConfig 绑定与运行时。"""

from unittest.mock import MagicMock, patch
from uuid import uuid4

import numpy as np
import pytest

from miles_core.models.model import ModelConfig
from miles_core.models.model.catalog import ModelCapabilityType
from miles_integrations.embeddings.constants import EXTRA_EMBEDDING_DIMENSION
from miles_integrations.embeddings.model_meta import embedding_dimension_from_model
from miles_integrations.embeddings.runtime import build_embeddings
from miles_portal.tenant.kb.schemas.kb import KnowledgeBaseUpdate


def _local_bge_model() -> ModelConfig:
    return ModelConfig(
        id=uuid4(),
        tenant_id=None,
        name="本地 BGE 中文",
        provider="local",
        model_name="BAAI/bge-base-zh-v1.5",
        model_type=ModelCapabilityType.EMBEDDING.value,
        extra={"invoke_mode": "local", EXTRA_EMBEDDING_DIMENSION: 768},
    )


def test_embedding_dimension_from_model():
    assert embedding_dimension_from_model(_local_bge_model()) == 768


def test_kb_update_rejects_embedding_change():
    with pytest.raises(ValueError, match="向量化模型"):
        KnowledgeBaseUpdate(embedding_model_config_id=uuid4())


def test_local_bge_build_embeddings_returns_model_config_embeddings():
    model = _local_bge_model()
    mock_encoder = MagicMock()
    mock_encoder.encode.return_value = np.array([[0.1] * 768], dtype=np.float32)
    with patch("sentence_transformers.SentenceTransformer", return_value=mock_encoder):
        emb = build_embeddings(model)
        vec = emb.embed_query("hello")

    assert len(vec) == 768
    assert emb.__class__.__name__ == "ModelConfigEmbeddings"
