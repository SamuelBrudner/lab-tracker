import { expect, test } from "@playwright/test";

import { authEnabledBaseURL } from "../playwright.config.mjs";
import { responseData } from "./auth.mjs";
import { loseReply, manualQueue, submit, workspace } from "./workspace.mjs";

// The server saves the record, but the browser never sees the first reply.
// A retry must find that same record. A new entry can repeat the same values.
async function checkRetry(page, project, { path, key, button, fill, message }) {
  const { api, project_id } = project;
  const ids = async () => {
    const records = await api.get(`${path}?project_id=${project_id}`);
    return records.map(record => record[key]).sort();
  };
  const before = await ids();
  await fill();
  const response = await loseReply(page, path, () => button.click());
  const id = (await responseData(response))[key];
  const once = [...before, id].sort();
  expect(await ids()).toEqual(once);

  const retried = await submit(page, path, button);
  await expect(page.getByText(message, { exact: true })).toBeVisible();
  expect(retried[key]).toBe(id);
  expect(await ids()).toEqual(once);

  await fill();
  const another = await submit(page, path, button);
  expect(another[key]).not.toBe(id);
  expect(await ids()).toEqual([...once, another[key]].sort());
  return api.get(`${path}/${id}`);
}

test("retrying a staged question keeps its type and both parents without duplicating it", async ({
  page, request,
}, testInfo) => {
  const project = await workspace(page, request, testInfo, "Question retry");
  await project.question("Was the sample mixed?");
  const other = await project.question("Did temperature affect yield?");
  const parents = [project.question_id, other.question_id];
  await project.open();
  const child = await checkRetry(page, project, {
    path: "/questions", key: "question_id", message: "Question staged.",
    button: page.getByRole("button", { name: "Stage question" }),
    async fill() {
      await page.getByLabel("Parent questions").selectOption(parents);
      await page.getByLabel("Question type").selectOption("method_dev");
      await page.getByLabel("Question text").fill("Did warming improve the yield?");
    },
  });
  expect(child.parent_question_ids.sort()).toEqual(parents.sort());
  expect(child.question_type).toBe("method_dev");
});

test("retrying a dataset keeps its primary and both secondary questions exactly once", async ({
  page, request,
}, testInfo) => {
  const project = await workspace(page, request, testInfo, "Dataset retry");
  const primary = await project.question("Is this sample stable?");
  const other = await project.question("Is the sample pure?");
  const secondary = [project.question_id, other.question_id];
  await project.open();
  const queue = await manualQueue(page, "Dataset");
  const saved = await checkRetry(page, project, {
    path: "/datasets", key: "dataset_id", message: "Dataset staged.",
    button: queue.getByRole("button", { name: "Stage dataset" }),
    async fill() {
      await queue.getByLabel("Primary question").selectOption(primary.question_id);
      await queue.getByLabel(/Secondary question IDs/).fill(secondary.join(", "));
    },
  });
  const links = saved.question_links.map(link => [link.role, link.question_id]);
  expect(links.sort()).toEqual([
    ["primary", primary.question_id], ...secondary.map(id => ["secondary", id]),
  ].sort());

  await page.goto(authEnabledBaseURL + "/app/datasets/" + saved.dataset_id);
  const questionLinks = page.getByRole("link", { name: "secondary", exact: true });
  await expect(questionLinks).toHaveCount(2);
  const expectedIds = page.getByText(new RegExp(`^(${secondary.join("|")})$`));
  const expected = await expectedIds.nth(1).textContent();
  await questionLinks.nth(1).click();
  await expect(page).toHaveURL(authEnabledBaseURL + "/app/questions/" + expected);
  await expect(page.getByText(expected, { exact: true })).toBeVisible();
});

