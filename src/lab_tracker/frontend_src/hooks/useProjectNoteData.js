import * as React from "react";

import { apiListRequest, buildApiPath } from "../shared/api.js";

import { useProjectRequest } from "./useProjectRequest.js";

const { useCallback, useEffect, useState } = React;

const NOTE_PAGE_SIZE = 5;

function useProjectNoteData({
  token,
  selectedProjectId,
  setFlash,
  enabled = true,
  limit = NOTE_PAGE_SIZE,
  captureSource,
}) {
  const [notes, setNotes] = useState([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const startRequest = useProjectRequest(selectedProjectId, token, enabled);

  const refreshRecentNotes = useCallback(
    async (projectId = selectedProjectId) => {
      const isCurrent = startRequest(projectId);
      if (!isCurrent) {
        return [];
      }
      setLoading(true);
      setError("");
      try {
        const { data } = await apiListRequest(
          buildApiPath("/notes", {
            limit,
            offset: 0,
            project_id: projectId,
            recent_first: true,
            capture_source: captureSource,
          }),
          { token }
        );
        if (!isCurrent()) {
          return data;
        }
        const items = Array.isArray(data) ? data : [];
        setNotes(items);
        return items;
      } catch (err) {
        if (isCurrent()) {
          const nextError = err.message || "Unable to load recent notes.";
          setNotes([]);
          setError(nextError);
          setFlash?.("", nextError);
        }
        return [];
      } finally {
        if (isCurrent()) {
          setLoading(false);
        }
      }
    },
    [captureSource, limit, selectedProjectId, setFlash, startRequest, token]
  );

  useEffect(() => {
    setNotes([]);
    if (!enabled || !selectedProjectId) {
      setLoading(false);
      setError("");
      return;
    }

    refreshRecentNotes(selectedProjectId);
  }, [enabled, refreshRecentNotes, selectedProjectId]);

  return {
    error,
    loading,
    notes,
    refreshRecentNotes,
    setNotes,
  };
}

export { useProjectNoteData };
