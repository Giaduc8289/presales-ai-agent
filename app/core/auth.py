import json
import os
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, Iterable


ROLE_PERMISSIONS = {
    "admin": frozenset({"*"}),
    "analyst": frozenset({
        "analysis:run",
        "analysis:edit",
        "knowledge:ingest",
        "knowledge:read",
        "history:read",
        "templates:read",
        "pricing:read",
    }),
    "approver": frozenset({
        "analysis:edit",
        "analysis:approve",
        "pricing:approve",
        "knowledge:read",
        "history:read",
        "templates:read",
        "pricing:read",
    }),
    "pricing_manager": frozenset({"pricing:read", "pricing:edit", "knowledge:read"}),
    "knowledge_manager": frozenset({
        "knowledge:read",
        "knowledge:ingest",
        "knowledge:delete",
    }),
}


@dataclass(frozen=True)
class AuthenticatedUser:
    subject: str
    email: str
    name: str
    roles: FrozenSet[str]

    def has_permission(self, permission: str) -> bool:
        return any(
            "*" in ROLE_PERMISSIONS.get(role, frozenset())
            or permission in ROLE_PERMISSIONS.get(role, frozenset())
            for role in self.roles
        )


def _claim_values(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        return (part.strip() for part in value.split(",") if part.strip())
    if isinstance(value, (list, tuple, set)):
        return (str(part).strip() for part in value if str(part).strip())
    return ()


def user_from_oidc_claims(claims: Dict[str, Any]) -> AuthenticatedUser:
    subject = str(
        claims.get("sub")
        or claims.get("email")
        or claims.get("preferred_username")
        or ""
    ).strip()
    if not subject:
        raise ValueError("OIDC không trả về sub, email hoặc preferred_username.")

    role_claim = os.getenv("PRESALES_OIDC_ROLE_CLAIM", "presales_roles").strip()
    try:
        role_mapping = json.loads(
            os.getenv(
                "PRESALES_OIDC_ROLE_MAP_JSON",
                '{"admin":"admin","analyst":"analyst","approver":"approver",'
                '"pricing_manager":"pricing_manager",'
                '"knowledge_manager":"knowledge_manager"}',
            )
        )
    except json.JSONDecodeError as exc:
        raise ValueError("PRESALES_OIDC_ROLE_MAP_JSON phải là JSON hợp lệ.") from exc
    if not isinstance(role_mapping, dict):
        raise ValueError("PRESALES_OIDC_ROLE_MAP_JSON phải là một object JSON.")

    normalized_mapping = {
        str(claim_value).strip().casefold(): str(role).strip().casefold()
        for claim_value, role in role_mapping.items()
        if str(role).strip().casefold() in ROLE_PERMISSIONS
    }
    roles = frozenset(
        normalized_mapping[claim_value.casefold()]
        for claim_value in _claim_values(claims.get(role_claim))
        if claim_value.casefold() in normalized_mapping
    )
    return AuthenticatedUser(
        subject=subject,
        email=str(claims.get("email") or "").strip(),
        name=str(claims.get("name") or claims.get("preferred_username") or subject).strip(),
        roles=roles,
    )
