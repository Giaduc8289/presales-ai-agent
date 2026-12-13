import os
import re
import httpx
from pathlib import Path
from typing import Any, List, Dict
from dotenv import load_dotenv

load_dotenv()

DOCLING_API_URL = os.getenv("DOCLING_API_URL", "http://localhost:5001")


def _fallback_parse_docx(file_path: str) -> str:
    """
    Bộ đọc dự phòng cục bộ cho file .docx khi Docling Serve chưa bật hoặc gặp 504 Gateway Timeout.
    Giữ nguyên phân cấp tiêu đề (Heading -> # Markdown) và cấu trúc bảng biểu theo đúng thứ tự xuất hiện.
    """
    import docx
    from docx.document import Document as _Document
    from docx.oxml.text.paragraph import CT_P
    from docx.oxml.table import CT_Tbl
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    def _iter_block_items(parent):
        parent_elm = parent.element.body if isinstance(parent, _Document) else parent._tc
        for child in parent_elm.iterchildren():
            if isinstance(child, CT_P):
                yield Paragraph(child, parent)
            elif isinstance(child, CT_Tbl):
                yield Table(child, parent)

    doc = docx.Document(file_path)
    lines: List[str] = []

    for block in _iter_block_items(doc):
        if isinstance(block, Paragraph):
            text = block.text.strip()
            if not text:
                continue
            style_name = (block.style.name or "").lower()
            if "heading 1" in style_name or style_name == "title":
                lines.append(f"# {text}")
            elif "heading 2" in style_name:
                lines.append(f"## {text}")
            elif "heading 3" in style_name:
                lines.append(f"### {text}")
            elif "heading 4" in style_name:
                lines.append(f"#### {text}")
            else:
                lines.append(text)

        elif isinstance(block, Table):
            if not block.rows:
                continue
            header_cells = [
                cell.text.strip().replace("\n", " ").replace("|", "\\|")
                for cell in block.rows[0].cells
            ]
            lines.append("| " + " | ".join(header_cells) + " |")
            lines.append("| " + " | ".join("---" for _ in header_cells) + " |")

            for row in block.rows[1:]:
                row_cells = [
                    cell.text.strip().replace("\n", " ").replace("|", "\\|")
                    for cell in row.cells
                ]
                lines.append("| " + " | ".join(row_cells) + " |")
            lines.append("")

    md_output = "\n\n".join(lines).strip()
    if not md_output:
        raise ValueError(f"Không trích xuất được nội dung văn bản từ file DOCX: {file_path}")
    return md_output


def _fallback_parse_pdf(file_path: str) -> str:
    """
    Bộ đọc dự phòng cục bộ cho file .pdf dạng văn bản (text-based PDF)
    khi container Docling Serve chưa khởi động hoặc bị quá tải.
    """
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise RuntimeError(
            "Thiếu thư viện pypdf. Chạy: .venv\\Scripts\\python.exe -m pip install pypdf==5.1.0"
        ) from exc

    reader = PdfReader(file_path)
    pages_md: List[str] = []

    for idx, page in enumerate(reader.pages, start=1):
        text = (page.extract_text() or "").strip()
        if text:
            pages_md.append(f"## Page {idx}\n\n{text}")

    md_output = "\n\n".join(pages_md).strip()
    if not md_output:
        raise ValueError(
            f"File PDF này là bản scan dạng hình ảnh (không có lớp văn bản). "
            f"Vui lòng khởi động Docker container 'presales_docling' để chạy OCR: {file_path}"
        )
    return md_output


def _parse_xlsx(file_path: str) -> str:
    from openpyxl import load_workbook

    workbook = load_workbook(file_path, read_only=True, data_only=True)
    sheets: List[str] = []
    try:
        for worksheet in workbook.worksheets:
            rows = []
            for row_index, row in enumerate(worksheet.iter_rows(values_only=True), start=1):
                cells = [str(value).replace("\n", " ").replace("|", "\\|") if value is not None else "" for value in row]
                while cells and not cells[-1]:
                    cells.pop()
                if cells:
                    rows.append((row_index, cells))
            if not rows:
                continue

            width = max(len(cells) for _, cells in rows)
            lines = [f"# Sheet: {worksheet.title}"]
            lines.append("| " + " | ".join(["Dòng"] + [f"Cột {idx}" for idx in range(1, width + 1)]) + " |")
            lines.append("| " + " | ".join(["---"] * (width + 1)) + " |")
            for row_index, cells in rows:
                cells += [""] * (width - len(cells))
                lines.append("| " + " | ".join([str(row_index)] + cells) + " |")
            sheets.append("\n".join(lines))
    finally:
        workbook.close()

    if not sheets:
        raise ValueError(f"Không tìm thấy dữ liệu trong file Excel: {file_path}")
    return "\n\n".join(sheets)


