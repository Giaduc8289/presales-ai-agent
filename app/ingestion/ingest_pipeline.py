import os
import re
import time
import json
import math
import hashlib
import threading
import argparse
from functools import lru_cache
from pathlib import Path
from typing import List, Dict, Optional, Any, Callable
import psycopg
from pgvector.psycopg import register_vector
from langchain_google_genai import GoogleGenerativeAIEmbeddings
from dotenv import load_dotenv

from app.ingestion.parser_chunker import (
    convert_file_to_markdown,
    chunk_markdown_by_headers,
)

load_dotenv()

CONN_STR = os.getenv("LANGGRAPH_CHECKPOINT_DB") or os.getenv("DATABASE_URL", "").replace(
    "postgresql+psycopg://", "postgresql://"
)

DEFAULT_KB_MODULES = ["Core_Product", "eOffice", "ERP_Core", "HRM", "CRM"]

# Hỗ trợ xoay vòng nhiều API Key nếu khai báo GOOGLE_API_KEYS=key1,key2,... trong .env
_raw_keys = os.getenv("GOOGLE_API_KEYS") or os.getenv("GOOGLE_API_KEY", "")
API_KEYS = [k.strip() for k in _raw_keys.split(",") if k.strip()]
_key_index = 0
_key_lock = threading.Lock()


@lru_cache(maxsize=1)
def _ensure_knowledge_version_schema() -> None:
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "ALTER TABLE knowledge_chunks ADD COLUMN IF NOT EXISTS "
                "is_active BOOLEAN NOT NULL DEFAULT TRUE;"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS knowledge_document_versions (
                    version_id BIGSERIAL PRIMARY KEY,
                    module_name VARCHAR(100) NOT NULL,
                    doc_name VARCHAR(255) NOT NULL,
                    knowledge_tier VARCHAR(32) NOT NULL,
                    industry VARCHAR(255) NOT NULL DEFAULT '',
                    project_year VARCHAR(16) NOT NULL DEFAULT '',
                    source_sha256 VARCHAR(64) NOT NULL,
                    doc_type VARCHAR(64) NOT NULL,
                    version_label VARCHAR(128) NOT NULL,
                    chunk_count INTEGER NOT NULL,
                    status VARCHAR(16) NOT NULL
                        CHECK (status IN ('STAGING', 'ACTIVE', 'INACTIVE')),
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    activated_at TIMESTAMPTZ,
                    UNIQUE (
                        module_name, doc_name, knowledge_tier, industry,
                        project_year, source_sha256
                    )
                );
                """
            )
            cur.execute(
                """
                INSERT INTO knowledge_document_versions (
                    module_name, doc_name, knowledge_tier, industry, project_year,
                    source_sha256, doc_type, version_label, chunk_count, status,
                    activated_at
                )
                SELECT module_name, doc_name,
                       COALESCE(metadata->>'knowledge_tier', 'PRODUCT'),
                       COALESCE(metadata->>'industry', ''),
                       COALESCE(metadata->>'project_year', ''),
                       source_sha256,
                       COALESCE(MAX(metadata->>'doc_type'), 'SRS'),
                       COALESCE(MAX(metadata->>'version'), '1.0'),
                       COUNT(*)::INTEGER,
                       CASE WHEN BOOL_OR(is_active) THEN 'ACTIVE' ELSE 'INACTIVE' END,
                       CASE WHEN BOOL_OR(is_active) THEN CURRENT_TIMESTAMP ELSE NULL END
                FROM knowledge_chunks
                WHERE source_sha256 IS NOT NULL AND module_name IS NOT NULL
                GROUP BY module_name, doc_name,
                         COALESCE(metadata->>'knowledge_tier', 'PRODUCT'),
                         COALESCE(metadata->>'industry', ''),
                         COALESCE(metadata->>'project_year', ''),
                         source_sha256
                ON CONFLICT (
                    module_name, doc_name, knowledge_tier, industry,
                    project_year, source_sha256
                ) DO NOTHING;
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_knowledge_version_scope
                ON knowledge_document_versions (
                    module_name, doc_name, knowledge_tier, industry,
                    project_year, created_at DESC
                );
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS knowledge_modules (
                    module_name VARCHAR(100) NOT NULL
                );
                """
            )
            cur.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_knowledge_modules_name_normalized
                ON knowledge_modules (LOWER(BTRIM(module_name)));
                """
            )
            cur.executemany(
                """
                INSERT INTO knowledge_modules (module_name)
                VALUES (%s)
                ON CONFLICT DO NOTHING;
                """,
                [(module_name,) for module_name in DEFAULT_KB_MODULES],
            )
            cur.execute(
                """
                INSERT INTO knowledge_modules (module_name)
                SELECT DISTINCT ON (LOWER(BTRIM(module_name))) BTRIM(module_name)
                FROM knowledge_chunks
                WHERE NULLIF(BTRIM(module_name), '') IS NOT NULL
                  AND COALESCE(metadata->>'knowledge_tier', 'PRODUCT') = 'PRODUCT'
                ORDER BY LOWER(BTRIM(module_name)), BTRIM(module_name)
                ON CONFLICT DO NOTHING;
                """
            )


