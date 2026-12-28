# NIFTY CE/PE Signal Engine - container image.
# Alert-only: the image contains no order-placement code and no secrets.
# Secrets are injected at run time (docker compose env_file), never baked in.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=Asia/Kolkata \
    # Runtime state lives on the /data volume (SQLite store, logs, heartbeat).
    OPERATIONAL_DB_PATH=/data/operational.sqlite3 \
    LOG_DIR=/data/logs

WORKDIR /app

# Dependencies first so code edits do not invalidate the cached layer.
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY main.py config.py pytest.ini ./
COPY broker ./broker
COPY data ./data
COPY features ./features
COPY intelligence ./intelligence
COPY notifications ./notifications
COPY options ./options
COPY risk ./risk
COPY signals ./signals
COPY strategy ./strategy
COPY scripts ./scripts
COPY tests ./tests

# Unprivileged user; /data is created owned by it so a fresh named volume
# inherits writable ownership.
RUN useradd --uid 10001 --no-create-home --home-dir /app --shell /usr/sbin/nologin engine \
    && mkdir -p /data/logs \
    && chown -R engine:engine /data
USER engine
VOLUME ["/data"]

# Healthy only while the main loop keeps refreshing its heartbeat file.
HEALTHCHECK --interval=30s --timeout=5s --start-period=120s --retries=3 \
    CMD ["python", "scripts/healthcheck.py", "90"]

# Exec form so the process receives SIGTERM from `docker stop` and shuts down
# gracefully (stops the feed, flushes and closes the SQLite store).
CMD ["python", "main.py"]
