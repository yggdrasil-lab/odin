#!/bin/sh
set -eu

: "${XDG_CONFIG_HOME:=/opt/qmd/config}"
: "${XDG_CACHE_HOME:=/opt/qmd/cache}"

mkdir -p "${XDG_CONFIG_HOME}/qmd" "${XDG_CACHE_HOME}"

# Keep collection paths and ignore rules declarative on image updates.
cp /opt/qmd-defaults/index.yml "${XDG_CONFIG_HOME}/qmd/index.yml"

if [ "$#" -gt 0 ]; then
    exec "$@"
fi

trap 'exit 0' TERM INT
sleep infinity &
WAIT_PID=$!
wait "$WAIT_PID"
