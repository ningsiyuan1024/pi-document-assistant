"""Local BGE needs no credentials and cannot silently substitute a different vector space."""
from pathlib import Path

import pytest

from app.config import Settings
from app.llm.embeddings import EmbeddingClient


def test_missing_local_graph_fails_before_query(tmp_path):
    settings = Settings(_env_file=None, embedding_provider="bge_onnx", embedding_model=str(tmp_path), embedding_dim=512)
    with pytest.raises(ValueError, match="model.onnx and tokenizer.json"):
        EmbeddingClient(settings)


def test_milvus_dimension_mismatch_fails_before_indexing(tmp_path):
    settings = Settings(_env_file=None, embedding_provider="bge_onnx", embedding_model=str(tmp_path), embedding_dim=3072)
    with pytest.raises(ValueError, match="EMBEDDING_DIM=512"):
        EmbeddingClient(settings)


@pytest.mark.asyncio
async def test_only_queries_get_the_retrieval_instruction(monkeypatch, tmp_path):
    from app.llm import onnx_encoder

    calls = []

    class RecordingEncoder:
        dimension = 512
        query_prefix = onnx_encoder.LocalBgeEncoder.query_prefix

        def __init__(self, directory):
            assert directory == Path(tmp_path)

        def embed(self, texts):
            calls.append(texts)
            return [[1.0] + [0.0] * 511 for _ in texts]

    monkeypatch.setattr(onnx_encoder, "LocalBgeEncoder", RecordingEncoder)
    settings = Settings(_env_file=None, embedding_provider="bge_onnx", embedding_model=str(tmp_path), embedding_dim=512)
    client = EmbeddingClient(settings)
    assert await client.embed([]) == []
    assert len((await client.embed(["退款流程"]))[0]) == 512
    assert len(await client.embed_query("多久能退款？")) == 512
    assert calls == [["退款流程"], [RecordingEncoder.query_prefix + "多久能退款？"]]
