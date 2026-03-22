

---

## 8. Yêu cầu hệ thống (System Requirements)

### 8.1 Phần cứng
- **CPU**: 2+ cores (cho concurrency xử lý)
- **RAM**: 4GB tối thiểu, 8GB khuyến nghị (embedding model + OpenAI async)
- **Disk**: 1GB (dependencies + embedding model ~570MB)
- **Mạng**: Kết nối internet ổn định (call OpenAI API + tải embedding model).

### 8.2 Phần mềm
- **Python**: 3.9 hoặc 3.10+
- **Package Manager**: pip hoặc conda
- **Hệ điều hành**: Linux (Ubuntu 20.04+), macOS, hoặc Windows + WSL2

### 8.3 OpenAI API
- **API Key**: Valid OpenAI API key từ https://platform.openai.com/api-keys
- **Quota**: Cấu hình đủ rate limit (gpt-4o-mini ~ 3 USD/100 rows)
- **Model**: gpt-4o-mini (mặc định, khuyến nghị), hoặc gpt-4-turbo, gpt-3.5-turbo

---

## 9. Hướng dẫn Deploy (Deployment Guide)

Chương trình có thể deploy bằng nhiều cách tùy theo mục đích:

### 9.1 Deploy Local (Phát triển/Testing)

**Mục đích**: Chạy trên máy cá nhân, không cần expose ra ngoài.

**Bước 1: Chuẩn bị môi trường**
```bash
# Clone hoặc tải code về
cd d:\Proton\RAGAS_tool

# Tạo virtual environment
python -m venv .venv

# Activate (Windows)
.venv\Scripts\Activate.ps1
# Hoặc (macOS/Linux)
source .venv/bin/activate

# Cài đặt dependencies
pip install -r requirements.txt

# Tải embedding model (BAAI/bge-m3) lần đầu
python -c "from ragas.embeddings.base import embedding_factory; embedding_factory('huggingface', model='BAAI/bge-m3')"
```

**Bước 2: Cấu hình .env**
```bash
# Copy file template
cp .env.example .env

# Mở .env và điền API key
# OPENAI_API_KEY=sk-proj-... (hoặc để trống, FE sẽ nhập)
```

**Bước 3: Chạy server**
```bash
# Dev mode (auto-reload)
uvicorn main:app --reload --port 8000

# Production mode
uvicorn main:app --host 0.0.0.0 --port 8000 --workers 2
```

**Bước 4: Truy cập**
```
http://localhost:8000
```

---

### 9.2 Deploy Linux Server (Production – Ubuntu/CentOS)

**Mục đích**: Chạy trên server công ty, expose cho team QA.

**Bước 1: Chuẩn bị server**
```bash
# SSH vào server
ssh user@server-ip

# Update package
sudo apt update && sudo apt upgrade -y

# Cài Python
sudo apt install python3.10 python3.10-venv python3.10-dev -y

# Cài git (nếu clone từ repo)
sudo apt install git -y
```

**Bước 2: Clone code**
```bash
# Tạo thư mục project
sudo mkdir -p /opt/ragas-tool
cd /opt/ragas-tool

# Clone hoặc copy code từ GitHub/local
git clone <repo-url> . 
# HOẶC copy file từ máy local sử dụng SCP/SFTP
```

**Bước 3: Cài đặt Python dependencies**
```bash
cd /opt/ragas-tool

# Tạo virtual env
python3.10 -m venv venv

# Activate
source venv/bin/activate

# Cài packages
pip install -r requirements.txt

# Download embedding model
python -c "from ragas.embeddings.base import embedding_factory; embedding_factory('huggingface', model='BAAI/bge-m3')"
```

**Bước 4: Cấu hình .env**
```bash
sudo nano .env
# Điền OPENAI_API_KEY=sk-proj-...
```

**Bước 5: Tạo systemd service**
```bash
# Tạo file service
sudo nano /etc/systemd/system/ragas-tool.service

# Thêm nội dung:
[Unit]
Description=RAGAS Chatbot Evaluator
After=network.target

[Service]
Type=notify
User=www-data
WorkingDirectory=/opt/ragas-tool
Environment="PATH=/opt/ragas-tool/venv/bin"
ExecStart=/opt/ragas-tool/venv/bin/uvicorn main:app --host 0.0.0.0 --port 8000 --workers 4
Restart=on-failure

[Install]
WantedBy=multi-user.target

# Lưu file (Ctrl+O, Enter, Ctrl+X)
```

