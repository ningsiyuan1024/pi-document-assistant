# 文枢后端镜像
FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY pyproject.toml LICENSE ./
COPY app ./app
COPY wenshu ./wenshu
COPY scripts ./scripts
COPY evaluation/manuals ./evaluation/manuals
COPY evaluation/document_chat ./evaluation/document_chat
ARG VECTOR_BACKEND=mongo
RUN if [ "$VECTOR_BACKEND" = "milvus" ]; then pip install --no-cache-dir '.[milvus]'; else pip install --no-cache-dir .; fi

EXPOSE 8000

# 启动：等待依赖就绪后运行
CMD ["sh", "-c", "python -m scripts.wait_for_deps && exec uvicorn app.main:app --host 0.0.0.0 --port 8000"]
