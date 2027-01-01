import { expect, test } from "@playwright/test";

import { authEnabledBaseURL } from "../playwright.config.mjs";
import { OWNER, ownerApi, signIn } from "./auth.mjs";

test("changing review timing preserves a newer pause and narrower sharing policy", async ({
  page, request,
}, testInfo) => {
  const api = await ownerApi(request);
  const { project_id } = await api.create("/projects", {
    name: `Personal timing ${testInfo.repeatEachIndex}-${testInfo.retry}`,
  });
  const path = `/projects/${project_id}/graph-draft-batch-settings`;
  await api.update(path, {
    enabled: true, external_context_policy: "project_notes",
    external_provider_acknowledged: true, run_at_local_time: "18:00",
  });
  await page.goto(authEnabledBaseURL + "/app/batches");
  await signIn(page, OWNER);
  await page.getByRole("combobox", { name: "Project", exact: true }).selectOption(project_id);
  const policy = page.getByLabel("Context sent to the AI provider");
  const enabled = page.getByRole("checkbox", { name: "Enabled", exact: true });
  await expect(policy).toHaveValue("project_notes");
  await expect(enabled).toBeChecked();
  await page.getByLabel("Local run time").fill("07:30");

  // The same person paused their schedule and limited sharing on another device.
  await api.update(path, { enabled: false, external_context_policy: "own_notes_only" });
  await page.getByRole("button", { name: "Save cadence" }).click();
  await expect(page.getByText("Daily review schedule updated.")).toBeVisible();
  expect(await api.get(path)).toMatchObject({
    enabled: false, external_context_policy: "own_notes_only", run_at_local_time: "07:30",
  });
  await expect(policy).toHaveValue("own_notes_only");
  await expect(enabled).not.toBeChecked();
  await expect(page.getByLabel("Local run time")).toHaveValue("07:30");
});
