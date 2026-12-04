FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    GRID_RAG_HOST=0.0.0.0 \
    GRID_RAG_PORT=8000 \
    GRID_RAG_DATA_DIR=/app/runtime_data

WORKDIR /app

COPY requirements.txt ./
COPY pyproject.toml ./
COPY src ./src
COPY configs ./configs
COPY sample_data ./sample_data
COPY tests ./tests

RUN mkdir -p /app/runtime_data

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=5s --retries=3 \
    CMD ["python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"]

CMD ["python3", "-m", "grid_dispatch_rag", "serve", "--host", "0.0.0.0", "--port", "8000"]
