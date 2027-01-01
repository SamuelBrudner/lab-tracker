import { apiResponse, errorResponse } from "./utils.js";

// The personal endpoint applies a partial edit to the latest row, and returns
// that whole row. The server resolves the user from the session.
export function personalSchedule(initial, afterSave = {}) {
  const match = `/projects/${initial.project_id}/graph-draft-batch-settings`;
  let stored = {
    email_notifications_enabled: false,
    notification_email: null,
    external_context_policy: "own_notes_only",
    ...initial,
  };
  let saved = null;
  return {
    get saved() { return saved; },
    routes: [
      { match, response: () => apiResponse(stored) },
      {
        match, method: "PATCH", response: ({ init }) => {
          const patch = JSON.parse(init.body);
          if ("user_id" in patch) return errorResponse("Cannot choose another user.", 422);
          stored = { ...stored, ...patch, ...afterSave };
          saved = stored;
          return apiResponse(stored);
        },
      },
    ],
  };
}
