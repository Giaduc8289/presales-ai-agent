import os
from functools import lru_cache
from pathlib import Path
from typing import Dict, List


@lru_cache(maxsize=1)
def _load_cross_encoder(model_path: str):
    if not Path(model_path).exists():
        raise FileNotFoundError(f"Local reranker model path does not exist: {model_path}")
    try:
        from sentence_transformers import CrossEncoder
    except ImportError as exc:
        raise RuntimeError(
            "RERANKER_MODEL_PATH is set but sentence-transformers is not installed. "
            "Install requirements-reranker.txt or unset RERANKER_MODEL_PATH."
        ) from exc
    return CrossEncoder(model_path)


def rerank_documents(query: str, documents: List[Dict]) -> List[Dict]:
    model_path = os.getenv("RERANKER_MODEL_PATH", "").strip()
    if not model_path or not documents:
        return documents

    model = _load_cross_encoder(model_path)
    pairs = [(query, str(item.get("content", ""))) for item in documents]
    scores = model.predict(pairs)
    reranked = [dict(item, reranker_score=float(score)) for item, score in zip(documents, scores)]
    return sorted(reranked, key=lambda item: item["reranker_score"], reverse=True)
