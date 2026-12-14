import os
import math
from typing import Dict, List
import psycopg
from psycopg.rows import dict_row
from pydantic import BaseModel, Field
from typing import Optional
from dotenv import load_dotenv

load_dotenv()
CONN_STR = os.getenv("LANGGRAPH_CHECKPOINT_DB")


class SizingInput(BaseModel):
    total_users: int = Field(..., ge=1, description="Tổng số người dùng hệ thống (Named Users)")
    ccu: int = Field(..., ge=1, description="Số người dùng truy cập đồng thời cao điểm (CCU)")
    storage_tb: float = Field(default=1.0, ge=0.1, description="Dung lượng lưu trữ dữ liệu/tài liệu ước tính (TB)")
    custom_dev_mandays: float = Field(default=0.0, ge=0.0, description="Tổng số ngày công lập trình tùy biến từ Gap Analysis")
    include_hardware: bool = Field(default=True, description="Có tính chi phí hạ tầng máy chủ/cloud vào báo giá không")
    retention_years: Optional[float] = Field(default=None, gt=0)
    annual_pages: Optional[int] = Field(default=None, ge=0)
    ai_concurrent_requests: Optional[int] = Field(default=None, ge=0)
    target_response_seconds: Optional[float] = Field(default=None, gt=0)
    deployment_mode: str = "UNSPECIFIED"
    sizing_confirmed: bool = False
    assumptions: List[str] = Field(default_factory=list)


