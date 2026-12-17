#!/usr/bin/env sh
# Install a cron entry that runs Lab Tracker's daily review on a schedule.
#
# This is the one-command setup: it polls /batches/run-due every N minutes so
# that each project fires at its own configured local time. Polling is cheap and
# idempotent -- off-time polls find nothing due.
#
# Usage:
#   scripts/install-daily-review.sh [interval_minutes] [base_url]
#
# Examples:
#   scripts/install-daily-review.sh                 # every 15 min, localhost
#   scripts/install-daily-review.sh 30 https://lab.example.org
#
# For an auth-enabled deployment, prefer a scoped API token:
#   export LAB_TRACKER_API_KEY=lpat_...   # a scope=batch_run_due token
# (issue one via POST /auth/tokens with "scope":"batch_run_due"). It can trigger
# ONLY the due-batch run, so a leaked scheduler token cannot read or write
# anything else. LAB_TRACKER_ADMIN_USER / LAB_TRACKER_ADMIN_PASS still work as a
# fallback.
set -eu

INTERVAL="${1:-15}"
BASE_URL="${2:-http://127.0.0.1:8000}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
TRIGGER="$SCRIPT_DIR/daily-review-run-due.sh"
SCHED="$SCRIPT_DIR/scheduler_install.py"
SECRETS_DIR="$HOME/.config/lab-tracker"
SECRETS_FILE="$SECRETS_DIR/daily-review.secrets.json"
LOG="${LAB_TRACKER_DAILY_REVIEW_LOG:-$HOME/.lab-tracker-daily-review.log}"
TAG="# lab-tracker-daily-review"

PYTHON="$(command -v python3 || command -v python || true)"
if [ -z "$PYTHON" ]; then
    echo "lab-tracker: python3 is required to install the daily review safely." >&2
    exit 1
fi
if ! command -v crontab >/dev/null 2>&1; then
    echo "lab-tracker: crontab not found. Use a different scheduler (see docs/scheduled-daily-review.md)." >&2
    exit 1
fi

chmod +x "$TRIGGER" 2>/dev/null || true

# The installer reads and merges the crontab before changing saved credentials.
# Cron uses its own private file per server, separate from launchd.
umask 077
"$PYTHON" "$SCHED" install-cron \
    --interval "$INTERVAL" --base-url "$BASE_URL" \
    --trigger "$TRIGGER" --secrets-file "$SECRETS_FILE" \
    --log "$LOG" --tag "$TAG"

echo "Next: enable the daily review per project on the Batches page (/app/batches)."
echo "To remove it, use crontab -e to delete the marked job, then remove its secrets file."
