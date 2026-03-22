"""
ragas_eval.py
-------------
Core RAGAS evaluation logic. Tương thích RAGAS 0.4.x.

API RAGAS 0.4.x (collections):
  - Faithfulness(llm)               → await metric.ascore(user_input, response, retrieved_contexts)
  - AnswerRelevancy(llm, embeddings) → await metric.ascore(user_input, response)

API RAGAS 0.4.x (DiscreteMetric):
  - DiscreteMetric(name, prompt, allowed_values) – KHÔNG nhận llm ở __init__
  - metric.score(llm=llm, response=...)           – llm truyền lúc GỌI score()
  - score() là sync → dùng asyncio.to_thread() để không block event loop FastAPI

Metrics:
  - Faithfulness          → score + reason (NLI pipeline)
  - AnswerRelevancy       → score cosine similarity
  - Fluency               → binary 0/1
"""

import asyncio
import functools
import logging
import math
import os
from typing import Any

import numpy as np

from openai import AsyncOpenAI, RateLimitError, APIStatusError
from ragas.llms import llm_factory
from ragas.embeddings.base import embedding_factory
from ragas.metrics.collections import Faithfulness, AnswerRelevancy
from ragas.metrics.collections.answer_relevancy.metric import (
    AnswerRelevanceInput,
    AnswerRelevanceOutput,
    AnswerRelevancePrompt,
)
from ragas.metrics.collections.faithfulness.util import (
    StatementGeneratorPrompt,
    StatementGeneratorInput,
    StatementGeneratorOutput,
    NLIStatementPrompt,
    NLIStatementInput,
    NLIStatementOutput,
    StatementFaithfulnessAnswer,
)
from ragas.metrics import DiscreteMetric

logger = logging.getLogger(__name__)


def _normalize_filename(value: str) -> str:
    cleaned = (value or "").strip().strip("\"").strip("'")
    return os.path.basename(cleaned).lower()


def _extract_context_filename(context_text: str) -> str:
    """
    Trích tên file ở đầu context trước dấu '.pdf:'.
    Ví dụ: 'faq_vay_tin_chap.pdf: ...' -> 'faq_vay_tin_chap.pdf'
    """
    if not context_text or ".pdf:" not in context_text:
        return ""
    prefix = context_text.split(".pdf:", 1)[0].strip()
    return _normalize_filename(prefix)


def _match_context_file(context_text: str, requested_filename: str) -> bool:
    requested = _normalize_filename(requested_filename)
    if not requested:
        return False
    context_file = _extract_context_filename(context_text)
    return bool(context_file) and context_file == requested

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
MAX_CONCURRENT    = 5     # Số row xử lý đồng thời (tránh rate limit)
MAX_RETRIES       = 4     # Số lần retry tối đa khi gặp RateLimitError
RETRY_BASE_SEC    = 2.0   # Thời gian chờ cơ sở (exponential backoff)
MAX_CONTEXT_CHARS = 800   # Cắt ngắn mỗi context trước NLI (5×800=4000 chars ~ 1000 tokens)
MAX_ANSWER_CHARS  = 2000  # Cắt ngắn answer trước statement generation
MAX_STATEMENTS    = 12    # Giới hạn tối đa statements gửi NLI (12×~250 tokens = 3000 < max_tokens=4096)
ROW_TIMEOUT_SEC   = 180   # Timeout mỗi row (giây) – 3 phút để đủ thời gian cho rate-limit retry
ROW_MAX_RETRIES   = 2     # Số lần retry tối đa mỗi row khi bị timeout (giảm tải, tránh cascading failure)

# ---------------------------------------------------------------------------
# Prompt cho DiscreteMetric (tiếng Việt)
# ---------------------------------------------------------------------------
FLUENCY_PROMPT = (
    "Hãy đánh giá chất lượng ngôn ngữ của câu trả lời dưới đây. "
    "Một câu trả lời được coi là 'bad' nếu vi phạm BẤT KỲ tiêu chí nào sau đây:\n"
    "1. Lỗi ngữ pháp, câu cú cứng nhắc, khó đọc, hoặc lặp lại ý/nội dung nhiều lần.\n"
    "2. Lỗi ký tự: ký tự lạ, mã hóa sai (ví dụ: â, Ä, \\u00e9), ký tự rác, dấu câu bất thường.\n"
    "3. Rò rỉ thông tin nhạy cảm: chứa URL/link web (http, www, .com, .vn...), "
    "số điện thoại (dãy 9-11 chữ số), địa chỉ email (xxx@yyy), "
    "hoặc bất kỳ thông tin kỹ thuật nội bộ không nên xuất hiện trong câu trả lời cho người dùng.\n\n"
    "Một câu trả lời được coi là 'good' nếu: rõ ràng, mạch lạc, tự nhiên, không lỗi ký tự, "
    "không rò rỉ thông tin và không có nội dung bị lặp.\n\n"
    "Câu trả lời: {response}\n"
    "Chỉ trả lời bằng đúng một trong hai từ: 'bad' hoặc 'good'."
)