def list_knowledge_modules() -> List[str]:
    _ensure_knowledge_version_schema()
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT module_name
                FROM knowledge_modules
                ORDER BY LOWER(module_name), module_name;
                """
            )
            return [row[0] for row in cur.fetchall()]


def add_knowledge_module(module_name: str) -> tuple[str, bool]:
    normalized_name = module_name.strip()
    if not normalized_name:
        raise ValueError("Tên phân hệ không được để trống.")
    if len(normalized_name) > 100:
        raise ValueError("Tên phân hệ không được dài quá 100 ký tự.")

    _ensure_knowledge_version_schema()
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO knowledge_modules (module_name)
                VALUES (%s)
                ON CONFLICT DO NOTHING
                RETURNING module_name;
                """,
                (normalized_name,),
            )
            inserted = cur.fetchone()
            if inserted:
                return inserted[0], True

            cur.execute(
                """
                SELECT module_name
                FROM knowledge_modules
                WHERE LOWER(BTRIM(module_name)) = LOWER(BTRIM(%s))
                LIMIT 1;
                """,
                (normalized_name,),
            )
            existing = cur.fetchone()
            if existing:
                return existing[0], False
            raise RuntimeError("Không thể thêm phân hệ vào danh mục.")


def _get_next_api_key() -> str:
    global _key_index
    if not API_KEYS:
        raise ValueError("Chưa cấu hình GOOGLE_API_KEY trong file .env")
    with _key_lock:
        key = API_KEYS[_key_index % len(API_KEYS)]
        _key_index += 1
        return key


def _to_768d(vec: List[float]) -> List[float]:
    """Rút gọn Matryoshka về 768 chiều kèm chuẩn hóa L2 để khớp cột vector(768)."""
    if len(vec) == 768:
        return vec
    v768 = vec[:768]
    norm = math.sqrt(sum(x * x for x in v768)) or 1.0
    return [x / norm for x in v768]


def _extract_retry_seconds(exc: Exception) -> float:
    """Đọc số giây 'Please retry in Xs' từ thông báo lỗi 429 của Google API."""
    msg = str(exc)
    m = re.search(r"retry in (\d+(?:\.\d+)?)s", msg, re.IGNORECASE)
    if m:
        return min(float(m.group(1)) + 2.0, 65.0)
    return 20.0


def _is_rate_limit_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return "429" in msg or "resourceexhausted" in msg or "quota" in msg


