import os
import sys
import time
import hashlib
import json
from io import BytesIO
from pathlib import Path

# Đảm bảo thư mục gốc dự án (presales-ai-agent) luôn nằm trong sys.path
ROOT_DIR = Path(__file__).resolve().parents[2]
KB_DOCS_DIR = ROOT_DIR / "storage" / "kb_docs"
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import uuid
import pandas as pd
import psycopg
import streamlit as st
from dotenv import load_dotenv

from app.graph.workflow import get_compiled_graph, get_langfuse_handler
from app.graph.nodes import calculate_pricing_node
from app.graph.schemas import ComplianceStatus, GapAnalysisItem, ProjectScaleMetrics
from app.export.excel_exporter import (
    EXCEL_REPORT_SHEETS,
    generate_presales_excel_report,
    validate_excel_report_template,
)
from app.export.proposal_exporter import generate_proposal_docx
from app.export.proposal_exporter import validate_proposal_docx_template
from app.ui.job_runner import (
    start_background_analysis,
    get_job,
    start_background_ingest,
    get_ingest_job,
)
from app.ingestion.ingest_pipeline import (
    DEFAULT_KB_MODULES,
    add_knowledge_module,
    activate_kb_document_version,
    list_knowledge_modules,
    list_kb_documents,
    get_kb_document_chunks,
    list_kb_document_versions,
    delete_kb_document,
)
from app.core.upload_guard import validate_upload
from app.core.analysis_cases import (
    build_analysis_fingerprint,
    find_analysis_cases,
    fingerprint_knowledge_documents,
    get_analysis_case,
    get_pricing_revision,
    list_recent_analysis_cases,
    register_analysis_case,
    save_analysis_outputs,
    update_analysis_case_status,
)
from app.core.report_templates import (
    add_report_template,
    get_default_report_template,
    get_report_template,
    list_report_templates,
    set_default_report_template,
)
from app.core.auth import AuthenticatedUser, user_from_oidc_claims
from app.core.audit import list_audit_events, record_audit_event
from app.core.pricing_admin import (
    approve_pricing_norm,
    list_pricing_norm_history,
    list_pricing_norms,
    save_pricing_norm_edits,
)
from app.core.background_jobs import (
    get_background_job,
    list_recent_background_jobs,
)


def _create_kb_module_from_confirmation() -> None:
    if not st.session_state.get("kb_confirm_new_module"):
        return

    module_name = st.session_state.get("kb_new_module_name", "").strip()
    try:
        saved_module, created = add_knowledge_module(module_name)
    except (ValueError, psycopg.Error, RuntimeError) as module_error:
        st.session_state["_kb_module_create_error"] = str(module_error)
    else:
        st.session_state["_kb_module_to_select"] = saved_module
        st.session_state["_kb_module_created_notice"] = (
            "success" if created else "info",
            (
                f"Đã thêm phân hệ “{saved_module}” vào danh mục."
                if created
                else f"Phân hệ “{saved_module}” đã có trong danh mục."
            ),
        )

    st.session_state["kb_confirm_new_module"] = False
    st.session_state["kb_new_module_name"] = ""


load_dotenv()

st.set_page_config(
    page_title="Presales AI Agent — Phân tích HSMT & lập dự toán",
    page_icon="📊",
    layout="wide",
)

auth_mode = os.getenv("PRESALES_AUTH_MODE", "oidc").strip().casefold()
app_password = os.getenv("STREAMLIT_APP_PASSWORD", "").strip()
if auth_mode == "oidc":
    if not hasattr(st, "login"):
        st.error("Đăng nhập OIDC yêu cầu Streamlit 1.42 trở lên.")
        st.stop()
    oidc_user = None
    try:
        oidc_user = getattr(st, "user", None)
        if oidc_user is None:
            oidc_user = getattr(st, "experimental_user", None)
        if oidc_user is None:
            raise AttributeError("Streamlit user API is unavailable")
        oidc_logged_in = oidc_user.is_logged_in
    except AttributeError:
        st.error(
            "Chưa cấu hình OIDC. Hãy sao chép "
            ".streamlit/secrets.toml.example thành secrets.toml và khai báo thông tin IdP."
        )
        st.stop()
    if not oidc_logged_in:
        st.title("Đăng nhập hệ thống")
        st.caption("Đăng nhập qua nhà cung cấp danh tính OIDC của tổ chức.")
        st.button("Đăng nhập OIDC", on_click=st.login, type="primary")
        st.stop()
    try:
        current_user = user_from_oidc_claims(dict(oidc_user))
    except ValueError as auth_error:
        st.error(f"Không thể xác định danh tính OIDC: {auth_error}")
        st.stop()
    if not current_user.roles:
        st.error(
            "Tài khoản đã đăng nhập nhưng chưa được cấp vai trò ứng dụng. "
            "Liên hệ quản trị viên để cấu hình claim vai trò trong IdP."
        )
        st.stop()
elif auth_mode == "password":
    if "authenticated" not in st.session_state:
        st.session_state.authenticated = False
    if not st.session_state.authenticated:
        st.title("Đăng nhập hệ thống")
        password = st.text_input("Mật khẩu dùng chung (chỉ dùng tạm thời)", type="password")
        if st.button("Đăng nhập", type="primary"):
            if app_password and password == app_password:
                st.session_state.authenticated = True
                st.rerun()
            else:
                st.error("Mật khẩu không đúng.")
        st.stop()
    legacy_role = os.getenv("PRESALES_PASSWORD_ROLE", "admin").strip().casefold()
    if legacy_role not in {"admin", "analyst", "approver", "pricing_manager", "knowledge_manager"}:
        st.error("PRESALES_PASSWORD_ROLE không phải vai trò hợp lệ.")
        st.stop()
    current_user = AuthenticatedUser(
        subject="shared-password",
        email="",
        name="Tài khoản dùng chung",
        roles=frozenset({legacy_role}),
    )
else:
    st.error("PRESALES_AUTH_MODE chỉ chấp nhận 'oidc' hoặc 'password'.")
    st.stop()

st.sidebar.caption(f"Người dùng: {current_user.name}")
st.sidebar.caption(f"Vai trò: {', '.join(sorted(current_user.roles))}")
if current_user.has_permission("audit:read"):
    with st.sidebar.expander("Tác vụ gần đây"):
        try:
            recent_jobs = list_recent_background_jobs(limit=30)
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "Loại": row["job_type"],
                            "Trạng thái": row["status"],
                            "Tiến trình": (
                                f"{row['progress_current']}/{row['progress_total']}"
                                if row["progress_total"]
                                else row["status_text"]
                            ),
                            "Thời gian": row["created_at"],
                            "Lỗi": row["error_message"] or "",
                        }
                        for row in recent_jobs
                    ]
                ),
                use_container_width=True,
                hide_index=True,
            )
            recoverable_jobs = [
                row
                for row in recent_jobs
                if row["job_type"] == "KNOWLEDGE_INGEST"
                and row["status"] in {"INTERRUPTED", "FAILED", "STOPPED"}
            ]
            if recoverable_jobs:
                selected_job_id = st.selectbox(
                    "Nạp tri thức cần tiếp tục",
                    options=[row["job_id"] for row in recoverable_jobs],
                    key="recoverable_ingest_job",
                )
                if st.button(
                    "Tiếp tục nạp từ phần đã lưu",
                    use_container_width=True,
                    disabled=not current_user.has_permission("knowledge:ingest"),
                ):
                    saved_job = get_background_job(selected_job_id)
                    payload = (saved_job or {}).get("payload", {})
                    file_items = [
                        (str(path), str(name))
                        for path, name in payload.get("file_items", [])
                    ]
                    missing_files = [path for path, _ in file_items if not Path(path).is_file()]
                    if not file_items or missing_files:
                        st.error(
                            "Không thể tiếp tục vì thiếu tệp nguồn: "
                            + ", ".join(missing_files or ["không có dữ liệu tệp"])
                        )
                    else:
                        new_job_id = f"ing_{uuid.uuid4().hex[:8]}"
                        start_background_ingest(
                            job_id=new_job_id,
                            file_items=file_items,
                            module_name=payload["module_name"],
                            doc_type=payload["doc_type"],
                            version=payload["version"],
                            resume_existing=True,
                            extra_metadata=payload.get("extra_metadata") or {},
                        )
                        st.session_state.ingest_job_id = new_job_id
                        st.rerun()
        except psycopg.Error as job_error:
            st.error(f"Không thể tải trạng thái tác vụ: {job_error}")
if auth_mode == "oidc":
    st.sidebar.button("Đăng xuất", on_click=st.logout, use_container_width=True)

# Khởi tạo Session State
if "thread_id" not in st.session_state:
    st.session_state.thread_id = None
if "bid_name" not in st.session_state:
    st.session_state.bid_name = "Goi_Thau_Demo"
if "bid_name_input" not in st.session_state:
    st.session_state.bid_name_input = "He_Thong_eOffice_Doanh_Nghiep"
if "industry_input" not in st.session_state:
    st.session_state.industry_input = ""
if "target_module_choice" not in st.session_state:
    st.session_state.target_module_choice = "All"
if "excel_path" not in st.session_state:
    st.session_state.excel_path = None
if "docx_path" not in st.session_state:
    st.session_state.docx_path = None
if "ingest_job_id" not in st.session_state:
    st.session_state.ingest_job_id = None


def restore_analysis_case(case: dict) -> None:
    job = get_job(case["thread_id"])
    if case["status"] == "running" and not (job and job.is_running):
        update_analysis_case_status(case["thread_id"], "interrupted")
        case["status"] = "interrupted"
    st.session_state.thread_id = case["thread_id"]
    st.session_state.bid_name = case["bid_name"]
    st.session_state.bid_name_input = case["bid_name"]
    st.session_state.industry_input = case["industry"]
    st.session_state.target_module_choice = case["target_module"] or "All"
    st.session_state.excel_path = case["excel_path"]
    st.session_state.docx_path = case["docx_path"]


def queue_analysis_case_restore(case: dict) -> None:
    st.session_state["_pending_analysis_case_restore"] = case
    st.rerun()


