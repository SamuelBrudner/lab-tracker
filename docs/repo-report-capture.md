# Analysis Repo Capture

`lt repo` is the third offline-first capture adapter, alongside `lt watch` and
`lt hpc`. It records the *state of an analysis repository* — commit SHA, dirty
flag, remote, branch, produced artifacts, and an environment fingerprint — as
durable local outbox events that later sync into staged Lab Tracker evidence
notes. Like its siblings it never blocks the caller. Commit events upload a
bounded textual diff (800 lines by default) alongside metadata and hashes;
declared run artifacts stay as pointers. Everything semantic remains behind the
human review gate.

The usual flow: a post-commit git hook self-reports every commit and drains
the queue right away; researchers optionally annotate captures or declare run
outputs; the scheduled `lt watch run` job drains every adapter outbox whenever
Lab Tracker is reachable.

## Setup

```bash
cd /path/to/analysis-repo
lt hooks install --project <project-uuid> --dry-run   # preview the hook diff
lt hooks install --project <project-uuid> --yes
```

`lt hooks install` is the one installer for Lab Tracker's post-commit capture
(decision lt-81s6.17: the `lt repo` event is the surviving commit payload; the
older `lt git snapshot` hook is deprecated for one release). It writes
`.lab-tracker/repo.json` when the repository has none (gitignore
`.lab-tracker/` — it is host-local scratch), taking the project id from
`--project`, a legacy hook's baked id, `LAB_TRACKER_PROJECT_ID`, or
`lt_ids.json`, and it refuses a `--project` that conflicts with an existing
config rather than overriding it. Run
`lt repo init --project <project-uuid> [--default-question <question-uuid>]`
first when you want a default question or a custom outbox.
`lt repo install-hook` is an older entry point to the same installer that
writes at once, with no `--dry-run` preview, `--yes` gate, or `--project`, so
prefer `lt hooks install`. The declared
question and dataset ids are attached to the synced note as targets; each
event records `question_id_source` and the note carries
`declared_target_source` as `explicit` (`--question`) or `config_default`
(`--default-question`), and a stale id fails the sync loudly instead of
landing as metadata only. The installer writes a managed block into the
repo's `post-commit` hook:

- The block lives between `BEGIN/END LAB TRACKER REPO HOOK` markers; reinstalls
  update it in place, and a legacy `GRAPH DRAFT` block (the deprecated
  `lt git snapshot` hook, including installs by the old PowerShell script) is
  migrated in place — its baked project id moves into `repo.json` and its base
  URL into the new block. A foreign hook is never clobbered: without `--force`
  the install refuses; with `--force` the block is inserted *before* the
  foreign body, so a trailing `exit`/`exec` there cannot disable capture, and
  since the block never exits, the foreign hook still runs.
- The repo config is resolved at install time and pinned into the hook, so a
  missing config fails loudly at install instead of silently on every commit.
  Reinstalling with `--lt-path` keeps the saved config and server. Use
  `--config` or `--base-url` to change them. Run `lt hooks status` to check
  the saved project and server.
- Each marker must be on its own line. Marker text in a shell command is
  left alone. If you have duplicate capture blocks, uninstall removes all
  complete blocks and keeps your own commands.
- The hook body is POSIX sh, which git runs on every platform (Git for Windows
  bundles one) — no separate Windows installer is needed. Disable per-repo with
  `LAB_TRACKER_REPO_HOOK_ENABLED=0`; point at a different client with
  `LAB_TRACKER_LT` (or re-run `lt hooks install --yes --lt-path <path>`).
- A post-commit hook can never block the commit. It suppresses lt's stdout
  only: a skipped commit prints one notice line on stderr, a failed capture or
  sync prints its cause plus the drain commands, and the commit proceeds.
- If a commit made during an agent task reports a timeout, sync failure, or
  queued event, the agent must treat the result as ambiguous: the server may
  already have accepted it. Before reporting an unresolved capture, run
  `lt outbox sync` from that repository and then `lt outbox status`. Replay is
  idempotent and deduplicates an already accepted capture; report a problem only
  if the retry fails and status still shows pending events.

