import os
import math
import threading
from collections import OrderedDict
from typing import List, Dict, Optional
import psycopg
from psycopg.rows import dict_row
from pgvector.psycopg import register_vector
from langchain_google_genai import GoogleGenerativeAIEmbeddings
from tenacity import retry, stop_after_attempt, wait_exponential
from dotenv import load_dotenv
from app.tools.reranker import rerank_documents

load_dotenv()

CONN_STR = os.getenv("LANGGRAPH_CHECKPOINT_DB")
GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY")

query_embeddings_model = GoogleGenerativeAIEmbeddings(
    model="models/gemini-embedding-001",
    google_api_key=GOOGLE_API_KEY,
    task_type="retrieval_query",
)
_QUERY_EMBEDDING_CACHE: "OrderedDict[str, tuple]" = OrderedDict()
_QUERY_EMBEDDING_CACHE_LOCK = threading.Lock()
_QUERY_EMBEDDING_CACHE_SIZE = 512


@retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=2, max=10))
def _embed_queries_uncached(texts: List[str]) -> List[tuple]:
    """Embed a group of search queries using one provider request."""
    raw_vectors = query_embeddings_model.embed_documents(texts)
    if len(raw_vectors) != len(texts):
        raise RuntimeError(
            f"Embedding service returned {len(raw_vectors)} vectors for {len(texts)} queries."
        )
    vectors = []
    for raw_vector in raw_vectors:
        if len(raw_vector) < 768:
            raise RuntimeError(
                f"Embedding service returned a vector with only {len(raw_vector)} dimensions."
            )
        vector = raw_vector[:768]
        norm = math.sqrt(sum(value * value for value in vector)) or 1.0
        vectors.append(tuple(value / norm for value in vector))
    return vectors


def embed_queries_768(texts: List[str]) -> List[List[float]]:
    """Return cached 768-dimensional vectors, embedding cache misses in one request."""
    normalized = [" ".join(text.split()) for text in texts]
    vectors: List[Optional[tuple]] = [None] * len(normalized)
    missing_positions: Dict[str, List[int]] = {}

    with _QUERY_EMBEDDING_CACHE_LOCK:
        for index, text in enumerate(normalized):
            if not text:
                continue
            cached = _QUERY_EMBEDDING_CACHE.get(text)
            if cached is not None:
                _QUERY_EMBEDDING_CACHE.move_to_end(text)
                vectors[index] = cached
            else:
                missing_positions.setdefault(text, []).append(index)

    if missing_positions:
        missing_texts = list(missing_positions)
        embedded = _embed_queries_uncached(missing_texts)
        with _QUERY_EMBEDDING_CACHE_LOCK:
            for text, vector in zip(missing_texts, embedded):
                _QUERY_EMBEDDING_CACHE[text] = vector
                _QUERY_EMBEDDING_CACHE.move_to_end(text)
                for index in missing_positions[text]:
                    vectors[index] = vector
            while len(_QUERY_EMBEDDING_CACHE) > _QUERY_EMBEDDING_CACHE_SIZE:
                _QUERY_EMBEDDING_CACHE.popitem(last=False)

    return [list(vector) if vector is not None else [] for vector in vectors]


def embed_query_768(text: str) -> List[float]:
    """Tạo hoặc lấy từ cache vector truy vấn 768 chiều."""
    return embed_queries_768([text])[0]


