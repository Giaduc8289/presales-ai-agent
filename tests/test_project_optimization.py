from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from app.core.upload_guard import safe_filename, validate_upload
from app.graph.schemas import GapAnalysisItem, ComplianceStatus, ProjectScaleMetrics
from app.graph.schemas import RequirementCategory, RFPRequirement
from app.ingestion.parser_chunker import chunk_markdown_by_headers, convert_file_to_markdown
from app.export.excel_exporter import (
    EXCEL_REPORT_SHEETS,
    generate_presales_excel_report,
    validate_excel_report_template,
)
from app.export.proposal_exporter import (
    generate_proposal_docx,
    validate_proposal_docx_template,
)
from docx import Document
from openpyxl import Workbook, load_workbook
from openpyxl.drawing.image import Image as SpreadsheetImage
from openpyxl.styles import PatternFill
from PIL import Image as PILImage


def test_safe_filename_removes_path_and_special_characters():
    assert safe_filename("../../bad file?.pdf") == "bad_file.pdf"


def test_upload_validation_rejects_wrong_extension_and_large_file():
    name, error = validate_upload("document.exe", 100)
    assert name == "document.exe"
    assert error is not None

    name, error = validate_upload("document.pdf", 26 * 1024 * 1024)
    assert name == "document.pdf"
    assert error is not None


def test_upload_validation_accepts_pdf():
    name, error = validate_upload("HSMT PTSC.pdf", 1024)
    assert name == "HSMT_PTSC.pdf"
    assert error is None


def test_upload_validation_accepts_xlsx():
    name, error = validate_upload("requirements.xlsx", 1024)
    assert name == "requirements.xlsx"
    assert error is None


def test_chunk_markdown_preserves_header_reference():
    chunks = chunk_markdown_by_headers("# Phan 1\n\nNoi dung", max_chunk_chars=2500)
    assert chunks
    assert "Phan 1" in chunks[0]["section_ref"]


def test_chunk_markdown_preserves_page_number():
    chunks = chunk_markdown_by_headers("## Page 7\n\nRequirement text")
    assert chunks[0]["source_page"] == 7


def test_xlsx_parser_preserves_sheet_and_row_content():
    with TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "requirements.xlsx"
        workbook = Workbook()
        worksheet = workbook.active
        worksheet.title = "Security"
        worksheet.append(["ID", "Requirement"])
        worksheet.append(["SEC-01", "Encrypt data at rest"])
        workbook.save(path)

        markdown = convert_file_to_markdown(str(path))
        assert "Sheet: Security" in markdown
        assert "Encrypt data at rest" in markdown


def test_requirement_schema_supports_legal_category_and_source_page():
    requirement = RFPRequirement(
        req_id="REQ-001",
        section_ref="Điều khoản hợp đồng",
        category=RequirementCategory.LEGAL,
        priority="MANDATORY",
        original_text="Tuân thủ điều khoản bảo mật.",
        normalized_summary="Bảo mật hợp đồng",
        source_page=12,
    )
    assert requirement.source_page == 12


def test_excel_report_is_created_and_has_expected_sheets():
    gap = GapAnalysisItem(
        req_id="REQ-001",
        compliance_status=ComplianceStatus.STANDARD,
        confidence_score=0.9,
        technical_response="Phản hồi test",
        estimated_effort_md=0,
        citations=[],
        human_verified=True,
    )
    quote = {
        "grand_total_vnd": 100000,
        "line_items": [{
            "item_name": "Test item",
            "unit": "Gói",
            "quantity": 1,
            "unit_price": 100000,
            "subtotal": 100000,
            "calculation_note": "Ghi chú test",
        }],
    }
    with TemporaryDirectory() as tmpdir:
        output = generate_presales_excel_report(
            bid_name="Test Bid",
            extracted_reqs=[RFPRequirement(
                req_id="REQ-001",
                section_ref="Phan 1",
                category=RequirementCategory.LEGAL,
                priority="MANDATORY",
                original_text="Yêu cầu nguồn trang.",
                normalized_summary="Nguồn trang",
                source_page=9,
            )],
            gap_results=[gap],
            scale_metrics=ProjectScaleMetrics(),
            pricing_quote=quote,
            output_dir=tmpdir,
        )
        path = Path(output)
        assert path.exists()
        assert path.suffix == ".xlsx"
        workbook = load_workbook(path, data_only=False)
        assert "Ma Trận Tuân Thủ" in workbook.sheetnames
        headers = [cell.value for cell in workbook["Ma Trận Tuân Thủ"][4]]
        assert "Trang / Sheet nguồn" in headers
        assert workbook["Ma Trận Tuân Thủ"]["M5"].value == "Trang 9"
        price_sheet = workbook["Dự Toán Chi Phí"]
        assert any(
            cell.value
            == "DỰ TOÁN SƠ BỘ — cần xác nhận quy mô và phê duyệt định mức trước khi phát hành"
            for row in price_sheet.iter_rows()
            for cell in row
        )
        workbook.close()


