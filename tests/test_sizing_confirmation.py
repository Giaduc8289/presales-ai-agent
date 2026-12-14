from unittest.mock import MagicMock

from app.graph.nodes import _build_sizing_input
from app.graph.schemas import ProjectScaleMetrics
from app.tools import sizing_pricing


def test_missing_sizing_values_are_assumptions_and_not_confirmed():
    sizing = _build_sizing_input(ProjectScaleMetrics())

    assert sizing.total_users == 200
    assert sizing.ccu == 100
    assert sizing.storage_tb == 1
    assert sizing.include_hardware is True
    assert not sizing.sizing_confirmed
    assert len(sizing.assumptions) == 4


def test_confirmed_sizing_uses_user_reviewed_values():
    sizing = _build_sizing_input(
        ProjectScaleMetrics(
            total_users=420,
            ccu=110,
            storage_tb=2.5,
            include_hardware=False,
            sizing_confirmed=True,
        )
    )

    assert sizing.total_users == 420
    assert sizing.ccu == 110
    assert sizing.storage_tb == 2.5
    assert sizing.include_hardware is False
    assert sizing.sizing_confirmed
    assert not sizing.assumptions


def test_unconfirmed_sizing_keeps_quote_provisional(monkeypatch):
    norms = [
        {
            "item_code": code,
            "category": "TEST",
            "item_name": code,
            "unit": "unit",
            "unit_price": 100,
            "sizing_rule": rules,
            "is_approved": True,
        }
        for code, rules in (
            ("LIC_CORE_BASE", {"included_users": 200}),
            ("LIC_NAMED_USER", {}),
            ("INFRA_APP_NODE", {"max_ccu_per_node": 500, "min_nodes": 2}),
            ("INFRA_DB_CLUSTER", {"max_ccu_per_cluster": 3000}),
            ("INFRA_STORAGE_TB", {"backup_multiplier": 1.5}),
            ("MD_DEV_SENIOR", {}),
            ("MD_BA_QC", {"ratio_to_dev": 0.35}),
            ("MD_DEPLOY_TRAIN", {"base_days": 10}),
        )
    ]
    cursor = MagicMock()
    cursor.fetchall.return_value = norms
    connection = MagicMock()
    connection.__enter__.return_value = connection
    connection.cursor.return_value.__enter__.return_value = cursor
    monkeypatch.setattr(
        sizing_pricing.psycopg,
        "connect",
        lambda *args, **kwargs: connection,
    )

    estimate = sizing_pricing.calculate_project_sizing_and_pricing(
        _build_sizing_input(ProjectScaleMetrics())
    )

    assert estimate["pricing_status"] == "PROVISIONAL"
    assert any("chưa được người phụ trách xác nhận" in item for item in estimate["assumptions"])