def convert_file_to_markdown(file_path: str) -> str:
    """
    Gửi file PDF / DOCX tới Docling Serve API và nhận về chuỗi Markdown sạch,
    giữ nguyên cấu trúc tiêu đề và bảng biểu.
    Tự động chuyển sang bộ đọc cục bộ (.docx / .pdf) nếu Docling Serve chưa bật hoặc timeout.
    """
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"Không tìm thấy tài liệu: {file_path}")

    ext = path.suffix.lower()
    if ext == ".xlsx":
        return _parse_xlsx(str(path))
    if ext not in {".docx", ".pdf"}:
        raise ValueError(f"Định dạng không hỗ trợ: {ext}")

    url = f"{DOCLING_API_URL.rstrip('/')}/v1/convert/file"

    # Tắt OCR với file .docx để Docling xử lý nhanh trong vài giây, tránh 504 Timeout
    data = {
        "to_formats": ["md"],
        "do_ocr": "false" if ext == ".docx" else "true",
        "do_table_structure": "true",
    }

    try:
        with open(path, "rb") as f:
            files = {"files": (path.name, f, "application/octet-stream")}
            with httpx.Client(timeout=httpx.Timeout(120.0, connect=10.0)) as client:
                response = client.post(url, files=files, data=data)
                response.raise_for_status()
                result = response.json()

        doc_data = result.get("document", {})
        md_content = doc_data.get("md_content", "")
        if not md_content:
            raise ValueError(f"Docling không trích xuất được nội dung từ file: {path.name}")
        return md_content

    except (httpx.ReadTimeout, httpx.ConnectTimeout, httpx.ConnectError, httpx.HTTPStatusError) as exc:
        if ext == ".docx":
            print(f"⚠️ Docling Serve không khả dụng/timeout ({exc}). Chuyển sang bộ đọc DOCX cục bộ...")
            return _fallback_parse_docx(str(path))
        if ext == ".pdf":
            print(f"⚠️ Docling Serve không khả dụng/timeout ({exc}). Chuyển sang bộ đọc PDF cục bộ...")
            return _fallback_parse_pdf(str(path))
        raise


def chunk_markdown_by_headers(
    md_text: str,
    max_chunk_chars: int = 2500,
    overlap_chars: int = 250,
) -> List[Dict[str, Any]]:
    """
    Chia nhỏ Markdown theo phân cấp tiêu đề (#, ##, ###).
    - Giữ nguyên Breadcrumb đường dẫn mục (VD: '1. Quản lý Kho > 1.2 Nhập kho').
    - Không cắt ngang giữa một bảng Markdown (| ... |).
    - Giữ số trang nguồn nếu parser cung cấp tiêu đề Page/Trang.
    """
    lines = md_text.splitlines()
    sections: List[Dict[str, Any]] = []

    header_stack = {1: "", 2: "", 3: "", 4: ""}
    current_lines = []
    current_section_ref = "Tổng quan"
    current_page = None
    current_sheet = None

    header_pattern = re.compile(r"^(#{1,4})\s+(.*)")
    page_pattern = re.compile(r"^(?:page|trang)\s+(\d+)\b", re.IGNORECASE)
    sheet_pattern = re.compile(r"^sheet:\s*(.+)$", re.IGNORECASE)

    for line in lines:
        match = header_pattern.match(line.strip())
        if match:
            content_str = "\n".join(current_lines).strip()
            if content_str:
                sections.append({
                    "section_ref": current_section_ref,
                    "content": content_str,
                    "source_page": current_page,
                    "source_sheet": current_sheet,
                })
                current_lines = []

            level = len(match.group(1))
            title = match.group(2).strip()
            page_match = page_pattern.match(title)
            if page_match:
                current_page = int(page_match.group(1))
            sheet_match = sheet_pattern.match(title)
            if sheet_match:
                current_sheet = sheet_match.group(1).strip()
            header_stack[level] = title
            for l in range(level + 1, 5):
                header_stack[l] = ""

            active_headers = [header_stack[l] for l in range(1, level + 1) if header_stack[l]]
            current_section_ref = " > ".join(active_headers)
        else:
            current_lines.append(line)

    last_content = "\n".join(current_lines).strip()
    if last_content:
        sections.append({
            "section_ref": current_section_ref,
            "content": last_content,
            "source_page": current_page,
            "source_sheet": current_sheet,
        })

    final_chunks = []
    for sec in sections:
        text = sec["content"]
        ref = sec["section_ref"]
        source_page = sec.get("source_page")

        if len(text) <= max_chunk_chars:
            enriched_text = f"[Mục: {ref}]\n{text}"
            final_chunks.append({
                "section_ref": ref,
                "content": enriched_text,
                "source_page": source_page,
                "source_sheet": sec.get("source_sheet"),
            })
        else:
            paragraphs = text.split("\n\n")
            buffer = ""
            part_idx = 1

            for para in paragraphs:
                if len(buffer) + len(para) + 2 <= max_chunk_chars:
                    buffer = f"{buffer}\n\n{para}".strip()
                else:
                    if buffer:
                        final_chunks.append({
                            "section_ref": f"{ref} (Phần {part_idx})",
                            "content": f"[Mục: {ref} - Phần {part_idx}]\n{buffer}",
                            "source_page": source_page,
                            "source_sheet": sec.get("source_sheet"),
                        })
                        part_idx += 1
                    if not buffer.endswith("|"):
                        overlap = buffer[-overlap_chars:] if len(buffer) > overlap_chars else ""
                        buffer = f"{overlap}\n\n{para}".strip()
                    else:
                        buffer = para

            if buffer:
                final_chunks.append({
                    "section_ref": f"{ref} (Phần {part_idx})",
                    "content": f"[Mục: {ref} - Phần {part_idx}]\n{buffer}",
                    "source_page": source_page,
                    "source_sheet": sec.get("source_sheet"),
                })

    return final_chunks