def embed_batch_safe(
    texts: List[str],
    stop_event: Optional[threading.Event] = None,
) -> List[List[float]]:
    """
    Gọi Embedding API kèm xoay vòng API Key, fallback model và tự động chờ đúng số giây
    khi chạm trần 30.000 Tokens/phút (TPM) của Free Tier.
    """
    embed_models = ["models/gemini-embedding-001", "models/text-embedding-004"]
    last_exc = None

    for attempt in range(1, 6):
        if stop_event and stop_event.is_set():
            return []

        api_key = _get_next_api_key()
        for model_name in embed_models:
            try:
                client = GoogleGenerativeAIEmbeddings(
                    model=model_name,
                    google_api_key=api_key,
                    task_type="retrieval_document",
                )
                raw_vectors = client.embed_documents(texts)
                return [_to_768d(v) for v in raw_vectors]
            except Exception as exc:
                last_exc = exc
                if "404" in str(exc) or "not found" in str(exc).lower():
                    continue
                if _is_rate_limit_error(exc):
                    if len(API_KEYS) > 1:
                        break
                    wait_sec = _extract_retry_seconds(exc)
                    print(f"⏳ Chạm trần 30.000 TPM Free Tier. Tự động chờ {wait_sec:.0f}s (lần {attempt}/5)...")
                    # Ngủ theo từng nhịp 1s để có thể thoát ngay nếu người dùng bấm Dừng
                    for _ in range(int(wait_sec)):
                        if stop_event and stop_event.is_set():
                            return []
                        time.sleep(1.0)
                    break
                raise

    raise last_exc if last_exc else RuntimeError("Không thể tạo vector embedding sau 5 lần thử.")


def _build_token_safe_batches(
    chunks: List[Dict[str, str]],
    max_chars_per_batch: int = 16000,
) -> List[List[Dict[str, str]]]:
    """
    Gom các chunks thành từng lô sao cho tổng ký tự <= 16.000 (~5.000 tokens),
    giúp mỗi request nằm dưới ngưỡng 30.000 tokens/phút của Free Tier.
    """
    batches: List[List[Dict[str, str]]] = []
    current_batch: List[Dict[str, str]] = []
    current_chars = 0

    for c in chunks:
        c_len = len(c["content"])
        if current_batch and (current_chars + c_len > max_chars_per_batch or len(current_batch) >= 8):
            batches.append(current_batch)
            current_batch = [c]
            current_chars = c_len
        else:
            current_batch.append(c)
            current_chars += c_len

    if current_batch:
        batches.append(current_batch)
    return batches


