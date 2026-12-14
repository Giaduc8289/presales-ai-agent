import json
import os
from functools import lru_cache
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Iterable, List

import psycopg
from psycopg.rows import dict_row
from dotenv import load_dotenv

from app.core.audit import _ensure_audit_schema, insert_audit_event
from app.core.auth import AuthenticatedUser

load_dotenv()

CONN_STR = os.getenv("LANGGRAPH_CHECKPOINT_DB") or os.getenv(
    "DATABASE_URL", ""
).replace("postgresql+psycopg://", "postgresql://")

_EDITABLE_FIELDS = (
    "category",
    "item_name",
    "unit",
    "unit_price",
    "sizing_rule",
)


@lru_cache(maxsize=1)
def _ensure_pricing_admin_schema() -> None:
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                ALTER TABLE pricing_norms
                ADD COLUMN IF NOT EXISTS version INTEGER NOT NULL DEFAULT 1;
                """
            )
            cur.execute(
                """
                ALTER TABLE pricing_norms
                ADD COLUMN IF NOT EXISTS updated_by TEXT;
                """
            )
            cur.execute(
                """
                ALTER TABLE pricing_norms
                ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ
                NOT NULL DEFAULT CURRENT_TIMESTAMP;
                """
            )
            cur.execute(
                """
                ALTER TABLE pricing_norms
                ADD COLUMN IF NOT EXISTS approved_by TEXT;
                """
            )
            cur.execute(
                """
                ALTER TABLE pricing_norms
                ADD COLUMN IF NOT EXISTS approved_at TIMESTAMPTZ;
                """
            )
            cur.execute(
                """
                ALTER TABLE pricing_norms
                ADD COLUMN IF NOT EXISTS is_approved BOOLEAN NOT NULL DEFAULT FALSE;
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS pricing_norm_versions (
                    version_id BIGSERIAL PRIMARY KEY,
                    item_code VARCHAR(50) NOT NULL,
                    version INTEGER NOT NULL,
                    category VARCHAR(50) NOT NULL,
                    item_name VARCHAR(255) NOT NULL,
                    unit VARCHAR(50) NOT NULL,
                    unit_price NUMERIC(18, 2) NOT NULL,
                    sizing_rule JSONB NOT NULL DEFAULT '{}'::jsonb,
                    status VARCHAR(16) NOT NULL
                        CHECK (status IN ('DRAFT', 'APPROVED', 'SUPERSEDED')),
                    changed_by TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    approved_by TEXT,
                    approved_at TIMESTAMPTZ,
                    UNIQUE (item_code, version)
                );
                """
            )
            cur.execute(
                """
                ALTER TABLE pricing_norm_versions
                DROP CONSTRAINT IF EXISTS pricing_norm_versions_status_check;
                """
            )
            cur.execute(
                """
                ALTER TABLE pricing_norm_versions
                ADD CONSTRAINT pricing_norm_versions_status_check
                CHECK (status IN ('DRAFT', 'APPROVED', 'SUPERSEDED'));
                """
            )
            cur.execute(
                """
                INSERT INTO pricing_norm_versions (
                    item_code, version, category, item_name, unit, unit_price,
                    sizing_rule, status, changed_by, approved_by, approved_at
                )
                SELECT item_code, version, category, item_name, unit, unit_price,
                       COALESCE(sizing_rule, '{}'::jsonb),
                       CASE WHEN is_approved THEN 'APPROVED' ELSE 'DRAFT' END,
                       COALESCE(updated_by, 'legacy'),
                       approved_by, approved_at
                FROM pricing_norms
                ON CONFLICT (item_code, version) DO NOTHING;
                """
            )


def _actor_id(actor: AuthenticatedUser) -> str:
    return actor.email or actor.subject


def _normalize_edit(row: Dict[str, Any]) -> Dict[str, Any]:
    try:
        sizing_rule = row.get("sizing_rule", {})
        if isinstance(sizing_rule, str):
            sizing_rule = json.loads(sizing_rule or "{}")
        if not isinstance(sizing_rule, dict):
            raise ValueError("Sizing rule phải là JSON object.")
        json.dumps(sizing_rule, ensure_ascii=False, allow_nan=False)
        unit_price = Decimal(str(row["unit_price"]))
        if not unit_price.is_finite():
            raise ValueError("Đơn giá phải là số hữu hạn.")
        if unit_price.as_tuple().exponent < -2:
            raise ValueError("Đơn giá chỉ được có tối đa hai chữ số thập phân.")

        normalized = {
            "item_code": str(row["item_code"]).strip(),
            "category": str(row["category"]).strip(),
            "item_name": str(row["item_name"]).strip(),
            "unit": str(row["unit"]).strip(),
            "unit_price": unit_price,
            "sizing_rule": sizing_rule,
        }
    except (KeyError, TypeError, ValueError, InvalidOperation, json.JSONDecodeError) as exc:
        raise ValueError(f"Dữ liệu định mức không hợp lệ: {exc}") from exc

    if not normalized["item_code"]:
        raise ValueError("Mã định mức không được để trống.")
    if len(normalized["item_code"]) > 50 or len(normalized["category"]) > 50:
        raise ValueError("Mã định mức và nhóm tối đa 50 ký tự.")
    if len(normalized["item_name"]) > 255 or len(normalized["unit"]) > 50:
        raise ValueError("Tên định mức tối đa 255 ký tự, đơn vị tối đa 50 ký tự.")
    if not normalized["category"] or not normalized["item_name"] or not normalized["unit"]:
        raise ValueError(f"{normalized['item_code']}: nhóm, tên và đơn vị là bắt buộc.")
    if normalized["unit_price"] < 0:
        raise ValueError(f"{normalized['item_code']}: đơn giá không được âm.")
    return normalized


def list_pricing_norms() -> List[Dict[str, Any]]:
    _ensure_pricing_admin_schema()
    with psycopg.connect(CONN_STR, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT item_code, category, item_name, unit, unit_price,
                       sizing_rule, is_approved, version, updated_by,
                       updated_at, approved_by, approved_at
                FROM pricing_norms
                ORDER BY category, item_code;
                """
            )
            return [dict(row) for row in cur.fetchall()]


