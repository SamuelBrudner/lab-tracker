import { apiRequest } from "../shared/api.js";
import { useCreateRecord } from "./useCreateRecord.js";

function useSessionActions({
  token,
  canWrite,
  selectedProjectId,
  refreshActiveSessions,
  setBusy,
  setFlash,
  setSessions,
  sessionType,
  sessionPrimaryQuestionId,
}) {
  const createSession = useCreateRecord("/sessions", "session", token);

  async function handleCreateSession(event) {
    event.preventDefault();
    if (!selectedProjectId || !canWrite) {
      return;
    }
    if (sessionType === "scientific" && !sessionPrimaryQuestionId) {
      setFlash("", "Pick a primary question for the scientific session.");
      return;
    }

    setBusy(true);
    setFlash("", "");
    try {
      const body = {
        project_id: selectedProjectId,
        session_type: sessionType,
      };
      if (sessionType === "scientific") {
        body.primary_question_id = sessionPrimaryQuestionId;
      }
      await createSession(body);
      await refreshActiveSessions(selectedProjectId);
      setFlash("Session started.");
    } catch (err) {
      setFlash("", err.message || "Failed to start session.");
    } finally {
      setBusy(false);
    }
  }

  // The caller checks access to the session's own project. For direct links
  // the workspace project (and therefore its canWrite) can be unrelated.
  async function handleCloseSession(sessionId, projectId = "") {
    setBusy(true);
    setFlash("", "");
    try {
      const payload = await apiRequest(`/sessions/${sessionId}`, {
        body: { ended_at: new Date().toISOString(), status: "closed" },
        method: "PATCH",
        token,
      });
      if (projectId && projectId === selectedProjectId) {
        await refreshActiveSessions(selectedProjectId);
      }
      setFlash("Session closed.");
      return payload;
    } catch (err) {
      setFlash("", err.message || "Failed to close session.");
      return null;
    } finally {
      setBusy(false);
    }
  }

  async function handlePromoteSession(sessionId, primaryQuestionId, projectId = "") {
    if (!primaryQuestionId) {
      setFlash("", "Pick a primary question to promote the session.");
      return null;
    }

    setBusy(true);
    setFlash("", "");
    try {
      const payload = await apiRequest(`/sessions/${sessionId}/promote`, {
        body: { primary_question_id: primaryQuestionId },
        method: "POST",
        token,
      });
      if (projectId && projectId === selectedProjectId) {
        setSessions((current) =>
          current.map((item) => (item.session_id === payload.session_id ? payload : item))
        );
      }
      setFlash("Session promoted.");
      return payload;
    } catch (err) {
      setFlash("", err.message || "Failed to promote session.");
      return null;
    } finally {
      setBusy(false);
    }
  }

  return {
    handleCloseSession,
    handleCreateSession,
    handlePromoteSession,
  };
}

export { useSessionActions };
