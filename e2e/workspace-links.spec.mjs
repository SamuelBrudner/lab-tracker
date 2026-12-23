import { expect, test } from "@playwright/test";

import { authEnabledBaseURL } from "../playwright.config.mjs";
import { OWNER, responseData, signIn, waitForPost } from "./auth.mjs";
import { loseReply, workspace } from "./workspace.mjs";

test("retrying a suggested session attaches the day's captures once and keeps their original links", async ({
  page, request,
}, testInfo) => {
  const { api, project_id, question_id, dataset, open } = await workspace(page, request, testInfo, "Capture links");
  const { dataset_id } = await dataset();
  const targets = [
    { entity_type: "question", entity_id: question_id },
    { entity_type: "dataset", entity_id: dataset_id },
  ];
  const captures = [];
  const yesterday = new Date(Date.now() - 86_400_000);
  for (const minute of [5, 10, 15]) {
    yesterday.setUTCHours(12, minute, 0, 0);
    captures.push(await api.create("/notes", {
      project_id, raw_content: `Reading at minute ${minute}`, status: "staged",
      targets: captures.length === 0 ? targets : [],
      metadata: { captured_at: yesterday.toISOString() },
    }));
  }
  await open();
  const apply = page.getByRole("button", { name: "Apply and attach 3 captures" });
  const first = await responseData(await loseReply(page, "/sessions", () => apply.click()));
  await apply.click();
  await expect(page.getByText("Session recorded and captures attached.", { exact: true })).toBeVisible();
  const sessions = await api.get(`/sessions?project_id=${project_id}`);
  expect(sessions).toMatchObject([{ session_id: first.session_id, status: "closed" }]);
  const attached = { entity_type: "session", entity_id: sessions[0].session_id };
  for (const [index, capture] of captures.entries()) {
    const saved = await api.get("/notes/" + capture.note_id);
    const expected = index === 0 ? [...targets, attached] : [attached];
    expect(saved.targets).toHaveLength(expected.length);
    expect(saved.targets).toEqual(expect.arrayContaining(expected));
  }

  await page.goto(authEnabledBaseURL + "/app/sessions/" + attached.entity_id);
  const links = page.getByRole("link", { name: /^Reading at minute/ });
  await expect(links).toHaveCount(3);
  const selectedText = await links.nth(1).textContent();
  const second = captures.find(item => item.raw_content === selectedText);
  await links.nth(1).click();
  await expect(page).toHaveURL(authEnabledBaseURL + "/app/notes/" + second.note_id);
  await expect(page.getByText(second.raw_content, { exact: true })).toBeVisible();
});

test("refactoring a question keeps the chosen parents and moves only the selected children and notes", async ({
  page, request,
}, testInfo) => {
  const project = await workspace(page, request, testInfo, "Question refactor");
  const { api, project_id, question_id } = project;
  const children = [];
  const notes = [];
  const parents = [];
  for (const n of [1, 2, 3]) {
    const parent = await project.question(`Was batch ${n} ready?`);
    if (n !== 2) parents.push(parent.question_id);
    children.push(await project.question(`Did trial ${n} finish?`, [question_id]));
    notes.push(await api.create("/notes", {
      project_id, raw_content: `Trial ${n} report`,
      targets: [{ entity_type: "question", entity_id: question_id }],
    }));
  }
  await page.goto(authEnabledBaseURL + "/app/questions/" + question_id);
  await signIn(page, OWNER);
  await page.getByRole("button", { name: "Refactor question" }).click();
  await page.getByLabel("Replacement question text").fill("How did yield vary across runs?");
  await page.getByLabel("Replacement status").selectOption("active");
  await page.getByLabel("Replacement parents").selectOption(parents);
  await page.getByLabel("Refactor reason").fill("Compare the two complete trials.");
  for (const n of [1, 3]) {
    await page.getByLabel(`Did trial ${n} finish?`, { exact: true }).check();
    await page.getByLabel(`Trial ${n} report`, { exact: true }).check();
  }
  const saved = waitForPost(page, `/questions/${question_id}/refactor`);
  await page.getByRole("button", { name: "Create replacement" }).click();
  const { replacement_question } = await responseData(await saved);
  expect(replacement_question.question_id).not.toBe(question_id);
  const replacement = await api.get("/questions/" + replacement_question.question_id);
  expect(replacement.parent_question_ids.sort()).toEqual(parents.sort());
  for (const i of [0, 1, 2]) {
    const parent = i === 1 ? question_id : replacement_question.question_id;
    const child = await api.get("/questions/" + children[i].question_id);
    const note = await api.get("/notes/" + notes[i].note_id);
    expect(child.parent_question_ids).toEqual([parent]);
    expect(note.targets).toEqual([{ entity_type: "question", entity_id: parent }]);
  }
});

