import time
import threading
from dataclasses import dataclass, field
from typing import Optional, Dict, Any, List, Tuple

from app.graph.workflow import get_compiled_graph, get_langfuse_handler
from app.ingestion.ingest_pipeline import ingest_document
from app.core.analysis_cases import update_analysis_case_status
from app.core.background_jobs import (
    create_background_job,
    get_background_job,
    heartbeat_background_job,
    job_start_timestamp,
    request_background_job_stop,
    update_background_job,
)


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
        request_background_job_stop(self.thread_id)
        self.stop_requested = True
        self.stop_event.set()
        self.status_text = "🛑 Đang dừng tiến trình theo yêu cầu của bạn..."


_ACTIVE_JOBS: Dict[str, AnalysisJob] = {}
_JOBS_LOCK = threading.Lock()


def get_job(thread_id: str) -> Optional[AnalysisJob]:
    with _JOBS_LOCK:
        active = _ACTIVE_JOBS.get(thread_id)
    if active:
        return active

    record = get_background_job(thread_id)
    if not record or record["job_type"] != "ANALYSIS":
        return None
    job = AnalysisJob(
        thread_id=thread_id,
        bid_name=str(record["payload"].get("bid_name", "")),
        is_running=record["status"] == "RUNNING",
        stop_requested=bool(record["cancel_requested"]),
        start_time=job_start_timestamp(record),
        status_text=record["status_text"],
        completed_batches=record["progress_current"],
        total_batches=record["progress_total"],
        error_message=record["error_message"],
    )
    return job


def _start_heartbeat(job_id: str, job) -> tuple:
    stop_heartbeat = threading.Event()

    def _heartbeat():
        while not stop_heartbeat.wait(10):
            try:
                cancellation_requested = heartbeat_background_job(job_id)
            except Exception as exc:
                job.error_message = f"Không thể cập nhật trạng thái job: {exc}"
                job.status_text = job.error_message
                job.stop_event.set()
                return
            if cancellation_requested:
                job.stop_requested = True
                job.status_text = "🛑 Đang dừng tiến trình theo yêu cầu..."
                job.stop_event.set()
                return

    thread = threading.Thread(target=_heartbeat, daemon=True)
    thread.start()
    return stop_heartbeat, thread


def _persist_job_progress(job_id: str, job) -> None:
    update_background_job(
        job_id,
        status="RUNNING",
        status_text=job.status_text,
        progress_current=job.completed_batches
        if hasattr(job, "completed_batches")
        else job.current_chunks,
        progress_total=job.total_batches
        if hasattr(job, "total_batches")
        else job.total_chunks,
        completed_files=job.completed_files
        if hasattr(job, "completed_files")
        else None,
    )


def start_background_analysis(
    thread_id: str,
    bid_name: str,
    rfp_file_path: str,
    target_module: Optional[str],
    max_concurrency: int = 2,
    industry: str = "",
) -> AnalysisJob:
    job = AnalysisJob(thread_id=thread_id, bid_name=bid_name)
    create_background_job(
        job_id=thread_id,
        job_type="ANALYSIS",
        payload={
            "bid_name": bid_name,
            "rfp_file_path": rfp_file_path,
            "target_module": target_module,
            "max_concurrency": max_concurrency,
            "industry": industry,
        },
        status_text=job.status_text,
    )
    with _JOBS_LOCK:
        _ACTIVE_JOBS[thread_id] = job

    def _worker():
        heartbeat_stop, heartbeat_thread = _start_heartbeat(thread_id, job)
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
            _persist_job_progress(thread_id, job)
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
                    _persist_job_progress(thread_id, job)

        except Exception as exc:
            if not job.stop_event.is_set():
                job.error_message = str(exc)
                job.status_text = f"❌ Lỗi trong quá trình chạy: {exc}"
        finally:
            heartbeat_stop.set()
            heartbeat_thread.join(timeout=1)
            final_status = (
                "FAILED"
                if job.error_message
                else "STOPPED"
                if job.stop_event.is_set()
                else "COMPLETED"
            )
            try:
                if final_status == "STOPPED":
                    update_analysis_case_status(thread_id, "stopped")
                elif final_status == "FAILED":
                    update_analysis_case_status(
                        thread_id,
                        "failed",
                        job.error_message,
                    )
            finally:
                job.is_running = False
                if final_status == "STOPPED":
                    job.status_text = "⏹️ Đã dừng phân tích theo yêu cầu."
                elif final_status == "COMPLETED":
                    job.status_text = (
                        "✅ Hoàn tất phân tích! Đang mở bảng kiểm duyệt human-in-the-loop."
                    )
                try:
                    update_background_job(
                        thread_id,
                        status=final_status,
                        status_text=job.status_text,
                        progress_current=job.completed_batches,
                        progress_total=job.total_batches,
                        error_message=job.error_message,
                    )
                except Exception as persist_error:
                    job.error_message = (
                        f"Không thể lưu trạng thái hoàn tất của job: {persist_error}"
                    )
                    job.status_text = job.error_message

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
        request_background_job_stop(self.job_id)
        self.stop_requested = True
        self.stop_event.set()
        self.status_text = "🛑 Đang dừng nạp dữ liệu theo yêu cầu..."


