FROM python:3.12-slim AS builder
WORKDIR /app
RUN python -m venv .venv
COPY requirements.txt ./
RUN .venv/bin/pip install --no-cache-dir --require-hashes -r requirements.txt

FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PATH="/app/.venv/bin:$PATH"
WORKDIR /app
RUN useradd --system --uid 10001 --no-create-home agent
COPY --from=builder /app/.venv .venv/
# Only what the app needs. Everything stays owned by root, so the app cannot change its own code.
COPY app app/
COPY config config/
COPY static static/
COPY templates templates/
USER agent
EXPOSE 8000
# One worker: the mailbox checker runs inside the app. The app writes its own request log.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", \
     "--no-access-log", "--no-server-header", "--timeout-graceful-shutdown", "45"]