pending_analysis_case = st.session_state.pop("_pending_analysis_case_restore", None)
if pending_analysis_case:
    restore_analysis_case(pending_analysis_case)

active_job = get_job(st.session_state.thread_id) if st.session_state.thread_id else None
is_job_running = bool(active_job and active_job.is_running)

active_ingest = get_ingest_job(st.session_state.ingest_job_id) if st.session_state.ingest_job_id else None
is_ingesting = bool(active_ingest and active_ingest.is_running)

# Lấy danh mục phân hệ từ DB để dùng chung khi nạp tài liệu và phân tích.
try:
    _existing_kb = list_kb_documents()
    AVAILABLE_MODULES = list_knowledge_modules()
    _knowledge_revision = fingerprint_knowledge_documents(_existing_kb)
except psycopg.Error as knowledge_error:
    _existing_kb = []
    AVAILABLE_MODULES = DEFAULT_KB_MODULES
    _knowledge_revision = None
    st.error(f"Không thể đọc danh mục phân hệ từ cơ sở dữ liệu: {knowledge_error}")

if current_user.has_permission("history:read"):
    try:
        _recent_analysis_cases = list_recent_analysis_cases()
        _analysis_case_error = None
    except psycopg.Error:
        _recent_analysis_cases = []
        _analysis_case_error = "Không thể tải lịch sử phân tích. Hãy kiểm tra kết nối PostgreSQL."
else:
    _recent_analysis_cases = []
    _analysis_case_error = None

current_analysis_case = None
if st.session_state.thread_id:
    try:
        current_analysis_case = get_analysis_case(st.session_state.thread_id)
    except psycopg.Error:
        current_analysis_case = None


def report_template_for_case(case: dict, template_type: str) -> dict:
    template_id_key = "excel_template_id" if template_type == "EXCEL" else "proposal_template_id"
    saved_template = get_report_template(case.get(template_id_key)) if case else None
    return saved_template or get_default_report_template(template_type)


def report_template_path(template: dict) -> str:
    file_path = template.get("file_path")
    if not file_path:
        return ""
    template_file = Path(file_path)
    if not template_file.is_file():
        raise FileNotFoundError(f"Không tìm thấy tệp mẫu: {template_file}")

    expected_hash = template.get("file_sha256")
    if expected_hash:
        digest = hashlib.sha256()
        with template_file.open("rb") as template_stream:
            for chunk in iter(lambda: template_stream.read(1024 * 1024), b""):
                digest.update(chunk)
        if digest.hexdigest() != expected_hash:
            raise ValueError(f"Tệp mẫu đã thay đổi ngoài hệ thống: {template_file}")
    return str(template_file)


# =============================================================================
# FRAGMENT CẬP NHẬT CỤC BỘ TIẾN TRÌNH (KHÔNG LÀM MỜ / GIẬT TOÀN TRANG)
# =============================================================================
@st.fragment(run_every=1.5)
def render_analysis_progress_fragment(thread_id: str):
    """Chỉ làm mới cục bộ khung tiến trình phân tích HSMT, giữ toàn trang đứng yên sắc nét."""
    job = get_job(thread_id)
    if not job:
        return

    elapsed_sec = int(time.time() - job.start_time)

    if job.is_running:
        with st.container(border=True):
            prog_col1, prog_col2 = st.columns([4, 1])
            with prog_col1:
                st.subheader(f"⏳ Đang phân tích hồ sơ... (⏱️ {elapsed_sec} giây)")
                st.write(job.status_text)
                if job.total_batches > 0:
                    ratio = min(1.0, job.completed_batches / job.total_batches)
                    st.progress(ratio)
                else:
                    st.progress(0.15)
            with prog_col2:
                st.write("")
                st.write("")
                if st.button(
                    "⏹️ Dừng phân tích",
                    key=f"stop_bid_{thread_id}",
                    type="secondary",
                    use_container_width=True,
                    disabled=job.stop_requested,
                ):
                    job.request_stop()
                    st.rerun(scope="fragment")
    else:
        # Vừa chạy xong hoặc vừa bấm dừng -> rerun toàn trang 1 lần duy nhất để mở bảng Review HITL
        if not st.session_state.get(f"_bid_done_rerun_{thread_id}"):
            st.session_state[f"_bid_done_rerun_{thread_id}"] = True
            st.rerun()

        if job.stop_requested:
            st.warning(
                f"⏹️ **Đã dừng phân tích sau {elapsed_sec} giây.** "
                "Các hạng mục đã xử lý xong trước thời điểm dừng vẫn được giữ nguyên bên dưới để bạn kiểm duyệt hoặc xuất Excel."
            )
        elif job.error_message:
            st.error(f"❌ Quá trình phân tích gặp sự cố: {job.error_message}")


@st.fragment(run_every=1.5)
def render_ingest_progress_fragment(ingest_job_id: str):
    """Chỉ làm mới cục bộ thanh tiến trình nạp tri thức, giữ bảng danh sách bên dưới đứng yên rõ nét."""
    job = get_ingest_job(ingest_job_id)
    if not job:
        return

    elapsed_ing = int(time.time() - job.start_time)

    if job.is_running:
        with st.container(border=True):
            c1, c2 = st.columns([4, 1])
            with c1:
                st.subheader(f"⏳ Đang nạp tri thức vào PostgreSQL... (⏱️ {elapsed_ing} giây)")
                st.write(job.status_text)
                ratio = (
                    min(1.0, job.current_chunks / job.total_chunks)
                    if job.total_chunks > 0
                    else 0.1
                )
                st.progress(ratio)
            with c2:
                st.write("")
                st.write("")
                if st.button(
                    "⏹️ Dừng nạp dữ liệu",
                    key=f"stop_ing_{ingest_job_id}",
                    type="secondary",
                    use_container_width=True,
                    disabled=job.stop_requested,
                ):
                    job.request_stop()
                    st.rerun(scope="fragment")
    else:
        # Vừa nạp xong hoặc vừa bấm dừng -> rerun toàn trang 1 lần duy nhất để cập nhật bảng danh sách mới
        if not st.session_state.get(f"_ing_done_rerun_{ingest_job_id}"):
            st.session_state[f"_ing_done_rerun_{ingest_job_id}"] = True
            st.rerun()

        if job.stop_requested:
            st.warning(job.status_text)
        elif job.error_message:
            st.error(job.status_text)
        elif job.completed_files:
            st.success(f"{job.status_text} ({', '.join(job.completed_files)})")


# =============================================================================
# SIDEBAR: CẤU HÌNH GÓI THẦU & TẢI LÊN HSMT
# =============================================================================
with st.sidebar:
    st.title("⚙️ Cấu hình gói thầu")
    if _analysis_case_error:
        st.warning(_analysis_case_error)
    status_labels = {
        "running": "đang chạy",
        "pending_review": "chờ duyệt",
        "approved": "đã duyệt",
        "failed": "lỗi",
        "stopped": "đã dừng",
        "interrupted": "bị gián đoạn",
    }
    if _recent_analysis_cases:
        cases_by_id = {row["thread_id"]: row for row in _recent_analysis_cases}

        def format_case_option(thread_id: str) -> str:
            case = cases_by_id[thread_id]
            updated = case["updated_at"].strftime("%Y-%m-%d %H:%M")
            return (
                f'{case["bid_name"]} · {case["source_name"]} · '
                f'{status_labels.get(case["status"], case["status"])} · {updated}'
            )

        with st.expander("Mở hồ sơ đã phân tích"):
            selected_case_id = st.selectbox(
                "Lịch sử phân tích",
                options=list(cases_by_id),
                format_func=format_case_option,
                key="recent_analysis_case",
                disabled=is_job_running,
            )
            if st.button(
                "Mở hồ sơ đã lưu",
                key="open_recent_analysis_case",
                use_container_width=True,
                disabled=is_job_running,
            ):
                selected_case = get_analysis_case(selected_case_id)
                if selected_case:
                    queue_analysis_case_restore(selected_case)

    bid_name_input = st.text_input(
        "Tên dự án / gói thầu",
        key="bid_name_input",
        disabled=is_job_running,
    )
    industry_input = st.text_input(
        "Lĩnh vực dự án",
        placeholder="Hành chính công, Logistics, Y tế...",
        key="industry_input",
        disabled=is_job_running,
    )
    target_module_options = ["All"] + AVAILABLE_MODULES
    if st.session_state.target_module_choice not in target_module_options:
        target_module_options.append(st.session_state.target_module_choice)
    target_module = st.selectbox(
        "Phân hệ sản phẩm trọng tâm",
        options=target_module_options,
        key="target_module_choice",
        disabled=is_job_running,
        help="Chọn 'All' để AI đối chiếu trên toàn bộ các phân hệ có trong kho tri thức.",
    )
    max_concurrency = st.slider(
        "Số luồng xử lý song song (workers)",
        min_value=1,
        max_value=5,
        value=2,
        disabled=is_job_running,
        help="Giữ mức 2 khi chạy Google AI Studio Free Tier, tăng lên 5 khi dùng Pay-as-you-go.",
    )

    st.divider()
    uploaded_file = st.file_uploader(
        "Tải lên hồ sơ mời thầu (DOCX / PDF / XLSX)",
        type=["docx", "pdf", "xlsx"],
        disabled=is_job_running,
    )

    uploaded_sha256 = None
    upload_analysis_fingerprint = None
    matching_analysis_cases = []
    previous_source_cases = []
    selected_saved_case_id = None
    open_saved_case_btn = False
    if uploaded_file and _knowledge_revision is not None:
        uploaded_sha256 = hashlib.sha256(uploaded_file.getbuffer()).hexdigest()
        upload_analysis_fingerprint = build_analysis_fingerprint(
            source_sha256=uploaded_sha256,
            source_format=Path(uploaded_file.name).suffix,
            target_module=None if target_module == "All" else target_module,
            industry=industry_input.strip(),
            knowledge_revision=_knowledge_revision,
        )
        try:
            previous_source_cases = find_analysis_cases(source_sha256=uploaded_sha256)
            matching_analysis_cases = [
                case
                for case in previous_source_cases
                if case["analysis_fingerprint"] == upload_analysis_fingerprint
            ]
        except psycopg.Error:
            st.warning("Không thể kiểm tra kết quả cũ. Hãy kiểm tra kết nối PostgreSQL.")

    if matching_analysis_cases or previous_source_cases:
        cases_to_open = matching_analysis_cases or previous_source_cases
        matches_by_id = {row["thread_id"]: row for row in cases_to_open}

        def format_matching_case(thread_id: str) -> str:
            case = matches_by_id[thread_id]
            return f'{case["bid_name"]} · {status_labels.get(case["status"], case["status"])}'

        if matching_analysis_cases:
            st.info("Đã có kết quả với cùng nội dung HSMT và cấu hình phân tích.")
        else:
            st.warning(
                "Đã có phân tích cho tệp này nhưng cấu hình, model hoặc kho tri thức đã thay đổi. "
                "Bạn có thể mở bản cũ hoặc tạo phân tích mới."
            )
        selected_saved_case_id = st.selectbox(
            "Chọn kết quả đã lưu",
            options=list(matches_by_id),
            format_func=format_matching_case,
            key="matching_analysis_case",
            disabled=is_job_running,
        )
        open_saved_case_btn = st.button(
            "Mở kết quả đã lưu" if matching_analysis_cases else "Mở bản phân tích cũ",
            key="open_matching_analysis_case",
            use_container_width=True,
            disabled=is_job_running,
        )

    start_btn = st.button(
        "🚀 Phân tích HSMT mới" if matching_analysis_cases else "🚀 Bắt đầu phân tích HSMT",
        type="primary",
        use_container_width=True,
        disabled=is_job_running or not current_user.has_permission("analysis:run"),
    )
    if not current_user.has_permission("analysis:run"):
        st.caption("Tài khoản hiện tại không có quyền chạy phân tích HSMT.")

    if st.session_state.thread_id:
        st.info(f"🔑 Mã phiên làm việc (Thread ID):\n`{st.session_state.thread_id}`")