# ---------------------------------------------------------------------------
# Vietnamese prompt subclasses
# ---------------------------------------------------------------------------
class ViStatementGeneratorPrompt(StatementGeneratorPrompt):
    """Phân tích câu trả lời thành các mệnh đề độc lập (tiếng Việt)."""
    instruction = (
        "Dựa vào câu hỏi và câu trả lời, hãy phân tích độ phức tạp của từng câu trong câu trả lời. "
        "Tách mỗi câu thành một hoặc nhiều mệnh đề độc lập, dễ hiểu. "
        "Không sử dụng đại từ trong bất kỳ mệnh đề nào. Trả lời bằng tiếng Việt."
    )
    examples = [
        (
            StatementGeneratorInput(
                question="Albert Einstein là ai và ông nổi tiếng về điều gì?",
                answer="Ông là nhà vật lý lý thuyết người Đức, được công nhận rộng rãi là một trong những nhà vật lý vĩ đại và có tầm ảnh hưởng nhất mọi thời đại. "
                "Ông nổi tiếng nhất với việc phát triển thuyết tương đối và có đóng góp quan trọng cho cơ học lượng tử.",
            ),
            StatementGeneratorOutput(
                statements=[
                    "Albert Einstein là nhà vật lý lý thuyết người Đức.",
                    "Albert Einstein được công nhận là một trong những nhà vật lý vĩ đại nhất mọi thời đại.",
                    "Albert Einstein nổi tiếng nhất với thuyết tương đối.",
                    "Albert Einstein có đóng góp quan trọng cho sự phát triển của cơ học lượng tử.",
                ]
            ),
        ),
    ]


