import { expect, test } from "@playwright/test";

import { authEnabledBaseURL } from "../playwright.config.mjs";
import { responseData, waitForPost } from "./auth.mjs";
import { loseReply, workspace } from "./workspace.mjs";

const button = (page, name) => page.getByRole("button", { name, exact: true });
const selectProject = (page, id) => page.getByLabel("Active project").selectOption(id);

async function submit(page, path, action) {
  const saved = waitForPost(page, path);
  await button(page, action).click();
  const response = await saved;
  expect(response.ok()).toBeTruthy();
  return responseData(response);
}

for (const { path, label, action, id } of [
  { path: "/notes", label: "Raw note text", action: "Save text note", id: "note_id" },
  { path: "/questions", label: "Question text", action: "Stage question", id: "question_id" },
]) {
  test(`restoring ${label} after a lost reply finds the original record`, async ({
    page, request,
  }, testInfo) => {
    const p = await workspace(page, request, testInfo, "Restored " + path.slice(1));
    const other = await p.question("What was the starting temperature?");
    const parents = [p.question_id, other.question_id].sort();
    const text = "Did the sample stay warm?";
    const hypothesis = "Insulation prevents cooling.";
    const editor = page.getByRole("textbox", { name: label, exact: true });
    await p.open();
    await editor.fill(text);
    if (path === "/questions") {
      await page.getByLabel("Question type").selectOption("method_dev");
      await page.getByLabel("Parent questions").selectOption(parents);
      await page.getByLabel("Hypothesis (optional)").fill(hypothesis);
    }
    const lost = await loseReply(page, path, () => button(page, action).click());
    const original = await responseData(lost);
    await expect(button(page, action)).toBeEnabled();
    await page.reload();
    await selectProject(page, p.project_id);
    await button(page, "Restore them").click();
    await expect(editor).toHaveValue(text);
    if (path === "/questions") {
      await expect(page.getByLabel("Question type")).toHaveValue("method_dev");
      await expect(page.getByLabel("Hypothesis (optional)")).toHaveValue(hypothesis);
      await expect(page.getByLabel("Parent questions").getByRole("option", { selected: true })).toHaveCount(2);
    }
    const retry = await submit(page, path, action);
    expect(retry[id]).toBe(original[id]);
    const records = await p.api.get(path + "?project_id=" + p.project_id);
    const matches = records.filter(record => (record.raw_content || record.text) === text);
    expect(matches.map(record => record[id])).toEqual([original[id]]);
    if (path === "/questions") {
      const saved = await p.api.get("/questions/" + original[id]);
      expect(saved).toMatchObject({ hypothesis, question_type: "method_dev" });
      expect(saved.parent_question_ids.sort()).toEqual(parents);
    }
    await expect(editor).toHaveValue("");
    await page.reload();
    await selectProject(page, p.project_id);
    await expect(editor).toBeEnabled();
    await expect(button(page, "Restore them")).toHaveCount(0);
  });
}

test("saving one tab's note preserves another tab's newer draft", async ({
  context, page, request,
}, testInfo) => {
  const { api, open, project_id } = await workspace(page, request, testInfo, "Parallel notes");
  await open();
  const other = await context.newPage();
  await other.goto(authEnabledBaseURL + "/app/");
  await selectProject(other, project_id);
  await page.getByRole("textbox", { name: "Raw note text", exact: true }).fill("Earlier note");
  await other.getByRole("textbox", { name: "Raw note text", exact: true }).fill("Later note");
  await submit(page, "/notes", "Save text note");
  await expect(page.getByRole("textbox", { name: "Raw note text", exact: true })).toHaveValue("");
  await other.reload();
  await selectProject(other, project_id);
  await button(other, "Restore them").click();
  await expect(other.getByRole("textbox", { name: "Raw note text", exact: true })).toHaveValue("Later note");
  expect(await api.get("/notes?project_id=" + project_id)).toMatchObject([{ raw_content: "Earlier note" }]);
});

test("an unconfirmed file can be retried after a switch or saved as a separate note", async ({
  page, request,
}, testInfo) => {
  const { api, open, project_id } = await workspace(page, request, testInfo, "Unconfirmed file");
  const other = await api.create("/projects", { name: "Other upload project" });
  const file = { name: "sample.txt", mimeType: "text/plain", buffer: Buffer.from("14 degrees") };
  const path = "/notes/upload-file";
  const upload = "Upload note file";
  const picker = page.getByLabel("Select file", { exact: true });
  const startNew = button(page, "Start a new upload");
  const loseUpload = async () => {
    await picker.setInputFiles(file);
    const lost = await loseReply(page, path, () => button(page, upload).click());
    await expect(startNew).toBeEnabled();
    return (await responseData(lost)).note_id;
  };
  await open();
  const first = await loseUpload();
  await selectProject(page, other.project_id);
  await expect(startNew).toHaveCount(0);
  await selectProject(page, project_id);
  await expect(startNew).toBeVisible();
  await picker.setInputFiles(file);
  expect((await submit(page, path, upload)).note_id).toBe(first);
  await expect(startNew).toHaveCount(0);
  expect(await api.get("/notes?project_id=" + project_id)).toHaveLength(1);

  const second = await loseUpload();
  await startNew.click();
  const third = await submit(page, path, upload);
  await expect(picker).toBeEnabled();
  const fourth = await loseUpload();
  const revised = Buffer.from("19 degrees");
  await picker.setInputFiles({ ...file, buffer: revised });
  const fifth = await submit(page, path, upload);
  const files = await api.get("/notes?project_id=" + project_id);
  expect(files.map(n => n.note_id).sort()).toEqual([first, second, third.note_id, fourth, fifth.note_id].sort());
  expect(await (await api.download("/notes/" + fifth.note_id + "/raw")).body()).toEqual(revised);
  expect(await (await api.download("/notes/" + first + "/raw")).body()).toEqual(file.buffer);
  expect(await api.get("/notes?project_id=" + other.project_id)).toEqual([]);
});
