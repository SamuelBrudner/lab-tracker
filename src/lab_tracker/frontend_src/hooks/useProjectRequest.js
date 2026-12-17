import { useCallback, useLayoutEffect, useRef } from "react";

// A save for the previous project may finish after the new project has
// loaded. Ignore its refresh before it can supersede the current request.
function useProjectRequest(projectId, token, enabled = true) {
  const scope = useRef(null);
  useLayoutEffect(() => {
    if (enabled && projectId) {
      scope.current = { projectId, token, request: 0 };
    }
    return () => {
      scope.current = null;
    };
  }, [enabled, projectId, token]);

  return useCallback((requestedProjectId) => {
    const active = scope.current;
    if (!active || active.projectId !== requestedProjectId || active.token !== token) {
      return null;
    }
    const request = ++active.request;
    return () => active === scope.current && request === active.request;
  }, [token]);
}

export { useProjectRequest };