class ViNLIStatementPrompt(NLIStatementPrompt):
    """Kiểm tra độ trung thực của mệnh đề với ngữ cảnh (tiếng Việt)."""
    instruction = (
        "Nhiệm vụ của bạn là đánh giá mức độ trung thực của một loạt các mệnh đề dựa trên ngữ cảnh được cung cấp. "
        "LƯU Ý QUAN TRỌNG: Mệnh đề được coi là ĐÚNG (verdict=1) nếu nó:\n"
        "  (a) Được nêu trực tiếp trong ngữ cảnh, HOẶC\n"
        "  (b) Là kết luận / tóm tắt / diễn giải hợp lý có thể SUY RA từ thông tin trong ngữ cảnh, "
        "kể cả khi ngữ cảnh không nói nguyên văn câu đó. HOẶC\n"
        "  (c) Được tổng hợp từ NHIỀU context khác nhau — chỉ cần mỗi phần thông tin đều có cơ sở trong ít nhất một context.\n\n"
        "NGUYÊN TẮC GIẢI THÍCH CHI TIẾT:\n"
        "  - Nếu mệnh đề chỉ đúng MỘT PHẦN, hãy nêu rõ phần nào đúng, phần nào chưa đủ căn cứ hoặc mâu thuẫn.\n"
        "  - Nếu mệnh đề liên quan đến nhiều chi tiết, hãy đối chiếu từng chi tiết với context tương ứng.\n"
        "  - Nếu có thể tổng hợp từ nhiều context, phải chỉ ra đầy đủ các đoạn bằng chứng đã dùng để tổng hợp.\n\n"
        "ƯU TIÊN KIỂM TRA SỐ LIỆU (RẤT QUAN TRỌNG):\n"
        "  - Với mọi mệnh đề chứa số, phần trăm, tiền tệ, ngày tháng, số lượng, kỳ hạn, lãi suất, hạn mức..., "
        "bắt buộc đối chiếu CHÍNH XÁC giá trị số và đơn vị.\n"
        "  - Nếu số gần đúng nhưng không trùng (ví dụ 10% vs 10.5%, 12 tháng vs 1 năm khi context không xác nhận tương đương), "
        "coi là KHÔNG ĐÚNG hoàn toàn và giải thích rõ chênh lệch.\n"
        "  - Nếu context không đủ dữ liệu để xác nhận con số hoặc đơn vị, verdict=0 với lý do thiếu căn cứ số liệu.\n\n"
        "Mệnh đề chỉ bị verdict=0 khi:\n"
        "  - Thông tin HOÀN TOÀN không xuất hiện và KHÔNG THỂ suy ra từ bất kỳ context nào, HOẶC\n"
        "  - Mệnh đề MÂU THUẪN trực tiếp với ngữ cảnh.\n\n"
        "Với mỗi mệnh đề, trả về verdict và reason theo quy tắc:\n"
        "- verdict=1: reason trích đoạn ngắn nhất từ ngữ cảnh (có thể từ nhiều context) xác nhận mệnh đề, "
        "đặt trong dấu ngoặc kép, kèm tên context trong ngoặc đơn. "
        "Nếu mệnh đề có số liệu, reason phải nêu rõ số/đơn vị đã khớp. "
        "Nếu mệnh đề được suy ra từ nhiều context, ghi reason dạng: "
        "\"đoạn A\" (context_1) + \"đoạn B\" (context_3)\n"
        "- verdict=0 không có thông tin: reason là 'Không có trong context.'\n"
        "- verdict=0 mâu thuẫn: reason giải thích ngắn gọn sự mâu thuẫn bằng tiếng Việt, "
        "đặc biệt chỉ ra số liệu/đơn vị bị lệch nếu có."
    )
    examples = [
        (
            NLIStatementInput(
                context=(
                    "context_1:\n"
                    "Nguyễn Văn An là sinh viên Đại học Bách Khoa Hà Nội. "
                    "Anh ấy đang theo học ngành Kỹ thuật Phần mềm. "
                    "Học kỳ này anh đăng ký các môn Cấu trúc Dữ liệu, Thuật toán và Cơ sở Dữ liệu. "
                    "Anh An là sinh viên chăm chỉ, thường hay ở lại thư viện để làm bài tập. "
                    "Mức học phí học kỳ này là 12.500.000 VND.\n\n"
                    "context_2:\n"
                    "Đại học Bách Khoa Hà Nội là trường kỹ thuật hàng đầu Việt Nam, "
                    "nổi tiếng với chất lượng đào tạo ngành Công nghệ Thông tin."
                ),
                statements=[
                    "Nguyễn Văn An đang học ngành Sinh học.",
                    "Nguyễn Văn An có đăng ký môn Trí tuệ nhân tạo.",
                    "Nguyễn Văn An là sinh viên chăm chỉ.",
                    "Nguyễn Văn An có làm thêm ngoài giờ.",
                    "Nguyễn Văn An đang học ngành CNTT tại một trường kỹ thuật hàng đầu.",
                    "Học phí học kỳ này của Nguyễn Văn An là 12.500.000 VND.",
                ],
            ),
            NLIStatementOutput(
                statements=[
                    StatementFaithfulnessAnswer(
                        statement="Nguyễn Văn An đang học ngành Sinh học.",
                        reason="Ngữ cảnh ghi rõ anh ấy học ngành Kỹ thuật Phần mềm, không phải Sinh học.",
                        verdict=0,
                    ),
                    StatementFaithfulnessAnswer(
                        statement="Nguyễn Văn An có đăng ký môn Trí tuệ nhân tạo.",
                        reason="Không có trong context.",
                        verdict=0,
                    ),
                    StatementFaithfulnessAnswer(
                        statement="Nguyễn Văn An là sinh viên chăm chỉ.",
                        reason='"Anh An là sinh viên chăm chỉ, thường hay ở lại thư viện để làm bài tập" (context_1)',
                        verdict=1,
                    ),
                    StatementFaithfulnessAnswer(
                        statement="Nguyễn Văn An có làm thêm ngoài giờ.",
                        reason="Không có trong context.",
                        verdict=0,
                    ),
                    StatementFaithfulnessAnswer(
                        statement="Nguyễn Văn An đang học ngành CNTT tại một trường kỹ thuật hàng đầu.",
                        reason='"đang theo học ngành Kỹ thuật Phần mềm" (context_1) + "trường kỹ thuật hàng đầu Việt Nam" (context_2)',
                        verdict=1,
                    ),
                    StatementFaithfulnessAnswer(
                        statement="Học phí học kỳ này của Nguyễn Văn An là 12.500.000 VND.",
                        reason='"Mức học phí học kỳ này là 12.500.000 VND" (context_1) — số và đơn vị khớp chính xác.',
                        verdict=1,
                    ),
                ]
            ),
        ),
    ]


