import * as React from "react";

import { apiListRequest, buildApiPath, fetchAllPages } from "../shared/api.js";
import { projects as projectsGateway } from "../shared/gateways/index.js";

import { useProjectRequest } from "./useProjectRequest.js";

const { useCallback, useEffect, useMemo, useRef, useState } = React;

const LAST_PROJECT_STORAGE_KEY = "lab-tracker:last-used-project-id";
const EMPTY_PROJECT = {
  projectId: "",
  questions: [],
  datasets: [],
  counts: { datasets: 0, notes: 0, questions: 0 },
  collectionsLoaded: false,
};

function readStoredProjectId() {
  try {
    return globalThis.localStorage?.getItem(LAST_PROJECT_STORAGE_KEY) || "";
  } catch {
    return "";
  }
}

function writeStoredProjectId(value) {
  try {
    const storage = globalThis.localStorage;
    if (!storage) {
      return;
    }
    if (value) {
      storage.setItem(LAST_PROJECT_STORAGE_KEY, value);
    } else {
      storage.removeItem(LAST_PROJECT_STORAGE_KEY);
    }
  } catch {
    // localStorage may be unavailable (private mode, quota); fail silently.
  }
}

function useProjectWorkspaceData({
  token,
  setBusy,
  setFlash,
  enabled = true,
  loadProjectData = true,
}) {
  const [projects, setProjects] = useState([]);
  const [projectsLoaded, setProjectsLoaded] = useState(false);
  // Starts empty: the stored last-used project is only a candidate until
  // refreshProjects validates it against the (authenticated) project list.
  // Seeding state from storage here would be wiped by the not-yet-enabled
  // reset below before auth resolves, so the candidate is read at validation.
  const [selectedProjectId, setSelectedProjectId] = useState("");

  useEffect(() => {
    // Only persist real selections; an empty value means "no projects loaded
    // yet" or "signed out" — keep the previous value so the next session can
    // restore it. Self-healing happens when refreshProjects picks a fallback
    // and that gets written here.
    if (selectedProjectId) {
      writeStoredProjectId(selectedProjectId);
    }
  }, [selectedProjectId]);
  const [data, setData] = useState(EMPTY_PROJECT);
  // Never expose actions on the previous project's records while loading
  // the next one, including when the new request fails.
  const { questions, datasets, counts: projectCounts, collectionsLoaded } =
    data.projectId === selectedProjectId ? data : EMPTY_PROJECT;
  const projectsRequestRef = useRef(0);
  const startRequest = useProjectRequest(selectedProjectId, token, enabled);

  const clearProjectState = useCallback(() => {
    setSelectedProjectId("");
    setData(EMPTY_PROJECT);
  }, []);

  const refreshProjectData = useCallback(
    async (projectId) => {
      const isCurrent = startRequest(projectId);
      if (!isCurrent) {
        return;
      }
      const [nextQuestions, nextDatasets, notePage] = await Promise.all([
        fetchAllPages(buildApiPath("/questions", { project_id: projectId }), { token }),
        fetchAllPages(buildApiPath("/datasets", { project_id: projectId }), { token }),
        apiListRequest(buildApiPath("/notes", { project_id: projectId, limit: 1, offset: 0 }), {
          token,
        }),
      ]);

      if (!isCurrent()) {
        return;
      }
      setData({
        projectId,
        questions: nextQuestions,
        datasets: nextDatasets,
        collectionsLoaded: true,
        counts: {
          datasets: nextDatasets.length,
          notes: notePage.meta.total,
          questions: nextQuestions.length,
        },
      });
    },
    [startRequest, token]
  );

  const refreshProjectCounts = useCallback(
    async (projectId, { clearCollections = false } = {}) => {
      const isCurrent = startRequest(projectId);
      if (!isCurrent) {
        return;
      }
      const [questionPage, datasetPage, notePage] = await Promise.all([
        apiListRequest(buildApiPath("/questions", { project_id: projectId, limit: 1, offset: 0 }), {
          token,
        }),
        apiListRequest(buildApiPath("/datasets", { project_id: projectId, limit: 1, offset: 0 }), {
          token,
        }),
        apiListRequest(buildApiPath("/notes", { project_id: projectId, limit: 1, offset: 0 }), {
          token,
        }),
      ]);

      if (!isCurrent()) {
        return;
      }
      setData((current) => ({
        ...(clearCollections || current.projectId !== projectId ? EMPTY_PROJECT : current),
        projectId,
        counts: {
          datasets: datasetPage.meta.total,
          notes: notePage.meta.total,
          questions: questionPage.meta.total,
        },
      }));
    },
    [startRequest, token]
  );

  const refreshProjects = useCallback(async () => {
    if (!enabled) {
      return [];
    }
    const requestId = projectsRequestRef.current + 1;
    projectsRequestRef.current = requestId;
    const nextProjects = await projectsGateway.listProjects({ token });
    if (projectsRequestRef.current !== requestId) {
      return nextProjects;
    }
    setProjects(nextProjects);
    if (nextProjects.length === 0) {
      clearProjectState();
      return nextProjects;
    }
    const storedProjectId = readStoredProjectId();
    setSelectedProjectId((current) => {
      const candidate = current || storedProjectId;
      if (candidate && nextProjects.some((item) => item.project_id === candidate)) {
        return candidate;
      }
      return nextProjects[0].project_id;
    });
    return nextProjects;
  }, [clearProjectState, enabled, token]);

  useEffect(() => {
    if (!enabled) {
      projectsRequestRef.current += 1;
      setProjects([]);
      setProjectsLoaded(false);
      clearProjectState();
      return;
    }

    let canceled = false;
    setProjectsLoaded(false);
    setBusy(true);
    refreshProjects()
      .catch((err) => {
        if (!canceled) {
          setFlash("", err.message || "Failed to load projects.");
        }
      })
      .finally(() => {
        if (!canceled) {
          setProjectsLoaded(true);
          setBusy(false);
        }
      });

    return () => {
      canceled = true;
    };
  }, [clearProjectState, enabled, refreshProjects, setBusy, setFlash]);

  useEffect(() => {
    if (!enabled || !selectedProjectId) {
      setData(EMPTY_PROJECT);
      return;
    }

    let canceled = false;
    setBusy(true);
    const loader = loadProjectData
      ? refreshProjectData
      : (projectId) => refreshProjectCounts(projectId, { clearCollections: true });
    loader(selectedProjectId)
      .catch((err) => {
        if (!canceled) {
          setFlash("", err.message || "Unable to load project data.");
        }
      })
      .finally(() => {
        if (!canceled) {
          setBusy(false);
        }
      });

    return () => {
      canceled = true;
    };
  }, [
    loadProjectData,
    refreshProjectCounts,
    refreshProjectData,
    selectedProjectId,
    setBusy,
    setFlash,
    enabled,
  ]);

  const stagedQuestions = useMemo(
    () => questions.filter((item) => item.status === "staged"),
    [questions]
  );
  const activeQuestions = useMemo(
    () => questions.filter((item) => item.status === "active"),
    [questions]
  );
  const stagedDatasets = useMemo(
    () => datasets.filter((item) => item.status === "staged"),
    [datasets]
  );
  const selectedProject = useMemo(
    () => projects.find((item) => item.project_id === selectedProjectId) || null,
    [projects, selectedProjectId]
  );

  return {
    activeQuestions,
    collectionsLoaded,
    datasets,
    noteCount: projectCounts.notes,
    projects,
    projectsLoaded,
    questionCount: projectCounts.questions,
    questions,
    refreshProjectData,
    refreshProjectCounts,
    refreshProjects,
    selectedProject,
    selectedProjectId,
    setSelectedProjectId,
    stagedDatasets,
    stagedQuestions,
    datasetCount: projectCounts.datasets,
  };
}

export { useProjectWorkspaceData };
