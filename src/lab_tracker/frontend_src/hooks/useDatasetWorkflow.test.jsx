import * as React from "react";

import { act, fireEvent, render, renderHook, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { apiResponse, errorResponse, installFetchMock } from "../test/utils.js";
import { useDatasetWorkflow } from "./useDatasetWorkflow.js";

function Harness({ refreshProjectData, setFlash }) {
  const workflow = useDatasetWorkflow({
    canWrite: true,
    datasets: [],
    questions: [{ question_id: "question-1", status: "active" }],
    refreshProjectData,
    selectedProjectId: "project-1",
    setBusy: vi.fn(),
    setFlash,
    token: "token-1",
  });
  return (
    <form onSubmit={workflow.handleCreateDataset}>
      <button type="button" onClick={() => workflow.setDatasetPrimaryQuestionId("question-1")}>
        Pick question
      </button>
      <span data-testid="primary">{workflow.datasetPrimaryQuestionId}</span>
      <button type="submit">Create</button>
      <button type="button" onClick={() => workflow.handleCommitDataset("dataset-1")}>
        Commit
      </button>
    </form>
  );
}

describe("useDatasetWorkflow", () => {
  const options = {
    canWrite: true,
    datasets: [{ dataset_id: "d1", status: "staged" }],
    questions: [],
    selectedProjectId: "project-1",
    token: "token-1",
    setBusy: vi.fn(),
    setFlash: vi.fn(),
  };

  it.each([
    ["success", apiResponse([])],
    ["failure", errorResponse("late failure")],
  ])(
    "keeps the uploaded file when an older file list finishes last (%s)",
    async (_outcome, lateResponse) => {
      const initial = Promise.withResolvers();
      const files = [{ file_id: "attached" }];
      installFetchMock([
        { match: /^\/datasets\/d1\/files\?/, response: [initial.promise, apiResponse(files)] },
        { match: "/datasets/d1/files", method: "POST", response: apiResponse(files[0], 201) },
      ]);
      const { result } = renderHook(() => useDatasetWorkflow(options));
      let pending;
      act(() => {
        pending = result.current.loadDatasetFiles("d1");
      });
      await act(() => result.current.handleUploadDatasetFiles("d1", [new File(["a"], "a.txt")]));
      expect(result.current.datasetFilesById.d1.items).toEqual(files);
      await act(async () => {
        initial.resolve(lateResponse);
        await pending;
      });
      expect(result.current.datasetFilesById.d1).toMatchObject({ error: "", items: files });
    }
  );

  it("discards a pending file list when the session changes", async () => {
    const initial = Promise.withResolvers();
    installFetchMock([{ match: /^\/datasets\/d1\/files\?/, response: initial.promise }]);
    const { result, rerender } = renderHook((token) => useDatasetWorkflow({ ...options, token }), {
      initialProps: "first",
    });
    let pending;
    act(() => {
      pending = result.current.loadDatasetFiles("d1");
    });
    rerender("second");
    await act(async () => {
      initial.resolve(apiResponse([{ file_id: "private" }]));
      await pending;
    });
    expect(result.current.datasetFilesById).toEqual({});
  });

  it("does not refresh the old project when a file upload finishes after a switch", async () => {
    const upload = Promise.withResolvers();
    const fetchMock = installFetchMock([
      { match: "/datasets/d1/files", method: "POST", response: upload.promise },
    ]);
    const { result, rerender } = renderHook(
      (selectedProjectId) => useDatasetWorkflow({ ...options, selectedProjectId }),
      { initialProps: "first" }
    );
    const pending = result.current.handleUploadDatasetFiles("d1", [new File(["a"], "a.txt")]);
    rerender("second");
    await act(async () => {
      upload.resolve(apiResponse({ file_id: "attached" }, 201));
      await pending;
    });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(result.current.datasetFilesById).toEqual({});
  });

  it("reports a created dataset as staged when only the follow-up refresh fails", async () => {
    installFetchMock([
      {
        match: "/datasets",
        method: "POST",
        response: apiResponse({ dataset_id: "dataset-new" }, 201),
      },
    ]);
    const setFlash = vi.fn();
    const refreshProjectData = vi.fn(async () => {
      throw new Error("Network unavailable");
    });

    render(<Harness refreshProjectData={refreshProjectData} setFlash={setFlash} />);
    fireEvent.click(screen.getByRole("button", { name: "Pick question" }));
    await waitFor(() => expect(screen.getByTestId("primary")).toHaveTextContent("question-1"));
    fireEvent.click(screen.getByRole("button", { name: "Create" }));

    await waitFor(() =>
      expect(setFlash).toHaveBeenLastCalledWith(
        "",
        "Dataset staged, but the project view could not be refreshed: Network unavailable"
      )
    );
  });

  it("reports a committed dataset as committed when only the refresh fails", async () => {
    installFetchMock([
      {
        match: "/datasets/dataset-1",
        method: "PATCH",
        response: apiResponse({ dataset_id: "dataset-1", status: "committed" }),
      },
    ]);
    const setFlash = vi.fn();
    const refreshProjectData = vi.fn(async () => {
      throw new Error("Network unavailable");
    });

    render(<Harness refreshProjectData={refreshProjectData} setFlash={setFlash} />);
    fireEvent.click(screen.getByRole("button", { name: "Commit" }));

    await waitFor(() =>
      expect(setFlash).toHaveBeenLastCalledWith(
        "",
        "Dataset committed, but the project view could not be refreshed: Network unavailable"
      )
    );
  });
});
