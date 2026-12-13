import os
import re
import time
import json
import math
import hashlib
import threading
import argparse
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

# Hỗ trợ xoay vòng nhiều API Key nếu khai báo GOOGLE_API_KEYS=key1,key2,... trong .env
_raw_keys = os.getenv("GOOGLE_API_KEYS") or os.getenv("GOOGLE_API_KEY", "")
API_KEYS = [k.strip() for k in _raw_keys.split(",") if k.strip()]
_key_index = 0
_key_lock = threading.Lock()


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
        return 0

    base_meta = {
        "doc_type": doc_type,
        "version": version,
        "source_file": doc_name,
    }
    if extra_metadata:
        base_meta.update(extra_metadata)

    with psycopg.connect(CONN_STR) as conn:
        register_vector(conn)
        with conn.cursor() as cur:
            cur.execute("ALTER TABLE knowledge_chunks ADD COLUMN IF NOT EXISTS content_hash VARCHAR(64);")
            cur.execute("ALTER TABLE knowledge_chunks ADD COLUMN IF NOT EXISTS source_sha256 VARCHAR(64);")
            cur.execute("ALTER TABLE knowledge_chunks ADD COLUMN IF NOT EXISTS source_page INTEGER;")
            cur.execute("ALTER TABLE knowledge_chunks ADD COLUMN IF NOT EXISTS source_sheet VARCHAR(255);")
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_knowledge_source_hash "
                "ON knowledge_chunks (module_name, doc_name, source_sha256);"
            )
            conn.commit()
            existing_sections = set()
            cur.execute(
                "SELECT DISTINCT source_sha256 FROM knowledge_chunks "
                "WHERE doc_name = %s AND module_name = %s "
                "AND COALESCE(metadata->>'knowledge_tier', 'PRODUCT') = %s "
                "AND COALESCE(metadata->>'industry', '') = %s "
                "AND COALESCE(metadata->>'project_year', '') = %s;",
                (
                    doc_name, module_name,
                    str(base_meta.get("knowledge_tier", "PRODUCT")),
                    str(base_meta.get("industry", "")),
                    str(base_meta.get("project_year", "")),
                ),
            )
            stored_source_hashes = {r[0] for r in cur.fetchall() if r[0]}

            source_changed = bool(stored_source_hashes) and source_sha256 not in stored_source_hashes
            if resume_existing and not source_changed:
                cur.execute(
                    "SELECT section_ref, content FROM knowledge_chunks WHERE doc_name = %s AND module_name = %s "
                    "AND COALESCE(metadata->>'knowledge_tier', 'PRODUCT') = %s "
                    "AND COALESCE(metadata->>'industry', '') = %s "
                    "AND COALESCE(metadata->>'project_year', '') = %s;",
                    (
                        doc_name, module_name,
                        str(base_meta.get("knowledge_tier", "PRODUCT")),
                        str(base_meta.get("industry", "")),
                        str(base_meta.get("project_year", "")),
                    ),
                )
                existing_sections = {(r[0], r[1]) for r in cur.fetchall()}
            else:
                cur.execute(
                    "DELETE FROM knowledge_chunks WHERE doc_name = %s AND module_name = %s "
                    "AND COALESCE(metadata->>'knowledge_tier', 'PRODUCT') = %s "
                    "AND COALESCE(metadata->>'industry', '') = %s "
                    "AND COALESCE(metadata->>'project_year', '') = %s;",
                    (
                        doc_name, module_name,
                        str(base_meta.get("knowledge_tier", "PRODUCT")),
                        str(base_meta.get("industry", "")),
                        str(base_meta.get("project_year", "")),
                    ),
                )
                conn.commit()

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

            if not pending_chunks:
                return total_chunks

            batches = _build_token_safe_batches(pending_chunks, max_chars_per_batch=16000)
            insert_sql = """
                INSERT INTO knowledge_chunks (
                    doc_name, module_name, section_ref, content, content_hash,
                    source_sha256, source_page, source_sheet, metadata, embedding
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s);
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

    print(f"✅ Hoàn tất nạp {saved_count} chunks của '{doc_name}' vào PostgreSQL!\n")
    return saved_count


def list_kb_documents() -> List[Dict[str, Any]]:
    """Thống kê toàn bộ tài liệu đã nạp trong bảng knowledge_chunks để hiển thị lên UI."""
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
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT section_ref, content, source_page, source_sheet, source_sha256
                FROM knowledge_chunks
                WHERE module_name = %s AND doc_name = %s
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


def delete_kb_document(
    module_name: str,
    doc_name: str,
    knowledge_tier: Optional[str] = None,
    industry: Optional[str] = None,
    project_year: Optional[str] = None,
) -> None:
    """Xóa toàn bộ chunks của một tài liệu thuộc phân hệ chỉ định khỏi knowledge_chunks."""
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