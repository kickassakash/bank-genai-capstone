FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TIKTOKEN_CACHE_DIR=/app/.tiktoken
WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
# Bake the o200k_base BPE file into the image so token-based chunking works without network at runtime.
# Non-fatal: if the download fails the service falls back to an approximate tokenizer (reported in logs).
RUN python -c "import tiktoken; tiktoken.get_encoding('o200k_base')" \
    || echo "WARNING: could not pre-fetch the tiktoken o200k_base encoding; runtime will retry or fall back"
COPY app ./app
RUN useradd -u 10001 -r -s /usr/sbin/nologin appuser && chown -R appuser /app
USER appuser
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
