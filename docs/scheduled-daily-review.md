# Make the daily review run on its own

Daily reviews open in a decision-first [triage flow](review-triage.md), with grouped
confirmations, answerable clarifications, saved deferrals, and a catch-up view across
pending reviews. Project owners can inspect participation on Daily review.

Lab Tracker's **daily review** gathers your staged captures (notes, photos, voice
memos — including notes tagged as meetings) and proposes how they fit your graph,
in one review queue you accept or reject. It can run **on demand** (the **Run
now** button on the Batches page) or **on a schedule**.

On a server deployment, prefer the built-in scheduler/worker: set
`LAB_TRACKER_GRAPH_DRAFT_SCHEDULER_ENABLED=true` and the app will enqueue due
reviews itself, then draft them in the background. The older external scheduler
flow remains supported for hosts that want cron, launchd, Windows Task Scheduler,
or cloud automation to call `POST /batches/run-due`.

> **The model only ever proposes.** The scheduled job triggers *drafting* — a
> human still accepts or rejects every proposal before anything is committed,
> unless the project owner has turned on delegated curation, in which case the
> drafting pass applies the proposals that grant admits and leaves the rest in
> the queue ([delegated-curation.md](delegated-curation.md)).

This page covers the trigger. For the full agent picture — choosing the
drafting provider (OpenAI, Anthropic, or Google), credentials, and MCP — see
[Set up AI agents for the proposal workflow](agent-setup.md).

---

## Recommended server setup

Enable the server-resident scheduler before starting Lab Tracker:

```sh
export LAB_TRACKER_GRAPH_DRAFT_SCHEDULER_ENABLED=true
```

With that flag on, the app ticks for due reviews, claims eligible cadence rows
safely in the database, enqueues one batch job per reviewer, and runs draft
generation in the worker instead of inside the HTTP request. The **Run now**
button and `POST /batches/run-due` also enqueue work rather than blocking on
model calls.

With authentication enabled, **Run now** is personal: it drafts only staged
notes attributed to the signed-in user, assigns the resulting review to that
user, and advances only that user's review window. A teammate's run cannot
consume or redraft your capture window. Auth-disabled local instances retain
one explicit legacy-unassigned bucket. Concurrent **Run now** requests reserve
note IDs under a reviewer-scoped lock: a redundant request rejoins the active
run, while notes captured after that reservation can enter a separate,
non-overlapping run. An explicit `since` window is still idempotent after a
successful run; a failed run advances the retry generation so the same window
can be attempted again.

## External scheduler fallback

Suggested fallback configuration: a local Lab Tracker
(`http://127.0.0.1:8000`), polled every 15 minutes. Each review still fires only
at the time *you* set for it.

**Windows** — double-click [`scripts/install-daily-review.cmd`](../scripts/install-daily-review.cmd),
or run:

```powershell
powershell -ExecutionPolicy Bypass -File scripts/install-daily-review.ps1
```

**macOS (recommended)** — install a launchd LaunchAgent (survives reboots, runs
in your user session, managed with `launchctl`):

```sh
scripts/install-daily-review-launchd.sh
```

**Linux (or macOS via cron)**:

```sh
scripts/install-daily-review.sh
```

That registers an external job (a Windows Scheduled Task, a launchd LaunchAgent,
or a `cron` entry) that nudges the server every 15 minutes. Re-running it just
updates the existing job. Both Unix installers accept
`[interval_minutes] [base_url]`. Cron starts counting minutes again at each
hour. To keep the same gap between runs, choose 1, 2, 3, 4, 5, 6, 10, 12, 15,
20 or 30 minutes. The installer refuses other cron intervals before changing
any jobs.

The installers save `LAB_TRACKER_API_KEY` or the fallback `LAB_TRACKER_ADMIN_USER`
and `LAB_TRACKER_ADMIN_PASS` in a private JSON file (mode `0600`) under
`~/.config/lab-tracker/`. The scheduled process reads this file at run time.
The crontab and launchd plist hold only the file path and settings.

- **Cron** uses a separate file for each base URL, named
  `daily-review.cron.<hash>.json`. The installer prints the exact path. When
  you switch servers, export the credentials for the new server. If cron
  refuses the update, the previous job keeps its original key. On upgrade,
  cron copies older credentials only if the saved job names the same URL.
  The old file stays in place in case launchd still needs it.
- **Launchd** uses `daily-review.secrets.json`.

Re-running an installer from a shell where none of those credentials is
exported keeps the existing secrets file (and resets its mode to `0600`);
export a new credential to replace it, or delete the file to clear it.
Exporting only one of `LAB_TRACKER_ADMIN_USER` / `LAB_TRACKER_ADMIN_PASS` (for
example to rotate the password) keeps the other from the existing file. If the
file has none and `LAB_TRACKER_API_KEY` is also exported, the lone variable is
ignored and only the API key is persisted: the key is a complete credential and
takes precedence over the admin login at run time. Without an API key the
installer refuses and changes nothing; unset the lone variable, or export its
pair too, and re-run it.

