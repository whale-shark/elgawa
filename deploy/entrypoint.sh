#!/bin/sh
# Container entrypoint supporting both:
#   1) Standalone Docker / Compose: mount config at /config/config.toml
#      (or point ELGAWA_CONFIG at a mounted TOML file).
#   2) HAOS add-on: Supervisor mounts /data and provides /data/options.json.
set -eu

if [ -n "${ELGAWA_CONFIG:-}" ]; then
    python -m elgawa addon-config \
        --config-in "$ELGAWA_CONFIG" --out /data/config.toml
elif [ -f /config/config.toml ]; then
    python -m elgawa addon-config \
        --config-in /config/config.toml --out /data/config.toml
else
    python -m elgawa addon-config \
        --options /data/options.json --out /data/config.toml
fi

# Persist the official manufacturer code table under /data alongside MRA
# (fetched automatically at startup when absent).
if [ -z "${ELGAWA_MFR_XLSX:-}" ]; then
    export ELGAWA_MFR_XLSX=/data/mfr/list_code.xlsx
fi

# exec keeps PID 1 semantics: SIGTERM from Docker/Supervisor reaches the
# bridge directly (clean offline publish within the stop timeout).
exec python -u -m elgawa serve --config /data/config.toml