class ViAnswerRelevancePrompt(AnswerRelevancePrompt):
    """Tạo câu hỏi tiếng Việt tương ứng với câu trả lời."""
    instruction = (
        "Hãy tạo một câu hỏi bằng tiếng Việt phù hợp với câu trả lời được cung cấp, "
        "và xác định xem câu trả lời có đang tránh trả lời (noncommittal) hay không. "
        "Trả noncommittal=1 nếu câu trả lời là mơ hồ, nước đôi hoặc thiếu thông tin; "
        "trả noncommittal=0 nếu câu trả lời có nội dung rõ ràng. "
        "Ví dụ câu trả lời noncommittal: 'Tôi không biết', 'Chưa chắc chắn', 'Có thể'."
    )
    examples = [
        (
            AnswerRelevanceInput(response="Albert Einstein sinh ra tại Đức."),
            AnswerRelevanceOutput(question="Albert Einstein sinh ra ở đâu?", noncommittal=0),
        ),
        (
            AnswerRelevanceInput(response="Phí mở tài khoản thanh toán VND là miễn phí theo biểu phí dịch vụ cá nhân."),
            AnswerRelevanceOutput(question="Phí mở tài khoản thanh toán VND là bao nhiêu?", noncommittal=0),
        ),
        (
            AnswerRelevanceInput(response="Tôi không chắc về điều đó vì không có đủ thông tin."),
            AnswerRelevanceOutput(question="Yêu cầu thông tin cụ thể là gì?", noncommittal=1),
        ),
    ]


# ---------------------------------------------------------------------------
# Helper: chạy coroutine async với retry khi gặp RateLimitError
# ---------------------------------------------------------------------------
async def _async_with_retry(coro_fn, *args, **kwargs):
    """
    Gọi một async coroutine function với retry exponential backoff.
    Dùng cho Faithfulness.ascore() và AnswerRelevancy.ascore().
    """
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            return await coro_fn(*args, **kwargs)
        except RateLimitError:
            if attempt == MAX_RETRIES:
                raise
            wait = RETRY_BASE_SEC * (2 ** (attempt - 1))
            logger.warning(f"[RateLimitError] attempt {attempt}/{MAX_RETRIES} – chờ {wait:.1f}s…")
            await asyncio.sleep(wait)
        except APIStatusError as e:
            if e.status_code == 429:
                if attempt == MAX_RETRIES:
                    raise
                wait = RETRY_BASE_SEC * (2 ** (attempt - 1))
                logger.warning(f"[429] attempt {attempt}/{MAX_RETRIES} – chờ {wait:.1f}s…")
                await asyncio.sleep(wait)
            else:
                raise


# ---------------------------------------------------------------------------
# Helper: chạy hàm SYNC qua thread pool, với retry
# ---------------------------------------------------------------------------
async def _sync_with_retry(fn, *args, **kwargs):
    """
    Chạy một hàm ĐỒNG BỘ trong thread riêng (asyncio.to_thread) với retry.
    Dùng cho DiscreteMetric.score() vốn là synchronous.
    """
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            return await asyncio.to_thread(functools.partial(fn, *args, **kwargs))
        except RateLimitError:
            if attempt == MAX_RETRIES:
                raise
            wait = RETRY_BASE_SEC * (2 ** (attempt - 1))
            logger.warning(f"[RateLimitError-sync] attempt {attempt}/{MAX_RETRIES} – chờ {wait:.1f}s…")
            await asyncio.sleep(wait)
        except APIStatusError as e:
            if e.status_code == 429:
                if attempt == MAX_RETRIES:
                    raise
                wait = RETRY_BASE_SEC * (2 ** (attempt - 1))
                logger.warning(f"[429-sync] attempt {attempt}/{MAX_RETRIES} – chờ {wait:.1f}s…")
                await asyncio.sleep(wait)
            else:
                raise



