import { createHash } from "node:crypto";
import { expect, test } from "@playwright/test";

import { authEnabledBaseURL } from "../playwright.config.mjs";
import { responseData, waitForPost } from "./auth.mjs";
import { loseReply, manualQueue, workspace } from "./workspace.mjs";

const image = {
  name: "trial.png",
  mimeType: "image/png",
  buffer: Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=", "base64"),
};

test("a committed analysis keeps its selected datasets, code, method and environment", async ({
  page, request,
}, testInfo) => {
  const { api, dataset, open } = await workspace(page, request, testInfo, "Analysis inputs");
  const ids = [];
  for (const value of [1, 2, 3]) {
    const { dataset_id } = await dataset();
    const path = `/datasets/${dataset_id}`;
    await api.upload(path + "/files", {
      name: "data.csv", mimeType: "text/csv", buffer: Buffer.from(`yield\n${value}\n`),
    });
    await api.update(path, { status: "committed" });
    ids.push(dataset_id);
  }
  await open();
  const queue = await manualQueue(page, "Analysis");
  const selection = [ids[0], ids[2]].sort();
  const datasets = queue.getByLabel("Datasets (multi-select)");
  await expect(datasets.getByRole("option")).toHaveCount(3);
  await datasets.selectOption(selection);
  const run = {
    code_version: "aabc123", method_hash: "yield-comparison", environment_hash: "conda-lock-456",
  };
  await queue.getByLabel("code_version (git commit)").fill(run.code_version);
  await queue.getByLabel("method_hash").fill(run.method_hash);
  await queue.getByLabel("environment_hash (optional)").fill(run.environment_hash);
  const saved = waitForPost(page, "/analyses");
  await queue.getByRole("button", { name: "Stage analysis" }).click();
  const { analysis_id } = await responseData(await saved);
  const read = () => api.get(`/analyses/${analysis_id}`);
  const staged = await read();
  expect(staged).toMatchObject({ ...run, status: "staged" });
  expect(staged.dataset_ids.sort()).toEqual(selection);

  await queue.getByRole("button", { name: "Commit analysis" }).click();
  await expect(page.getByText("Analysis committed.", { exact: true })).toBeVisible();
  const committed = await read();
  expect(committed).toMatchObject({ ...run, status: "committed" });
  expect(committed.dataset_ids.sort()).toEqual(selection);
  await expect(queue.getByText("No staged analyses for this project.")).toBeVisible();
  await expect(queue.getByText(analysis_id, { exact: true })).toBeVisible();

  const labels = queue.getByText(new RegExp(`^(${selection.join("|")})$`));
  await expect(labels).toHaveCount(2);
  const second = await labels.nth(1).textContent();
  await queue.getByRole("button", { name: "View dataset" }).nth(1).click();
  await expect(page).toHaveURL(authEnabledBaseURL + "/app/datasets/" + second);
  await expect(page.getByText(second, { exact: true })).toBeVisible();
  const hash = createHash("sha256").update(`yield\n${ids.indexOf(second) + 1}\n`).digest("hex");
  await expect(page.getByText("sha256: " + hash)).toBeVisible();
});

test("a file note keeps its image, transcript and selected question", async ({
  page, request,
}, testInfo) => {
  const { api, question, open } = await workspace(page, request, testInfo, "Note targets");
  const { question_id } = await question("Did the second trial reproduce the first?");
  await open();
  await page.getByLabel("Select file", { exact: true }).setInputFiles(image);
  await page.getByLabel("Link to active question").selectOption(question_id);
  const transcript = "Trial two at 15 degrees";
  await page.getByLabel("Manual transcript (optional)").fill(transcript);
  const saved = waitForPost(page, "/notes/upload-file");
  await page.getByRole("button", { name: "Upload note file" }).click();
  const { note_id } = await responseData(await saved);
  await expect(page.getByText("Note file uploaded.", { exact: true })).toBeVisible();
  const note = await api.get(`/notes/${note_id}`);
  expect(note.transcribed_text).toBe(transcript);
  expect(note.targets).toEqual([{ entity_type: "question", entity_id: question_id }]);
  expect(note.raw_asset).toMatchObject({ filename: image.name, content_type: image.mimeType });
  const download = await api.download(`/notes/${note_id}/raw`);
  expect(await download.body()).toEqual(image.buffer);
});

