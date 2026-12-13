import hashlib
import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional

import psycopg
from dotenv import load_dotenv

load_dotenv()

CONN_STR = os.getenv("LANGGRAPH_CHECKPOINT_DB") or os.getenv(
    "DATABASE_URL", ""
).replace("postgresql+psycopg://", "postgresql://")

_PIPELINE_FILES = (
    "graph/nodes.py",
    "graph/schemas.py",
    "graph/state.py",
    "graph/workflow.py",
    "ingestion/parser_chunker.py",
    "tools/hybrid_search.py",
)


@lru_cache(maxsize=1)
def _ensure_cases_schema() -> None:
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS analysis_cases (
                    thread_id VARCHAR(128) PRIMARY KEY,
                    analysis_fingerprint VARCHAR(64) NOT NULL,
                    source_sha256 VARCHAR(64) NOT NULL,
                    source_name VARCHAR(255) NOT NULL,
                    source_path TEXT NOT NULL,
                    bid_name TEXT NOT NULL,
                    target_module VARCHAR(100),
                    industry TEXT NOT NULL DEFAULT '',
                    knowledge_revision VARCHAR(64) NOT NULL,
                    pricing_revision VARCHAR(64) NOT NULL,
                    status VARCHAR(32) NOT NULL,
                    error_message TEXT,
                    excel_path TEXT,
                    docx_path TEXT,
                    pricing_quote JSONB,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                """
            )
            cur.execute(
                "ALTER TABLE analysis_cases ADD COLUMN IF NOT EXISTS pricing_quote JSONB;"
            )
            cur.execute(
                "ALTER TABLE analysis_cases ADD COLUMN IF NOT EXISTS excel_template_id INTEGER;"
            )
            cur.execute(
                "ALTER TABLE analysis_cases ADD COLUMN IF NOT EXISTS proposal_template_id INTEGER;"
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_analysis_cases_source
                ON analysis_cases (source_sha256, updated_at DESC);
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_analysis_cases_fingerprint
                ON analysis_cases (analysis_fingerprint, updated_at DESC);
                """
            )


def _pipeline_revision() -> str:
    app_dir = Path(__file__).resolve().parents[1]
    digest = hashlib.sha256()
    for relative_path in _PIPELINE_FILES:
        path = app_dir / relative_path
        digest.update(relative_path.encode("utf-8"))
        digest.update(path.read_bytes())
    return digest.hexdigest()


def build_analysis_fingerprint(
    source_sha256: str,
    source_format: str,
    target_module: Optional[str],
    industry: str,
    knowledge_revision: str,
) -> str:
    configuration = {
        "source_sha256": source_sha256,
        "source_format": source_format.casefold(),
        "target_module": target_module or "All",
        "industry": industry.strip().casefold(),
        "extract_models": os.getenv(
            "PRESALES_EXTRACT_MODELS", "gemini-3.5-flash-lite"
        ).strip(),
        "reasoning_models": os.getenv(
            "PRESALES_REASONING_MODELS", "gemini-3.5-flash-lite"
        ).strip(),
        "min_rag_cosine_score": os.getenv("MIN_RAG_COSINE_SCORE", "0.25").strip(),
        "knowledge_revision": knowledge_revision,
        "pipeline_revision": _pipeline_revision(),
    }
    encoded = json.dumps(configuration, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def fingerprint_knowledge_documents(documents: List[Dict[str, Any]]) -> str:
    inventory = sorted(
        (
            row.get("Phân hệ", ""),
            row.get("Tên tài liệu", ""),
            row.get("Tầng tri thức", ""),
            row.get("Lĩnh vực", ""),
            row.get("Năm dự án", ""),
            row.get("Fingerprint nguồn", ""),
            row.get("Số đoạn tri thức (chunks)", 0),
        )
        for row in documents
    )
    return hashlib.sha256(
        json.dumps(inventory, ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def get_pricing_revision() -> str:
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT item_code, category, item_name, unit, unit_price::text,
                       sizing_rule::text, is_approved
                FROM pricing_norms
                ORDER BY item_code;
                """
            )
            rows = cur.fetchall()
    return hashlib.sha256(
        json.dumps(rows, ensure_ascii=False, default=str).encode("utf-8")
    ).hexdigest()


def register_analysis_case(
    *,
    thread_id: str,
    analysis_fingerprint: str,
    source_sha256: str,
    source_name: str,
    source_path: str,
    bid_name: str,
    target_module: Optional[str],
    industry: str,
    knowledge_revision: str,
    pricing_revision: str,
) -> None:
    _ensure_cases_schema()
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO analysis_cases (
                    thread_id, analysis_fingerprint, source_sha256, source_name,
                    source_path, bid_name, target_module, industry,
                    knowledge_revision, pricing_revision, status
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'running');
                """,
                (
                    thread_id,
                    analysis_fingerprint,
                    source_sha256,
                    source_name,
                    source_path,
                    bid_name,
                    target_module,
                    industry.strip(),
                    knowledge_revision,
                    pricing_revision,
                ),
            )


def _row_to_case(row) -> Dict[str, Any]:
    return {
        "thread_id": row[0],
        "analysis_fingerprint": row[1],
        "source_sha256": row[2],
        "source_name": row[3],
        "source_path": row[4],
        "bid_name": row[5],
        "target_module": row[6],
        "industry": row[7],
        "knowledge_revision": row[8],
        "pricing_revision": row[9],
        "status": row[10],
        "error_message": row[11],
        "excel_path": row[12],
        "docx_path": row[13],
        "pricing_quote": row[14],
        "excel_template_id": row[15],
        "proposal_template_id": row[16],
        "created_at": row[17],
        "updated_at": row[18],
    }


_CASE_COLUMNS = """
thread_id, analysis_fingerprint, source_sha256, source_name, source_path,
bid_name, target_module, industry, knowledge_revision, pricing_revision,
status, error_message, excel_path, docx_path, pricing_quote,
excel_template_id, proposal_template_id, created_at, updated_at
"""


def get_analysis_case(thread_id: str) -> Optional[Dict[str, Any]]:
    _ensure_cases_schema()
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_CASE_COLUMNS} FROM analysis_cases WHERE thread_id = %s;",
                (thread_id,),
            )
            row = cur.fetchone()
    return _row_to_case(row) if row else None


