import { expect, test } from "@playwright/test";

import { authEnabledBaseURL } from "../playwright.config.mjs";
import { OWNER, responseData, signIn } from "./auth.mjs";
import { loseReply, submit, workspace } from "./workspace.mjs";

const button = (page, name) => page.getByRole("button", { name, exact: true });
const selectProject = (page, id) => page.getByLabel("Active project").selectOption(id);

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
    const retry = await submit(page, path, button(page, action));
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
  await submit(page, "/notes", button(page, "Save text note"));
  await expect(page.getByRole("textbox", { name: "Raw note text", exact: true })).toHaveValue("");
  await other.reload();
  await selectProject(other, project_id);
  await button(other, "Restore them").click();
  await expect(other.getByRole("textbox", { name: "Raw note text", exact: true })).toHaveValue("Later note");
  expect(await api.get("/notes?project_id=" + project_id)).toMatchObject([{ raw_content: "Earlier note" }]);
});

const noteEditor = page => page.getByRole("textbox", { name: "Raw note text", exact: true });

for (const action of ["restore", "restore and save", "discard"]) {
  test(`a newer note survives when another tab chooses to ${action} an old draft`, async ({
    context, page, request,
  }, testInfo) => {
    const { api, open, project_id } = await workspace(page, request, testInfo, "Parallel " + action);
    await open();
    await noteEditor(page).fill("First line");
    const other = await context.newPage();
    await other.goto(authEnabledBaseURL + "/app/");
    await selectProject(other, project_id);
    await expect(button(other, "Restore them")).toBeVisible();

    await noteEditor(page).fill("New measurements");
    if (action === "discard") {
      await button(other, "Discard them").click();
    } else {
      await button(other, "Restore them").click();
      await expect(noteEditor(other)).toHaveValue("First line");
      if (action === "restore and save") {
        await submit(other, "/notes", button(other, "Save text note"));
        await expect(noteEditor(other)).toHaveValue("");
      }
    }
    await page.reload();
    await selectProject(page, project_id);
    await button(page, "Restore them").click();
    await expect(noteEditor(page)).toHaveValue("New measurements");
    const saved = await api.get("/notes?project_id=" + project_id);
    expect(saved.map(note => note.raw_content)).toEqual(action === "restore and save" ? ["First line"] : []);
  });
}

test("saving a new note retires a skipped recovery offer immediately and after reload", async ({
  page, request,
}, testInfo) => {
  const { api, open, project_id } = await workspace(page, request, testInfo, "Skipped recovery");
  await open();
  await noteEditor(page).fill("Old note");
  await page.reload();
  await selectProject(page, project_id);
  await expect(button(page, "Restore them")).toBeVisible();
  await noteEditor(page).fill("New note");
  await submit(page, "/notes", button(page, "Save text note"));
  await expect(noteEditor(page)).toHaveValue("");
  await expect(button(page, "Restore them")).toHaveCount(0);
  await page.reload();
  await selectProject(page, project_id);
  await expect(noteEditor(page)).toBeEditable();
  await expect(button(page, "Restore them")).toHaveCount(0);
  expect(await api.get("/notes?project_id=" + project_id)).toMatchObject([{ raw_content: "New note" }]);
});

async function sharedBrowser(context, page, request, testInfo, scenario) {
  const project = await workspace(page, request, testInfo, "Shared browser " + scenario);
  const { api, project_id, open } = project;
  const { session_id } = await api.create("/sessions", { project_id, session_type: "operational" });
  const account = {
    username: `draft-${scenario}-${testInfo.repeatEachIndex}-${testInfo.retry}`,
    password: "E2e-contributor-password-2026!",
    role: "editor",
  };
  const { user } = await api.create("/auth/register", account);
  await api.create(`/projects/${project_id}/members`, { user_id: user.user_id, role: "contributor" });
  await open();
  const contributor = await context.newPage();
  await contributor.goto(authEnabledBaseURL + "/app/");
  await selectProject(contributor, project_id);
  await button(contributor, "Sign out").click();
  await signIn(contributor, account);
  await selectProject(contributor, project_id);
  await expect(page.getByRole("banner").getByText(OWNER.username, { exact: true })).toBeVisible();
  return { ...project, account, contributor, user, session_id };
}

test("a contributor can recover their own note after an owner edits in another tab", async ({
  context, page, request,
}, testInfo) => {
  const { api, project_id, contributor, account } = await sharedBrowser(
    context, page, request, testInfo, "edits"
  );
  await noteEditor(contributor).fill("Contributor notes");

  await noteEditor(page).fill("Unsubmitted owner notes");
  await contributor.reload();
  await selectProject(contributor, project_id);
  await expect(contributor.getByRole("banner").getByText(account.username, { exact: true })).toBeVisible();
  await button(contributor, "Restore them").click();
  await expect(noteEditor(contributor)).toHaveValue("Contributor notes");
  expect(await api.get("/notes?project_id=" + project_id)).toEqual([]);
});

test("signing out of an older tab preserves the contributor's session and draft", async ({
  context, page, request,
}, testInfo) => {
  const { contributor, account, project_id } = await sharedBrowser(
    context, page, request, testInfo, "logout"
  );
  await noteEditor(contributor).fill("Contributor's private draft");
  await expect(button(page, "Restore them")).toHaveCount(0);
  await button(page, "Sign out").click();
  await expect(page.getByRole("heading", { name: "Sign In" })).toBeVisible();
  await contributor.reload();
  await expect(contributor.getByRole("banner").getByText(account.username, { exact: true })).toBeVisible();
  await selectProject(contributor, project_id);
  await button(contributor, "Restore them").click();
  await expect(noteEditor(contributor)).toHaveValue("Contributor's private draft");
});

