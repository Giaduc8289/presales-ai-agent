import uuid
from app.graph.workflow import get_compiled_graph, get_langfuse_handler
from app.graph.schemas import ComplianceStatus


def run_end_to_end_demo(rfp_path: str):
    thread_id = f"bid_{uuid.uuid4().hex[:8]}"
    langfuse_cb = get_langfuse_handler(session_id=thread_id)

    config = {
        "configurable": {"thread_id": thread_id},
        "callbacks": [langfuse_cb],
        "max_concurrency": 2,  # Phù hợp hạn mức 15 RPM của Free Tier # Giới hạn 5 worker chạy song song để tránh Rate Limit API
    }

    with get_compiled_graph() as graph:
        print(f"🚀 [GIAI ĐOẠN 1] Khởi chạy phân tích HSMT (Thread ID: {thread_id})...")
        initial_input = {
            "rfp_file_path": rfp_path,
            "target_module": "Core_Product",
            "gap_results": [],
        }

        # Graph sẽ chạy từ START -> quality_gate và TỰ ĐỘNG DỪNG trước human_review
        graph.invoke(initial_input, config=config)

        # Kiểm tra trạng thái đang tạm dừng trong PostgreSQL
        snapshot = graph.get_state(config)
        print(f"\n⏸️  Hệ thống đã tạm dừng tại node tiếp theo: {snapshot.next}")
        print(f"📢 Trạng thái: {snapshot.values.get('status_message')}")

        gap_list = snapshot.values.get("gap_results", [])
        low_conf_ids = snapshot.values.get("low_confidence_ids", [])

        print(f"\n📋 KẾT QUẢ PHÂN TÍCH SƠ BỘ ({len(gap_list)} yêu cầu):")
        for item in gap_list[:10]:  # In thử 10 dòng đầu
            flag = "⚠️ CẦN DUYỆT" if item.req_id in low_conf_ids else "✅ OK"
            print(
                f"  - {item.req_id} | {item.compliance_status.value:<19} | "
                f"Effort: {item.estimated_effort_md:>4} MD | {flag}"
            )

        # =====================================================================
        # GIAI ĐOẠN 2: MÔ PHỎNG CON NGƯỜI REVIEW & CHỈNH SỬA TRÊN GIAO DIỆN
        # =====================================================================
        print("\n👨‍💻 [GIAI ĐOẠN 2] Kỹ sư Presales đang duyệt và điều chỉnh effort...")
        updated_items = []
        for item in gap_list:
            item.human_verified = True
            # Giả lập kỹ sư sửa dòng đầu tiên thành CUSTOMIZATION với 12 man-days
            if item.req_id == "REQ-001":
                item.compliance_status = ComplianceStatus.CUSTOMIZATION
                item.estimated_effort_md = 12.0
                item.gap_description = "Cần bổ sung luồng phê duyệt 3 cấp theo quy chế đặc thù của khách hàng."
            updated_items.append(item)

        # Cập nhật state vào PostgreSQL checkpoint
        graph.update_state(
            config=config,
            values={"gap_results": updated_items},
        )

        # =====================================================================
        # GIAI ĐOẠN 3: TIẾP TỤC CHẠY LUỒNG TÍNH DỰ TOÁN SAU KHI DUYỆT
        # =====================================================================
        print("▶️  [GIAI ĐOẠN 3] Tiếp tục luồng để lập dự toán chi phí...")
        final_state = graph.invoke(None, config=config)

        quote = final_state.get("pricing_quote", {})
        print(f"\n💰 DỰ TOÁN TỔNG HỢP SAU KHI DUYỆT: {quote.get('grand_total_vnd', 0):,.0f} VNĐ")
        for row in quote.get("line_items", []):
            print(f"   • {row['item_name']}: {row['quantity']} {row['unit']} = {row['subtotal']:,.0f} VNĐ")


if __name__ == "__main__":
    # Bạn có thể dùng ngay một file Word/PDF yêu cầu khách hàng trong storage/uploads để test
    sample_rfp = r"storage\uploads\PTSC_eOffice_SRS_Quan_ly_lich_bieu.docx"
    run_end_to_end_demo(sample_rfp)