def save_pricing_norm_edits(
    rows: Iterable[Dict[str, Any]],
    actor: AuthenticatedUser,
) -> int:
    if not actor.has_permission("pricing:edit"):
        raise PermissionError("Tài khoản hiện tại không có quyền sửa định mức.")
    _ensure_pricing_admin_schema()
    _ensure_audit_schema()
    changed_count = 0
    with psycopg.connect(CONN_STR, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            for input_row in rows:
                edited = _normalize_edit(input_row)
                cur.execute(
                    "SELECT * FROM pricing_norms WHERE item_code = %s FOR UPDATE;",
                    (edited["item_code"],),
                )
                current = cur.fetchone()
                if not current:
                    raise ValueError(f"Không tìm thấy mã định mức {edited['item_code']}.")

                old = dict(current)
                try:
                    expected_version = int(input_row["version"])
                except (KeyError, TypeError, ValueError) as exc:
                    raise ValueError(
                        f"{edited['item_code']}: thiếu phiên bản gốc để kiểm tra xung đột."
                    ) from exc
                if expected_version != int(old["version"]):
                    raise ValueError(
                        f"{edited['item_code']}: định mức vừa được cập nhật bởi người khác. "
                        "Hãy tải lại bảng trước khi lưu."
                    )

                changed = any(
                    _values_differ(field, old[field], edited[field])
                    for field in _EDITABLE_FIELDS
                )
                if not changed:
                    continue

                next_version = int(old["version"]) + 1
                actor_id = _actor_id(actor)
                cur.execute(
                    """
                    UPDATE pricing_norm_versions
                    SET status = 'SUPERSEDED'
                    WHERE item_code = %s AND status = 'DRAFT';
                    """,
                    (edited["item_code"],),
                )
                cur.execute(
                    """
                    UPDATE pricing_norms
                    SET category = %s,
                        item_name = %s,
                        unit = %s,
                        unit_price = %s,
                        sizing_rule = %s::jsonb,
                        is_approved = FALSE,
                        version = %s,
                        updated_by = %s,
                        updated_at = CURRENT_TIMESTAMP,
                        approved_by = NULL,
                        approved_at = NULL
                    WHERE item_code = %s;
                    """,
                    (
                        edited["category"],
                        edited["item_name"],
                        edited["unit"],
                        edited["unit_price"],
                        json.dumps(edited["sizing_rule"], ensure_ascii=False),
                        next_version,
                        actor_id,
                        edited["item_code"],
                    ),
                )
                cur.execute(
                    """
                    INSERT INTO pricing_norm_versions (
                        item_code, version, category, item_name, unit,
                        unit_price, sizing_rule, status, changed_by
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, 'DRAFT', %s);
                    """,
                    (
                        edited["item_code"],
                        next_version,
                        edited["category"],
                        edited["item_name"],
                        edited["unit"],
                        edited["unit_price"],
                        json.dumps(edited["sizing_rule"], ensure_ascii=False),
                        actor_id,
                    ),
                )
                insert_audit_event(
                    cur,
                    actor=actor,
                    action="pricing.norm_updated",
                    resource_type="pricing_norm",
                    resource_id=edited["item_code"],
                    details={
                        "version": next_version,
                        "previous": old,
                        "current": edited,
                    },
                )
                changed_count += 1
    return changed_count


def _values_differ(field: str, old_value: Any, new_value: Any) -> bool:
    if field == "sizing_rule":
        return json.dumps(
            old_value, sort_keys=True, ensure_ascii=False
        ) != json.dumps(new_value, sort_keys=True, ensure_ascii=False)
    if field == "unit_price":
        return Decimal(str(old_value)) != Decimal(str(new_value))
    return str(old_value).strip() != str(new_value).strip()


def approve_pricing_norm(item_code: str, actor: AuthenticatedUser) -> bool:
    if not actor.has_permission("pricing:approve"):
        raise PermissionError("Tài khoản hiện tại không có quyền phê duyệt định mức.")
    _ensure_pricing_admin_schema()
    _ensure_audit_schema()
    with psycopg.connect(CONN_STR, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM pricing_norms WHERE item_code = %s FOR UPDATE;",
                (item_code,),
            )
            norm = cur.fetchone()
            if not norm:
                raise ValueError(f"Không tìm thấy mã định mức {item_code}.")
            if norm["is_approved"]:
                return False

            actor_id = _actor_id(actor)
            cur.execute(
                """
                UPDATE pricing_norms
                SET is_approved = TRUE,
                    approved_by = %s,
                    approved_at = CURRENT_TIMESTAMP
                WHERE item_code = %s;
                """,
                (actor_id, item_code),
            )
            cur.execute(
                """
                UPDATE pricing_norm_versions
                SET status = 'APPROVED',
                    approved_by = %s,
                    approved_at = CURRENT_TIMESTAMP
                WHERE item_code = %s AND version = %s;
                """,
                (actor_id, item_code, norm["version"]),
            )
            insert_audit_event(
                cur,
                actor=actor,
                action="pricing.norm_approved",
                resource_type="pricing_norm",
                resource_id=item_code,
                details={"version": norm["version"]},
            )
    return True


def list_pricing_norm_history(item_code: str) -> List[Dict[str, Any]]:
    _ensure_pricing_admin_schema()
    with psycopg.connect(CONN_STR, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT item_code, version, category, item_name, unit, unit_price,
                       sizing_rule, status, changed_by, created_at,
                       approved_by, approved_at
                FROM pricing_norm_versions
                WHERE item_code = %s
                ORDER BY version DESC;
                """,
                (item_code,),
            )
            return [dict(row) for row in cur.fetchall()]
