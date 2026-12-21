FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TAXAGENT_STORAGE_DIR=/app/storage

WORKDIR /app

# 先装依赖，利用 Docker 层缓存
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 以非 root 用户运行
RUN addgroup --system app && adduser --system --ingroup app --home /app app

COPY app ./app
COPY skills ./skills
COPY data/fixtures.json data/policies.json ./data/
COPY data/samples ./data/samples
COPY data/intent_classifier.json ./storage/intent_classifier.json

RUN chown -R app:app /app/storage
USER app

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3)"]

# 注意：演示版 SSE 事件总线在进程内、checkpoint 为本地 SQLite，保持单 worker；
# 横向扩容需要把事件总线和 checkpoint 换成共享存储（Redis / Postgres）。
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
