import os
import re
import unicodedata
from typing import List, Dict
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_core.prompts import ChatPromptTemplate
from langgraph.constants import Send
from tenacity import retry, stop_after_attempt, wait_exponential
from dotenv import load_dotenv

from app.ingestion.parser_chunker import (
    convert_file_to_markdown,
    chunk_markdown_by_headers,
)
from app.tools.hybrid_search import hybrid_rag_search, hybrid_rag_search_batch
from app.tools.sizing_pricing import (
    SizingInput,
    calculate_project_sizing_and_pricing,
)
from app.graph.schemas import (
    RFPRequirement,
    RFPExtractionBatch,
    ProjectScaleMetrics,
    GapAnalysisItem,
    GapAnalysisBatch,
    ComplianceStatus,
    SolutionProposal,
)
from app.graph.state import PresalesGraphState, GapWorkerState

load_dotenv()
GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY")


def _google_model_chain(env_name: str, defaults: str, temperature: float):
    model_names = [
        name.strip()
        for name in os.getenv(env_name, defaults).split(",")
        if name.strip()
    ]
    if not model_names:
        raise RuntimeError(f"{env_name} phải chứa ít nhất một model Gemini.")
    models = [
        ChatGoogleGenerativeAI(
            model=name,
            google_api_key=GOOGLE_API_KEY,
            temperature=temperature,
            max_retries=0,
        )
        for name in model_names
    ]
    return models[0].with_fallbacks(models[1:]) if len(models) > 1 else models[0]


flash_llm = _google_model_chain(
    "PRESALES_EXTRACT_MODELS",
    "gemini-3.5-flash-lite",
    temperature=0.0,
)
pro_llm = _google_model_chain(
    "PRESALES_REASONING_MODELS",
    "gemini-3.5-flash-lite",
    temperature=0.1,
)

extractor_chain = flash_llm.with_structured_output(RFPExtractionBatch)
metrics_chain = flash_llm.with_structured_output(ProjectScaleMetrics)
gap_batch_chain = pro_llm.with_structured_output(GapAnalysisBatch)
proposal_chain = pro_llm.with_structured_output(SolutionProposal)


@retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=2, min=6, max=30))
def _invoke_with_retry(chain, payload):
    return chain.invoke(payload)


def _build_sizing_input(
    metrics: ProjectScaleMetrics,
    custom_dev_mandays: float = 0.0,
) -> SizingInput:
    assumptions = []
    if metrics.total_users is None:
        assumptions.append(
            "HSMT chưa nêu tổng người dùng; tạm tính theo giả định 200 người dùng."
        )
    if metrics.ccu is None:
        assumptions.append("HSMT chưa nêu CCU; tạm tính theo giả định 100 CCU.")
    if metrics.storage_tb is None:
        assumptions.append("HSMT chưa nêu dung lượng; tạm tính theo giả định 1 TB.")
    if metrics.include_hardware is None:
        assumptions.append(
            "HSMT chưa xác định phạm vi hạ tầng; tạm tính có máy chủ/cloud."
        )

    return SizingInput(
        total_users=max(1, metrics.total_users or 200),
        ccu=max(1, metrics.ccu or 100),
        storage_tb=max(0.5, metrics.storage_tb or 1.0),
        custom_dev_mandays=max(0.0, custom_dev_mandays),
        include_hardware=(
            metrics.include_hardware
            if metrics.include_hardware is not None
            else True
        ),
        retention_years=metrics.retention_years,
        annual_pages=metrics.annual_pages,
        ai_concurrent_requests=metrics.ai_concurrent_requests,
        target_response_seconds=metrics.target_response_seconds,
        deployment_mode=metrics.deployment_mode.value,
        sizing_confirmed=metrics.sizing_confirmed,
        assumptions=assumptions,
    )


# =============================================================================
# NODE 1: Đọc HSMT qua Docling Serve & Gộp đoạn lớn để tiết kiệm số lượt gọi API
# =============================================================================
def parse_rfp_node(state: PresalesGraphState):
    md_content = convert_file_to_markdown(state["rfp_file_path"])
    chunks = chunk_markdown_by_headers(md_content, max_chunk_chars=28000, overlap_chars=300)
    return {
        "markdown_chunks": chunks,
        "status_message": f"Đã bóc tách HSMT thành {len(chunks)} phần mục lục.",
    }


