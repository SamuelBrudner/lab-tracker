import { useRef } from "react";

import { apiRequest } from "../shared/api.js";
import { newCaptureId } from "../shared/capture-upload.js";

// A lost reply can mean the record already exists. Keep one unconfirmed
// submission per project in this account's form, including across project switches.
function useCreateRecord(path, entity, token) {
  const attempts = useRef(new Map());

  return async (fields, draftId) => {
    const project = fields.project_id;
    const content = JSON.stringify(fields);
    const previous = attempts.current.get(project);
    const attempt = !draftId && previous?.content === content
      ? previous
      : { content, id: draftId || newCaptureId() };
    attempts.current.set(project, attempt);

    const record = await apiRequest(path, {
      body: { ...fields, client_capture_id: attempt.id },
      method: "POST",
      token,
    });
    if (!record?.[`${entity}_id`]) {
      throw new Error(`The server did not confirm the ${entity}. Please retry.`);
    }
    if (attempts.current.get(project) === attempt) {
      attempts.current.delete(project);
    }
    return record;
  };
}

export { useCreateRecord };
