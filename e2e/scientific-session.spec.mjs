import { expect, test } from "@playwright/test";

import { authEnabledBaseURL } from "../playwright.config.mjs";
import { ownerSession, responseData, waitForPost } from "./auth.mjs";

test("a retried activation can be selected and saved as a session's primary question", async ({
  context, page, request,
}, testInfo) => {
  const api = await ownerSession(page, request);
  const project = await api.create("/projects", {
    name: `Session questions ${testInfo.repeatEachIndex}-${testInfo.retry}`,
  });
  await page.reload();
  await page.getByLabel("Active project").selectOption(project.project_id);
  const activate = page.getByRole("button", { name: "Commit (activate)" });
  const created = new Map();
  for (const text of ["Does the first trial repeat?", "Does the second trial repeat?"]) {
    await page.getByLabel("Question text").fill(text);
    const staged = waitForPost(page, "/questions");
    await page.getByRole("button", { name: "Stage question" }).click();
    const question = await responseData(await staged);
    const path = `/questions/${question.question_id}`;
    expect(question.status).toBe("staged");
    if (!created.size) {
      await page.route(authEnabledBaseURL + path,
        route => route.fulfill({ status: 403, json: { error: { message: "Activation denied" } } }),
        { times: 1 });
      await activate.click();
      await expect(page.getByText("Activation denied", { exact: true })).toBeVisible();
      expect((await api.get(path)).status).toBe("staged");
    }
    await activate.click();
    await expect(activate).toHaveCount(0);
    expect(await api.get(path)).toMatchObject({ status: "active", text, project_id: project.project_id });
    created.set(question.question_id, text);
  }

  await page.reload();
  await page.getByLabel("Active project").selectOption(project.project_id);
  await page.getByLabel("Session type").selectOption("scientific");
  const primary = page.getByLabel("Primary question (required)");
  const choices = primary.locator("option").filter({ hasText: /trial repeat/ });
  await expect(choices).toHaveCount(2);
  const selected = await choices.nth(1).getAttribute("value");
  expect(await choices.nth(1).textContent()).toBe(created.get(selected));
  await primary.selectOption(selected);
  const start = page.getByRole("button", { name: "Start session" });
  await page.route(authEnabledBaseURL + "/sessions",
    route => route.fulfill({ status: 403, json: { error: { message: "Session start denied" } } }),
    { times: 1 });
  await start.click();
  await expect(page.getByText("Session start denied", { exact: true })).toBeVisible();
  await expect(page.getByText("No active sessions for this project.")).toBeVisible();
  expect(await api.get(`/sessions?project_id=${project.project_id}&status=active`)).toEqual([]);

  await start.click();
  const link = page.getByRole("link", { name: "Scientific session" });
  await expect(link).toBeVisible();
  const detail = await context.newPage();
  await detail.goto(new URL(await link.getAttribute("href"), page.url()).href);
  await expect(detail.getByRole("link", { name: created.get(selected) }))
    .toHaveAttribute("href", `/app/questions/${selected}`);
});
