# Tester Tool

Unified QA system for chatbot testing with 2 stages in one app:
1. Crawl answers and contexts from target AI agent.
2. Evaluate quality with RAGAS metrics.

## Folder Layout

- `backend/`
  - `app.py`: FastAPI entrypoint
  - `evaluation/ragas_eval.py`: RAGAS evaluation engine
  - `crawler/service.py`: crawl job service
  - `crawler/spa_agent_chat_tool.py`: Playwright crawler logic
- `frontend/templates/index.html`: integrated UI (crawl -> evaluate)
- `data/`
  - `crawler/`: runtime crawl uploads/outputs
  - `samples/`: sample input/output files
- `docs/`: detailed documentation (`README.md`, `CONFIG.md`, `PROMPT_PIPELINE.md`)
- `Dockerfile`, `docker-compose.yml`, `requirements.txt`

## Run (local)

```powershell
.\.venv\Scripts\python.exe -m uvicorn backend.app:app --host 0.0.0.0 --port 8000 --reload
```
