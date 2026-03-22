# ─────────────────────────────────────────────
# Stage 1: Builder – cài dependencies
# ─────────────────────────────────────────────
FROM python:3.10-slim AS builder

WORKDIR /build

# System deps tối thiểu để build numpy, sentence-transformers
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential \
        gcc \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --upgrade pip \
    && pip install --no-cache-dir --prefix=/install -r requirements.txt


# ─────────────────────────────────────────────
# Stage 2: Runtime
# ─────────────────────────────────────────────
FROM python:3.10-slim

WORKDIR /app

# Chỉ copy packaged site-packages từ builder
COPY --from=builder /install /usr/local

# Copy source code
COPY backend/ ./backend/
COPY frontend/ ./frontend/

# Biến môi trường mặc định
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HF_HOME=/app/.cache/huggingface \
    TRANSFORMERS_CACHE=/app/.cache/huggingface

# Crawler cần Playwright Chromium runtime
RUN python -m playwright install --with-deps chromium

# Pre-download embedding model BAAI/bge-m3 (~570MB) vào image
# Bỏ dòng này nếu muốn mount cache từ host để tiết kiệm build time
RUN python -c "\
from ragas.embeddings.base import embedding_factory; \
embedding_factory('huggingface', model='BAAI/bge-m3')"

EXPOSE 8000

CMD ["uvicorn", "backend.app:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "2"]
