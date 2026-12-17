import * as React from "react";

import { apiRequest, fetchAllPages } from "../shared/api.js";
import { flashAfterRefresh } from "./flashAfterRefresh.js";
import { useCreateRecord } from "./useCreateRecord.js";
import { useProjectDraft } from "./useProjectWorkspaceForms.js";

const { useCallback, useEffect, useRef, useState } = React;
const EMPTY_DATASET = { primary: "", secondary: "" };

function useDatasetWorkflow({
  token,
  canWrite,
  selectedProjectId,
  questions,
  datasets,
  refreshProjectData,
  setBusy,
  setFlash,
}) {
  const createDataset = useCreateRecord("/datasets", "dataset", token);
  const { draft, edit, clearSaved } = useProjectDraft(selectedProjectId, EMPTY_DATASET);
  const activeQuestions = questions.filter((item) => item.status === "active");
  const datasetPrimaryQuestionId = activeQuestions.some((item) => item.question_id === draft.primary)
    ? draft.primary
    : activeQuestions[0]?.question_id || "";
  const [datasetFilesById, setDatasetFilesById] = useState({});
  const fileSession = useRef(0);

  const loadDatasetFiles = useCallback(
    async (datasetId, { force = false } = {}) => {
      if (!datasetId) {
        return null;
      }
      const currentState = datasetFilesById[datasetId];
      if (
        !force &&
        currentState &&
        currentState.loaded &&
        !currentState.loading &&
        !currentState.error
      ) {
        return currentState.items;
      }

      // A later refresh or session reset replaces this entry and invalidates the request.
      const request = Symbol();
      setDatasetFilesById((current) => ({
        ...current,
        [datasetId]: {
          error: "",
          items: current[datasetId]?.items || [],
          loaded: current[datasetId]?.loaded || false,
          loading: true,
          request,
        },
      }));

      let files = null;
      let error = "";
      try {
        const items = await fetchAllPages(`/datasets/${datasetId}/files`, { token });
        files = Array.isArray(items) ? items : [];
      } catch (err) {
        error = err.message || "Failed to load dataset files.";
      }
      setDatasetFilesById((current) => {
        const entry = current[datasetId];
        if (entry?.request !== request) {
          return current;
        }
        return {
          ...current,
          [datasetId]: {
            error,
            items: files ?? entry.items,
            loaded: true,
            loading: false,
          },
        };
      });
      return files;
    },
    [datasetFilesById, token]
  );

  useEffect(() => {
    setDatasetFilesById({});
    return () => {
      // A pending upload or delete must not start a refresh for a past session.
      fileSession.current += 1;
    };
  }, [selectedProjectId, token]);

  useEffect(() => {
    const stagedIds = new Set(
      (datasets || []).filter((item) => item.status === "staged").map((item) => item.dataset_id)
    );
    setDatasetFilesById((current) => {
      const nextEntries = Object.entries(current).filter(([datasetId]) => stagedIds.has(datasetId));
      return nextEntries.length === Object.keys(current).length
        ? current
        : Object.fromEntries(nextEntries);
    });
  }, [datasets]);

  async function handleUploadDatasetFiles(datasetId, files) {
    if (!canWrite) {
      return;
    }
    const selected = Array.isArray(files) ? files : [];
    if (selected.length === 0) {
      setFlash("", "Select at least one file to attach.");
      return;
    }

    const session = fileSession.current;
    let uploadedCount = 0;
    setBusy(true);
    setFlash("", "");
    try {
      for (const file of selected) {
        const formData = new FormData();
        formData.append("file", file);
        await apiRequest(`/datasets/${datasetId}/files`, {
          body: formData,
          method: "POST",
          token,
        });
        uploadedCount += 1;
      }
      if (session === fileSession.current) {
        setFlash(uploadedCount === 1 ? "Dataset file attached." : "Dataset files attached.");
      }
    } catch (err) {
      if (session === fileSession.current) {
        setFlash("", err.message || "Failed to attach dataset file.");
      }
    } finally {
      // The server may have accepted a write even when its reply was lost.
      if (session === fileSession.current) {
        await loadDatasetFiles(datasetId, { force: true });
      }
      setBusy(false);
    }
  }

  async function handleDeleteDatasetFile(datasetId, fileId) {
    if (!canWrite) {
      return;
    }
    const session = fileSession.current;
    setBusy(true);
    setFlash("", "");
    try {
      await apiRequest(`/datasets/${datasetId}/files/${fileId}`, {
        method: "DELETE",
        token,
      });
      if (session === fileSession.current) {
        setFlash("Dataset file removed.");
      }
    } catch (err) {
      if (session === fileSession.current) {
        setFlash("", err.message || "Failed to remove dataset file.");
      }
    } finally {
      if (session === fileSession.current) {
        await loadDatasetFiles(datasetId, { force: true });
      }
      setBusy(false);
    }
  }

  async function handleCreateDataset(event) {
    event.preventDefault();
    if (!selectedProjectId || !canWrite) {
      return;
    }
    if (!datasetPrimaryQuestionId) {
      setFlash("", "Pick a primary question for the dataset.");
      return;
    }

    const secondaryQuestionIds = draft.secondary
      .split(",")
      .map((item) => item.trim())
      .filter((item) => item && item !== datasetPrimaryQuestionId);

    setBusy(true);
    setFlash("", "");
    try {
      try {
        await createDataset({
          primary_question_id: datasetPrimaryQuestionId,
          project_id: selectedProjectId,
          secondary_question_ids: secondaryQuestionIds,
        });
      } catch (err) {
        setFlash("", err.message || "Failed to create dataset.");
        return;
      }
      clearSaved({ primary: datasetPrimaryQuestionId, secondary: "" });
      await flashAfterRefresh({
        refresh: () => refreshProjectData(selectedProjectId),
        setFlash,
        success: "Dataset staged.",
      });
    } finally {
      setBusy(false);
    }
  }

  async function handleCommitDataset(datasetId) {
    if (!canWrite) {
      return;
    }
    const fileState = datasetFilesById[datasetId];
    if (
      fileState &&
      fileState.loaded &&
      !fileState.loading &&
      !fileState.error &&
      fileState.items.length === 0
    ) {
      setFlash("", "Attach at least one file before committing a dataset.");
      return;
    }

    setBusy(true);
    setFlash("", "");
    try {
      let updated;
      try {
        updated = await apiRequest(`/datasets/${datasetId}`, {
          body: { status: "committed" },
          method: "PATCH",
          token,
        });
      } catch (err) {
        setFlash("", err.message || "Failed to commit dataset.");
        return;
      }
      await flashAfterRefresh({
        refresh: () => refreshProjectData(selectedProjectId),
        setFlash,
        success:
          updated && updated.status === "committed" ? "Dataset committed." : "Dataset updated.",
      });
    } finally {
      setBusy(false);
    }
  }

  return {
    datasetFilesById,
    datasetPrimaryQuestionId,
    datasetSecondaryRaw: draft.secondary,
    handleCommitDataset,
    handleCreateDataset,
    handleDeleteDatasetFile,
    handleUploadDatasetFiles,
    loadDatasetFiles,
    setDatasetPrimaryQuestionId: edit("primary"),
    setDatasetSecondaryRaw: edit("secondary"),
  };
}

export { useDatasetWorkflow };