test("retrying an analysis after a lost reply creates only one staged record", async ({
  page, request,
}, testInfo) => {
  const project = await workspace(page, request, testInfo, "Analysis retry");
  const { dataset_id } = await project.dataset();
  await project.open();
  const queue = await manualQueue(page, "Analysis");
  await checkRetry(page, project, {
    path: "/analyses", key: "analysis_id", message: "Analysis staged.",
    button: queue.getByRole("button", { name: "Stage analysis" }),
    async fill() {
      await queue.getByLabel("Datasets (multi-select)").selectOption(dataset_id);
      await queue.getByLabel(/code_version/).fill("deb123");
      await queue.getByLabel("method_hash").fill("yield-model");
    },
  });
});

test("retrying an unconfirmed session start opens only one session", async ({
  page, request,
}, testInfo) => {
  const project = await workspace(page, request, testInfo, "Session retry");
  await project.open();
  await checkRetry(page, project, {
    path: "/sessions", key: "session_id", message: "Session started.",
    button: page.getByRole("button", { name: "Start session" }),
    fill: () => page.getByLabel("Session type").selectOption("operational"),
  });
});

// Hold a real successful reply while the person begins the next entry.
async function saveWhileEditing(page, path, button, edit) {
  const ready = Promise.withResolvers();
  const release = Promise.withResolvers();
  await page.route(authEnabledBaseURL + path, async route => {
    const response = await route.fetch();
    ready.resolve();
    await release.promise;
    await route.fulfill({ response });
  }, { times: 1 });
  const saved = submit(page, path, button);
  await ready.promise;
  try {
    await edit();
  } finally {
    release.resolve();
  }
  return saved;
}

test("the next analysis is still ready to stage when a slow save finishes", async ({
  page, request,
}, testInfo) => {
  const { api, dataset, open } = await workspace(page, request, testInfo, "Slow analysis");
  const first = await dataset();
  const next = await dataset();
  await open();
  const queue = await manualQueue(page, "Analysis");
  const button = queue.getByRole("button", { name: "Stage analysis" });
  async function fill(datasetId, version) {
    await queue.getByLabel("Datasets (multi-select)").selectOption(datasetId);
    await queue.getByLabel(/code_version/).fill(version);
    await queue.getByLabel("method_hash").fill("model-" + version);
    await queue.getByLabel(/environment_hash/).fill("env-" + version);
  }
  await fill(first.dataset_id, "abc123");
  const saved = await saveWhileEditing(page, "/analyses", button, () => fill(next.dataset_id, "def456"));
  await expect(page.getByText("Analysis staged.", { exact: true })).toBeVisible();
  await expect(button).toBeEnabled();
  const second = await submit(page, "/analyses", button);
  expect((await api.get("/analyses/" + saved.analysis_id)).dataset_ids).toEqual([first.dataset_id]);
  expect(await api.get("/analyses/" + second.analysis_id)).toMatchObject({
    dataset_ids: [next.dataset_id], code_version: "def456",
    method_hash: "model-def456", environment_hash: "env-def456",
  });
});

test("a slow dataset save preserves the next secondary question", async ({
  page, request,
}, testInfo) => {
  const { api, question, question_id, open } = await workspace(page, request, testInfo, "Slow dataset");
  const first = await question("What was the pH?");
  const next = await question("What was the temperature?");
  await open();
  const queue = await manualQueue(page, "Dataset");
  const button = queue.getByRole("button", { name: "Stage dataset" });
  const secondary = queue.getByLabel(/Secondary question IDs/);
  await queue.getByLabel("Primary question").selectOption(question_id);
  await secondary.fill(first.question_id);
  const saved = await saveWhileEditing(page, "/datasets", button, () => secondary.fill(next.question_id));
  await expect(page.getByText("Dataset staged.", { exact: true })).toBeVisible();
  const second = await submit(page, "/datasets", button);
  for (const [record, link] of [[saved, first], [second, next]]) {
    const read = await api.get("/datasets/" + record.dataset_id);
    expect(read.question_links.filter(q => q.role === "secondary").map(q => q.question_id))
      .toEqual([link.question_id]);
  }
});

