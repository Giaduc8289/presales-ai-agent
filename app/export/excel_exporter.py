import os
import math
import copy
from pathlib import Path
from zipfile import BadZipFile
from xml.etree.ElementTree import ParseError
from datetime import datetime
from typing import List, Dict, Any, Optional, Union, BinaryIO
import openpyxl
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

from app.graph.schemas import RFPRequirement, GapAnalysisItem, ProjectScaleMetrics

EXCEL_REPORT_SHEETS = (
    "Tổng Quan & KPI",
    "Ma Trận Tuân Thủ",
    "Dự Toán Chi Phí",
)


def validate_excel_report_template(template_source: Union[str, Path, BinaryIO]) -> None:
    try:
        workbook = openpyxl.load_workbook(template_source, read_only=True)
    except (OSError, BadZipFile, InvalidFileException, ParseError, ValueError) as exc:
        raise ValueError(f"Tệp mẫu Excel không hợp lệ: {exc}") from exc

    try:
        missing_sheets = [name for name in EXCEL_REPORT_SHEETS if name not in workbook.sheetnames]
        if missing_sheets:
            raise ValueError(
                "Mẫu Excel cần có đủ các sheet chuẩn: "
                + ", ".join(EXCEL_REPORT_SHEETS)
                + f". Đang thiếu: {', '.join(missing_sheets)}."
            )
    finally:
        workbook.close()


def _find_row_containing(worksheet, text: str, column: int) -> Optional[int]:
    for row_index in range(1, worksheet.max_row + 1):
        value = worksheet.cell(row=row_index, column=column).value
        if isinstance(value, str) and text in value:
            return row_index
    return None


def _copy_cell_style(source_cell, target_cell) -> None:
    target_cell.font = copy.copy(source_cell.font)
    target_cell.fill = copy.copy(source_cell.fill)
    target_cell.border = copy.copy(source_cell.border)
    target_cell.alignment = copy.copy(source_cell.alignment)
    target_cell.number_format = source_cell.number_format
    target_cell.protection = copy.copy(source_cell.protection)


def _apply_template_formatting(workbook, template_path: str) -> None:
    validate_excel_report_template(template_path)
    template_workbook = openpyxl.load_workbook(template_path)
    try:
        for sheet_name in EXCEL_REPORT_SHEETS:
            source = template_workbook[sheet_name]
            target = workbook[sheet_name]
            is_dynamic_sheet = sheet_name in ("Ma Trận Tuân Thủ", "Dự Toán Chi Phí")
            source_total_row = None
            target_total_row = None
            source_data_rows = []
            if is_dynamic_sheet:
                total_column = 1 if sheet_name == "Ma Trận Tuân Thủ" else 2
                total_marker = (
                    "TỔNG CỘNG"
                    if sheet_name == "Ma Trận Tuân Thủ"
                    else "TỔNG CỘNG DỰ TOÁN"
                )
                source_total_row = _find_row_containing(source, total_marker, total_column)
                target_total_row = _find_row_containing(target, total_marker, total_column)
                source_last_data_row = (
                    source_total_row - 1 if source_total_row else source.max_row
                )
                source_data_rows = list(range(5, source_last_data_row + 1))

            for row in source.iter_rows():
                for source_cell in row:
                    if is_dynamic_sheet and source_cell.row >= 5:
                        continue
                    if source_cell.has_style:
                        target_cell = target.cell(
                            row=source_cell.row,
                            column=source_cell.column,
                        )
                        _copy_cell_style(source_cell, target_cell)

            for key, source_dimension in source.column_dimensions.items():
                target_dimension = target.column_dimensions[key]
                target_dimension.width = source_dimension.width
                target_dimension.hidden = source_dimension.hidden
                target_dimension.bestFit = source_dimension.bestFit
                target_dimension.outlineLevel = source_dimension.outlineLevel
                target_dimension.collapsed = source_dimension.collapsed

            for row_index, source_dimension in source.row_dimensions.items():
                target_dimension = target.row_dimensions[row_index]
                target_dimension.height = source_dimension.height
                target_dimension.hidden = source_dimension.hidden
                target_dimension.outlineLevel = source_dimension.outlineLevel
                target_dimension.collapsed = source_dimension.collapsed

            target.sheet_view.showGridLines = source.sheet_view.showGridLines
            target.page_margins = copy.copy(source.page_margins)
            target.page_setup = copy.copy(source.page_setup)
            target.print_options = copy.copy(source.print_options)
            target.print_area = source.print_area
            target.print_title_rows = source.print_title_rows
            target.print_title_cols = source.print_title_cols
            target.sheet_properties.tabColor = copy.copy(
                source.sheet_properties.tabColor
            )

            if is_dynamic_sheet:
                target_last_data_row = (target_total_row - 1) if target_total_row else target.max_row

                for target_row in range(5, target_last_data_row + 1):
                    if not source_data_rows:
                        break
                    source_row = source_data_rows[(target_row - 5) % len(source_data_rows)]
                    for column in range(1, target.max_column + 1):
                        source_cell = source.cell(row=source_row, column=column)
                        if source_cell.has_style:
                            _copy_cell_style(
                                source_cell,
                                target.cell(row=target_row, column=column),
                            )

                if source_total_row and target_total_row:
                    for column in range(1, target.max_column + 1):
                        source_cell = source.cell(row=source_total_row, column=column)
                        if source_cell.has_style:
                            _copy_cell_style(
                                source_cell,
                                target.cell(row=target_total_row, column=column),
                            )

            for image in source._images:
                target.add_image(copy.copy(image))
    finally:
        template_workbook.close()


