#!/bin/sh
set -eu
# Temporal 1.32 embeds POSTGRES_PWD inside a YAML double-quoted scalar.
# Keep the stored/PostgreSQL password raw; escape only this template input.
POSTGRES_PWD=$(sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' /run/secrets/temporal_password)
export POSTGRES_PWD
export DYNAMIC_CONFIG_FILE_PATH=/etc/temporal/config/dynamicconfig/docker.yaml
exec /etc/temporal/entrypoint.sh