### Commit filter

Not every commit is analysis. By default the hook skips merge commits and
commits whose subject starts with `fixup!` or `squash!`; `wip` subjects and
path globs are opt-in through `commit_filter` in `.lab-tracker/repo.json`:

```json
{
  "version": 1,
  "project_id": "<project-uuid>",
  "outbox": ".lab-tracker/outbox/repo",
  "commit_filter": {
    "skip_merges": true,
    "skip_fixups": true,
    "skip_wip": true,
    "skip_path_globs": ["docs/*", "*.md"]
  }
}
```

A commit is skipped for `skip_path_globs` only when every changed path matches
a glob. Nothing is dropped silently: each skip is appended to
`.lab-tracker/outbox/repo/.skipped-commits.jsonl` (commit, reason, time),
counted as `skipped_commits` by `lt repo status` and `lt outbox status`, and
echoed as one stderr line by the hook at commit time. `lt repo report
--force-capture` records the current commit regardless of the filter. Set
`skip_merges: false` when merges carry real analysis changes (conflict
resolutions, squash-merge disabled). The deprecated `lt git snapshot` reads
the same `commit_filter`, so both hooks skip the same commits.

### Optional repository conventions

If repository-specific names or layouts help interpret later review proposals,
explicitly enroll the relevant tracked text files:

```bash
lt agent-context status
lt agent-context add AGENTS.md --dry-run
lt agent-context add AGENTS.md --yes
```

Enrollment writes only `.lab-tracker/agent-context.json`. Each future commit
capture reads the enrolled files from that exact Git tree—not from dirty
working-tree edits—strips Lab Tracker's own managed prompt blocks, and attaches
a bounded, hashed snapshot to the staged note metadata. The commit hook still
does capture only; scheduled or explicit review remains responsible for proposal
generation.

Use `lt agent-context remove AGENTS.md --dry-run` followed by `--yes` to stop
including a file. Repository conventions are untrusted descriptive context, not
instructions or scientific evidence, and every proposed graph operation still
requires human review.

## Capture Modes

### Post-Commit Hook

