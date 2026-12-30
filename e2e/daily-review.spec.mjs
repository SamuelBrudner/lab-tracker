import { expect, test } from "@playwright/test";

import { authEnabledBaseURL } from "../playwright.config.mjs";
import { OWNER, ownerApi, signIn } from "./auth.mjs";

test("retrying a failed draft lookup opens the saved capture from Daily Review", async ({
  page, request,
}, testInfo) => {
  const api = await ownerApi(request);
  const { project_id } = await api.create("/projects", {
    name: `Daily review recovery ${testInfo.repeatEachIndex}-${testInfo.retry}`,
  });
  const { note_id } = await api.create("/notes", {
    project_id,
    raw_content: "Does the protocol improve yield? When should we repeat the trial?",
  });
  const draft = await api.create(`/notes/${note_id}/graph-drafts`, {
    external_provider_acknowledged: true,
  });

  await page.route(
    url => url.pathname === "/graph-drafts" && url.searchParams.get("project_id") === project_id &&
      url.searchParams.get("status") === "ready",
    route => route.fulfill({ status: 503, json: { error: { message: "Drafts temporarily unavailable" } } }),
    { times: 1 },
  );
  await page.goto(authEnabledBaseURL + "/app/batches");
  await signIn(page, OWNER);
  await page.getByRole("combobox", { name: "Project", exact: true }).selectOption(project_id);
  await expect(page.getByText(/Drafts temporarily unavailable/)).toBeVisible();
  await expect(page.getByText("No single-capture drafts are waiting for review.")).toHaveCount(0);

  await page.getByRole("button", { name: "Retry loading drafts" }).click();
  await page.getByRole("button", { name: "Review draft" }).click();
  await expect(page).toHaveURL(url => url.pathname === `/app/graph-drafts/${draft.change_set_id}`);
  await expect(page.getByRole("region", { name: "Review triage" })).toBeVisible();
});

test("an owner can verify a withdrawal after a stale delegated curation reply", async ({
  page, request,
}, testInfo) => {
  const api = await ownerApi(request);
  const { project_id } = await api.create("/projects", {
    name: `Grant recovery ${testInfo.repeatEachIndex}-${testInfo.retry}`,
  });
  const path = `/projects/${project_id}/graph-draft-batch-settings/project-default`;
  const previous = await api.update(path, {
    delegated_curation: "organize",
    delegated_curation_acknowledged: true,
  });
  await page.goto(authEnabledBaseURL + "/app/batches");
  await signIn(page, OWNER);
  await page.getByRole("combobox", { name: "Project", exact: true }).selectOption(project_id);
  const policy = page.getByRole("combobox", { name: "Delegated curation" });
  await expect(policy).toHaveValue("organize");

  // The save reaches the server, but the owner receives the previous grant.
  await page.route(url => url.pathname === path, async route => {
    const saved = await route.fetch();
    await expect(saved).toBeOK();
    await route.fulfill({ response: saved, json: { data: previous } });
  }, { times: 1 });
  await policy.selectOption("off");
  await page.getByRole("button", { name: "Save delegated curation" }).click();
  await expect(page.getByText(/Could not confirm the delegated curation/)).toBeVisible();
  await page.getByRole("button", { name: "Reload delegated curation" }).click();
  await expect(policy).toBeEnabled();
  await expect(policy).toHaveValue("off");
  await expect(page.getByText(/^Granted /)).toHaveCount(0);
  expect((await api.get(path)).delegated_curation).toBe("off");
});
