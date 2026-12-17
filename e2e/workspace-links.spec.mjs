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
