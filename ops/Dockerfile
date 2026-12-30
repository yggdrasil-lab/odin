FROM python:3.13-slim

WORKDIR /app

RUN groupadd -g 1000 ops \
    && useradd -u 1000 -g 1000 -m -s /bin/sh ops

COPY __init__.py backlog_triage_runner.py briefing_runner.py discord_client.py host_telemetry.py run_job.py topic_watch_runner.py /app/ops/
COPY scripts/ /app/ops/scripts/

RUN chmod -R a+rX /app/ops \
    && chmod +x /app/ops/run_job.py /app/ops/scripts/*.py \
    && chown -R 1000:1000 /app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/app \
    TZ=Pacific/Auckland

USER 1000:1000

CMD ["sleep", "infinity"]
