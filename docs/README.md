# AI Chatbot QA Studio

Hệ thống hợp nhất 2 chức năng trong cùng một web app:
- Bước 1: Cào câu trả lời + context từ AI chat system (AI_TOOL tích hợp).
- Bước 2: Đánh giá chất lượng chatbot bằng RAGAS.

## Cấu trúc thư mục sau tích hợp

```text
RAGAS_tool/
├─ main.py                     # FastAPI app hợp nhất crawl + evaluate
├─ ragas_eval.py               # Engine đánh giá RAGAS
├─ modules/
│  └─ crawler/
│     ├─ service.py            # Job service cho crawler
│     └─ spa_agent_chat_tool.py# Logic Playwright cào answer/context
├─ templates/
│  └─ index.html               # UI 2 bước Crawl -> Evaluate
├─ requirements.txt
├─ Dockerfile
└─ docker-compose.yml
```

---

## 1. Mục tiêu chương trình

Tự động **đánh giá chất lượng câu trả lời của Chatbot** dựa trên khung đánh giá **RAGAS (Retrieval-Augmented Generation Assessment)** kết hợp với **NLP/LLM**.

Thay vì đánh giá thủ công từng câu trả lời (mất thời gian, dễ sai lệch), chương trình này cho phép:
- Tải lên **hàng chục hoặc hàng trăm** cặp (câu hỏi, câu trả lời, ngữ cảnh).
- Xuất kết quả chi tiết kèm **lý do/giải thích** từ LLM.

---

## 2. Ứng dụng & Lợi ích cho QA/Tester

Chương trình cung cấp một công cụ mạnh mẽ giúp chuẩn hóa quá trình kiểm thử tự động:
- **Phát hiện vấn đề nhanh chóng**: Nhanh chóng tìm ra các câu trả lời thiếu trung thực (hallucination), lạc đề, không tự nhiên hoặc lặp ý. Nhờ đó, tester có thể focus vào các câu bị chấm điểm thấp thay vì đọc thủ công toàn bộ.
- **Chi tiết hóa vấn đề (Minh bạch)**: Mỗi kết quả đều kèm điểm số rõ ràng (0-1) và lý do cụ thể từ LLM, thay vì cảm tính.
- **Đối chiếu ngữ cảnh dễ dàng**: Mỗi mệnh đề bị đánh giá sai đều được truy xuất rõ **nguồn context nào** (context_1, context_2...) dẫn đến sai lệch, giúp dễ dàng kiểm tra chéo.
- **Đo lường tiến độ (Baseline)**: Chạy test qua nhiều phiên bản (VD: v1.0 → v2.0), so sánh chỉ số để biết chất lượng chatbot đang được cải thiện hay kém đi.

---

## 3. Luồng hoạt động (Test Flow)

Hệ thống hoạt động theo mô hình xử lý bất đồng bộ, cho phép theo dõi tiến độ theo thời gian thực:

### 3.1. Chuẩn bị dữ liệu
- **Tester** tạo file Excel (`.xlsx`) gồm: Danh sách câu hỏi, các câu trả lời tương ứng từ Chatbot, và ngữ cảnh (context) gốc mà Chatbot dùng để trả lời.

### 3.2. Upload và Xử lý
- Mở trình duyệt truy cập `http://localhost:8000/`.
- Điền form: Upload file `.xlsx`, nhập OpenAI API Key, chọn model (gpt-4o-mini, gpt-4-turbo...), thiết lập concurrency (mặc định 5).
- Click **"Đánh giá"**: FastAPI nhận request, validate, tạo `job_id` (UUID), kích hoạt background task và trả về `job_id` gốc ngay lập tức.

### 3.3. Real-time Monitoring
- Trình duyệt liên tục gọi `/progress/{job_id}`.
- Server stream JSON mỗi 0.8 giây cập nhật tiến độ.
- Giao diện hiển thị thanh progress bar động (VD: *"Đang xử lý: 45/100 (45%)"*).

