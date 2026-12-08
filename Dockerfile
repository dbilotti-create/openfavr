FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    OPENFAVR_PRODUCTION=1 \
    OPENFAVR_SNAPSHOT_DIR=/app/data/snapshots/2026-q4-r2 \
    OPENFAVR_DEMO_DIR=/app/examples/demo_fleet \
    OPENFAVR_PLAYBOOKS_DIR=/app/playbooks \
    OPENFAVR_PORTAL_DB=/data/state/openfavr_portal.sqlite

WORKDIR /app

RUN groupadd --system openfavr && useradd --system --gid openfavr --create-home openfavr

COPY pyproject.toml README.md alembic.ini ./
COPY src ./src
COPY migrations ./migrations
COPY data/snapshots ./data/snapshots
COPY examples ./examples
COPY playbooks ./playbooks

RUN pip install --no-cache-dir . && \
    mkdir -p /data/state && \
    chown -R openfavr:openfavr /app /data

USER openfavr

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"

CMD ["uvicorn", "openfavr.web:app", "--host", "0.0.0.0", "--port", "8000"]
