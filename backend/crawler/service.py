from __future__ import annotations

import asyncio
import os
import sys
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pandas as pd

BASE_DIR = Path(__file__).resolve().parents[2]
DATA_DIR = BASE_DIR / "data" / "crawler"
UPLOAD_DIR = DATA_DIR / "uploads"
OUTPUT_DIR = DATA_DIR / "outputs"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

DEFAULT_USERNAME = os.getenv("AI_TOOL_USERNAME", "admin")
DEFAULT_PASSWORD = os.getenv("AI_TOOL_PASSWORD", "admin123")
DEFAULT_HEADLESS = os.getenv("AI_TOOL_HEADLESS", "true").strip().lower() in {"1", "true", "yes", "on"}
DEFAULT_ACCESS_URL = os.getenv("AI_TOOL_ACCESS_URL", "http://192.168.1.7/javis/admin")

jobs_lock = threading.Lock()
jobs: dict[str, dict[str, Any]] = {}


@dataclass
class CrawlJobInput:
    job_id: str
    input_path: str
    access_url: str
    target_agent: str
    username: str
    password: str
    headless: bool


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def sanitize_filename(name: str) -> str:
    safe = os.path.basename(name).replace("/", "_").replace("\\", "_")
    return safe or "questions.xlsx"


def set_job(job_id: str, **kwargs) -> None:
    with jobs_lock:
        if job_id not in jobs:
            jobs[job_id] = {}
        jobs[job_id].update(kwargs)


def read_question_file(file_path: str) -> pd.DataFrame:
    df = pd.read_excel(file_path)
    normalized = {str(col).strip().lower(): col for col in df.columns}
    if "question" not in normalized:
        raise ValueError("Input xlsx must contain a 'question' column")

    question_col = normalized["question"]
    df = df.copy()
    df[question_col] = df[question_col].astype(str).str.strip()
    df = df[df[question_col] != ""].reset_index(drop=True)
    if df.empty:
        raise ValueError("No valid rows in question column")

    if question_col != "question":
        df = df.rename(columns={question_col: "question"})
    return df


