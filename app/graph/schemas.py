from enum import Enum
from typing import List, Optional, Dict, Any
from pydantic import BaseModel, Field, field_validator


class RequirementCategory(str, Enum):
    FUNCTIONAL = "FUNCTIONAL"
    NON_FUNCTIONAL = "NON_FUNCTIONAL"
    INFRASTRUCTURE = "INFRASTRUCTURE"
    INTEGRATION = "INTEGRATION"
    QUALIFICATION = "QUALIFICATION"
    LEGAL = "LEGAL"


class DeploymentMode(str, Enum):
    ON_PREMISE = "ON_PREMISE"
    PRIVATE_CLOUD = "PRIVATE_CLOUD"
    PUBLIC_CLOUD = "PUBLIC_CLOUD"
    HYBRID = "HYBRID"
    UNSPECIFIED = "UNSPECIFIED"


class PriorityLevel(str, Enum):
    MANDATORY = "MANDATORY"
    OPTIONAL = "OPTIONAL"


class RFPRequirement(BaseModel):
    req_id: str = Field(..., description="Mã định danh duy nhất, ví dụ: REQ-001")
    section_ref: str = Field(..., description="Chỉ mục chương/mục trong HSMT")
    category: RequirementCategory
    priority: PriorityLevel
    original_text: str = Field(..., description="Trích dẫn nguyên văn yêu cầu từ HSMT")
    normalized_summary: str = Field(..., description="Tóm tắt yêu cầu kỹ thuật ngắn gọn để tìm kiếm RAG")
    source_page: Optional[int] = Field(None, ge=1, description="Số trang nguồn nếu xác định được")
    source_sheet: Optional[str] = Field(None, description="Tên sheet nguồn nếu đầu vào là Excel")


class RFPExtractionBatch(BaseModel):
    requirements: List[RFPRequirement] = Field(default_factory=list)


class ProjectScaleMetrics(BaseModel):
    total_users: Optional[int] = Field(None, ge=1, description="Tổng số người dùng được nêu trong HSMT")
    ccu: Optional[int] = Field(None, ge=1, description="Số người dùng truy cập đồng thời cao điểm CCU")
    storage_tb: Optional[float] = Field(None, gt=0, description="Dung lượng lưu trữ ước tính tính theo TB")
    include_hardware: Optional[bool] = Field(None, description="HSMT có yêu cầu nhà thầu cung cấp hạ tầng máy chủ/cloud không")
    retention_years: Optional[float] = Field(None, gt=0, description="Thời gian lưu trữ dữ liệu tính theo năm")
    annual_pages: Optional[int] = Field(None, ge=0, description="Số trang tài liệu xử lý mỗi năm")
    ai_concurrent_requests: Optional[int] = Field(None, ge=0, description="Số yêu cầu AI đồng thời")
    target_response_seconds: Optional[float] = Field(None, gt=0, description="Thời gian phản hồi mục tiêu")
    deployment_mode: DeploymentMode = DeploymentMode.UNSPECIFIED
    assumptions: List[str] = Field(default_factory=list)
    sizing_confirmed: bool = False


class ComplianceStatus(str, Enum):
    STANDARD = "STANDARD"                       # Đáp ứng sẵn 100%
    CUSTOMIZATION = "CUSTOMIZATION"             # Cần lập trình tùy biến
    THIRD_PARTY = "THIRD_PARTY"                 # Cần tích hợp giải pháp bên thứ 3
    OUT_OF_SCOPE = "OUT_OF_SCOPE"               # Ngoài phạm vi / Không đáp ứng
    NEEDS_CLARIFICATION = "NEEDS_CLARIFICATION" # Hồ sơ viết mơ hồ, cần làm rõ thầu


class EvidenceCitation(BaseModel):
    doc_name: str = Field(..., description="Tên tài liệu nội bộ được trích dẫn")
    section_ref: str = Field(..., description="Tên mục/chương trong tài liệu nội bộ")
    snippet: str = Field(..., description="Đoạn nội dung chứng minh khả năng đáp ứng")
    source_page: Optional[int] = Field(None, ge=1)
    source_sheet: Optional[str] = None


class GapAnalysisItem(BaseModel):
    req_id: str
    compliance_status: ComplianceStatus
    confidence_score: float = Field(..., ge=0.0, le=1.0, description="Độ tự tin đánh giá từ 0.0 đến 1.0")
    retrieval_score: float = Field(default=0.0, ge=0.0, description="Điểm tương đồng cao nhất từ truy xuất tri thức")
    technical_response: str = Field(..., description="Nội dung giải trình kỹ thuật đưa vào hồ sơ thầu")
    gap_description: Optional[str] = Field(None, description="Mô tả phần thiếu hụt nếu là CUSTOMIZATION hoặc THIRD_PARTY")
    estimated_effort_md: float = Field(default=0.0, ge=0.0, description="Số ngày công (Man-days) ước tính để tùy biến")
    citations: List[EvidenceCitation] = Field(default_factory=list)
    clarification_question: Optional[str] = Field(None, description="Câu hỏi làm rõ thầu nếu NEEDS_CLARIFICATION")
    human_verified: bool = Field(default=False, description="Cờ xác nhận kỹ sư Presales đã duyệt")

    @field_validator("estimated_effort_md", mode="before")
    @classmethod
    def coerce_null_effort(cls, v):
        if v is None or v == "":
            return 0.0
        return float(v)
        
class GapAnalysisBatch(BaseModel):
    items: List[GapAnalysisItem] = Field(
        default_factory=list,
        description="Danh sách kết quả đối chiếu Gap tương ứng với từng req_id trong lô yêu cầu đầu vào",
    )


class SolutionProposal(BaseModel):
    executive_summary: str
    solution_overview: str
    integration_approach: List[str] = Field(default_factory=list)
    security_and_deployment: List[str] = Field(default_factory=list)
    assumptions: List[str] = Field(default_factory=list)
    risks_and_open_questions: List[str] = Field(default_factory=list)