test("a contributor's phone capture does not inherit another tab's question or session", async ({
  context, page, request,
}, testInfo) => {
  const { contributor, project_id, question_id, user, session_id } = await sharedBrowser(
    context, page, request, testInfo, "links"
  );
  await button(page, "Phone capture").click();
  await page.getByLabel("Active question (optional)").selectOption(question_id);
  await page.getByLabel("Session (optional)").selectOption(session_id);
  await page.getByLabel("Message or hint").fill("Owner's measurement");
  const ownerNote = await submit(page, "/notes", button(page, "Save capture"));
  expect(ownerNote.targets.map(link => link.entity_id).sort()).toEqual([question_id, session_id].sort());
  await expect(page.getByText("Capture saved for review.", { exact: true })).toBeVisible();

  await button(contributor, "Phone capture").click();
  const question = contributor.getByLabel("Active question (optional)");
  const session = contributor.getByLabel("Session (optional)");
  await expect(question.getByRole("option")).toHaveCount(2);
  await expect(session.getByRole("option")).toHaveCount(2);
  await expect(question).toHaveValue("");
  await expect(session).toHaveValue("");
  await contributor.getByLabel("Message or hint").fill("New measurement");
  const saved = await submit(contributor, "/notes", button(contributor, "Save capture"));
  expect(saved).toMatchObject({ project_id, created_by_user_id: user.user_id, targets: [] });
});

test("restoring an unconfirmed phone note retries the original time, hint and links", async ({
  page, request,
}, testInfo) => {
  const { api, project_id, question_id, open } = await workspace(page, request, testInfo, "Phone retry");
  const { session_id } = await api.create("/sessions", { project_id, session_type: "operational" });
  await open();
  await button(page, "Phone capture").click();
  const editor = page.getByLabel("Message or hint");
  const hint = page.getByLabel("Short hint (optional)");
  const question = page.getByLabel("Active question (optional)");
  const session = page.getByLabel("Session (optional)");
  const save = button(page, "Save capture");
  await editor.fill("After cooling");
  await hint.fill("Second slide");
  await question.selectOption(question_id);
  await session.selectOption(session_id);

  // A malformed success reply leaves the note in the editor, unlike an
  // offline save, which goes straight into the browser's upload queue.
  await page.route(authEnabledBaseURL + "/notes", async route => {
    const response = await route.fetch();
    await expect(response).toBeOK();
    await route.fulfill({ response, json: { data: {} } });
  }, { times: 1 });
  await save.click();
  await expect(page.getByText(/did not confirm the note/i)).toBeVisible();
  const path = "/notes?project_id=" + project_id;
  const [original] = await api.get(path);
  expect(original.targets.map(link => link.entity_id).sort()).toEqual([question_id, session_id].sort());
  await page.reload();
  await button(page, "Restore them").click();
  await expect(editor).toHaveValue("After cooling");
  await expect(hint).toHaveValue("Second slide");
  await expect(question).toHaveValue(question_id);
  await expect(session).toHaveValue(session_id);
  const retry = await submit(page, "/notes", save);
  expect(retry.note_id).toBe(original.note_id);
  await expect(editor).toHaveValue("");
  expect(await api.get(path)).toMatchObject([{
    note_id: original.note_id,
    targets: original.targets,
    metadata: { capture_hint: "Second slide", captured_at: original.metadata.captured_at },
  }]);

  // A fresh capture by the same person should still get the remembered links.
  await page.reload();
  await expect(question).toHaveValue(question_id);
  await expect(session).toHaveValue(session_id);
  await expect(button(page, "Restore them")).toHaveCount(0);
  await expect(editor).toHaveValue("");
  await expect(hint).toHaveValue("");
});

test("restoring a lost project reply keeps a deliberate second creation separate", async ({
  page, request,
}, testInfo) => {
  const { api, open } = await workspace(page, request, testInfo, "Project retry");
  await open();
  const name = page.getByRole("textbox", { name: "Name", exact: true });
  const description = page.getByRole("textbox", { name: "Description", exact: true });
  const create = button(page, "Create project");
  const title = `Restored project ${testInfo.repeatEachIndex}-${testInfo.retry}`;
  async function fill() {
    await name.fill(title);
    await description.fill("Compare storage temperatures");
  }
  const matches = async () => (await api.get("/projects?limit=200")).filter(p => p.name === title);
  await fill();
  const first = await responseData(await loseReply(page, "/projects", () => create.click()));
  await expect(create).toBeEnabled();
  await page.reload();
  await button(page, "Restore them").click();
  await expect(name).toHaveValue(title);
  await expect(description).toHaveValue("Compare storage temperatures");
  const retry = await submit(page, "/projects", create);
  expect(retry.project_id).toBe(first.project_id);
  await expect(name).toHaveValue("");
  expect(await matches()).toHaveLength(1);
  await fill();
  const next = await submit(page, "/projects", create);
  expect(next.project_id).not.toBe(first.project_id);
  expect(await matches()).toHaveLength(2);
});