### 3.4. Quá trình Evaluation (Chạy nền)
- `RagasEvaluator` đọc dữ liệu từ Excel.
- Xử lý đồng thời nhiều dòng dựa trên giới hạn concurrency.
- Với mỗi dòng, gọi LLM thực hiện đánh giá:
  - `_eval_faithfulness()`: LLM call 2 bước.
  - `_eval_answer_relevancy()`: LLM call + embedding.
  - `_eval_fluency()`: LLM call.
- Cập nhật progress counter liên tục cho đến khi hoàn thành.

### 3.5. Download kết quả
- Khi `progress.done == true`, người dùng click **"Tải xuống kết quả"**.
- API `GET /download/{job_id}` trả về file `ragas_result_<tên_file_gốc>.xlsx`.

---

## 4. Định dạng Dữ liệu Đầu vào (Input)

Hệ thống nhận **File Excel (.xlsx)** với giới hạn khoảng 100–200 dòng mỗi lần chạy (tùy thuộc vào OpenAI rate limit). Mỗi cell được phép chứa văn bản dài (kể cả newline).

**Cấu trúc bảng Input:**

| Cột | Bắt buộc | Mô tả |
|-----|----------|-------|
| `question` | ✓ | Câu hỏi của người dùng |
| `answer` | ✓ | Câu trả lời của Chatbot cần đánh giá |
| `context_1` | không | Đoạn ngữ cảnh #1 (RAG retrieval) |
| `context_2` | không | Đoạn ngữ cảnh #2 |
| `context_3` | không | Đoạn ngữ cảnh #3 |
| `context_4` | không | Đoạn ngữ cảnh #4 |
| `context_5` | không | Đoạn ngữ cảnh #5 |

---

## 5. Định dạng Dữ liệu Đầu ra (Output)

Sau khi xử lý, chương trình trả về **file Excel (.xlsx)** giữ nguyên các cột đầu vào và bổ sung thêm các cột kết quả RAGAS sau:

