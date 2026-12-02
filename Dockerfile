FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
RUN useradd --create-home --uid 10001 app

COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --upgrade pip && pip install .

COPY tenants ./tenants
COPY scripts ./scripts

ENV APP_ENV=production \
    TENANTS_DIR=/app/tenants \
    PORT=8000

USER app
EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=4s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/ready', timeout=3)"

# Several worker processes use all CPUs. Background jobs run in every worker and are safe to
# overlap: messages and alerts are deduplicated by unique keys and the outbox locks rows.
ENV WEB_CONCURRENCY=4
CMD ["sh", "-c", "uvicorn booking_service.app:app --host 0.0.0.0 --port ${PORT} --workers ${WEB_CONCURRENCY} --proxy-headers --forwarded-allow-ips='*'"]
