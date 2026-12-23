import { utimes, writeFile } from "node:fs/promises";
import { expect, test } from "@playwright/test";

import { authEnabledBaseURL } from "../playwright.config.mjs";
import { responseData } from "./auth.mjs";
import { loseReply, submit, workspace } from "./workspace.mjs";

const path = "/notes/upload-file";

function fileForm(page) {
  const picker = page.getByLabel("Select file", { exact: true });
  const send = page.getByRole("button", { name: "Upload note file" });
  const transcript = page.getByLabel("Manual transcript (optional)");
  const question = page.getByLabel("Link to active question");
  const save = () => submit(page, path, send);
  async function loseConfirmation() {
    const saved = await loseReply(page, path, () => send.click());
    await expect(send).toBeEnabled();
    return (await responseData(saved)).note_id;
  }
  return { picker, send, transcript, question, save, loseConfirmation };
}

const image = {
  name: "trial.png",
  mimeType: "image/png",
  buffer: Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=", "base64"),
};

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
  const { note_id } = await fileForm(page).save();
  await expect(page.getByText("Note file uploaded.", { exact: true })).toBeVisible();
  const note = await api.get(`/notes/${note_id}`);
  expect(note.transcribed_text).toBe(transcript);
  expect(note.targets).toEqual([{ entity_type: "question", entity_id: question_id }]);
  expect(note.raw_asset).toMatchObject({ filename: image.name, content_type: image.mimeType });
  const download = await api.download(`/notes/${note_id}/raw`);
  expect(await download.body()).toEqual(image.buffer);
});

test("another upload does not cancel a pending file retry", async ({ page, request }, testInfo) => {
  const { api, open, project_id } = await workspace(page, request, testInfo, "Two files");
  await open();
  const { picker, save, loseConfirmation } = fileForm(page);
  const first = { name: "a.txt", mimeType: "text/plain", buffer: Buffer.from("first") };
  const second = { ...first, name: "b.txt", buffer: Buffer.from("second") };
  await picker.setInputFiles(first);
  const saved = await loseConfirmation();
  const pending = page.getByRole("group", { name: "Unconfirmed upload of a.txt" });
  await expect(pending).toBeVisible();
  await picker.setInputFiles(second);
  const other = await save();
  await expect(picker).toBeEnabled();
  await expect(pending).toBeVisible();
  await picker.setInputFiles(first);
  expect((await save()).note_id).toBe(saved);
  await expect(pending).toHaveCount(0);
  const notes = await api.get("/notes?project_id=" + project_id);
  expect(notes.map(note => note.note_id).sort()).toEqual([saved, other.note_id].sort());
});

test("an unconfirmed upload can be retried after switching projects", async ({ page, request }, testInfo) => {
  const { api, open, project_id } = await workspace(page, request, testInfo, "Project upload");
  const other = await api.create("/projects", { name: "Other upload project" });
  await open();
  const { picker, save, loseConfirmation } = fileForm(page);
  const pending = page.getByRole("group", { name: "Unconfirmed upload of trial.png" });
  await picker.setInputFiles(image);
  const original = await loseConfirmation();
  const project = page.getByLabel("Active project");
  await project.selectOption(other.project_id);
  await expect(pending).toHaveCount(0);
  await project.selectOption(project_id);
  await expect(pending).toBeVisible();
  await picker.setInputFiles(image);
  expect((await save()).note_id).toBe(original);
  await expect(pending).toHaveCount(0);
  expect(await api.get("/notes?project_id=" + project_id)).toHaveLength(1);
  expect(await api.get("/notes?project_id=" + other.project_id)).toEqual([]);
});

test("reselecting a revised file on disk after a failed send uploads the new bytes", async ({
  page, request,
}, testInfo) => {
  const { api, project_id, open } = await workspace(page, request, testInfo, "Revised file");
  await open();
  const { picker, send, save } = fileForm(page);
  const filename = testInfo.outputPath("sample.txt");
  await writeFile(filename, "14 degrees");
  await picker.setInputFiles(filename);
  await page.route(authEnabledBaseURL + path, route => route.abort("failed"), { times: 1 });
  await send.click();
  await expect(page.getByRole("group", { name: "Unconfirmed upload of sample.txt" })).toBeVisible();

  const revised = Buffer.from("19 degrees");
  await writeFile(filename, revised);
  // Keep the size fixed and force a new timestamp even on coarse filesystems.
  await utimes(filename, new Date(), new Date(Date.now() + 10_000));
  await picker.setInputFiles(filename);
  const { note_id } = await save();
  expect(await api.get("/notes?project_id=" + project_id)).toMatchObject([{ note_id }]);
  expect(await (await api.download(`/notes/${note_id}/raw`)).body()).toEqual(revised);
});