# =============================================================================
# HEADER CHÍNH & ĐIỀU HƯỚNG 2 TAB
# =============================================================================
st.title("📊 Trợ lý Presales AI — đối chiếu tuân thủ & dự toán thầu")
st.caption("LangGraph multi-agent • pgvector + PostgreSQL full-text hybrid retrieval • human-in-the-loop")

tab_bid, tab_kb, tab_templates, tab_pricing = st.tabs([
    "📊 Phân tích HSMT & lập dự toán",
    "📚 Quản lý kho tri thức sản phẩm (RAG)",
    "📄 Quản lý mẫu báo cáo",
    "💰 Quản lý định mức",
])

if st.session_state.ingest_job_id:
    render_ingest_progress_fragment(st.session_state.ingest_job_id)

# =============================================================================
# TAB 1: LUỒNG PHÂN TÍCH HSMT, KIỂM DUYỆT HITL & XUẤT EXCEL
# =============================================================================
with tab_bid:
    if open_saved_case_btn and selected_saved_case_id:
        selected_case = next(
            case
            for case in cases_to_open
            if case["thread_id"] == selected_saved_case_id
        )
        queue_analysis_case_restore(selected_case)

    if start_btn:
        if not uploaded_file:
            st.error("Vui lòng tải lên file Hồ sơ mời thầu (.docx hoặc .pdf) ở thanh bên trái trước khi chạy.")
        else:
            clean_name, upload_error = validate_upload(uploaded_file.name, len(uploaded_file.getbuffer()))
            if upload_error:
                st.error(upload_error)
            elif _knowledge_revision is None:
                st.error("Không thể đọc phiên bản kho tri thức; hãy kiểm tra kết nối PostgreSQL trước khi phân tích.")
            else:
                upload_bytes = uploaded_file.getvalue()
                source_sha256 = hashlib.sha256(upload_bytes).hexdigest()
                source_format = Path(clean_name).suffix.lower()
                saved_path = ROOT_DIR / "storage" / "uploads" / f"{source_sha256}{source_format}"
                saved_path.parent.mkdir(parents=True, exist_ok=True)
                if saved_path.exists():
                    if hashlib.sha256(saved_path.read_bytes()).hexdigest() != source_sha256:
                        st.error("Tệp lưu theo mã nội dung không khớp; không thể bắt đầu phân tích an toàn.")
                        st.stop()
                else:
                    saved_path.write_bytes(upload_bytes)

                target_module_value = None if target_module == "All" else target_module
                analysis_fingerprint = build_analysis_fingerprint(
                    source_sha256=source_sha256,
                    source_format=source_format,
                    target_module=target_module_value,
                    industry=industry_input.strip(),
                    knowledge_revision=_knowledge_revision,
                )
                try:
                    pricing_revision = get_pricing_revision()
                    new_thread_id = f"bid_{uuid.uuid4().hex[:8]}"
                    register_analysis_case(
                        thread_id=new_thread_id,
                        analysis_fingerprint=analysis_fingerprint,
                        source_sha256=source_sha256,
                        source_name=clean_name,
                        source_path=str(saved_path),
                        bid_name=bid_name_input,
                        target_module=target_module_value,
                        industry=industry_input.strip(),
                        knowledge_revision=_knowledge_revision,
                        pricing_revision=pricing_revision,
                    )
                except psycopg.Error as db_err:
                    st.error(f"Không thể lưu hồ sơ phân tích vào PostgreSQL: {db_err}")
                    st.stop()

                st.session_state.thread_id = new_thread_id
                st.session_state.bid_name = bid_name_input
                st.session_state.excel_path = None
                st.session_state.docx_path = None

                try:
                    record_audit_event(
                        actor=current_user,
                        action="analysis.requested",
                        resource_type="analysis_case",
                        resource_id=new_thread_id,
                        details={
                            "bid_name": bid_name_input,
                            "source_name": clean_name,
                            "analysis_fingerprint": analysis_fingerprint,
                        },
                    )
                    start_background_analysis(
                        thread_id=new_thread_id,
                        bid_name=bid_name_input,
                        rfp_file_path=str(saved_path),
                        target_module=target_module_value,
                        max_concurrency=max_concurrency,
                        industry=industry_input.strip(),
                    )
                except (psycopg.Error, RuntimeError) as job_error:
                    try:
                        update_analysis_case_status(
                            new_thread_id,
                            "failed",
                            str(job_error),
                        )
                    except psycopg.Error as status_error:
                        st.error(
                            f"Không thể khởi chạy tác vụ: {job_error}. "
                            f"Không thể cập nhật trạng thái hồ sơ: {status_error}"
                        )
                    else:
                        st.error(f"Không thể khởi chạy tác vụ phân tích: {job_error}")
                    st.stop()
                st.rerun()

    if st.session_state.thread_id:
        render_analysis_progress_fragment(st.session_state.thread_id)

    if st.session_state.thread_id and not is_job_running:
        config = {
            "configurable": {"thread_id": st.session_state.thread_id},
            "callbacks": [get_langfuse_handler(session_id=st.session_state.thread_id)],
        }

        with get_compiled_graph() as graph:
            snapshot = graph.get_state(config)

        if snapshot and snapshot.values:
            values = snapshot.values
            extracted_reqs = values.get("extracted_reqs", [])
            gap_results: list[GapAnalysisItem] = values.get("gap_results", [])
            preliminary_quote = values.get("preliminary_quote")
            low_conf_ids = set(values.get("low_confidence_ids", []))
            scale_metrics = values.get("scale_metrics")
            if not isinstance(scale_metrics, ProjectScaleMetrics):
                scale_metrics = ProjectScaleMetrics(**(scale_metrics or {}))
            pricing_quote = (
                current_analysis_case.get("pricing_quote")
                if current_analysis_case and current_analysis_case["status"] == "approved"
                else None
            ) or values.get("pricing_quote")
            legacy_sizing_unconfirmed = bool(
                pricing_quote
                and pricing_quote.get("pricing_status") == "APPROVED"
                and not scale_metrics.sizing_confirmed
            )
            if legacy_sizing_unconfirmed:
                pricing_quote = {
                    **pricing_quote,
                    "pricing_status": "PROVISIONAL",
                    "assumptions": [
                        *pricing_quote.get("assumptions", []),
                        "Thông số quy mô chưa được người phụ trách xác nhận; "
                        "dự toán cũ được chuyển về trạng thái sơ bộ.",
                    ],
                }

            if current_analysis_case:
                if (
                    _knowledge_revision
                    and current_analysis_case["knowledge_revision"] != _knowledge_revision
                ):
                    st.warning(
                        "Kho tri thức đã thay đổi kể từ lần phân tích này. Kết quả đang mở là bản lưu cũ; "
                        "hãy tạo phân tích mới nếu cần đối chiếu với tri thức hiện tại."
                    )

                if current_analysis_case["status"] == "failed":
                    st.warning(
                        f'Phân tích này đã gặp lỗi: {current_analysis_case["error_message"] or "không rõ nguyên nhân"}.'
                    )

                if current_analysis_case["status"] == "approved":
                    current_pricing_revision = get_pricing_revision()
                    pricing_is_stale = (
                        current_analysis_case["pricing_revision"] != current_pricing_revision
                    )
                    if pricing_is_stale:
                        st.warning(
                            "Định mức giá đã thay đổi kể từ lần duyệt này. Dự toán đang hiển thị là bản đã duyệt trước đó."
                        )
                        if st.button(
                            "Cập nhật dự toán từ kết quả đã duyệt (không chạy lại AI)",
                            key=f"refresh_quote_{st.session_state.thread_id}",
                        ):
                            refreshed_quote = calculate_pricing_node({
                                "gap_results": values.get("gap_results", []),
                                "scale_metrics": scale_metrics,
                            })["pricing_quote"]
                            excel_template = report_template_for_case(
                                current_analysis_case, "EXCEL"
                            )
                            proposal_template = report_template_for_case(
                                current_analysis_case, "PROPOSAL"
                            )
                            refreshed_excel_path = generate_presales_excel_report(
                                bid_name=st.session_state.bid_name,
                                extracted_reqs=values.get("extracted_reqs", []),
                                gap_results=values.get("gap_results", []),
                                scale_metrics=scale_metrics,
                                pricing_quote=refreshed_quote,
                                template_path=report_template_path(excel_template),
                            )
                            refreshed_docx_path = generate_proposal_docx(
                                bid_name=st.session_state.bid_name,
                                proposal=values.get("solution_proposal", {}),
                                architecture_mermaid=values.get("architecture_mermaid", ""),
                                extracted_reqs=values.get("extracted_reqs", []),
                                gap_results=values.get("gap_results", []),
                                scale_metrics=scale_metrics,
                                pricing_quote=refreshed_quote,
                                template_path=report_template_path(proposal_template),
                            )
                            save_analysis_outputs(
                                thread_id=st.session_state.thread_id,
                                excel_path=refreshed_excel_path,
                                docx_path=refreshed_docx_path,
                                pricing_revision=current_pricing_revision,
                                pricing_quote=refreshed_quote,
                                excel_template_id=excel_template["template_id"],
                                proposal_template_id=proposal_template["template_id"],
                            )
                            st.session_state.excel_path = refreshed_excel_path
                            st.session_state.docx_path = refreshed_docx_path
                            st.rerun()

                    saved_excel_path = current_analysis_case["excel_path"]
                    saved_docx_path = current_analysis_case["docx_path"]
                    if saved_excel_path and os.path.exists(saved_excel_path):
                        st.session_state.excel_path = saved_excel_path
                    if saved_docx_path and os.path.exists(saved_docx_path):
                        st.session_state.docx_path = saved_docx_path

                    if (
                        not st.session_state.excel_path
                        or not os.path.exists(st.session_state.excel_path)
                        or not st.session_state.docx_path
                        or not os.path.exists(st.session_state.docx_path)
                        or legacy_sizing_unconfirmed
                    ):
                        excel_template = report_template_for_case(
                            current_analysis_case, "EXCEL"
                        )
                        proposal_template = report_template_for_case(
                            current_analysis_case, "PROPOSAL"
                        )
                        st.session_state.excel_path = generate_presales_excel_report(
                            bid_name=st.session_state.bid_name,
                            extracted_reqs=values.get("extracted_reqs", []),
                            gap_results=values.get("gap_results", []),
                            scale_metrics=scale_metrics,
                            pricing_quote=pricing_quote or {},
                            template_path=report_template_path(excel_template),
                        )
                        st.session_state.docx_path = generate_proposal_docx(
                            bid_name=st.session_state.bid_name,
                            proposal=values.get("solution_proposal", {}),
                            architecture_mermaid=values.get("architecture_mermaid", ""),
                            extracted_reqs=values.get("extracted_reqs", []),
                            gap_results=values.get("gap_results", []),
                            scale_metrics=scale_metrics,
                            pricing_quote=pricing_quote or {},
                            template_path=report_template_path(proposal_template),
                        )
                        save_analysis_outputs(
                            thread_id=st.session_state.thread_id,
                            excel_path=st.session_state.excel_path,
                            docx_path=st.session_state.docx_path,
                            pricing_revision=None,
                            pricing_quote=pricing_quote,
                            excel_template_id=excel_template["template_id"],
                            proposal_template_id=proposal_template["template_id"],
                        )

            if not gap_results and extracted_reqs:
                st.info(
                    f"ℹ️ Hệ thống đã trích xuất được **{len(extracted_reqs)} yêu cầu** từ HSMT trước khi dừng, "
                    "nhưng chưa chạy xong bước đối chiếu gap. Bạn có thể bấm **Bắt đầu phân tích HSMT** lại với file ngắn hơn hoặc tăng số workers."
                )

            if preliminary_quote and not pricing_quote:
                st.info(
                    "Sizing sơ bộ đã chạy song song với GAP. "
                    f"Tổng tham khảo hiện tại: {preliminary_quote.get('grand_total_vnd', 0):,.0f} VNĐ "
                    "(chưa bao gồm effort tùy biến sau duyệt)."
                )
                for assumption in preliminary_quote.get("assumptions", []):
                    st.warning(assumption)

            case_is_approved = bool(
                current_analysis_case
                and current_analysis_case["status"] == "approved"
            )
            can_confirm_sizing = current_user.has_permission("analysis:approve")
            if not case_is_approved:
                with st.expander(
                    "Xác nhận thông số quy mô cho dự toán",
                    expanded=not scale_metrics.sizing_confirmed,
                ):
                    st.caption(
                        "Các giá trị mặc định chỉ là giả định khi HSMT không nêu số liệu. "
                        "Chỉ đánh dấu xác nhận sau khi đã rà soát với khách hàng/đội dự án."
                    )
                    sizing_col1, sizing_col2, sizing_col3 = st.columns(3)
                    with sizing_col1:
                        sizing_total_users = st.number_input(
                            "Tổng số người dùng",
                            min_value=1,
                            value=int(scale_metrics.total_users or 200),
                            step=10,
                            key=f"sizing_users_{st.session_state.thread_id}",
                            disabled=not can_confirm_sizing,
                        )
                    with sizing_col2:
                        sizing_ccu = st.number_input(
                            "Người dùng đồng thời (CCU)",
                            min_value=1,
                            value=int(scale_metrics.ccu or 100),
                            step=10,
                            key=f"sizing_ccu_{st.session_state.thread_id}",
                            disabled=not can_confirm_sizing,
                        )
                    with sizing_col3:
                        sizing_storage_tb = st.number_input(
                            "Dung lượng lưu trữ (TB)",
                            min_value=0.1,
                            value=float(scale_metrics.storage_tb or 1.0),
                            step=0.5,
                            key=f"sizing_storage_{st.session_state.thread_id}",
                            disabled=not can_confirm_sizing,
                        )
                    hardware_options = ["Chưa xác định", "Có", "Không"]
                    hardware_index = (
                        0
                        if scale_metrics.include_hardware is None
                        else 1
                        if scale_metrics.include_hardware
                        else 2
                    )
                    sizing_hardware = st.selectbox(
                        "Phạm vi máy chủ / Cloud",
                        options=hardware_options,
                        index=hardware_index,
                        key=f"sizing_hardware_{st.session_state.thread_id}",
                        disabled=not can_confirm_sizing,
                    )
                    sizing_confirmed = st.checkbox(
                        "Tôi đã rà soát và xác nhận các thông số sizing trên",
                        value=scale_metrics.sizing_confirmed,
                        key=f"sizing_confirmed_{st.session_state.thread_id}",
                        disabled=not can_confirm_sizing,
                    )
                    if not can_confirm_sizing:
                        st.info("Chỉ người có quyền phê duyệt mới có thể xác nhận thông số dự toán.")

            if gap_results:
                col1, col2, col3, col4 = st.columns(4)
                std_count = sum(1 for g in gap_results if g.compliance_status == ComplianceStatus.STANDARD)
                cust_count = sum(1 for g in gap_results if g.compliance_status == ComplianceStatus.CUSTOMIZATION)
                total_md = sum(
                    g.estimated_effort_md for g in gap_results if g.compliance_status == ComplianceStatus.CUSTOMIZATION
                )

                col1.metric("Yêu cầu đã phân tích", f"{len(gap_results)} / {len(extracted_reqs)} mục")
                col2.metric("Đáp ứng sẵn (STANDARD)", f"{std_count} ({(std_count / max(len(gap_results), 1) * 100):.1f}%)")
                col3.metric("Hạng mục cần tùy biến", f"{cust_count} mục ({total_md:.1f} MD)")
                col4.metric("Mục cảnh báo cần duyệt", f"{len(low_conf_ids)} mục")

                st.divider()

                filter_col1, _ = st.columns([2, 3])
                with filter_col1:
                    only_flagged = st.checkbox(
                        "⚠️ Chỉ hiển thị các mục cần ưu tiên duyệt (độ tin cậy thấp / tùy biến / làm rõ)",
                        value=False,
                    )

                req_lookup = {r.req_id: r for r in extracted_reqs}

                table_rows = []
                for g in gap_results:
                    if only_flagged and g.req_id not in low_conf_ids:
                        continue
                    req = req_lookup.get(g.req_id)
                    citations_summary = "; ".join(f"{c.doc_name} ({c.section_ref})" for c in (g.citations or []))
                    table_rows.append({
                        "Cần duyệt": "⚠️" if g.req_id in low_conf_ids else "✅",
                        "Mã YC": g.req_id,
                        "Chỉ mục": req.section_ref if req else "",
                        "Yêu cầu HSMT": req.original_text if req else "",
                        "Trạng thái đáp ứng": g.compliance_status.value,
                        "Công tùy biến (MD)": float(g.estimated_effort_md),
                        "Giải trình kỹ thuật": g.technical_response,
                        "Mô tả gap / làm rõ": g.gap_description or g.clarification_question or "",
                        "Nguồn trích dẫn": citations_summary,
                        "Độ tin cậy": round(float(g.confidence_score) * 100, 0),
                        "Điểm truy xuất": round(float(g.retrieval_score), 3),
                        "Đã duyệt": bool(g.human_verified),
                    })

                df_editor = pd.DataFrame(table_rows)
                can_edit_analysis = current_user.has_permission("analysis:edit")
                can_approve_analysis = current_user.has_permission("analysis:approve")

                st.subheader("👨‍💻 Bảng kiểm duyệt ma trận tuân thủ (human-in-the-loop)")
                st.caption(
                    "Bấm trực tiếp vào cột **Trạng thái đáp ứng**, **Công tùy biến (MD)**, **Giải trình kỹ thuật** "
                    "hoặc **Mô tả gap** để chỉnh sửa trước khi chốt dự toán."
                )

                selected_detail_id = st.selectbox(
                    "Xem yêu cầu và bằng chứng nguồn",
                    options=[item.req_id for item in gap_results],
                    key=f"detail_req_{st.session_state.thread_id}",
                )
                selected_req = req_lookup.get(selected_detail_id)
                selected_gap = next(item for item in gap_results if item.req_id == selected_detail_id)
                source_col, assessment_col = st.columns(2)
                with source_col:
                    st.markdown("**Trích đoạn HSMT gốc**")
                    if selected_req:
                        source_location = selected_req.source_sheet or (
                            f"Trang {selected_req.source_page}" if selected_req.source_page else selected_req.section_ref
                        )
                        st.caption(source_location)
                        st.info(selected_req.original_text)
                with assessment_col:
                    st.markdown("**Đánh giá và bằng chứng AI**")
                    st.write(f"**{selected_gap.compliance_status.value}** · "
                             f"confidence {selected_gap.confidence_score:.0%} · "
                             f"retrieval {selected_gap.retrieval_score:.3f}")
                    st.write(selected_gap.technical_response)
                    for citation in selected_gap.citations:
                        citation_location = citation.source_sheet or (
                            f"Trang {citation.source_page}" if citation.source_page else citation.section_ref
                        )
                        st.caption(f"{citation.doc_name} · {citation_location}")
                        st.write(citation.snippet)

                edited_df = st.data_editor(
                    df_editor,
                    use_container_width=True,
                    height=480,
                    hide_index=True,
                    disabled=True if case_is_approved or not can_edit_analysis else [
                        "Cần duyệt",
                        "Mã YC",
                        "Chỉ mục",
                        "Yêu cầu HSMT",
                        "Nguồn trích dẫn",
                        "Độ tin cậy",
                        "Điểm truy xuất",
                    ],
                    column_config={
                        "Cần duyệt": st.column_config.TextColumn(width="small"),
                        "Mã YC": st.column_config.TextColumn(width="small"),
                        "Trạng thái đáp ứng": st.column_config.SelectboxColumn(
                            options=[e.value for e in ComplianceStatus],
                            required=True,
                            width="medium",
                        ),
                        "Công tùy biến (MD)": st.column_config.NumberColumn(
                            min_value=0.0,
                            max_value=500.0,
                            step=0.5,
                            format="%.1f",
                            width="small",
                        ),
                        "Độ tin cậy": st.column_config.ProgressColumn(
                            min_value=0,
                            max_value=100,
                            format="%d%%",
                            width="small",
                        ),
                        "Điểm truy xuất": st.column_config.NumberColumn(format="%.3f", width="small"),
                        "Đã duyệt": st.column_config.CheckboxColumn(width="small"),
                    },
                )

                approve_col1, _ = st.columns([2, 3])
                with approve_col1:
                    approve_btn = st.button(
                        "✅ Bảng phân tích đã được duyệt"
                        if case_is_approved
                        else "✅ Phê duyệt bảng phân tích & lập dự toán",
                        type="primary",
                        use_container_width=True,
                        disabled=case_is_approved or not can_approve_analysis,
                    )

                if approve_btn:
                    if not can_approve_analysis:
                        st.error("Tài khoản hiện tại không có quyền phê duyệt phân tích.")
                        st.stop()
                    edited_map = {row["Mã YC"]: row for _, row in edited_df.iterrows()}
                    updated_gap_items: list[GapAnalysisItem] = []

                    for orig_item in gap_results:
                        if orig_item.req_id in edited_map:
                            row = edited_map[orig_item.req_id]
                            new_status = ComplianceStatus(row["Trạng thái đáp ứng"])
                            new_effort = (
                                float(row["Công tùy biến (MD)"])
                                if new_status == ComplianceStatus.CUSTOMIZATION
                                else 0.0
                            )

                            orig_item.compliance_status = new_status
                            orig_item.estimated_effort_md = new_effort
                            orig_item.technical_response = str(row["Giải trình kỹ thuật"])
                            orig_item.gap_description = (
                                str(row["Mô tả gap / làm rõ"]) if row["Mô tả gap / làm rõ"] else None
                            )
                            orig_item.human_verified = bool(row["Đã duyệt"])
                        updated_gap_items.append(orig_item)

                    if not all(item.human_verified for item in updated_gap_items):
                        st.warning("Hãy đánh dấu đã duyệt cho tất cả yêu cầu trước khi chốt dự toán.")
                    else:
                        with st.spinner("Đang cập nhật checkpoint, tính dự toán và soạn đề xuất..."):
                            with get_compiled_graph() as graph:
                                graph.update_state(
                                    config=config,
                                    values={
                                        "gap_results": updated_gap_items,
                                        "scale_metrics": scale_metrics.model_copy(
                                            update={
                                                "total_users": int(sizing_total_users),
                                                "ccu": int(sizing_ccu),
                                                "storage_tb": float(sizing_storage_tb),
                                                "include_hardware": (
                                                    True
                                                    if sizing_hardware == "Có"
                                                    else False
                                                    if sizing_hardware == "Không"
                                                    else None
                                                ),
                                                "sizing_confirmed": bool(sizing_confirmed),
                                            }
                                        ),
                                    },
                                    as_node="human_review",
                                )
                                final_state = graph.invoke(None, config=config)

                            excel_template = get_default_report_template("EXCEL")
                            proposal_template = get_default_report_template("PROPOSAL")
                            excel_file = generate_presales_excel_report(
                                bid_name=st.session_state.bid_name,
                                extracted_reqs=final_state.get("extracted_reqs", []),
                                gap_results=final_state.get("gap_results", []),
                                scale_metrics=final_state.get("scale_metrics"),
                                pricing_quote=final_state.get("pricing_quote", {}),
                                template_path=report_template_path(excel_template),
                            )
                            proposal_file = generate_proposal_docx(
                                bid_name=st.session_state.bid_name,
                                proposal=final_state.get("solution_proposal", {}),
                                architecture_mermaid=final_state.get("architecture_mermaid", ""),
                                extracted_reqs=final_state.get("extracted_reqs", []),
                                gap_results=final_state.get("gap_results", []),
                                scale_metrics=final_state.get("scale_metrics"),
                                pricing_quote=final_state.get("pricing_quote", {}),
                                template_path=report_template_path(proposal_template),
                            )
                            st.session_state.excel_path = excel_file
                            st.session_state.docx_path = proposal_file
                            save_analysis_outputs(
                                thread_id=st.session_state.thread_id,
                                excel_path=excel_file,
                                docx_path=proposal_file,
                                pricing_revision=get_pricing_revision(),
                                pricing_quote=final_state.get("pricing_quote", {}),
                                excel_template_id=excel_template["template_id"],
                                proposal_template_id=proposal_template["template_id"],
                            )
                            record_audit_event(
                                actor=current_user,
                                action="analysis.approved",
                                resource_type="analysis_case",
                                resource_id=st.session_state.thread_id,
                                details={
                                    "bid_name": st.session_state.bid_name,
                                    "requirement_count": len(updated_gap_items),
                                },
                            )
                            st.rerun()

            if pricing_quote:
                st.divider()
                pricing_status = pricing_quote.get("pricing_status", "PROVISIONAL")
                if pricing_status != "APPROVED":
                    st.warning("Đây là dự toán sơ bộ. Hãy xác nhận bảng giá/định mức trước khi phát hành.")
                st.subheader(f"💰 Dự toán chi phí tổng hợp: {pricing_quote.get('grand_total_vnd', 0):,.0f} VNĐ (chưa VAT)")
                for assumption in pricing_quote.get("assumptions", []):
                    st.warning(assumption)

                quote_df = pd.DataFrame(pricing_quote.get("line_items", []))
                if not quote_df.empty:
                    st.dataframe(
                        quote_df,
                        use_container_width=True,
                        hide_index=True,
                        column_config={
                            "item_name": "Hạng mục chi phí",
                            "unit": "Đơn vị",
                            "quantity": st.column_config.NumberColumn("Số lượng", format="%.1f"),
                            "unit_price": st.column_config.NumberColumn("Đơn giá (VNĐ)", format="%,.0f"),
                            "subtotal": st.column_config.NumberColumn("Thành tiền (VNĐ)", format="%,.0f"),
                            "calculation_note": "Ghi chú",
                        },
                    )
                if st.session_state.excel_path and os.path.exists(st.session_state.excel_path):
                    with open(st.session_state.excel_path, "rb") as f:
                        st.download_button(
                            label="📥 Tải xuống hồ sơ Excel hoàn chỉnh (.xlsx)",
                            data=f.read(),
                            file_name=os.path.basename(st.session_state.excel_path),
                            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                            type="primary",
                        )

                if st.session_state.docx_path and os.path.exists(st.session_state.docx_path):
                    with open(st.session_state.docx_path, "rb") as proposal_stream:
                        st.download_button(
                            label="📄 Tải thuyết minh giải pháp Word (.docx)",
                            data=proposal_stream.read(),
                            file_name=os.path.basename(st.session_state.docx_path),
                            mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                        )
                    if st.button(
                        "♻️ Đưa đề xuất đã duyệt vào kho hồ sơ quá khứ",
                        disabled=is_ingesting,
                    ):
                        history_job_id = f"history_{uuid.uuid4().hex[:8]}"
                        start_background_ingest(
                            job_id=history_job_id,
                            file_items=[(
                                st.session_state.docx_path,
                                os.path.basename(st.session_state.docx_path),
                            )],
                            module_name="Past_Projects",
                            doc_type="PROPOSAL",
                            version="1.0",
                            resume_existing=True,
                            extra_metadata={
                                "knowledge_tier": "HISTORICAL",
                                "industry": industry_input.strip(),
                                "project_year": str(time.localtime().tm_year),
                                "bid_name": st.session_state.bid_name,
                            },
                        )
                        st.session_state.ingest_job_id = history_job_id
                        st.rerun()

