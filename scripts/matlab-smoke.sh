#!/usr/bin/env sh
# Run the MATLAB consumer smoke example end-to-end against a disposable Lab
# Tracker server.
#
# The MATLAB client is fail-soft. Check the staged note and compare the
# downloaded PNG and the pointer returned under a smaller preview limit.
set -eu

if ! command -v matlab >/dev/null 2>&1; then
    echo "lab-tracker: matlab runtime not found on PATH — skipping the MATLAB smoke (this is not a failure)."
    echo "  Run this on a machine with a MATLAB license, or follow the manual runbook in docs/lab-tracker-matlab.md."
    echo "LAB_TRACKER_SMOKE_ACTION=skipped"
    exit 0
fi

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
EXAMPLE="$REPO_ROOT/matlab/examples/capture_figure_smoke.m"
PORT="${LAB_TRACKER_SMOKE_PORT:-0}"
PYTHON="${LAB_TRACKER_PYTHON:-$(command -v python3 || command -v python)}"
WORKDIR="$(mktemp -d)"
SERVER_PID=""
cleanup() {
    [ -n "$SERVER_PID" ] && kill "$SERVER_PID" 2>/dev/null || true
    rm -rf "$WORKDIR"
}
trap cleanup EXIT INT TERM

export LAB_TRACKER_SMOKE_DIR="$WORKDIR"
export LAB_TRACKER_CONFIG_DIR="$WORKDIR/config"
export LAB_TRACKER_SESSION_CONTEXT="$WORKDIR/session.json"
export LAB_TRACKER_CAPTURE_OUTBOX=0
unset LAB_TRACKER_SESSION_ID
export NO_PROXY=127.0.0.1 no_proxy=127.0.0.1
export LAB_TRACKER_ENVIRONMENT="local"
export LAB_TRACKER_AUTH_ENABLED="false"
export LAB_TRACKER_DATABASE_URL="sqlite+pysqlite:///$WORKDIR/smoke.db"
export LAB_TRACKER_FILE_STORAGE_PATH="$WORKDIR/file-storage"
export LAB_TRACKER_NOTE_STORAGE_PATH="$WORKDIR/note-storage"

cd "$REPO_ROOT"
"$PYTHON" -m alembic upgrade head >/dev/null

"$PYTHON" -m uvicorn lab_tracker.asgi:app --host 127.0.0.1 --port "$PORT" >"$WORKDIR/server.log" 2>&1 &
SERVER_PID=$!

# Only contact the address announced by this process after a successful bind.
i=0
until grep -q 'Uvicorn running on http://127.0.0.1:' "$WORKDIR/server.log"; do
    i=$((i + 1))
    if [ "$i" -gt 60 ] || ! kill -0 "$SERVER_PID" 2>/dev/null; then
        echo "lab-tracker: server did not become ready; log:" >&2
        cat "$WORKDIR/server.log" >&2
        exit 1
    fi
    sleep 0.5
done
BASE_URL="$(grep -Eo 'http://127[.]0[.]0[.]1:[0-9]+' "$WORKDIR/server.log" | head -n 1)"
curl -fsS "$BASE_URL/health" >/dev/null

# Create a project to capture into (auth is disabled for this ephemeral server).
PROJECT_ID="$(curl -fsS -X POST "$BASE_URL/projects" \
    -H 'Content-Type: application/json' \
    -d '{"name":"MATLAB smoke"}' \
    | "$PYTHON" -c 'import json,sys; print(json.load(sys.stdin)["data"]["project_id"])')"

export LAB_TRACKER_BASE_URL="$BASE_URL"
export LAB_TRACKER_PROJECT_ID="$PROJECT_ID"
export LAB_TRACKER_ACCESS_TOKEN="smoke-noauth"  # ignored by the auth-disabled server