def _normalize_evidence(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text).casefold()
    return re.sub(r"\s+", " ", normalized).strip()


# =============================================================================
# NODE 2: Bóc tách danh sách yêu cầu chuẩn hóa & thông số quy mô hệ thống
# =============================================================================
def extract_requirements_node(state: PresalesGraphState):
    extract_prompt = ChatPromptTemplate.from_messages([
        (
            "system",
            "Bạn là Chuyên gia Phân tích Hồ sơ mời thầu (Presales BA). "
            "Hãy trích xuất TẤT CẢ yêu cầu chức năng, phi chức năng, hạ tầng, tích hợp, năng lực nhà thầu và pháp lý từ đoạn văn bản HSMT sau. "
            "Bỏ qua các đoạn giới thiệu chung chung không mang tính yêu cầu. "
            "Phân loại đúng FUNCTIONAL, NON_FUNCTIONAL, INFRASTRUCTURE, INTEGRATION, QUALIFICATION hoặc LEGAL. "
            "Giữ nguyên văn bản nguồn, không gộp các yêu cầu có tiêu chí nghiệm thu khác nhau. "
            "Đánh mã tạm thời REQ-000 (hệ thống sẽ đánh lại số thứ tự sau)."
        ),
        ("human", "Mục tài liệu: {section_ref}\nTrang nguồn: {source_page}\n\nNội dung:\n{content}"),
    ])

    raw_reqs: List[RFPRequirement] = []
    for chunk in state["markdown_chunks"]:
        res: RFPExtractionBatch = _invoke_with_retry(
            extract_prompt | extractor_chain,
            {
                "section_ref": chunk["section_ref"],
                "source_page": chunk.get("source_page") or "không xác định",
                "content": chunk["content"],
            },
        )
        if res and getattr(res, "requirements", None):
            for requirement in res.requirements:
                if requirement.source_page is None:
                    requirement.source_page = chunk.get("source_page")
                if requirement.source_sheet is None and "Sheet:" in chunk["section_ref"]:
                    requirement.source_sheet = chunk["section_ref"].split("Sheet:", 1)[1].split(">", 1)[0].strip()
            raw_reqs.extend(res.requirements)

    # Đánh lại mã REQ-001, REQ-002... tuần tự toàn bộ hồ sơ
    numbered_reqs: List[RFPRequirement] = []
    for idx, req in enumerate(raw_reqs, start=1):
        req.req_id = f"REQ-{idx:03d}"
        numbered_reqs.append(req)

    # Trích xuất thông số quy mô (Users, CCU, Storage)
    infra_texts = "\n".join(
        f"- [{r.section_ref}] {r.original_text}"
        for r in numbered_reqs
        if r.category.value in ["INFRASTRUCTURE", "NON_FUNCTIONAL"]
    )
    metrics_prompt = ChatPromptTemplate.from_messages([
        (
            "system",
            "Trích xuất tổng số users, CCU, storage TB, thời gian lưu trữ năm, số trang xử lý mỗi năm, "
            "AI requests đồng thời, SLA phản hồi giây, yêu cầu GPU, và mô hình triển khai "
            "(ON_PREMISE, PRIVATE_CLOUD, PUBLIC_CLOUD, HYBRID), cùng phạm vi hạ tầng do nhà thầu cung cấp. "
            "Không suy diễn số liệu hay phạm vi hạ tầng không có trong nguồn; "
            "để trường tùy chọn null và liệt kê giả định/còn thiếu trong assumptions."
        ),
        ("human", "{infra_texts}"),
    ])
    scale_metrics: ProjectScaleMetrics = _invoke_with_retry(
        metrics_prompt | metrics_chain,
        {"infra_texts": infra_texts or "Không có thông số hạ tầng cụ thể."},
    )
    if scale_metrics is None:
        scale_metrics = ProjectScaleMetrics()

    return {
        "extracted_reqs": numbered_reqs,
        "scale_metrics": scale_metrics,
        "status_message": f"Đã trích xuất {len(numbered_reqs)} yêu cầu kỹ thuật.",
    }


