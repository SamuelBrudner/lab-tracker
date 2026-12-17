import { useMemo, useState } from "react";

import { readRememberedCaptureContext } from "../features/mobile-capture/capture-helpers.js";

// A remembered session is only a suggestion. A session in the launch link
// needs confirmation from the active list or an explicit choice to replace it.
function useCaptureSession(projectId, sessions, launchSessionId) {
  const context = useMemo(() => ({
    preferred: launchSessionId || readRememberedCaptureContext(projectId).sessionId,
  }), [projectId, launchSessionId]);
  const [choice, setChoice] = useState(null);
  const manual = choice?.context === context;
  const requested = manual ? choice.id : context.preferred;
  const active = sessions.some((session) =>
    session.session_id === requested && session.project_id === projectId
  );
  return {
    sessionId: active ? requested : "",
    setSessionId: (id) => setChoice({ context, id }),
    needsSession: Boolean(launchSessionId && requested && !active),
    rememberedSession: !manual && !launchSessionId && active,
  };
}

export { useCaptureSession };
