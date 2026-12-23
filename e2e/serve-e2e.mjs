// Boot a disposable Lab Tracker server for the Playwright e2e suite.
//
// Creates a throwaway SQLite database + storage dirs, runs the migrations, and
// execs uvicorn. Playwright's `webServer` config runs this and waits for /app;
// it SIGTERMs the process on teardown, at which point the temp dir is removed.
//
// Env:
//   E2E_PORT         port to bind (default 8177)
//   E2E_AUTH_ENABLED "true" to run auth-enabled (default "false")
//   E2E_BOOTSTRAP_TOKEN  first-admin bootstrap token when auth is enabled
//   E2E_FAKE_ONBOARDING_PROVIDER "true" to use deterministic onboarding AI
//   E2E_PUBLIC_BASE_URL  browser-facing URL (defaults to this disposable server)
import { spawn, spawnSync } from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve, dirname } from "node:path";
import { fileURLToPath } from "node:url";

const repoRoot = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const port = process.env.E2E_PORT || "8177";
const authEnabled = process.env.E2E_AUTH_ENABLED === "true";
const fakeOnboardingProvider = process.env.E2E_FAKE_ONBOARDING_PROVIDER === "true";
const workDir = mkdtempSync(join(tmpdir(), "lt-e2e-"));

// Run outside the checkout so a developer's .env cannot supply app settings.
// uv still uses the project's dependencies and installed commands.
const serverEnv = {
  ...Object.fromEntries(Object.entries(process.env).filter(([name]) => !/^LAB_TRACKER_/i.test(name))),
  UV_PROJECT: repoRoot,
  LAB_TRACKER_ENVIRONMENT: "local",
  LAB_TRACKER_AUTH_ENABLED: authEnabled ? "true" : "false",
  LAB_TRACKER_E2E_FAKE_ONBOARDING_PROVIDER: fakeOnboardingProvider ? "true" : "false",
  LAB_TRACKER_DATABASE_URL: `sqlite+pysqlite:///${join(workDir, "e2e.db")}`,
  LAB_TRACKER_FILE_STORAGE_PATH: join(workDir, "file-storage"),
  LAB_TRACKER_NOTE_STORAGE_PATH: join(workDir, "note-storage"),
  LAB_TRACKER_AUTH_SECRET_KEY: "e2e-secret-key",
  // All browser tests register their own accounts from one loopback address.
  // Leave room for the full suite and retries on the disposable server.
  LAB_TRACKER_AUTH_RATE_LIMIT_ATTEMPTS: "50",
  // Do not inherit a developer machine's live-instance URL: invitation links
  // must remain inside the disposable server under test.
  LAB_TRACKER_PUBLIC_BASE_URL:
    process.env.E2E_PUBLIC_BASE_URL || `http://127.0.0.1:${port}`,
};
if (authEnabled && process.env.E2E_BOOTSTRAP_TOKEN) {
  serverEnv.LAB_TRACKER_BOOTSTRAP_ADMIN_TOKEN = process.env.E2E_BOOTSTRAP_TOKEN;
}

function run(cmd, args) {
  const result = spawnSync(cmd, args, { cwd: workDir, env: serverEnv, stdio: "inherit" });
  if (result.status !== 0) {
    throw new Error(`${cmd} ${args.join(" ")} failed (${result.status})`);
  }
}

let server = null;
function cleanup() {
  if (server && !server.killed) {
    try {
      server.kill("SIGTERM");
    } catch {
      // already gone
    }
  }
  rmSync(workDir, { recursive: true, force: true });
}
process.on("SIGTERM", () => {
  cleanup();
  process.exit(0);
});
process.on("SIGINT", () => {
  cleanup();
  process.exit(0);
});
process.on("exit", cleanup);

run("uv", ["run", "alembic", "-c", join(repoRoot, "alembic.ini"), "upgrade", "head"]);
// Seed a demo project (questions/notes/etc.) so routing/link flows have real
// rendered content to navigate. Auth-disabled runs act as the local admin.
if (!authEnabled) {
  run("uv", ["run", "lab-tracker", "seed-demo"]);
  run("uv", ["run", "python", join(repoRoot, "e2e/seed-graph-drafts.py")]);
}

server = spawn(
  "uv",
  [
    "run",
    "uvicorn",
    fakeOnboardingProvider
      ? "e2e.onboarding_fake_provider_app:app"
      : "lab_tracker.asgi:app",
    "--app-dir",
    repoRoot,
    "--host",
    "127.0.0.1",
    "--port",
    port,
  ],
  { cwd: workDir, env: serverEnv, stdio: "inherit" }
);
server.on("exit", (code) => {
  cleanup();
  process.exit(code ?? 0);
});