test("unfinished dataset links stay in their own project", async ({ page, request }, testInfo) => {
  const { api, project_id, question, question_id, open } = await workspace(page, request, testInfo, "Original");
  const other = await question("How much remained?");
  const next = await api.create("/projects", { name: "Separate dataset project" });
  const primary = await api.create("/questions", {
    project_id: next.project_id, text: "Did the trial finish?", question_type: "descriptive", status: "active",
  });
  await open();
  const queue = await manualQueue(page, "Dataset");
  const secondary = queue.getByLabel(/Secondary question IDs/);
  await queue.getByLabel("Primary question").selectOption(question_id);
  await secondary.fill(other.question_id);
  await page.getByLabel("Active project").selectOption(next.project_id);
  await expect(queue.getByLabel("Primary question")).toHaveValue(primary.question_id);
  await expect(secondary).toHaveValue("");
  const saved = await submit(page, "/datasets", queue.getByRole("button", { name: "Stage dataset" }));
  const read = await api.get("/datasets/" + saved.dataset_id);
  expect(read.project_id).toBe(next.project_id);
  expect(read.question_links.map(link => link.question_id)).toEqual([primary.question_id]);
  await page.getByLabel("Active project").selectOption(project_id);
  await expect(queue.getByLabel("Primary question")).toHaveValue(question_id);
  await expect(secondary).toHaveValue(other.question_id);
});

test("a slow save keeps the next question's shared hypothesis and parents", async ({
  page, request,
}, testInfo) => {
  const project = await workspace(page, request, testInfo, "Slow question");
  const other = await project.question("Was the buffer mixed?");
  const parents = [project.question_id, other.question_id];
  await project.open();
  const text = page.getByLabel("Question text");
  const button = page.getByRole("button", { name: "Stage question" });
  const hypothesis = "Warming changes the sample.";
  await text.fill("Does warming change yield?");
  await page.getByLabel("Hypothesis (optional)").fill(hypothesis);
  await page.getByLabel("Parent questions").selectOption(parents);
  const next = "Does warming change pH?";
  await saveWhileEditing(page, "/questions", button, () => text.fill(next));
  const second = await submit(page, "/questions", button);
  const saved = await project.api.get("/questions/" + second.question_id);
  expect(saved).toMatchObject({ text: next, hypothesis });
  expect(saved.parent_question_ids.sort()).toEqual(parents.sort());
});

test("a slow save keeps the next project's shared description", async ({
  page, request,
}, testInfo) => {
  const { open, api } = await workspace(page, request, testInfo, "Slow project");
  await open();
  const name = page.getByLabel("Name", { exact: true });
  const create = page.getByRole("button", { name: "Create project", exact: true });
  const description = "Compare two storage temperatures.";
  await name.fill("Trial one");
  await page.getByLabel("Description", { exact: true }).fill(description);
  await saveWhileEditing(page, "/projects", create, () => name.fill("Trial two"));
  const second = await submit(page, "/projects", create);
  expect(await api.get("/projects/" + second.project_id)).toMatchObject({
    name: "Trial two", description,
  });
});

for (const { kind, path, label, button, message, field } of [
  {
    kind: "question", path: "/questions", label: "Question text", button: "Stage question",
    message: "Question staged.", field: "text",
  },
  {
    kind: "note", path: "/notes", label: "Raw note text", button: "Save text note",
    message: "Text note added.", field: "raw_content",
  },
]) {
  test(`saving a ${kind} after a project switch clears only the saved draft`, async ({
    page, request,
  }, testInfo) => {
    const { api, project_id, open } = await workspace(page, request, testInfo, "Late " + kind);
    const other = await api.create("/projects", { name: "Unfinished " + kind });
    await open();
    const editor = page.getByRole("textbox", { name: label, exact: true });
    const project = page.getByLabel("Active project");
    const restore = page.getByRole("button", { name: "Restore them" });
    const text = "Was the sample cold?";
    const draft = "Another unfinished entry";
    await editor.fill(text);
    await saveWhileEditing(page, path, page.getByRole("button", { name: button }), async () => {
      await project.selectOption(other.project_id);
      await expect(editor).toHaveValue("");
      await editor.fill(draft);
    });
    await expect(page.getByText(message, { exact: true })).toBeVisible();
    await project.selectOption(project_id);
    await expect(page.getByText(text, { exact: true }).first()).toBeVisible();
    await expect(editor).toHaveValue("");
    await expect(restore).toHaveCount(0);
    const records = await api.get(`${path}?project_id=${project_id}`);
    expect(records.filter(record => record[field] === text)).toHaveLength(1);

    await page.reload();
    await project.selectOption(other.project_id);
    await restore.click();
    await expect(editor).toHaveValue(draft);
  });
}

