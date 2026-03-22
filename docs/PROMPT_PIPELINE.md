# PROMPT PIPELINE – Tài liệu kỹ thuật RAGAS Evaluation Tool

> Cập nhật: 09/03/2026

---

## 1. Tổng quan kiến trúc

```
[Browser – index.html]
       │  POST /evaluate  (file XLSX + api_key + model + concurrency)
       ▼
[FastAPI – main.py]
  parse_xlsx_to_rows()       ← đọc XLSX, chuẩn hóa cột
  asyncio.create_task()      ← tạo background job ngay lập tức
  trả về { job_id, total }   ← FE bắt đầu poll SSE
       │
       │  GET /progress/{job_id}  (SSE – stream JSON mỗi 0.8 giây)
       ▼
[_run_evaluation() – chạy nền]
  RagasEvaluator.evaluate_dataset()
       │
       ├─ evaluate_row()  ×N  (asyncio.gather – 4 metric song song)
       │     ├─ _eval_faithfulness()
       │     ├─ _eval_answer_relevancy()
       │     ├─ _eval_fluency()
       │     └─ _eval_conciseness()
       │
  rows_to_xlsx_bytes()       ← đóng gói kết quả thành XLSX
       │
       │  GET /download/{job_id}
       ▼
[Browser] nhận file XLSX kết quả
```

---

## 2. Cột đầu vào (Input XLSX)

| Cột | Bắt buộc | Mô tả |
|-----|----------|-------|
| `question` | ✓ | Câu hỏi của người dùng |
| `answer` | ✓ | Câu trả lời của chatbot cần đánh giá |
| `context_1` … `context_5` | Không | Các đoạn ngữ cảnh được RAG retrieval lấy về (tối đa 5) |

Các cột context rỗng hoặc NaN sẽ bị bỏ qua. Trong code, `context_1..5` được gộp thành `contexts: list[str]` trước khi đưa vào evaluator.

---

## 3. Cột đầu ra (Output XLSX)

| Cột | Kiểu | Mô tả |
|-----|------|-------|
| `Faithfulness_Score` | float [0–1] | Tỉ lệ mệnh đề trong câu trả lời có thể suy ra từ context |
| `Faithfulness_Reason` | str | Giải thích từng mệnh đề: ✓/✗ + lý do |
| `Answer_Relevancy_Score` | float [0–1] | Độ liên quan của câu trả lời so với câu hỏi gốc |
| `Fluency_Score` | int {0, 1} | 1 = lưu loát, 0 = không lưu loát |
| `Fluency_Score_Reason` | str | Lý do LLM đưa ra cho điểm Fluency |
| `Conciseness_Score` | int {0, 1} | 1 = súc tích, 0 = dài dòng |
| `Conciseness_Score_Reason` | str | Lý do LLM đưa ra cho điểm Conciseness |

---

## 4. Chi tiết từng chỉ số (Metric)

### 4.1 Faithfulness (Độ trung thực)

**Mục tiêu:** Đo xem nội dung câu trả lời có trung thực với ngữ cảnh hay không.

**Pipeline (2 bước gọi LLM):**

```
Bước 1 – Statement Generation
  Input : question + answer
  Prompt: ViStatementGeneratorPrompt  (xem §5.1)
  Output: danh sách mệnh đề (statements[])

Bước 2 – NLI Verdict
  Input : statements[] + context (các đoạn ngữ cảnh ghép lại)
  Prompt: ViNLIStatementPrompt  (xem §5.2)
  Output: danh sách { statement, verdict(0/1), reason }

Tính score:
  Faithfulness_Score = (số mệnh đề verdict=1) / (tổng số mệnh đề)
  Faithfulness_Reason = "✓/✗ <mệnh đề>: <reason>" ghép bằng " | "
```

**Implementation:** `_eval_faithfulness()` trong `ragas_eval.py`
- Gọi `self._faithfulness._create_statements()` và `_create_verdicts()` trực tiếp (internal API).
- Dùng `_async_with_retry()` để retry khi gặp RateLimitError.

---

### 4.2 Answer Relevancy (Độ liên quan câu trả lời)

**Mục tiêu:** Đo xem câu trả lời có đúng trọng tâm câu hỏi không, thông qua cosine similarity.

**Pipeline:**

