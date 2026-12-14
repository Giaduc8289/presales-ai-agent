from decimal import Decimal

import pytest

from app.core.auth import AuthenticatedUser, user_from_oidc_claims
from app.core.pricing_admin import _normalize_edit, _values_differ


def test_oidc_claim_maps_external_roles_and_ignores_unknown_values(monkeypatch):
    monkeypatch.setenv("PRESALES_OIDC_ROLE_CLAIM", "groups")
    monkeypatch.setenv(
        "PRESALES_OIDC_ROLE_MAP_JSON",
        '{"sales-team":"analyst","finance-approvers":"approver"}',
    )

    user = user_from_oidc_claims({
        "sub": "user-123",
        "email": "user@example.com",
        "groups": ["Sales-Team", "unknown-group"],
    })

    assert user.subject == "user-123"
    assert user.roles == frozenset({"analyst"})
    assert user.has_permission("analysis:run")
    assert not user.has_permission("pricing:approve")


def test_oidc_rejects_malformed_role_mapping(monkeypatch):
    monkeypatch.setenv("PRESALES_OIDC_ROLE_MAP_JSON", "not-json")

    with pytest.raises(ValueError, match="JSON hợp lệ"):
        user_from_oidc_claims({"sub": "user-123"})


def test_normalized_pricing_compares_database_decimal_without_false_changes():
    assert not _values_differ("unit_price", Decimal("12.00"), 12.0)
    normalized = _normalize_edit(
        {
            "item_code": "INFRA_TEST",
            "category": "INFRA",
            "item_name": "Test node",
            "unit": "VM",
            "unit_price": 12,
            "sizing_rule": '{"min_nodes": 2}',
        }
    )
    assert not _values_differ("sizing_rule", {"min_nodes": 2}, normalized["sizing_rule"])


def test_pricing_edit_rejects_invalid_sizing_rules_and_precision():
    row = {
        "item_code": "INFRA_TEST",
        "category": "INFRA",
        "item_name": "Test node",
        "unit": "VM",
        "unit_price": 12.345,
        "sizing_rule": "{}",
    }

    with pytest.raises(ValueError, match="hai chữ số thập phân"):
        _normalize_edit(row)

    with pytest.raises(ValueError, match="JSON object"):
        _normalize_edit({**row, "unit_price": 12.34, "sizing_rule": "[]"})


def test_pricing_roles_separate_edit_and_approval():
    pricing_editor = AuthenticatedUser(
        subject="editor",
        email="editor@example.com",
        name="Editor",
        roles=frozenset({"pricing_manager"}),
    )
    approver = AuthenticatedUser(
        subject="approver",
        email="approver@example.com",
        name="Approver",
        roles=frozenset({"approver"}),
    )

    assert pricing_editor.has_permission("pricing:edit")
    assert not pricing_editor.has_permission("pricing:approve")
    assert approver.has_permission("pricing:approve")
    assert not approver.has_permission("pricing:edit")