test("a quick note retry still finds the original after saving in another project", async ({
  page, request,
}, testInfo) => {
  const { api, project_id, open } = await workspace(page, request, testInfo, "Interrupted note");
  const other = await api.create("/projects", { name: "Other note project" });
  await open();
  const editor = page.getByRole("textbox", { name: "Raw note text", exact: true });
  const button = page.getByRole("button", { name: "Save text note" });
  const project = page.getByLabel("Active project");
  const notes = id => api.get("/notes?project_id=" + id);
  const text = "Ready for imaging";
  await editor.fill(text);
  const original = await responseData(await loseReply(page, "/notes", () => button.click()));
  await expect(button).toBeEnabled();
  await project.selectOption(other.project_id);
  await expect(editor).toHaveValue("");
  await editor.fill("Stored at room temperature");
  await submit(page, "/notes", button);
  await expect(editor).toHaveValue("");
  await project.selectOption(project_id);
  await expect(editor).toHaveValue(text);
  const retry = await submit(page, "/notes", button);
  expect(retry.note_id).toBe(original.note_id);
  expect(await notes(project_id)).toMatchObject([{ note_id: original.note_id, raw_content: text }]);
  expect(await notes(other.project_id)).toMatchObject([{ raw_content: "Stored at room temperature" }]);

  await expect(editor).toHaveValue("");
  await editor.fill(text);
  const another = await submit(page, "/notes", button);
  expect(another.note_id).not.toBe(original.note_id);
  expect(await notes(project_id)).toHaveLength(2);
});

test("a scientific session retry keeps its nondefault question after visiting an empty project", async ({
  page, request,
}, testInfo) => {
  const { api, question, question_id, project_id, open } = await workspace(page, request, testInfo, "Session project");
  const alternative = await question("Was the sample stable?");
  const other = await api.create("/projects", { name: "No questions" });
  await open();
  const primary = page.getByLabel("Primary question (required)");
  const start = page.getByRole("button", { name: "Start session" });
  const project = page.getByLabel("Active project");
  await expect(start).toBeEnabled();
  const chosen = await primary.inputValue() === question_id ? alternative.question_id : question_id;
  await primary.selectOption(chosen);
  const original = await responseData(await loseReply(page, "/sessions", () => start.click()));
  await expect(start).toBeEnabled();
  await project.selectOption(other.project_id);
  await expect(primary).toBeDisabled();
  await project.selectOption(project_id);
  await expect(primary).toHaveValue(chosen);
  const retry = await submit(page, "/sessions", start);
  expect(retry.session_id).toBe(original.session_id);
  expect(await api.get("/sessions?project_id=" + project_id)).toMatchObject([
    { session_id: original.session_id, primary_question_id: chosen },
  ]);
});

test("leaving phone capture while saving retires only the confirmed draft", async ({
  page, request,
}, testInfo) => {
  const { api, open, project_id } = await workspace(page, request, testInfo, "Leave capture");
  await open();
  const phone = page.getByRole("button", { name: "Phone capture" });
  const editor = page.getByLabel("Message or hint");
  const save = page.getByRole("button", { name: "Save capture" });
  const text = "After cooling for ten minutes";
  await phone.click();
  await editor.fill(text);
  await saveWhileEditing(page, "/notes", save, async () => {
    await page.getByRole("button", { name: "Workspace", exact: true }).click();
    await expect(page.getByRole("heading", { name: "Note Capture" })).toBeVisible();
  });
  await expect(page.getByText("Capture saved for review.", { exact: true })).toBeVisible();
  await phone.click();
  await expect(editor).toBeEnabled();
  await expect(page.getByText(text, { exact: true }).first()).toBeVisible();
  await expect(page.getByRole("button", { name: "Restore them" })).toHaveCount(0);
  expect(await api.get("/notes?project_id=" + project_id)).toMatchObject([{ raw_content: text }]);
});

