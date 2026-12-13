from pathlib import Path
import re
from typing import Iterable


MAX_UPLOAD_BYTES = 25 * 1024 * 1024
ALLOWED_EXTENSIONS = {".pdf", ".docx", ".xlsx"}


def safe_filename(filename: str) -> str:
    filename = Path(filename or "document").name
    stem, suffix = Path(filename).stem, Path(filename).suffix.lower()
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", stem).strip("_-. ")
    stem = stem[:170] or "document"
    return f"{stem}{suffix}"


def validate_upload(filename: str, size: int, allowed_extensions: Iterable[str] = ALLOWED_EXTENSIONS) -> tuple[str, str | None]:
    clean_name = safe_filename(filename)
    suffix = Path(clean_name).suffix.lower()
    if suffix not in set(allowed_extensions):
        return clean_name, "Chỉ hỗ trợ tải lên file DOCX, PDF hoặc XLSX."
    if size <= 0:
        return clean_name, "File tải lên đang trống."
    if size > MAX_UPLOAD_BYTES:
        return clean_name, f"File vượt giới hạn {MAX_UPLOAD_BYTES // (1024 * 1024)} MB."
    return clean_name, None