**Bước 6: Chạy service**
```bash
# Reload systemd
sudo systemctl daemon-reload

# Start service
sudo systemctl start ragas-tool

# Enable auto-start khi reboot
sudo systemctl enable ragas-tool

# Check status
sudo systemctl status ragas-tool

# Xem logs
sudo journalctl -u ragas-tool -f
```

**Bước 7: Setup reverse proxy (Nginx)**
```bash
# Cài Nginx
sudo apt install nginx -y

# Tạo config
sudo nano /etc/nginx/sites-available/ragas

# Nội dung:
server {
    listen 80;
    server_name your-server.com;

    location / {
        proxy_pass http://localhost:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        
        # Cần cho SSE (Server-Sent Events)
        proxy_buffering off;
        proxy_cache off;
    }
}

# Kích hoạt config
sudo ln -s /etc/nginx/sites-available/ragas /etc/nginx/sites-enabled/
sudo nginx -t
sudo systemctl restart nginx
```

**Bước 8: Setup SSL (HTTPS) - Optional nhưng khuyến nghị**
```bash
# Cài Certbot
sudo apt install certbot python3-certbot-nginx -y

# Lấy certificate từ Let's Encrypt
sudo certbot --nginx -d your-server.com

# Tự động renew
sudo systemctl enable certbot.timer
```

**Truy cập:**
```
http://your-server.com  (hoặc https://your-server.com nếu có SSL)
```

---

### 9.3 Deploy Docker (Containerized)

**Mục đích**: Package toàn bộ + dễ dàng scale, migrate.

**Bước 1: Tạo Dockerfile**
```dockerfile
# File: Dockerfile
FROM python:3.10-slim

WORKDIR /app

# Copy requirements
COPY requirements.txt .

# Install dependencies
RUN pip install --no-cache-dir -r requirements.txt && \
    python -c "from ragas.embeddings.base import embedding_factory; embedding_factory('huggingface', model='BAAI/bge-m3')"

# Copy code
COPY . .

# Expose port
EXPOSE 8000

# Environment
ENV PYTHONUNBUFFERED=1

# Run
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
```

**Bước 2: Tạo docker-compose.yml**
```yaml
version: '3.8'

services:
  ragas:
    build:
      context: .
      dockerfile: Dockerfile
    container_name: ragas-evaluator
    ports:
      - "8000:8000"
    environment:
      - OPENAI_API_KEY=${OPENAI_API_KEY}
    volumes:
      - ./templates:/app/templates
      - ./uploads:/app/uploads
    restart: unless-stopped
```

**Bước 3: Build & Run**
```bash
# Điền API key
export OPENAI_API_KEY=sk-proj-...

# Build image (lần đầu, mất ~5-10 phút)
docker-compose build

# Run container
docker-compose up -d

# Check logs
docker-compose logs -f

# Stop
docker-compose down
```

**Bước 4: Deploy lên cloud (Docker registry)**
```bash
# Push lên Docker Hub
docker tag ragas-tool:latest username/ragas-tool:latest
docker push username/ragas-tool:latest

# Sau đó pull & run trên server bất kỳ
docker run -d -p 8000:8000 \
  -e OPENAI_API_KEY=sk-proj-... \
  username/ragas-tool:latest
```

---

### 9.4 Deploy Cloud (AWS / Google Cloud / Azure / Heroku)

**Tùy chọn 1: Heroku (Đơn giản nhất)**
```bash
# Cài Heroku CLI
# https://devcenter.heroku.com/articles/heroku-cli

# Login
heroku login

# Tạo app
heroku create ragas-tool-app

# Thiết lập environment var
heroku config:set OPENAI_API_KEY=sk-proj-...

# Deploy (push to Heroku repo)
git push heroku main

# Xem logs
heroku logs --tail
```

**Tùy chọn 2: AWS EC2 + Load Balancer**
- Khởi tạo EC2 instance (Ubuntu 20.04, t3.medium)
- Làm theo hướng dẫn 9.2 (Linux Server)
- Kết nối với Application Load Balancer
- Cấu hình Auto Scaling Group (optional)