# =============================================================================
# TAB 2: QUẢN LÝ KHO TRI THỨC SẢN PHẨM (PRODUCT KNOWLEDGE BASE INGESTION)
# =============================================================================
with tab_kb:
    st.subheader("📥 Nạp tài liệu vào kho tri thức (sản phẩm / hồ sơ quá khứ)")
    st.caption(
        "Tải lên tài liệu URD, SRS, user guide hoặc bảng tính năng chuẩn của sản phẩm nội bộ. "
        "AI sẽ dùng kho tri thức này để đối chiếu mức độ đáp ứng (STANDARD / CUSTOMIZATION) và trích dẫn bằng chứng."
    )

    can_ingest_knowledge = current_user.has_permission("knowledge:ingest")
    can_delete_knowledge = current_user.has_permission("knowledge:delete")

    kb_col1, kb_col2, kb_col3, kb_col4, kb_col5 = st.columns([1.2, 1, 1, 1, 0.7])
    with kb_col1:
        module_create_error = st.session_state.pop("_kb_module_create_error", None)
        if module_create_error:
            st.error(f"Không thể thêm phân hệ: {module_create_error}")

        module_created_notice = st.session_state.pop("_kb_module_created_notice", None)
        if module_created_notice:
            if module_created_notice[0] == "success":
                st.success(module_created_notice[1])
            else:
                st.info(module_created_notice[1])

        module_to_select = st.session_state.pop("_kb_module_to_select", None)
        if module_to_select:
            st.session_state["kb_module_select"] = module_to_select

        new_module_option = "+ Thêm phân hệ mới..."
        module_choice = st.selectbox(
            "Phân hệ sản phẩm",
            options=AVAILABLE_MODULES + [new_module_option],
            key="kb_module_select",
            help="Chọn phân hệ có sẵn hoặc chọn mục cuối danh sách để tạo phân hệ mới.",
            disabled=is_ingesting,
        )
        if module_choice == new_module_option:
            new_module_name = st.text_input(
                "Tên phân hệ mới",
                key="kb_new_module_name",
                placeholder="Ví dụ: DMS_Kho",
                max_chars=100,
                disabled=is_ingesting or not can_ingest_knowledge,
            ).strip()
            confirm_module_creation = st.checkbox(
                f"Xác nhận thêm phân hệ “{new_module_name}” vào danh mục",
                key="kb_confirm_new_module",
                disabled=is_ingesting or not can_ingest_knowledge or not new_module_name,
            )
            st.button(
                "Thêm phân hệ vào danh mục",
                key="kb_add_module_button",
                disabled=(
                    is_ingesting
                    or not can_ingest_knowledge
                    or not new_module_name
                    or not confirm_module_creation
                ),
                on_click=_create_kb_module_from_confirmation,
            )
            kb_module = ""
        else:
            kb_module = (module_choice or "").strip()

    with kb_col2:
        kb_doc_type = st.selectbox(
            "Loại tài liệu",
            options=["SRS", "URD", "PROPOSAL", "ARCHITECTURE", "USER_GUIDE"],
            key="kb_doc_type_select",
            help="Chọn loại tài liệu trong danh mục.",
            disabled=is_ingesting,
        )

    with kb_col3:
        kb_version = st.text_input(
            "Phiên bản",
            value="1.0",
            key="kb_version_input",
            disabled=is_ingesting,
        )

    with kb_col4:
        knowledge_tier = st.selectbox(
            "Tầng tri thức",
            options=["PRODUCT", "HISTORICAL"],
            format_func=lambda value: "Sản phẩm" if value == "PRODUCT" else "Hồ sơ quá khứ",
            key="kb_knowledge_tier",
            disabled=is_ingesting,
        )

    with kb_col5:
        project_year = st.number_input(
            "Năm",
            min_value=2000,
            max_value=2100,
            value=2026,
            key="kb_project_year",
            disabled=is_ingesting or knowledge_tier == "PRODUCT",
        )

    industry = st.text_input(
        "Lĩnh vực/ngành (dùng metadata để lọc hồ sơ quá khứ)",
        placeholder="Ví dụ: Hành chính công, Logistics, Y tế",
        key="kb_industry",
        disabled=is_ingesting,
    ).strip()

    if not can_ingest_knowledge:
        st.info("Tài khoản hiện tại chỉ có quyền xem kho tri thức.")

    kb_files = st.file_uploader(
        "Chọn một hoặc nhiều tài liệu (.docx / .pdf / .xlsx)",
        type=["docx", "pdf", "xlsx"],
        accept_multiple_files=True,
        key="kb_file_uploader",
        disabled=is_ingesting or not can_ingest_knowledge,
    )

    resume_mode = st.checkbox(
        "♻️ Tiếp tục nạp phần còn dang dở (bỏ qua các đoạn đã lưu trong DB nếu lần trước bị dừng hoặc chạm giới hạn API)",
        value=True,
        disabled=is_ingesting or not can_ingest_knowledge,
    )

    ingest_btn = st.button(
        "⚡ Nạp dữ liệu vào kho tri thức",
        type="primary",
        disabled=is_ingesting or not can_ingest_knowledge,
    )

    if ingest_btn:
        if not kb_files:
            st.warning(            "Vui lòng chọn ít nhất một tài liệu sản phẩm trước khi bấm nạp.")
        elif not kb_module:
            st.warning("Vui lòng chọn phân hệ sản phẩm trong danh mục.")
        elif not kb_doc_type:
            st.warning("Vui lòng chọn loại tài liệu trong danh mục.")
        else:
            KB_DOCS_DIR.mkdir(parents=True, exist_ok=True)
            saved_items = []
            for f_obj in kb_files:
                clean_name, upload_error = validate_upload(f_obj.name, len(f_obj.getbuffer()))
                if upload_error:
                    st.error(f"{f_obj.name}: {upload_error}")
                    continue
                source_bytes = f_obj.getvalue()
                source_sha256 = hashlib.sha256(source_bytes).hexdigest()
                source_dir = KB_DOCS_DIR / source_sha256
                source_dir.mkdir(parents=True, exist_ok=True)
                save_kb_path = str((source_dir / clean_name).resolve())
                with open(save_kb_path, "wb") as out_f:
                    out_f.write(source_bytes)
                saved_items.append((save_kb_path, clean_name))

            if saved_items:
                new_ingest_id = f"ing_{uuid.uuid4().hex[:8]}"
                try:
                    start_background_ingest(
                        job_id=new_ingest_id,
                        file_items=saved_items,
                        module_name=kb_module,
                        doc_type=kb_doc_type,
                        version=kb_version,
                        resume_existing=resume_mode,
                        extra_metadata={
                            "knowledge_tier": knowledge_tier,
                            "industry": industry,
                            "project_year": str(project_year)
                            if knowledge_tier == "HISTORICAL"
                            else "",
                        },
                    )
                except psycopg.Error as job_error:
                    st.error(f"Không thể khởi chạy tác vụ nạp tri thức: {job_error}")
                else:
                    st.session_state.ingest_job_id = new_ingest_id
                    try:
                        record_audit_event(
                            actor=current_user,
                            action="knowledge.ingest_started",
                            resource_type="knowledge_document",
                            details={
                                "documents": [name for _, name in saved_items],
                                "module": kb_module,
                                "document_type": kb_doc_type,
                                "version": kb_version,
                            },
                        )
                    except psycopg.Error as audit_error:
                        st.error(
                            "Tác vụ đã chạy nhưng không ghi được nhật ký kiểm toán: "
                            f"{audit_error}"
                        )
                    else:
                        st.rerun()

    st.divider()
    st.subheader("🗂️ Tài liệu trong kho tri thức")

    try:
        kb_records = list_kb_documents()
        if not kb_records:
            st.info("Kho tri thức hiện đang trống. Hãy tải tài liệu đặc tả sản phẩm lên để AI có cơ sở đối chiếu.")
        else:
            total_all_chunks = sum(r["Số đoạn tri thức (chunks)"] for r in kb_records)
            st.caption(
                f"**{len(kb_records)} tài liệu** • **{total_all_chunks:,} đoạn tri thức (chunks)** sẵn sàng truy xuất."
            )

            df_kb = pd.DataFrame(kb_records).drop(columns=["Fingerprint nguồn"])
            st.dataframe(df_kb, use_container_width=True, hide_index=True)

            def format_kb_record(index: int) -> str:
                record = kb_records[index]
                return (
                    f'{record["Tên tài liệu"]} · {record["Phân hệ"]} · '
                    f'{record["Tầng tri thức"]} · {record["Lĩnh vực"] or "Không phân loại"} · '
                    f'{record["Năm dự án"] or "Không rõ năm"}'
                )

            st.markdown("#### Xem và tải nội dung tri thức")
            selected_kb_index = st.selectbox(
                "Chọn tài liệu",
                options=range(len(kb_records)),
                format_func=format_kb_record,
                key="kb_view_document",
            )
            selected_kb = kb_records[selected_kb_index]
            selected_chunks = get_kb_document_chunks(
                module_name=selected_kb["Phân hệ"],
                doc_name=selected_kb["Tên tài liệu"],
                knowledge_tier=selected_kb["Tầng tri thức"],
                industry=selected_kb["Lĩnh vực"],
                project_year=selected_kb["Năm dự án"],
            )

            if selected_chunks:
                chunk_df = pd.DataFrame(selected_chunks)
                st.caption(
                    f"{len(selected_chunks):,} đoạn tri thức · "
                    f"{selected_kb['Loại tài liệu']} · phiên bản {selected_kb['Phiên bản']}"
                )
                st.dataframe(
                    chunk_df.drop(columns=["SHA-256 nguồn"]),
                    use_container_width=True,
                    hide_index=True,
                    height=420,
                )
                csv_data = chunk_df.drop(columns=["SHA-256 nguồn"]).to_csv(
                    index=False,
                ).encode("utf-8-sig")
                download_col, original_col = st.columns(2)
                with download_col:
                    st.download_button(
                        "📥 Tải dữ liệu tri thức (.csv)",
                        data=csv_data,
                        file_name=f"{Path(selected_kb['Tên tài liệu']).stem}_knowledge.csv",
                        mime="text/csv",
                        use_container_width=True,
                    )

                source_name = Path(selected_kb["Tên tài liệu"]).name
                kb_docs_root = KB_DOCS_DIR.resolve()
                source_hashes = {chunk["SHA-256 nguồn"] for chunk in selected_chunks if chunk["SHA-256 nguồn"]}
                source_sha256 = next(iter(source_hashes)) if len(source_hashes) == 1 else ""
                valid_source_hash = (
                    len(source_sha256) == 64
                    and all(character in "0123456789abcdef" for character in source_sha256)
                )
                hashed_source_path = (KB_DOCS_DIR / source_sha256 / source_name).resolve()
                legacy_source_path = (KB_DOCS_DIR / source_name).resolve()
                source_path = (
                    hashed_source_path
                    if valid_source_hash and hashed_source_path.is_file()
                    else legacy_source_path
                )
                source_is_available = (
                    (
                        valid_source_hash
                        and source_path.parent.parent == kb_docs_root
                        and source_path.parent.name == source_sha256
                    )
                    or source_path.parent == kb_docs_root
                ) and source_path.is_file() and len(source_hashes) == 1
                source_bytes = None
                source_read_error = None
                if source_is_available:
                    try:
                        source_bytes = source_path.read_bytes()
                    except OSError as file_err:
                        source_read_error = f"Không thể đọc tệp nguồn '{source_name}': {file_err}"
                        source_is_available = False
                    else:
                        source_is_available = hashlib.sha256(source_bytes).hexdigest() in source_hashes
                        if not source_is_available:
                            source_bytes = None

                with original_col:
                    if source_read_error:
                        st.error(source_read_error)
                    elif source_is_available and source_bytes is not None:
                        st.download_button(
                            "📄 Tải tệp nguồn",
                            data=source_bytes,
                            file_name=source_name,
                            mime="application/octet-stream",
                            use_container_width=True,
                        )
                    else:
                        st.caption("Không còn tệp nguồn khớp trên máy chủ; bạn vẫn có thể tải dữ liệu tri thức dạng CSV.")
            else:
                st.info("Tài liệu này chưa có đoạn nội dung để hiển thị.")

            kb_versions = list_kb_document_versions(
                selected_kb["Phân hệ"],
                selected_kb["Tên tài liệu"],
                selected_kb["Tầng tri thức"],
                selected_kb["Lĩnh vực"],
                selected_kb["Năm dự án"],
            )
            if kb_versions:
                st.markdown("#### Lịch sử phiên bản tri thức")
                st.dataframe(
                    pd.DataFrame(
                        [
                            {
                                "Phiên bản": row["Phiên bản"],
                                "Loại": row["Loại tài liệu"],
                                "Số đoạn": row["Số đoạn"],
                                "Trạng thái": row["Trạng thái"],
                                "Ngày nạp": row["Ngày nạp"],
                                "Ngày kích hoạt": row["Ngày kích hoạt"],
                                "SHA-256": row["SHA-256"],
                            }
                            for row in kb_versions
                        ]
                    ),
                    use_container_width=True,
                    hide_index=True,
                )
                previous_versions = [
                    row for row in kb_versions if row["Trạng thái"] != "ACTIVE"
                ]
                if previous_versions:
                    selected_version_sha = st.selectbox(
                        "Chọn phiên bản cần khôi phục",
                        options=[row["SHA-256"] for row in previous_versions],
                        format_func=lambda source_hash: next(
                            f"v{row['Phiên bản']} · {row['Trạng thái']} · "
                            f"{source_hash[:12]}"
                            for row in previous_versions
                            if row["SHA-256"] == source_hash
                        ),
                        key="kb_restore_version",
                        disabled=not can_delete_knowledge,
                    )
                    selected_version = next(
                        row
                        for row in previous_versions
                        if row["SHA-256"] == selected_version_sha
                    )
                    if st.button(
                        "Kích hoạt phiên bản đã chọn",
                        disabled=(
                            not can_delete_knowledge
                            or selected_version["Trạng thái"] == "STAGING"
                        ),
                    ):
                        try:
                            activate_kb_document_version(
                                selected_kb["Phân hệ"],
                                selected_kb["Tên tài liệu"],
                                selected_kb["Tầng tri thức"],
                                selected_kb["Lĩnh vực"],
                                selected_kb["Năm dự án"],
                                selected_version_sha,
                            )
                            record_audit_event(
                                actor=current_user,
                                action="knowledge.version_activated",
                                resource_type="knowledge_document",
                                resource_id=selected_kb["Tên tài liệu"],
                                details={"source_sha256": selected_version_sha},
                            )
                        except (ValueError, psycopg.Error) as version_error:
                            st.error(f"Không thể kích hoạt phiên bản: {version_error}")
                        else:
                            st.success(
                                f"Đã kích hoạt phiên bản {selected_version['Phiên bản']}."
                            )
                            st.rerun()

            with st.expander("🗑️ Xóa tài liệu khỏi kho tri thức"):
                selected_del_index = st.selectbox(
                    "Chọn tài liệu cần xóa",
                    options=range(len(kb_records)),
                    format_func=format_kb_record,
                    disabled=is_ingesting,
                    key="kb_delete_document",
                )
                if st.button(
                    "Xác nhận xóa tài liệu này",
                    type="secondary",
                    disabled=is_ingesting or not can_delete_knowledge,
                ):
                    selected_del = kb_records[selected_del_index]
                    delete_kb_document(
                        selected_del["Phân hệ"],
                        selected_del["Tên tài liệu"],
                        knowledge_tier=selected_del["Tầng tri thức"],
                        industry=selected_del["Lĩnh vực"],
                        project_year=selected_del["Năm dự án"],
                    )
                    record_audit_event(
                        actor=current_user,
                        action="knowledge.document_deleted",
                        resource_type="knowledge_document",
                        resource_id=selected_del["Tên tài liệu"],
                        details={
                            "module": selected_del["Phân hệ"],
                            "knowledge_tier": selected_del["Tầng tri thức"],
                        },
                    )
                    st.success(
                        f'Đã xóa `{selected_del["Tên tài liệu"]}` khỏi phân hệ '
                        f'`{selected_del["Phân hệ"]}`.'
                    )
                    time.sleep(0.5)
                    st.rerun()
    except Exception as db_err:
        st.error(f"Không thể truy vấn danh sách kho tri thức từ PostgreSQL: {db_err}")


