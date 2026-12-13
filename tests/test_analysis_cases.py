from app.core.analysis_cases import (
    build_analysis_fingerprint,
    fingerprint_knowledge_documents,
)


def test_knowledge_revision_is_order_independent_and_tracks_source_changes():
    first = {
        "Phân hệ": "eOffice",
        "Tên tài liệu": "guide.docx",
        "Tầng tri thức": "PRODUCT",
        "Lĩnh vực": "",
        "Năm dự án": "",
        "Fingerprint nguồn": "source-a",
        "Số đoạn tri thức (chunks)": 12,
    }
    second = {
        **first,
        "Tên tài liệu": "srs.docx",
        "Fingerprint nguồn": "source-b",
    }

    assert fingerprint_knowledge_documents([first, second]) == fingerprint_knowledge_documents(
        [second, first]
    )
    assert fingerprint_knowledge_documents([first]) != fingerprint_knowledge_documents(
        [{**first, "Fingerprint nguồn": "source-c"}]
    )


def test_analysis_fingerprint_tracks_document_context(monkeypatch):
    base = {
        "source_sha256": "same-file",
        "source_format": ".docx",
        "target_module": "eOffice",
        "industry": "Logistics",
        "knowledge_revision": "kb-v1",
    }
    monkeypatch.setenv("PRESALES_EXTRACT_MODELS", "gemini-3.5-flash-lite")

    first = build_analysis_fingerprint(**base)
    assert first == build_analysis_fingerprint(**{**base, "industry": " logistics "})
    assert first != build_analysis_fingerprint(**{**base, "target_module": "ERP"})
    assert first != build_analysis_fingerprint(**{**base, "knowledge_revision": "kb-v2"})
