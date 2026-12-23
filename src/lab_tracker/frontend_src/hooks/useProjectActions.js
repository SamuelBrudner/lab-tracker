import { useState } from "react";

import { flashAfterRefresh } from "./flashAfterRefresh.js";
import { useCreateRecord } from "./useCreateRecord.js";

const EMPTY_PROJECT = { name: "", description: "" };

function useProjectActions({
  token,
  canWrite,
  refreshProjects,
  setBusy,
  setFlash,
  setSelectedProjectId,
  onCreated,
  success = "Project created.",
}) {
  const createProject = useCreateRecord("/projects", "project", token);
  const [creatingProject, setCreatingProject] = useState(false);
  const [draft, setDraft] = useState(EMPTY_PROJECT);

  async function handleCreateProject(event, draftId) {
    event.preventDefault();
    if (!canWrite || creatingProject) {
      return;
    }
    if (!draft.name.trim()) {
      setFlash("", "Project name is required.");
      return;
    }

    const name = draft.name.trim();
    const description = draft.description.trim() || null;
    setCreatingProject(true);
    setBusy(true);
    setFlash("", "");
    try {
      const created = await createProject({ name, description }, draftId);
      setDraft((current) => current === draft ? EMPTY_PROJECT : current);
      await flashAfterRefresh({
        refresh: async () => {
          await refreshProjects();
          setSelectedProjectId(created.project_id);
          onCreated?.();
        },
        setFlash,
        success,
      });
      return true;
    } catch (err) {
      setFlash("", err.message || "Failed to create project.");
    } finally {
      setCreatingProject(false);
      setBusy(false);
    }
  }

  return {
    creatingProject,
    handleCreateProject,
    projectName: draft.name,
    projectDescription: draft.description,
    setProjectName: (name) => setDraft((current) => ({ ...current, name })),
    setProjectDescription: (description) => setDraft((current) => ({ ...current, description })),
  };
}

export { useProjectActions };
