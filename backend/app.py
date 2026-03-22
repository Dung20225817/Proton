"""
backend/app.py
--------------
FastAPI application – điểm vào của hệ thống hợp nhất Crawl + Evaluate.

Routes:
  GET  /                              → Phục vụ trang HTML frontend
  POST /evaluate                      → Nhận XLSX, tạo background job, trả về job_id
  GET  /progress/{job_id}             → SSE stream tiến trình xử lý (real-time)
  GET  /download/{job_id}             → Tải XLSX kết quả sau khi job hoàn thành
    GET  /template/input                → Tải file XLSX template mẫu để nhập dữ liệu
    POST /crawl/jobs                    → Tạo job cào answer/context từ AI chat system
    GET  /crawl/jobs/{job_id}           → Xem trạng thái job cào dữ liệu
    GET  /crawl/jobs/{job_id}/download  → Tải XLSX output từ job cào dữ liệu
    GET  /template/questions            → Tải file XLSX template chỉ gồm cột question
  GET  /history                       → Danh sách 5 lần đánh giá gần nhất
  GET  /history/{history_id}/download → Tải XLSX từ lịch sử
"""

import asyncio
import io
import json
import logging
import math
import os
import sys
import uuid
from datetime import datetime, timezone
from typing import AsyncGenerator

# Fix RuntimeError: Event loop is closed trên Windows (ProactorEventLoop bug)
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

import pandas as pd
from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse
from fastapi.templating import Jinja2Templates

from backend.crawler import service as crawl_service
from backend.evaluation.ragas_eval import RagasEvaluator

# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------
load_dotenv()

# API key có thể cấu hình sẵn trong .env – FE không cần nhập nếu đã có
_ENV_API_KEY: str = os.getenv("OPENAI_API_KEY", "").strip()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s – %(message)s",
)
logger = logging.getLogger(__name__)

app = FastAPI(title="AI Chatbot QA Studio", version="2.0.0")
templates = Jinja2Templates(directory="frontend/templates")

# Job store: { job_id: {"progress": int, "total": int, "done": bool, "error": str | None, "result_xlsx": bytes | None, "filename": str} }
_job_store: dict[str, dict] = {}

# History store: list of last 5 completed evaluations (newest first)
_history: list[dict] = []
MAX_HISTORY = 5

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
CONTEXT_COLS = ["context_1", "context_2", "context_3", "context_4", "context_5"]
RESULT_COLS  = [
    "correct_file",
    "Faithfulness_Score",
    "Faithfulness_Reason",
    "Answer_Relevancy_Score",
    "Fluency_Score",
    "Fluency_Score_Reason",
]


def parse_xlsx_to_rows(content: bytes) -> list[dict]:
    """
    Đọc XLSX bytes, gộp context_1..5 thành list `contexts`.
    Trả về list of dict (mỗi dict là một row).
    """
    try:
        df = pd.read_excel(io.BytesIO(content), engine="openpyxl")
    except Exception as e:
        raise ValueError(f"Không đọc được file XLSX: {e}")

    # Kiểm tra cột bắt buộc
    required = {"question", "answer", "answers"}
    missing  = required - set(df.columns.astype(str).str.strip().str.lower())
    if missing:
        raise ValueError(f"Thiếu cột bắt buộc: {missing}")

    # Chuẩn hóa tên cột
    df.columns = [c.strip().lower() for c in df.columns]

    rows = []
    for idx, series in df.iterrows():
        row_dict = series.to_dict()

        answers_value = row_dict.get("answers", None)
        answers_clean = str(answers_value).strip() if answers_value is not None and str(answers_value).strip().lower() not in ("", "nan") else ""
        if not answers_clean:
            raise ValueError(f"Cột 'answers' bị trống tại dòng {idx + 2}")
        row_dict["answers"] = answers_clean

        # Đọc context_1..5: giữ lại trong row_dict để xuất ra đầu ra,
        # đồng thời gộp vào list contexts (kèm tên nguồn) cho evaluator.
        contexts = []
        for col in CONTEXT_COLS:
            val = row_dict.get(col, None)
            clean = str(val).strip() if val is not None and str(val).strip().lower() not in ("", "nan") else ""
            row_dict[col] = clean          # chuẩn hóa thành string (hoặc "")
            if clean:
                contexts.append({"name": col, "text": clean})

        row_dict["contexts"] = contexts
        rows.append(row_dict)

    return rows


