# Watch Folder Capture

Lab Tracker can watch folders without becoming a file browser, object store, or
experiment tracker. The generic `lt watch` flow records small local JSON events
first, then `lt watch sync` applies those events to the right Lab Tracker sink.

The first sinks are:

- `staged-note`: upload raw evidence files or compact manifest summaries as
  staged notes for normal human review.
- `acquisition-output`: register observed files as outputs of an existing
  acquisition session so the session can later be promoted into a dataset.

The boundary is the same as the rest of retained v1: capture facts and pointers
automatically, leave scientific meaning and graph commits to human review.

## Setup

Create a config in the analysis checkout, instrument workstation folder, or synced
folder you want to scan from:

```bash
lt watch init --project <PROJECT_UUID>
```

This writes `.lab-tracker/watch.json` and creates the default outbox at
`.lab-tracker/outbox/watch/`.

Use `LAB_TRACKER_WATCH_CONFIG` when the config lives outside the current
checkout, and `LAB_TRACKER_WATCH_OUTBOX` when the durable outbox should live
somewhere else.

Minimal config:

```json
{
  "version": 1,
  "project_id": "PROJECT_UUID",
  "outbox": ".lab-tracker/outbox/watch",
  "watches": []
}
```

Configured watches are optional. `lt watch scan --root ...` can scan one folder
without adding it to the config.

Saved relative roots start at the checkout that owns the watch config,
even when you scan from a subdirectory. A one-off `--root` starts at the
current directory. For a configured scan, flags such as `--project` and
`--include` replace saved values for that scan alone. Extra `--exclude`
patterns apply alongside saved exclusions.

A watch root must be a real folder or file, not a symlink to one. A root that
is a symlink is refused with `watch root is a symlink; point the watch at its
target: <target>`; configure the target path instead. Folders above the root
may be symlinks. This keeps someone who can replace the watched file or
folder from pointing the watch at another location, such as `~/.ssh`.

## Raw Evidence Folder

Use `staged-note` when files in a folder should become staged evidence notes:

```bash
lt watch scan \
  --mode files \
  --sink staged-note \
  --root ./lab-inbox \
  --include "*.md" \
  --include "*.pdf"

lt watch sync
```

Use `lt watch sync --dry-run` to check the queue without uploading or moving
files. It reports unreadable events and leaves them in place.

Each file event records the absolute file URI, root-relative external ID,
content hash, size, and observed mtime. Sync refuses to upload a file if it
changed after the scan; rescan the folder to capture the new version. Sync
reads the file once and uploads exactly the bytes it checked against the
scan. A symlink that replaced the scanned file, or anything that is not a
regular file (a device, FIFO, or directory), is refused without being read
and the event is marked `stale`. A file with more than one hard link is
refused the same way, because a hard link in the watched folder can name a
file stored elsewhere; copy such a file into the folder instead. A
`staged-note` scan reports a file larger than the 100 MiB upload limit as a
scan error without hashing it.

Instrument files also carry facts from their headers. FCS, OME-TIFF, and NWB
(with `h5py`) files get `format_kind`, `format_acquired_at` (ISO-8601 UTC),
and other `format_*` keys in the staged note's metadata. The sniffer reads
at most 2 MiB of each file. A malformed header only adds
`format_sniff_error` and never fails the scan. Set
`LAB_TRACKER_WATCH_FORMAT_SNIFF=0` to turn this off. See
[decoded-labels-and-file-headers.md](decoded-labels-and-file-headers.md) for
the fields and the timezone rule for header clocks that have no UTC offset.

`lt import-folder` remains supported for one-shot folder import. It now shares
the same file discovery rules as `lt watch`: symlinked files are skipped, hidden
paths are ignored, and include/exclude globs are matched against both the
relative path and filename. `lt watch` also hashes each file through a path
with no symlink at or below the watched root, so a file, folder, or the root
itself replaced by a symlink between discovery and hashing is reported as a
scan error, not captured. On Windows, which has no `openat`, each path
component is checked for symlinks and junctions before the open and the
opened path is checked again afterwards. This narrows the swap race but does
not fully close it.

## Acquisition Session Output Folder

Use `acquisition-output` when an instrument writes files that should be
registered against an existing session:

```bash
lt watch scan \
  --mode files \
  --sink acquisition-output \
  --root D:/rig2/session-001 \
  --session <SESSION_UUID>

lt watch sync
```

