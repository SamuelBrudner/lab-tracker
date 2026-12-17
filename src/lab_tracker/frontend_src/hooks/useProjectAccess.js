import { useCallback, useEffect, useMemo, useState } from "react";

import { projects } from "../shared/gateways/index.js";

// The caller's effective role is independent of the paginated directory.
// Only views displaying the directory need to load its pages.
function useProjectAccess(projectId, { token, user, enabled = true, includeMembers = false } = {}) {
  const [access, setAccess] = useState(null);
  const [directory, setDirectory] = useState(null);
  const [reloadNonce, setReloadNonce] = useState(0);
  const refresh = useCallback(() => setReloadNonce((nonce) => nonce + 1), []);
  const isAdmin = user?.role === "admin";
  const userId = user?.user_id;
  // Key both results to the current project and login. A previous role must
  // stop granting access as soon as either changes, before effects run.
  const scope = useMemo(
    () => enabled && projectId ? { projectId, token, userId, isAdmin, reloadNonce } : null,
    [enabled, projectId, token, userId, isAdmin, reloadNonce]
  );

  useEffect(() => {
    if (!scope || scope.isAdmin) {
      return;
    }
    let canceled = false;
    projects.getAccess(scope.projectId, { token: scope.token })
      .then((data) => {
        if (data.project_id !== scope.projectId) {
          throw new Error("Received access for a different project.");
        }
        if (!canceled) {
          setAccess({ scope, role: data.role });
        }
      })
      .catch((err) => {
        if (!canceled) {
          setAccess({
            scope,
            error: `Could not confirm your access to this project: ${err?.message || "membership lookup failed."}`,
          });
        }
      });
    return () => {
      canceled = true;
    };
  }, [scope]);

  useEffect(() => {
    if (!includeMembers || !scope) {
      return;
    }
    let canceled = false;
    projects.listMembers(scope.projectId, { token: scope.token })
      .then(({ data }) => {
        if (!canceled) {
          setDirectory({ scope, members: data });
        }
      })
      .catch((err) => {
        if (!canceled) {
          setDirectory({ scope, error: err.message || "Unable to load project members." });
        }
      });
    return () => {
      canceled = true;
    };
  }, [includeMembers, scope]);

  const current = access?.scope === scope ? access : null;
  const roster = includeMembers && directory?.scope === scope ? directory : null;
  const role = isAdmin ? "owner" : current?.role || "";
  return {
    projectId,
    status: !scope ? "idle" : role ? "ready" : current?.error ? "error" : "loading",
    role,
    members: roster?.members || [],
    membersError: roster?.error || "",
    error: current?.error || "",
    canContribute: role === "contributor" || role === "owner",
    canManage: role === "owner",
    refresh,
  };
}

export { useProjectAccess };
