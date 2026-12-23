import * as React from "react";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { AUTH_REJECTED_EVENT, apiRequest } from "../shared/api.js";
import { createAuthStorage } from "../shared/auth-storage.js";
import {
  TOKEN_EXPIRES_AT_STORAGE_KEY,
  TOKEN_STORAGE_KEY,
} from "../shared/constants.js";
import { apiResponse, errorResponse, installAuthFetchMock } from "../test/utils.js";
import { useAuthSession } from "./useAuthSession.js";
import { DRAFT_KEY_PREFIX, DraftOwner, useLocalDraft } from "./useLocalDraft.js";

const USER = {
  created_at: "2026-06-18T12:00:00Z",
  role: "admin",
  user_id: "00000000-0000-0000-0000-000000000001",
  username: "sam",
};

function noop() {}

afterEach(() => {
  vi.useRealTimers();
});

function AuthHarness({
  replace = noop,
  setBusy = noop,
  setFlash = noop,
  storage = undefined,
  withProbe = false,
}) {
  const session = useAuthSession({ replace, setBusy, setFlash, storage });
  async function probe() {
    try {
      await apiRequest("/protected", { token: session.token });
    } catch {
      // The session hook handles auth rejection via the API-layer event.
    }
  }
  return (
    <>
      <span data-testid="token">{session.token}</span>
      <span data-testid="expires-at">{session.tokenExpiresAt}</span>
      <span data-testid="auth-mode">{session.authMode}</span>
      <span data-testid="bootstrap-token">{session.authBootstrapToken}</span>
      <span data-testid="degraded">{String(session.persistenceDegraded)}</span>
      {withProbe ? (
        <button type="button" onClick={probe}>
          Probe API
        </button>
      ) : null}
    </>
  );
}

async function flushAuthEffects() {
  await act(async () => {
    await Promise.resolve();
    await Promise.resolve();
  });
}

const minute = 60_000;

function expiresIn(minutes) {
  return new Date(Date.now() + minutes * minute).toISOString();
}

async function advanceClock(ms) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

async function openExpiringSession(refresh, storage) {
  vi.useFakeTimers({ toFake: ["Date", "setTimeout", "clearTimeout"] });
  localStorage.setItem(TOKEN_STORAGE_KEY, "stored-token");
  localStorage.setItem(TOKEN_EXPIRES_AT_STORAGE_KEY, expiresIn(4));
  installAuthFetchMock([
    { match: "/auth/me", response: apiResponse(USER, 200, { auth_enabled: true }) },
    { match: "/auth/refresh", method: "POST", response: refresh },
  ]);
  const tab = render(<AuthHarness storage={storage} />);
  await flushAuthEffects();
  return tab;
}

