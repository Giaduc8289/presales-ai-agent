import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO, Dict, List, Optional, Union
from zipfile import BadZipFile

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.opc.exceptions import PackageNotFoundError
from docx.shared import Inches, Pt, RGBColor
from lxml.etree import XMLSyntaxError
from PIL import Image, ImageDraw, ImageFont


def validate_proposal_docx_template(
    template_source: Union[str, Path, BinaryIO],
) -> None:
    try:
        Document(template_source)
    except (BadZipFile, PackageNotFoundError, XMLSyntaxError, ValueError) as exc:
        raise ValueError(f"Tệp mẫu Word không hợp lệ: {exc}") from exc


def _draw_architecture(path: str, deployment_mode: str) -> None:
    width, height = 1500, 620
    image = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)
    font_candidates = [
        r"C:\Windows\Fonts\arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    font_path = next((candidate for candidate in font_candidates if os.path.exists(candidate)), None)
    font = ImageFont.truetype(font_path, 28) if font_path else ImageFont.load_default()

    nodes = [
        ("Users / Business Systems", 60, 210, 300, 330),
        ("Network Edge / WAF", 390, 210, 630, 330),
        (f"Application Cluster\n{deployment_mode}", 720, 190, 1010, 350),
        ("PostgreSQL / pgvector", 1120, 70, 1430, 190),
        ("Document Storage", 1120, 240, 1430, 360),
        ("External APIs / Identity", 1120, 430, 1430, 550),
    ]
    for label, x1, y1, x2, y2 in nodes:
        draw.rounded_rectangle((x1, y1, x2, y2), radius=20, fill="#EAF2F8", outline="#1F4E78", width=4)
        lines = label.split("\n")
        line_heights = [draw.textbbox((0, 0), line, font=font)[3] for line in lines]
        total_height = sum(line_heights) + 10 * (len(lines) - 1)
        y = (y1 + y2 - total_height) / 2
        for line, line_height in zip(lines, line_heights):
            bbox = draw.textbbox((0, 0), line, font=font)
            x = (x1 + x2 - (bbox[2] - bbox[0])) / 2
            draw.text((x, y), line, fill="#1F2937", font=font)
            y += line_height + 10

    def arrow(start, end):
        draw.line((start, end), fill="#1F4E78", width=5)
        x1, y1 = start
        x2, y2 = end
        draw.polygon([(x2, y2), (x2 - 18, y2 - 12), (x2 - 18, y2 + 12)], fill="#1F4E78")

    arrow((300, 270), (390, 270))
    arrow((630, 270), (720, 270))
    for target_y in (130, 300, 490):
        draw.line((1010, 270, 1060, 270), fill="#1F4E78", width=5)
        arrow((1060, 270), (1120, target_y))
    image.save(path, format="PNG")


def generate_proposal_docx(
    bid_name: str,
    proposal: Dict[str, Any],
    architecture_mermaid: str,
    extracted_reqs: List[Any],
    gap_results: List[Any],
    scale_metrics: Any,
    pricing_quote: Dict[str, Any],
    output_dir: str = r"storage\exports",
    template_path: Optional[str] = None,
) -> str:
    os.makedirs(output_dir, exist_ok=True)
    safe_name = "".join(char if char.isalnum() or char in "_-" else "_" for char in bid_name)[:40]
    output_path = os.path.join(
        output_dir,
        f"De_Xuat_Giai_Phap_{safe_name}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.docx",
    )

    template_path = (
        os.getenv("PRESALES_PROPOSAL_TEMPLATE", "").strip()
        if template_path is None
        else template_path.strip()
    )
    if template_path and Path(template_path).is_file():
        from docxtpl import DocxTemplate

        template = DocxTemplate(template_path)
        template.render({
            "bid_name": bid_name,
            "proposal": proposal,
            "metrics": scale_metrics.model_dump() if hasattr(scale_metrics, "model_dump") else scale_metrics,
            "pricing_quote": pricing_quote,
            "requirements": extracted_reqs,
            "gap_results": gap_results,
            "architecture_mermaid": architecture_mermaid,
        })
        template.save(output_path)
        return output_path
    if template_path:
        raise FileNotFoundError(f"Không tìm thấy mẫu Word: {template_path}")

    document = Document()
    section = document.sections[0]
    section.top_margin = Inches(0.65)
    section.bottom_margin = Inches(0.65)
    normal = document.styles["Normal"]
    normal.font.name = "Arial"
    normal.font.size = Pt(10)

    header = section.header.paragraphs[0]
    header.text = "PRESALES SOLUTION PROPOSAL"
    header.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    header.runs[0].font.color.rgb = RGBColor(89, 89, 89)
    footer = section.footer.paragraphs[0]
    footer.text = "Tài liệu dự thảo do AI hỗ trợ; cần chuyên viên xác nhận trước khi phát hành."
    footer.alignment = WD_ALIGN_PARAGRAPH.CENTER

    title = document.add_heading(f"ĐỀ XUẤT GIẢI PHÁP KỸ THUẬT\n{bid_name}", 0)
    title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    document.add_paragraph(f"Ngày lập: {datetime.now().strftime('%d/%m/%Y')}")

    document.add_heading("1. Tóm tắt đề xuất", level=1)
    document.add_paragraph(proposal.get("executive_summary", "Chưa có nội dung tóm tắt."))
    document.add_heading("2. Tổng quan giải pháp", level=1)
    document.add_paragraph(proposal.get("solution_overview", "Chưa có nội dung mô tả giải pháp."))

    deployment_mode = getattr(scale_metrics, "deployment_mode", "UNSPECIFIED")
    deployment_mode = getattr(deployment_mode, "value", deployment_mode)
    document.add_heading("3. Kiến trúc triển khai", level=1)
    document.add_paragraph(f"Mô hình triển khai: {deployment_mode}")
    with tempfile.TemporaryDirectory() as temp_dir:
        diagram_path = os.path.join(temp_dir, "architecture.png")
        _draw_architecture(diagram_path, str(deployment_mode))
        document.add_picture(diagram_path, width=Inches(6.6))
    document.add_paragraph(
        "Sơ đồ minh họa ở mức tổng quan; cần Solution Architect xác nhận topology, sizing và các điểm tích hợp."
    )

    document.add_heading("4. Tích hợp và bảo mật", level=1)
    for item in proposal.get("integration_approach", []):
        document.add_paragraph(str(item), style="List Bullet")
    for item in proposal.get("security_and_deployment", []):
        document.add_paragraph(str(item), style="List Bullet")

    document.add_heading("5. Ma trận đáp ứng tóm tắt", level=1)
    counts: Dict[str, int] = {}
    for gap in gap_results:
        status = getattr(gap.compliance_status, "value", gap.compliance_status)
        counts[str(status)] = counts.get(str(status), 0) + 1
    table = document.add_table(rows=1, cols=2)
    table.style = "Light Shading Accent 1"
    table.rows[0].cells[0].text = "Trạng thái"
    table.rows[0].cells[1].text = "Số yêu cầu"
    for status, count in sorted(counts.items()):
        cells = table.add_row().cells
        cells[0].text = status
        cells[1].text = str(count)
    document.add_paragraph(f"Tổng số yêu cầu được trích xuất: {len(extracted_reqs)}.")

    document.add_heading("6. Quy mô và dự toán sơ bộ", level=1)
    metrics_data = scale_metrics.model_dump() if hasattr(scale_metrics, "model_dump") else (scale_metrics or {})
    for label, key in [
        ("Tổng người dùng", "total_users"),
        ("CCU", "ccu"),
        ("Dung lượng lưu trữ (TB)", "storage_tb"),
        ("Thời gian lưu trữ (năm)", "retention_years"),
        ("Trang xử lý/năm", "annual_pages"),
        ("AI request đồng thời", "ai_concurrent_requests"),
    ]:
        value = metrics_data.get(key) if isinstance(metrics_data, dict) else None
        document.add_paragraph(f"{label}: {value if value is not None else 'Chưa xác định'}")
    price_table = document.add_table(rows=1, cols=4)
    price_table.style = "Light Shading Accent 1"
    for cell, label in zip(price_table.rows[0].cells, ["Hạng mục", "Số lượng", "Đơn giá", "Thành tiền"]):
        cell.text = label
    for item in pricing_quote.get("line_items", []):
        cells = price_table.add_row().cells
        cells[0].text = str(item.get("item_name", ""))
        cells[1].text = str(item.get("quantity", 0))
        cells[2].text = f"{float(item.get('unit_price', 0)):,.0f}"
        cells[3].text = f"{float(item.get('subtotal', 0)):,.0f}"
    document.add_paragraph(
        f"Tổng dự toán (chưa VAT): {float(pricing_quote.get('grand_total_vnd', 0)):,.0f} VNĐ"
    )
    if pricing_quote.get("pricing_status", "PROVISIONAL") != "APPROVED":
        document.add_paragraph(
            "CẢNH BÁO: Dự toán sơ bộ, chưa được phê duyệt để phát hành.",
            style="Intense Quote",
        )
    document.add_paragraph(
        "Đơn giá phụ thuộc dữ liệu pricing_norms đã cấu hình; cần xác nhận đây là bảng giá được phê duyệt trước khi gửi khách hàng."
    )

    proposal_assumptions = list(proposal.get("assumptions", []))
    proposal_assumptions.extend(pricing_quote.get("assumptions", []))
    sections = [
        ("7. Giả định", proposal_assumptions),
        ("8. Rủi ro và câu hỏi còn mở", proposal.get("risks_and_open_questions", [])),
    ]
    for heading, values in sections:
        document.add_heading(heading, level=1)
        if values:
            for item in values:
                document.add_paragraph(str(item), style="List Bullet")
        else:
            document.add_paragraph("Không có nội dung được xác định.")

    document.add_heading("Phụ lục A. Mermaid source", level=1)
    document.add_paragraph(architecture_mermaid)
    document.save(output_path)
    return output_path
