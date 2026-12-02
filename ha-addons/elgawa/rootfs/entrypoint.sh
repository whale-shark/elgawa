#!/bin/sh
# HAOS add-on entrypoint. The Supervisor mounts its private,
# persistent data dir at /data; options arrive as /data/options.json.
set -eu

python -m elgawa addon-config \
    --options /data/options.json --out /data/config.toml

# Persist the official manufacturer code table under /data alongside MRA
# (fetched automatically at startup when absent).
export ELGAWA_MFR_XLSX=/data/mfr/list_code.xlsx

# exec keeps PID 1 semantics: SIGTERM from the Supervisor reaches the
# bridge directly (clean offline publish within the manifest timeout).
exec python -u -m elgawa serve --config /data/config.toml
