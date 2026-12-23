import * as React from "react";
import { button, click, firstProject, fixtureId, openWorkspace } from "../test/workspace.jsx";
import { dashboardPanels } from "../test/background.js";

import { fireEvent, render, screen, waitFor } from "@testing-library/react";

import { App } from "../app-shell.jsx";

import { TOKEN_STORAGE_KEY } from "../shared/constants.js";

import { errorResponse, installAppFetchMock } from "../test/utils.js";

import {
  activeSessionsPath,
  apiResponse,
  committedAnalysesPath,
  dataset,
  datasetFilesPath,
  datasetListPath,
  noteCountPath,
  paged,
  project,
  projectsPath,
  question,
  questionListPath,
  recentNotesPath,
  requestedUrls,
  stagedAnalysesPath,
} from "../test/fixtures.js";

describe("App", () => {
  it("loads staged dataset files lazily from the home route", async () => {
    localStorage.setItem(TOKEN_STORAGE_KEY, "token-dataset-files");

    const fetchMock = installAppFetchMock([
      ...dashboardPanels("project-1"),
      {
        match: "/auth/me",
        response: apiResponse({ role: "admin", username: "sam" }),
      },
      {
        match: projectsPath,
        response: apiResponse([project("project-1", "Project One")]),
      },
      {
        match: questionListPath("project-1"),
        response: paged([question({ text: "Primary question" })]),
      },
      {
        match: datasetListPath("project-1"),
        response: paged([
          dataset({
            datasetId: "dataset-1",
            status: "staged",
          }),
        ]),
      },
      {
        match: noteCountPath("project-1"),
        response: paged([], { limit: 1, offset: 0, total: 0 }),
      },
      {
        match: recentNotesPath("project-1"),
        response: paged([]),
      },
      {
        match: activeSessionsPath("project-1"),
        response: paged([]),
      },
      {
        match: stagedAnalysesPath("project-1"),
        response: paged([]),
      },
      {
        match: committedAnalysesPath("project-1"),
        response: paged([], { limit: 1, offset: 0, total: 0 }),
      },
      {
        match: datasetFilesPath("dataset-1"),
        response: paged([
          {
            checksum: "sha256-file",
            file_id: "file-1",
            path: "staged/file-1.bin",
            size_bytes: 512,
          },
        ]),
      },
    ]);

    render(<App />);

    await screen.findByRole("heading", { name: "Dataset Queue" });

    expect(requestedUrls(fetchMock)).not.toContain(datasetFilesPath("dataset-1"));

    fireEvent.click(await screen.findByRole("button", { name: "Manage files" }));

    expect(await screen.findByText("staged/file-1.bin")).toBeInTheDocument();
    expect(requestedUrls(fetchMock).filter((url) => url === datasetFilesPath("dataset-1"))).toHaveLength(1);

    fireEvent.click(screen.getByRole("button", { name: "Hide files" }));
    fireEvent.click(screen.getByRole("button", { name: "Manage files" }));

    await screen.findByText("staged/file-1.bin");
    expect(requestedUrls(fetchMock).filter((url) => url === datasetFilesPath("dataset-1"))).toHaveLength(1);
  });
});

it("keeps an attached file after a failed commit and opens it in the saved dataset after retry", async () => {
  const file = { file_id: "trial", path: "trial.csv", checksum: "sum", size_bytes: 27 };
  let record = dataset({ datasetId: fixtureId(32) });
  const path = "/datasets/" + record.dataset_id;
  let unavailable = true;
  const routes = [
    { match: datasetListPath(firstProject.project_id), response: () => paged([record]) },
    { match: datasetFilesPath(record.dataset_id), response: paged([file]) },
    { match: path, response: () => apiResponse(record) },
    {
      match: path,
      method: "PATCH",
      response: ({ init }) => {
        if (unavailable) return errorResponse("Commit temporarily unavailable", 503);
        record = { ...record, ...JSON.parse(init.body), commit_manifest: { files: [file] } };
        return apiResponse(record);
      },
    },
  ];
  const view = await openWorkspace(routes);
  fireEvent.click(await screen.findByRole("button", { name: "Manage files" }));
  await waitFor(() => expect(button("Commit dataset")).toBeEnabled());
  click("Commit dataset");
  await screen.findByText("Commit temporarily unavailable");
  expect(screen.getByText(file.path)).toBeVisible();
  expect(button("Commit dataset")).toBeEnabled();

  unavailable = false;
  click("Commit dataset");
  await screen.findByText("Dataset committed.");
  expect(screen.getByText("No staged datasets for this project.")).toBeVisible();
  view.unmount();
  await openWorkspace(routes, { path: "/app" + path });
  expect(await screen.findByText("committed", { exact: true })).toBeVisible();
  expect(screen.getByText(file.path)).toBeVisible();
  expect(screen.getByText(record.dataset_id)).toBeVisible();
});
