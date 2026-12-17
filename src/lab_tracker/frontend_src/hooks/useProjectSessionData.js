import * as React from "react";

import { buildApiPath, fetchAllPages } from "../shared/api.js";

import { useProjectRequest } from "./useProjectRequest.js";

const { useCallback, useEffect, useState } = React;

function useProjectSessionData({ token, selectedProjectId, setFlash, enabled = true }) {
  const [sessions, setSessions] = useState([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [loadedProject, setLoadedProject] = useState("");
  const startRequest = useProjectRequest(selectedProjectId, token, enabled);

  const refreshActiveSessions = useCallback(
    async (projectId = selectedProjectId) => {
      const isCurrent = startRequest(projectId);
      if (!isCurrent) {
        return [];
      }
      setLoading(true);
      setError("");
      try {
        const items = await fetchAllPages(
          buildApiPath("/sessions", {
            project_id: projectId,
            status: "active",
          }),
          { token }
        );
        if (!isCurrent()) {
          return items;
        }
        const nextItems = Array.isArray(items) ? items : [];
        setSessions(nextItems);
        return nextItems;
      } catch (err) {
        if (isCurrent()) {
          const nextError = err.message || "Unable to load active sessions.";
          setSessions([]);
          setError(nextError);
          setFlash("", nextError);
        }
        return [];
      } finally {
        if (isCurrent()) {
          setLoadedProject(projectId);
          setLoading(false);
        }
      }
    },
    [selectedProjectId, setFlash, startRequest, token]
  );

  useEffect(() => {
    if (!enabled || !selectedProjectId) {
      setLoadedProject("");
      setLoading(false);
      setError("");
      setSessions([]);
      return;
    }

    refreshActiveSessions(selectedProjectId);
  }, [enabled, refreshActiveSessions, selectedProjectId]);

  return {
    error,
    loading: loading || Boolean(enabled && selectedProjectId && loadedProject !== selectedProjectId),
    refreshActiveSessions,
    sessions: loadedProject === selectedProjectId ? sessions : [],
    setSessions,
  };
}

export { useProjectSessionData };
