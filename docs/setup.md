# Install and Run Lab Tracker

This is the full local setup guide: prerequisites, install, running the API,
the frontend build, database migrations, first-admin setup, and validation. It
is for the lab member or IT contact who installs software. Bench scientists who
just need to *use* an instance their lab already runs do not need this page —
open the link your admin gave you and sign in.

The supported runtime surface is defined in
[`retained-v1-surface.md`](retained-v1-surface.md); if it and this guide
disagree, the retained-surface document wins.

Once the server runs, the [capture guide](capture-guide.md) shows how to wire
each way your lab works (phone and bench, notebooks and scripts, runs and
pipelines, watch folders, coding agents, and server channels) into it.

## Contents

- [Prerequisites and install](#prerequisites-and-install)
- [Run the API](#run-the-api)
- [Multi-client Postgres runtime](#multi-client-postgres-runtime)
- [Serve on a LAN or VPN](#serve-on-a-lan-or-vpn)
- [Frontend build](#frontend-build)
- [Database migrations](#database-migrations)
- [First-admin setup](#first-admin-setup)
- [Validation](#validation)
- [Related docs](#related-docs)

## Prerequisites and install

### With uv (recommended)

```bash
uv sync --frozen --extra test --extra lint
source .venv/bin/activate
```

`uv sync --frozen` creates `.venv` and installs the exact dependency versions
recorded in `uv.lock`, so a new upstream release cannot change your install.
Install `uv` first if needed (for example: `brew install uv` or `pipx install uv`).

### With pip and venv (fallback)

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[test,lint]"
```

pip resolves the version ranges in `pyproject.toml` rather than the tested
versions in `uv.lock`. Commands below use `uv run`. If you used pip/venv
instead, drop the `uv run` prefix.

The `[test,lint]` extras pull in the backend test and lint tooling. To capture
Matplotlib figures with the Python client (`lab_tracker_client.savefig`,
`capture_figures`), also install the `figure` extra, which adds `matplotlib`
and `pillow`:

```bash
uv sync --frozen --extra test --extra lint --extra figure
```

Windows fresh-clone notes, including Beads/Dolt setup, are in
[`windows-fresh-clone.md`](windows-fresh-clone.md).

## Run the API

### Preferred local launcher

```bash
lab-tracker serve
```

That command runs `alembic upgrade head`, opens `http://127.0.0.1:8000/app`,
and starts the server. When the configured database is file-backed SQLite, it
first writes a migration-safety snapshot to `LAB_TRACKER_BACKUP_PATH`
(`~/.lab-tracker/backups` by default).

### Double-click launchers

Double-click launchers are available in `deploy/launchers/` for macOS and Windows:

- macOS: `Start Lab Tracker.command`
- Windows: `Start Lab Tracker.bat`

macOS launcher notes:

- Install `uv` before using `Start Lab Tracker.command`:
  `curl -LsSf https://astral.sh/uv/install.sh | sh`
- If macOS Gatekeeper blocks the downloaded `.command` file the first time,
  right-click `Start Lab Tracker.command`, choose `Open`, then confirm `Open`.
  After that, normal double-clicking works.

The launcher path is also covered in
[`deployment-options.md`](deployment-options.md).

### Developer fallback

```bash
uv run uvicorn lab_tracker.asgi:app --reload
```

### Verify it is running

Health check:

```bash
curl http://127.0.0.1:8000/health
```

Then open the app at `http://127.0.0.1:8000/app`.

### Seed demo data

To populate the configured database with a local-development demo project:

```bash
lab-tracker seed-demo
```

It runs migrations first (skip with `--skip-migrations`) and is a no-op if the
default demo project already exists (force a fresh one with `--allow-duplicates`).
It refuses to write into a non-local (`LAB_TRACKER_ENVIRONMENT` other than
`local`) or auth-enabled database unless you pass `--allow-non-local`.
This is the same seeded data behind the read-only public demo.

Add `--with-review` to also stage a golden day of fifteen captures (bench and
imaging notes, a figure, a git commit, a meeting note, a bare identifier,
a proposed follow-up and an unassigned dose comparison) and
one READY batch draft over them, so the review page has something to review:

```bash
lab-tracker seed-demo --with-review
```

The batch is produced by a scripted client through the ordinary batch drafting
service; it makes no provider call and needs no `LAB_TRACKER_GRAPH_DRAFT_*`
settings. It is idempotent per demo project: re-running it (or running it after
a plain `seed-demo`) reuses the existing golden-day batch instead of adding
another. The printed summary reports `staged_note_count` and
`review_change_set_id`.

### Check managed idiom blocks

`lab-tracker doctor` (alias `check-idioms`) checks the package-pinned,
code-facing idiom blocks in a consumer repo for drift against the installed
package. Pass `--target <path>` to inspect a repo other than the current
directory.

### Update a consumer repo after upgrading

`lt update` (equivalently `lab-tracker update`) refreshes a previously
initialised consumer repo to the installed package version in one step:
managed prompt blocks are re-rendered in place (your original consent choice
is preserved; add missing conventions blocks with `--yes`), and scaffolded
integration files — the `.claude/settings.json` prompt hook, `.mcp.json`,
`.cursor/mcp.json`, `.gemini/settings.json`, the `scripts/lt.py` shim, and
`AGENTS.lt.md` — are rewritten to the current canonical text. A file whose
content differs is first preserved next to itself as `*.bak-lt-update`, and
an existing `lt_ids.json` is never touched (a missing one gets an empty
placeholder). `--dry-run` previews the changes; run
`lt doctor` afterwards to confirm the repo is in sync. If a managed block's
END marker comes before its BEGIN, `lt update` changes nothing and names the
file, as `lt doctor` does; reorder or remove the stray marker by hand, then
run it again. It refuses the same way an instruction file that is a link to a
scaffold file, such as an `AGENTS.md` pointing at `AGENTS.lt.md`. Hook entries
that `lt setup agent-hooks --shared` added are carried forward into the refreshed
`.claude/settings.json`. If the team enabled only file capture, a refresh
leaves session capture off. It leaves `.claude/settings.local.json` alone.

`lt update --skills-only` (equivalently `lab-tracker update --skills-only`) is
the machine-wide counterpart for skills. It installs or refreshes the
`lab-tracker` and `lab-tracker-setup` skills in the Claude and Codex skill homes
(`~/.claude/skills` and `~/.agents/skills`, or the single home named by
`LAB_TRACKER_SKILLS_HOME`). It writes only the skill files and their skill
directories (a missing skill home is created), and it touches no repository
and not the applied-repos registry. With the default homes or an absolute
`LAB_TRACKER_SKILLS_HOME` it touches no file in the current directory either,
so it runs from anywhere and needs no repo. The applied-repos registry is the
list of repositories that setup commands such as `lt setup init` and `lt update`
recorded on this machine, in `~/.lab-tracker/applied-repos.json` (in
`LAB_TRACKER_CONFIG_DIR` when that is set); `lt doctor --all` sweeps it. Set
`LAB_TRACKER_SKILLS_HOME` to an absolute path: a relative
`LAB_TRACKER_SKILLS_HOME` resolves against the current directory, which then
receives the skills. Updates skip linked skill files and folders and report
the paths they skipped. Uninstalling removes the link and leaves the source
files in place. A customised skill is preserved next to itself as
`SKILL.md.bak-lt-update`, and `--dry-run` previews. `lt setup status` suggests
it when a skill is missing or stale. Because it never reads a repo, it refuses
`--yes` and `--target`. Bare `lt update` refreshes the repo's files only;
`lt update --install-skills` refreshes both skills in addition to the repo.

### Maintain a set of repos with one command

`lt maintain` runs the check and repair flow as a job that returns one JSON
report. Choose repos with repeated `--repo` paths, or use `--all` to read the
existing applied-repos registry. No repo is selected by default. On an MCP-only
machine, `--upgrade-client` or `--refresh-skills` can run without repo options;
those requested steps also work when `--all` finds no enrolled repos. A repo-only
sweep with no repos still returns an actionable error.

Doctor and local MCP update notices prescribe a job pinned to the connected
server's full revision (`client.server.revision` in doctor, or the Setup page).
Preview that plan, then apply it:

```bash
lt maintain --all --upgrade-client --revision <server-sha> --refresh-skills --dry-run
lt maintain --all --upgrade-client --revision <server-sha> --refresh-skills --yes
```

For a smaller set:

```bash
lt maintain --repo /path/to/veritas --repo /path/to/flyvis --upgrade-client --revision <server-sha> --dry-run
```

With `--upgrade-client --revision <server-sha>`, the job compares the installed
Git commit with the selected full 40-character revision, even when both packages
have the same version number. If they differ, it installs that exact commit and
checks the install metadata again. If the server's revision is unknown, obtain
its pin from the operator before applying a server-directed update.
This upgrade supports a `uv tool` install from the Lab Tracker GitHub repo.
Other installs return a clear error rather than replacing another environment.
The upgrade is opt-in: omit `--upgrade-client` to use the existing client.
Omitting `--revision` with `--upgrade-client` deliberately targets GitHub `main`;
that developer option can move the client ahead of its server. Doctor and MCP
prescriptions always include the server pin. `--lt-path /path/to/lt` selects
an install when PATH has more than one. An analysis repo's Python dependency is a separate install and is not
changed by this job.

The job runs each doctor check and update in a fresh process using that install.
For each repo it checks doctor, previews `lt update --yes --dry-run`, applies
that update when `--yes` was given, and checks doctor again. The update can
also add missing integration files. The preview is the default; only `--yes`
applies writes. Add `--refresh-skills` to preview or refresh the machine's setup
skills once as part of the same job.

The report includes the client commit, each repo's before and after checks,
the files to update, and any failures. Its `lt_mcp` section names the companion
executable, a `verification_argv` for a real launch check, and whether this
package upgrade requires a host restart. The job reports `verified: false`:
doctor checks the selected Python environment's import; maintenance does not
inspect the app's registration or restart its running MCP process.

The package contains both `lt` and `lt-mcp`. After upgrading, restart the MCP
host and run the reported verification command with the absolute executable
path it registered. If the app uses another installation, select its companion
`lt` with `--lt-path`, and verify that registered `lt-mcp`:

```bash
lt setup verify-mcp --expected-revision <server-sha> --command /absolute/path/to/lt-mcp
```

The check passes when the installed revision matches, MCP starts, health reports
`ok`, and the project read returns a valid list. An empty list is valid. If a
step fails, the command exits with a nonzero status and names the failed step.
Then ask the assistant in that app to list one Lab Tracker project.
The report lists the command for inspecting the full file diff locally; raw diffs and child error output are left out of the
aggregate report because old config files can contain credentials. A missing
repo is reported and the job continues with the others. A failed client
upgrade stops the job before any repo writes. Repeated runs skip repairs when
the files already match.

Exit status `0` means the selected repos have current instruction blocks, a
working MCP import, and a local project binding. Status `1` means repairs are
planned, a check failed, or a project binding still needs attention. Server
connection and release-comparison warnings stay visible but do not change the
exit status. The job does not choose or create projects, add watch folders,
enroll commit capture, or commit or push Git changes.

For an older installed `lt` that does not yet have `maintain`, the same job can
run from a current Lab Tracker checkout using only Python's standard library:

```bash
python3 scripts/maintain_lab_tracker.py --all --upgrade-client --revision <server-sha> --refresh-skills --dry-run
python3 scripts/maintain_lab_tracker.py --all --upgrade-client --revision <server-sha> --refresh-skills --yes
```

This bootstrap can update an older or broken client before running its checks.
Without a checkout, use the Setup page's exact server-pinned `uv tool install`,
then `lt update` in each repo and `lt update --skills-only` for both skills.
Restart and verify the MCP host as above.
In a dry run that finds a pending client upgrade, repo previews use the current
install and the report says so. The apply run upgrades first, then makes new
previews with the updated client.

### Know when a client install is broken or behind its server

A release is the `[project].version` in `pyproject.toml`, versioned by
[versioning.md](versioning.md) (Semantic Versioning; while on `0.y.z`, MINOR
for features and any incompatibility, PATCH only for backward-compatible
fixes). The server reports it as `app.version` on `GET /health`, next to
`app.source_revision`. The release status is truthful: a client on any older
release is *behind*, and an update is *recommended* (`update_recommended`)
exactly then: any server release newer than the client's, a PATCH release
included, because a PATCH release is where a fix for a broken install lands.
Every notice below keys on that rule. Revision drift within one release is
reported (`same_revision`) but never suggested, since most commits are not
consumer-relevant and a release is the unit a maintainer chose to cut.

- `lt doctor` (and `lt doctor --all`, once per sweep) imports the MCP server
  module in a child interpreter, the same Python `lt` runs from, and reports
  `lt_mcp.importable`, with the error, a bounded traceback tail, and next step
  when it fails. The child has a 15-second limit, and a timeout, a non-zero
  exit (a `sys.exit` or a crash while importing), and an import error each
  report `importable: false`, so a hung or crashing import can neither hang
  nor end `lt`. A failure exits `1` like drift; `--fail-silent` keeps prompt
  hooks quiet. `lt doctor` also tries to reach the server: one `GET /health`,
  the bounded probe described under `lt setup status` below, compared with this
  client's release and reported as `server`, `client` and `warnings`. It fails
  soft. A server that cannot be reached or read is a warning carrying the probe's
  diagnosis, and an address that does not parse is a warning with the diagnosis
  `server_check_failed`; either way the release check is skipped. A client behind
  its server is a warning that names the server-pinned maintenance preview,
  applying command, older-client fallback, and MCP restart/verification steps.
  Warnings never change the exit code, which stays decided by drift and the `lt-mcp` check.
  `lt setup verify-mcp` remains the deeper connectivity check.
- `lt setup status` reports the same `lt_mcp` check plus a `client` release
  comparison built from its existing `/health` probe (`status`,
  `client_behind_server`, `update_recommended`), and suggests the update only
  when one is recommended, so the SessionStart hook's `--brief` line names it
  (delivered to the agent as `additionalContext`; see
  [agent-setup.md](agent-setup.md)).
  The probe has 2-second connect and read timeouts and a 4-second deadline on
  the whole response, headers included, so a server that trickles its headers
  or its body is cut at the deadline (give or take one read) and cannot hold
  the hook open. Getting connected is outside that deadline: name resolution
  takes as long as the system resolver takes, and the connect timeout applies
  to each address a name resolves to, so a host with several unreachable
  addresses takes several times the connect timeout to fail.
- `lt-mcp` over stdio makes one unauthenticated `GET /health` at startup with
  the same 2-second timeouts and 4-second response deadline, and the same
  caveat about connecting. It is advisory only: any failure, including one
  while building the HTTP client, is written to stderr and leaves the session
  unchanged. `lt-mcp` runs a separate startup safety probe (`GET /readiness`)
  before that check. Over stdio it probes only a remote API target, not a
  loopback one, and refuses to start only when the probe confirms that the API
  has authentication disabled. If the probe fails, it writes a stderr warning
  and the server still starts. The server also still starts when the HTTP client
  cannot be built (for example `ALL_PROXY=socks5://...` without the optional
  `socksio` package): each probe that needs the client writes its own stderr
  line, so a remote target shows both the safety probe's warning and the
  update check's notice. A hosted
  (streamable-http) `lt-mcp` is stricter: it always probes, including a
  loopback target, and also refuses to start when it cannot confirm that the
  API has authentication enabled.
  When an update is recommended, the MCP `instructions` start with an
  `UPDATE AVAILABLE` notice and every tool result carries the same notice in
  `_lab_tracker_update_notice`. This uses the same server-pinned maintenance
  advice as doctor and setup status; the notice does not apply updates. A
  hosted endpoint skips the check; it ships
  with its server.
- A capture queued through the watch outbox (`lt watch`, including
  `lt watch touch`; `lt run`; `lt pipeline` with `report`, `nextflow`, or `dvc`,
  and the Snakemake and Kedro hooks, which build the same event;
  `lt agent session-end`; the Jupyter save hook; and `lt git snapshot`) or made
  by `lt hpc`, the repo hooks (`lt repo report`), or figure capture
  (`lt capture file`, which the R package's autotrack runs, and in-script
  saves) always records `capture_client_version` (`0.0.0+unknown` when the
  client cannot read its own release) and, when known,
  `capture_client_revision`, next to the host identity and its install id. A
  note made by hand or import (`lt note`, `lt quick`, `lt import-folder`, and
  the SDK's `upsert_note`, `quick_capture`, and `upload_note_file`) and the
  MATLAB package record neither an install id nor a client release themselves,
  so they name no client and produce no update notice, unless a caller puts a
  `capture_install_id` in a note's metadata by hand: the coverage read judges
  any note that carries an install id as a capture from that install. The
  coverage read
  (`GET /projects/{project_id}/coverage`) judges each capture source on its
  own: it reports the release the source's newest capture was made with, its
  `release_status` against the server's, and `update_recommended`, and writes
  an `update_notice` on every source for which an update is recommended and
  that captured within the report's `quiet_window_days` (30 days, the same
  window after which a silent source counts as retired). A source with an
  install id but no recorded release predates release reporting; while the
  server's release is known it is reported as behind, with a notice saying
  so. The Daily review page lists each notice, for example "lab-tracker on
  the machine watching `fly_walking_data` (rig-7) is behind this server", and
  the home page's Capture health card marks every behind source "client
  behind". Only a watch source is named by the folder it watches. A capture
  queued offline carries the release that queued it, so draining an old
  queue after an update can show a notice until that source's next live
  capture.

One install id covers every Python environment on a machine, and the notice's
fix depends on which environment made the capture:

- **Tool environment** (`lt watch`, `lt run`, `lt pipeline`, `lt hpc`,
  `lt git snapshot`, the repo hook, and the agent-session hook): use the
  server-pinned `lt maintain` preview above, then apply the reviewed plan.
  It upgrades the package and refreshes repos and skills. The notice includes
  the pinned install fallback for older clients. Restart the MCP host and
  verify its registered `lt-mcp` after the package upgrade.
- **Analysis repo** (in-script captures such as `savefig` from
  `lab_tracker_client`, adapter `lab-tracker-client-figure`, the Jupyter save
  hook, adapter `lab-tracker-client-notebook`, or captures that carry `run_*`
  metadata under an adapter that is not an `lt-` command, since an `lt-`
  adapter such as `lt run` always counts as the tool environment): in that
  repo, rerun the Setup page's pinned project
  dependency (`uv add "lab-tracker @ git+https://github.com/SamuelBrudner/lab-tracker.git@<revision>"`,
  guided setup step 5). `lt update` refreshes integration files only and does
  not change that pin.

`lt capture file`, and the R package's autotrack that runs it, is a
special case: it is filed with the analysis-repo captures because it writes a
`lab-tracker-client-*` adapter, but the release it records is that of the `lt`
executable that ran it, so update that install.

## Multi-client Postgres runtime

For browser, Codex, Claude, scripts, and future workers writing at the same time,
use Postgres as the live source of truth and keep writes behind the Lab Tracker
API. SQLite remains the default single-client local fallback.

Start only Postgres for local development:

```powershell
docker compose up postgres
$env:LAB_TRACKER_DATABASE_URL = "postgresql+psycopg://lab_tracker:lab_tracker@127.0.0.1:5432/lab_tracker"
uv run alembic upgrade head
uv run uvicorn lab_tracker.asgi:app --reload
```

Or run the full app stack:

```bash
docker compose up app
```

On first boot, the app container generates a persistent auth secret and first
admin bootstrap token if you did not set them. See
[First-admin setup](#first-admin-setup) below.

The full multi-client workflow — including running Postgres as the shared
source of truth for several machines — is documented in
[`lan-shared-graph.md`](lan-shared-graph.md).

## Serve on a LAN or VPN

To serve the same graph to other computers on a LAN or VPN, use the helper and
the printed host IP from the serving machine:

```bash
scripts/serve-lan.sh --use-postgres
```

With `--host`, the shell helper prints links for that address. A loopback
address such as `127.0.0.1` gives local links only.

On Windows:

```powershell
.\scripts\serve-lan.ps1 -UsePostgres
```

Then open `http://<host-ip>:8000/app` from the other computer, or set
`LAB_TRACKER_BASE_URL=http://<host-ip>:8000` for MCP clients. If remote
clients time out, your OS firewall may need an inbound rule for TCP port 8000.
The LAN helpers refuse to bind `0.0.0.0` when authentication is disabled unless
you pass the explicit insecure-demo override documented in the LAN guide.

LAN serving, firewall rules, and phone capture are documented in full in
[`lan-shared-graph.md`](lan-shared-graph.md) and
[`phone-capture-quickstart.md`](phone-capture-quickstart.md).

## Frontend build

The frontend bundle is committed to the repo and served from
`src/lab_tracker/frontend/app.js`. Rebuild it when you change the frontend source
in `src/lab_tracker/frontend_src` or bundled dependencies such as React:

```bash
npm install
npm run lint:frontend
npm run build
```

The scoped npm override under `eslint` uses minimatch 11.0.4 or a compatible
patch to fix [GHSA-g3hv-75wg-m249](https://github.com/advisories/GHSA-g3hv-75wg-m249).
ESLint 10.14 and its config-array dependency still request minimatch 10; their
used `Minimatch` API and supported Node versions work with the patched version.
The override applies to the ESLint tooling subtree. Lint, frontend tests and
the build validate this compatibility; remove it once upstream ranges admit a
patched minimatch. Do not use `npm audit fix --force` to downgrade ESLint.

The committed frontend bundle ships without a source map by default.

## Database migrations

Alembic owns the schema. To apply the latest migrations:

```bash
uv run alembic upgrade head
```

`lab-tracker serve` and the LAN helpers run this for you. The Alembic head and
branch policy lives in the project `CLAUDE.md`.

For local SQLite databases, create an explicit backup before risky changes:

```bash
lab-tracker backup --to /path/to/off-machine-or-synced-backups
```

Each database path has its own backup history, even when two checkouts use
the same database name. `--keep` counts new snapshots for that path.
Overlapping backups may leave extra copies until the next backup. Older
snapshots without a source identifier stay on disk until you remove them.
You can still restore them. Restore rejects empty files and databases without
tables, even with `--force`. You can restore a finished, standalone backup
from read-only storage. Keep the destination writable.

On macOS and Linux, new snapshots and restored databases start with
owner-only access. This also applies when you replace an existing database.
If another process holds an exclusive lock, the backup stops after a short
wait and keeps earlier snapshots. Close the writer and retry the backup.

Stop Lab Tracker and close other tools that have the destination database
open before restoring. If a restore reports a remaining SQLite journal or
lock file, keep it with the database. Open and close the database with
SQLite so it can finish recovery, then retry the restore.

```bash
lab-tracker restore /path/to/backup.sqlite3 --force
```

## First-admin setup

A fresh auth-enabled instance shows a first-admin setup screen while no users
exist. After the first admin exists, use the `Users` screen to grant
viewer/editor/admin roles, create email invitation links, and reset passwords,
and use each project's `Project Members` panel to grant project
viewer/contributor/owner access.

### Non-Docker

Authentication needs a strong signing secret; the built-in placeholder is
rejected at startup whenever auth is enabled. The first line below generates
one into a private file outside the checkout only if that file does not exist
yet, so the same block is safe to rerun on every restart:

```bash
[ -f ~/.lab-tracker-auth-secret ] || (umask 077 && python3 -c 'import secrets; print(secrets.token_urlsafe(48))' > ~/.lab-tracker-auth-secret)
export LAB_TRACKER_AUTH_ENABLED=true
export LAB_TRACKER_AUTH_SECRET_KEY="$(cat ~/.lab-tracker-auth-secret)"
export LAB_TRACKER_BOOTSTRAP_ADMIN_TOKEN="<one-time-admin-token>"
lab-tracker serve
```

Keep that file private (or move the value into your secrets manager) and keep
using the same value; a new secret signs every user out and invalidates
outstanding invitation links.

Open `http://127.0.0.1:8000/app` and use `Create First Admin`. The setup screen
loads the bootstrap token while the instance has no users.

### Docker, managed, and disclosure modes

For the Docker first-run flow (where the container generates and persists the
token), the `LAB_TRACKER_BOOTSTRAP_ADMIN_TOKEN_DISCLOSURE` modes, and ongoing
role/invite management, see
[`self-hosted-operations.md`](self-hosted-operations.md) and
[`one-click-cloud-deploy.md`](one-click-cloud-deploy.md).

The auth-enabled behavior (`LAB_TRACKER_AUTH_ENABLED` defaults and the rule that
local dev starts with auth disabled while non-local is always enabled) is
documented in [`configuration.md`](configuration.md).

## Validation

The [test guide](../tests/README.md) maps features to suites and explains how
to run a single workflow or select tests by platform.

### Backend

```bash
uv sync --frozen --extra test --extra lint
uv run pytest -q
uv run ruff check .
uv run mypy
```

### Frontend

Run the frontend checks only when you change `src/lab_tracker/frontend_src` or
the committed bundle in `src/lab_tracker/frontend`:

```bash
npm run test:frontend
npm run test:frontend:chaos
npm run lint:frontend
npm run build
```

## Related docs

- [Configuration reference (env vars, AI/multimodal, auth)](configuration.md)
- [Supported v1 surface (authoritative)](retained-v1-surface.md)
- [Deployment options overview](deployment-options.md)
- [One-click cloud deploy (Render)](one-click-cloud-deploy.md)
- [Self-hosted operations (backup/restore/upgrade, first admin)](self-hosted-operations.md)
- [Serve the shared graph on a LAN/VPN](lan-shared-graph.md)
- [Capture guide (every capture path and its setup)](capture-guide.md)
- [Phone capture quickstart](phone-capture-quickstart.md)
- [Windows fresh-clone setup](windows-fresh-clone.md)

## CLI connection errors

If the API is unreachable, `lt health`, `lt readiness`, and other commands
print `error: <API message>` to stderr and exit with code 1. Successful JSON
output stays on stdout. To include the Python traceback when troubleshooting,
put the global debug option before the command:

```bash
lt --debug health
lt --debug readiness
```

Alternatively, set `LAB_TRACKER_DEBUG=1` in the client environment. Debug mode
does not override an explicit `--fail-silent` hook invocation. Invalid command
arguments retain argparse's exit code 2; unexpected programming errors still
surface normally.

The error names the failing connection stage where it can be observed.
`lt setup status` (`server`) and `lt setup connect --base-url <url> --dry-run`
(`server_diagnostic`) return the same `diagnosis`, `detail`, and `next_step`
fields; see
[Diagnose an unavailable connection](agent-setup.md#diagnose-an-unavailable-connection).
If the server is published through a public Tailscale Funnel, the host-side
checklist is
[Publishing Through Tailscale Funnel](self-hosted-operations.md#publishing-through-tailscale-funnel).
