import { expect, test } from "@playwright/test";

import { authEnabledBaseURL } from "../playwright.config.mjs";
import { OWNER, ownerApi, responseData, signIn, waitForPost } from "./auth.mjs";

test("a promoted member can stage a file and retry a rejected dataset commit", async ({
  page, request,
}, testInfo) => {
  const api = await ownerApi(request);
  const suffix = `${testInfo.repeatEachIndex}-${testInfo.retry}`;
  const account = {
    username: `e2e-member-${suffix}`,
    password: "E2e-project-member-password-2026!",
    role: "editor",
  };
  const member = await api.create("/auth/register", account);
  const project = await api.create("/projects", { name: `Workspace permissions ${suffix}` });
  const question = await api.create("/questions", {
    project_id: project.project_id,
    text: "Can this measurement be repeated?",
    question_type: "descriptive",
    status: "active",
  });
  const membersPath = `/projects/${project.project_id}/members`;
  await api.create(membersPath, { user_id: member.user.user_id, role: "viewer" });

  await page.goto(`${authEnabledBaseURL}/app/`);
  await signIn(page, OWNER);
  await page.getByLabel("Active project").selectOption(project.project_id);
  const row = page.getByRole("article").filter({
    has: page.getByText(account.username, { exact: true }),
    hasNot: page.getByRole("heading", { name: "Dashboard" }),
  });
  const role = row.getByRole("combobox");
  await expect(role).toHaveValue("viewer");
  await page.route(authEnabledBaseURL + membersPath + "/" + member.user.user_id,
    route => route.fulfill({ status: 403, json: { error: { message: "Role change denied" } } }),
    { times: 1 });
  await role.selectOption("contributor");
  await expect(page.getByText("Role change denied", { exact: true })).toBeVisible();
  await expect(role).toHaveValue("viewer");

  await role.selectOption("contributor");
  await expect(role).toHaveValue("contributor");
  await page.reload();
  await page.getByLabel("Active project").selectOption(project.project_id);
  await expect(role).toHaveValue("contributor");

  await page.getByRole("button", { name: "Sign out" }).click();
  await signIn(page, account);
  await page.getByLabel("Active project").selectOption(project.project_id);
  const queue = page.getByRole("article").filter({
    has: page.getByRole("heading", { name: "Dataset Queue" }),
  });
  await queue.getByText("Manual staging (advanced)").click();
  await queue.getByLabel("Primary question").selectOption(question.question_id);
  const staged = waitForPost(page, "/datasets");
  await queue.getByRole("button", { name: "Stage dataset" }).click();
  const dataset = await responseData(await staged);
  await expect(queue.getByText(dataset.dataset_id, { exact: true })).toBeVisible();
  await queue.getByRole("button", { name: "Manage files" }).click();
  const filename = "trial.csv";
  await queue.getByLabel("Attach file(s)").setInputFiles({
    name: filename, mimeType: "text/csv", buffer: Buffer.from("id,value\n1,42\n"),
  });
  await expect(queue.getByText(filename, { exact: true })).toBeVisible();
  const datasetPath = `/datasets/${dataset.dataset_id}`;
  await page.route(authEnabledBaseURL + datasetPath,
    route => route.fulfill({ status: 409, json: { error: { message: "Dataset commit rejected" } } }),
    { times: 1 });
  const commit = queue.getByRole("button", { name: "Commit dataset" });
  await commit.click();
  await expect(page.getByText("Dataset commit rejected", { exact: true })).toBeVisible();
  await expect(queue.getByText(filename, { exact: true })).toBeVisible();
  await commit.click();
  await expect(page.getByText("Dataset committed.", { exact: true })).toBeVisible();
  await expect(queue.getByText("No staged datasets for this project.")).toBeVisible();

  await page.goto(authEnabledBaseURL + "/app" + datasetPath);
  await expect(page.getByText(dataset.dataset_id, { exact: true })).toBeVisible();
  await expect(page.getByText("committed", { exact: true })).toBeVisible();
  await expect(page.getByText(filename, { exact: true })).toBeVisible();
  await expect(page.getByText(question.question_id, { exact: true })).toBeVisible();
});

test("creating another project adds it to an open portfolio without a page reload", async ({
  page, request,
}, testInfo) => {
  const api = await ownerApi(request);
  const suffix = `${testInfo.repeatEachIndex}-${testInfo.retry}`;
  const first = await api.create("/projects", { name: `First portfolio project ${suffix}` });
  await api.create("/projects", { name: `Second portfolio project ${suffix}` });
  await page.goto(authEnabledBaseURL + "/app/");
  await signIn(page, OWNER);
  const portfolio = page.getByRole("article").filter({
    has: page.getByRole("heading", { name: "Portfolio Home" }),
  });
  await expect(portfolio.getByText(first.name, { exact: true })).toBeVisible();

  const name = `New portfolio project ${suffix}`;
  await page.getByLabel("Name", { exact: true }).fill(name);
  const created = waitForPost(page, "/projects");
  await page.getByRole("button", { name: "Create project", exact: true }).click();
  const project = await responseData(await created);
  const active = page.getByLabel("Active project");
  await expect(active).toHaveValue(project.project_id);
  await active.selectOption(first.project_id);
  const added = portfolio.getByRole("article").filter({ hasText: name });
  await added.getByRole("button", { name: "Open project" }).click();
  await expect(active).toHaveValue(project.project_id);
});
