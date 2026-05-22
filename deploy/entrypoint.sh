#!/bin/sh
# Container entrypoint:
#   1. Wait for the dependencies we need (op-connect HTTP API);
#   2. Start busybox-crond in the background for sync_out;
#   3. Exec the dispatcher in the foreground (PID 1 via tini).

set -eu

if [ -n "${OP_CONNECT_HOST:-}" ]; then
    echo "[entrypoint] waiting for op-connect at $OP_CONNECT_HOST"
    i=0
    until curl -fsS "$OP_CONNECT_HOST/heartbeat" >/dev/null 2>&1; do
        i=$((i+1))
        if [ "$i" -ge 30 ]; then
            echo "[entrypoint] op-connect did not respond in 30s; continuing anyway" >&2
            break
        fi
        sleep 1
    done
fi

mkdir -p "$JAF_DATA_DIR" "$JAF_AGENTS_DIR"

# Cron user must be root inside busybox-crond.
crond -f -L /dev/stderr -c /etc/cron.d &
CROND_PID=$!
echo "[entrypoint] crond started (pid $CROND_PID)"

# Install our crontab where busybox-crond looks.
mkdir -p /etc/cron.d
cp /etc/jaf-crontab /etc/cron.d/root
chmod 600 /etc/cron.d/root

# Trap signals so tini's signal forwarding reaches the Python process.
trap 'kill -TERM $PY_PID 2>/dev/null; wait $PY_PID' TERM INT

python -m jarvis_agent_factory.main &
PY_PID=$!
echo "[entrypoint] dispatcher started (pid $PY_PID)"

wait $PY_PID
RC=$?
kill -TERM $CROND_PID 2>/dev/null || true
exit $RC