def find_analysis_cases(
    source_sha256: str,
    analysis_fingerprint: Optional[str] = None,
) -> List[Dict[str, Any]]:
    _ensure_cases_schema()
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {_CASE_COLUMNS}
                FROM analysis_cases
                WHERE source_sha256 = %s
                  AND (%s::text IS NULL OR analysis_fingerprint = %s::text)
                ORDER BY updated_at DESC
                LIMIT 20;
                """,
                (source_sha256, analysis_fingerprint, analysis_fingerprint),
            )
            rows = cur.fetchall()
    return [_row_to_case(row) for row in rows]


def list_recent_analysis_cases(limit: int = 30) -> List[Dict[str, Any]]:
    _ensure_cases_schema()
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {_CASE_COLUMNS}
                FROM analysis_cases
                ORDER BY updated_at DESC
                LIMIT %s;
                """,
                (limit,),
            )
            rows = cur.fetchall()
    return [_row_to_case(row) for row in rows]


def update_analysis_case_status(
    thread_id: str,
    status: str,
    error_message: Optional[str] = None,
) -> None:
    _ensure_cases_schema()
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE analysis_cases
                SET status = %s,
                    error_message = %s,
                    updated_at = CURRENT_TIMESTAMP
                WHERE thread_id = %s;
                """,
                (status, error_message, thread_id),
            )


def save_analysis_outputs(
    thread_id: str,
    excel_path: str,
    docx_path: str,
    pricing_revision: Optional[str],
    pricing_quote: Optional[Dict[str, Any]] = None,
    excel_template_id: Optional[int] = None,
    proposal_template_id: Optional[int] = None,
) -> None:
    _ensure_cases_schema()
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE analysis_cases
                SET status = 'approved',
                    error_message = NULL,
                    excel_path = %s,
                    docx_path = %s,
                    pricing_quote = COALESCE(%s::jsonb, pricing_quote),
                    pricing_revision = COALESCE(%s, pricing_revision),
                    excel_template_id = COALESCE(%s, excel_template_id),
                    proposal_template_id = COALESCE(%s, proposal_template_id),
                    updated_at = CURRENT_TIMESTAMP
                WHERE thread_id = %s;
                """,
                (
                    excel_path,
                    docx_path,
                    json.dumps(pricing_quote, ensure_ascii=False) if pricing_quote is not None else None,
                    pricing_revision,
                    excel_template_id,
                    proposal_template_id,
                    thread_id,
                ),
            )