def rows_to_xlsx_bytes(rows: list[dict]) -> bytes:
    """Chuyển list of dict thành XLSX bytes (dùng openpyxl qua pandas)."""
    if not rows:
        return b""

    # Sắp xếp cột: input (question/answer/context_1..5/...) → kết quả RAGAS
    all_keys     = list(rows[0].keys())
    result_keys  = [k for k in RESULT_COLS   if k in all_keys]
    context_keys = [k for k in CONTEXT_COLS  if k in all_keys]
    other_keys   = [k for k in all_keys
                    if k not in RESULT_COLS
                    and k not in CONTEXT_COLS
                    and k != "contexts"]

    fieldnames = other_keys + context_keys + result_keys

    # Làm sạch NaN – XLSX cell có thể giữ nguyên newline nên không cần strip
    def _clean(v):
        if v is None:
            return ""
        if isinstance(v, float) and math.isnan(v):
            return ""
        return v

    cleaned_rows = [
        {k: _clean(row.get(k)) for k in fieldnames}
        for row in rows
    ]
    df  = pd.DataFrame(cleaned_rows, columns=fieldnames)

    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name="RAGAS Results")
    buf.seek(0)
    return buf.read()


def build_input_template_xlsx() -> bytes:
    """Tạo file XLSX template đầu vào cho người dùng."""
    sample_rows = [
        {
            "question": "Lãi suất mở tài khoản thanh toán VND là bao nhiêu?",
            "answers": "bieu_phi_dich_vu_ca_nhan.txt",
            "answer": "Phí mở tài khoản thanh toán VND là miễn phí theo biểu phí dịch vụ cá nhân.",
            "context_1": "Biểu phí dịch vụ cá nhân: Phí mở tài khoản thanh toán VND: Miễn phí.",
            "context_2": "Áp dụng cho khách hàng cá nhân mở tài khoản tại quầy hoặc online.",
            "context_3": "",
            "context_4": "",
            "context_5": "",
        }
    ]

    df = pd.DataFrame(sample_rows, columns=["question", "answers", "answer", *CONTEXT_COLS])
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name="Input Template")
    buf.seek(0)
    return buf.read()


# ---------------------------------------------------------------------------
# Background evaluation task
# ---------------------------------------------------------------------------

async def _run_evaluation(
    job_id: str, rows: list[dict], api_key: str, model: str,
    concurrency: int, original_filename: str,
):
    async def progress_callback(current: int, total: int):
        _job_store[job_id]["progress"] = current

    evaluator = None
    try:
        evaluator = RagasEvaluator.create(api_key=api_key, model=model)
        results = await evaluator.evaluate_dataset(
            rows=rows,
            progress_callback=progress_callback,
            max_concurrent=concurrency,
        )
        xlsx_bytes = rows_to_xlsx_bytes(results)
        base_name  = original_filename.rsplit(".", 1)[0] if "." in original_filename else original_filename
        out_filename = f"ragas_result_{base_name}.xlsx"
        _job_store[job_id]["result_xlsx"] = xlsx_bytes
        _job_store[job_id]["filename"]    = out_filename
        logger.info(f"[{job_id}] Hoàn thành {len(results)} rows")

        # Lưu vào lịch sử
        score_cols = ["Faithfulness_Score", "Answer_Relevancy_Score", "Fluency_Score"]
        avgs = {}
        for col in score_cols:
            vals = [r[col] for r in results if r.get(col) is not None and not (isinstance(r[col], float) and math.isnan(r[col]))]
            avgs[col] = round(sum(float(v) for v in vals) / len(vals), 4) if vals else None
        entry = {
            "id": job_id,
            "filename": out_filename,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "row_count": len(results),
            "model": model,
            "averages": avgs,
            "xlsx_bytes": xlsx_bytes,
        }
        _history.insert(0, entry)
        if len(_history) > MAX_HISTORY:
            _history.pop()
    except Exception as e:
        logger.error(f"[{job_id}] Evaluation thất bại: {e}")
        _job_store[job_id]["error"] = str(e)
    finally:
        if evaluator is not None:
            try:
                await evaluator.aclose()
            except RuntimeError:
                pass  # event loop already closed – cleanup không cần thiết
        _job_store[job_id]["done"] = True
        # Giới hạn 100 jobs
        if len(_job_store) > 100:
            oldest = list(_job_store.keys())[0]
            del _job_store[oldest]


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.get("/")
async def index(request: Request):
    return templates.TemplateResponse("index.html", {
        "request": request,
        "env_key_configured": bool(_ENV_API_KEY),
    })