def _has_matching_documents(
    module_name: Optional[str],
    knowledge_tier: Optional[str],
    industry: Optional[str],
    project_year: Optional[int],
) -> bool:
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT EXISTS (
                    SELECT 1 FROM knowledge_chunks
                    WHERE is_active = TRUE
                      AND (%s::text IS NULL OR module_name = %s::text)
                      AND (%s::text IS NULL OR COALESCE(metadata->>'knowledge_tier', 'PRODUCT') = %s::text)
                      AND (%s::text IS NULL OR metadata->>'industry' = %s::text)
                      AND (%s::text IS NULL OR metadata->>'project_year' = %s::text)
                );
                """,
                (
                    module_name, module_name,
                    knowledge_tier, knowledge_tier,
                    industry, industry,
                    str(project_year) if project_year is not None else None,
                    str(project_year) if project_year is not None else None,
                ),
            )
            return bool(cur.fetchone()[0])


def _search_with_embedding(
    query: str,
    query_vec: List[float],
    module_name: Optional[str],
    top_k: int,
    rrf_k: int,
    knowledge_tier: Optional[str],
    industry: Optional[str],
    project_year: Optional[int],
) -> List[Dict]:
    sql = """
    WITH semantic_search AS (
        SELECT
            id,
            doc_name,
            module_name,
            section_ref,
            content,
            source_page,
            source_sheet,
            metadata,
            1 - (embedding <=> %s::vector) AS cosine_sim,
            ROW_NUMBER() OVER (ORDER BY embedding <=> %s::vector) AS rank_vec
        FROM knowledge_chunks
        WHERE is_active = TRUE
          AND (%s::text IS NULL OR module_name = %s::text)
          AND (%s::text IS NULL OR COALESCE(metadata->>'knowledge_tier', 'PRODUCT') = %s::text)
          AND (%s::text IS NULL OR metadata->>'industry' = %s::text)
          AND (%s::text IS NULL OR metadata->>'project_year' = %s::text)
        ORDER BY embedding <=> %s::vector
        LIMIT 20
    ),
    keyword_search AS (
        SELECT
            id,
            ts_rank_cd(tsv, plainto_tsquery('simple', %s)) AS text_rank,
            ROW_NUMBER() OVER (
                ORDER BY ts_rank_cd(tsv, plainto_tsquery('simple', %s)) DESC
            ) AS rank_kw
        FROM knowledge_chunks
        WHERE is_active = TRUE
          AND (%s::text IS NULL OR module_name = %s::text)
          AND (%s::text IS NULL OR COALESCE(metadata->>'knowledge_tier', 'PRODUCT') = %s::text)
          AND (%s::text IS NULL OR metadata->>'industry' = %s::text)
          AND (%s::text IS NULL OR metadata->>'project_year' = %s::text)
          AND tsv @@ plainto_tsquery('simple', %s)
        LIMIT 20
    )
    SELECT
        s.id,
        s.doc_name,
        s.module_name,
        s.section_ref,
        s.content,
        s.source_page,
        s.source_sheet,
        s.metadata,
        ROUND(s.cosine_sim::numeric, 4) AS cosine_similarity,
        COALESCE(k.text_rank, 0) AS keyword_score,
        ROUND(
            (1.0 / (%s + s.rank_vec) + COALESCE(1.0 / (%s + k.rank_kw), 0.0))::numeric,
            6
        ) AS rrf_score
    FROM semantic_search s
    LEFT JOIN keyword_search k ON s.id = k.id
    ORDER BY rrf_score DESC
    LIMIT %s;
    """
    params = (
        query_vec, query_vec, module_name, module_name,
        knowledge_tier, knowledge_tier, industry, industry,
        str(project_year) if project_year is not None else None,
        str(project_year) if project_year is not None else None,
        query_vec,
        query, query, module_name, module_name,
        knowledge_tier, knowledge_tier, industry, industry,
        str(project_year) if project_year is not None else None,
        str(project_year) if project_year is not None else None,
        query,
        rrf_k, rrf_k, top_k
    )

    with psycopg.connect(CONN_STR, row_factory=dict_row) as conn:
        register_vector(conn)
        with conn.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
    return rerank_documents(query, [dict(row) for row in rows])


def hybrid_rag_search(
    query: str,
    module_name: Optional[str] = None,
    top_k: int = 5,
    rrf_k: int = 60,
    knowledge_tier: Optional[str] = "PRODUCT",
    industry: Optional[str] = None,
    project_year: Optional[int] = None,
) -> List[Dict]:
    """
    Truy xuất tri thức kết hợp Vector Search + Full-Text Search (RRF) trên PostgreSQL.
    Trả về danh sách các đoạn tài liệu kèm điểm số và thông tin trích dẫn.
    """
    return hybrid_rag_search_batch(
        [query],
        module_name=module_name,
        top_k=top_k,
        rrf_k=rrf_k,
        knowledge_tier=knowledge_tier,
        industry=industry,
        project_year=project_year,
    )[0]


def hybrid_rag_search_batch(
    queries: List[str],
    module_name: Optional[str] = None,
    top_k: int = 5,
    rrf_k: int = 60,
    knowledge_tier: Optional[str] = "PRODUCT",
    industry: Optional[str] = None,
    project_year: Optional[int] = None,
) -> List[List[Dict]]:
    """Batch query embeddings and reuse cached vectors before per-query RRF retrieval."""
    if not queries:
        return []
    if not _has_matching_documents(module_name, knowledge_tier, industry, project_year):
        return [[] for _ in queries]

    query_vectors = embed_queries_768(queries)
    results = []
    for query, vector in zip(queries, query_vectors):
        if not query.strip() or not vector:
            results.append([])
            continue
        results.append(
            _search_with_embedding(
                query=query,
                query_vec=vector,
                module_name=module_name,
                top_k=top_k,
                rrf_k=rrf_k,
                knowledge_tier=knowledge_tier,
                industry=industry,
                project_year=project_year,
            )
        )
    return results


if __name__ == "__main__":
    test_query = "phân quyền duyệt lịch tuần và đồng bộ thông báo"
    results = hybrid_rag_search(test_query, top_k=3)
    print(f"🔍 Kết quả tìm kiếm cho: '{test_query}'\n")
    for idx, item in enumerate(results, 1):
        print(f"[{idx}] {item['doc_name']} | {item['section_ref']}")
        print(f"    Cosine: {item['cosine_similarity']} | Keyword: {item['keyword_score']} | RRF: {item['rrf_score']}")
        print(f"    Trích đoạn: {item['content'][:160].replace(chr(10), ' ')}...\n")