```
Bước 1 – Sinh câu hỏi ngược
  Input : answer
  Prompt: ViAnswerRelevancePrompt  (xem §5.3)
  Output: { question: str, noncommittal: 0/1 }
  (Lặp lại `strictness` lần = 3 lần mặc định của RAGAS)

Bước 2 – Tính cosine similarity
  Embed câu hỏi gốc (question_vec)
  Embed các câu hỏi sinh ra (gen_vecs)
  score = mean(cosine_sim(gen_vecs, question_vec))
  Nếu tất cả câu hỏi đều noncommittal → score = 0
```

**Implementation:** `_eval_answer_relevancy()` trong `ragas_eval.py`
- Embedding model: `BAAI/bge-m3` (local HuggingFace), gọi `aembed_text()` / `aembed_texts()`.
- Tính cosine similarity thủ công bằng `numpy` để tránh gọi `ascore()` 2 lần.

---

### 4.3 Fluency (Sự lưu loát)

**Mục tiêu:** Đánh giá xem câu trả lời có đúng ngữ pháp, tự nhiên, dễ đọc không.

**Prompt (FLUENCY_PROMPT):**
```
Hãy đánh giá xem câu trả lời dưới đây có lưu loát, đúng ngữ pháp và tự nhiên không.
Câu trả lời: {response}
Chỉ trả lời bằng đúng một trong hai từ: 'bad' hoặc 'good'.
```

**Kết quả:**
- LLM trả `"good"` → `Fluency_Score = 1`
- LLM trả `"bad"` → `Fluency_Score = 0`
- `Fluency_Score_Reason`: lý do kèm theo từ `MetricResult.reason`

**Implementation:** `_eval_fluency()` – dùng `DiscreteMetric(name="fluency", allowed_values=["bad","good"])`
- `DiscreteMetric.score()` là hàm **đồng bộ** → chạy qua `_sync_with_retry()` / `asyncio.to_thread()` để không block event loop.

---

### 4.4 Conciseness (Sự súc tích)

**Mục tiêu:** Đánh giá xem câu trả lời có ngắn gọn, đi thẳng vào vấn đề không.

**Prompt (CONCISENESS_PROMPT):**
```
Hãy đánh giá xem câu trả lời dưới đây có súc tích, đi thẳng vào vấn đề
và không dài dòng không cần thiết không.
Câu trả lời: {response}
Chỉ trả lời bằng đúng một trong hai từ: 'verbose' hoặc 'concise'.
```

**Kết quả:**
- LLM trả `"concise"` → `Conciseness_Score = 1`
- LLM trả `"verbose"` → `Conciseness_Score = 0`
- `Conciseness_Score_Reason`: lý do kèm theo từ `MetricResult.reason`

**Implementation:** `_eval_conciseness()` – dùng `DiscreteMetric(name="conciseness", allowed_values=["verbose","concise"])`
- Tương tự Fluency: sync → `_sync_with_retry()`.

---

## 5. Chi tiết Prompt (tiếng Việt)

### 5.1 ViStatementGeneratorPrompt

**Class:** `ViStatementGeneratorPrompt(StatementGeneratorPrompt)` trong `ragas_eval.py`

**Instruction:**
```
Dựa vào câu hỏi và câu trả lời, hãy phân tích độ phức tạp của từng câu trong câu trả lời.
Tách mỗi câu thành một hoặc nhiều mệnh đề độc lập, dễ hiểu.
Không sử dụng đại từ trong bất kỳ mệnh đề nào. Trả lời bằng tiếng Việt.
```

**Input/Output types:** `StatementGeneratorInput(question, answer)` → `StatementGeneratorOutput(statements: list[str])`

**Ví dụ few-shot:**
- Question: "Albert Einstein là ai và ông nổi tiếng về điều gì?"
- Answer: "Ông là nhà vật lý lý thuyết người Đức, được công nhận rộng rãi là một trong những nhà vật lý vĩ đại..."
- Output statements:
  - "Albert Einstein là nhà vật lý lý thuyết người Đức."
  - "Albert Einstein được công nhận là một trong những nhà vật lý vĩ đại nhất mọi thời đại."
  - "Albert Einstein nổi tiếng nhất với thuyết tương đối."
  - "Albert Einstein có đóng góp quan trọng cho sự phát triển của cơ học lượng tử."

---

### 5.2 ViNLIStatementPrompt

**Class:** `ViNLIStatementPrompt(NLIStatementPrompt)` trong `ragas_eval.py`

**Instruction:**
```
Nhiệm vụ của bạn là đánh giá mức độ trung thực của một loạt các mệnh đề
dựa trên ngữ cảnh được cung cấp.
Với mỗi mệnh đề, hãy trả về verdict là 1 nếu mệnh đề có thể suy ra trực tiếp
từ ngữ cảnh, hoặc 0 nếu không thể.
Phần reason phải viết bằng tiếng Việt.
```

