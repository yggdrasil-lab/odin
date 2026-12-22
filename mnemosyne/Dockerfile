FROM python:3.11-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    build-essential \
    && rm -rf /var/lib/apt/lists/*

# Clone the dashboard source
RUN git clone https://github.com/wysie/mnemosyne-dashboard.git .

# Install mnemosyne-memory (dashboard core + streamable-http MCP server)
RUN pip install --no-cache-dir --break-system-packages mnemosyne-memory[embeddings,mcp] sqlite-vec

# Bind sqlite-vec extension into dashboard_core
COPY patch_sqlite_vec.py /app/patch_sqlite_vec.py
RUN python /app/patch_sqlite_vec.py

# Copy standalone Mnemosyne scripts and expose CLI symlinks
COPY scripts/ /app/scripts/
RUN chmod -R a+rX /app/scripts/ \
    && chmod +x /app/scripts/*.py \
    && ln -sf /app/scripts/mnemosyne_associative.py /usr/local/bin/mnemosyne-associative \
    && ln -sf /app/scripts/mnemosyne_temporal_hygiene.py /usr/local/bin/mnemosyne-hygiene-audit \
    && ln -sf /app/scripts/mnemosyne_consolidate_daemon.py /usr/local/bin/mnemosyne-dreaming \
    && ln -sf /app/scripts/mnemosyne_consolidate_daemon.py /usr/local/bin/mnemosyne-consolidate-daemon

# Copy supervisor entrypoint
COPY entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh

# Create non-root runtime user matching /opt/odin/mnemosyne and huginn-gateway
RUN groupadd -g 1000 mnemosyne \
    && useradd -u 1000 -g 1000 -m -s /bin/sh mnemosyne \
    && chown -R 1000:1000 /app

ENV PYTHONUNBUFFERED=1
ENV PYTHONPATH=/app/scripts
ENV HOME=/opt/data
ENV FASTEMBED_CACHE_PATH=/opt/data/cache/fastembed

USER 1000:1000

EXPOSE 8080 8081

CMD ["/app/entrypoint.sh"]