test("same-name retries can be distinguished and abandoned separately", async ({
  page, request,
}, testInfo) => {
  const { api, project_id, open } = await workspace(page, request, testInfo, "Two readings");
  await open();
  const { picker, transcript, save, loseConfirmation } = fileForm(page);
  async function select(reading) {
    await picker.setInputFiles({ name: "sample.txt", mimeType: "text/plain", buffer: Buffer.from(reading) });
    await transcript.fill(reading);
  }
  await select("14 degrees");
  const first = await loseConfirmation();
  await select("19 degrees");
  const second = await loseConfirmation();

  const pending = page.getByRole("group", { name: /Unconfirmed upload of sample.txt/ });
  await expect(pending).toHaveCount(2);
  await pending.filter({ hasText: "19 degrees" }).getByRole("button", { name: "Start a new upload" }).click();
  await expect(pending).toHaveText([/14 degrees/]);
  await select("14 degrees");
  expect((await save()).note_id).toBe(first);
  await expect(pending).toHaveCount(0);
  await select("19 degrees");
  const separate = await save();
  expect(separate.note_id).not.toBe(second);
  const records = await api.get("/notes?project_id=" + project_id);
  expect(records.map(item => item.note_id).sort()).toEqual([first, second, separate.note_id].sort());
});

for (const change of ["last byte of a large file", "transcript", "linked question"]) {
  test(`an upload can differ only in the ${change}`, async ({ page, request }, testInfo) => {
    const { api, project_id, question_id, question, open } = await workspace(page, request, testInfo, change);
    const other = await question("What was the starting temperature?");
    await open();
    const form = fileForm(page);
    const original = {
      name: "sample.txt", mimeType: "text/plain",
      buffer: change === "last byte of a large file" ? Buffer.alloc(1024 * 1024 + 1, 65) : Buffer.from("14 degrees"),
    };
    const revised = { ...original, buffer: Buffer.from(original.buffer) };
    if (change === "last byte of a large file") revised.buffer[revised.buffer.length - 1] = 66;
    const editedText = change === "transcript" ? "Revised reading" : "First reading";
    const editedQuestion = change === "linked question" ? other.question_id : question_id;

    await form.picker.setInputFiles(original);
    await form.transcript.fill("First reading");
    await form.question.selectOption(question_id);
    const first = await form.loseConfirmation();
    await form.picker.setInputFiles(revised);
    await form.transcript.fill(editedText);
    await form.question.selectOption(editedQuestion);
    const second = await form.save();
    expect(await api.get("/notes?project_id=" + project_id)).toHaveLength(2);
    for (const [id, file, text, target] of [
      [first, original, "First reading", question_id],
      [second.note_id, revised, editedText, editedQuestion],
    ]) {
      const note = await api.get("/notes/" + id);
      expect(note.transcribed_text).toBe(text);
      expect(note.targets).toEqual([{ entity_type: "question", entity_id: target }]);
      const bytes = await (await api.download(`/notes/${id}/raw`)).body();
      expect(bytes.equals(file.buffer)).toBe(true);
    }
  });
}

test("removing and picking the same photo again saves its bytes and caption", async ({
  page, request,
}, testInfo) => {
  const { open, api } = await workspace(page, request, testInfo, "Same photo");
  await open();
  await page.getByRole("button", { name: "Phone capture" }).click();
  const filename = testInfo.outputPath(image.name);
  await writeFile(filename, image.buffer);
  const picker = page.getByLabel("Photo file");
  await picker.setInputFiles(filename);
  await page.getByRole("button", { name: "Remove photo" }).click();
  await picker.setInputFiles(filename);
  await expect(page.getByText(image.name, { exact: true })).toBeVisible();
  await page.getByLabel("Message or hint").fill("Second look");
  const saved = await submit(page, path, page.getByRole("button", { name: "Save capture" }));
  expect(saved.raw_asset.filename).toBe(image.name);
  expect(saved.metadata.capture_hint).toBe("Second look");
  expect(await (await api.download(`/notes/${saved.note_id}/raw`)).body()).toEqual(image.buffer);
});

