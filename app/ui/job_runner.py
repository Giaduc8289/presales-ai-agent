import time
import threading
from dataclasses import dataclass, field
from typing import Optional, Dict, Any, List, Tuple

from app.graph.workflow import get_compiled_graph, get_langfuse_handler
from app.ingestion.ingest_pipeline import ingest_document
from app.core.analysis_cases import update_analysis_case_status


@dataclass
class AnalysisJob:
    thread_id: str
    bid_name: str
    is_running: bool = True
    stop_requested: bool = False
    start_time: float = field(default_factory=time.time)
    status_text: str = "Đang khởi tạo luồng phân tích..."
    completed_batches: int = 0
    total_batches: int = 0
    error_message: Optional[str] = None
    stop_event: threading.Event = field(default_factory=threading.Event)

    def request_stop(self):
        self.stop_requested = True
        self.stop_event.set()
        self.status_text = "🛑 Đang dừng tiến trình theo yêu cầu của bạn..."


_ACTIVE_JOBS: Dict[str, AnalysisJob] = {}
_JOBS_LOCK = threading.Lock()


def get_job(thread_id: str) -> Optional[AnalysisJob]:
    with _JOBS_LOCK:
        return _ACTIVE_JOBS.get(thread_id)


def start_background_analysis(
    thread_id: str,
    bid_name: str,
    rfp_file_path: str,
    target_module: Optional[str],
    max_concurrency: int = 2,
    industry: str = "",
) -> AnalysisJob:
    job = AnalysisJob(thread_id=thread_id, bid_name=bid_name)
    with _JOBS_LOCK:
        _ACTIVE_JOBS[thread_id] = job

    def _worker():
        config = {
            "configurable": {"thread_id": thread_id},
            "callbacks": [get_langfuse_handler(session_id=thread_id)],
            "max_concurrency": max_concurrency,
        }
        initial_input: Dict[str, Any] = {
            "rfp_file_path": rfp_file_path,
            "target_module": target_module,
            "industry": industry,
            "gap_results": [],
        }

        try:
            with get_compiled_graph() as graph:
                for event in graph.stream(initial_input, config=config, stream_mode="updates"):
                    if job.stop_event.is_set():
                        job.status_text = "⏹️ Đã dừng phân tích theo yêu cầu. Dữ liệu đã chạy được bảo toàn."
                        break

                    for node_name, node_output in event.items():
                        if node_name == "parse_rfp":
                            chunks = node_output.get("markdown_chunks", [])
                            job.status_text = f"1️⃣ Đã chia HSMT thành {len(chunks)} phần mục lục. Đang bóc tách yêu cầu..."
                        elif node_name == "extract_requirements":
                            reqs = node_output.get("extracted_reqs", [])
                            job.total_batches = max(1, (len(reqs) + 11) // 12)
                            job.status_text = f"2️⃣ Đã trích xuất {len(reqs)} yêu cầu. Bắt đầu đối chiếu {job.total_batches} lô song song..."
                        elif node_name == "analyze_gap_worker":
                            job.completed_batches += 1
                            job.status_text = (
                                f"3️⃣ Đang đối chiếu Hybrid RAG: hoàn thành lô {job.completed_batches}/{max(job.total_batches, job.completed_batches)}..."
                            )
                        elif node_name == "quality_gate":
                            job.status_text = "✅ Hoàn tất phân tích! Đang mở bảng kiểm duyệt human-in-the-loop..."
                            update_analysis_case_status(thread_id, "pending_review")

        except Exception as exc:
            if not job.stop_event.is_set():
                job.error_message = str(exc)
                job.status_text = f"❌ Lỗi trong quá trình chạy: {exc}"
                update_analysis_case_status(thread_id, "failed", str(exc))
        finally:
            try:
                if job.stop_event.is_set():
                    update_analysis_case_status(thread_id, "stopped")
            finally:
                job.is_running = False

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    return job


@dataclass
class IngestJob:
    job_id: str
    is_running: bool = True
    stop_requested: bool = False
    start_time: float = field(default_factory=time.time)
    status_text: str = "Đang khởi tạo tiến trình nạp tri thức..."
    current_chunks: int = 0
    total_chunks: int = 0
    completed_files: List[str] = field(default_factory=list)
    error_message: Optional[str] = None
    stop_event: threading.Event = field(default_factory=threading.Event)

    def request_stop(self):
        self.stop_requested = True
        self.stop_event.set()
        self.status_text = "🛑 Đang dừng nạp dữ liệu theo yêu cầu..."


_ACTIVE_INGEST_JOBS: Dict[str, IngestJob] = {}
_INGEST_LOCK = threading.Lock()


def get_ingest_job(job_id: str) -> Optional[IngestJob]:
    with _INGEST_LOCK:
        return _ACTIVE_INGEST_JOBS.get(job_id)


def start_background_ingest(
    job_id: str,
    file_items: List[Tuple[str, str]],
    module_name: str,
    doc_type: str,
    version: str,
    resume_existing: bool = True,
    extra_metadata: Optional[Dict[str, Any]] = None,
) -> IngestJob:
    job = IngestJob(job_id=job_id)
    with _INGEST_LOCK:
        _ACTIVE_INGEST_JOBS[job_id] = job

    def _worker():
        try:
            for idx, (f_path, orig_name) in enumerate(file_items, start=1):
                if job.stop_event.is_set():
                    break

                job.status_text = f"[{idx}/{len(file_items)}] Đang phân tích cấu trúc '{orig_name}'..."

                def _on_progress(done: int, total: int, msg: str):
                    job.current_chunks = done
                    job.total_chunks = total
                    job.status_text = f"[{idx}/{len(file_items)}] {msg}"

                cnt = ingest_document(
                    file_path=f_path,
                    module_name=module_name,
                    doc_type=doc_type,
                    version=version,
                    extra_metadata=extra_metadata,
                    resume_existing=resume_existing,
                    stop_event=job.stop_event,
                    progress_callback=_on_progress,
                )
                if not job.stop_event.is_set():
                    job.completed_files.append(f"{orig_name} ({cnt} chunks)")

            if job.stop_event.is_set():
                job.status_text = "⏹️ Đã dừng nạp dữ liệu. Các chunks đã xử lý xong trước đó đã được lưu trong DB."
            else:
                job.status_text = f"✅ Hoàn tất nạp {len(job.completed_files)}/{len(file_items)} tài liệu vào kho tri thức!"
        except Exception as exc:
            if not job.stop_event.is_set():
                job.error_message = str(exc)
                job.status_text = f"❌ Lỗi khi nạp tri thức: {exc}"
        finally:
            job.is_running = False

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    return job