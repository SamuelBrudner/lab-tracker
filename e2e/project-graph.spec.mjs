import { readFile } from "node:fs/promises";
import { expect, test } from "@playwright/test";

import { authEnabledBaseURL } from "../playwright.config.mjs";
import { workspace } from "./workspace.mjs";

async function openEvidenceGraph(page) {
  await page.goto("/app/graph");
  const project = page.getByLabel("Active project");
  await project.selectOption({ label: "Demo: Cortical Decision Dynamics" });
  await expect(page.getByText("traces.csv", { exact: true })).toBeVisible();
  return project.inputValue();
}

test("the evidence graph separates connected records and opens the selected dataset", async ({ page }) => {
  await openEvidenceGraph(page);

  const nodes = [
    page.getByText("How stable is decision-related cortical activity across sessions?", { exact: true }),
    page.getByText("traces.csv", { exact: true }),
    page.getByText("Analysis demo-analysis@v1", { exact: true }),
  ];
  for (const node of nodes) {
    await expect(node).toBeVisible();
  }
  await expect.poll(async () => {
    const boxes = await Promise.all(nodes.map(node => node.boundingBox()));
    return boxes.every((box, i) => box && boxes.slice(i + 1).every(other => other && (
      box.x + box.width <= other.x || other.x + other.width <= box.x ||
      box.y + box.height <= other.y || other.y + other.height <= box.y
    )));
  }, { message: "Each record should be readable without covering another record" }).toBe(true);

  await page.getByLabel("Edge labels").check();
  await expect(page.getByText("used by", { exact: true }).first()).toBeVisible();
  await nodes[1].click();
  const detail = page.getByRole("complementary", { name: "Selected node details" });
  await expect(detail).toContainText("traces.csv");
  await detail.getByRole("button", { name: "Open Dataset" }).click();
  await expect(page.getByRole("heading", { name: "Dataset Detail" })).toBeVisible();
  await expect(page.getByText("demo/raw/session-2026-06-19/traces.csv", { exact: true })).toBeVisible();
});

test("the Questions graph can be reopened from its URL", async ({ page }) => {
  await openEvidenceGraph(page);
  const tab = page.getByRole("tab", { name: "Questions" });
  await tab.click();
  await expect(tab).toHaveAttribute("aria-selected", "true");
  await page.reload();
  await expect(tab).toHaveAttribute("aria-selected", "true");
  await expect(page.getByText("How stable is decision-related cortical activity across sessions?", { exact: true }))
    .toBeVisible();
  await expect(page.getByText("traces.csv", { exact: true })).toHaveCount(0);
});

test("hiding datasets removes the selected dataset and its details but leaves analyses visible", async ({ page }) => {
  await openEvidenceGraph(page);
  const dataset = page.getByText("traces.csv", { exact: true });
  const details = page.getByRole("complementary", { name: "Selected node details" });
  await dataset.click();
  await expect(details).toContainText("traces.csv");
  await page.getByTitle("Hide Dataset nodes").click();
  await expect(dataset).toHaveCount(0);
  await expect(details).toHaveCount(0);
  await expect(page.getByText("Analysis demo-analysis@v1", { exact: true })).toBeVisible();
  await page.getByTitle("Show Dataset nodes").click();
  await expect(dataset.first()).toBeVisible();
});

test("the downloaded Mermaid contains the entire selected evidence graph", async ({ page, request }) => {
  const id = await openEvidenceGraph(page);
  const response = await request.get(`/projects/${id}/graph/mermaid?view=evidence`);
  await expect(response).toBeOK();
  const graph = await response.text();
  expect(graph).toContain("traces.csv");
  const ready = page.waitForEvent("download");
  await page.getByRole("button", { name: "Download Mermaid" }).click();
  const download = await ready;
  expect(await readFile(await download.path(), "utf8")).toEqual(graph);
});

test("clearing a project during graph loading leaves an empty view ready for another project", async ({
  page, request,
}, testInfo) => {
  const { api, project_id, open } = await workspace(page, request, testInfo, "Delayed graph");
  const next = await api.create("/projects", { name: "Next graph" });
  const text = "Is the sensor ready?";
  await api.create("/questions", { project_id: next.project_id, text, question_type: "descriptive", status: "active" });
  await open();
  const path = authEnabledBaseURL + "/projects/" + project_id + "/graph?*";
  const release = Promise.withResolvers();
  await page.route(path, async route => {
    const response = await route.fetch();
    await release.promise;
    await route.fulfill({ response });
  }, { times: 1 });

  const selection = page.getByLabel("Active project");
  const loading = page.getByText("Loading project graph...");
  const oldReply = page.waitForResponse(path);
  await page.getByRole("button", { name: "Open graph" }).click();
  await expect(loading).toBeVisible();
  await selection.selectOption("");
  release.resolve();
  await oldReply;
  await expect(page.getByText("Select a project to load its graph.")).toBeVisible();
  await expect(loading).toHaveCount(0);
  await selection.selectOption(next.project_id);
  await expect(page.getByText(text, { exact: true })).toBeVisible();
});