with tab_templates:
    st.subheader("Quản lý phiên bản và mẫu mặc định")
    st.caption(
        "Mỗi loại báo cáo có mẫu mặc định riêng. Mẫu đã dùng được ghim vào hồ sơ phân tích, "
        "nên đổi mẫu mặc định không làm thay đổi các hồ sơ đã xuất."
    )

    try:
        template_records = list_report_templates()
        excel_templates = [row for row in template_records if row["template_type"] == "EXCEL"]
        proposal_templates = [
            row for row in template_records if row["template_type"] == "PROPOSAL"
        ]

        def template_label(template: dict) -> str:
            suffix = " · mặc định" if template["is_default"] else ""
            return f'{template["template_name"]} · v{template["version"]}{suffix}'

        default_columns = st.columns(2)
        for column, template_type, type_label, type_templates in (
            (default_columns[0], "EXCEL", "Excel", excel_templates),
            (default_columns[1], "PROPOSAL", "Word", proposal_templates),
        ):
            active_default = next(
                (row for row in type_templates if row["is_default"]),
                type_templates[0],
            )
            template_ids = [row["template_id"] for row in type_templates]
            with column:
                selected_template_id = st.selectbox(
                    f"Mẫu mặc định cho báo cáo {type_label}",
                    options=template_ids,
                    index=template_ids.index(active_default["template_id"]),
                    format_func=lambda template_id, rows=type_templates: template_label(
                        next(row for row in rows if row["template_id"] == template_id)
                    ),
                    key=f"default_report_template_{template_type.lower()}",
                )
                can_manage_templates = current_user.has_permission("templates:manage")
                if st.button(
                    f"Đặt mẫu {type_label} này làm mặc định",
                    key=f"set_default_report_template_{template_type.lower()}",
                    use_container_width=True,
                    disabled=not can_manage_templates,
                ):
                    try:
                        set_default_report_template(selected_template_id)
                        record_audit_event(
                            actor=current_user,
                            action="template.default_changed",
                            resource_type="report_template",
                            resource_id=str(selected_template_id),
                            details={"template_type": template_type},
                        )
                    except (ValueError, psycopg.Error) as template_error:
                        st.error(f"Không thể đổi mẫu mặc định: {template_error}")
                    else:
                        st.success(f"Đã đổi mẫu mặc định cho báo cáo {type_label}.")
                        st.rerun()

        st.markdown("#### Các phiên bản mẫu")
        template_table = pd.DataFrame([
            {
                "Loại báo cáo": "Excel" if row["template_type"] == "EXCEL" else "Word",
                "Tên mẫu": row["template_name"],
                "Phiên bản": row["version"],
                "Tệp": row["file_name"] or "Mẫu dựng sẵn",
                "Mặc định": "Có" if row["is_default"] else "",
                "Nguồn": "Hệ thống" if row["is_builtin"] else "Tải lên",
                "Ngày tạo": row["created_at"],
                "SHA-256": row["file_sha256"] or "",
            }
            for row in template_records
        ])
        st.dataframe(template_table, use_container_width=True, hide_index=True)

        st.markdown("#### Thêm phiên bản mẫu")
        st.caption(
            "Excel: giữ nguyên ba sheet chuẩn — "
            + ", ".join(EXCEL_REPORT_SHEETS)
            + " — ứng dụng thay nội dung ô bằng dữ liệu mới và giữ định dạng, kích thước cột/dòng, logo. "
            "Nên tải một báo cáo Excel hiện có, chỉnh định dạng/logo rồi dùng làm mẫu."
        )
        st.caption(
            "Word: mẫu `.docx` dùng cú pháp Jinja của docxtpl; các trường chính gồm "
            "`bid_name`, `proposal`, `metrics`, `pricing_quote`, `requirements`, "
            "`gap_results` và `architecture_mermaid`."
        )

        if not current_user.has_permission("templates:manage"):
            st.info("Tài khoản hiện tại chỉ có quyền xem các mẫu báo cáo.")

        with st.form("report_template_upload_form", clear_on_submit=True):
            upload_col1, upload_col2, upload_col3 = st.columns([1.2, 1, 2])
            with upload_col1:
                new_template_type = st.selectbox(
                    "Loại báo cáo",
                    options=["EXCEL", "PROPOSAL"],
                    format_func=lambda value: "Excel" if value == "EXCEL" else "Word",
                )
            with upload_col2:
                new_template_name = st.text_input("Tên mẫu", placeholder="Ví dụ: Báo cáo thương hiệu")
                new_template_version = st.text_input("Phiên bản", placeholder="Ví dụ: 1.0")
            with upload_col3:
                uploaded_template = st.file_uploader(
                    "Tệp mẫu (.xlsx hoặc .docx)",
                    type=["xlsx", "docx"],
                    key="report_template_file",
                )
            make_template_default = st.checkbox(
                "Đặt làm mẫu mặc định sau khi tải lên",
                value=False,
            )
            submit_template = st.form_submit_button(
                "Tải lên phiên bản mẫu",
                type="primary",
                use_container_width=True,
                disabled=not current_user.has_permission("templates:manage"),
            )

        if submit_template:
            expected_extension = ".xlsx" if new_template_type == "EXCEL" else ".docx"
            if not uploaded_template:
                st.error("Vui lòng chọn tệp mẫu.")
            elif not new_template_name.strip() or not new_template_version.strip():
                st.error("Vui lòng nhập tên mẫu và phiên bản.")
            else:
                clean_template_name, upload_error = validate_upload(
                    uploaded_template.name,
                    len(uploaded_template.getbuffer()),
                    allowed_extensions={expected_extension},
                )
                if upload_error:
                    st.error(upload_error)
                elif Path(clean_template_name).suffix.lower() != expected_extension:
                    st.error(f"Loại báo cáo đã chọn yêu cầu tệp {expected_extension}.")
                else:
                    template_bytes = uploaded_template.getvalue()
                    template_sha256 = hashlib.sha256(template_bytes).hexdigest()
                    if new_template_type == "EXCEL":
                        try:
                            validate_excel_report_template(BytesIO(template_bytes))
                        except ValueError as template_error:
                            st.error(str(template_error))
                            template_bytes = None
                    else:
                        try:
                            validate_proposal_docx_template(BytesIO(template_bytes))
                        except ValueError as template_error:
                            st.error(str(template_error))
                            template_bytes = None

                    if template_bytes is not None:
                        template_path = (
                            ROOT_DIR
                            / "storage"
                            / "report_templates"
                            / new_template_type.lower()
                            / (
                                f"{template_sha256}_{uuid.uuid4().hex}"
                                f"{expected_extension}"
                            )
                        )
                        file_was_created = False
                        try:
                            template_path.parent.mkdir(parents=True, exist_ok=True)
                            if template_path.exists():
                                if hashlib.sha256(template_path.read_bytes()).hexdigest() != template_sha256:
                                    raise OSError("Tệp mẫu đã tồn tại nhưng nội dung không khớp SHA-256.")
                            else:
                                template_path.write_bytes(template_bytes)
                                file_was_created = True
                            template_id = add_report_template(
                                template_type=new_template_type,
                                template_name=new_template_name,
                                version=new_template_version,
                                file_name=clean_template_name,
                                file_path=str(template_path.resolve()),
                                file_sha256=template_sha256,
                                make_default=make_template_default,
                            )
                        except (OSError, ValueError, psycopg.Error) as template_error:
                            if file_was_created and template_path.exists():
                                template_path.unlink()
                            st.error(f"Không thể lưu phiên bản mẫu: {template_error}")
                        else:
                            try:
                                record_audit_event(
                                    actor=current_user,
                                    action="template.version_added",
                                    resource_type="report_template",
                                    resource_id=str(template_id),
                                    details={
                                        "template_type": new_template_type,
                                        "template_name": new_template_name,
                                        "version": new_template_version,
                                    },
                                )
                            except psycopg.Error as audit_error:
                                st.error(
                                    "Mẫu đã được lưu nhưng không thể ghi nhật ký kiểm toán: "
                                    f"{audit_error}"
                                )
                            else:
                                st.success("Đã thêm phiên bản mẫu.")
                                st.rerun()
    except psycopg.Error as template_db_error:
        st.error(f"Không thể truy cập danh mục mẫu báo cáo trong PostgreSQL: {template_db_error}")