test("removing one uploaded dataset file leaves the other intact after reload", async ({
  page, request,
}, testInfo) => {
  const { api, project_id, dataset, open } = await workspace(page, request, testInfo, "File removal");
  const { dataset_id } = await dataset();
  await open();
  const files = `/datasets/${dataset_id}/files`;
  const manage = page.getByRole("button", { name: "Manage files" });
  await manage.click();
  const discarded = { name: "old.csv", mimeType: "text/csv", buffer: Buffer.from("yield\n4\n") };
  await page.getByLabel("Attach file(s)").setInputFiles([image, discarded]);
  await expect(page.getByText("2 attached", { exact: true })).toBeVisible();
  const before = await api.get(files);
  expect(before.map(file => file.path).sort()).toEqual([discarded.name, image.name]);
  const kept = before.find(file => file.path === image.name);
  const old = page.locator(".item").filter({
    has: page.getByText(discarded.name, { exact: true }),
    hasNot: page.getByText(image.name, { exact: true }),
  });
  await old.getByRole("button", { name: "Remove file" }).click();
  await expect(page.getByText("Dataset file removed.", { exact: true })).toBeVisible();

  await page.reload();
  await page.getByLabel("Active project").selectOption(project_id);
  await manage.click();
  await expect(page.getByText(image.name, { exact: true })).toBeVisible();
  await expect(page.getByText(discarded.name, { exact: true })).toHaveCount(0);
  expect(await api.get(files)).toEqual([kept]);
  const download = await api.download(`${files}/${kept.file_id}/download`);
  expect(download.headers()["content-type"]).toBe(image.mimeType);
  expect(await download.body()).toEqual(image.buffer);
});

test("closing the second active session leaves the first open", async ({ page, request }, testInfo) => {
  const { api, project_id, open } = await workspace(page, request, testInfo, "Close one session");
  for (const hour of ["10", "11"]) {
    await api.create("/sessions", {
      project_id, session_type: "operational", started_at: `2026-01-12T${hour}:00:00Z`,
    });
  }
  await open();
  const links = page.getByRole("link", { name: "Operational session" });
  await expect(links).toHaveCount(2);
  const [first, second] = await links.evaluateAll(items =>
    items.map(item => new URL(item.href).pathname.split("/").pop())
  );
  await page.getByRole("button", { name: "Close session" }).nth(1).click();
  await expect(page.getByText("Session closed.", { exact: true })).toBeVisible();
  expect((await api.get("/sessions/" + second)).status).toBe("closed");
  expect((await api.get("/sessions/" + first)).status).toBe("active");
  await expect(links).toHaveCount(1);
  await expect(links).toHaveAttribute("href", new RegExp(first + "$"));
});

test("committing the second analysis leaves the first staged", async ({ page, request }, testInfo) => {
  const { api, project_id, dataset, open } = await workspace(page, request, testInfo, "Commit one analysis");
  const { dataset_id } = await dataset();
  const path = "/datasets/" + dataset_id;
  await api.upload(path + "/files", image);
  await api.update(path, { status: "committed" });
  const ids = [];
  for (const version of ["abc123", "def456"]) {
    const row = await api.create("/analyses", {
      project_id, dataset_ids: [dataset_id], code_version: version, method_hash: "image-comparison",
    });
    ids.push(row.analysis_id);
  }
  await open();
  const queue = await manualQueue(page, "Analysis");
  const buttons = queue.getByRole("button", { name: "Commit analysis" });
  await expect(buttons).toHaveCount(2);
  const labels = queue.getByText(new RegExp(`^(${ids.join("|")})$`));
  await expect(labels).toHaveCount(2);
  const [first, second] = await labels.allTextContents();
  await buttons.nth(1).click();
  await expect(page.getByText("Analysis committed.", { exact: true })).toBeVisible();
  expect((await api.get("/analyses/" + second)).status).toBe("committed");
  expect((await api.get("/analyses/" + first)).status).toBe("staged");
  await expect(buttons).toHaveCount(1);
});

test("the file manager shows saved uploads and deletions even when their replies are lost", async ({
  page, request,
}, testInfo) => {
  const { api, dataset, open } = await workspace(page, request, testInfo, "File recovery");
  const { dataset_id } = await dataset();
  const files = `/datasets/${dataset_id}/files`;
  await open();
  const manage = page.getByRole("button", { name: "Manage files" });
  const picker = page.getByLabel("Attach file(s)");
  const remove = page.getByRole("button", { name: "Remove file" });
  async function reopen() {
    await expect(picker).toBeEnabled();
    await page.getByRole("button", { name: "Hide files" }).click();
    await manage.click();
    const saved = await api.get(files);
    await expect(page.getByText(`${saved.length} attached`, { exact: true })).toBeVisible();
    await expect(page.getByText(image.name, { exact: true })).toHaveCount(saved.length);
    return saved;
  }

  await manage.click();
  await expect(page.getByText("0 attached", { exact: true })).toBeVisible();
  await loseReply(page, files, () => picker.setInputFiles(image));
  const uploaded = await reopen();
  expect(uploaded).toMatchObject([{ path: image.name }]);

  // Retrying the same name must leave the original file intact.
  const retry = waitForPost(page, files);
  await picker.setInputFiles(image);
  await retry;
  expect(await reopen()).toEqual(uploaded);

  await loseReply(page, files + "/" + uploaded[0].file_id, () => remove.click());
  expect(await reopen()).toEqual([]);
  await expect(remove).toHaveCount(0);
});