# =============================================================================
# MAP ROUTER: Gom 12 yêu cầu thành 1 Batch để giảm 90% số request gọi Gemini
# =============================================================================
def map_reqs_to_workers(state: PresalesGraphState):
    reqs = state["extracted_reqs"]
    batch_size = 12
    target_mod = state.get("target_module")
    sends = [
        Send(
            "analyze_gap_worker",
            {
                "req_batch": reqs[i : i + batch_size],
                "target_module": target_mod,
            },
        )
        for i in range(0, len(reqs), batch_size)
    ]
    if not sends:
        sends.append(Send("analyze_gap_worker", {"req_batch": [], "target_module": target_mod}))
    return sends


def sizing_estimation_node(state: Dict):
    metrics = state.get("scale_metrics", ProjectScaleMetrics())
    if not isinstance(metrics, ProjectScaleMetrics):
        metrics = ProjectScaleMetrics(**metrics)
    sizing_input = _build_sizing_input(metrics)
    estimate = calculate_project_sizing_and_pricing(sizing_input)
    estimate["extended_metrics"] = metrics.model_dump()
    return {
        "preliminary_quote": estimate,
    }


# =============================================================================
# NODE 3 (BATCH WORKER): Truy xuất Hybrid RAG và đối chiếu cả lô trong 1 lần gọi
# =============================================================================
def analyze_gap_worker(state: GapWorkerState):
    gap_batch_prompt = ChatPromptTemplate.from_messages([
        (
            "system",
            "Bạn là Kiến trúc sư Giải pháp (Solution Architect). Bạn sẽ nhận được một DANH SÁCH CÁC YÊU CẦU HSMT "
            "kèm theo TÀI LIỆU ĐẶC TẢ SẢN PHẨM NỘI BỘ tương ứng cho từng yêu cầu.\n"
            "Hãy phân tích lần lượt TỪNG MÃ YÊU CẦU (req_id) và trả về đầy đủ danh sách kết quả trong trường `items`.\n"
            "QUY TẮC BẮT BUỘC:\n"
            "1. Giữ nguyên chính xác mã `req_id` của từng yêu cầu.\n"
            "2. Chỉ đánh giá STANDARD nếu tài liệu nội bộ mô tả rõ tính năng đáp ứng được.\n"
            "3. Nếu sản phẩm có nền tảng nhưng thiếu chi tiết nghiệp vụ đặc thù -> chọn CUSTOMIZATION và ước tính số ngày công (estimated_effort_md).\n"
            "4. Nếu cần thiết bị/dịch vụ ngoài (ký số, SMS, OCR, phần cứng...) -> chọn THIRD_PARTY.\n"
            "5. Mọi đánh giá STANDARD hoặc CUSTOMIZATION bắt buộc phải điền citation từ tài liệu được cấp. "
            "Sao chép chính xác doc_name, section_ref, snippet; điền source_page/source_sheet nếu nguồn có. "
            "Không suy diễn citation hoặc nguồn dự án không được truy xuất."
        ),
        (
            "human",
            "DANH SÁCH YÊU CẦU CẦN ĐỐI CHIẾU TRONG LÔ NÀY:\n\n{batch_payload}",
        ),
    ])

    req_objs: List[RFPRequirement] = [
        req if isinstance(req, RFPRequirement) else RFPRequirement(**req)
        for req in state["req_batch"]
    ]
    if not req_objs:
        return {"gap_results": []}

    # Truy xuất RAG từ PostgreSQL cục bộ cho từng yêu cầu trong batch (không tốn quota LLM)
    batch_blocks = []
    retrieved_by_req: Dict[str, List[Dict]] = {}
    retrieved_batches = hybrid_rag_search_batch(
        [req_obj.normalized_summary for req_obj in req_objs],
        module_name=state.get("target_module"),
        top_k=5,
        knowledge_tier="PRODUCT",
    )
    for req_obj, docs in zip(req_objs, retrieved_batches):
        retrieved_by_req[req_obj.req_id] = docs
        if docs:
            context_str = "\n".join(
                f"  * [{d['doc_name']} | Mục: {d['section_ref']}"
                f"{' | Trang: ' + str(d['source_page']) if d.get('source_page') else ''}"
                f"{' | Sheet: ' + str(d['source_sheet']) if d.get('source_sheet') else ''}"
                f" | Điểm: {d['cosine_similarity']}]: {d['content'][:900]}"
                for d in docs
            )
        else:
            context_str = "  * Không tìm thấy tài liệu nội bộ khớp trực tiếp."

        block = (
            f"=== YÊU CẦU {req_obj.req_id} ===\n"
            f"- Chỉ mục HSMT: {req_obj.section_ref} | Trang: {req_obj.source_page or 'không rõ'} | Mức độ: {req_obj.priority.value}\n"
            f"- Nội dung yêu cầu: {req_obj.original_text}\n"
            f"- Tài liệu sản phẩm nội bộ tham chiếu:\n{context_str}"
        )
        batch_blocks.append(block)

    batch_payload_str = "\n\n".join(batch_blocks)

    batch_res: GapAnalysisBatch = _invoke_with_retry(
        gap_batch_prompt | gap_batch_chain,
        {"batch_payload": batch_payload_str},
    )

    # Ánh xạ kết quả theo req_id và bù khuyết an toàn nếu LLM bỏ sót yêu cầu nào trong lô
    returned_map: Dict[str, GapAnalysisItem] = {}
    if batch_res and getattr(batch_res, "items", None):
        for item in batch_res.items:
            returned_map[item.req_id.strip()] = item

    results: List[GapAnalysisItem] = []
    for req_obj in req_objs:
        gap_item = returned_map.get(req_obj.req_id)
        if gap_item is None:
            gap_item = GapAnalysisItem(
                req_id=req_obj.req_id,
                compliance_status=ComplianceStatus.NEEDS_CLARIFICATION,
                confidence_score=0.5,
                technical_response="Cần rà soát bổ sung do phân tích tự động theo lô chưa trả về chi tiết mục này.",
                estimated_effort_md=0.0,
                clarification_question="Đề nghị đội Presales kiểm tra trực tiếp mục này trong HSMT.",
            )

        gap_item.req_id = req_obj.req_id

        docs = retrieved_by_req[req_obj.req_id]
        best_retrieval = max((float(d.get("cosine_similarity") or 0) for d in docs), default=0.0)
        gap_item.retrieval_score = best_retrieval
        evidence_docs = {
            (str(d["doc_name"]), str(d["section_ref"])): str(d["content"])
            for d in docs
        }
        verified_citations = []
        for citation in gap_item.citations:
            source = evidence_docs.get((citation.doc_name, citation.section_ref))
            snippet = _normalize_evidence(citation.snippet)
            matching_doc = next(
                (
                    doc for doc in docs
                    if doc["doc_name"] == citation.doc_name
                    and doc["section_ref"] == citation.section_ref
                ),
                None,
            )
            page_matches = (
                matching_doc is not None
                and citation.source_page == matching_doc.get("source_page")
                and citation.source_sheet == matching_doc.get("source_sheet")
            )
            if source and page_matches and len(snippet) >= 20 and snippet in _normalize_evidence(source):
                verified_citations.append(citation)
        gap_item.citations = verified_citations

        retrieval_threshold = float(os.getenv("MIN_RAG_COSINE_SCORE", "0.25"))
        requires_evidence = gap_item.compliance_status in {
            ComplianceStatus.STANDARD,
            ComplianceStatus.CUSTOMIZATION,
        }
        if requires_evidence and (
            best_retrieval < retrieval_threshold or not verified_citations
        ):
            gap_item.compliance_status = ComplianceStatus.NEEDS_CLARIFICATION
            gap_item.confidence_score = 0.45
            gap_item.clarification_question = (
                "Cần đội kỹ thuật xác nhận: chưa tìm thấy bằng chứng nội bộ đủ điểm truy xuất và trích dẫn hợp lệ."
            )

        results.append(gap_item)

    return {"gap_results": results}


