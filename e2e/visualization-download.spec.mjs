import { createHash } from "node:crypto";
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

async function expectPreview(page, { name, width }) {
  const preview = page.getByRole("img", { name, exact: true });
  await expect(preview).toBeVisible();
  const dimensions = await preview.evaluate(async img => {
    await img.decode();
    return [img.naturalWidth, img.naturalHeight];
  });
  expect(dimensions).toEqual([width, 1]);
}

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
  const related_claim_ids = [];
  for (const statement of ["First result", "Second result"]) {
    const { claim_id } = await api.create("/claims", { project_id, statement, confidence: 70 });
    related_claim_ids.push(claim_id);
  }
  const caption = "Group A vs Group B";
  const { viz_id } = await api.create("/visualizations", {
    analysis_id, file_path: "figures/plot.png", viz_type: "figure", caption, related_claim_ids,
  });
  const saved = await api.upload(`/visualizations/${viz_id}/file`, image);
  await page.goto(`${authEnabledBaseURL}/app/visualizations/${viz_id}`);
  await expectPreview(page, { name: image.name, width: 1 });
  await expect(page.getByText(caption, { exact: true })).toBeVisible();
  await expect(page.getByRole("group", { name: "Analysis ID" }).getByText(analysis_id, { exact: true })).toBeVisible();
  for (const claim of related_claim_ids) {
    await expect(page.getByText(claim, { exact: true })).toBeVisible();
  }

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
  const bytes = await readFile(await download.path());
  expect(bytes).toEqual(image.buffer);
  const hash = createHash("sha256").update(bytes).digest("hex");
  await expect(page.getByText("sha256: " + hash, { exact: true })).toBeVisible();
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
  // Same file type, different dimensions. A stale preview cannot pass by
  // picking up the next figure's name while still showing the first image.
  const wideImage = await page.evaluate(() => {
    const canvas = document.createElement("canvas");
    canvas.width = 2;
    canvas.height = 1;
    return canvas.toDataURL().split(",")[1];
  });
  for (const [name, width, buffer] of [
    ["warm.png", 1, image.buffer],
    ["cold.png", 2, Buffer.from(wideImage, "base64")],
  ]) {
    const { viz_id } = await api.create("/visualizations", {
      analysis_id, file_path: name, viz_type: "figure",
    });
    const saved = await api.upload(`/visualizations/${viz_id}/file`, { ...image, name, buffer });
    figures.set(viz_id, { name, width, path: saved.asset_download_path });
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
  await expectPreview(page, figures.get(second));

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
  await expectPreview(page, figures.get(first));
  await expect(error).toHaveCount(0);
});