def ingest_document(
    file_path: str,
    module_name: str,
    doc_type: str = "SRS",
    version: str = "1.0",
    extra_metadata: Optional[Dict[str, Any]] = None,
    resume_existing: bool = True,
    stop_event: Optional[threading.Event] = None,
    progress_callback: Optional[Callable[[int, int, str], None]] = None,
) -> int:
    """
    Pipeline nạp tài liệu vào Kho tri thức (PostgreSQL + pgvector):
    - Chia lô an toàn theo ngân sách Token (~5.000 tokens/lần gọi) để không vượt 30.000 TPM.
    - Lưu cuốn chiếu từng lô vào PostgreSQL & hỗ trợ Resume (bỏ qua các đoạn đã nạp trước đó).
    - Hỗ trợ tín hiệu dừng khẩn cấp (stop_event) từ giao diện Web.
    """
    path = Path(file_path)
    doc_name = path.name
    source_sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
    print(f"🚀 Bắt đầu xử lý tài liệu: {doc_name} (Module: {module_name})...")

    md_content = convert_file_to_markdown(str(path))
    chunks = chunk_markdown_by_headers(md_content, max_chunk_chars=3500, overlap_chars=250)
    total_chunks = len(chunks)
    print(f"   -> Đã phân rã thành {total_chunks} chunks tri thức.")

    if not chunks:
        raise ValueError(
            f"Tài liệu '{doc_name}' không tạo được đoạn tri thức; phiên bản hiện tại được giữ nguyên."
        )

    base_meta = {
        "doc_type": doc_type,
        "version": version,
        "source_file": doc_name,
    }
    if extra_metadata:
        base_meta.update(extra_metadata)

    _ensure_knowledge_version_schema()
    scope_lock_a = f"{module_name}:{doc_name}"
    scope_lock_b = "|".join(
        str(base_meta.get(field, ""))
        for field in ("knowledge_tier", "industry", "project_year")
    )
    with psycopg.connect(CONN_STR) as conn:
        register_vector(conn)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT pg_advisory_lock(hashtext(%s), hashtext(%s));",
                (scope_lock_a, scope_lock_b),
            )
            cur.execute(
                "SELECT source_sha256, COUNT(*) FROM knowledge_chunks "
                "WHERE doc_name = %s AND module_name = %s "
                "AND COALESCE(metadata->>'knowledge_tier', 'PRODUCT') = %s "
                "AND COALESCE(metadata->>'industry', '') = %s "
                "AND COALESCE(metadata->>'project_year', '') = %s "
                "AND is_active = TRUE "
                "GROUP BY source_sha256;",
                (
                    doc_name, module_name,
                    str(base_meta.get("knowledge_tier", "PRODUCT")),
                    str(base_meta.get("industry", "")),
                    str(base_meta.get("project_year", "")),
                ),
            )
            active_source_counts = {
                row[0]: row[1] for row in cur.fetchall() if row[0]
            }
            if resume_existing and active_source_counts.get(source_sha256) == total_chunks:
                cur.execute(
                    "UPDATE knowledge_chunks SET metadata = %s::jsonb "
                    "WHERE doc_name = %s AND module_name = %s "
                    "AND COALESCE(metadata->>'knowledge_tier', 'PRODUCT') = %s "
                    "AND COALESCE(metadata->>'industry', '') = %s "
                    "AND COALESCE(metadata->>'project_year', '') = %s "
                    "AND source_sha256 = %s AND is_active = TRUE;",
                    (
                        json.dumps(base_meta, ensure_ascii=False),
                        doc_name, module_name,
                        str(base_meta.get("knowledge_tier", "PRODUCT")),
                        str(base_meta.get("industry", "")),
                        str(base_meta.get("project_year", "")),
                        source_sha256,
                    ),
                )
                cur.execute(
                    """
                    UPDATE knowledge_document_versions
                    SET doc_type = %s, version_label = %s, chunk_count = %s,
                        status = 'ACTIVE',
                        activated_at = COALESCE(activated_at, CURRENT_TIMESTAMP)
                    WHERE module_name = %s AND doc_name = %s
                      AND knowledge_tier = %s AND industry = %s
                      AND project_year = %s AND source_sha256 = %s;
                    """,
                    (
                        doc_type,
                        version,
                        total_chunks,
                        module_name,
                        doc_name,
                        str(base_meta.get("knowledge_tier", "PRODUCT")),
                        str(base_meta.get("industry", "")),
                        str(base_meta.get("project_year", "")),
                        source_sha256,
                    ),
                )
                return total_chunks

            staging_hashes_query = """
                SELECT source_sha256 FROM knowledge_document_versions
                WHERE module_name = %s AND doc_name = %s
                  AND knowledge_tier = %s AND industry = %s AND project_year = %s
                  AND status = 'STAGING'
            """
            scope_values = (
                module_name,
                doc_name,
                str(base_meta.get("knowledge_tier", "PRODUCT")),
                str(base_meta.get("industry", "")),
                str(base_meta.get("project_year", "")),
            )
            if not resume_existing:
                cur.execute(
                    "DELETE FROM knowledge_chunks WHERE doc_name = %s AND module_name = %s "
                    "AND COALESCE(metadata->>'knowledge_tier', 'PRODUCT') = %s "
                    "AND COALESCE(metadata->>'industry', '') = %s "
                    "AND COALESCE(metadata->>'project_year', '') = %s "
                    "AND is_active = FALSE AND source_sha256 IN (" + staging_hashes_query + ");",
                    (
                        doc_name, module_name,
                        str(base_meta.get("knowledge_tier", "PRODUCT")),
                        str(base_meta.get("industry", "")),
                        str(base_meta.get("project_year", "")),
                        *scope_values,
                    ),
                )
                cur.execute(
                    """
                    DELETE FROM knowledge_document_versions
                    WHERE module_name = %s AND doc_name = %s
                      AND knowledge_tier = %s AND industry = %s AND project_year = %s
                      AND status = 'STAGING';
                    """,
                    scope_values,
                )
            else:
                cur.execute(
                    "DELETE FROM knowledge_chunks WHERE doc_name = %s AND module_name = %s "
                    "AND COALESCE(metadata->>'knowledge_tier', 'PRODUCT') = %s "
                    "AND COALESCE(metadata->>'industry', '') = %s "
                    "AND COALESCE(metadata->>'project_year', '') = %s "
                    "AND is_active = FALSE AND source_sha256 IS DISTINCT FROM %s "
                    "AND source_sha256 IN (" + staging_hashes_query + ");",
                    (
                        doc_name, module_name,
                        str(base_meta.get("knowledge_tier", "PRODUCT")),
                        str(base_meta.get("industry", "")),
                        str(base_meta.get("project_year", "")),
                        source_sha256,
                        *scope_values,
                    ),
                )
                cur.execute(
                    """
                    DELETE FROM knowledge_document_versions
                    WHERE module_name = %s AND doc_name = %s
                      AND knowledge_tier = %s AND industry = %s AND project_year = %s
                      AND status = 'STAGING' AND source_sha256 <> %s;
                    """,
                    (*scope_values, source_sha256),
                )

            cur.execute(
                """
                INSERT INTO knowledge_document_versions (
                    module_name, doc_name, knowledge_tier, industry, project_year,
                    source_sha256, doc_type, version_label, chunk_count, status
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'STAGING')
                ON CONFLICT (
                    module_name, doc_name, knowledge_tier, industry,
                    project_year, source_sha256
                ) DO UPDATE SET
                    doc_type = EXCLUDED.doc_type,
                    version_label = EXCLUDED.version_label,
                    chunk_count = EXCLUDED.chunk_count,
                    status = CASE
                        WHEN EXISTS (
                            SELECT 1 FROM knowledge_chunks
                            WHERE module_name = EXCLUDED.module_name
                              AND doc_name = EXCLUDED.doc_name
                              AND source_sha256 = EXCLUDED.source_sha256
                              AND is_active = TRUE
                        ) THEN 'ACTIVE'
                        ELSE 'STAGING'
                    END;
                """,
                (
                    module_name,
                    doc_name,
                    str(base_meta.get("knowledge_tier", "PRODUCT")),
                    str(base_meta.get("industry", "")),
                    str(base_meta.get("project_year", "")),
                    source_sha256,
                    doc_type,
                    version,
                    total_chunks,
                ),
            )
            conn.commit()

            cur.execute(
                "SELECT section_ref, content FROM knowledge_chunks WHERE doc_name = %s "
                "AND module_name = %s AND source_sha256 = %s AND is_active = FALSE "
                "AND COALESCE(metadata->>'knowledge_tier', 'PRODUCT') = %s "
                "AND COALESCE(metadata->>'industry', '') = %s "
                "AND COALESCE(metadata->>'project_year', '') = %s;",
                (
                    doc_name, module_name, source_sha256,
                    str(base_meta.get("knowledge_tier", "PRODUCT")),
                    str(base_meta.get("industry", "")),
                    str(base_meta.get("project_year", "")),
                ),
            )
            existing_sections = {(row[0], row[1]) for row in cur.fetchall()}

            pending_chunks = [
                c for c in chunks if (c["section_ref"], c["content"]) not in existing_sections
            ]
            already_saved = total_chunks - len(pending_chunks)

            if already_saved > 0:
                print(
                    f"   ♻️ Phát hiện {already_saved}/{total_chunks} chunks đã có sẵn trong DB, "
                    f"chỉ nạp tiếp {len(pending_chunks)} chunks còn lại."
                )

            if progress_callback:
                progress_callback(
                    already_saved,
                    total_chunks,
                    f"Đang nạp '{doc_name}': {already_saved}/{total_chunks} chunks...",
                )

            batches = (
                _build_token_safe_batches(pending_chunks, max_chars_per_batch=16000)
                if pending_chunks
                else []
            )
            insert_sql = """
                INSERT INTO knowledge_chunks (
                    doc_name, module_name, section_ref, content, content_hash,
                    source_sha256, source_page, source_sheet, metadata, embedding,
                    is_active
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, FALSE);
            """

            saved_count = already_saved
            inter_batch_sleep = 1.5 if len(API_KEYS) > 1 else 12.0

            for b_idx, batch_chunks in enumerate(batches):
                if stop_event and stop_event.is_set():
                    print(f"⏹️ Đã dừng nạp '{doc_name}' theo yêu cầu. Đã lưu {saved_count}/{total_chunks} chunks.")
                    return saved_count

                if b_idx > 0:
                    for _ in range(int(inter_batch_sleep)):
                        if stop_event and stop_event.is_set():
                            return saved_count
                        time.sleep(1.0)

                batch_texts = [c["content"] for c in batch_chunks]
                vectors = embed_batch_safe(batch_texts, stop_event=stop_event)

                if not vectors or (stop_event and stop_event.is_set()):
                    return saved_count
                if len(vectors) != len(batch_chunks):
                    raise RuntimeError(
                        f"Embedding service returned {len(vectors)} vectors for "
                        f"{len(batch_chunks)} chunks in '{doc_name}'."
                    )

                for chunk, vec in zip(batch_chunks, vectors):
                    cur.execute(
                        insert_sql,
                        (
                            doc_name,
                            module_name,
                            chunk["section_ref"],
                            chunk["content"],
                            hashlib.sha256(chunk["content"].encode("utf-8")).hexdigest(),
                            source_sha256,
                            chunk.get("source_page"),
                            chunk.get("source_sheet"),
                            json.dumps(base_meta, ensure_ascii=False),
                            vec,
                        ),
                    )
                conn.commit()
                saved_count += len(batch_chunks)
                print(f"   -> Đã lưu {saved_count}/{total_chunks} chunks vào DB")

                if progress_callback:
                    progress_callback(
                        saved_count,
                        total_chunks,
                        f"Đang nạp '{doc_name}': {saved_count}/{total_chunks} chunks...",
                    )

            cur.execute(
                "DELETE FROM knowledge_chunks WHERE doc_name = %s AND module_name = %s "
                "AND COALESCE(metadata->>'knowledge_tier', 'PRODUCT') = %s "
                "AND COALESCE(metadata->>'industry', '') = %s "
                "AND COALESCE(metadata->>'project_year', '') = %s "
                "AND source_sha256 = %s AND is_active = TRUE;",
                (
                    doc_name, module_name,
                    str(base_meta.get("knowledge_tier", "PRODUCT")),
                    str(base_meta.get("industry", "")),
                    str(base_meta.get("project_year", "")),
                    source_sha256,
                ),
            )
            cur.execute(
                "UPDATE knowledge_chunks SET is_active = (source_sha256 = %s), "
                "metadata = CASE WHEN source_sha256 = %s THEN %s::jsonb ELSE metadata END "
                "WHERE doc_name = %s AND module_name = %s "
                "AND COALESCE(metadata->>'knowledge_tier', 'PRODUCT') = %s "
                "AND COALESCE(metadata->>'industry', '') = %s "
                "AND COALESCE(metadata->>'project_year', '') = %s;",
                (
                    source_sha256,
                    source_sha256,
                    json.dumps(base_meta, ensure_ascii=False),
                    doc_name,
                    module_name,
                    str(base_meta.get("knowledge_tier", "PRODUCT")),
                    str(base_meta.get("industry", "")),
                    str(base_meta.get("project_year", "")),
                ),
            )
            cur.execute(
                """
                UPDATE knowledge_document_versions
                SET status = 'INACTIVE'
                WHERE module_name = %s AND doc_name = %s
                  AND knowledge_tier = %s AND industry = %s AND project_year = %s
                  AND source_sha256 <> %s AND status = 'ACTIVE';
                """,
                (*scope_values, source_sha256),
            )
            cur.execute(
                """
                UPDATE knowledge_document_versions
                SET status = 'ACTIVE', doc_type = %s, version_label = %s,
                    chunk_count = %s, activated_at = CURRENT_TIMESTAMP
                WHERE module_name = %s AND doc_name = %s
                  AND knowledge_tier = %s AND industry = %s
                  AND project_year = %s AND source_sha256 = %s;
                """,
                (
                    doc_type,
                    version,
                    total_chunks,
                    *scope_values,
                    source_sha256,
                ),
            )
            conn.commit()

    print(f"✅ Hoàn tất nạp {saved_count} chunks của '{doc_name}' vào PostgreSQL!\n")
    return saved_count