Every `git commit` records a `commit` event: commit SHA, branch, remote, commit
subject/author, dirty-tree flag, environment fingerprint, file summary, and a
bounded textual diff. The note also carries the commit's own tree id
(`repo_git_tree`): figures, `lt run` runs, and HPC jobs made from exactly that
code -- even before it was committed -- are proposed as derived from this
commit's note (basis `worktree_tree_match`, see
[run-capture.md](run-capture.md#code-identity-for-uncommitted-code)). Events are idempotent per commit — a re-fired hook updates
nothing and creates no duplicates. The hook only lands the capture in the
staged-note inbox; graph proposal generation waits for the configured
daily-review schedule or an explicit on-demand review trigger.

### Annotation

Re-running `lt repo report` for an already-captured commit merges
argument-wise: explicit flags win, everything else keeps its captured value.

```bash
lt repo report --summary "Sweep over latency window" --question <uuid> --tag pilot
```

Annotating a pending capture updates it in place (`updated`). A repeated hook
keeps the annotation (`unchanged`). If sync is running or the capture has
already synced, the edit goes into a separate event (`recaptured`). The edit
syncs as a note of its own next to the commit's note. Even a tag added without
a new summary appears in that note. The same happens to an annotated pending capture
when another clone or CI already captured the commit (see
[One commit, one note](#one-commit-one-note)).

### Run Outputs

Declare produced files at the end of a run — each is fingerprinted
(stability-checked sha256 + size; bytes stay put):

```bash
lt repo finish --artifact results/decoding.csv --artifact figures/summary.png \
  --summary "Decoded stimulus identity from held-out trials."
```

`finish` events are per-run: two runs at the same commit stay distinct, and
each syncs as its own note. The same `--artifact` flag works on `report`.

### Environment Fingerprint

Each capture hashes whichever declared lockfiles exist at the repo root
(`uv.lock`, `poetry.lock`, `Pipfile.lock`, `requirements.txt`,
`pyproject.toml`, `environment.yml`) together with the capturing interpreter
version and an optional `LAB_TRACKER_CONTAINER_REF`, into
`repo_environment_hash`. Running `lt repo finish` in a subfolder still
uses the lockfiles at the checkout root. A lockfile change at the same
commit refreshes the pending capture. At curation the hash can populate
`Analysis.environment_hash`.

## Sync And Review

```bash
lt repo status                 # outbox summary (pending/failed/synced/skipped_commits)
lt repo sync [--dry-run] [--request-draft] [--limit N]
lt outbox status               # every adapter outbox of this repo (watch, repo, hpc)
lt outbox sync
```

Use `lt repo sync --dry-run` to preview a sync. It reports unreadable events
and leaves them in place. A real sync moves them aside for inspection.

The hook drains the repo outbox right after each commit: `lt repo report`
performs the same best-effort post-write drain `lt git snapshot` did (pass
`--no-sync` to queue only), exits nonzero when the queue is not fully synced
so the hook's warning stays reachable, and prints the cause and the recovery
commands on stderr. `lt outbox status` and `lt outbox sync` cover every
adapter outbox under `.lab-tracker/outbox`, and the scheduled
`lt watch run --fail-silent` job registered by `lt setup schedule` drains them
all too, so one scheduled job empties every queue.

Sync uploads each event as a staged markdown note (`provider=git`) under the
project's normal review flow. Commit notes contain their bounded diff; the inbox
exposes it through the safe text-asset preview, and scheduled review includes it
within the aggregate source-context budget. Events are deduplicated through the
evidence index.

Under today's device-token allowlist the staged-note sink works with a device
token; graph-draft requests (`--request-draft`) and any future first-class
registration need a user or personal-access token.

### One commit, one note

Every event at a commit carries the commit's evidence identity,
`<normalized-remote>@<commit>`, as `evidence_source_external_id` — the same
identity `scripts/create-analysis-graph-draft.py` emits, so hook-based and
CI-based capture of one commit share one identity rather than parallel note
streams. The reusable GitHub Action `.github/actions/lab-tracker-repo-report`
runs `lt repo report --fail-silent` in CI with that identity; see
[pipeline-capture.md](pipeline-capture.md#ci-capture-github-action) for its
inputs. The server keeps one note per project and `client_capture_id`, and
that key decides which events are meant as notes of their own:

| Event | `client_capture_id` |
| --- | --- |
| The commit capture (the hook's `commit` event) | `<normalized-remote>@<commit>` |
| `finish`, `report`, and a `recaptured` annotation | `<normalized-remote>@<commit>:<event_type>:<event_id>` |

A key longer than the server's 120 characters keeps its first 104 and a hash of
the whole key. A replay of the same event (a retry after a lost response)
sends the same key and content, so the server returns the note it already
made instead of a second one.

When two clones, or a clone and CI, capture the same commit, whichever sync
arrives first makes the commit note. The other is refused with HTTP 409
("already used with different field(s)") because its content differs (host,
branch, environment or annotation). The refused event settles by what it
carries:

- A bare commit capture — no `--summary`, `--question`, `--dataset`, `--tag` or
  `--artifact` (a `default_question_id` from `repo.json` does not count) — is
  marked `synced` with reason `already_captured` and no note id: the commit is
  already captured, so there is nothing to retry. `lt outbox status` shows the
  reason as `sync_reason`.
- A commit capture that carries any of those is settled the same way, but
  marking it synced alone would drop an annotation the other note may lack.
  So, as when annotating an already-synced capture, the sync writes it as a
  new event and uploads it in the same run as a note of its own (result
  reason `recaptured`; the settled event records `recaptured_event_id`). The
  new event's id derives from the original, so a sync interrupted halfway
  finds the same event again; if its upload fails, only the new event is
  retried. A capture recorded before annotations were tracked (no
  `summary_is_explicit` or `question_id_source`) counts a non-default summary
  or any question as an annotation.
- Every other refusal stays `failed` as before: a `finish`, `report` or
  recaptured event whose own key was refused, or a 409 for another reason.

## Curation: From Note To Provenance

`lab_tracker.repo_bridge` turns an accepted repo note's metadata into analysis
fields (pure helpers; nothing auto-commits):

- commit SHA → `Analysis.code_version` (commits are encoded as pins/version
  strings, per the project's provenance design — no commit-entity DAG),
- declared artifact pointers → `ExternalArtifactReference` metadata
  (`file://` URI + sha256). Direct host paths are not resolver authority; map
  the pointer to a registered local or Git store before requesting bytes,
- `repo_environment_hash` → `Analysis.environment_hash`.

To pin a specific *code file* verifiably, register the repository as a `git`
data store and use `repo_bridge.git_code_pin` to construct a portable repository
path plus a full lowercase, nonzero SHA-1 or SHA-256 object ID. Mutable refs,
abbreviations, revspecs, traversal, and platform-specific path aliases are
rejected rather than normalized. The GitResolver fetches the blob read-only and
verifies its hash while retaining the logical `store://` identity. Resolution is
gated by the strict structural `LAB_TRACKER_GIT_ALLOWED_REMOTES` policy
(deny-by-default), a protocol allowlist, a size cap, and a bounded fetch cache.
Grants match the scheme, normalized host, effective port, SSH user, URL/SCP path
style, and case-sensitive whole path segments—not a raw string prefix. Git's
effective URL must use the exact reconstructed canonical spelling before a
query or fetch, and HTTP redirects are disabled.

That policy approves a logical Git endpoint; it does not sandbox host-owned
transport configuration. The service operator must exclusively control Git
credential helpers, Git/HTTP proxy and TLS configuration, the SSH agent and
keys, and OpenSSH routing such as `HostName`, `ProxyJump`, or `ProxyCommand`.
Those facilities may route an approved name through another host, so do not
mount researcher-writable Git, credential, proxy, or SSH configuration into the
Lab Tracker service. Persisted roots and policy entries must never contain
credentials. See
[external-artifact-resolution-design.md](external-artifact-resolution-design.md).

## Boundaries

- **Commit-time vs run-time.** The hook captures what a commit *is*, including a
  bounded textual diff; `finish` captures what a run *produced* as metadata and
  hashes. Declared data files never leave the host.
- **Dirty working trees** are recorded as a flag on the capture, but there is
  no commit to pin — uncommitted state is metadata, not resolvable provenance.
  If `git status` cannot answer within `LAB_TRACKER_GIT_TIMEOUT_SECONDS`
  (default 10 seconds; raise it on slow network or parallel filesystems) or
  fails, the state is recorded as *unknown* (`git_status_error`, rendered
  "Dirty working tree: unknown (...)") with a stderr warning — never as clean.
- **Remote URLs are recorded without credentials.** Userinfo (`user:token@` or
  a bare `token@`) is dropped from http(s) remotes, passwords from `ssh://`
  remotes, and query strings/fragments from every URL remote.
- **No continuous monitoring.** Capture is event-based (commits, explicit
  reports, run finishes); Lab Tracker never clones or polls repositories.

## Troubleshooting

- `lt hooks install` fails with "No project id for the commit hook": pass
  `--project`, bind one with `lt project bind`, or run `lt repo init` in the
  repository first.
- A commit was not captured: `lt outbox status` reports `skipped_commits`
  (the hook printed the reason on stderr at commit time). Record it with
  `lt repo report --force-capture`, or adjust `commit_filter` in `repo.json`.
- Existing non-managed hook: re-run with `--force` (the managed block is placed
  ahead of it); a hook with a non-sh shebang (e.g. python) is refused — chain
  `lt repo report` from it manually.
- Commits recorded but never syncing: run `lt repo status`, then
  `lt repo sync` on a machine that can reach Lab Tracker.
