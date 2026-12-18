# Presales AI Agent

Ứng dụng Streamlit phân tích HSMT, đối chiếu GAP theo kho tri thức PostgreSQL/pgvector và lập dự toán.

## Cài đặt và chạy local (Windows)

Cần cài Docker Desktop và khởi động Docker trước khi cài. Mở PowerShell tại thư mục dự án:

```powershell
.\install-local.ps1
```

Script tạo `.env` với mật khẩu ngẫu nhiên cho PostgreSQL và đăng nhập local, sau đó build và chạy ứng dụng. Có thể bỏ trống Gemini API key lúc cài, nhưng cần cấu hình `GOOGLE_API_KEY` trong `.env` để dùng các tính năng AI. Ứng dụng mở tại [http://localhost:8501](http://localhost:8501); đăng nhập bằng mật khẩu script in ra.

PostgreSQL/pgvector, ứng dụng và Docling chạy bằng Docker Compose. Dữ liệu PostgreSQL được giữ trong Docker volume `postgres-data`; tệp tải lên và kết quả được lưu trong `storage`. Chỉ giao diện ứng dụng được expose trên `localhost`, không mở cổng PostgreSQL ra mạng.

Các lệnh vận hành:

```powershell
docker compose logs -f presales-app
docker compose stop
docker compose up -d
```

Để sao lưu, dừng ứng dụng và sao lưu cả volume `postgres-data` cùng thư mục `storage`. `docker compose down -v` sẽ xóa volume cơ sở dữ liệu.

Có thể chạy tracing Langfuse tùy chọn bằng:

```powershell
docker compose --profile observability up -d
```

Muốn đăng nhập OIDC thay cho mật khẩu local, cấu hình `.streamlit/secrets.toml` và `PRESALES_AUTH_MODE=oidc` trong `.env`.

### Chạy trực tiếp bằng Python

Nếu không dùng Docker, cài PostgreSQL có pgvector, cấu hình `.env` và chạy:

```powershell
Copy-Item .env.example .env
.venv\Scripts\Activate.ps1
python app/core/database.py
python app/tools/seed_pricing_norms.py
streamlit run app/ui/streamlit_app.py
```

## Cấu hình bắt buộc

- `DATABASE_URL`: PostgreSQL chứa dữ liệu ứng dụng.
- `LANGGRAPH_CHECKPOINT_DB`: PostgreSQL dành cho LangGraph checkpoint.
- `POSTGRES_PASSWORD`: mật khẩu PostgreSQL dùng bởi gói Docker Compose.
- `GOOGLE_API_KEY` hoặc `GOOGLE_API_KEYS`: key Gemini.
- `PRESALES_EXTRACT_MODELS`: model nhanh cho trích xuất; danh sách fallback phân tách bằng dấu phẩy.
- `PRESALES_REASONING_MODELS`: model suy luận cho GAP/proposal; danh sách fallback phân tách bằng dấu phẩy.
- `DOCLING_API_URL`: Docling service.
- `LANGFUSE_*`: thông tin observability.
- `MIN_RAG_COSINE_SCORE`: ngưỡng similarity tối thiểu cho grounding; cần hiệu chỉnh bằng bộ benchmark nội bộ.
- `RERANKER_MODEL_PATH`: đường dẫn model CrossEncoder đã tải sẵn tại local; để trống thì chỉ dùng Hybrid RRF.

### Đăng nhập và phân quyền

Triển khai nhiều người dùng dùng OIDC. Sao chép `.streamlit/secrets.toml.example` thành
`.streamlit/secrets.toml`, đăng ký callback URL với IdP và điền thông tin client. Claim vai trò
được chọn bằng `PRESALES_OIDC_ROLE_CLAIM`; `PRESALES_OIDC_ROLE_MAP_JSON` ánh xạ giá trị từ IdP
thành `admin`, `analyst`, `approver`, `pricing_manager` hoặc `knowledge_manager`. Tài khoản không
có vai trò hợp lệ sẽ không vào được ứng dụng.

Quyền được tách theo công việc: analyst chạy phân tích/nạp tri thức, approver duyệt phân tích và
định mức, pricing manager sửa định mức; admin quản trị mẫu và xem nhật ký kiểm toán. Chế độ
`PRESALES_AUTH_MODE=password` chỉ dành cho tương thích tạm thời, dùng chung một mật khẩu và không
nên dùng cho triển khai nhiều người.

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
- Khi nạp phiên bản mới, chunks mới được lưu ở trạng thái staging; phiên bản đang dùng chỉ được thay sau khi toàn bộ embedding hoàn tất. Có thể kích hoạt lại phiên bản trước từ lịch sử.
- Tệp nguồn được lưu theo SHA-256 để việc tải lại tài liệu cùng tên không ghi đè bản cũ.
- Khi nạp tài liệu, chọn phân hệ/loại tài liệu từ danh mục. Nếu chưa có phân hệ, chọn **Thêm phân hệ mới**, nhập tên và xác nhận để lưu vào danh mục dùng lại.

### Mẫu báo cáo

Tab **Quản lý mẫu báo cáo** cho phép tải lên và quản lý phiên bản mẫu Excel/Word, chọn mẫu mặc định riêng cho từng loại và giữ lại các phiên bản cũ. Tệp được lưu trong `storage/report_templates`; metadata và mẫu mặc định được lưu trong bảng `report_templates`. Hồ sơ đã xuất lưu ID phiên bản đã dùng, nên đổi mẫu mặc định không làm thay đổi kết quả khi mở lại hoặc xuất lại hồ sơ đó.

- **Excel:** dùng cấu trúc ba sheet chuẩn `Tổng Quan & KPI`, `Ma Trận Tuân Thủ` và `Dự Toán Chi Phí`. Có thể chỉnh định dạng, kích thước cột/dòng và logo trên một bản báo cáo hiện có rồi tải lên làm mẫu; ứng dụng thay dữ liệu ô bằng kết quả mới.
- **Word:** tải lên `.docx` dùng cú pháp Jinja của `docxtpl`. Context có các trường `bid_name`, `proposal`, `metrics`, `pricing_quote`, `requirements`, `gap_results` và `architecture_mermaid`.
- Mẫu Word cấu hình cũ qua `PRESALES_PROPOSAL_TEMPLATE` được đăng ký làm phiên bản ban đầu nếu tệp còn tồn tại khi khởi tạo danh mục mẫu.

### Phê duyệt định mức giá

Tab **Quản lý định mức** cho phép xem, sửa đơn giá/quy tắc sizing, theo dõi lịch sử và phê duyệt.
Mỗi lần sửa tạo phiên bản nháp mới; bản nháp chưa được dùng như báo giá chính thức. Người có quyền
phê duyệt xác nhận phiên bản sau khi kiểm tra. Nhật ký thay đổi và phê duyệt được lưu cùng giao dịch
trong `audit_events`. Chạy lại seed không ghi đè các giá trị đã có:

```powershell
python app/tools/seed_pricing_norms.py
```

Thông số users, CCU, lưu trữ và phạm vi hạ tầng không còn được coi là dữ kiện khi HSMT không nêu.
Giao diện hiển thị giá trị giả định để tham khảo; người phê duyệt cần rà soát và xác nhận trước khi
báo giá được đánh dấu có thể phát hành. Định mức chưa duyệt hoặc sizing chưa xác nhận luôn giữ báo
giá ở trạng thái `PROVISIONAL`.

### Tác vụ nền và khôi phục

Trạng thái, tiến trình, lỗi và yêu cầu dừng được lưu trong `background_jobs`; heartbeat quá hạn
được đánh dấu `INTERRUPTED` sau `PRESALES_JOB_STALE_SECONDS` (mặc định 120 giây). Quản trị viên có
thể tiếp tục tác vụ nạp tri thức từ chunks đã staging. Phân tích HSMT bị gián đoạn cần được chạy
lại; lịch sử và LangGraph checkpoint vẫn được giữ.

Tác vụ hiện vẫn được thực thi trong thread của tiến trình Streamlit; bảng PostgreSQL giúp lưu trạng
thái và khôi phục thủ công, nhưng chưa thay thế worker service riêng. Các thay đổi schema hiện theo
cơ chế DDL tương thích ngược tại runtime và `app/core/database.py`; trước triển khai cần sao lưu
PostgreSQL và thư mục `storage`.

### Hiệu năng truy xuất

Các truy vấn RAG theo lô gửi embedding cho nhiều yêu cầu trong một lượt và cache tối đa 512 vector
truy vấn trong bộ nhớ của từng tiến trình. Cache chỉ giữ vector truy vấn, không giữ nội dung hồ sơ;
cache hết khi tiến trình khởi động lại.

## Kiểm tra

```powershell
.venv\Scripts\python.exe -m pytest -q tests/test_project_optimization.py
```

## Bảo mật

- Không commit `.env`.
- Thu hồi và thay key mặc định trước khi triển khai.
- Chỉ expose Streamlit/Langfuse trong mạng tin cậy hoặc đặt sau reverse proxy có xác thực/TLS.