with tab_pricing:
    st.subheader("Quản lý phiên bản định mức")
    st.caption(
        "Mọi thay đổi tạo phiên bản nháp mới. Định mức chỉ được dùng để lập dự toán "
        "sau khi người có quyền phê duyệt xác nhận."
    )

    if not current_user.has_permission("pricing:read"):
        st.info("Tài khoản hiện tại không có quyền xem định mức.")
    else:
        try:
            pricing_norms = list_pricing_norms()
            if not pricing_norms:
                st.info("Chưa có định mức nào trong hệ thống.")
            else:
                editable_pricing_rows = [
                    {
                        "item_code": row["item_code"],
                        "category": row["category"],
                        "item_name": row["item_name"],
                        "unit": row["unit"],
                        "unit_price": float(row["unit_price"]),
                        "version": row["version"],
                        "sizing_rule": json.dumps(
                            row["sizing_rule"] or {},
                            ensure_ascii=False,
                            sort_keys=True,
                        ),
                        "version": row["version"],
                        "status": "Đã duyệt" if row["is_approved"] else "Chờ duyệt",
                        "updated_by": row["updated_by"] or "",
                        "approved_by": row["approved_by"] or "",
                    }
                    for row in pricing_norms
                ]
                pricing_df = pd.DataFrame(editable_pricing_rows)
                st.dataframe(
                    pricing_df.drop(columns=["sizing_rule"]),
                    use_container_width=True,
                    hide_index=True,
                    column_config={
                        "unit_price": st.column_config.NumberColumn(
                            "Đơn giá (VNĐ)", format="%,.2f"
                        ),
                    },
                )

                can_edit_pricing = current_user.has_permission("pricing:edit")
                edited_pricing_df = st.data_editor(
                    pricing_df[
                        [
                            "item_code",
                            "category",
                            "item_name",
                            "unit",
                            "unit_price",
                            "version",
                            "sizing_rule",
                        ]
                    ],
                    use_container_width=True,
                    hide_index=True,
                    num_rows="fixed",
                    disabled=["item_code", "version"] if can_edit_pricing else True,
                    column_config={
                        "item_code": st.column_config.TextColumn("Mã định mức"),
                        "category": st.column_config.TextColumn("Nhóm"),
                        "item_name": st.column_config.TextColumn("Tên định mức"),
                        "unit": st.column_config.TextColumn("Đơn vị"),
                        "unit_price": st.column_config.NumberColumn(
                            "Đơn giá (VNĐ)", min_value=0, format="%,.2f"
                        ),
                        "version": st.column_config.NumberColumn("Phiên bản"),
                        "sizing_rule": st.column_config.TextColumn(
                            "Quy tắc sizing (JSON)"
                        ),
                    },
                    key="pricing_norm_editor",
                )
                if st.button(
                    "Lưu thay đổi thành phiên bản nháp",
                    type="primary",
                    disabled=not can_edit_pricing,
                ):
                    try:
                        changes = save_pricing_norm_edits(
                            edited_pricing_df.to_dict(orient="records"),
                            current_user,
                        )
                    except (ValueError, PermissionError, psycopg.Error) as pricing_error:
                        st.error(f"Không thể lưu định mức: {pricing_error}")
                    else:
                        st.success(
                            f"Đã tạo {changes} phiên bản nháp."
                            if changes
                            else "Không có thay đổi cần lưu."
                        )
                        st.rerun()

                draft_codes = [
                    row["item_code"]
                    for row in pricing_norms
                    if not row["is_approved"]
                ]
                if draft_codes:
                    approve_col, history_col = st.columns(2)
                    with approve_col:
                        st.markdown("#### Phê duyệt định mức")
                        draft_code = st.selectbox(
                            "Mã định mức chờ duyệt",
                            options=draft_codes,
                            format_func=lambda code: next(
                                f"{code} · {row['item_name']} · v{row['version']}"
                                for row in pricing_norms
                                if row["item_code"] == code
                            ),
                            key="pricing_norm_to_approve",
                            disabled=not current_user.has_permission("pricing:approve"),
                        )
                        if st.button(
                            "Phê duyệt phiên bản hiện tại",
                            disabled=not current_user.has_permission("pricing:approve"),
                        ):
                            try:
                                approve_pricing_norm(draft_code, current_user)
                            except (ValueError, PermissionError, psycopg.Error) as approval_error:
                                st.error(f"Không thể phê duyệt định mức: {approval_error}")
                            else:
                                st.success(f"Đã phê duyệt {draft_code}.")
                                st.rerun()

                st.markdown("#### Lịch sử phiên bản")
                history_code = st.selectbox(
                    "Định mức cần xem lịch sử",
                    options=[row["item_code"] for row in pricing_norms],
                    format_func=lambda code: next(
                        f"{code} · {row['item_name']}"
                        for row in pricing_norms
                        if row["item_code"] == code
                    ),
                    key="pricing_norm_history",
                )
                history_rows = list_pricing_norm_history(history_code)
                st.dataframe(
                    pd.DataFrame(
                        [
                            {
                                "Phiên bản": row["version"],
                                "Nhóm": row["category"],
                                "Tên": row["item_name"],
                                "Đơn vị": row["unit"],
                                "Đơn giá (VNĐ)": row["unit_price"],
                                "Trạng thái": row["status"],
                                "Người sửa": row["changed_by"],
                                "Ngày sửa": row["created_at"],
                                "Người duyệt": row["approved_by"] or "",
                                "Ngày duyệt": row["approved_at"],
                                "Quy tắc sizing": json.dumps(
                                    row["sizing_rule"],
                                    ensure_ascii=False,
                                    sort_keys=True,
                                ),
                            }
                            for row in history_rows
                        ]
                    ),
                    use_container_width=True,
                    hide_index=True,
                )

                if "admin" in current_user.roles:
                    st.markdown("#### Nhật ký kiểm toán gần đây")
                    audit_events = list_audit_events(limit=100)
                    st.dataframe(
                        pd.DataFrame(
                            [
                                {
                                    "Thời gian": row[6],
                                    "Người dùng": row[0],
                                    "Vai trò": ", ".join(row[1] or []),
                                    "Hành động": row[2],
                                    "Loại tài nguyên": row[3],
                                    "Mã tài nguyên": row[4],
                                    "Chi tiết": json.dumps(
                                        row[5] or {},
                                        ensure_ascii=False,
                                        default=str,
                                    ),
                                }
                                for row in audit_events
                            ]
                        ),
                        use_container_width=True,
                        hide_index=True,
                    )
        except psycopg.Error as pricing_db_error:
            st.error(f"Không thể truy cập định mức trong PostgreSQL: {pricing_db_error}")