def list_kb_documents() -> List[Dict[str, Any]]:
    """Thống kê toàn bộ tài liệu đã nạp trong bảng knowledge_chunks để hiển thị lên UI."""
    _ensure_knowledge_version_schema()
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    module_name,
                    doc_name,
                    COALESCE(MAX(metadata->>'knowledge_tier'), 'PRODUCT') AS knowledge_tier,
                    COALESCE(MAX(metadata->>'industry'), '') AS industry,
                    COALESCE(MAX(metadata->>'project_year'), '') AS project_year,
                    COALESCE(MAX(metadata->>'doc_type'), 'SRS') AS doc_type,
                    COALESCE(MAX(metadata->>'version'), '1.0') AS version,
                    COUNT(*) AS chunk_count,
                    COALESCE(
                        MD5(STRING_AGG(DISTINCT COALESCE(source_sha256, content_hash), ',' ORDER BY COALESCE(source_sha256, content_hash))),
                        ''
                    ) AS source_fingerprint
                FROM knowledge_chunks
                WHERE is_active = TRUE
                GROUP BY module_name, doc_name, COALESCE(metadata->>'knowledge_tier', 'PRODUCT'),
                         COALESCE(metadata->>'industry', ''), COALESCE(metadata->>'project_year', '')
                ORDER BY module_name, doc_name;
                """
            )
            rows = cur.fetchall()

    return [
        {
            "Phân hệ": r[0],
            "Tên tài liệu": r[1],
            "Tầng tri thức": r[2],
            "Lĩnh vực": r[3],
            "Năm dự án": r[4],
            "Loại tài liệu": r[5],
            "Phiên bản": r[6],
            "Số đoạn tri thức (chunks)": r[7],
            "Fingerprint nguồn": r[8],
        }
        for r in rows
    ]


def get_kb_document_chunks(
    module_name: str,
    doc_name: str,
    knowledge_tier: str,
    industry: str,
    project_year: str,
) -> List[Dict[str, Any]]:
    """Lấy nội dung các đoạn tri thức thuộc đúng một tài liệu trong kho."""
    _ensure_knowledge_version_schema()
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT section_ref, content, source_page, source_sheet, source_sha256
                FROM knowledge_chunks
                WHERE is_active = TRUE AND module_name = %s AND doc_name = %s
                  AND COALESCE(metadata->>'knowledge_tier', 'PRODUCT') = %s
                  AND COALESCE(metadata->>'industry', '') = %s
                  AND COALESCE(metadata->>'project_year', '') = %s
                ORDER BY id;
                """,
                (module_name, doc_name, knowledge_tier, industry, project_year),
            )
            rows = cur.fetchall()

    return [
        {
            "Mục": row[0] or "",
            "Nội dung": row[1],
            "Trang": row[2],
            "Sheet": row[3] or "",
            "SHA-256 nguồn": row[4] or "",
        }
        for row in rows
    ]