def _estimate_row_height(texts: List[str], col_widths: List[int], min_height: int = 24) -> int:
    """Tính chiều cao dòng tự động dựa trên độ dài văn bản và độ rộng cột để tránh bị cắt chữ."""
    max_lines = 1
    for text, width in zip(texts, col_widths):
        if not text:
            continue
        str_val = str(text)
        usable_width = max(width - 3, 10)
        lines = 0
        for paragraph in str_val.split("\n"):
            lines += max(1, math.ceil(len(paragraph) / usable_width))
        if lines > max_lines:
            max_lines = lines
    return max(min_height, max_lines * 15 + 8)


def generate_presales_excel_report(
    bid_name: str,
    extracted_reqs: List[RFPRequirement],
    gap_results: List[GapAnalysisItem],
    scale_metrics: ProjectScaleMetrics,
    pricing_quote: Dict[str, Any],
    output_dir: str = r"storage\exports",
    template_path: Optional[str] = None,
) -> str:
    """
    Xuất bộ hồ sơ kỹ thuật & thương mại gồm 3 sheet:
    1. Tổng Quan & KPI
    2. Ma Trận Tuân Thủ Kỹ Thuật (Compliance Matrix)
    3. Dự Toán Chi Phí & Hạ Tầng
    """
    os.makedirs(output_dir, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_name = "".join(c if c.isalnum() or c in ("_", "-") else "_" for c in bid_name)[:40]
    output_path = os.path.join(output_dir, f"HoSo_TuVan_Presales_{safe_name}_{timestamp}.xlsx")

    wb = openpyxl.Workbook()

    # Khai báo bảng màu & Font chuẩn doanh nghiệp
    font_title = Font(name="Segoe UI", size=15, bold=True, color="1F4E78")
    font_subtitle = Font(name="Segoe UI", size=10, italic=True, color="595959")
    font_section = Font(name="Segoe UI", size=12, bold=True, color="1F4E78")
    font_header = Font(name="Segoe UI", size=10, bold=True, color="FFFFFF")
    font_data = Font(name="Segoe UI", size=10, color="000000")
    font_bold = Font(name="Segoe UI", size=10, bold=True, color="000000")
    font_kpi_label = Font(name="Segoe UI", size=9, bold=True, color="595959")
    font_kpi_val = Font(name="Segoe UI", size=14, bold=True, color="1F4E78")

    fill_navy = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
    fill_zebra = PatternFill(start_color="F9FAFB", end_color="F9FAFB", fill_type="solid")
    fill_white = PatternFill(start_color="FFFFFF", end_color="FFFFFF", fill_type="solid")
    fill_kpi = PatternFill(start_color="F2F4F7", end_color="F2F4F7", fill_type="solid")
    fill_total = PatternFill(start_color="D9E1F2", end_color="D9E1F2", fill_type="solid")

    # Màu badge theo trạng thái tuân thủ
    status_styles = {
        "STANDARD": (
            PatternFill(start_color="E2EFDA", end_color="E2EFDA", fill_type="solid"),
            Font(name="Segoe UI", size=10, bold=True, color="375623"),
        ),
        "CUSTOMIZATION": (
            PatternFill(start_color="FFF2CC", end_color="FFF2CC", fill_type="solid"),
            Font(name="Segoe UI", size=10, bold=True, color="806000"),
        ),
        "THIRD_PARTY": (
            PatternFill(start_color="DDEBF7", end_color="DDEBF7", fill_type="solid"),
            Font(name="Segoe UI", size=10, bold=True, color="1F4E78"),
        ),
        "NEEDS_CLARIFICATION": (
            PatternFill(start_color="FCE4D6", end_color="FCE4D6", fill_type="solid"),
            Font(name="Segoe UI", size=10, bold=True, color="C00000"),
        ),
        "OUT_OF_SCOPE": (
            PatternFill(start_color="F2F2F2", end_color="F2F2F2", fill_type="solid"),
            Font(name="Segoe UI", size=10, bold=True, color="595959"),
        ),
    }

    thin_side = Side(border_style="thin", color="D9D9D9")
    border_cell = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)
    border_kpi = Border(
        left=Side(border_style="thin", color="B0C4DE"),
        right=Side(border_style="thin", color="B0C4DE"),
        top=Side(border_style="thin", color="B0C4DE"),
        bottom=Side(border_style="thin", color="B0C4DE"),
    )
    border_total = Border(
        left=thin_side,
        right=thin_side,
        top=Side(border_style="thin", color="1F4E78"),
        bottom=Side(border_style="double", color="1F4E78"),
    )

    align_left = Alignment(horizontal="left", vertical="center", wrap_text=True)
    align_center = Alignment(horizontal="center", vertical="center", wrap_text=True)
    align_right = Alignment(horizontal="right", vertical="center", wrap_text=True)

    # Chuẩn hóa dữ liệu đầu vào
    req_map: Dict[str, RFPRequirement] = {}
    for r in extracted_reqs or []:
        obj = r if isinstance(r, RFPRequirement) else RFPRequirement(**r)
        req_map[obj.req_id] = obj

    gap_list: List[GapAnalysisItem] = [
        g if isinstance(g, GapAnalysisItem) else GapAnalysisItem(**g) for g in (gap_results or [])
    ]
    gap_list.sort(key=lambda x: x.req_id)

    metrics = scale_metrics if isinstance(scale_metrics, ProjectScaleMetrics) else ProjectScaleMetrics(**(scale_metrics or {}))
    total_reqs = len(gap_list)
    last_matrix_row = 4 + max(total_reqs, 1)

    # =========================================================================
    # SHEET 1: TỔNG QUAN & CHỈ SỐ GÓI THẦU
    # =========================================================================
    ws_sum = wb.active
    ws_sum.title = "Tổng Quan & KPI"
    ws_sum.views.sheetView[0].showGridLines = True

    ws_sum["A1"] = f"BÁO CÁO PHÂN TÍCH ĐÁP ỨNG & DỰ TOÁN: {bid_name.upper()}"
    ws_sum["A1"].font = font_title
    ws_sum["A2"] = f"Ngày xuất hồ sơ: {datetime.now().strftime('%d/%m/%Y %H:%M')} — Hệ thống Presales AI Agent"
    ws_sum["A2"].font = font_subtitle

    # 4 Thẻ KPI tổng hợp bằng công thức động trỏ sang 2 sheet chi tiết
    kpis = [
        ("TỔNG YÊU CẦU HSMT", f"=COUNTA('Ma Trận Tuân Thủ'!A5:A{last_matrix_row})", "A4:B5", "#,##0"),
        ("TỶ LỆ ĐÁP ỨNG SẴN (STANDARD)", f"=COUNTIF('Ma Trận Tuân Thủ'!F5:F{last_matrix_row},\"STANDARD\")/MAX(A5,1)", "C4:D5", "0.0%"),
        ("TỔNG CÔNG TÙY BIẾN (MAN-DAYS)", f"=SUM('Ma Trận Tuân Thủ'!H5:H{last_matrix_row})", "E4:F5", "#,##0.0"),
        ("TỔNG DỰ TOÁN (VNĐ)", "='Dự Toán Chi Phí'!F15", "G4:H5", "#,##0 \"VNĐ\""),
    ]

    for label, formula, cell_range, num_fmt in kpis:
        tl, br = cell_range.split(":")
        c1, r1 = tl[0], int(tl[1:])
        c2, r2 = br[0], int(br[1:])

        ws_sum[f"{c1}{r1}"] = label
        ws_sum[f"{c1}{r1}"].font = font_kpi_label
        ws_sum[f"{c1}{r1}"].alignment = align_center

        ws_sum[f"{c1}{r2}"] = formula
        ws_sum[f"{c1}{r2}"].font = font_kpi_val
        ws_sum[f"{c1}{r2}"].alignment = align_center
        ws_sum[f"{c1}{r2}"].number_format = num_fmt

        for r in range(r1, r2 + 1):
            for col_c in [c1, c2]:
                ws_sum[f"{col_c}{r}"].fill = fill_kpi
                ws_sum[f"{col_c}{r}"].border = border_kpi

        ws_sum.merge_cells(f"{c1}{r1}:{c2}{r1}")
        ws_sum.merge_cells(f"{c1}{r2}:{c2}{r2}")

    ws_sum.row_dimensions[4].height = 22
    ws_sum.row_dimensions[5].height = 32

    # Bảng phân bổ trạng thái tuân thủ
    ws_sum["A8"] = "1. THỐNG KÊ MỨC ĐỘ ĐÁP ỨNG KỸ THUẬT"
    ws_sum["A8"].font = font_section

    sum_headers = ["Trạng Thái Đáp Ứng", "Diễn Giải Nghiệp Vụ", "Số Lượng Yêu Cầu", "Tỷ Trọng (%)"]
    for idx, h in enumerate(sum_headers, start=1):
        cell = ws_sum.cell(row=9, column=idx, value=h)
        cell.font = font_header
        cell.fill = fill_navy
        cell.alignment = align_center
        cell.border = border_cell
    ws_sum.row_dimensions[9].height = 26

    status_breakdown = [
        ("STANDARD", "Sản phẩm đáp ứng sẵn 100%, chỉ cần cấu hình tham số"),
        ("CUSTOMIZATION", "Cần lập trình phát triển bổ sung theo quy trình đặc thù"),
        ("THIRD_PARTY", "Cần tích hợp thiết bị hoặc dịch vụ bên thứ 3 (Chữ ký số, SMS, OCR...)"),
        ("NEEDS_CLARIFICATION", "HSMT nêu chưa rõ phạm vi, cần gửi văn bản làm rõ thầu"),
        ("OUT_OF_SCOPE", "Nằm ngoài phạm vi cung cấp của giải pháp"),
    ]

    for idx, (st_code, st_desc) in enumerate(status_breakdown, start=10):
        fill = fill_zebra if idx % 2 == 0 else fill_white
        c1 = ws_sum.cell(row=idx, column=1, value=st_code)
        c2 = ws_sum.cell(row=idx, column=2, value=st_desc)
        c3 = ws_sum.cell(row=idx, column=3, value=f"=COUNTIF('Ma Trận Tuân Thủ'!F5:F{last_matrix_row}, A{idx})")
        c4 = ws_sum.cell(row=idx, column=4, value=f"=C{idx}/MAX($C$15,1)")

        c1.alignment = align_center
        c2.alignment = align_left
        c3.alignment = align_right
        c3.number_format = "#,##0"
        c4.alignment = align_right
        c4.number_format = "0.0%"

        for c in (c1, c2, c3, c4):
            c.font = font_data
            c.fill = fill
            c.border = border_cell
        c1.fill, c1.font = status_styles[st_code]
        ws_sum.row_dimensions[idx].height = 24

    # Dòng tổng bảng thống kê
    ws_sum.cell(row=15, column=1, value="TỔNG CỘNG").alignment = align_center
    ws_sum.cell(row=15, column=2, value="Toàn bộ các hạng mục yêu cầu đã trích xuất").alignment = align_left
    c_tot_cnt = ws_sum.cell(row=15, column=3, value="=SUM(C10:C14)")
    c_tot_cnt.alignment = align_right
    c_tot_cnt.number_format = "#,##0"
    c_tot_pct = ws_sum.cell(row=15, column=4, value="=SUM(D10:D14)")
    c_tot_pct.alignment = align_right
    c_tot_pct.number_format = "0.0%"

    for col_i in range(1, 5):
        cell = ws_sum.cell(row=15, column=col_i)
        cell.font = font_bold
        cell.fill = fill_total
        cell.border = border_total
    ws_sum.row_dimensions[15].height = 25

    # Bảng thông số quy mô hệ thống trích xuất
    ws_sum["A18"] = "2. THÔNG SỐ QUY MÔ HỆ THỐNG (SIZING INPUT)"
    ws_sum["A18"].font = font_section

    scale_rows = [
        (
            "Tổng số người dùng (Total Users)",
            metrics.total_users if metrics.total_users is not None else "Chưa xác định",
            "Người dùng",
        ),
        (
            "Người dùng truy cập đồng thời (CCU)",
            metrics.ccu if metrics.ccu is not None else "Chưa xác định",
            "CCU",
        ),
        (
            "Dung lượng lưu trữ dữ liệu dự kiến",
            metrics.storage_tb if metrics.storage_tb is not None else "Chưa xác định",
            "TB",
        ),
        (
            "Bao gồm hạ tầng máy chủ / Cloud",
            "Chưa xác định"
            if metrics.include_hardware is None
            else "Có"
            if metrics.include_hardware
            else "Không (Chỉ phần mềm)",
            "Phạm vi",
        ),
        (
            "Thông số sizing đã được người phụ trách xác nhận",
            "Có" if metrics.sizing_confirmed else "Chưa xác nhận",
            "Trạng thái",
        ),
    ]
    for i, (k, v, unit) in enumerate(scale_rows, start=19):
        fill = fill_zebra if i % 2 == 0 else fill_white
        c1 = ws_sum.cell(row=i, column=1, value=k)
        ws_sum.merge_cells(start_row=i, start_column=1, end_row=i, end_column=2)
        c3 = ws_sum.cell(row=i, column=3, value=v)
        c4 = ws_sum.cell(row=i, column=4, value=unit)

        c1.alignment = align_left
        c3.alignment = align_right if isinstance(v, (int, float)) else align_center
        if isinstance(v, float):
            c3.number_format = "#,##0.0"
        elif isinstance(v, int):
            c3.number_format = "#,##0"
        c4.alignment = align_center

        for col_i in range(1, 5):
            cell = ws_sum.cell(row=i, column=col_i)
            cell.font = font_bold if col_i == 3 else font_data
            cell.fill = fill
            cell.border = border_cell
        ws_sum.row_dimensions[i].height = 22

    sum_widths = [24, 48, 22, 22, 18, 18, 22, 22]
    for idx, w in enumerate(sum_widths, start=1):
        ws_sum.column_dimensions[get_column_letter(idx)].width = w

    # =========================================================================
    # SHEET 2: MA TRẬN TUÂN THỦ KỸ THUẬT (COMPLIANCE MATRIX)
    # =========================================================================
    ws_mat = wb.create_sheet(title="Ma Trận Tuân Thủ")
    ws_mat.views.sheetView[0].showGridLines = True

    ws_mat["A1"] = "MA TRẬN ĐÁP ỨNG YÊU CẦU KỸ THUẬT (COMPLIANCE MATRIX)"
    ws_mat["A1"].font = font_title
    ws_mat["A2"] = "Tài liệu đối chiếu chi tiết giữa Yêu cầu HSMT và Đặc tả giải pháp nội bộ (Đã qua kiểm duyệt Presales)"
    ws_mat["A2"].font = font_subtitle

    mat_headers = [
        "Mã YC",
        "Chỉ Mục HSMT",
        "Phân Loại",
        "Mức Độ",
        "Nội Dung Yêu Cầu HSMT",
        "Trạng Thái Đáp Ứng",
        "Nội Dung Giải Trình Kỹ Thuật & Tài Liệu Trích Dẫn",
        "Công Tùy Biến (MD)",
        "Mô Tả Gap / Câu Hỏi Làm Rõ Thầu",
        "Độ Tin Cậy AI",
        "Trạng Thái Duyệt",
        "Điểm truy xuất RAG",
        "Trang / Sheet nguồn",
    ]
    mat_widths = [12, 18, 16, 14, 42, 20, 52, 16, 38, 14, 16, 18, 22]

    for idx, (h, w) in enumerate(zip(mat_headers, mat_widths), start=1):
        cell = ws_mat.cell(row=4, column=idx, value=h)
        cell.font = font_header
        cell.fill = fill_navy
        cell.alignment = align_center
        cell.border = border_cell
        ws_mat.column_dimensions[get_column_letter(idx)].width = w
    ws_mat.row_dimensions[4].height = 30

    for idx, gap in enumerate(gap_list, start=5):
        fill = fill_zebra if idx % 2 == 0 else fill_white
        req = req_map.get(gap.req_id)

        section_ref = req.section_ref if req else ""
        category = req.category.value if req else ""
        priority = req.priority.value if req else ""
        orig_text = req.original_text if req else ""

        # Gộp giải trình kỹ thuật + nguồn trích dẫn rõ ràng
        citation_lines = [
            f"• [{c.doc_name} - {c.section_ref}"
            f"{f' - trang {c.source_page}' if c.source_page else ''}"
            f"{f' - sheet {c.source_sheet}' if c.source_sheet else ''}]: {c.snippet[:160]}..."
            for c in (gap.citations or [])
        ]
        full_response = gap.technical_response
        if citation_lines:
            full_response += "\n\nNguồn trích dẫn nội bộ:\n" + "\n".join(citation_lines)

        gap_or_clarify = ""
        if gap.gap_description:
            gap_or_clarify += f"[Gap]: {gap.gap_description}\n"
        if gap.clarification_question:
            gap_or_clarify += f"[Làm rõ thầu]: {gap.clarification_question}"
        gap_or_clarify = gap_or_clarify.strip() or "Không có"

        verified_label = "Đã duyệt" if gap.human_verified else "Chờ duyệt"

        row_vals = [
            gap.req_id,
            section_ref,
            category,
            priority,
            orig_text,
            gap.compliance_status.value,
            full_response,
            float(gap.estimated_effort_md or 0.0),
            gap_or_clarify,
            float(gap.confidence_score or 0.0),
            verified_label,
            float(gap.retrieval_score or 0.0),
            (
                f"Trang {req.source_page}" if req and req.source_page
                else (f"Sheet {req.source_sheet}" if req and req.source_sheet else "")
            ),
        ]

        for col_i, val in enumerate(row_vals, start=1):
            cell = ws_mat.cell(row=idx, column=col_i, value=val)
            cell.font = font_data
            cell.fill = fill
            cell.border = border_cell

            if col_i in (1, 3, 4, 6, 11):
                cell.alignment = align_center
            elif col_i == 8:
                cell.alignment = align_right
                cell.number_format = "#,##0.0"
            elif col_i == 10:
                cell.alignment = align_right
                cell.number_format = "0%"
            elif col_i == 12:
                cell.alignment = align_right
                cell.number_format = "0.000"
            else:
                cell.alignment = align_left

            if col_i == 6 and gap.compliance_status.value in status_styles:
                cell.fill, cell.font = status_styles[gap.compliance_status.value]

        ws_mat.row_dimensions[idx].height = _estimate_row_height(
            [orig_text, full_response, gap_or_clarify],
            [mat_widths[4], mat_widths[6], mat_widths[8]],
            min_height=32,
        )

    # Dòng tổng cộng cuối Ma trận tuân thủ
    tot_mat_row = 5 + len(gap_list)
    ws_mat.cell(row=tot_mat_row, column=1, value="TỔNG CỘNG").alignment = align_center
    ws_mat.cell(row=tot_mat_row, column=5, value=f"Tổng số {len(gap_list)} yêu cầu kỹ thuật").alignment = align_left
    c_md_sum = ws_mat.cell(row=tot_mat_row, column=8, value=f"=SUM(H5:H{tot_mat_row - 1})" if gap_list else 0)
    c_md_sum.alignment = align_right
    c_md_sum.number_format = "#,##0.0"

    for col_i in range(1, 14):
        cell = ws_mat.cell(row=tot_mat_row, column=col_i)
        cell.font = font_bold
        cell.fill = fill_total
        cell.border = border_total
    ws_mat.row_dimensions[tot_mat_row].height = 26

    ws_mat.freeze_panes = "A5"
    ws_mat.auto_filter.ref = f"A4:M{tot_mat_row - 1}" if gap_list else "A4:M4"

    # =========================================================================
    # SHEET 3: DỰ TOÁN CHI PHÍ & HẠ TẦNG
    # =========================================================================
    ws_price = wb.create_sheet(title="Dự Toán Chi Phí")
    ws_price.views.sheetView[0].showGridLines = True

    ws_price["A1"] = "BẢNG DỰ TOÁN CHI PHÍ TRIỂN KHAI & HẠ TẦNG ĐỀ XUẤT"
    ws_price["A1"].font = font_title
    ws_price["A2"] = "Đơn vị tính: VNĐ (Chưa bao gồm thuế GTGT VAT theo quy định hiện hành)"
    ws_price["A2"].font = font_subtitle

    price_headers = ["STT", "Hạng Mục Chi Phí", "Đơn Vị Tính", "Số Lượng", "Đơn Giá (VNĐ)", "Thành Tiền (VNĐ)", "Ghi Chú Kỹ Thuật"]
    price_widths = [8, 42, 16, 14, 22, 24, 38]

    for idx, (h, w) in enumerate(zip(price_headers, price_widths), start=1):
        cell = ws_price.cell(row=4, column=idx, value=h)
        cell.font = font_header
        cell.fill = fill_navy
        cell.alignment = align_center
        cell.border = border_cell
        ws_price.column_dimensions[get_column_letter(idx)].width = w
    ws_price.row_dimensions[4].height = 28

    line_items = pricing_quote.get("line_items", [])
    current_row = 5
    for idx, item in enumerate(line_items, start=1):
        fill = fill_zebra if current_row % 2 == 0 else fill_white
        qty_val = item.get("quantity", 0)
        # Nếu là dòng phát triển tùy biến, liên kết công thức động sang tổng Man-days của Sheet 2
        if "tùy biến" in item.get("item_name", "").lower() or "customization" in item.get("item_name", "").lower():
            qty_formula_or_val = f"='Ma Trận Tuân Thủ'!H{tot_mat_row}"
        else:
            qty_formula_or_val = qty_val

        row_vals = [
            idx,
            item.get("item_name", ""),
            item.get("unit", ""),
            qty_formula_or_val,
            item.get("unit_price", 0),
            f"=D{current_row}*E{current_row}",
            item.get("calculation_note", item.get("note", "Theo cấu hình Sizing chuẩn")),
        ]

        for col_i, val in enumerate(row_vals, start=1):
            cell = ws_price.cell(row=current_row, column=col_i, value=val)
            cell.font = font_data
            cell.fill = fill
            cell.border = border_cell

            if col_i in (1, 3):
                cell.alignment = align_center
            elif col_i == 4:
                cell.alignment = align_right
                cell.number_format = "#,##0.0" if isinstance(qty_val, float) else "#,##0"
            elif col_i in (5, 6):
                cell.alignment = align_right
                cell.number_format = "#,##0"
            else:
                cell.alignment = align_left

        ws_price.row_dimensions[current_row].height = 26
        current_row += 1

    last_price_item_row = max(current_row - 1, 5)

    # Dòng Tổng cộng trước VAT
    ws_price.cell(row=current_row, column=2, value="TỔNG CỘNG DỰ TOÁN (CHƯA VAT)").alignment = align_left
    c_grand = ws_price.cell(row=current_row, column=6, value=f"=SUM(F5:F{last_price_item_row})")
    c_grand.alignment = align_right
    c_grand.number_format = "#,##0 \"VNĐ\""

    for col_i in range(1, 8):
        cell = ws_price.cell(row=current_row, column=col_i)
        cell.font = font_bold
        cell.fill = fill_total
        cell.border = border_total
    ws_price.row_dimensions[current_row].height = 28

    note_row = current_row + 2
    if pricing_quote.get("pricing_status", "PROVISIONAL") != "APPROVED":
        ws_price.merge_cells(start_row=note_row, start_column=1, end_row=note_row, end_column=7)
        status_cell = ws_price.cell(
            row=note_row,
            column=1,
            value="DỰ TOÁN SƠ BỘ — cần xác nhận quy mô và phê duyệt định mức trước khi phát hành",
        )
        status_cell.font = Font(name="Segoe UI", size=11, bold=True, color="C00000")
        note_row += 1
    for assumption in pricing_quote.get("assumptions", []):
        ws_price.merge_cells(start_row=note_row, start_column=1, end_row=note_row, end_column=7)
        note_cell = ws_price.cell(row=note_row, column=1, value=str(assumption))
        note_cell.font = Font(name="Segoe UI", size=9, italic=True, color="595959")
        note_cell.alignment = align_left
        note_row += 1

    # Cập nhật ô tham chiếu tổng tiền trên Sheet 1 khớp chính xác dòng tổng cộng của Sheet 3
    ws_sum["G5"].value = f"='Dự Toán Chi Phí'!F{current_row}"

    if template_path:
        _apply_template_formatting(wb, template_path)
    wb.save(output_path)
    return output_path