# Run the example and assert the capture succeeded. The MATLAB client is
# fail-soft (a misconfigured capture returns action="skipped"/"failed" rather
# than erroring), so we must inspect result.action explicitly.
export LAB_TRACKER_SMOKE_EXAMPLE="$EXAMPLE"
cat > "$WORKDIR/check_capture.m" <<'MATLAB'
% The server runs in Python. The client must also work on a separate
% machine without Python on PATH or an active MATLAB Python bridge.
setenv('PATH', getenv('LAB_TRACKER_SMOKE_DIR'));
try
    run(getenv('LAB_TRACKER_SMOKE_EXAMPLE'));
catch err
    fprintf(2, 'MATLAB error: %s\n', err.message); exit(1);
end
action = '';
if isstruct(result) && isfield(result, 'action'); action = char(string(result.action)); end
fprintf('LAB_TRACKER_SMOKE_ACTION=%s\n', action);
if ~(strcmp(action, 'imported') || strcmp(action, 'coalesced'));
    fprintf(2, 'MATLAB smoke did not import a figure (action=%s)\n', action); exit(2);
end
fid = fopen(fullfile(getenv('LAB_TRACKER_SMOKE_DIR'), 'note-id'), 'w');
fprintf(fid, '%s', result.note.note_id);
fclose(fid);
limitedPath = fullfile(getenv('LAB_TRACKER_SMOKE_DIR'), 'limited.png');
limited = labtracker.savefig(fig, limitedPath, 'PreviewMaxBytes', 4096);
assert(strcmp(limited.action, 'imported'), 'Limited upload did not create a separate note');
fid = fopen(fullfile(getenv('LAB_TRACKER_SMOKE_DIR'), 'limited-note-id'), 'w');
fprintf(fid, '%s', limited.note.note_id);
fclose(fid);
environment = pyenv;
assert(~strcmp(char(environment.Status), 'Loaded'), 'The client loaded the Python bridge');
MATLAB
matlab -batch "run(fullfile(getenv('LAB_TRACKER_SMOKE_DIR'), 'check_capture.m'))"

"$PYTHON" - <<'PYTHON'
import hashlib
import os
from pathlib import Path
from uuid import UUID

import httpx

workdir = Path(os.environ["LAB_TRACKER_SMOKE_DIR"])
note_id = UUID((workdir / "note-id").read_text().strip())
limited_id = UUID((workdir / "limited-note-id").read_text().strip())
image = (workdir / "lab-tracker-matlab-smoke.png").read_bytes()
limited = (workdir / "limited.png").resolve()
original = limited.read_bytes()
with httpx.Client(base_url=os.environ["LAB_TRACKER_BASE_URL"], trust_env=False) as client:
    note = client.get(f"/notes/{note_id}").raise_for_status().json()["data"]
    saved = client.get(f"/notes/{note_id}/raw").raise_for_status().content
    pointer = client.get(f"/notes/{limited_id}/raw").raise_for_status().content
if note["project_id"] != os.environ["LAB_TRACKER_PROJECT_ID"] or note["status"] != "staged":
    raise SystemExit("MATLAB smoke failed: note has the wrong project or status")
if not image.startswith(b"\x89PNG\r\n\x1a\n") or saved != image:
    raise SystemExit("MATLAB smoke failed: downloaded bytes differ from the saved PNG")
if note["metadata"]["evidence_content_hash"] != hashlib.sha256(image).hexdigest():
    raise SystemExit("MATLAB smoke failed: evidence hash differs from the saved PNG")
if limited_id == note_id or not len(pointer) <= 4096 < len(original):
    raise SystemExit("MATLAB smoke failed: custom preview limit did not produce a short pointer")
for value in (limited.as_uri(), str(len(original)), hashlib.sha256(original).hexdigest()):
    if value.encode() not in pointer:
        raise SystemExit(f"MATLAB smoke failed: pointer is missing {value}")
print("lab-tracker: MATLAB smoke verified the staged project note, PNG bytes and SHA-256.")
print(f"LAB_TRACKER_SMOKE_VERIFIED_NOTE_ID={note_id}")
print(f"LAB_TRACKER_SMOKE_VERIFIED_POINTER_ID={limited_id}")
PYTHON