def _run_job(payload: CrawlJobInput) -> None:
    try:
        set_job(payload.job_id, status="running", message="Reading question file", started_at=now_str())
        question_df = read_question_file(payload.input_path)
        questions = question_df["question"].tolist()

        set_job(payload.job_id, message="Running browser automation")

        # Playwright sync API needs subprocess support; WindowsSelectorEventLoopPolicy
        # (set by FastAPI app for other flows) can break create_subprocess_exec.
        if sys.platform == "win32":
            try:
                asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
            except Exception:
                pass

        # Lazy import so API can start even when playwright/chromium is not ready.
        from playwright.sync_api import Browser, sync_playwright

        from backend.crawler.spa_agent_chat_tool import DEFAULT_TIMEOUT_MS, SPAAgentChatTool

        with sync_playwright() as p:
            browser: Browser = p.chromium.launch(headless=payload.headless)
            context = browser.new_context()
            page = context.new_page()
            page.set_default_timeout(DEFAULT_TIMEOUT_MS)

            tool = SPAAgentChatTool(page, access_url=payload.access_url)

            def _on_crawl_progress(current: int, total: int, message: str) -> None:
                set_job(
                    payload.job_id,
                    message=message,
                    progress=current,
                    total_questions=total,
                )

            try:
                tool.login(payload.username, payload.password)
                mapping = tool.fetch_agent_mapping()
                tool.open_playground_and_select_agent(mapping, payload.target_agent)
                results = tool.ask_questions(
                    questions,
                    mapping,
                    payload.target_agent,
                    progress_callback=_on_crawl_progress,
                )
            finally:
                context.close()
                browser.close()

        failed_count = sum(1 for item in results if item.status != "ok")
        if failed_count == len(results):
            answers = [str(item.answer or "") for item in results]
            lowered = [a.lower() for a in answers]
            no_answer_markers = (
                "model stuck in thinking/no-answer state",
                "khong lay duoc cau tra loi",
                "context exhausted before answer completed",
            )
            no_answer_hits = sum(
                1
                for a in lowered
                if any(marker in a for marker in no_answer_markers)
            )
            ratio = (no_answer_hits / len(lowered)) if lowered else 0.0
            if ratio >= 0.7:
                raise RuntimeError(
                    "Phat hien model dang o trang thai thinking/no-answer lien tuc. "
                    "Da retry/reset nhieu lan nhung khong co noi dung tra loi hop le."
                )

            raise RuntimeError(
                "Không cào được câu trả lời nào từ chatbot. "
                "Vui lòng kiểm tra trạng thái chatbot hoặc selector crawling."
            )

        result_df = question_df.copy()
        max_context_count = max((len(item.contexts) for item in results), default=0)
        result_df["target_agent"] = payload.target_agent
        result_df["answer"] = [item.answer for item in results]
        for idx in range(max_context_count):
            col = f"context_{idx + 1}"
            result_df[col] = [item.contexts[idx] if idx < len(item.contexts) else "" for item in results]

        output_name = f"crawl_output_{payload.job_id}.xlsx"
        output_path = OUTPUT_DIR / output_name
        result_df.to_excel(output_path, index=False)

        preview_df = result_df.fillna("").head(30)
        set_job(
            payload.job_id,
            status="completed",
            message=(
                "Completed"
                if failed_count == 0
                else f"Completed with {failed_count}/{len(results)} failed questions"
            ),
            completed_at=now_str(),
            output_name=output_name,
            output_path=str(output_path),
            row_count=len(result_df),
            failed_count=failed_count,
            preview=preview_df.to_dict(orient="records"),
            columns=list(preview_df.columns),
        )
    except Exception as exc:
        error_msg = str(exc).strip() or f"{type(exc).__name__}: {repr(exc)}"
        set_job(payload.job_id, status="failed", message=error_msg, completed_at=now_str())


def create_job(*, input_name: str, input_bytes: bytes, access_url: str, target_agent: str, username: str, password: str, headless: bool) -> str:
    job_id = uuid4().hex
    upload_name = f"{job_id}_{sanitize_filename(input_name)}"
    upload_path = UPLOAD_DIR / upload_name
    upload_path.write_bytes(input_bytes)

    set_job(
        job_id,
        id=job_id,
        status="queued",
        message="Queued",
        created_at=now_str(),
        access_url=access_url,
        target_agent=target_agent,
        source_file=sanitize_filename(input_name),
    )

    payload = CrawlJobInput(
        job_id=job_id,
        input_path=str(upload_path),
        access_url=access_url,
        target_agent=target_agent,
        username=username,
        password=password,
        headless=headless,
    )

    worker = threading.Thread(target=_run_job, args=(payload,), daemon=True)
    worker.start()
    return job_id


def get_job(job_id: str) -> dict[str, Any] | None:
    with jobs_lock:
        job = jobs.get(job_id)
        return dict(job) if job else None


def get_recent_completed_jobs(limit: int = 5) -> list[dict[str, Any]]:
    with jobs_lock:
        completed = [
            dict(job)
            for job in jobs.values()
            if str(job.get("status") or "") == "completed"
        ]

    completed.sort(key=lambda j: str(j.get("completed_at") or ""), reverse=True)
    return completed[:max(0, int(limit))]


def build_question_template_xlsx() -> bytes:
    sample_rows = [
        {"question": "Phí mở tài khoản thanh toán VND là bao nhiêu?"},
        {"question": "Điều kiện mở thẻ tín dụng cho khách hàng cá nhân là gì?"},
    ]
    buf_path = OUTPUT_DIR / "_question_template.xlsx"
    pd.DataFrame(sample_rows, columns=["question"]).to_excel(buf_path, index=False, sheet_name="Question Template")
    data = buf_path.read_bytes()
    try:
        buf_path.unlink(missing_ok=True)
    except Exception:
        pass
    return data
