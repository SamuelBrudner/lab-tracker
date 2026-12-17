import { readFile } from "node:fs/promises";
import { expect, test } from "@playwright/test";

import { authEnabledBaseURL } from "../playwright.config.mjs";
import { ownerSession } from "./auth.mjs";
import { workspace } from "./workspace.mjs";

const image = {
  name: "trial-plot.png",
  mimeType: "image/png",
  buffer: Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=", "base64"),
};

test("a visualization downloads the saved image after a failed first attempt", async ({
  page, request,
}, testInfo) => {
  const api = await ownerSession(page, request);
  const { project_id } = await api.create("/projects", {
    name: `Figure download ${testInfo.repeatEachIndex}-${testInfo.retry}`,
  });
  const { question_id } = await api.create("/questions", {
    project_id, text: "Which trial produced this figure?", question_type: "descriptive",
  });
  const { dataset_id } = await api.create("/datasets", { project_id, primary_question_id: question_id });
  const { analysis_id } = await api.create("/analyses", {
    project_id, dataset_ids: [dataset_id], method_hash: "method", code_version: "v1",
  });
  const { viz_id } = await api.create("/visualizations", {
    analysis_id, file_path: "figures/plot.png", viz_type: "figure",
  });
  const saved = await api.upload(`/visualizations/${viz_id}/file`, image);
  await page.goto(`${authEnabledBaseURL}/app/visualizations/${viz_id}`);
  await expect(page.getByRole("img", { name: image.name })).toBeVisible();

  const downloads = [];
  page.on("download", file => downloads.push(file));
  await page.route(authEnabledBaseURL + saved.asset_download_path,
    route => route.fulfill({ status: 503, json: { error: { message: "Download unavailable" } } }),
    { times: 1 });
  const save = page.getByRole("button", { name: "Download asset" });
  await save.click();
  await expect(page.getByText("Download unavailable", { exact: true })).toBeVisible();
  expect(downloads).toHaveLength(0);

  const delivered = page.waitForEvent("download");
  await save.click();
  const download = await delivered;
  expect(download.suggestedFilename()).toBe(image.name);
  expect(await readFile(await download.path())).toEqual(image.buffer);
  expect(downloads).toHaveLength(1);
  await expect(page.getByText("Download unavailable", { exact: true })).toHaveCount(0);
});

test("reopening a failed list shows both figures and each link opens its own preview", async ({
  page, request,
}, testInfo) => {
  const { api, project_id, dataset, open } = await workspace(page, request, testInfo, "Figure list");
  const { dataset_id } = await dataset();
  await api.upload(`/datasets/${dataset_id}/files`, image);
  await api.update("/datasets/" + dataset_id, { status: "committed" });
  const { analysis_id } = await api.create("/analyses", {
    project_id, dataset_ids: [dataset_id], method_hash: "comparison", code_version: "v2",
  });
  await api.create(`/analyses/${analysis_id}/commit`, {});
  const figures = new Map();
  for (const name of ["warm.png", "cold.png"]) {
    const { viz_id } = await api.create("/visualizations", {
      analysis_id, file_path: name, viz_type: "figure",
    });
    const saved = await api.upload(`/visualizations/${viz_id}/file`, { ...image, name });
    figures.set(viz_id, { name, path: saved.asset_download_path });
  }
  await open();
  await page.route(authEnabledBaseURL + "/visualizations?*", route =>
    route.fulfill({ status: 503, json: { error: { message: "List unavailable" } } }), { times: 1 });
  const load = page.getByRole("button", { name: "Load visualizations" });
  await load.click();
  await expect(page.getByText("List unavailable", { exact: true })).toBeVisible();
  await page.getByRole("button", { name: "Hide visualizations" }).click();
  await load.click();
  const links = page.getByRole("link", { name: "figure", exact: true });
  await expect(links).toHaveCount(2);
  await expect(page.getByText("List unavailable", { exact: true })).toHaveCount(0);
  const labels = page.getByText(new RegExp(`^(${[...figures.keys()].join("|")})$`));
  const [first, second] = await labels.allTextContents();
  await links.nth(1).click();
  await expect(page).toHaveURL(authEnabledBaseURL + "/app/visualizations/" + second);
  await expect(page.getByRole("img", { name: figures.get(second).name })).toBeVisible();

  await page.route(authEnabledBaseURL + figures.get(second).path, route =>
    route.fulfill({ status: 503, json: { error: { message: "File unavailable" } } }), { times: 1 });
  await page.getByRole("button", { name: "Download asset" }).click();
  const error = page.getByText("File unavailable", { exact: true });
  await expect(error).toBeVisible();
  // Change the current figure through history without reloading the app.
  await page.evaluate(id => {
    window.history.pushState({}, "", "/app/visualizations/" + id);
    window.dispatchEvent(new PopStateEvent("popstate"));
  }, first);
  await expect(page.getByRole("img", { name: figures.get(first).name })).toBeVisible();
  await expect(error).toHaveCount(0);
});