@app.get("/progress/{job_id}")
async def progress_stream(job_id: str):
    """
    Server-Sent Events endpoint để Frontend poll tiến trình real-time.
    """
    if job_id not in _job_store:
        raise HTTPException(status_code=404, detail="Job không tồn tại")

    async def event_generator() -> AsyncGenerator[str, None]:
        while True:
            job = _job_store.get(job_id, {})
            data = json.dumps({
                "progress": job.get("progress", 0),
                "total":    job.get("total", 0),
                "done":     job.get("done", False),
                "error":    job.get("error"),
            })
            yield f"data: {data}\n\n"

            if job.get("done") or job.get("error"):
                break

            await asyncio.sleep(0.8)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control":               "no-cache",
            "X-Accel-Buffering":           "no",
            "Access-Control-Allow-Origin": "*",
        },
    )


@app.post("/evaluate")
async def evaluate(
    file:        UploadFile = File(...),
    api_key:     str        = Form(""),
    model:       str        = Form("gpt-4o-mini"),
    concurrency: int        = Form(5),
):
    """
    Validate input, tạo background job, trả về job_id ngay lập tức.
    Frontend dùng SSE /progress/{job_id} để theo dõi, rồi GET /download/{job_id}.
    """
    if not file.filename or not file.filename.lower().endswith(".xlsx"):
        raise HTTPException(status_code=400, detail="Chỉ chấp nhận file .xlsx")

    # Ưu tiên key từ form; nếu rỗng thì dùng key từ .env
    api_key = api_key.strip() or _ENV_API_KEY
    if not api_key or not api_key.startswith("sk-"):
        raise HTTPException(status_code=400, detail="OpenAI API Key không hợp lệ – cấu hình trong .env hoặc nhập trực tiếp")

    content = await file.read()
    if len(content) == 0:
        raise HTTPException(status_code=400, detail="File XLSX rỗng")

    try:
        rows = parse_xlsx_to_rows(content)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))

    if len(rows) == 0:
        raise HTTPException(status_code=422, detail="File XLSX không có dữ liệu")

    job_id    = str(uuid.uuid4())
    # Tính sẵn base_name (không có extension) để filename luôn đúng ngay từ đầu
    base_name = file.filename.rsplit(".", 1)[0] if "." in file.filename else file.filename
    _job_store[job_id] = {
        "progress": 0, "total": len(rows), "done": False,
        "error": None, "result_xlsx": None, "filename": f"ragas_result_{base_name}.xlsx",
    }
    logger.info(f"Tạo job {job_id}: {len(rows)} rows | model={model} | concurrency={concurrency}")

    asyncio.create_task(
        _run_evaluation(job_id, rows, api_key, model, concurrency, file.filename)
    )
    return {"job_id": job_id, "total": len(rows)}


@app.get("/history")
async def get_history():
    """Trả về danh sách lịch sử đánh giá (không kèm xlsx_bytes)."""
    return [
        {
            "id": h["id"],
            "filename": h["filename"],
            "timestamp": h["timestamp"],
            "row_count": h["row_count"],
            "model": h["model"],
            "averages": h["averages"],
        }
        for h in _history
    ]


@app.get("/template/questions")
async def download_question_template():
    """Tải file mẫu XLSX chỉ gồm cột question cho bước cào dữ liệu."""
    template_bytes = crawl_service.build_question_template_xlsx()
    return StreamingResponse(
        io.BytesIO(template_bytes),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="crawl_question_template.xlsx"'},
    )