test("activating the second question leaves the first staged", async ({ page, request }, testInfo) => {
  const { api, project_id, open } = await workspace(page, request, testInfo, "Choose a question");
  const ids = [];
  for (const text of ["How cold was the sample?", "How long did it stay cold?"]) {
    const question = await api.create("/questions", {
      project_id, text, question_type: "descriptive", status: "staged",
    });
    ids.push(question.question_id);
  }
  await open();
  const actions = page.getByRole("button", { name: "Commit (activate)" });
  await expect(actions).toHaveCount(2);
  const [first, second] = await page.getByText(new RegExp(`^(${ids.join("|")})$`)).allTextContents();
  await actions.nth(1).click();
  await expect(page.getByText("Question activated.", { exact: true })).toBeVisible();
  expect((await api.get("/questions/" + second)).status).toBe("active");
  expect((await api.get("/questions/" + first)).status).toBe("staged");
});

test("committing the second dataset shows the right checksum for each file", async ({
  page, request,
}, testInfo) => {
  const { api, dataset, open } = await workspace(page, request, testInfo, "Choose a dataset");
  const inputs = new Map();
  for (const batch of [1, 2]) {
    const { dataset_id } = await dataset();
    const files = ["low", "high"].map(name => ({
      name: name + ".txt", mimeType: "text/plain", buffer: Buffer.from(name + batch),
    }));
    for (const file of files) await api.upload(`/datasets/${dataset_id}/files`, file);
    inputs.set(dataset_id, files);
  }
  await open();
  const queue = await manualQueue(page, "Dataset");
  const manage = queue.getByRole("button", { name: "Manage files" });
  await expect(manage).toHaveCount(2);
  const labels = queue.getByText(new RegExp(`^(${[...inputs.keys()].join("|")})$`));
  const [first, second] = await labels.allTextContents();
  await manage.nth(1).click();
  await expect(queue.getByText("2 attached")).toBeVisible();
  await queue.getByRole("button", { name: "Commit dataset" }).click();
  await expect(page.getByText("Dataset committed.", { exact: true })).toBeVisible();
  expect((await api.get("/datasets/" + first)).status).toBe("staged");
  expect((await api.get("/datasets/" + second)).status).toBe("committed");
  await page.goto(authEnabledBaseURL + "/app/datasets/" + second);
  for (const { name, buffer } of inputs.get(second)) {
    const row = page.locator(".item").filter({ has: page.getByText(name, { exact: true }) });
    await expect(row).toContainText(createHash("sha256").update(buffer).digest("hex"));
  }
});

test("a photo import adds the photos and summary to the open session", async ({
  page, request,
}, testInfo) => {
  const { api, project_id, open } = await workspace(page, request, testInfo, "Session photos");
  const { session_id } = await api.create("/sessions", { project_id, session_type: "operational" });
  await open();
  await page.goto(authEnabledBaseURL + "/app/sessions/" + session_id);
  await expect(page.getByText("(no linked notes)", { exact: true })).toBeVisible();
  await page.getByLabel("Photos to import").setInputFiles([image, { ...image, name: "second.png" }]);
  await expect(page.getByText(/2 uploaded.*summary note saved/)).toBeVisible();
  const notes = await api.get(
    `/notes?project_id=${project_id}&target_entity_type=session&target_entity_id=${session_id}`
  );
  expect(notes).toHaveLength(3);
  expect(notes.filter(n => n.raw_asset).map(n => n.raw_asset.filename).sort())
    .toEqual(["second.png", "trial.png"]);
  for (const note of notes) {
    await expect(page.getByText(note.note_id, { exact: true })).toBeVisible();
  }
  await expect(page.getByText("(no linked notes)", { exact: true })).toHaveCount(0);
});

test("a phone photo keeps both the typed message and a separate hint", async ({
  page, request,
}, testInfo) => {
  const { api, open, project_id } = await workspace(page, request, testInfo, "Photo context");
  await open();
  await page.getByRole("button", { name: "Phone capture" }).click();
  const editor = page.getByLabel("Message or hint");
  const message = "15 degrees then 10 minutes at room temperature";
  const hint = "Rack three";
  await editor.fill(message);
  await page.getByLabel("Short hint (optional)").fill(hint);
  await page.getByLabel("Photo file").setInputFiles(image);
  await expect(editor).toHaveValue(message + "\n" + hint);
  await page.getByRole("button", { name: "Save capture" }).click();
  await expect(page.getByText("Capture saved for review.", { exact: true })).toBeVisible();
  const notes = await api.get("/notes?project_id=" + project_id);
  expect(notes).toHaveLength(1);
  expect(notes[0].metadata.capture_hint).toContain(message);
  expect(notes[0].metadata.capture_hint).toContain(hint);
  await expect(editor).toHaveValue("");
});