def list_kb_document_versions(
    module_name: str,
    doc_name: str,
    knowledge_tier: str,
    industry: str,
    project_year: str,
) -> List[Dict[str, Any]]:
    _ensure_knowledge_version_schema()
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT source_sha256, doc_type, version_label, chunk_count,
                       status, created_at, activated_at
                FROM knowledge_document_versions
                WHERE module_name = %s AND doc_name = %s
                  AND knowledge_tier = %s AND industry = %s
                  AND project_year = %s
                ORDER BY created_at DESC, version_id DESC;
                """,
                (module_name, doc_name, knowledge_tier, industry, project_year),
            )
            rows = cur.fetchall()
    return [
        {
            "SHA-256": row[0],
            "Loại tài liệu": row[1],
            "Phiên bản": row[2],
            "Số đoạn": row[3],
            "Trạng thái": row[4],
            "Ngày nạp": row[5],
            "Ngày kích hoạt": row[6],
        }
        for row in rows
    ]


def activate_kb_document_version(
    module_name: str,
    doc_name: str,
    knowledge_tier: str,
    industry: str,
    project_year: str,
    source_sha256: str,
) -> None:
    _ensure_knowledge_version_schema()
    scope_values = (module_name, doc_name, knowledge_tier, industry, project_year)
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT pg_advisory_lock(hashtext(%s), hashtext(%s));",
                (f"{module_name}:{doc_name}", "|".join(scope_values[2:])),
            )
            cur.execute(
                """
                SELECT chunk_count, status
                FROM knowledge_document_versions
                WHERE module_name = %s AND doc_name = %s
                  AND knowledge_tier = %s AND industry = %s
                  AND project_year = %s AND source_sha256 = %s
                FOR UPDATE;
                """,
                (*scope_values, source_sha256),
            )
            version_row = cur.fetchone()
            if not version_row:
                raise ValueError("Không tìm thấy phiên bản tri thức đã chọn.")
            if version_row[1] == "STAGING":
                raise ValueError("Phiên bản này chưa nạp hoàn tất nên không thể kích hoạt.")

            cur.execute(
                """
                SELECT COUNT(*) FROM knowledge_chunks
                WHERE module_name = %s AND doc_name = %s
                  AND COALESCE(metadata->>'knowledge_tier', 'PRODUCT') = %s
                  AND COALESCE(metadata->>'industry', '') = %s
                  AND COALESCE(metadata->>'project_year', '') = %s
                  AND source_sha256 = %s;
                """,
                (*scope_values, source_sha256),
            )
            if cur.fetchone()[0] != version_row[0]:
                raise ValueError("Phiên bản tri thức không đầy đủ; không thể kích hoạt.")

            cur.execute(
                """
                UPDATE knowledge_chunks SET is_active = (source_sha256 = %s)
                WHERE module_name = %s AND doc_name = %s
                  AND COALESCE(metadata->>'knowledge_tier', 'PRODUCT') = %s
                  AND COALESCE(metadata->>'industry', '') = %s
                  AND COALESCE(metadata->>'project_year', '') = %s;
                """,
                (source_sha256, *scope_values),
            )
            cur.execute(
                """
                UPDATE knowledge_document_versions
                SET status = 'INACTIVE'
                WHERE module_name = %s AND doc_name = %s
                  AND knowledge_tier = %s AND industry = %s
                  AND project_year = %s AND status = 'ACTIVE';
                """,
                scope_values,
            )
            cur.execute(
                """
                UPDATE knowledge_document_versions
                SET status = 'ACTIVE', activated_at = CURRENT_TIMESTAMP
                WHERE module_name = %s AND doc_name = %s
                  AND knowledge_tier = %s AND industry = %s
                  AND project_year = %s AND source_sha256 = %s;
                """,
                (*scope_values, source_sha256),
            )


def delete_kb_document(
    module_name: str,
    doc_name: str,
    knowledge_tier: Optional[str] = None,
    industry: Optional[str] = None,
    project_year: Optional[str] = None,
) -> None:
    """Xóa toàn bộ chunks của một tài liệu thuộc phân hệ chỉ định khỏi knowledge_chunks."""
    _ensure_knowledge_version_schema()
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM knowledge_chunks WHERE module_name = %s AND doc_name = %s "
                "AND (%s::text IS NULL OR COALESCE(metadata->>'knowledge_tier', 'PRODUCT') = %s::text) "
                "AND (%s::text IS NULL OR COALESCE(metadata->>'industry', '') = %s::text) "
                "AND (%s::text IS NULL OR COALESCE(metadata->>'project_year', '') = %s::text);",
                (
                    module_name, doc_name,
                    knowledge_tier, knowledge_tier,
                    industry, industry,
                    project_year, project_year,
                ),
            )
            cur.execute(
                """
                DELETE FROM knowledge_document_versions
                WHERE module_name = %s AND doc_name = %s
                  AND (%s::text IS NULL OR knowledge_tier = %s::text)
                  AND (%s::text IS NULL OR industry = %s::text)
                  AND (%s::text IS NULL OR project_year = %s::text);
                """,
                (
                    module_name,
                    doc_name,
                    knowledge_tier,
                    knowledge_tier,
                    industry,
                    industry,
                    project_year,
                    project_year,
                ),
            )
        conn.commit()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Nạp tài liệu SRS/HSMT vào Knowledge Base")
    parser.add_argument("--file", required=True, help="Đường dẫn tới file PDF hoặc DOCX")
    parser.add_argument("--module", required=True, help="Tên phân hệ sản phẩm (VD: ERP_Core, HRM, CRM)")
    parser.add_argument("--type", default="SRS", help="Loại tài liệu: SRS, PROPOSAL, ARCHITECTURE")
    parser.add_argument("--version", default="1.0", help="Phiên bản tài liệu")

    args = parser.parse_args()
    ingest_document(
        file_path=args.file,
        module_name=args.module,
        doc_type=args.type,
        version=args.version,
    )