@app.post("/crawl/jobs")
async def create_crawl_job(
    access_url: str = Form(crawl_service.DEFAULT_ACCESS_URL),
    target_agent: str = Form(...),
    username: str = Form(crawl_service.DEFAULT_USERNAME),
    password: str = Form(crawl_service.DEFAULT_PASSWORD),
    headless: str = Form(str(crawl_service.DEFAULT_HEADLESS)),
    question_file: UploadFile = File(...),
):
    access_url = (access_url or crawl_service.DEFAULT_ACCESS_URL).strip()
    target_agent = (target_agent or "").strip()
    username = (username or crawl_service.DEFAULT_USERNAME).strip()
    password = password or crawl_service.DEFAULT_PASSWORD
    is_headless = (headless or str(crawl_service.DEFAULT_HEADLESS)).lower() in {"1", "true", "yes", "on"}

    if not access_url:
        raise HTTPException(status_code=400, detail="access_url is required")
    if not target_agent:
        raise HTTPException(status_code=400, detail="target_agent is required")
    if question_file is None:
        raise HTTPException(status_code=400, detail="question_file is required")
    if not question_file.filename or not question_file.filename.lower().endswith(".xlsx"):
        raise HTTPException(status_code=400, detail="Only .xlsx file is supported")

    content = await question_file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Question file is empty")

    try:
        job_id = crawl_service.create_job(
            input_name=question_file.filename,
            input_bytes=content,
            access_url=access_url,
            target_agent=target_agent,
            username=username,
            password=password,
            headless=is_headless,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Cannot create crawl job: {e}")

    return {"job_id": job_id}


@app.get("/crawl/jobs/{job_id}")
async def get_crawl_job(job_id: str):
    job = crawl_service.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job not found")

    response = dict(job)
    response.pop("output_path", None)
    response.pop("preview", None)
    response.pop("columns", None)
    if response.get("status") == "completed":
        response["download_url"] = f"/crawl/jobs/{job_id}/download"
    return response


@app.get("/crawl/history")
async def get_crawl_history():
    """Trả về 5 bản ghi cào dữ liệu completed gần nhất."""
    items = crawl_service.get_recent_completed_jobs(limit=5)
    return [
        {
            "id": item.get("id"),
            "access_url": item.get("access_url"),
            "target_agent": item.get("target_agent"),
            "source_file": item.get("source_file"),
            "output_name": item.get("output_name"),
            "created_at": item.get("created_at"),
            "completed_at": item.get("completed_at"),
            "row_count": item.get("row_count"),
        }
        for item in items
    ]


@app.get("/crawl/jobs/{job_id}/download")
async def download_crawl_job_output(job_id: str):
    job = crawl_service.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job not found")
    if job.get("status") != "completed":
        raise HTTPException(status_code=400, detail="job not completed")

    output_path = str(job.get("output_path") or "")
    if not output_path or not os.path.exists(output_path):
        raise HTTPException(status_code=404, detail="output file not found")

    output_name = str(job.get("output_name") or "crawl_output.xlsx")
    with open(output_path, "rb") as f:
        output_bytes = f.read()

    return StreamingResponse(
        io.BytesIO(output_bytes),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{output_name}"'},
    )


@app.get("/template/input")
async def download_input_template():
    """Tải file mẫu XLSX đầu vào (question, answer, context_1..context_5)."""
    template_bytes = build_input_template_xlsx()
    return StreamingResponse(
        io.BytesIO(template_bytes),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="ragas_input_template.xlsx"'},
    )


@app.get("/history/{history_id}/download")
async def download_history(history_id: str):
    """Tải XLSX từ lịch sử."""
    entry = next((h for h in _history if h["id"] == history_id), None)
    if not entry:
        raise HTTPException(status_code=404, detail="Không tìm thấy bản ghi lịch sử")
    safe_filename = "".join(
        c if 32 <= ord(c) < 127 and c not in '"\\' else "_"
        for c in entry["filename"]
    )
    return StreamingResponse(
        io.BytesIO(entry["xlsx_bytes"]),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{safe_filename}"'},
    )


@app.get("/download/{job_id}")
async def download_result(job_id: str):
    """Trả về file XLSX kết quả sau khi job hoàn thành."""
    job = _job_store.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job không tồn tại")
    if job.get("error"):
        raise HTTPException(status_code=500, detail=job["error"])
    if not job.get("done"):
        raise HTTPException(status_code=202, detail="Job chưa hoàn thành")
    xlsx_bytes = job.get("result_xlsx")
    if not xlsx_bytes:
        raise HTTPException(status_code=500, detail="Không có kết quả XLSX")
    output_filename = job.get("filename", "ragas_result.xlsx")
    # Sanitize: chỉ giữ ASCII printable, thay ký tự đặc biệt bằng dấu gạch dưới
    safe_filename = "".join(
        c if 32 <= ord(c) < 127 and c not in '"\\' else "_"
        for c in output_filename
    )
    return StreamingResponse(
        io.BytesIO(xlsx_bytes),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{safe_filename}"'},
    )