Sync calls the existing session-output API with the root-relative path, SHA-256
checksum, and size. The `output_id` in sync results and `lt watch status`
identifies each registered file within the session. Sync does not create notes,
commit datasets, or choose a question. Dataset promotion still happens through
the retained session workflow.

## Manifest-Producing Workflows

Use `manifest` mode when a workflow can write a compact JSON summary alongside
its outputs. The default manifest filename is `lab-tracker-evidence.json`.

Example manifest:

```json
{
  "capture_id": "run-001",
  "capture_kind": "analysis_evidence",
  "sink": "staged-note",
  "summary": "Decoded stimulus identity from held-out trials.",
  "metrics": {
    "heldout_accuracy": 0.91
  },
  "artifacts": [
    {
      "uri": "file:///scratch/snb6/run-001/summary.png",
      "kind": "figure",
      "title": "Held-out decoding summary",
      "summary": "Accuracy by stimulus condition."
    }
  ]
}
```

Scan and sync:

```bash
lt watch scan --mode manifest --root /scratch/snb6/project-runs
lt watch sync --request-draft
```

A manifest describes its outputs; it does not choose what leaves the machine
or where it goes:

- Sync uploads the note rendered from the manifest, never a local file the
  manifest names. File-identity keys in its `source` (`path`, `root`,
  `root_uri`, `relative_path`, `content_hash`, `size_bytes`, `mtime`) are
  dropped at scan time; artifact URIs stay pointers.
- The project comes from `--project`, the watch entry, or the checkout's
  binding. A `project_id` in the manifest is ignored.
- Manifest watches stage notes only. Register session outputs with
  `--mode files --sink acquisition-output`.
- Lab Tracker ignores a manifest's `payload.request_draft` and masks
  recognized credentials in its log excerpt. Both rules apply on retry.
  It also cleans artifact URLs. Extra fields cannot replace the recorded
  project or workflow status.
- The workflow's `status` goes into `watch_manifest_status` metadata.
  A value such as `committed` still produces a staged note. This also
  applies to pending events queued by older clients.
- By default two identical manifests from different source paths each
  have their own note, even when both folders have the same name.
- Symlinked manifests are skipped, as symlinked files are in `files` mode.
  A manifest is opened below the watch root without following any symlink,
  so a manifest or folder swapped for a link after the scan listed it is
  reported as a scan error.
- A manifest larger than 8 MiB is refused before it is read.
- An event an older client queued from a manifest with
  `--sink acquisition-output` is marked `stale` at sync. Rescan with
  `--mode files --sink acquisition-output`.

`--request-draft` only applies to `staged-note` events. It asks the existing
analysis graph draft endpoint to propose human-reviewed graph changes for the
staged note; it never commits analyses, claims, visualizations, or question
links.

The question, session, and dataset ids declared for a scan (flags, a
configured watch entry, or a manifest) are attached to the staged note as
targets and labelled `declared_target_source=explicit`; `lt watch` has no
default question, so every declared id is a per-capture choice. A stale id
fails the sync loudly instead of landing as metadata only.

## Sessions From Folder Names

A capture that already names its session needs no linking in review. The
watcher attaches a session to a file in three ways, in this order:

1. `lt watch add --session <uuid-or-link-code>` on the watch entry. The
   Python helper `watch.add_watch` also accepts a link code for manifests.
2. An `LT-`-prefixed session link code in the watched root's name or in the
   file's path under it. The app shows and copies each session's link code as
   `LT-<code>` (the code itself is 26 characters), so naming an acquisition
   folder `session001_LT-<code>` claims everything saved inside it. Only the
   `LT-` form counts, and only a code exactly as the server prints it: any 26
   letters decode to some id, so
   an unprefixed long folder name never claims a session.
3. The checkout's active session, set with `lt session use <uuid-or-link-code>`
   (or the `LAB_TRACKER_SESSION_ID` environment variable). `lt session use`
   looks the session up on the server and records its project; it fails
   (exit status 1) when the session does not exist or the server cannot be
   reached, so a typo is never recorded. The checkout session targets only
   captures filed into that project; any other capture keeps the id as plain
   metadata (`watch_session_id` or `capture_session_id`). A context written
   by an older client without its project targets nothing and prints a hint
   to rerun `lt session use`. It expires after twelve hours by default
   (`--hours`), so a stale session never keeps claiming next week's
   captures. `lt session status` shows it and `lt session clear` ends it
   early.

