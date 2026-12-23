import { expect } from "@playwright/test";
import { authEnabledBaseURL } from "../playwright.config.mjs";
import { OWNER, ownerApi, responseData, signIn, waitForPost } from "./auth.mjs";

export async function submit(page, path, button) {
  const saved = waitForPost(page, path);
  await button.click();
  const response = await saved;
  expect(response.ok(), `POST ${path} returned HTTP ${response.status()}`).toBeTruthy();
  return responseData(response);
}

// Finish one real write on the disposable server, then lose only its reply.
export async function loseReply(page, path, action) {
  const first = Promise.withResolvers();
  await page.route(authEnabledBaseURL + path, async route => {
    const response = await route.fetch();
    await route.abort("failed");
    first.resolve(response);
  }, { times: 1 });
  await action();
  const response = await first.promise;
  await expect(response).toBeOK();
  return response;
}

export async function workspace(page, request, testInfo, name) {
  const api = await ownerApi(request);
  const { project_id } = await api.create("/projects", {
    name: `${name} ${testInfo.repeatEachIndex}-${testInfo.retry}`,
  });
  const question = (text, parents = []) => api.create("/questions", {
    project_id, text, question_type: "descriptive", status: "active", parent_question_ids: parents,
  });
  const { question_id } = await question("What was the yield?");
  const dataset = () => api.create("/datasets", { project_id, primary_question_id: question_id });
  async function open() {
    await page.goto(authEnabledBaseURL + "/app/");
    await signIn(page, OWNER);
    await page.getByLabel("Active project").selectOption(project_id);
  }
  return { api, project_id, question, question_id, dataset, open };
}

export async function manualQueue(page, name) {
  const queue = page.getByRole("article").filter({
    has: page.getByRole("heading", { name: name + " Queue" }),
  });
  await queue.getByText("Manual staging (advanced)").click();
  return queue;
}
