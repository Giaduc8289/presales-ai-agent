from unittest.mock import MagicMock

from app.core import analysis_cases, report_templates


def _mock_database(monkeypatch, fetchone=None):
    cursor = MagicMock()
    cursor.fetchone.return_value = fetchone
    connection = MagicMock()
    connection.__enter__.return_value = connection
    connection.cursor.return_value.__enter__.return_value = cursor
    monkeypatch.setattr(report_templates, "_ensure_template_schema", lambda: None)
    monkeypatch.setattr(report_templates.psycopg, "connect", lambda _connection_string: connection)
    return cursor


def test_adding_default_template_demotes_previous_default_before_insert(monkeypatch):
    cursor = _mock_database(monkeypatch, fetchone=(42,))

    template_id = report_templates.add_report_template(
        template_type="EXCEL",
        template_name="Báo cáo thương hiệu",
        version="2.0",
        file_name="report.xlsx",
        file_path="storage/report_templates/report.xlsx",
        file_sha256="sha256",
        make_default=True,
    )

    assert template_id == 42
    assert len(cursor.execute.call_args_list) == 2
    assert "SET is_default = FALSE" in cursor.execute.call_args_list[0].args[0]
    assert "INSERT INTO report_templates" in cursor.execute.call_args_list[1].args[0]


def test_saving_analysis_outputs_persists_template_version_ids(monkeypatch):
    cursor = MagicMock()
    connection = MagicMock()
    connection.__enter__.return_value = connection
    connection.cursor.return_value.__enter__.return_value = cursor
    monkeypatch.setattr(analysis_cases, "_ensure_cases_schema", lambda: None)
    monkeypatch.setattr(analysis_cases.psycopg, "connect", lambda _connection_string: connection)

    analysis_cases.save_analysis_outputs(
        thread_id="case-1",
        excel_path="report.xlsx",
        docx_path="proposal.docx",
        pricing_revision="pricing-v2",
        excel_template_id=17,
        proposal_template_id=29,
    )

    query, parameters = cursor.execute.call_args.args
    assert "excel_template_id = COALESCE(%s, excel_template_id)" in query
    assert "proposal_template_id = COALESCE(%s, proposal_template_id)" in query
    assert parameters[4:6] == (17, 29)