**Tùy chọn 3: Google Cloud Run (Serverless, pay-per-use)**
```bash
# Cài gcloud CLI
# https://cloud.google.com/sdk

# Push Docker image lên GCR
gcloud builds submit --tag gcr.io/PROJECT_ID/ragas-tool

# Deploy lên Cloud Run
gcloud run deploy ragas-tool \
  --image gcr.io/PROJECT_ID/ragas-tool \
  --platform managed \
  --region us-central1 \
  --set-env-vars OPENAI_API_KEY=sk-proj-...
```

---

## 10. Troubleshooting & FAQ

### Lỗi: "OPENAI_API_KEY not found"
- **Nguyên nhân**: Không thiết lập API key
- **Giải pháp**: 
  - Cách 1: Điền key trực tiếp trên form FE
  - Cách 2: Tạo file `.env` với `OPENAI_API_KEY=sk-proj-...`

### Lỗi: "ModuleNotFoundError: No module named 'ragas'"
- **Nguyên nhân**: Dependencies chưa cài
- **Giải pháp**: 
  ```bash
  pip install -r requirements.txt
  ```

### Lỗi: "RateLimitError" khi chạy
- **Nguyên nhân**: OpenAI rate limit (quá nhiều requests/phút)
- **Giải pháp**: 
  - Chạy nhỏ lô (100 rows/lần thay vì 1000)
  - Giảm concurrency (từ 5 → 2)
  - Upgrade API quota trên https://platform.openai.com/account/billing

### Lỗi: "Embedding model download timeout"
- **Nguyên nhân**: Mạng chậm khi download BAAI/bge-m3 (~570MB)
- **Giải pháp**: 
  ```bash
  # Download thủ công
  python -c "from huggingface_hub import snapshot_download; snapshot_download('BAAI/bge-m3')"
  # Hoặc đợi lâu hơn (15-30 phút)
  ```

### Lỗi: "SSE stream không hiển thị progress"
- **Nguyên nhân**: Browser cache hoặc proxy chặn SSE
- **Giải pháp**: 
  - Bỏ cache browser (Ctrl+Shift+Del)
  - Kiểm tra Nginx config có `proxy_buffering off;` không

### Câu hỏi: Có thể chạy song song nhiều evaluation?
- **Trả lời**: Có. Mỗi upload tạo job_id riêng, backend dùng semaphore điều khiển. Tối đa phụ thuộc vào RAM.

### Câu hỏi: Dữ liệu evaluation có được lưu vĩnh viễn?
- **Trả lời**: Không. Kết quả chỉ lưu trong RAM (in-memory), mất khi server restart. Nếu cần, download XLSX ngay.

### Câu hỏi: Khi đóng gói bằng Docker thì nó đóng gói những gì?
- **Trả lời ngắn**: Có, phần UI được đóng gói.
- **Chi tiết theo cấu hình hiện tại**:
  - Image chứa Python runtime + toàn bộ dependencies từ `requirements.txt`.
  - Image copy source backend: `main.py`, `ragas_eval.py`.
  - Image copy thư mục UI template: `templates/` (bao gồm `templates/index.html`).
  - Image pre-download embedding model `BAAI/bge-m3` vào layer build.
  - Biến môi trường runtime (ví dụ `OPENAI_API_KEY`) không "đóng cứng" vào image, mà inject khi chạy container.

### Câu hỏi: Sau khi đã Dockerize, có đổi hiệu ứng UI được không?
- **Trả lời**: Được.
- **Với cấu hình compose hiện tại trong dự án** (không bind-mount `templates/`):
  - Bạn sửa file UI ở host (ví dụ `templates/index.html`).
  - Sau đó cần build lại image và chạy lại container để thấy thay đổi:
  ```bash
  docker compose build
  docker compose up -d
  ```
- **Nếu muốn sửa UI mà không cần rebuild mỗi lần**:
  - Bind-mount thư mục template từ host vào container, ví dụ:
  ```yaml
  volumes:
    - ./templates:/app/templates
  ```
  - Cách này phù hợp dev/test; production thường nên rebuild để artifact nhất quán.

---

**Good luck with deployment! 🚀**