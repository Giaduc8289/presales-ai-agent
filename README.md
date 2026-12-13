# Presales AI Agent

Ứng dụng Streamlit phân tích HSMT, đối chiếu GAP theo kho tri thức PostgreSQL/pgvector và lập dự toán.

## Khởi chạy nhanh

```powershell
Copy-Item .env.example .env
.venv\Scripts\Activate.ps1
python app/core/database.py
python app/tools/seed_pricing_norms.py
streamlit run app/ui/streamlit_app.py
```

Hoặc chạy các dịch vụ Docker:

```powershell
docker compose up -d --build
```

Sau đó mở `http://localhost:8501`.

## Cấu hình bắt buộc

- `DATABASE_URL`: PostgreSQL chứa dữ liệu ứng dụng.
- `LANGGRAPH_CHECKPOINT_DB`: PostgreSQL dành cho LangGraph checkpoint.
- `GOOGLE_API_KEY` hoặc `GOOGLE_API_KEYS`: key Gemini.
- `PRESALES_EXTRACT_MODELS`: model nhanh cho trích xuất; danh sách fallback phân tách bằng dấu phẩy.
- `PRESALES_REASONING_MODELS`: model suy luận cho GAP/proposal; danh sách fallback phân tách bằng dấu phẩy.
- `DOCLING_API_URL`: Docling service.
- `LANGFUSE_*`: thông tin observability.
- `MIN_RAG_COSINE_SCORE`: ngưỡng similarity tối thiểu cho grounding; cần hiệu chỉnh bằng bộ benchmark nội bộ.
- `RERANKER_MODEL_PATH`: đường dẫn model CrossEncoder đã tải sẵn tại local; để trống thì chỉ dùng Hybrid RRF.

Thêm `STREAMLIT_APP_PASSWORD` để bật mật khẩu đăng nhập cơ bản.

### Lịch sử phân tích HSMT

Ứng dụng lưu thông tin hồ sơ cùng `thread_id` của LangGraph vào bảng `analysis_cases` và đối chiếu tệp bằng SHA-256. Có thể mở lại kết quả đang chờ duyệt hoặc đã duyệt từ lịch sử mà không gọi lại mô hình. Khi nội dung, tham số phân tích, model, mã xử lý hoặc kho tri thức thay đổi, giao diện đánh dấu kết quả cũ và cho phép tạo phân tích mới.

Tệp tải lên được lưu theo mã nội dung để không ghi đè các hồ sơ khác trùng tên. Khi định mức giá thay đổi, có thể cập nhật lại Excel và Word từ kết quả đã duyệt mà không chạy lại AI.

### Reranker local tùy chọn

```powershell
pip install -r requirements-reranker.txt
```

Tải model BGE CrossEncoder vào thư mục local nội bộ, sau đó cấu hình `RERANKER_MODEL_PATH` tới thư mục đó. Ứng dụng không tự tải model hay gửi nội dung hồ sơ tới dịch vụ rerank bên ngoài.

### Tầng tri thức

- `PRODUCT`: tài liệu sản phẩm, SRS, API và kiến trúc; chỉ tầng này dùng để chấm GAP Standard/Customization.
- `HISTORICAL`: hồ sơ quá khứ; lọc được theo lĩnh vực và năm, dùng làm tham khảo khi soạn đề xuất.
- Đưa proposal đã duyệt vào kho lịch sử là thao tác opt-in trên giao diện; cần đảm bảo nội dung được phép tái sử dụng.
- Trong tab kho tri thức, có thể xem nội dung đã chia đoạn, tải dữ liệu tri thức dạng CSV và tải tệp nguồn nếu tệp còn trên máy chủ, khớp với bản đã nạp.

### Mẫu báo cáo

Tab **Quản lý mẫu báo cáo** cho phép tải lên và quản lý phiên bản mẫu Excel/Word, chọn mẫu mặc định riêng cho từng loại và giữ lại các phiên bản cũ. Tệp được lưu trong `storage/report_templates`; metadata và mẫu mặc định được lưu trong bảng `report_templates`. Hồ sơ đã xuất lưu ID phiên bản đã dùng, nên đổi mẫu mặc định không làm thay đổi kết quả khi mở lại hoặc xuất lại hồ sơ đó.

- **Excel:** dùng cấu trúc ba sheet chuẩn `Tổng Quan & KPI`, `Ma Trận Tuân Thủ` và `Dự Toán Chi Phí`. Có thể chỉnh định dạng, kích thước cột/dòng và logo trên một bản báo cáo hiện có rồi tải lên làm mẫu; ứng dụng thay dữ liệu ô bằng kết quả mới.
- **Word:** tải lên `.docx` dùng cú pháp Jinja của `docxtpl`. Context có các trường `bid_name`, `proposal`, `metrics`, `pricing_quote`, `requirements`, `gap_results` và `architecture_mermaid`.
- Mẫu Word cấu hình cũ qua `PRESALES_PROPOSAL_TEMPLATE` được đăng ký làm phiên bản ban đầu nếu tệp còn tồn tại khi khởi tạo danh mục mẫu.

### Phê duyệt định mức giá

Các hàng trong `pricing_norms` mặc định chưa được phê duyệt; báo giá được gắn trạng thái `PROVISIONAL`. Sau khi kiểm tra đơn giá và sizing rule, người có thẩm quyền cần phê duyệt từng mã định mức trong PostgreSQL, ví dụ:

```sql
UPDATE pricing_norms SET is_approved = TRUE WHERE item_code = 'LIC_CORE_BASE';
```

## Kiểm tra

```powershell
.venv\Scripts\python.exe -m pytest -q tests/test_project_optimization.py
```

## Bảo mật

- Không commit `.env`.
- Thu hồi và thay key mặc định trước khi triển khai.
- Chỉ expose Streamlit/Langfuse trong mạng tin cậy hoặc đặt sau reverse proxy có xác thực/TLS.