The Windows installer does the same: a Scheduled Task does not inherit
`$env:` assignments from the installing PowerShell session, so
`install-daily-review.ps1` persists `LAB_TRACKER_API_KEY` or the fallback
`LAB_TRACKER_ADMIN_USER` / `LAB_TRACKER_ADMIN_PASS` from that session to
`%LOCALAPPDATA%\LabTracker\daily-review.secrets.json`, with inheritance
disabled and access granted to the current user only. The task definition
carries only that file's path; the trigger reads it with `ConvertFrom-Json` at
run time. Re-running without a credential set keeps the existing file, and
setting only one of the admin user/password keeps the other from it; when the
file has none it is ignored if `LAB_TRACKER_API_KEY` is also set, and
otherwise the installer refuses. Each
scheduled run appends a timestamped success or failure line to
`%LOCALAPPDATA%\LabTracker\daily-review.log` and exits non-zero on failure,
so Task Scheduler's **Last Run Result** shows it too. Installing against a
non-local `-BaseUrl` with no credential persisted prints a warning.

### One thing to turn on first

The job does nothing until at least one project has the daily review **enabled**.
Open the **Batches** page at `/app/batches`, pick a project, and set **Your
cadence** (default: daily at **18:00** — early evening — or switch it to `06:00`
for a next-morning review). The ordinary settings endpoint always resolves the
signed-in user; clients cannot select a different beneficiary by omitting an
identifier, and personal-setting updates reject a `user_id` field (including
`null`). Owners can manage the fallback template separately at
`/projects/{project_id}/graph-draft-batch-settings/project-default`. The
cadence row's timezone starts as `America/New_York` — set yours when you enable
it. That per-(project, user) setting decides when each review actually runs; the
scheduler is just a frequent, cheap poll.

### What leaves the instance

Each settings row carries an `external_context_policy`:

- `own_notes_only` (the default) sends the provider your own staged captures
  and, as context, only the recent notes you wrote.
- `project_notes` also sends colleagues' recent project notes as context; the
  packet labels every recent note with `author_scope` (`own` or `colleague`)
  and names the `context_owner` it was scoped to.

A personal row inherits the project-default policy when it is first created;
you can narrow it back at any time. When the configured drafting provider is
**external** (its base URL is not a loopback host; see
[configuration.md](configuration.md)), turning the cadence on or choosing
`project_notes` requires `external_provider_acknowledged: true` on the same
`PATCH`, which only an interactive session can send. It is recorded once on
that row as `external_provider_acknowledged_at` /
`external_provider_acknowledged_by` and never asked again; a local provider
needs no acknowledgement at all. The Batches page shows the choice as
**Context sent to the AI provider** with a consent box that disappears once
the row is acknowledged. To keep one capture out of scheduled drafting
altogether, see [curation-states.md](curation-states.md).

### Try it without waiting

- **Run now** on the Batches page, or
- run the trigger once yourself:
  `scripts/daily-review-run-due.sh` (or `scripts/daily-review-run-due.ps1`).

With background drafting enabled, those triggers enqueue a pending run and the
worker fills the queue shortly after. Then review the queue at `/app/batches`.
The page separates **Ready for you** from your submitted work that is
**Waiting on others**, while project owners get a distinct **Needs commit**
projection. Legacy rows with no assignee appear only in **Unassigned project
oversight**, where an owner can recover them; creator attribution never makes
them personal work. The home-page count and recent run history use only the
signed-in reviewer's assignment.

### Remove it

- **Windows:** `Unregister-ScheduledTask -TaskName LabTrackerDailyReview -Confirm:$false; Remove-Item "$env:LOCALAPPDATA\LabTracker\daily-review.secrets.json"`
- **macOS (launchd):** `launchctl bootout gui/$(id -u)/com.lab-tracker.daily-review; rm -f ~/Library/LaunchAgents/com.lab-tracker.daily-review.plist ~/.config/lab-tracker/daily-review.secrets.json`
- **Linux / cron** — Run `crontab -e`, note the value of `LAB_TRACKER_SECRETS_FILE`,
  and delete only the job ending in `# lab-tracker-daily-review`. After saving,
  remove its credentials file and any files from earlier servers you no longer use.

---

## Running against a server (with login)

The external scheduler fallback assumes a local instance with authentication
disabled, so no credentials are needed. Two things change when Lab Tracker is
**deployed** and **auth is enabled**:

- **Reachability.** A cloud scheduler (a Claude routine, a Codex automation, a
  Gemini-driven job, a hosted cron) can only reach a Lab Tracker that has a
  public URL. A localhost instance must be driven by a scheduler on the
  **same machine**.
