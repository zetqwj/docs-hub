# Pinned linux/amd64-verified index digest (amd64 config Id: sha256:4a68d3169325c47e1bafbb86425220f03fbdff6f079a419e8d39407183288217)
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    API_HOST="" \
    API_PORT=8780 \
    OWNER_UI_HOST=127.0.0.1 \
    OWNER_UI_PORT=8781

RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --create-home --uid 10001 gateway

WORKDIR /app

COPY pyproject.toml /app/pyproject.toml
COPY src /app/src

RUN chown -R gateway:gateway /app

USER gateway

EXPOSE 8780 8781

HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
    CMD ["python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8780/healthz', timeout=2)"]

CMD ["python3", "-m", "docs_gateway.server.main"]
