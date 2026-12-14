from app.tools import hybrid_search


def test_query_embeddings_are_batched_deduplicated_and_cached(monkeypatch):
    class FakeEmbeddingModel:
        def __init__(self):
            self.calls = []

        def embed_documents(self, texts):
            self.calls.append(list(texts))
            return [[1.0] + [0.0] * 767 for _ in texts]

    model = FakeEmbeddingModel()
    monkeypatch.setattr(hybrid_search, "query_embeddings_model", model)
    with hybrid_search._QUERY_EMBEDDING_CACHE_LOCK:
        hybrid_search._QUERY_EMBEDDING_CACHE.clear()

    vectors = hybrid_search.embed_queries_768(
        ["requirement one", "requirement two", "requirement one"]
    )
    cached = hybrid_search.embed_queries_768(["  requirement one  "])

    assert len(vectors) == 3
    assert all(len(vector) == 768 for vector in vectors)
    assert vectors[0] == vectors[2] == cached[0]
    assert model.calls == [["requirement one", "requirement two"]]
    with hybrid_search._QUERY_EMBEDDING_CACHE_LOCK:
        hybrid_search._QUERY_EMBEDDING_CACHE.clear()