# =============================================================================
# NODE 4: Kiểm tra chất lượng & Đánh dấu các dòng cần Presales ưu tiên duyệt
# =============================================================================
def quality_gate_node(state: PresalesGraphState):
    low_conf = [
        item.req_id
        for item in state["gap_results"]
        if item.confidence_score < 0.75
        or item.retrieval_score < float(os.getenv("MIN_RAG_COSINE_SCORE", "0.25"))
        or item.compliance_status in [
            ComplianceStatus.CUSTOMIZATION,
            ComplianceStatus.OUT_OF_SCOPE,
            ComplianceStatus.NEEDS_CLARIFICATION,
        ]
    ]
    return {
        "low_confidence_ids": low_conf,
        "status_message": f"Đã phân tích xong {len(state['gap_results'])} yêu cầu. Có {len(low_conf)} mục cần chuyên viên duyệt.",
    }


# =============================================================================
# NODE 5: Điểm dừng Human-in-the-Loop (Chờ con người duyệt & chỉnh sửa)
# =============================================================================
def human_review_node(state: PresalesGraphState):
    return {
        "status_message": "Chuyên viên Presales đã phê duyệt bảng Gap Analysis.",
    }


# =============================================================================
# NODE 6: Tính toán dự toán tự động từ các hạng mục đã được con người phê duyệt
# =============================================================================
def calculate_pricing_node(state: PresalesGraphState):
    total_custom_md = sum(
        item.estimated_effort_md
        for item in state["gap_results"]
        if item.compliance_status == ComplianceStatus.CUSTOMIZATION
    )
    metrics = state["scale_metrics"]
    if not isinstance(metrics, ProjectScaleMetrics):
        metrics = ProjectScaleMetrics(**metrics)

    sizing_input = _build_sizing_input(metrics, custom_dev_mandays=total_custom_md)
    quote = calculate_project_sizing_and_pricing(sizing_input)
    return {
        "pricing_quote": quote,
        "status_message": f"Đã lập dự toán hoàn chỉnh: {quote['grand_total_vnd']:,.0f} VNĐ.",
    }


