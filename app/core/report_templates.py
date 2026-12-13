import hashlib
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

_TEMPLATE_COLUMNS = """
template_id, template_type, template_name, version, file_name, file_path,
file_sha256, is_default, is_builtin, is_active, created_at
"""


def _row_to_template(row) -> Dict[str, Any]:
    return {
        "template_id": row[0],
        "template_type": row[1],
        "template_name": row[2],
        "version": row[3],
        "file_name": row[4],
        "file_path": row[5],
        "file_sha256": row[6],
        "is_default": row[7],
        "is_builtin": row[8],
        "is_active": row[9],
        "created_at": row[10],
    }


@lru_cache(maxsize=1)
def _ensure_template_schema() -> None:
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS report_templates (
                    template_id SERIAL PRIMARY KEY,
                    template_type VARCHAR(16) NOT NULL
                        CHECK (template_type IN ('EXCEL', 'PROPOSAL')),
                    template_name VARCHAR(255) NOT NULL,
                    version VARCHAR(64) NOT NULL,
                    file_name VARCHAR(255),
                    file_path TEXT,
                    file_sha256 VARCHAR(64),
                    is_default BOOLEAN NOT NULL DEFAULT FALSE,
                    is_builtin BOOLEAN NOT NULL DEFAULT FALSE,
                    is_active BOOLEAN NOT NULL DEFAULT TRUE,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE (template_type, template_name, version)
                );
                """
            )
            cur.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS uq_report_templates_default
                ON report_templates (template_type)
                WHERE is_default AND is_active;
                """
            )
            cur.execute("LOCK TABLE report_templates IN EXCLUSIVE MODE;")

            for template_type in ("EXCEL", "PROPOSAL"):
                cur.execute(
                    """
                    SELECT template_id
                    FROM report_templates
                    WHERE template_type = %s AND is_default AND is_active
                    LIMIT 1;
                    """,
                    (template_type,),
                )
                if cur.fetchone():
                    continue

                legacy_path = (
                    os.getenv("PRESALES_PROPOSAL_TEMPLATE", "").strip()
                    if template_type == "PROPOSAL"
                    else ""
                )
                legacy_file = Path(legacy_path) if legacy_path else None
                if legacy_file and legacy_file.is_file():
                    file_bytes = legacy_file.read_bytes()
                    cur.execute(
                        """
                        INSERT INTO report_templates (
                            template_type, template_name, version, file_name,
                            file_path, file_sha256, is_default
                        )
                        VALUES ('PROPOSAL', 'Mẫu từ cấu hình môi trường', 'legacy', %s, %s, %s, TRUE)
                        ON CONFLICT (template_type, template_name, version)
                        DO UPDATE SET is_default = TRUE, is_active = TRUE;
                        """,
                        (
                            legacy_file.name,
                            str(legacy_file.resolve()),
                            hashlib.sha256(file_bytes).hexdigest(),
                        ),
                    )
                else:
                    cur.execute(
                        """
                        INSERT INTO report_templates (
                            template_type, template_name, version,
                            is_default, is_builtin
                        )
                        VALUES (%s, 'Mẫu hệ thống', '1.0', TRUE, TRUE)
                        ON CONFLICT (template_type, template_name, version)
                        DO UPDATE SET is_default = TRUE, is_active = TRUE;
                        """,
                        (template_type,),
                    )


def list_report_templates(template_type: Optional[str] = None) -> List[Dict[str, Any]]:
    _ensure_template_schema()
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {_TEMPLATE_COLUMNS}
                FROM report_templates
                WHERE is_active
                  AND (%s::text IS NULL OR template_type = %s::text)
                ORDER BY template_type, template_name, created_at DESC, version DESC;
                """,
                (template_type, template_type),
            )
            rows = cur.fetchall()
    return [_row_to_template(row) for row in rows]


def get_report_template(template_id: Optional[int]) -> Optional[Dict[str, Any]]:
    _ensure_template_schema()
    if template_id is None:
        return None
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {_TEMPLATE_COLUMNS}
                FROM report_templates
                WHERE template_id = %s AND is_active;
                """,
                (template_id,),
            )
            row = cur.fetchone()
    return _row_to_template(row) if row else None


def get_default_report_template(template_type: str) -> Dict[str, Any]:
    if template_type not in {"EXCEL", "PROPOSAL"}:
        raise ValueError(f"Loại mẫu không hợp lệ: {template_type}")
    _ensure_template_schema()
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {_TEMPLATE_COLUMNS}
                FROM report_templates
                WHERE template_type = %s AND is_default AND is_active;
                """,
                (template_type,),
            )
            row = cur.fetchone()
    if not row:
        raise RuntimeError(f"Chưa cấu hình mẫu mặc định cho loại {template_type}.")
    return _row_to_template(row)


def add_report_template(
    *,
    template_type: str,
    template_name: str,
    version: str,
    file_name: str,
    file_path: str,
    file_sha256: str,
    make_default: bool,
) -> int:
    if template_type not in {"EXCEL", "PROPOSAL"}:
        raise ValueError(f"Loại mẫu không hợp lệ: {template_type}")
    if not template_name.strip() or len(template_name.strip()) > 255:
        raise ValueError("Tên mẫu phải có từ 1 đến 255 ký tự.")
    if not version.strip() or len(version.strip()) > 64:
        raise ValueError("Phiên bản phải có từ 1 đến 64 ký tự.")

    _ensure_template_schema()
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            if make_default:
                cur.execute(
                    """
                    UPDATE report_templates
                    SET is_default = FALSE
                    WHERE template_type = %s AND is_default;
                    """,
                    (template_type,),
                )
            cur.execute(
                """
                INSERT INTO report_templates (
                    template_type, template_name, version, file_name,
                    file_path, file_sha256, is_default, is_builtin, is_active
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, FALSE, TRUE)
                RETURNING template_id;
                """,
                (
                    template_type,
                    template_name.strip(),
                    version.strip(),
                    file_name,
                    file_path,
                    file_sha256,
                    make_default,
                ),
            )
            row = cur.fetchone()
    return row[0]


def set_default_report_template(template_id: int) -> None:
    _ensure_template_schema()
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT template_type
                FROM report_templates
                WHERE template_id = %s AND is_active;
                """,
                (template_id,),
            )
            row = cur.fetchone()
            if not row:
                raise ValueError("Không tìm thấy mẫu đang hoạt động.")
            template_type = row[0]
            cur.execute(
                """
                UPDATE report_templates
                SET is_default = FALSE
                WHERE template_type = %s AND is_default;
                """,
                (template_type,),
            )
            cur.execute(
                """
                UPDATE report_templates
                SET is_default = TRUE
                WHERE template_id = %s;
                """,
                (template_id,),
            )
