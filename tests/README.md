# Finding and running tests

Choose the feature a user is working with. Keep the setup, action and result
of one journey together. A test that imports a folder and reads the resulting
notes belongs in [capture](capture/), even if it uses both the CLI and HTTP.

## Where a test belongs

| What you want to check | Start here |
| --- | --- |
| Sign-in, roles, tokens, and access to hidden records | [access](access/) |
| Projects, teams, experiments, and goals | [projects](projects/) |
| Questions, suggested next steps, and decision context | [questions](questions/) |
| Sessions, notes, and downloads | [sessions](sessions/) |
| Capture, imports, queues, notebooks, R, and MATLAB | [capture](capture/) |
| CLI and SDK setup, binding, edits, and exports | [client](client/) |
| Git, cluster jobs, skills, and coding agents | [integrations](integrations/) |
| MCP connections, tools, and resources | [mcp](mcp/) |
| Draft generation, batch runs, review, and commits | [graph_drafts](graph_drafts/) |
| Review links and mail delivery | [review_email](review_email/) |
| Datasets, claims, analyses, visualizations, and evidence bundles | [evidence](evidence/) |
| Provenance links and graph exports | [provenance](provenance/) |
| Finding and verifying an artifact | [artifacts](artifacts/) |
| Store access, locations, uploads, and health checks | [storage](storage/) |
| Shared record rules, search, status changes, and schemas | [records](records/) |
| Database upgrades, backups, transactions, and repositories | [persistence](persistence/) |
| Packaging, launchers, maintenance, and recovery | [deployment](deployment/) |
| Code boundaries, type contracts, and documentation checks | [architecture](architecture/) |

## Run a focused check

Run from the repository root after [setup](../docs/setup.md#validation).
Add `--extra figure` to the `uv sync` command to include real Matplotlib runs.
Use `-n 0 --no-cov` for a quick local run without parallel workers or a coverage
report. The default full run keeps both enabled.

```sh
uv run --frozen pytest tests/capture/ -n 0 --no-cov
uv run --frozen pytest tests/graph_drafts/ -k 'commit or revision'
uv run --frozen pytest tests/artifacts/resolution/ -k recovery
uv run --frozen pytest -m "not slow"
uv run --frozen pytest -q
```

Markers select tests across folders. Combine them with a path or with one
another, as in `pytest tests/capture/ -m "matlab or rscript"`. Use
`--collect-only -q -n 0 --no-cov` to list cases and `-rs` to see why any skipped.

| Marker | What it selects |
| --- | --- |
| `postgres` | Tests that create and drop disposable databases on the server named by `LAB_TRACKER_POSTGRES_TEST_DATABASE_URL`. Use a dedicated test server. |
| `windows` | Tests that need native Windows features. Portable simulations also run on other systems. |
| `docker` | Tests that call Docker Compose. The deployment script rehearsals use a local stand-in. |
| `rscript` | R sessions and the R package tests. The package suite needs testthat and withr. |
| `matlab` | Tests that run the MATLAB client. Some require a licensed MATLAB installation, some accept Octave. |
| `octave` | The subset that specifically needs GNU Octave. |
| `slow` | Wheel builds, deployment rehearsals, R and MATLAB sessions, real Matplotlib scripts, and longer CLI checks. |

The [CI workflow](../.github/workflows/ci.yml) runs the full suite and separate
jobs for PostgreSQL, operating systems, Docker, and browser tests. If a move
affects a targeted job, compare the cases it collects before and after the move.

## Keep checks about outcomes

- Keep the choice that matters in the test, such as the role, the project,
  or which upload failed. Check what the caller can read, download, retry,
  or no longer access. For a failed write, check that earlier data survived.
- Keep setup local until another suite needs it. Reuse [accounts](support/accounts.py),
  [databases](support/database.py), [capture clients](support/capture.py), and
  [draft providers](support/drafts_providers.py) without importing a test file.
  Use [shared paths](support/paths.py) for files in the checkout.
- Use a real test app for saved state. Replace external services at their
  boundary. Inspect outgoing bytes when the receiving service is the boundary.
  Keep checks for a retry or request budget when it is part of the promise.
- When merging cases, try the broken behavior each case used to catch. Keep
  distinct failure paths and permission checks even if they share setup.

## Frontend and browser checks

Keep component checks beside the [frontend code](../src/lab_tracker/frontend_src/).
Use `*.integration.test.jsx` for journeys through the app. Put checks that need
real navigation, downloads, storage, or a service worker in [e2e](../e2e/).
Wait for a visible result before continuing a journey. Run just those app
journeys with `npm run test:frontend -- --project feature-integration`.
Use `--project unit` for the remaining frontend tests.

```sh
npm run test:frontend
npm run test:frontend:chaos
npm run build:frontend
npm run test:e2e
```

The browser suite uses Playwright Chromium. Install it with
`npx playwright install chromium` if needed.
