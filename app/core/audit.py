import json
import os
from functools import lru_cache
from typing import Any, Dict, Optional

import psycopg
from dotenv import load_dotenv

from app.core.auth import AuthenticatedUser

load_dotenv()

CONN_STR = os.getenv("LANGGRAPH_CHECKPOINT_DB") or os.getenv(
    "DATABASE_URL", ""
).replace("postgresql+psycopg://", "postgresql://")


@lru_cache(maxsize=1)
def _ensure_audit_schema() -> None:
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS audit_events (
                    event_id BIGSERIAL PRIMARY KEY,
                    actor_sub TEXT NOT NULL,
                    actor_email TEXT NOT NULL DEFAULT '',
                    actor_roles JSONB NOT NULL DEFAULT '[]'::jsonb,
                    action VARCHAR(100) NOT NULL,
                    resource_type VARCHAR(100) NOT NULL,
                    resource_id TEXT NOT NULL DEFAULT '',
                    details JSONB NOT NULL DEFAULT '{}'::jsonb,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_audit_events_resource
                ON audit_events (resource_type, resource_id, created_at DESC);
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_audit_events_actor
                ON audit_events (actor_sub, created_at DESC);
                """
            )


def record_audit_event(
    *,
    actor: AuthenticatedUser,
    action: str,
    resource_type: str,
    resource_id: str = "",
    details: Optional[Dict[str, Any]] = None,
) -> None:
    _ensure_audit_schema()
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            insert_audit_event(
                cur,
                actor=actor,
                action=action,
                resource_type=resource_type,
                resource_id=resource_id,
                details=details,
            )


def insert_audit_event(
    cursor,
    *,
    actor: AuthenticatedUser,
    action: str,
    resource_type: str,
    resource_id: str = "",
    details: Optional[Dict[str, Any]] = None,
) -> None:
    cursor.execute(
        """
        INSERT INTO audit_events (
            actor_sub, actor_email, actor_roles, action,
            resource_type, resource_id, details
        )
        VALUES (%s, %s, %s::jsonb, %s, %s, %s, %s::jsonb);
        """,
        (
            actor.subject,
            actor.email,
            json.dumps(sorted(actor.roles), ensure_ascii=False),
            action,
            resource_type,
            resource_id,
            json.dumps(details or {}, ensure_ascii=False, default=str),
        ),
    )


def list_audit_events(limit: int = 100):
    _ensure_audit_schema()
    with psycopg.connect(CONN_STR) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT actor_email, actor_roles, action, resource_type,
                       resource_id, details, created_at
                FROM audit_events
                ORDER BY created_at DESC
                LIMIT %s;
                """,
                (max(1, min(limit, 500)),),
            )
            return cur.fetchall()