test("a session can be closed safely after a slow promotion", async ({ page, request }, testInfo) => {
  const { api, open, project_id, question_id } = await workspace(page, request, testInfo, "Slow promotion");
  const { session_id } = await api.create("/sessions", { project_id, session_type: "operational" });
  const path = "/sessions/" + session_id;
  await open();
  await page.goto(authEnabledBaseURL + "/app" + path);
  const promote = page.getByRole("button", { name: "Promote to scientific" });
  const close = page.getByRole("button", { name: "Close session" });
  await saveWhileEditing(page, path + "/promote", promote, () => expect(close).toBeDisabled());
  await close.click();
  await expect(page.getByText("closed", { exact: true })).toBeVisible();
  await expect(page.getByText("scientific", { exact: true })).toBeVisible();
  await expect(close).toHaveCount(0);
  expect(await api.get(path)).toMatchObject({
    status: "closed", session_type: "scientific", primary_question_id: question_id,
  });
});

test("a slow transcript save prevents a duplicate submit and allows a later correction", async ({
  page, request,
}, testInfo) => {
  const { api, open, project_id } = await workspace(page, request, testInfo, "Transcript corrections");
  const { note_id } = await api.create("/notes", { project_id, raw_content: "Cooling time" });
  const path = "/notes/" + note_id;
  await open();
  await page.goto(authEnabledBaseURL + "/app" + path);
  const detail = page.getByRole("article").filter({ has: page.getByRole("heading", { name: "Note Detail" }) });
  const editor = detail.getByRole("textbox");
  const save = detail.getByRole("button", { name: "Save transcript" });
  await editor.fill("Five minutes");
  const ready = Promise.withResolvers();
  const release = Promise.withResolvers();
  await page.route(authEnabledBaseURL + path, async route => {
    if (route.request().method() === "PATCH") {
      ready.resolve();
      await release.promise;
    }
    await route.continue();
  });
  await save.click();
  await ready.promise;
  try {
    await expect(save).toBeDisabled();
    await expect(editor).toBeDisabled();
  } finally {
    release.resolve();
  }
  await editor.fill("Fifteen minutes");
  await save.click();
  await expect(editor).toBeEnabled();
  await page.reload();
  await expect(editor).toHaveValue("Fifteen minutes");
  expect((await api.get(path)).transcribed_text).toBe("Fifteen minutes");
});

test("leaving a note during drafting keeps the chosen project open and saves one review", async ({
  page, request,
}, testInfo) => {
  const { api, open, project_id } = await workspace(page, request, testInfo, "Slow draft");
  const { note_id } = await api.create("/notes", {
    project_id, raw_content: "Does the protocol improve yield? When should we repeat the trial?",
  });
  await open();
  await page.goto(authEnabledBaseURL + "/app/notes/" + note_id);
  await page.getByLabel(/I consent to send this note/).check();
  const draft = page.getByRole("button", { name: "Draft graph update" });
  const result = await saveWhileEditing(page, `/notes/${note_id}/graph-drafts`, draft, async () => {
    await expect(draft).toBeDisabled();
    await page.getByRole("button", { name: "Set active project" }).click();
    await expect(page.getByLabel("Active project")).toHaveValue(project_id);
  });
  const reviews = await api.get(`/graph-drafts?source_note_id=${note_id}`);
  expect(reviews.map(review => review.change_set_id)).toEqual([result.change_set_id]);
  await expect(page.getByLabel("Active project")).toHaveValue(project_id);
  await page.reload();
  await expect(page.getByLabel("Active project")).toBeVisible();
});
