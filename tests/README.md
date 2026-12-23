# Finding and running tests

Choose the feature a user is working with. Keep the setup, action and result
of one journey together. A test that imports a folder and reads the resulting
notes belongs in [capture](capture/), even if it uses both the CLI and HTTP.

## Where a test belongs

| What you want to check | Start here |
| --- | --- |
| Sign-in, roles, tokens, and access to hidden records | [access](access/) |
| Projects, teams, experiments, and goals | [projects](projects/) |
| Question edits, replacement history, suggested next steps, and decision context | [questions](questions/) |
| Sessions, promotions, notes, and downloads | [sessions](sessions/) |
| Quick capture, imports, queues, notebooks, R, and MATLAB | [capture](capture/) |
| CLI and SDK setup, binding, edits, and exports | [client](client/) |
| Git, cluster jobs, skills, and coding agents | [integrations](integrations/) |
| MCP connections, tools, and resources | [mcp](mcp/) |
| Draft generation, batch runs, review, and commits | [graph_drafts](graph_drafts/) |
| Review links and mail delivery | [review_email](review_email/) |
| Datasets, claims, analyses, exploration, visualizations, and evidence bundles | [evidence](evidence/) |
| Provenance links and graph exports | [provenance](provenance/) |
| Finding and verifying an artifact | [artifacts](artifacts/) |
| Store access, locations, uploads, and health checks | [storage](storage/) |
| Shared record rules, search, status changes, and schemas | [records](records/) |
| Database upgrades, backups, transactions, and repositories | [persistence](persistence/) |
| Packaging, launchers, maintenance, and recovery | [deployment](deployment/) |
| Code boundaries, type contracts, and cross-guide checks | [architecture](architecture/) |

Guide examples live with their features. For example, [sign-in examples](access/test_auth_examples.py)
run with access tests and [operator guides](deployment/test_operations_guides.py)
run with deployment tests.

## Run a focused check

Run from the repository root after [setup](../docs/setup.md#validation).
Add `--extra figure` to the `uv sync` command to include real Matplotlib runs.
Use `-n 0 --no-cov` for a quick local run without parallel workers or a coverage
report. The default full run keeps both enabled.

```sh
uv run --frozen pytest tests/capture/ -n 0 --no-cov
uv run --frozen pytest tests/graph_drafts/ -k 'commit or revision'
uv run --frozen pytest tests/artifacts/resolution/ -k recovery
uv run --frozen pytest -m feature_reads
uv run --frozen pytest -m "not slow"
uv run --frozen pytest -q
```

For a cluster job, check both the scheduler and what the server receives.
This includes retries, changes to project settings and the saved job’s links.

```sh
uv run --frozen pytest tests/integrations/ tests/capture/ tests/client/ -k hpc
```

Markers select tests across folders. Combine them with a path or with one
another, as in `pytest tests/capture/ -m "matlab or rscript"`. Use
`--collect-only -q -n 0 --no-cov` to list cases and `-rs` to see why any skipped.

| Marker | What it selects |
| --- | --- |
| `feature_reads` | Run alongside projects, questions, sessions or evidence to check edits, list filters and linked results through the SDK and registered MCP tools. |
| `sqlite_modern` | App transactions and database upgrades with the SQLite driver in Python 3.12 and newer. |
| `postgres` | Most cases use disposable databases on the test server named by `LAB_TRACKER_POSTGRES_TEST_DATABASE_URL`. The backup and restore case starts a private cluster with `initdb` and the PostgreSQL tools on your path. |
| `windows` | Tests that need native Windows features. Portable simulations also run on other systems. |
| `docker` | Configuration checks use the Docker Compose plugin or the standalone `docker-compose` command. The Docker CI job also starts the app and requests its health page. |
| `rscript` | R sessions and the R package tests. The package suite needs testthat and withr. |
| `matlab` | Tests that run the MATLAB client. Some require a licensed MATLAB installation, some accept Octave. |
| `octave` | The subset that specifically needs GNU Octave. |
| `slow` | Wheel builds, deployment rehearsals, R and MATLAB sessions, real Matplotlib scripts, and longer CLI checks. |

The [CI workflow](../.github/workflows/ci.yml) runs the full suite and separate
jobs for PostgreSQL, operating systems, Docker, and browser tests. If a move
affects a targeted job, compare the cases it collects before and after the move.
Windows runs the [artifact routes](artifacts/routes/) and [store routes](storage/routes/)
by folder. Linux and macOS run the [POSIX filesystem checks](storage/posix_health/).

## Test setup

- Each SQLite app test gets a separate database and storage folders.
  Each worker copies a blank database prepared with the current migrations.
  Use `migrated_sqlite_database_url` when the test needs to run migrations itself.
- The default client has no store grant. Tests that need to register a store
  can request `store_grant` or `postgres_store_grant` and send the test grant ID.
  For grant checks, use the actual registry and check access before and after revocation.
- The test environment ignores the operator’s Git settings and default app settings
  file. The app fixture also supplies the ordinary upload limit. Change it
  explicitly in tests of smaller limits. Set Git options on temporary repositories.
  On Linux, CI supplies a temporary checkout owned by another user through
  `LAB_TRACKER_TEST_FOREIGN_REPO` to check Git's refusal as an ordinary user.
- The PostgreSQL marker check runs during collection, before name or marker filters.
  An indirect database user also needs `@pytest.mark.postgres` so CI runs it.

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