- **Auth.** `run-due` is admin-only. Prefer a **run-due-scoped** personal access
  token for scheduled automations — issue one with
  `POST /auth/tokens` and `"scope": "batch_run_due"` (or the **Scheduler
  trigger** level on the **Agents** page, `/app/agents`). A scoped token can
  trigger **only** `POST /batches/run-due` — it cannot read or write anything
  else — so if the scheduler host is compromised the token leaks nothing beyond
  the ability to kick off a (human-reviewed) draft run:

  ```sh
  export LAB_TRACKER_BASE_URL="https://lab.example.org"
  export LAB_TRACKER_API_KEY="lpat_…"   # a scope=batch_run_due token
  ```

  Username/password credentials still work as a fallback; the trigger builds the
  login body with `json.dumps` (never shell interpolation) and mints a fresh
  short-lived token each run:

  ```sh
  export LAB_TRACKER_BASE_URL="https://lab.example.org"
  export LAB_TRACKER_ADMIN_USER="…"
  export LAB_TRACKER_ADMIN_PASS="…"
  ```

  On macOS/Linux both installers write whatever secret you export to a `0600`
  JSON file that the scheduled process reads structurally at run time — it is
  never sourced or shell-evaluated, so a credential containing shell
  metacharacters cannot execute. On Windows, set the same variables with
  `$env:LAB_TRACKER_API_KEY = "lpat_…"` in the PowerShell session that runs the
  installer; it persists them to a current-user-only JSON file (see above).

  Pass a non-local URL to the installer with `-BaseUrl` (Windows) or as the
  second argument (`install-daily-review.sh 15 https://lab.example.org`).

---

## Other schedulers

The installers above wrap a one-line trigger you can drive from anything.

### Plain cron / curl

```cron
# Poll every 15 min; per-(project, user) run_at_local_time decides the real time.
*/15 * * * * /path/to/lab-tracker/scripts/daily-review-run-due.sh >> ~/.lab-tracker-daily-review.log 2>&1
```

### Claude routine

Create a routine (the `/schedule` skill, or a Claude Code scheduled task) with a
one-line instruction:

> Every 15 minutes, `POST {BASE_URL}/batches/run-due` with the admin bearer token
> and report the run summary. Do not accept or commit any drafts.

Use a **local** scheduled task for a localhost instance; a **cloud** routine only
for a deployed, reachable URL.

### Codex automation

Configure a Codex scheduled automation whose task runs the trigger script
(`scripts/daily-review-run-due.sh`). The repo's `AGENTS.md` already orients Codex
to the project. Same reachability and auth rules as above.

### Gemini CLI

Gemini CLI does not ship its own scheduler, so register the same one-line
trigger with your OS scheduler (the installers above), or run it from any
Gemini-driven automation that can execute `scripts/daily-review-run-due.sh`.
In scaffolded repos, the generated `GEMINI.md` orients Gemini CLI to the
project the same way `AGENTS.md` orients Codex. Same reachability and auth
rules as above.

> Whichever you pick — and whichever agent vendor you prefer — keep the job to
> **triggering drafts only**. Lab Tracker does not delegate graph commits to
> the scheduler's credential — a person reviews the queue and commits what
> they keep, or the project owner grants delegated curation in the app and the
> server's own drafting pass applies what that grant admits.

---

## How it behaves (why frequent polling is fine)

`POST /batches/run-due` and the built-in ticker both examine enabled cadence rows
that are due, then advance each row's `next_run_at`. The default project row
partitions staged notes by note author; a user-specific row runs only that
user's new staged notes. Manual runs use the same author filter and a
reviewer-specific cursor. Each generated change set keeps `created_by` as the
triggering principal (`SYSTEM` for the built-in scheduler) and sets
`review_assignee` to the person expected to review it.

The operation is idempotent: a compare-and-set (`claim_due`) plus deterministic
batch keys mean concurrent or redundant calls never double-fire the same review,
and an off-time poll simply finds nothing due and returns immediately. So the
trigger can be dumb and frequent; the per-(project, user) cadence does the real
scheduling.

## What else a run does

Before the model drafts, every run proposes provenance links by rule for a
person to accept or reject on the review page: captures that share bytes,
captures whose metadata names a session or commit, and captures made while
exactly one of their own author's sessions was open (`time_window_match`).
After the model drafts, a
session with a heavy bench day (three or more short text, voice, or photo
captures in the batch) gets one extra **day log** proposal: a timestamped
`HH:MM — …` note targeting the session, labelled as a deterministic grouping,
so you can accept one log instead of each capture. The per-capture proposals
stay. A run can also end with read-only **capture-setup tips**: setup that
would have recorded what some of your captures were missing, chosen by the
drafter from gaps Lab Tracker found in your own captures. See
[session-suggestions.md](session-suggestions.md) for all three, and for the
session suggestions card on the Review page.
