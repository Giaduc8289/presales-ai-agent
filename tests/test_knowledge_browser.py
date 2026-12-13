from unittest.mock import MagicMock

from app.ingestion import ingest_pipeline


def test_get_kb_document_chunks_returns_content_for_selected_document(monkeypatch):
    row = ("3.2 Quy trình", "Nội dung đoạn tri thức", 8, "Sheet1", "source-hash")
    cursor = MagicMock()
    cursor.fetchall.return_value = [row]
    connection = MagicMock()
    connection.cursor.return_value.__enter__.return_value = cursor
    connection.__enter__.return_value = connection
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