_ACTIVE_INGEST_JOBS: Dict[str, IngestJob] = {}
_INGEST_LOCK = threading.Lock()


def get_ingest_job(job_id: str) -> Optional[IngestJob]:
    with _INGEST_LOCK:
        active = _ACTIVE_INGEST_JOBS.get(job_id)
    if active:
        return active

    record = get_background_job(job_id)
    if not record or record["job_type"] != "KNOWLEDGE_INGEST":
        return None
    return IngestJob(
        job_id=job_id,
        is_running=record["status"] == "RUNNING",
        stop_requested=bool(record["cancel_requested"]),
        start_time=job_start_timestamp(record),
        status_text=record["status_text"],
        current_chunks=record["progress_current"],
        total_chunks=record["progress_total"],
        completed_files=record["completed_files"],
        error_message=record["error_message"],
    )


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
    create_background_job(
        job_id=job_id,
        job_type="KNOWLEDGE_INGEST",
        payload={
            "file_items": file_items,
            "module_name": module_name,
            "doc_type": doc_type,
            "version": version,
            "resume_existing": resume_existing,
            "extra_metadata": extra_metadata or {},
        },
        status_text=job.status_text,
    )
    with _INGEST_LOCK:
        _ACTIVE_INGEST_JOBS[job_id] = job

    def _worker():
        heartbeat_stop, heartbeat_thread = _start_heartbeat(job_id, job)
        try:
            _persist_job_progress(job_id, job)
            for idx, (f_path, orig_name) in enumerate(file_items, start=1):
                if job.stop_event.is_set():
                    break

                job.status_text = f"[{idx}/{len(file_items)}] Đang phân tích cấu trúc '{orig_name}'..."
                _persist_job_progress(job_id, job)

                def _on_progress(done: int, total: int, msg: str):
                    job.current_chunks = done
                    job.total_chunks = total
                    job.status_text = f"[{idx}/{len(file_items)}] {msg}"
                    _persist_job_progress(job_id, job)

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
                    _persist_job_progress(job_id, job)

            if job.stop_event.is_set():
                job.status_text = "⏹️ Đã dừng nạp dữ liệu. Các chunks đã xử lý xong trước đó đã được lưu trong DB."
            else:
                job.status_text = f"✅ Hoàn tất nạp {len(job.completed_files)}/{len(file_items)} tài liệu vào kho tri thức!"
        except Exception as exc:
            if not job.stop_event.is_set():
                job.error_message = str(exc)
                job.status_text = f"❌ Lỗi khi nạp tri thức: {exc}"
        finally:
            heartbeat_stop.set()
            heartbeat_thread.join(timeout=1)
            job.is_running = False
            final_status = (
                "FAILED"
                if job.error_message
                else "STOPPED"
                if job.stop_event.is_set()
                else "COMPLETED"
            )
            try:
                update_background_job(
                    job_id,
                    status=final_status,
                    status_text=job.status_text,
                    progress_current=job.current_chunks,
                    progress_total=job.total_chunks,
                    completed_files=job.completed_files,
                    error_message=job.error_message,
                )
            except Exception as persist_error:
                job.error_message = (
                    f"Không thể lưu trạng thái hoàn tất của job: {persist_error}"
                )
                job.status_text = job.error_message

    t = threading.Thread(target=_worker, daemon=True)
    t.start()
    return job