def calculate_project_sizing_and_pricing(params: SizingInput) -> Dict:
    """
    Tính toán cấu hình hạ tầng, số lượng license và dự toán chi phí dựa trên
    định mức chuẩn lưu trong PostgreSQL (bảng pricing_norms).
    """
    with psycopg.connect(CONN_STR, row_factory=dict_row) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "ALTER TABLE pricing_norms ADD COLUMN IF NOT EXISTS "
                "is_approved BOOLEAN NOT NULL DEFAULT FALSE;"
            )
            cur.execute("SELECT * FROM pricing_norms;")
            norms = {row["item_code"]: dict(row) for row in cur.fetchall()}

    if not norms:
        raise ValueError("Bảng pricing_norms đang trống. Hãy chạy seed_pricing_norms.py trước.")

    line_items: List[Dict] = []
    assumptions: List[str] = list(params.assumptions)
    if not params.sizing_confirmed:
        assumptions.append(
            "Thông số quy mô chưa được người phụ trách xác nhận; "
            "dự toán chỉ mang tính tham khảo, chưa thể phát hành chính thức."
        )
    unapproved_norms = sorted(
        code for code, norm in norms.items()
        if not bool(norm.get("is_approved", False))
    )
    if unapproved_norms:
        assumptions.append(
            "BẢN NHÁP: các định mức chưa được phê duyệt: "
            + ", ".join(unapproved_norms)
            + ". Không phát hành tổng tiền này như báo giá chính thức."
        )

    def add_item(code: str, qty: float, note: str):
        norm = norms[code]
        unit_price = float(norm["unit_price"])
        subtotal = round(qty * unit_price, 0)
        line_items.append({
            "item_code": code,
            "category": norm["category"],
            "item_name": norm["item_name"],
            "unit": norm["unit"],
            "quantity": qty,
            "unit_price": unit_price,
            "subtotal": subtotal,
            "calculation_note": note,
        })

    # 1. Tính License phần mềm
    core_norm = norms["LIC_CORE_BASE"]
    included_users = core_norm["sizing_rule"].get("included_users", 200)
    add_item("LIC_CORE_BASE", 1, f"Gói nền tảng cơ bản (đã bao gồm {included_users} users)")

    extra_users = max(0, params.total_users - included_users)
    if extra_users > 0:
        add_item("LIC_NAMED_USER", extra_users, f"Mở rộng thêm {extra_users} users vượt định mức cơ bản")

    # 2. Tính Hạ tầng (nếu gói thầu yêu cầu)
    if params.include_hardware:
        app_norm = norms["INFRA_APP_NODE"]
        max_ccu = app_norm["sizing_rule"].get("max_ccu_per_node", 500)
        min_nodes = app_norm["sizing_rule"].get("min_nodes", 2)
        app_nodes = max(min_nodes, math.ceil(params.ccu / max_ccu))
        add_item("INFRA_APP_NODE", app_nodes, f"Đáp ứng {params.ccu} CCU (tối thiểu {min_nodes} node chạy HA)")

        db_norm = norms["INFRA_DB_CLUSTER"]
        max_db_ccu = db_norm["sizing_rule"].get("max_ccu_per_cluster", 3000)
        db_clusters = max(1, math.ceil(params.ccu / max_db_ccu))
        add_item("INFRA_DB_CLUSTER", db_clusters, f"Cụm DB chịu tải cho {params.ccu} CCU")

        st_norm = norms["INFRA_STORAGE_TB"]
        multiplier = st_norm["sizing_rule"].get("backup_multiplier", 1.5)
        source_storage_tb = params.storage_tb
        storage_basis = f"{params.storage_tb} TB khai báo"
        gb_per_page = st_norm["sizing_rule"].get("gb_per_page")
        if params.annual_pages and params.retention_years and gb_per_page:
            source_storage_tb = (params.annual_pages * params.retention_years * gb_per_page) / 1024
            storage_basis = (
                f"{params.annual_pages:,} trang/năm x {params.retention_years:g} năm "
                f"x {gb_per_page} GB/trang"
            )
        elif params.annual_pages and params.retention_years:
            assumptions.append(
                "Chưa tính dung lượng từ số trang và thời gian lưu trữ: cần cấu hình sizing_rule.gb_per_page "
                "đã được doanh nghiệp xác nhận."
            )
        total_storage = math.ceil(source_storage_tb * multiplier)
        add_item("INFRA_STORAGE_TB", total_storage, f"{storage_basis} x hệ số backup {multiplier}")

        if params.ai_concurrent_requests:
            gpu_norm = norms.get("INFRA_GPU_NODE")
            if gpu_norm:
                max_requests = gpu_norm["sizing_rule"].get("max_ai_requests_per_node")
                if max_requests:
                    gpu_nodes = max(1, math.ceil(params.ai_concurrent_requests / max_requests))
                    add_item(
                        "INFRA_GPU_NODE",
                        gpu_nodes,
                        f"{params.ai_concurrent_requests} AI requests đồng thời / {max_requests} mỗi node",
                    )
                else:
                    assumptions.append("Định mức INFRA_GPU_NODE thiếu max_ai_requests_per_node; GPU chưa được sizing.")
            else:
                assumptions.append(
                    "RFP có yêu cầu AI đồng thời nhưng chưa có định mức INFRA_GPU_NODE được phê duyệt; "
                    "GPU chưa được tính vào giá."
                )

    # 3. Tính Nhân sự Customization & Triển khai
    if params.custom_dev_mandays > 0:
        add_item("MD_DEV_SENIOR", params.custom_dev_mandays, "Tổng hợp từ các hạng mục CUSTOMIZATION trong bảng Gap Analysis")
        ba_ratio = norms["MD_BA_QC"]["sizing_rule"].get("ratio_to_dev", 0.35)
        ba_days = math.ceil(params.custom_dev_mandays * ba_ratio)
        add_item("MD_BA_QC", ba_days, f"Tính bằng {int(ba_ratio*100)}% nỗ lực lập trình tùy biến")

    base_deploy = norms["MD_DEPLOY_TRAIN"]["sizing_rule"].get("base_days", 10)
    extra_deploy = math.floor(params.total_users / 500) * 3
    total_deploy_days = base_deploy + extra_deploy
    add_item("MD_DEPLOY_TRAIN", total_deploy_days, f"{base_deploy} ngày chuẩn + {extra_deploy} ngày theo quy mô {params.total_users} users")
    if params.target_response_seconds:
        assumptions.append(
            "SLA phản hồi mục tiêu đã được trích xuất nhưng chưa có benchmark/công thức sizing tương ứng; "
            "cần xác nhận tải và cấu hình trước khi cam kết."
        )
    if params.deployment_mode != "UNSPECIFIED":
        assumptions.append(
            f"Mô hình triển khai {params.deployment_mode} cần được xác nhận với kiến trúc và bảng giá hạ tầng."
        )

    # Tổng hợp chi phí theo từng nhóm
    summary_by_category = {}
    for item in line_items:
        cat = item["category"]
        summary_by_category[cat] = summary_by_category.get(cat, 0) + item["subtotal"]

    grand_total = sum(summary_by_category.values())

    return {
        "input_assumptions": params.model_dump(),
        "line_items": line_items,
        "summary_by_category": summary_by_category,
        "grand_total_vnd": grand_total,
        "assumptions": assumptions,
        "pricing_status": "PROVISIONAL" if unapproved_norms or assumptions else "APPROVED",
    }


if __name__ == "__main__":
    # Kiểm thử dự toán cho một gói thầu quy mô 1.200 users, 400 CCU, 35 man-days tùy biến
    sample_input = SizingInput(
        total_users=1200,
        ccu=400,
        storage_tb=2.0,
        custom_dev_mandays=35.0,
        include_hardware=True,
    )
    quote = calculate_project_sizing_and_pricing(sample_input)
    print(f"💰 TỔNG DỰ TOÁN GÓI THẦU: {quote['grand_total_vnd']:,.0f} VNĐ\n")
    for row in quote["line_items"]:
        print(f"- [{row['category']}] {row['item_name']}: {row['quantity']} {row['unit']} = {row['subtotal']:,.0f} VNĐ")