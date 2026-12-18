from unittest.mock import MagicMock

import pytest

from app.ingestion import ingest_pipeline


def _mock_database_cursor(cursor):
    connection = MagicMock()
    connection.cursor.return_value.__enter__.return_value = cursor
    connection.__enter__.return_value = connection
    return connection


def test_list_knowledge_modules_returns_catalog_in_display_order(monkeypatch):
    cursor = MagicMock()
    cursor.fetchall.return_value = [("CRM",), ("DMS_Kho",)]
    connection = _mock_database_cursor(cursor)
    monkeypatch.setattr(ingest_pipeline, "_ensure_knowledge_version_schema", lambda: None)
    monkeypatch.setattr(ingest_pipeline.psycopg, "connect", lambda _connection_string: connection)

    assert ingest_pipeline.list_knowledge_modules() == ["CRM", "DMS_Kho"]
    cursor.execute.assert_called_once()


def test_add_knowledge_module_trims_and_persists_name(monkeypatch):
    cursor = MagicMock()
    cursor.fetchone.return_value = ("DMS_Kho",)
    connection = _mock_database_cursor(cursor)
    monkeypatch.setattr(ingest_pipeline, "_ensure_knowledge_version_schema", lambda: None)
    monkeypatch.setattr(ingest_pipeline.psycopg, "connect", lambda _connection_string: connection)

    assert ingest_pipeline.add_knowledge_module("  DMS_Kho  ") == ("DMS_Kho", True)
    assert cursor.execute.call_args.args[1] == ("DMS_Kho",)


def test_add_knowledge_module_reuses_existing_case_insensitive_name(monkeypatch):
    cursor = MagicMock()
    cursor.fetchone.side_effect = [None, ("CRM",)]
    connection = _mock_database_cursor(cursor)
    monkeypatch.setattr(ingest_pipeline, "_ensure_knowledge_version_schema", lambda: None)
    monkeypatch.setattr(ingest_pipeline.psycopg, "connect", lambda _connection_string: connection)

    assert ingest_pipeline.add_knowledge_module(" crm ") == ("CRM", False)
    assert len(cursor.execute.call_args_list) == 2


def test_add_knowledge_module_rejects_empty_name(monkeypatch):
    connect = MagicMock()
    monkeypatch.setattr(ingest_pipeline.psycopg, "connect", connect)

    with pytest.raises(ValueError, match="không được để trống"):
        ingest_pipeline.add_knowledge_module("  ")

    connect.assert_not_called()


def test_add_knowledge_module_rejects_name_over_database_limit(monkeypatch):
    connect = MagicMock()
    monkeypatch.setattr(ingest_pipeline.psycopg, "connect", connect)

    with pytest.raises(ValueError, match="100 ký tự"):
        ingest_pipeline.add_knowledge_module("x" * 101)

    connect.assert_not_called()


def test_get_kb_document_chunks_returns_content_for_selected_document(monkeypatch):
    row = ("3.2 Quy trình", "Nội dung đoạn tri thức", 8, "Sheet1", "source-hash")
    cursor = MagicMock()
    cursor.fetchall.return_value = [row]
    connection = MagicMock()
    connection.cursor.return_value.__enter__.return_value = cursor
    connection.__enter__.return_value = connection
    monkeypatch.setattr(ingest_pipeline, "_ensure_knowledge_version_schema", lambda: None)
    monkeypatch.setattr(ingest_pipeline.psycopg, "connect", MagicMock(return_value=connection))

    chunks = ingest_pipeline.get_kb_document_chunks(
        module_name="eOffice",
        doc_name="guide.docx",
        knowledge_tier="PRODUCT",
        industry="",
        project_year="",
    )

    assert chunks == [{
        "Mục": "3.2 Quy trình",
        "Nội dung": "Nội dung đoạn tri thức",
        "Trang": 8,
        "Sheet": "Sheet1",
        "SHA-256 nguồn": "source-hash",
    }]
    cursor.execute.assert_called_once()
    assert cursor.execute.call_args.args[1] == ("eOffice", "guide.docx", "PRODUCT", "", "")


def test_staging_knowledge_version_cannot_be_activated(monkeypatch):
    cursor = MagicMock()
    cursor.fetchone.return_value = (4, "STAGING")
    connection = MagicMock()
    connection.__enter__.return_value = connection
    connection.cursor.return_value.__enter__.return_value = cursor
    monkeypatch.setattr(ingest_pipeline, "_ensure_knowledge_version_schema", lambda: None)
    monkeypatch.setattr(ingest_pipeline.psycopg, "connect", lambda _connection_string: connection)

    with pytest.raises(ValueError, match="chưa nạp hoàn tất"):
        ingest_pipeline.activate_kb_document_version(
            "eOffice",
            "guide.docx",
            "PRODUCT",
            "",
            "",
            "source-hash",
        )

    assert len(cursor.execute.call_args_list) == 2
