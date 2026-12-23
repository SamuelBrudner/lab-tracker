import { useMemo } from "react";

import { useProjectValue } from "./useProjectWorkspaceForms.js";

import { readRememberedCaptureContext } from "../features/mobile-capture/capture-helpers.js";

// A remembered session is only a suggestion. A session in the launch link
// needs confirmation from the active list or an explicit choice to replace it.
function useCaptureSession(projectId, sessions, launchSessionId, ownerId) {
  const preferred = useMemo(
    () => launchSessionId || readRememberedCaptureContext(projectId, ownerId).sessionId,
    [projectId, launchSessionId, ownerId]
  );
  // An explicit selection (including "No session") travels with the draft
  // if this tab visits another project before the user saves.
  const [choice, setSessionId] = useProjectValue(`${ownerId}:${projectId}:${launchSessionId}`, null);
  const manual = choice !== null;
  const requested = choice ?? preferred;
  const active = sessions.some((session) =>
    session.session_id === requested && session.project_id === projectId
  );
  return {
    sessionId: active ? requested : "",
    selectedSessionId: active || manual ? requested : "",
    setSessionId,
    needsSession: Boolean((manual || launchSessionId) && requested && !active),
    rememberedSession: !manual && !launchSessionId && active,
  };
}

export { useCaptureSession };
