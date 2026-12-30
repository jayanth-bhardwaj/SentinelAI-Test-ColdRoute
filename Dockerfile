FROM python:3.12-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /build

RUN pip install --upgrade pip && pip install uv==0.11.14

COPY pyproject.toml uv.lock README.md ./
COPY src ./src
COPY edge ./edge

RUN uv export --frozen --no-dev --no-emit-project -o requirements.txt && \
    pip install --prefix=/install -r requirements.txt && \
    pip install --prefix=/install --no-deps .

FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/usr/local/bin:$PATH"

RUN groupadd --gid 10001 appuser && \
    useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin appuser && \
    mkdir -p /app /data/edge && \
    chown -R appuser:appuser /app /data

WORKDIR /app

COPY --from=builder /install /usr/local
COPY --chown=appuser:appuser pyproject.toml README.md alembic.ini ./
COPY --chown=appuser:appuser src ./src
COPY --chown=appuser:appuser edge ./edge
COPY --chown=appuser:appuser migrations ./migrations
COPY --chown=appuser:appuser contracts ./contracts
COPY --chown=appuser:appuser fixtures ./fixtures
COPY --chown=appuser:appuser ops/backup_restore.py ./ops/backup_restore.py

USER appuser

STOPSIGNAL SIGTERM

ENTRYPOINT ["python", "-m", "coldroute.cli"]
CMD ["api"]