describe("useAuthSession", () => {
  it("preserves a saved token when boot session restore fails offline", async () => {
    localStorage.setItem(TOKEN_STORAGE_KEY, "stored-token");
    const setBusy = vi.fn();
    const setFlash = vi.fn();
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        throw new TypeError("Network unavailable");
      })
    );

    render(<AuthHarness setBusy={setBusy} setFlash={setFlash} />);

    await waitFor(() => expect(setBusy).toHaveBeenLastCalledWith(false));
    expect(screen.getByTestId("token")).toHaveTextContent("stored-token");
    expect(localStorage.getItem(TOKEN_STORAGE_KEY)).toBe("stored-token");
    expect(setFlash).toHaveBeenCalledWith("", "Network unavailable");
  });

  it("clears a saved token when the server rejects it", async () => {
    localStorage.setItem(TOKEN_STORAGE_KEY, "expired-token");
    const setBusy = vi.fn();
    installAuthFetchMock([
      {
        match: "/auth/me",
        response: errorResponse("Invalid token.", 401),
      },
    ]);

    render(<AuthHarness setBusy={setBusy} />);

    await waitFor(() => expect(localStorage.getItem(TOKEN_STORAGE_KEY)).toBeNull());
    expect(localStorage.getItem(TOKEN_EXPIRES_AT_STORAGE_KEY)).toBeNull();
    expect(screen.getByTestId("token")).toBeEmptyDOMElement();
  });

  it("refreshes before expiry and uses the new credentials on the next refresh", async () => {
    const renewedExpiry = expiresIn(60);
    await openExpiringSession(({ init }) => {
      if (init.headers.Authorization === "Bearer stored-token") {
        return apiResponse({ access_token: "short-token", expires_at: expiresIn(2), user: USER });
      }
      if (init.headers.Authorization === "Bearer short-token") {
        return apiResponse({ access_token: "renewed-token", expires_at: renewedExpiry, user: USER });
      }
      return errorResponse("Unknown token", 401);
    });

    // Short-lived credentials need renewing, but must not cause a refresh loop.
    await advanceClock(minute - 1);
    expect(screen.getByTestId("token")).toHaveTextContent("stored-token");
    await advanceClock(1);
    expect(screen.getByTestId("token")).toHaveTextContent("short-token");
    expect(localStorage.getItem(TOKEN_STORAGE_KEY)).toBe("short-token");
    await advanceClock(minute - 1);
    expect(screen.getByTestId("token")).toHaveTextContent("short-token");
    await advanceClock(1);
    expect(screen.getByTestId("token")).toHaveTextContent("renewed-token");
    expect(screen.getByTestId("expires-at")).toHaveTextContent(renewedExpiry);
    expect(localStorage.getItem(TOKEN_STORAGE_KEY)).toBe("renewed-token");
    expect(localStorage.getItem(TOKEN_EXPIRES_AT_STORAGE_KEY)).toBe(renewedExpiry);
  });

  it("keeps the session during an outage and retries before the token expires", async () => {
    await openExpiringSession([
      errorResponse("Server unavailable", 503),
      apiResponse({ access_token: "retried-token", expires_at: expiresIn(60), user: USER }),
    ]);
    await advanceClock(minute);
    expect(screen.getByTestId("token")).toHaveTextContent("stored-token");
    expect(localStorage.getItem(TOKEN_STORAGE_KEY)).toBe("stored-token");
    await advanceClock(minute);
    expect(screen.getByTestId("token")).toHaveTextContent("retried-token");
    expect(localStorage.getItem(TOKEN_STORAGE_KEY)).toBe("retried-token");
  });

  it("clears the current token when a later API request returns an auth 401", async () => {
    localStorage.setItem(TOKEN_STORAGE_KEY, "stored-token");
    localStorage.setItem(
      TOKEN_EXPIRES_AT_STORAGE_KEY,
      new Date(Date.now() + 60 * 60 * 1000).toISOString()
    );
    const setBusy = vi.fn();
    const setFlash = vi.fn();
    installAuthFetchMock([
      {
        match: "/auth/me",
        response: apiResponse(USER, 200, { auth_enabled: true }),
      },
      {
        match: "/protected",
        response: errorResponse("Token has expired.", 401),
      },
    ]);

    render(<AuthHarness setBusy={setBusy} setFlash={setFlash} withProbe />);

    await waitFor(() => expect(setBusy).toHaveBeenLastCalledWith(false));
    fireEvent.click(screen.getByRole("button", { name: "Probe API" }));

    await waitFor(() => expect(localStorage.getItem(TOKEN_STORAGE_KEY)).toBeNull());
    expect(localStorage.getItem(TOKEN_EXPIRES_AT_STORAGE_KEY)).toBeNull();
    expect(screen.getByTestId("token")).toBeEmptyDOMElement();
    expect(setFlash).toHaveBeenLastCalledWith("", "Your session expired. Please sign in again.");
  });

  it("clears a paired-device session when its revoked device token returns 401", async () => {
    localStorage.setItem(TOKEN_STORAGE_KEY, "ltd_revoked-device-secret");
    const setBusy = vi.fn();
    const setFlash = vi.fn();
    installAuthFetchMock([
      {
        match: "/auth/me",
        response: apiResponse(USER, 200, { auth_enabled: true }),
      },
      {
        match: "/protected",
        response: errorResponse("Invalid device token.", 401),
      },
    ]);

    render(<AuthHarness setBusy={setBusy} setFlash={setFlash} withProbe />);

    await waitFor(() => expect(setBusy).toHaveBeenLastCalledWith(false));
    fireEvent.click(screen.getByRole("button", { name: "Probe API" }));

    await waitFor(() => expect(localStorage.getItem(TOKEN_STORAGE_KEY)).toBeNull());
    expect(screen.getByTestId("token")).toBeEmptyDOMElement();
  });

  it("ignores an auth rejection that does not name the current token", async () => {
    localStorage.setItem(TOKEN_STORAGE_KEY, "stored-token");
    const setBusy = vi.fn();
    const setFlash = vi.fn();
    installAuthFetchMock([
      {
        match: "/auth/me",
        response: apiResponse(USER, 200, { auth_enabled: true }),
      },
    ]);

    render(<AuthHarness setBusy={setBusy} setFlash={setFlash} />);
    await waitFor(() => expect(setBusy).toHaveBeenLastCalledWith(false));

    act(() => {
      for (const token of ["", "some-other-token"]) {
        window.dispatchEvent(
          new CustomEvent(AUTH_REJECTED_EVENT, {
            detail: { message: "Enrollment offer has expired.", status: 401, token },
          })
        );
      }
    });

    expect(localStorage.getItem(TOKEN_STORAGE_KEY)).toBe("stored-token");
    expect(screen.getByTestId("token")).toHaveTextContent("stored-token");
    expect(setFlash).not.toHaveBeenCalledWith(
      "",
      "Your session expired. Please sign in again."
    );
  });

  it("keeps the token when a later API request returns a permission 403", async () => {
    localStorage.setItem(TOKEN_STORAGE_KEY, "stored-token");
    const setBusy = vi.fn();
    const setFlash = vi.fn();
    const fetchMock = installAuthFetchMock([
      {
        match: "/auth/me",
        response: apiResponse(USER, 200, { auth_enabled: true }),
      },
      {
        match: "/protected",
        response: errorResponse("Project contributor access required.", 403),
      },
    ]);

    render(<AuthHarness setBusy={setBusy} setFlash={setFlash} withProbe />);

    await waitFor(() => expect(setBusy).toHaveBeenLastCalledWith(false));
    fireEvent.click(screen.getByRole("button", { name: "Probe API" }));

    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        "/protected",
        expect.objectContaining({ method: "GET" })
      )
    );
    expect(localStorage.getItem(TOKEN_STORAGE_KEY)).toBe("stored-token");
    expect(screen.getByTestId("token")).toHaveTextContent("stored-token");
    expect(setFlash).not.toHaveBeenCalledWith(
      "",
      "Your session expired. Please sign in again."
    );
  });

  it("keeps the token and expiry when a protected read returns an opaque 404", async () => {
    const expiresAt = new Date(Date.now() + 60 * 60 * 1000).toISOString();
    localStorage.setItem(TOKEN_STORAGE_KEY, "stored-token");
    localStorage.setItem(TOKEN_EXPIRES_AT_STORAGE_KEY, expiresAt);
    const setBusy = vi.fn();
    const setFlash = vi.fn();
    const fetchMock = installAuthFetchMock([
      {
        match: "/auth/me",
        response: apiResponse(USER, 200, { auth_enabled: true }),
      },
      {
        match: "/protected",
        response: errorResponse("Project does not exist.", 404),
      },
    ]);

    render(<AuthHarness setBusy={setBusy} setFlash={setFlash} withProbe />);

    await waitFor(() => expect(setBusy).toHaveBeenLastCalledWith(false));
    fireEvent.click(screen.getByRole("button", { name: "Probe API" }));

    await waitFor(() =>
      expect(fetchMock).toHaveBeenCalledWith(
        "/protected",
        expect.objectContaining({ method: "GET" })
      )
    );
    expect(localStorage.getItem(TOKEN_STORAGE_KEY)).toBe("stored-token");
    expect(localStorage.getItem(TOKEN_EXPIRES_AT_STORAGE_KEY)).toBe(expiresAt);
    expect(screen.getByTestId("token")).toHaveTextContent("stored-token");
    expect(screen.getByTestId("expires-at")).toHaveTextContent(expiresAt);
    expect(setFlash).not.toHaveBeenCalledWith(
      "",
      "Your session expired. Please sign in again."
    );
  });

  it("keeps a valid session and reports degraded persistence when storage writes throw", async () => {
    // Backing store rejects every write/remove (quota/SecurityError), but the
    // live session must survive and the degradation must be surfaced, not crash.
    const throwingStorage = createAuthStorage({
      getItem: (key) => localStorage.getItem(key),
      setItem: () => {
        throw new Error("QuotaExceededError");
      },
      removeItem: () => {
        throw new Error("SecurityError");
      },
    });
    await openExpiringSession(
      apiResponse({ access_token: "refreshed-token", expires_at: expiresIn(60), user: USER }),
      throwingStorage
    );
    await advanceClock(minute);
    expect(screen.getByTestId("token")).toHaveTextContent("refreshed-token");
    expect(screen.getByTestId("degraded")).toHaveTextContent("true");
  });

  it("loads a surfaced first-admin token into setup mode", async () => {
    const setBusy = vi.fn();
    installAuthFetchMock([
      {
        match: "/auth/bootstrap-status",
        response: apiResponse({
          bootstrap_admin_configured: true,
          bootstrap_token: "bootstrap-secret",
          bootstrap_token_warning: null,
          first_admin_available: true,
          has_users: false,
        }),
      },
      {
        match: "/auth/me",
        response: errorResponse("Authentication required.", 401),
      },
    ]);

    render(<AuthHarness setBusy={setBusy} />);

    await waitFor(() =>
      expect(screen.getByTestId("bootstrap-token")).toHaveTextContent("bootstrap-secret")
    );
    await waitFor(() =>
      expect(screen.getByTestId("auth-mode")).toHaveTextContent("setup")
    );
  });
});