def solution_proposal_node(state: PresalesGraphState):
    reqs = state.get("extracted_reqs", [])
    gaps = state.get("gap_results", [])
    metrics = state.get("scale_metrics", ProjectScaleMetrics())
    historical = hybrid_rag_search(
        query="Phương án triển khai, tích hợp và kinh nghiệm dự án tương tự",
        top_k=3,
        knowledge_tier="HISTORICAL",
        industry=state.get("industry") or None,
    )
    historical_context = "\n".join(
        f"- {item['doc_name']} ({item['section_ref']}): {item['content'][:500]}"
        for item in historical
    ) or "Không có hồ sơ quá khứ phù hợp; không được khẳng định kinh nghiệm đã triển khai."

    prompt = ChatPromptTemplate.from_messages([
        (
            "system",
            "Bạn là Solution Architect và Proposal Writer. Chỉ tổng hợp từ dữ liệu đã cung cấp, "
            "không khẳng định tính năng, chứng chỉ, kinh nghiệm, SLA hoặc hạ tầng không có bằng chứng. "
            "Nếu thiếu thông tin, ghi rõ trong assumptions hoặc risks_and_open_questions. "
            "Viết tiếng Việt trang trọng phù hợp hồ sơ đề xuất."
        ),
        (
            "human",
            "Metrics: {metrics}\n"
            "Yêu cầu: {requirements}\n"
            "Kết quả GAP đã duyệt: {gaps}\n"
            "Dự toán: {quote}\n"
            "Hồ sơ quá khứ (chỉ dùng làm tham khảo, không khẳng định nếu không có): {history}",
        ),
    ])
    proposal = _invoke_with_retry(
        prompt | proposal_chain,
        {
            "metrics": metrics.model_dump() if isinstance(metrics, ProjectScaleMetrics) else metrics,
            "requirements": [r.model_dump() if hasattr(r, "model_dump") else r for r in reqs],
            "gaps": [g.model_dump() if hasattr(g, "model_dump") else g for g in gaps],
            "quote": state.get("pricing_quote", {}),
            "history": historical_context,
        },
    )
    deployment = metrics.deployment_mode.value if isinstance(metrics, ProjectScaleMetrics) else "UNSPECIFIED"
    mermaid = (
        "flowchart LR\n"
        "  Users[Users / Business Systems] --> Edge[Network Edge / WAF]\n"
        f"  Edge --> App[Presales Solution - {deployment}]\n"
        "  App --> DB[(Application DB / pgvector)]\n"
        "  App --> Files[(Document Storage)]\n"
        "  App --> External[External APIs / Identity / Signing]\n"
    )
    return {
        "solution_proposal": proposal.model_dump(),
        "architecture_mermaid": mermaid,
    }