| Cột | Kiểu | Mô tả |
|-----|------|-------|
| `Faithfulness_Score` | float [0–1] | **Độ trung thực**: tỉ lệ nội dung câu trả lời có thể suy ra từ context |
| `Faithfulness_Reason` | text | Chi tiết từng mệnh đề (✓/✗) + lý do + nguồn context |
| `Answer_Relevancy_Score` | float [0–1] | **Độ liên quan**: câu trả lời có trả lời đúng ý câu hỏi gốc không |
| `Fluency_Score` | int {0, 1} | **Sự lưu loát**: 1 = tốt, 0 = tồi (lỗi ngữ pháp/cứng nhắc/**lặp nội dung**) |
| `Fluency_Score_Reason` | text | Lý do LLM đánh giá (VD: "Có lặp cụm từ X/Y 3 lần") |

---

## 6. Chi tiết các chỉ số đánh giá RAGAS

### 6.1. Faithfulness Score (Độ trung thực) – 0 đến 1
**Mục tiêu:** Đo lường xem nội dung câu trả lời có **đúng ý** với ngữ cảnh được cung cấp hay không. Chatbot tuyệt đối không được tự bịa ra thông tin (hallucination).
- *Ví dụ:* Nếu context chỉ nói "Phí A là 1%", câu trả lời không được nói "Phí A trong khoảng 1%".

**Cách tính:**
1. LLM phân tách câu trả lời thành các **mệnh đề độc lập**.
2. Với mỗi mệnh đề, kiểm tra: *"Mệnh đề này có thể suy ra từ context không?"* → Trả về 1 (Đúng) hoặc 0 (Sai).
3. `Score = (Số mệnh đề đúng) / (Tổng số mệnh đề)`.

**Ý nghĩa điểm số:**
- **1.0**: Hoàn toàn trung thực với context.
- **0.5**: Một nửa thông tin là tự bịa (hallucination).
- **0.0**: Hoàn toàn không có cơ sở từ context.

*Ví dụ Output:*
> `Faithfulness_Reason:`
> `✓ Phí quản lý là 50.000 VND/tháng: Có đề cập rõ trong bảng phí. (context_1)`
> `✗ Miễn phí 2 năm đầu: Context chỉ nói miễn phí cho khách VIP, không phải tất cả.`

### 6.2. Answer Relevancy Score (Độ liên quan) – 0 đến 1
**Mục tiêu:** Đo lường xem câu trả lời có thực sự **trả lời đúng trọng tâm câu hỏi gốc** hay không.
- *Ví dụ:* Hỏi "Phí mở tài khoản?" → Trả lời "Phí quản lý là 50k" (Nội dung đúng nhưng lạc đề).

**Cách tính:**
1. LLM **sinh câu hỏi ngược** dựa trên nội dung câu trả lời.
2. Tính **cosine similarity** (độ tương đồng) giữa câu hỏi gốc và câu hỏi sinh ra.
3. Nếu khớp chủ đề → Score cao; Nếu lạc đề → Score thấp.

**Ý nghĩa điểm số:**
- **1.0**: Hoàn toàn đúng trọng tâm.
- **0.5**: Câu trả lời chứa thông tin thừa hoặc lạc đề một phần.
- **0.0**: Hoàn toàn sai chủ đề (Off-topic).

### 6.3. Fluency Score (Sự lưu loát) – 0 hoặc 1
**Mục tiêu:** Đánh giá xem câu trả lời có **rõ ràng, mạch lạc, tự nhiên** và **không bị lặp nội dung** hay không. Dù trung thực và liên quan, một câu trả lời lủng củng sẽ mang lại trải nghiệm người dùng rất tệ.

**Tiêu chí chấm:**
- **1 (Good)**: Rõ ràng, tự nhiên, súc tích, không lặp ý.
- **0 (Bad)**: Vi phạm ngữ pháp, diễn đạt cứng nhắc, khó hiểu, hoặc lặp lại thông tin không cần thiết nhiều lần (VD: *"Phí là 50k. Đó là 50.000 VND. Hay nói cách khác là 50 ngàn đồng"*).

*Ví dụ Output:*
> `Fluency_Score: 0`
> `Fluency_Score_Reason: "Câu trả lời lặp lại cùng thông tin (50k VND/tháng) 3 lần, vi phạm nguyên tắc súc tích."`

---

## 7. Luồng Test (Test Flow)

### 7.1 Chuẩn bị dữ liệu

```
[Tester] Tạo file Excel (.xlsx)
  ├─ Danh sách câu hỏi từ QA team
  ├─ Các câu trả lời tương ứng từ Chatbot
  └─ Ngữ cảnh (context) gốc mà Chatbot dùng để trả lời
```

### 7.2 Upload và xử lý

```
[Browser] Mở http://localhost:8000/
  ↓
[Form] Nhập:
  • Chọn file .xlsx
  • Paste OpenAI API Key
  • Chọn model (gpt-4o-mini, gpt-4-turbo, ...)
  • Chọn concurrency (1-10, mặc định 5)
  ↓
[Click] "Đánh giá"
  ↓
[Server] FastAPI nhận request
  • Validate file + API key
  • Tạo job_id (UUID)
  • Spawn background task
  • Trả về job_id gốc ngay (không chờ)
```

### 7.3 Evaluation chạy nền

```
[Background Task] RagasEvaluator
  ├─ Đọc 100 rows từ Excel
  ├─ Chạy đồng thời tối đa 5 rows (semaphore)
  ├─ Mỗi row:
  │   ├─ _eval_faithfulness() – LLM call 2 bước
  │   ├─ _eval_answer_relevancy() – LLM call + embedding
  │   └─ _eval_fluency() – LLM call
  │
  ├─ Khi row hoàn thành → cập nhật progress counter
  └─ Khi tất cả row done → lưu XLSX và báo end
```

### 7.4 Download kết quả

```
[Browser] Khi progress.done == true
  ↓
[Click] "Tải xuống kết quả"
  ↓
[Server] GET /download/{job_id}
  • Lấy XLSX từ job store
  • Trả về file "ragas_result_<tên_file_gốc>.xlsx"
  ↓
[Browser] Tải file về máy
```