The resolved session becomes a note target on the staged note, and the
`watch_session_source` metadata (`config`, `path`, or `active`) says which
rule matched. The first two rules are per-capture choices and keep
`declared_target_source=explicit`; a session taken from the checkout context
is labelled `config_default`, the same weaker label a tool-wide default
question gets, so a reviewer can tell a named folder from a lingering
context. Figure saves made from the same checkout carry the active session
the same way.

## Offline Figure Queue

Figure saves that cannot reach the server (`lab_tracker_client.savefig`,
`capture_figures`, the autotrack hook, `lt capture file`, the R autotrack
hooks, or the MATLAB `labtracker.savefig`) are queued into this same watch
outbox instead of being dropped, under the same capture id and project a live
save would use, and drain with the next `lt watch run`, `lt watch sync`, or `lt outbox
sync` (see [repo-report-capture.md](repo-report-capture.md) for the
all-adapter drain). Set `LAB_TRACKER_CAPTURE_OUTBOX=0` to disable the queue.
Inline displays use the same size limit offline as online. If an image is
too large, the queue keeps a bounded preview or pointer and the original
hash. The queue stores display and preview bytes in `blobs/`. You can
delete those files once `lt outbox status` shows the events synced.
An edit to a committed image arrives as a separate staged revision.
If a newer save already reached the server, retrying an older save leaves
the latest figure's hash in place.

If you intentionally save the original image again while offline, the
next sync records that new save and clears the warning about stale bytes.

