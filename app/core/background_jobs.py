import json
import os
import threading
import time
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any, Dict, Optional
from uuid import uuid4

import psycopg
from psycopg.rows import dict_row
from dotenv import load_dotenv

load_dotenv()

CONN_STR = os.getenv("LANGGRAPH_CHECKPOINT_DB") or os.getenv(
    "DATABASE_URL", ""
).replace("postgresql+psycopg://", "postgresql://")
JOB_STALE_SECONDS = max(30, int(os.getenv("PRESALES_JOB_STALE_SECONDS", "120")))
WORKER_ID = f"{os.getenv('HOSTNAME', 'streamlit')}:{os.getpid()}:{uuid4().hex[:8]}"
TERMINAL_STATES = {"COMPLETED", "FAILED", "STOPPED", "INTERRUPTED"}
_recovery_lock = threading.Lock()
_last_recovery = 0.0


@lru_cache(maxsize=1)
def _ensure_background_job_schema() -> None:
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS background_jobs (
                    job_id TEXT PRIMARY KEY,
                    job_type VARCHAR(32) NOT NULL
                        CHECK (job_type IN ('ANALYSIS', 'KNOWLEDGE_INGEST')),
                    status VARCHAR(16) NOT NULL
                        CHECK (status IN (
                            'QUEUED', 'RUNNING', 'COMPLETED', 'FAILED',
                            'STOPPED', 'INTERRUPTED'
                        )),
                    status_text TEXT NOT NULL DEFAULT '',
                    progress_current INTEGER NOT NULL DEFAULT 0,
                    progress_total INTEGER NOT NULL DEFAULT 0,
                    completed_files JSONB NOT NULL DEFAULT '[]'::jsonb,
                    error_message TEXT,
                    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
                    cancel_requested BOOLEAN NOT NULL DEFAULT FALSE,
                    worker_id TEXT,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    heartbeat_at TIMESTAMPTZ,
                    finished_at TIMESTAMPTZ
                );
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_background_jobs_status_heartbeat
                ON background_jobs (status, heartbeat_at);
                """
            )


def create_background_job(
    *,
    job_id: str,
    job_type: str,
    payload: Dict[str, Any],
    status_text: str,
) -> None:
    _ensure_background_job_schema()
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO background_jobs (
                    job_id, job_type, status, status_text, payload, worker_id,
                    heartbeat_at
                )
                VALUES (%s, %s, 'RUNNING', %s, %s::jsonb, %s, CURRENT_TIMESTAMP);
                """,
                (
                    job_id,
                    job_type,
                    status_text,
                    json.dumps(payload, ensure_ascii=False, default=str),
                    WORKER_ID,
                ),
            )


def update_background_job(
    job_id: str,
    *,
    status: Optional[str] = None,
    status_text: Optional[str] = None,
    progress_current: Optional[int] = None,
    progress_total: Optional[int] = None,
    completed_files: Optional[list] = None,
    error_message: Optional[str] = None,
) -> None:
    _ensure_background_job_schema()
    if status is not None and status not in {
        "QUEUED", "RUNNING", "COMPLETED", "FAILED", "STOPPED", "INTERRUPTED"
    }:
        raise ValueError(f"Trạng thái job không hợp lệ: {status}")
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE background_jobs
                SET status = COALESCE(%s, status),
                    status_text = COALESCE(%s, status_text),
                    progress_current = COALESCE(%s, progress_current),
                    progress_total = COALESCE(%s, progress_total),
                    completed_files = COALESCE(%s::jsonb, completed_files),
                    error_message = COALESCE(%s, error_message),
                    updated_at = CURRENT_TIMESTAMP,
                    heartbeat_at = CURRENT_TIMESTAMP,
                    finished_at = CASE
                        WHEN %s THEN CURRENT_TIMESTAMP
                        WHEN %s THEN NULL
                        ELSE finished_at
                    END
                WHERE job_id = %s AND worker_id = %s;
                """,
                (
                    status,
                    status_text,
                    progress_current,
                    progress_total,
                    json.dumps(completed_files, ensure_ascii=False)
                    if completed_files is not None
                    else None,
                    error_message,
                    status in TERMINAL_STATES if status is not None else False,
                    status == "RUNNING" if status is not None else False,
                    job_id,
                    WORKER_ID,
                ),
            )


def heartbeat_background_job(job_id: str) -> bool:
    _ensure_background_job_schema()
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE background_jobs
                SET updated_at = CURRENT_TIMESTAMP,
                    heartbeat_at = CURRENT_TIMESTAMP
                WHERE job_id = %s AND worker_id = %s
                  AND status = 'RUNNING'
                RETURNING cancel_requested;
                """,
                (job_id, WORKER_ID),
            )
            row = cur.fetchone()
            return bool(row and row[0])


def request_background_job_stop(job_id: str) -> None:
    _ensure_background_job_schema()
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE background_jobs
                SET cancel_requested = TRUE,
                    status_text = 'Đang dừng theo yêu cầu...',
                    updated_at = CURRENT_TIMESTAMP
                WHERE job_id = %s AND status = 'RUNNING';
                """,
                (job_id,),
            )


def _recover_stale_jobs() -> None:
    global _last_recovery
    with _recovery_lock:
        now = time.monotonic()
        if now - _last_recovery < 30:
            return
        _last_recovery = now
    _ensure_background_job_schema()
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE background_jobs
                SET status = 'INTERRUPTED',
                    status_text = 'Worker đã dừng; có thể tiếp tục từ ứng dụng.',
                    finished_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                WHERE status = 'RUNNING'
                  AND COALESCE(heartbeat_at, created_at)
                      < CURRENT_TIMESTAMP - (%s * INTERVAL '1 second');
                """,
                (JOB_STALE_SECONDS,),
            )


def get_background_job(job_id: str) -> Optional[Dict[str, Any]]:
    _recover_stale_jobs()
    with psycopg.connect(CONN_STR, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM background_jobs WHERE job_id = %s;",
                (job_id,),
            )
            row = cur.fetchone()
            return dict(row) if row else None


def list_recent_background_jobs(limit: int = 50) -> list:
    _recover_stale_jobs()
    with psycopg.connect(CONN_STR, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT job_id, job_type, status, status_text, progress_current,
                       progress_total, completed_files, error_message, created_at,
                       updated_at, finished_at
                FROM background_jobs
                ORDER BY created_at DESC
                LIMIT %s;
                """,
                (max(1, min(limit, 200)),),
            )
            return [dict(row) for row in cur.fetchall()]


def job_start_timestamp(job: Dict[str, Any]) -> float:
    created_at = job["created_at"]
    if isinstance(created_at, datetime):
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        return created_at.timestamp()
    return datetime.now(timezone.utc).timestamp()