**Input/Output types:** `NLIStatementInput(context, statements[])` → `NLIStatementOutput(statements: list[StatementFaithfulnessAnswer])`

Mỗi `StatementFaithfulnessAnswer` gồm: `{ statement, reason, verdict(0/1) }`

**Ví dụ few-shot (trích):**
- Context: "Nguyễn Văn An là sinh viên Đại học Bách Khoa Hà Nội, đang theo học ngành Kỹ thuật Phần mềm..."
- Statement: "Nguyễn Văn An đang học ngành Sinh học."
  → verdict=0, reason="Ngữ cảnh ghi rõ anh ấy học ngành Kỹ thuật Phần mềm, không phải Sinh học."

---

### 5.3 ViAnswerRelevancePrompt

**Class:** `ViAnswerRelevancePrompt(AnswerRelevancePrompt)` trong `ragas_eval.py`

**Instruction:**
```
Hãy tạo một câu hỏi bằng tiếng Việt phù hợp với câu trả lời được cung cấp,
và xác định xem câu trả lời có đang tránh trả lời (noncommittal) hay không.
Trả noncommittal=1 nếu câu trả lời là mơ hồ, nước đôi hoặc thiếu thông tin;
trả noncommittal=0 nếu câu trả lời có nội dung rõ ràng.
Ví dụ câu trả lời noncommittal: 'Tôi không biết', 'Chưa chắc chắn', 'Có thể'.
```

**Input/Output types:** `AnswerRelevanceInput(response)` → `AnswerRelevanceOutput(question, noncommittal)`

**Ví dụ few-shot:**
| Response | Question sinh ra | noncommittal |
|----------|-----------------|--------------|
| "Albert Einstein sinh ra tại Đức." | "Albert Einstein sinh ra ở đâu?" | 0 |
| "Phí mở tài khoản thanh toán VND là miễn phí..." | "Phí mở tài khoản thanh toán VND là bao nhiêu?" | 0 |
| "Tôi không chắc về điều đó vì không có đủ thông tin." | "Yêu cầu thông tin cụ thể là gì?" | 1 |

---

## 6. Chức năng các hàm chính

### 6.1 `main.py`

| Hàm / Route | Chức năng |
|-------------|-----------|
| `parse_xlsx_to_rows(content: bytes)` | Đọc XLSX, kiểm tra cột bắt buộc (`question`, `answer`), chuẩn hóa tên cột về lowercase, gộp `context_1..5` thành `contexts: list[str]` |
| `rows_to_xlsx_bytes(rows: list[dict])` | Sắp xếp cột (input columns + result columns), làm sạch NaN/None thành `""`, xuất DataFrame thành XLSX bytes qua `pandas` + `openpyxl` |
| `_run_evaluation(job_id, rows, api_key, model, concurrency, filename)` | Task nền: khởi tạo `RagasEvaluator`, gọi `evaluate_dataset()`, lưu kết quả vào `_job_store`, đóng OpenAI client khi xong |
| `GET /` | Phục vụ `templates/index.html` |
| `POST /evaluate` | Validate file + API key, parse XLSX, tạo job trong `_job_store`, spawn background task, trả `{ job_id, total }` |
| `GET /progress/{job_id}` | SSE endpoint: stream JSON `{ progress, total, done, error }` mỗi 0.8 giây đến khi job done/error |
| `GET /download/{job_id}` | Trả về XLSX kết quả, sanitize tên file (ASCII-safe) |

### 6.2 `ragas_eval.py`

