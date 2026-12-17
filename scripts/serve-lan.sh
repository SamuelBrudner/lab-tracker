#!/usr/bin/env sh
set -eu

SCRIPT_DIR=$(dirname "$0")
SCRIPT_DIR=$(CDPATH= cd "$SCRIPT_DIR" && pwd)
REPO_ROOT=$(CDPATH= cd "${SCRIPT_DIR}/.." && pwd)
cd "$REPO_ROOT"
export PYTHONPATH="${REPO_ROOT}/src${PYTHONPATH:+:${PYTHONPATH}}"

HOST="${LAB_TRACKER_HOST:-0.0.0.0}"
PORT="${LAB_TRACKER_PORT:-8000}"
USE_POSTGRES=0
ALLOW_INSECURE_AUTH_DISABLED=0

while [ "$#" -gt 0 ]; do
    case "$1" in
        --use-postgres)
            USE_POSTGRES=1
            ;;
        --host)
            shift
            HOST="$1"
            ;;
        --port)
            shift
            PORT="$1"
            ;;
        --allow-insecure-auth-disabled)
            ALLOW_INSECURE_AUTH_DISABLED=1
            ;;
        -h|--help)
            echo "Usage: scripts/serve-lan.sh [--use-postgres] [--host 0.0.0.0] [--port 8000] [--allow-insecure-auth-disabled]"
            exit 0
            ;;
        *)
            echo "Unknown option: $1" >&2
            exit 2
            ;;
    esac
    shift
done

if [ "$USE_POSTGRES" -eq 1 ]; then
    export LAB_TRACKER_DATABASE_URL="${LAB_TRACKER_DATABASE_URL:-postgresql+psycopg://lab_tracker:lab_tracker@127.0.0.1:5432/lab_tracker}"
fi

PYTHON_BIN="${PYTHON_BIN:-python3}"
if [ -x ".venv/bin/python" ]; then
    PYTHON_BIN=".venv/bin/python"
fi

# Refuse to serve an unauthenticated graph on any non-loopback interface
# (0.0.0.0, ::, a LAN address, or a hostname), using the same rule as
# `lab-tracker serve` so the two launchers cannot drift apart.
case "${LAB_TRACKER_ALLOW_INSECURE_AUTH_DISABLED:-}" in
    1|true|TRUE|yes|YES)
        ALLOW_INSECURE_AUTH_DISABLED=1
        ;;
esac
BIND_EXPOSURE="$("$PYTHON_BIN" - "$HOST" <<'PY'
import sys

from lab_tracker.cli import _is_non_loopback_host
from lab_tracker.config import get_settings

if not _is_non_loopback_host(sys.argv[1]):
    print("loopback")
elif get_settings().is_auth_enabled():
    print("authenticated")
else:
    print("unauthenticated")
PY
)"
if [ "$BIND_EXPOSURE" = "unauthenticated" ] && [ "$ALLOW_INSECURE_AUTH_DISABLED" -ne 1 ]; then
    echo "Refusing to bind Lab Tracker to ${HOST} while authentication is disabled." >&2
    echo "Set LAB_TRACKER_AUTH_ENABLED=true and LAB_TRACKER_AUTH_SECRET_KEY, or pass --allow-insecure-auth-disabled only for a trusted temporary LAN." >&2
    exit 1
fi

URL_HOST="$("$PYTHON_BIN" - "$HOST" <<'PY'
import socket
import sys

host = sys.argv[1]
if host in {"0.0.0.0", "::"}:
    ipv6 = host == "::"
    try:
        with socket.socket(socket.AF_INET6 if ipv6 else socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("2001:4860:4860::8888" if ipv6 else "8.8.8.8", 80))
            host = sock.getsockname()[0]
    except OSError:
        host = "::1" if ipv6 else "127.0.0.1"
print(f"[{host}]" if ":" in host else host)
PY
)"

APP_URL="http://${URL_HOST}:${PORT}/app"
CAPTURE_URL="${APP_URL}/capture"

if [ "$BIND_EXPOSURE" = loopback ] || [ "$URL_HOST" = 127.0.0.1 ] || [ "$URL_HOST" = '[::1]' ]; then
    echo "Lab Tracker local URL: ${APP_URL}"
    echo "Local capture URL: ${CAPTURE_URL}"
else
    echo "Lab Tracker LAN URL: ${APP_URL}"
    echo "Phone capture URL: ${CAPTURE_URL}"
    "$PYTHON_BIN" - "$CAPTURE_URL" <<'PY' || true
import sys

try:
    import segno
except ImportError:
    print("Install the segno Python package to print a QR code.")
    raise SystemExit(0)

segno.make(sys.argv[1]).terminal(compact=True)
PY
fi

"$PYTHON_BIN" -m alembic upgrade head
exec "$PYTHON_BIN" -m uvicorn lab_tracker.asgi:app --host "$HOST" --port "$PORT"