The same outbox holds the daily notebook pages the Jupyter save hook writes
([notebook-and-script-capture.md](notebook-and-script-capture.md)). Each page
carries the reserved `payload.deliver_after` time (its local day's end); a
sync leaves such an event pending, reported as skipped with reason `not_due`,
until that time has passed.

MATLAB writes the event itself (see [lab-tracker-matlab.md](lab-tracker-matlab.md));
its events carry no `mtime`, so the sync checks their content hash and size
alone before uploading.

## Capturing One Saved File From Any Runtime

`lt capture file PATH` runs the same fail-soft capture as `savefig` on a file
that is already on disk, so any runtime or pipeline step can shell out to it:

```bash
lt capture file results/summary.png --metadata stage=final
lt capture file out/fit.pdf --require-bound --metadata capture_language=julia
lt capture file table.csv --kind table --logical-id results/table --project PROJECT_UUID
```

- stdout is the capture result as JSON (`action`, `path`, `client_capture_id`,
  `evidence_content_hash`, `metadata`, `note_id` when stored, `queued_event`
  when queued, `reason`, `errors`) plus `notices`, the stderr lines the
  capture printed, so a caller that discards stderr can still show them;
- the exit status is 0 for every capture outcome (`imported`, `coalesced`,
  `queued`, `skipped`, `failed`) and nonzero only for a usage error, so a
  capture never fails the step that called it;
- `--require-bound` applies autotrack's rule: the file is captured only when
  its project comes from `--project`, `LAB_TRACKER_PROJECT_ID`, or the
  checkout's `lt_ids.json`; otherwise nothing is sent or queued and the result
  is `skipped` with reason `project_unbound`;
- `--metadata KEY=VALUE` (repeatable) adds scalar note metadata; `true`,
  `false`, and numbers that print back unchanged are typed, anything else is
  a string;
- `--output PATH` also writes the result JSON to `PATH` atomically. Use a
  different file from the input. The command refuses to overwrite the
  source, even when capture is skipped.

Each invocation is a new process, so the circuit breaker that spares a
Python session repeated connect timeouts lasts for one file only: with the
server down, each call waits at most one clamped connect timeout (2.5 s)
before queueing.

A figure save goes to the project named by, in order: the `project_id`
argument, `LAB_TRACKER_PROJECT_ID`, the saved file's checkout binding
(`lt_ids.json`), the checkout's watch config, and only then the client's or
login profile's default project. The autotrack hook fires in every directory,
so it captures only when the project comes from one of the first three; any
other save is skipped, and nothing is sent or queued. A stderr notice names
each unbound checkout root (or, outside a repository, the save's directory)
once per process.
`lt setup schedule --request-draft` adds `--request-draft` to the scheduled
run so newly synced captures also ask for a graph draft; on macOS the
schedule is a launchd agent under `~/Library/LaunchAgents`, Windows uses Task
Scheduler, and other systems a managed crontab line.

When switching from cron to launchd, setup checks that it can read the
existing jobs. If cron refuses to remove the old job, setup rolls back the
new agent. If macOS refuses to unload an agent, setup keeps its file so
you can retry.

Cron starts counting minutes again at each hour. Use `--interval-minutes`
with 1, 2, 3, 4, 5, 6, 10, 12, 15, 20 or 30 for even spacing. Setup refuses
other cron intervals. Watch paths may include spaces and dollar signs.
Cron gives percent signs and line breaks a special meaning, so setup rejects
those paths before changing any jobs.

## Configured Watches

You can edit `.lab-tracker/watch.json` to scan repeatable roots:

```json
{
  "version": 1,
  "project_id": "PROJECT_UUID",
  "outbox": ".lab-tracker/outbox/watch",
  "watches": [
    {
      "name": "analysis-manifests",
      "mode": "manifest",
      "root": "/scratch/snb6/project-runs",
      "pattern": "lab-tracker-evidence.json",
      "sink": "staged-note",
      "tags": ["hpc"]
    },
    {
      "name": "rig2-session",
      "mode": "files",
      "root": "D:/rig2/session-001",
      "sink": "acquisition-output",
      "session_id": "SESSION_UUID"
    }
  ]
}
```

Then run:

```bash
lt watch scan
lt watch status
lt watch sync
```

Each project watching the same file gets its own staged note. To work through
a backlog in batches, use `lt watch run --limit 10`. The scan skips unchanged
captures when counting the ten new or restored items. Sync has its own limit
of ten attempts shared by the watch, repo and HPC queues. The same shared
limit applies to `lt outbox sync --limit 10`. Queues take turns going first.
Each queue tries pending uploads before retrying failures. An unreadable file or
malformed manifest appears in the top-level `errors` list with its watch and
source path. The other files can still sync.
The command exits with an error unless you chose `--fail-silent`.

## Files a Coding Agent Writes

`lt watch touch <path>` (or an agent's `PostToolUse` hook payload on stdin)
queues just that file when a configured watch would capture it, with the same
event identity a scan gives it, then syncs best-effort; any other path returns
at once without scanning or network. The opt-in `lt setup agent-hooks` wires it
to Claude Code's `Write`/`Edit`/`MultiEdit`/`NotebookEdit` tools, so watched
folders fill as the agent writes instead of at the next scheduled run. Only the
checkout's own `.lab-tracker/watch.json` is consulted, relative roots are
anchored at the checkout, and a staged-note watch needs a declared project
(watch config, `lt_ids.json`, or `LAB_TRACKER_PROJECT_ID`). See
[agent session capture](agent-session-capture.md).

## HPC Adapter

`lt hpc` is still the recommended interface for Slurm workflows because it
knows how to capture scheduler facts, job IDs, git state, log excerpts, and run
lifecycle events. Its watch-folder mode remains compatible with
`lab-tracker-hpc-run.json`.

Use generic `lt watch` for non-HPC folders and manifest-producing tools. Use
`lt hpc` when the source of the evidence is a scheduler run.

## Troubleshooting

- `Watch config not found`: run `lt watch init`, pass `--config`, or set
  `LAB_TRACKER_WATCH_CONFIG`.
- `watch root is a symlink; point the watch at its target`: the configured
  root (a folder or a single file) is a symlink. Edit the watch or the
  `--root` flag to name the target path the message prints.
- `permission denied reading watched file`: the scan could not open the file
  or the folder holding it. Fix the permissions; the file is not captured.
- `watched file has other hard links`: sync refuses to upload a file that is
  hard-linked elsewhere. Copy it into the watched folder and rescan.
- `watched file is missing, not a regular file, or still changing`: the file
  was deleted, replaced by a symlink or special file, or was still being
  written at sync. The event is marked `stale`; rescan once the file is
  complete.
- `watched file changed since scan`: the file was modified before sync. Run
  `lt watch scan` again to capture the new checksum. The event is marked
  `stale`, which is terminal: later syncs skip it without spending `--limit`,
  so pending captures are never starved. The next scan (`lt watch run` scans
  first) captures changed content as a new event, or re-arms the stale event
  as `pending` when the file again matches its original content hash.
- `session_id must not be empty`: `acquisition-output` events need
  `--session <SESSION_UUID>` or a configured `session_id`.
- Sync fails but events remain local: fix connectivity/authentication and rerun
  `lt watch sync`; failed events are retryable.
- Large outputs should not be uploaded as raw files: write a manifest with
  artifact pointers instead of scanning the result directory in `files` mode.