describe("useAuthSession local drafts across users", () => {
  const PREVIOUS_USER_ID = "00000000-0000-0000-0000-00000000000a";
  const DRAFT_KEY = "note:project-1";
  const NEXT_USER = {
    created_at: "2026-06-18T12:00:00Z",
    role: "editor",
    user_id: "00000000-0000-0000-0000-00000000000b",
    username: "next-person",
  };

  function DraftProbe() {
    const draft = useLocalDraft({ key: DRAFT_KEY, value: "" });
    return <span data-testid="recovered">{draft.recoveredValue ?? "(none)"}</span>;
  }

  function SignInHarness() {
    const session = useAuthSession({ replace: noop, setBusy: noop, setFlash: noop });
    return (
      <form onSubmit={session.handleAuthSubmit}>
        <input
          aria-label="Username"
          value={session.authUsername}
          onChange={(event) => session.setAuthUsername(event.target.value)}
        />
        <input
          aria-label="Password"
          value={session.authPassword}
          onChange={(event) => session.setAuthPassword(event.target.value)}
        />
        <button type="submit">Sign in</button>
        {session.user ? (
          <DraftOwner.Provider value={session.user.user_id}>
            <span>{session.user.username}</span>
            <DraftProbe />
          </DraftOwner.Provider>
        ) : null}
      </form>
    );
  }

  function leavePreviousUsersDraft() {
    // The previous person's session expired (no sign-out), leaving their text.
    localStorage.setItem("lab-tracker:draft-owner", PREVIOUS_USER_ID);
    localStorage.setItem(
      `${DRAFT_KEY_PREFIX}${DRAFT_KEY}`,
      JSON.stringify({ savedAt: 1, value: "Previous person's unsent notes" })
    );
  }

  function signIn(user) {
    installAuthFetchMock([
      {
        match: "/auth/me",
        response: [
          errorResponse("Authentication required.", 401),
          apiResponse(user, 200, { auth_enabled: true }),
        ],
      },
      {
        match: "/auth/login",
        method: "POST",
        response: apiResponse({
          access_token: "fresh-token",
          expires_at: new Date(Date.now() + 60 * 60 * 1000).toISOString(),
          token_type: "bearer",
          user,
        }),
      },
    ]);
    render(<SignInHarness />);
    fireEvent.change(screen.getByLabelText("Username"), { target: { value: user.username } });
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "secret-pass" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
  }

  it("an older tab's refresh cannot replace another person's saved session or draft", async () => {
    const oldTab = await openExpiringSession(
      apiResponse({ access_token: "renewed-owner", expires_at: expiresIn(60), user: USER })
    );

    // Another account has taken over this browser while the first tab is open.
    const contributor = { ...NEXT_USER, user_id: PREVIOUS_USER_ID };
    localStorage.setItem(TOKEN_STORAGE_KEY, "contributor-token");
    localStorage.setItem(TOKEN_EXPIRES_AT_STORAGE_KEY, expiresIn(45));
    leavePreviousUsersDraft();
    await advanceClock(minute);
    expect(screen.getByTestId("token")).toHaveTextContent("renewed-owner");
    oldTab.unmount();

    installAuthFetchMock([{
      match: "/auth/me",
      response: ({ init }) => apiResponse(
        init.headers.Authorization === "Bearer contributor-token" ? contributor : USER,
        200, { auth_enabled: true }
      ),
    }]);
    render(<SignInHarness />);
    await flushAuthEffects();
    expect(screen.getByText(contributor.username)).toBeVisible();
    expect(screen.getByTestId("recovered")).toHaveTextContent("Previous person's unsent notes");
  });

  it("does not offer a previous user's draft to the next person who signs in", async () => {
    leavePreviousUsersDraft();

    signIn(NEXT_USER);

    await screen.findByTestId("recovered");
    await flushAuthEffects();
    expect(screen.getByTestId("recovered")).toHaveTextContent("(none)");
    expect(localStorage.getItem(`${DRAFT_KEY_PREFIX}${DRAFT_KEY}`)).toBeNull();
    expect(localStorage.getItem("lab-tracker:draft-owner")).toBe(NEXT_USER.user_id);
  });

  it("still offers the same user's draft after their session expired", async () => {
    leavePreviousUsersDraft();

    signIn({ ...NEXT_USER, user_id: PREVIOUS_USER_ID, username: "previous-person" });

    await waitFor(() =>
      expect(screen.getByTestId("recovered")).toHaveTextContent(
        "Previous person's unsent notes"
      )
    );
  });

  it("drops a draft whose owner is unknown when a user resolves from a saved token", async () => {
    localStorage.setItem(TOKEN_STORAGE_KEY, "saved-token");
    localStorage.setItem(
      `${DRAFT_KEY_PREFIX}${DRAFT_KEY}`,
      JSON.stringify({ savedAt: 1, value: "Unattributed text" })
    );
    installAuthFetchMock([
      { match: "/auth/me", response: apiResponse(NEXT_USER, 200, { auth_enabled: true }) },
    ]);

    render(<SignInHarness />);

    await screen.findByTestId("recovered");
    await flushAuthEffects();
    expect(screen.getByTestId("recovered")).toHaveTextContent("(none)");
    expect(localStorage.getItem(`${DRAFT_KEY_PREFIX}${DRAFT_KEY}`)).toBeNull();
  });
});