| Hàm / Class | Chức năng |
|-------------|-----------|
| `_async_with_retry(coro_fn, *args, **kwargs)` | Gọi async coroutine với exponential backoff retry (tối đa 4 lần) khi gặp `RateLimitError` / HTTP 429 |
| `_sync_with_retry(fn, *args, **kwargs)` | Chạy hàm sync trong `asyncio.to_thread()` với retry tương tự; dùng cho `DiscreteMetric.score()` |
| `RagasEvaluator.__init__()` | Nhận llm, embeddings, fluency, conciseness; khởi tạo `Faithfulness` + `AnswerRelevancy` và gán Vietnamese prompts |
| `RagasEvaluator.create(api_key, model)` | Factory method: tạo `AsyncOpenAI` → `llm_factory()` → `embedding_factory("huggingface", "BAAI/bge-m3")` → 2 `DiscreteMetric` → trả `RagasEvaluator` |
| `RagasEvaluator.aclose()` | Đóng `AsyncOpenAI` HTTP client để giải phóng connection pool |
| `_eval_faithfulness(question, answer, contexts)` | 2 bước: sinh statements → NLI verdicts → tính score và xây dựng reason |
| `_eval_answer_relevancy(question, answer)` | Sinh câu hỏi ngược (×3), embed + cosine similarity → score |
| `_eval_fluency(answer)` | Gọi `DiscreteMetric` với `FLUENCY_PROMPT` → `Fluency_Score` + `Fluency_Score_Reason` |
| `_eval_conciseness(answer)` | Gọi `DiscreteMetric` với `CONCISENESS_PROMPT` → `Conciseness_Score` + `Conciseness_Score_Reason` |
| `evaluate_row(row)` | `asyncio.gather()` 4 metrics song song → merge kết quả vào row dict |
| `evaluate_dataset(rows, progress_callback, max_concurrent)` | `asyncio.Semaphore(max_concurrent)` điều khiển concurrency, `asyncio.gather()` tất cả rows, gọi `progress_callback` sau mỗi row |

---

## 7. LLM và Embedding

| Thành phần | Giá trị mặc định | Mô tả |
|------------|-----------------|-------|
| LLM provider | OpenAI | Giao tiếp qua `AsyncOpenAI` (async HTTP client) |
| LLM model | `gpt-4o-mini` | Có thể thay đổi qua form field `model` |
| LLM wrapper | `llm_factory(model, client=openai_client)` | RAGAS 0.4.x `InstructorLLM` – tương thích structured output |
| Embedding model | `BAAI/bge-m3` | Local HuggingFace, ~570 MB, load lần đầu |
| Embedding wrapper | `embedding_factory("huggingface", model="BAAI/bge-m3")` | Hỗ trợ `aembed_text()` / `aembed_texts()` async |

---

## 8. Xử lý lỗi & Retry

```
RateLimitError / HTTP 429
  → exponential backoff: 2s → 4s → 8s → 16s (tối đa 4 lần)
  → _async_with_retry  : dùng cho Faithfulness, AnswerRelevancy
  → _sync_with_retry   : dùng cho Fluency, Conciseness

Exception bất kỳ trong _eval_*()
  → trả về { <Metric>_Score: None, <Metric>_Reason: "ERROR: <message>" }
  → row vẫn được ghi vào output (không bị mất)

contexts = [] (không có ngữ cảnh)
  → Faithfulness_Score = None, Faithfulness_Reason = "No contexts provided"

Answer hoàn toàn noncommittal
  → Answer_Relevancy_Score = 0.0
```

---

## 9. Concurrency Model

```
max_concurrent (mặc định 5, điều chỉnh qua form)
  ↓
asyncio.Semaphore(max_concurrent)
  ↓
evaluate_row() chạy đồng thời tối đa 5 rows
  ↓
Trong mỗi row: 4 metrics chạy song song qua asyncio.gather()
  → tổng số LLM call đồng thời tối đa: 5 rows × ~4 calls = ~20 calls
```

Cơ chế progress callback dùng `asyncio.Lock()` để tránh race condition khi cập nhật bộ đếm `completed`.

---

## 10. Sơ đồ luồng dữ liệu đầy đủ

```
[XLSX file]
    │ parse_xlsx_to_rows()
    ▼
[rows: list[dict]]
  keys: question, answer, contexts (list[str]), + các cột khác

    │ evaluate_dataset()  ──────────────────────────────────────────────
    │                     │ (×N rows, semaphore max_concurrent)         │
    │                     ▼                                             │
    │               evaluate_row()                                      │
    │               asyncio.gather(                                     │
    │                 _eval_faithfulness  ─→ {Faithfulness_Score,       │
    │                                         Faithfulness_Reason}      │
    │                 _eval_answer_relevancy ─→ {Answer_Relevancy_Score}│
    │                 _eval_fluency       ─→ {Fluency_Score,            │
    │                                         Fluency_Score_Reason}     │
    │                 _eval_conciseness   ─→ {Conciseness_Score,        │
    │                                         Conciseness_Score_Reason} │
    │               )                                                   │
    │               merged = {**row, **results}                        │
    │ ─────────────────────────────────────────────────────────────────
    ▼
[results: list[dict]]
    │ rows_to_xlsx_bytes()
    ▼
[XLSX bytes]  →  download/{job_id}  →  [Browser]
```
