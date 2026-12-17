import { expect, test } from "@playwright/test";

import { authEnabledBaseURL } from "../playwright.config.mjs";
import { OWNER, ownerApi, signIn } from "./auth.mjs";

test("keeping a corrected decision accepts its evidence and leaves another decision open", async ({
  page, request,
}, testInfo) => {
  const api = await ownerApi(request);
  const { project_id } = await api.create("/projects", {
    name: `Review decisions ${testInfo.repeatEachIndex}-${testInfo.retry}`,
  });
  const { note_id } = await api.create("/notes", {
    project_id,
    raw_content: "Does the protocol improve yield? When should we repeat the trial?",
  });
  const draft = await api.create(`/notes/${note_id}/graph-drafts`, {
    external_provider_acknowledged: true,
  });
  const path = `/graph-drafts/${draft.change_set_id}`;
  await page.goto(authEnabledBaseURL + "/app" + path);
  await signIn(page, OWNER);
  const review = page.getByRole("region", { name: "Review triage" });
  await expect(review.getByText("2 decisions need your input")).toBeVisible();
  await review.getByRole("button", { name: "Correct", exact: true }).click();
  const question = review.locator(".review-proposal").filter({ hasText: "Proposed new question" });
  await question.getByText("Edit this proposal", { exact: true }).click();
  const edited = "Does the revised protocol improve yield?";
  await question.getByRole("textbox", { name: "Text", exact: true }).fill(edited);
  await review.getByRole("button", { name: "Keep this decision" }).click();
  await expect(review.getByText("1 decision needs your input")).toBeVisible();

  await page.reload();
  await expect(review.getByText("1 decision needs your input")).toBeVisible();
  await expect(review.getByText("When should we repeat the trial?", { exact: true }).first()).toBeVisible();
  const saved = await api.get(path);
  expect(saved.operations).toMatchObject([
    { operation_id: draft.operations[0].operation_id, status: "accepted", payload: { text: edited } },
    { operation_id: draft.operations[1].operation_id, entity_type: "note", status: "accepted" },
    { operation_id: draft.operations[2].operation_id, status: "proposed" },
  ]);
});