test("each phone project keeps its own unsent photo and caption", async ({
  page, request,
}, testInfo) => {
  const { open, api, project_id } = await workspace(page, request, testInfo, "First photo");
  const other = await api.create("/projects", { name: "Other phone project" });
  await open();
  await page.getByRole("button", { name: "Phone capture" }).click();
  const editor = page.getByLabel("Message or hint");
  const project = page.getByLabel("Active project");
  const send = page.getByRole("button", { name: "Save capture" });
  await editor.fill("First caption");
  await page.getByLabel("Photo file").setInputFiles(image);
  await project.selectOption(other.project_id);
  await expect(editor).toHaveValue("");
  await expect(send).toBeDisabled();
  await expect(page.getByRole("button", { name: "Remove photo" })).toHaveCount(0);
  await editor.fill("Other project text");
  await submit(page, "/notes", send);
  await expect(editor).toHaveValue("");
  await project.selectOption(project_id);
  await expect(editor).toHaveValue("First caption");
  await expect(page.getByText(image.name, { exact: true })).toBeVisible();
  await submit(page, path, send);
  await expect(editor).toHaveValue("");
  await page.reload();
  await expect(project).toHaveValue(project_id);
  await expect(page.getByRole("button", { name: "Restore them" })).toHaveCount(0);
  expect(await api.get("/notes?project_id=" + project_id)).toMatchObject([{
    metadata: { capture_hint: "First caption" }, raw_asset: { filename: image.name },
  }]);
  expect(await api.get("/notes?project_id=" + other.project_id)).toMatchObject([{
    raw_content: "Other project text", raw_asset: null,
  }]);
});

test("a voice note can be played after switching projects and downloading the original", async ({
  page, request,
}, testInfo) => {
  const { open, api, project_id } = await workspace(page, request, testInfo, "Voice recording");
  const other = await api.create("/projects", { name: "Other voice project" });
  await open();
  await page.getByRole("button", { name: "Phone capture" }).click();

  // Send a tone into the browser's real recorder, without accessing a device
  // or connecting to the speakers. Wait for the audio clock, not a fixed sleep.
  await page.evaluate(() => {
    navigator.mediaDevices.getUserMedia = async () => {
      const context = new AudioContext();
      const destination = context.createMediaStreamDestination();
      const tone = context.createOscillator();
      tone.connect(destination);
      tone.start();
      await context.resume();
      window.voiceFixture = { context, stream: destination.stream };
      return destination.stream;
    };
  });

  const project = page.getByLabel("Active project");
  const editor = page.getByLabel("Message or hint");
  const send = page.getByRole("button", { name: "Save capture" });
  await editor.fill("First sample");
  await page.getByRole("button", { name: "Record voice note" }).click();
  await expect(page.getByRole("button", { name: "Stop recording" })).toBeVisible();
  await expect(send).toBeDisabled();
  await page.waitForFunction(() => window.voiceFixture.context.currentTime > 0.3);
  await project.selectOption(other.project_id);
  await page.waitForFunction(() => !window.voiceFixture.stream.active);
  await expect(editor).toHaveValue("");
  await expect(send).toBeDisabled();

  await project.selectOption(project_id);
  await expect(editor).toHaveValue("First sample");
  await expect(page.getByRole("button", { name: "Remove voice recording" })).toBeVisible();
  const saved = await submit(page, path, send);
  expect(saved.project_id).toBe(project_id);
  expect(saved.metadata.capture_hint).toBe("First sample");
  expect(await api.get("/notes?project_id=" + other.project_id)).toEqual([]);

  const download = await api.download(`/notes/${saved.note_id}/raw`);
  const audible = await page.evaluate(async bytes => {
    const { context } = window.voiceFixture;
    const audio = await context.decodeAudioData(Uint8Array.from(bytes).buffer);
    await context.close();
    return audio.getChannelData(0).some(sample => Math.abs(sample) > 0.01);
  }, Array.from(await download.body()));
  expect(audible).toBe(true);
});
