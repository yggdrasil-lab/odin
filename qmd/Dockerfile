FROM node:22-bookworm-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        libgomp1 \
    && rm -rf /var/lib/apt/lists/*

RUN npm install -g @tobilu/qmd@2.9.0 \
    && npm cache clean --force \
    && id -u node | grep -qx '1000' \
    && mkdir -p /opt/qmd-defaults /opt/qmd/cache /opt/qmd/config \
    && chown -R 1000:1000 /opt/qmd

COPY index.yml /opt/qmd-defaults/index.yml
COPY entrypoint.sh /usr/local/bin/qmd-entrypoint.sh

RUN chmod 644 /opt/qmd-defaults/index.yml \
    && chmod 755 /usr/local/bin/qmd-entrypoint.sh

ENV QMD_LLAMA_GPU=false \
    XDG_CACHE_HOME=/opt/qmd/cache \
    XDG_CONFIG_HOME=/opt/qmd/config \
    HOME=/opt/qmd \
    TZ=Pacific/Auckland

USER node

ENTRYPOINT ["/usr/local/bin/qmd-entrypoint.sh"]