test("a question between two revisions links to both neighbors and explains each change", async ({
  page, request,
}, testInfo) => {
  const { api, question_id } = await workspace(page, request, testInfo, "Question history");
  async function revise(id, text, reason) {
    const result = await api.create(`/questions/${id}/refactor`, {
      reason, replacement: { text, status: "active", question_type: "descriptive" },
    });
    return result.replacement_question;
  }
  const original = await api.get("/questions/" + question_id);
  const middle = await revise(question_id, "Was it stable?", "Clarify the conditions.");
  const latest = await revise(middle.question_id, "What was the change?", "Choose a measure.");
  const path = authEnabledBaseURL + "/app/questions/";
  await page.goto(path + middle.question_id);
  await signIn(page, OWNER);
  await page.getByText("Refactor history", { exact: true }).click();
  for (const reason of ["Clarify the conditions.", "Choose a measure."]) {
    await expect(page.getByText(reason, { exact: true })).toBeVisible();
  }
  for (const neighbor of [original, latest]) {
    await page.getByRole("button", { name: neighbor.text, exact: true }).click();
    await expect(page).toHaveURL(path + neighbor.question_id);
    await expect(page.getByText(neighbor.text, { exact: true })).toBeVisible();
    await page.goBack();
    await expect(page).toHaveURL(path + middle.question_id);
  }
});

test("each recent note opens its own saved text", async ({ page, request }, testInfo) => {
  const { api, open, project_id } = await workspace(page, request, testInfo, "Recent notes");
  const notes = [];
  for (const raw_content of ["Morning readout", "Evening readout"]) {
    notes.push(await api.create("/notes", { project_id, raw_content }));
  }
  await open();
  for (const note of notes) {
    const card = page.getByRole("article", { name: note.raw_content, exact: true });
    await card.getByRole("button", { name: "Open note" }).click();
    await expect(page).toHaveURL(authEnabledBaseURL + "/app/notes/" + note.note_id);
    await expect(page.getByText(note.raw_content, { exact: true })).toBeVisible();
    await page.goBack();
    await page.getByLabel("Active project").selectOption(project_id);
  }
});

test("a late Apply keeps the other day's suggestion out of an empty project", async ({
  page, request,
}, testInfo) => {
  const { api, project_id, open } = await workspace(page, request, testInfo, "Two capture days");
  const other = await api.create("/projects", { name: "Empty destination" });
  for (const daysAgo of [1, 2]) {
    const date = new Date(Date.now() - daysAgo * 86_400_000);
    for (const minute of [5, 10, 15]) {
      date.setUTCHours(12, minute, 0, 0);
      await api.create("/notes", {
        project_id, raw_content: `Day ${daysAgo}, minute ${minute}`,
        metadata: { captured_at: date.toISOString() },
      });
    }
  }
  await open();
  const apply = page.getByRole("button", { name: "Apply", exact: true });
  await expect(apply).toHaveCount(2);
  const created = Promise.withResolvers();
  const release = Promise.withResolvers();
  await page.route(authEnabledBaseURL + "/sessions", async route => {
    const response = await route.fetch();
    created.resolve(await responseData(response));
    await release.promise;
    await route.fulfill({ response });
  }, { times: 1 });
  await apply.first().click();
  const { session_id } = await created.promise;
  const selected = page.getByLabel("Active project");
  const empty = page.waitForResponse(authEnabledBaseURL + "/projects/" + other.project_id + "/session-suggestions");
  const closed = page.waitForResponse(response =>
    response.url() === authEnabledBaseURL + "/sessions/" + session_id && response.request().method() === "PATCH"
  );
  try {
    await selected.selectOption(other.project_id);
    expect((await empty).ok()).toBeTruthy();
    await expect(apply).toHaveCount(0);
  } finally {
    release.resolve();
  }
  expect((await closed).ok()).toBeTruthy();
  expect(await api.get("/sessions?project_id=" + project_id)).toMatchObject([{ session_id, status: "closed" }]);
  expect(await api.get("/sessions?project_id=" + other.project_id)).toEqual([]);
  await expect(selected).toHaveValue(other.project_id);
  await expect(page.getByRole("article", { name: "Session suggestions" })).toHaveCount(0);
  await selected.selectOption(project_id);
  await expect(apply).toHaveCount(1);
});
