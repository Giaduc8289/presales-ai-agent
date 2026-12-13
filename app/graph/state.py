from typing import Annotated, List, Dict, Any, TypedDict
from app.graph.schemas import (
    RFPRequirement,
    GapAnalysisItem,
    ProjectScaleMetrics,
)


def merge_gap_results(
    existing: List[GapAnalysisItem],
    new_items: List[GapAnalysisItem],
) -> List[GapAnalysisItem]:
    """
    Reducer lũy đẳng (Idempotent): Gộp danh sách GapAnalysisItem theo req_id.
    Nếu req_id đã tồn tại (do retry worker hoặc do con người chỉnh sửa), bản mới sẽ ghi đè bản cũ.
    """
    merged_map: Dict[str, GapAnalysisItem] = {}
    for item in existing or []:
        obj = item if isinstance(item, GapAnalysisItem) else GapAnalysisItem(**item)
        merged_map[obj.req_id] = obj

    for item in new_items or []:
        obj = item if isinstance(item, GapAnalysisItem) else GapAnalysisItem(**item)
        merged_map[obj.req_id] = obj

    # Sắp xếp lại theo thứ tự req_id (REQ-001, REQ-002...)
    return sorted(merged_map.values(), key=lambda x: x.req_id)


class PresalesGraphState(TypedDict):
    rfp_file_path: str
    target_module: str
    industry: str
    markdown_chunks: List[Dict[str, str]]
    extracted_reqs: List[RFPRequirement]
    scale_metrics: ProjectScaleMetrics
    gap_results: Annotated[List[GapAnalysisItem], merge_gap_results]
    low_confidence_ids: List[str]
    preliminary_quote: Dict[str, Any]
    pricing_quote: Dict[str, Any]
    solution_proposal: Dict[str, Any]
    architecture_mermaid: str
    status_message: str


class GapWorkerState(TypedDict):
    req_batch: List[RFPRequirement]
    target_module: str