def test_excel_template_keeps_report_data_and_applies_template_formatting():
    with TemporaryDirectory() as tmpdir:
        template_path = Path(tmpdir) / "template.xlsx"
        logo_path = Path(tmpdir) / "logo.png"
        PILImage.new("RGB", (8, 8), "green").save(logo_path)
        template = Workbook()
        template.active.title = EXCEL_REPORT_SHEETS[0]
        template.create_sheet(EXCEL_REPORT_SHEETS[1])
        template.create_sheet(EXCEL_REPORT_SHEETS[2])
        template[EXCEL_REPORT_SHEETS[0]]["A1"].fill = PatternFill(
            fill_type="solid",
            fgColor="FF00FF00",
        )
        template[EXCEL_REPORT_SHEETS[0]].column_dimensions["A"].width = 61
        template[EXCEL_REPORT_SHEETS[0]].add_image(
            SpreadsheetImage(str(logo_path)),
            "J1",
        )
        template.save(template_path)
        validate_excel_report_template(template_path)

        output = generate_presales_excel_report(
            bid_name="Template Test",
            extracted_reqs=[],
            gap_results=[],
            scale_metrics=ProjectScaleMetrics(),
            pricing_quote={"line_items": []},
            output_dir=tmpdir,
            template_path=str(template_path),
        )
        workbook = load_workbook(output)
        summary = workbook[EXCEL_REPORT_SHEETS[0]]
        assert summary["A1"].value.startswith("BÁO CÁO PHÂN TÍCH")
        assert summary["A1"].fill.fgColor.rgb == "FF00FF00"
        assert summary.column_dimensions["A"].width == 61
        assert len(summary._images) == 1
        assert workbook.sheetnames == list(EXCEL_REPORT_SHEETS)
        workbook.close()


def test_excel_template_requires_all_standard_sheets():
    with TemporaryDirectory() as tmpdir:
        template_path = Path(tmpdir) / "incomplete.xlsx"
        workbook = Workbook()
        workbook.save(template_path)

        try:
            validate_excel_report_template(template_path)
        except ValueError as exc:
            assert "Ma Trận Tuân Thủ" in str(exc)
        else:
            raise AssertionError("Mẫu thiếu sheet chuẩn phải bị từ chối.")


def test_generic_solution_proposal_docx_is_created():
    with TemporaryDirectory() as tmpdir:
        output = generate_proposal_docx(
            bid_name="Test Bid",
            proposal={
                "executive_summary": "Tóm tắt",
                "solution_overview": "Tổng quan",
                "integration_approach": ["API"],
                "security_and_deployment": ["On premise"],
                "assumptions": ["Giả định kiểm thử"],
                "risks_and_open_questions": [],
            },
            architecture_mermaid="flowchart LR\nA --> B",
            extracted_reqs=[],
            gap_results=[],
            scale_metrics=ProjectScaleMetrics(),
            pricing_quote={"grand_total_vnd": 0, "line_items": []},
            output_dir=tmpdir,
        )
        assert Path(output).is_file()
        assert Path(output).stat().st_size > 0
        document = Document(output)
        assert any("ĐỀ XUẤT GIẢI PHÁP" in paragraph.text for paragraph in document.paragraphs)
        assert len(document.inline_shapes) >= 1


def test_proposal_export_uses_selected_docx_template():
    with TemporaryDirectory() as tmpdir:
        template_path = Path(tmpdir) / "proposal_template.docx"
        template = Document()
        template.add_paragraph("Hồ sơ: {{ bid_name }}")
        template.save(template_path)

        output = generate_proposal_docx(
            bid_name="Template Test",
            proposal={},
            architecture_mermaid="",
            extracted_reqs=[],
            gap_results=[],
            scale_metrics=ProjectScaleMetrics(),
            pricing_quote={},
            output_dir=tmpdir,
            template_path=str(template_path),
        )

        result = Document(output)
        assert result.paragraphs[0].text == "Hồ sơ: Template Test"


def test_word_template_validation_rejects_non_docx_content():
    try:
        validate_proposal_docx_template(BytesIO(b"not a docx"))
    except ValueError as exc:
        assert "không hợp lệ" in str(exc)
    else:
        raise AssertionError("Nội dung không phải DOCX phải bị từ chối.")
