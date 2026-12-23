import * as React from "react";

import { AUTH_REJECTED_EVENT } from "../shared/api.js";
import { auth as authGateway } from "../shared/gateways/index.js";
import { createAuthStorage, persistAuthSession } from "../shared/auth-storage.js";
import {
  INVITED_PASSWORD_MIN_LENGTH,
  TOKEN_EXPIRES_AT_STORAGE_KEY,
  TOKEN_STORAGE_KEY,
} from "../shared/constants.js";
import { isStaticDemoEnabled } from "../shared/static-demo-api.js";
import { claimLocalDraftsFor, clearAllLocalDrafts } from "./useLocalDraft.js";

const { useCallback, useEffect, useLayoutEffect, useMemo, useState } = React;
const REFRESH_MARGIN_MS = 5 * 60 * 1000;
const MIN_REFRESH_DELAY_MS = 60 * 1000;
const REFRESH_RETRY_MS = 60 * 1000;
const SESSION_EXPIRED_MESSAGE = "Your session expired. Please sign in again.";

function readInitialInvitation() {
  const fragmentParams = new URLSearchParams((window.location.hash || "").replace(/^#/, ""));
  const queryParams = new URLSearchParams(window.location.search || "");
  const fragmentToken = fragmentParams.get("invite") || "";
  const queryToken = queryParams.get("invite") || "";
  const token = fragmentToken || queryToken;
  const email = fragmentToken
    ? fragmentParams.get("email") || queryParams.get("email") || ""
    : queryParams.get("email") || "";
  if (!token) {
    return { cleanUrl: "", email: "", token: "" };
  }

  // Fragment invitations keep the token out of HTTP requests. Continue to
  // accept previously issued query links, but scrub either representation
  // before session/bootstrap requests begin.
  fragmentParams.delete("invite");
  fragmentParams.delete("email");
  queryParams.delete("invite");
  queryParams.delete("email");
  const cleanSearch = queryParams.toString();
  const cleanFragment = fragmentParams.toString();
  return {
    cleanUrl: `${window.location.pathname}${cleanSearch ? `?${cleanSearch}` : ""}${
      cleanFragment ? `#${cleanFragment}` : ""
    }`,
    email,
    token,
  };
}

function readInitialToken(storage) {
  return storage.getItem(TOKEN_STORAGE_KEY) || (isStaticDemoEnabled() ? "demo-token" : "");
}

function readInitialTokenExpiresAt(storage) {
  return storage.getItem(TOKEN_EXPIRES_AT_STORAGE_KEY) || "";
}

function parseExpiryMs(expiresAt) {
  const value = Date.parse(expiresAt || "");
  return Number.isFinite(value) ? value : null;
}

function refreshDelayMs(expiresAtMs, nowMs = Date.now()) {
  return Math.max(MIN_REFRESH_DELAY_MS, expiresAtMs - nowMs - REFRESH_MARGIN_MS);
}

function sessionExpiredMessage(message) {
  const text = String(message || "").trim();
  if (!text || /token|auth|credential|session/i.test(text)) {
    return SESSION_EXPIRED_MESSAGE;
  }
  return text;
}

function useAuthSession({ replace, setBusy, setFlash, storage }) {
  // One injected storage adapter for the tab; guards every read/write/remove and
  // falls back to memory so a persistence failure can never crash the session.
  const authStorage = useMemo(() => storage ?? createAuthStorage(), [storage]);
  const [initialInvitation] = useState(readInitialInvitation);
  const [token, setToken] = useState(() => readInitialToken(authStorage));
  const [tokenExpiresAt, setTokenExpiresAt] = useState(() =>
    readInitialTokenExpiresAt(authStorage)
  );
  const [user, setUser] = useState(null);
  const [authChecked, setAuthChecked] = useState(false);
  const [authEnabled, setAuthEnabled] = useState(true);
  const [persistenceDegraded, setPersistenceDegraded] = useState(() => authStorage.isDegraded());

  const [authMode, setAuthMode] = useState(initialInvitation.token ? "register" : "login");
  const [authUsername, setAuthUsername] = useState(initialInvitation.email);
  const [authPassword, setAuthPassword] = useState("");
  const [authPasswordConfirmation, setAuthPasswordConfirmation] = useState("");
  const [authBootstrapToken, setAuthBootstrapToken] = useState("");
  const [authBootstrapStatus, setAuthBootstrapStatus] = useState(null);
  const [authInviteEmail] = useState(initialInvitation.email);
  const [authInviteToken, setAuthInviteToken] = useState(initialInvitation.token);
  const [authBusy, setAuthBusy] = useState(false);

  useLayoutEffect(() => {
    if (!initialInvitation.token || !initialInvitation.cleanUrl) {
      return;
    }
    window.history.replaceState(window.history.state, "", initialInvitation.cleanUrl);
  }, [initialInvitation.cleanUrl, initialInvitation.token]);

  const canWrite = useMemo(
    () => Boolean(user && (user.role === "admin" || user.role === "editor")),
    [user]
  );

  // An older tab can keep running after someone else signs in, even while
  // /auth/me or a token refresh is in flight. Check ownership at reply time.
  const ownsSavedSession = useCallback(
    () => readInitialToken(authStorage) === token,
    [authStorage, token]
  );

  const clearSavedSession = useCallback(() => {
    if (!ownsSavedSession()) return;
    authStorage.removeItem(TOKEN_STORAGE_KEY);
    authStorage.removeItem(TOKEN_EXPIRES_AT_STORAGE_KEY);
    if (authStorage.isDegraded()) setPersistenceDegraded(true);
  }, [authStorage, ownsSavedSession]);

  const clearSession = useCallback(() => {
    clearSavedSession();
    setToken("");
    setTokenExpiresAt("");
    setUser(null);
  }, [clearSavedSession]);

  const persistTokenForReload = useCallback(
    (nextToken, nextExpiresAt = "") => {
      const persisted = persistAuthSession(authStorage, nextToken, nextExpiresAt);
      if (authStorage.isDegraded()) {
        setPersistenceDegraded(true);
      }
      return persisted;
    },
    [authStorage]
  );

  const applyAuthPayload = useCallback((payload, { refresh = false } = {}) => {
    // Interactive sign-in takes over this browser. A background refresh may
    // update only its own tab if the saved session has since changed.
    if (!refresh || ownsSavedSession()) {
      claimLocalDraftsFor(payload.user.user_id);
      persistTokenForReload(payload.access_token, payload.expires_at);
    }
    setToken(payload.access_token);
    setTokenExpiresAt(payload.expires_at);
    setUser(payload.user);
  }, [ownsSavedSession, persistTokenForReload]);

  useEffect(() => {
    function handleAuthRejected(event) {
      // Only a rejection of the credential this session holds signs it out; a
      // 401 from a request that sent another (or no) credential says nothing
      // about the current session.
      const rejectedToken = event.detail?.token || "";
      if (!token || rejectedToken !== token) {
        return;
      }
      clearSession();
      setFlash("", sessionExpiredMessage(event.detail?.message));
    }

    window.addEventListener(AUTH_REJECTED_EVENT, handleAuthRejected);
    return () => {
      window.removeEventListener(AUTH_REJECTED_EVENT, handleAuthRejected);
    };
  }, [clearSession, setFlash, token]);

  useEffect(() => {
    let canceled = false;

    authGateway
      .getBootstrapStatus()
      .then((status) => {
        if (!canceled) {
          setAuthBootstrapStatus(status);
          if (status?.bootstrap_token) {
            setAuthBootstrapToken((current) => current || status.bootstrap_token);
          }
        }
      })
      .catch(() => {
        if (!canceled) {
          setAuthBootstrapStatus(null);
        }
      });

    setBusy(true);
    if (token) {
      setFlash("", "");
    }
    authGateway
      .getCurrentUser(token ? { notifyAuthRejected: false, token } : {})
      .then(({ authEnabled: nextAuthEnabled, user: nextUser }) => {
        if (!canceled) {
          setAuthEnabled(nextAuthEnabled);
          if (ownsSavedSession()) claimLocalDraftsFor(nextUser?.user_id);
          setUser(nextUser);
          if (!nextAuthEnabled && token) {
            clearSavedSession();
            setToken("");
            setTokenExpiresAt("");
          }
        }
      })
      .catch((err) => {
        if (!canceled) {
          setAuthEnabled(true);
          setUser(null);
          if (token && (err.status === 401 || err.status === 403)) {
            clearSession();
            setFlash("", sessionExpiredMessage(err.message));
          } else if (token) {
            setFlash("", err.message || "Could not verify the saved session.");
          }
        }
      })
      .finally(() => {
        if (!canceled) {
          setAuthChecked(true);
          setBusy(false);
        }
      });

    return () => {
      canceled = true;
    };
  }, [clearSavedSession, clearSession, ownsSavedSession, setBusy, setFlash, token]);

  useEffect(() => {
    if (!authEnabled || !token || !tokenExpiresAt || isStaticDemoEnabled()) {
      return undefined;
    }
    const expiresAtMs = parseExpiryMs(tokenExpiresAt);
    if (expiresAtMs === null) {
      return undefined;
    }

    let canceled = false;
    let timeoutId = null;

    function scheduleRefresh(delayMs) {
      timeoutId = window.setTimeout(refreshSession, delayMs);
    }

    async function refreshSession() {
      try {
        const payload = await authGateway.refreshSession({
          notifyAuthRejected: false,
          token,
        });
        if (!canceled) {
          applyAuthPayload(payload, { refresh: true });
        }
      } catch (err) {
        if (canceled) {
          return;
        }
        if (err.status === 401 || err.status === 403) {
          clearSession();
          setFlash("", sessionExpiredMessage(err.message));
          return;
        }
        setFlash("", err.message || "Could not refresh the saved session. Lab Tracker will retry.");
        scheduleRefresh(REFRESH_RETRY_MS);
      }
    }

    scheduleRefresh(refreshDelayMs(expiresAtMs));
    return () => {
      canceled = true;
      if (timeoutId !== null) {
        window.clearTimeout(timeoutId);
      }
    };
  }, [
    applyAuthPayload,
    authEnabled,
    clearSession,
    setFlash,
    token,
    tokenExpiresAt,
  ]);

  useEffect(() => {
    if (
      token ||
      authInviteToken ||
      authMode !== "login" ||
      !authBootstrapStatus?.first_admin_available
    ) {
      return;
    }
    setAuthMode("setup");
  }, [authBootstrapStatus, authInviteToken, authMode, token]);

  async function handleAuthSubmit(event) {
    event.preventDefault();
    if (!authUsername.trim() || !authPassword) {
      setFlash("", "Username and password are required.");
      return;
    }
    if (authMode === "setup" && !authBootstrapToken.trim()) {
      setFlash("", "Bootstrap token is required for the first admin account.");
      return;
    }
    if (authMode === "register" && authInviteToken) {
      if (authPassword.length < INVITED_PASSWORD_MIN_LENGTH) {
        setFlash(
          "",
          `Password must be at least ${INVITED_PASSWORD_MIN_LENGTH} characters long.`
        );
        return;
      }
      if (authPassword !== authPasswordConfirmation) {
        setFlash("", "Password confirmation does not match.");
        return;
      }
    }

    setAuthBusy(true);
    setFlash("", "");
    try {
      const isRegistration = authMode === "register" || authMode === "setup";
      // The session-issuing response is validated at the gateway: a malformed
      // token payload throws one ContractError instead of silently applying an
      // empty token / null user.
      const payload = await authGateway.authenticate(
        isRegistration ? "/auth/register" : "/auth/login",
        {
          ...(authMode === "setup"
            ? {
                bootstrap_token: authBootstrapToken.trim(),
                role: "admin",
              }
            : {}),
          ...(authMode === "register" && authInviteToken
            ? {
                invite_token: authInviteToken,
                password_confirmation: authPasswordConfirmation,
              }
            : {}),
          password: authPassword,
          username: authUsername.trim(),
        }
      );
      applyAuthPayload(payload);
      setAuthBootstrapToken("");
      setAuthInviteToken("");
      setAuthPassword("");
      setAuthPasswordConfirmation("");
      if (authInviteToken) {
        replace("/app/setup");
      }
      setFlash(
        authMode === "setup"
          ? "Admin account created. You are signed in."
          : authInviteToken
          ? "Invited account created. You are signed in."
          : authMode === "register"
          ? "Viewer account created. You are signed in."
          : "Signed in successfully."
      );
    } catch (err) {
      setFlash("", err.message || "Authentication failed.");
    } finally {
      setAuthBusy(false);
    }
  }

  function handleLogout() {
    if (!authEnabled) {
      replace("/app");
      return;
    }
    // localStorage is per-origin, so unsent research prose would otherwise be
    // offered to whoever signs in next on a shared lab machine.
    clearAllLocalDrafts(user?.user_id);
    clearSession();
    setAuthBootstrapToken("");
    setAuthPassword("");
    setAuthPasswordConfirmation("");
    replace("/app");
    setFlash("Signed out.", "");
  }

  return {
    authBusy,
    authBootstrapStatus,
    authBootstrapToken,
    authChecked,
    authEnabled,
    authInviteEmail,
    authInviteToken,
    authMode,
    authPassword,
    authPasswordConfirmation,
    authUsername,
    canWrite,
    handleAuthSubmit,
    handleLogout,
    persistenceDegraded,
    persistTokenForReload,
    setAuthMode,
    setAuthBootstrapToken,
    setAuthPassword,
    setAuthPasswordConfirmation,
    setAuthUsername,
    token,
    tokenExpiresAt,
    user,
  };
}

export { useAuthSession };