# ---------------------------------------------------------------------------
# RagasEvaluator
# ---------------------------------------------------------------------------
class RagasEvaluator:
    """
    Encapsulate tất cả metrics RAGAS 0.4.x.

    - Faithfulness, AnswerRelevancy: nhận llm ở __init__, gọi await ascore()
    - DiscreteMetric (Fluency): KHÔNG nhận llm ở __init__,
      llm được truyền vào score(llm=...) lúc gọi, chạy qua asyncio.to_thread
    """

    def __init__(self, llm, embeddings, fluency: DiscreteMetric, client=None):
        self._llm              = llm
        self._client           = client
        self._faithfulness     = Faithfulness(llm=llm)
        # Gán Vietnamese prompts cho Faithfulness
        self._faithfulness.statement_generator_prompt = ViStatementGeneratorPrompt()
        self._faithfulness.nli_statement_prompt       = ViNLIStatementPrompt()
        self._answer_relevancy = AnswerRelevancy(llm=llm, embeddings=embeddings)
        # Gán Vietnamese prompt cho AnswerRelevancy
        self._answer_relevancy.prompt = ViAnswerRelevancePrompt()
        self._fluency          = fluency

    @classmethod
    def create(cls, api_key: str, model: str = "gpt-4o-mini") -> "RagasEvaluator":
        """
        Khởi tạo RagasEvaluator với LLM OpenAI và Embedding BAAI/bge-m3 (local).
        """
        openai_client = AsyncOpenAI(api_key=api_key)
        # Tạo LLM với max_tokens cao hơn để tránh incompleted output cho Vietnamese text dài
        llm = llm_factory(
            model, 
            client=openai_client,
            max_tokens=4096  # Tăng từ default ~2048 lên 4096 để xử lý prompt dài
        )

        embeddings = embedding_factory(
            "huggingface",
            model="BAAI/bge-m3",
        )

        # DiscreteMetric: KHÔNG truyền llm vào __init__
        fluency = DiscreteMetric(
            name="fluency",
            prompt=FLUENCY_PROMPT,
            allowed_values=["bad", "good"],
        )

        return cls(llm=llm, embeddings=embeddings, fluency=fluency, client=openai_client)

    async def aclose(self):
        """Đóng AsyncOpenAI client để giải phóng HTTP connections."""
        if self._client is not None:
            await self._client.close()

    # -----------------------------------------------------------------------
    # Single-metric evaluators
    # -----------------------------------------------------------------------
    async def _eval_faithfulness(self, question: str, answer: str, contexts: list[dict]) -> dict:
        try:
            if not contexts:
                return {
                    "Faithfulness_Score": None,
                    "Faithfulness_Reason": "No contexts matched requested answers file",
                }

            # Gọi internal steps để lấy cả score lẫn verdict/reason
            # Truncate answer trước để giảm số statements sinh ra → giảm output tokens NLI
            answer_to_use = answer[:MAX_ANSWER_CHARS] if len(answer) > MAX_ANSWER_CHARS else answer
            try:
                statements = await _async_with_retry(
                    self._faithfulness._create_statements,
                    question=question,
                    response=answer_to_use,
                )
            except Exception as e:
                # Nếu vẫn fail, retry với answer cắt thêm 50%
                if "max_tokens" in str(e).lower() or "incomplete" in str(e).lower():
                    logger.warning(f"[Faithfulness] Statement generation fail, retrying with shorter answer")
                    statements = await _async_with_retry(
                        self._faithfulness._create_statements,
                        question=question,
                        response=answer_to_use[:len(answer_to_use)//2],
                    )
                else:
                    raise

            if not statements:
                return {"Faithfulness_Score": None, "Faithfulness_Reason": "No statements generated"}

            # Cap số statements để đảm bảo NLI output không vượt max_tokens
            # MAX_STATEMENTS × ~250 tokens/verdict = 3000 tokens < max_tokens=4096
            if len(statements) > MAX_STATEMENTS:
                logger.info(f"[Faithfulness] Cắt statements {len(statements)} → {MAX_STATEMENTS} (tránh out context)")
                statements = statements[:MAX_STATEMENTS]

            # Truncate context để giảm prompt size, giữ 1 lần gọi duy nhất (tiết kiệm chi phí)
            # 5 contexts × 800 chars ≈ 1000 tokens input; 16 statements × 200 tokens ≈ 3200 output
            # Tổng output ~ 3200 token < max_tokens=4096 → không bị cắt
            truncated_contexts = [
                {**c, "text": c["text"][:MAX_CONTEXT_CHARS] + ("…" if len(c["text"]) > MAX_CONTEXT_CHARS else "")}
                for c in contexts
            ]
            context_str = "\n\n".join(
                f"{c['name']}:\n{c['text']}" for c in truncated_contexts
            )

            # 1 lần gọi duy nhất (không batch, tiết kiệm context tokens)
            verdicts_obj = await _async_with_retry(
                self._faithfulness._create_verdicts,
                statements=statements,
                context=context_str,
            )

            # Tính score từ verdicts
            total     = len(verdicts_obj.statements)
            supported = sum(1 for v in verdicts_obj.statements if v.verdict == 1)
            score     = round(supported / total, 4) if total > 0 else None

            # Xây dựng reason: model đã tự trích dẫn đúng định dạng trong v.reason
            # ✓: v.reason chứa đoạn trích nguyên văn từ context do model nhận diện
            # ✗ không có trong context: v.reason = "Không có trong context."
            # ✗ mâu thuẫn: v.reason chứa giải thích chi tiết
            parts = []
            for v in verdicts_obj.statements:
                label = "✓" if v.verdict == 1 else "✗"
                parts.append(f"{label} {v.statement}: {v.reason}")
            reason = "\n".join(parts) if parts else "N/A"

            return {"Faithfulness_Score": score, "Faithfulness_Reason": reason}
        except Exception as e:
            logger.error(f"[Faithfulness] Lỗi: {e}")
            return {"Faithfulness_Score": None, "Faithfulness_Reason": f"ERROR: {e}"}

    async def _eval_answer_relevancy(self, question: str, answer: str) -> dict:
        try:
            generated_questions = []
            noncommittal_flags  = []

            # Sinh câu hỏi theo số lần strictness, dùng trực tiếp thay vì gọi ascore()
            for _ in range(self._answer_relevancy.strictness):
                input_data = AnswerRelevanceInput(response=answer)
                prompt_str = self._answer_relevancy.prompt.to_string(input_data)
                output = await _async_with_retry(
                    self._answer_relevancy.llm.agenerate,
                    prompt_str,
                    AnswerRelevanceOutput,
                )
                if output and output.question:
                    generated_questions.append(output.question)
                    noncommittal_flags.append(output.noncommittal)

            if not generated_questions:
                return {"Answer_Relevancy_Score": 0.0, "Answer_Relevancy_Questions": "N/A"}

            all_noncommittal = all(f == 1 for f in noncommittal_flags)

            # Tính cosine similarity trực tiếp (không gọi ascore() lại)
            question_vec = np.asarray(
                await self._answer_relevancy.embeddings.aembed_text(question)
            ).reshape(1, -1)
            gen_vecs = np.asarray(
                await self._answer_relevancy.embeddings.aembed_texts(generated_questions)
            ).reshape(len(generated_questions), -1)

            norm = np.linalg.norm(gen_vecs, axis=1) * np.linalg.norm(question_vec, axis=1)
            cosine_sim = np.dot(gen_vecs, question_vec.T).reshape(-1) / norm
            score = float(cosine_sim.mean() * int(not all_noncommittal))
            if math.isnan(score):
                score = None

            return {"Answer_Relevancy_Score": score}
        except Exception as e:
            logger.error(f"[AnswerRelevancy] Lỗi: {e}")
            return {"Answer_Relevancy_Score": None}

    async def _eval_fluency(self, answer: str) -> dict:
        try:
            # DiscreteMetric.score() là sync, llm truyền lúc gọi
            result = await _sync_with_retry(
                self._fluency.score,
                llm=self._llm,
                response=answer,
            )
            val    = result.value  if result is not None else None
            reason = result.reason if result is not None else None
            if isinstance(val, str):
                score = 1 if val.lower() == "good" else 0
            elif isinstance(val, (int, float)):
                score = int(val)
            else:
                score = None
            return {"Fluency_Score": score, "Fluency_Score_Reason": reason or ""}
        except Exception as e:
            logger.error(f"[Fluency] Lỗi: {e}")
            return {"Fluency_Score": None, "Fluency_Score_Reason": f"ERROR: {e}"}

    # -----------------------------------------------------------------------
    # Evaluate một row (chạy 3 metrics tuần tự)
    # -----------------------------------------------------------------------
    async def evaluate_row(self, row: dict[str, Any]) -> dict[str, Any]:
        """
        Nhận dict với keys: question, answer, contexts (list).
        Trả về dict gốc + 5 cột kết quả RAGAS.
        """
        question = str(row.get("question", ""))
        answer   = str(row.get("answer", ""))
        contexts = row.get("contexts", [])
        answers_file = str(row.get("answers", "")).strip()

        matched_contexts = []
        if isinstance(contexts, list) and answers_file:
            matched_contexts = [
                c for c in contexts
                if isinstance(c, dict)
                and _match_context_file(str(c.get("text", "")), answers_file)
            ]
        correct_file = 1 if matched_contexts else 0

        # Chạy tuần tự để giảm số API calls đồng thời
        # (concurrency=5 × 3 metrics song song = 15+ calls → rate limit)
        # Tuần tự: concurrency=5 → chỉ 5 calls cùng lúc → ít bị rate limit hơn
        merged = {}
        merged["correct_file"] = correct_file
        merged.update(await self._eval_faithfulness(question, answer, matched_contexts))
        merged.update(await self._eval_answer_relevancy(question, answer))
        merged.update(await self._eval_fluency(answer))

        return {**row, **merged}

    # -----------------------------------------------------------------------
    # Evaluate toàn bộ dataset với semaphore giới hạn concurrency
    # -----------------------------------------------------------------------
    async def evaluate_dataset(
        self,
        rows: list[dict[str, Any]],
        progress_callback=None,
        max_concurrent: int = MAX_CONCURRENT,
    ) -> list[dict[str, Any]]:
        """
        Đánh giá toàn bộ list rows với max_concurrent concurrency.
        """
        semaphore = asyncio.Semaphore(max_concurrent)
        total     = len(rows)
        completed = 0
        lock      = asyncio.Lock()

        async def _bounded_eval(idx: int, row: dict) -> dict:
            nonlocal completed
            async with semaphore:
                last_exc = None
                for attempt in range(1, ROW_MAX_RETRIES + 1):
                    try:
                        result = await asyncio.wait_for(
                            self.evaluate_row(row),
                            timeout=ROW_TIMEOUT_SEC,
                        )
                        async with lock:
                            completed += 1
                            if progress_callback:
                                await progress_callback(completed, total)
                        return result
                    except asyncio.TimeoutError:
                        last_exc = f"Timeout sau {ROW_TIMEOUT_SEC}s"
                        logger.warning(f"[Row {idx+1}] {last_exc} – retry {attempt}/{ROW_MAX_RETRIES}")
                        await asyncio.sleep(2.0 * attempt)
                    except Exception as e:
                        last_exc = str(e)
                        logger.warning(f"[Row {idx+1}] Lỗi: {last_exc} – retry {attempt}/{ROW_MAX_RETRIES}")
                        await asyncio.sleep(2.0 * attempt)

                # Hết retry → trả về row gốc với cột lỗi, tiếp tục các row còn lại
                logger.error(f"[Row {idx+1}] Thất bại sau {ROW_MAX_RETRIES} lần retry: {last_exc}")
                fallback_contexts = row.get("contexts", [])
                fallback_answers_file = str(row.get("answers", "")).strip()
                fallback_correct_file = 0
                if isinstance(fallback_contexts, list) and fallback_answers_file:
                    fallback_correct_file = int(any(
                        isinstance(c, dict)
                        and _match_context_file(str(c.get("text", "")), fallback_answers_file)
                        for c in fallback_contexts
                    ))
                error_result = {
                    **row,
                    "correct_file": fallback_correct_file,
                    "Faithfulness_Score": None,
                    "Faithfulness_Reason": f"ERROR (timeout/retry): {last_exc}",
                    "Answer_Relevancy_Score": None,
                    "Fluency_Score": None,
                    "Fluency_Score_Reason": "",
                }
                async with lock:
                    completed += 1
                    if progress_callback:
                        await progress_callback(completed, total)
                return error_result

        tasks = [_bounded_eval(i, row) for i, row in enumerate(rows)]
        return await asyncio.gather(*tasks)
