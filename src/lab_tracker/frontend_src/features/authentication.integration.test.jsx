import * as React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { App } from "../app-shell.jsx";
import { TOKEN_STORAGE_KEY } from "../shared/constants.js";
import { indexedDB as fakeIndexedDB } from "fake-indexeddb";
import { getUploadQueue, resetUploadQueueForTests } from "../shared/register-sw.js";
import { UPLOAD_FILE_PATH, createMemoryStorage, createUploadQueue } from "../shared/upload-queue.js";
import { errorResponse, installAppFetchMock } from "../test/utils.js";
import { apiResponse, projectsPath, requestedUrls } from "../test/fixtures.js";

describe("Invitation links", () => {
  it("accepts an emailed invitation link", async () => {
    window.history.replaceState(
      {},
      "",
      "/app/#invite=signed-token&email=member%40example.org"
    );
    installAppFetchMock([
      {
        match: "/auth/me",
        response: [
          errorResponse("Authentication required.", 401),
          apiResponse({
            role: "editor",
            username: "member@example.org",
            user_id: "user-1",
          }),
        ],
      },
      {
        match: "/auth/register",
        method: "POST",
        response: (request) => {
          expect(JSON.parse(request.init.body)).toEqual({
            invite_token: "signed-token",
            password: "long-invite-secret",
            password_confirmation: "long-invite-secret",
            username: "member@example.org",
          });
          return apiResponse({
            access_token: "invite-access-token",
            expires_at: "2026-06-16T12:00:00Z",
            token_type: "bearer",
            user: {
              role: "editor",
              username: "member@example.org",
              user_id: "user-1",
            },
          });
        },
      },
      {
        match: projectsPath,
        response: apiResponse([]),
      },
      {
        match: "/auth/setup-readiness",
        response: apiResponse({
          background_worker_enabled: true,
          provider: "openai",
          provider_credential_configured: false,
          scheduler_enabled: true,
          source_revision: "0123456789abcdef0123456789abcdef01234567",
        }),
      },
    ]);

    render(<App />);

    expect(await screen.findByRole("heading", { name: "Accept Invitation" })).toBeInTheDocument();
    expect(screen.getByLabelText("Username")).toHaveValue("member@example.org");
    expect(window.location.hash).toBe("");
    expect(window.location.search).toBe("");
    expect(window.location.pathname).toBe("/app/");

    fireEvent.change(screen.getByLabelText("Password"), {
      target: { value: "long-invite-secret" },
    });
    fireEvent.change(screen.getByLabelText("Confirm password"), {
      target: { value: "long-invite-secret" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Create account" }));

    expect(
      await screen.findByRole("heading", { name: "Set up your Lab Tracker" })
    ).toBeVisible();
    expect(await screen.findByText(/automatic drafting is not ready/i)).toBeVisible();
    expect(window.location.pathname).toBe("/app/setup");
    expect(localStorage.getItem(TOKEN_STORAGE_KEY)).toBe("invite-access-token");
  });

  it("accepts and scrubs invitation links issued in the legacy query format", async () => {
    window.history.replaceState(
      {},
      "",
      "/app?invite=legacy-signed-token&email=member%40example.org&source=email"
    );
    installAppFetchMock([
      {
        match: "/auth/me",
        response: errorResponse("Authentication required.", 401),
      },
    ]);

    render(<App />);

    expect(await screen.findByRole("heading", { name: "Accept Invitation" })).toBeInTheDocument();
    expect(screen.getByLabelText("Username")).toHaveValue("member@example.org");
    expect(window.location.search).toBe("?source=email");
    expect(window.location.href).not.toContain("legacy-signed-token");
  });

  it("does not submit an invited account when password confirmation differs", async () => {
    window.history.replaceState(
      {},
      "",
      "/app/#invite=signed-token&email=member%40example.org"
    );
    const fetchMock = installAppFetchMock([
      {
        match: "/auth/me",
        response: errorResponse("Authentication required.", 401),
      },
    ]);

    render(<App />);

    expect(await screen.findByRole("heading", { name: "Accept Invitation" })).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("Password"), {
      target: { value: "long-invite-secret" },
    });
    fireEvent.change(screen.getByLabelText("Confirm password"), {
      target: { value: "different-secret" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Create account" }));

    expect(await screen.findByText("Password confirmation does not match.")).toBeInTheDocument();
    expect(requestedUrls(fetchMock)).not.toContain("/auth/register");
  });
});

describe("Signed-in and local sessions", () => {
  it("restores a stored session and signs out", async () => {
    localStorage.setItem(TOKEN_STORAGE_KEY, "token-1");
    installAppFetchMock([
      {
        match: "/auth/me",
        response: apiResponse({ role: "admin", username: "sam" }),
      },
      {
        match: projectsPath,
        response: apiResponse([]),
      },
    ]);

    render(<App />);

    expect(await screen.findByText("sam")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Sign out" }));

    expect(await screen.findByRole("heading", { name: "Sign In" })).toBeInTheDocument();
    expect(localStorage.getItem(TOKEN_STORAGE_KEY)).toBeNull();
  });

  it("shows a visible restore error when session bootstrap fails", async () => {
    localStorage.setItem(TOKEN_STORAGE_KEY, "token-3");
    installAppFetchMock([
      {
        match: "/auth/me",
        response: errorResponse("Session expired.", 401),
      },
      {
        match: projectsPath,
        response: apiResponse([]),
      },
    ]);

    render(<App />);

    expect(
      await screen.findByText("Your session expired. Please sign in again.")
    ).toBeInTheDocument();
    expect(await screen.findByRole("heading", { name: "Sign In" })).toBeInTheDocument();
  });

  it("drains offline captures under the local owner when auth is disabled", async () => {
    vi.stubGlobal("indexedDB", fakeIndexedDB);
    resetUploadQueueForTests();
    const uploads = [];
    try {
      installAppFetchMock([
        {
          match: "/auth/me",
          response: apiResponse(
            { role: "admin", username: "local-tester", user_id: "local-user" },
            200,
            { auth_enabled: false }
          ),
        },
        {
          match: UPLOAD_FILE_PATH,
          method: "POST",
          response: (request) => {
            uploads.push(request);
            return apiResponse({
              note_id: "note-drained",
              project_id: "project-1",
              client_capture_id: "capture-offline",
            }, 201);
          },
        },
        { match: projectsPath, response: apiResponse([]) },
      ]);
      // fake-indexeddb cannot structured-clone a jsdom File, so the app's cached
      // queue delegates its drain to a memory-backed queue with the real logic.
      const memoryQueue = createUploadQueue({ storage: createMemoryStorage() });
      await memoryQueue.enqueue({
        endpoint: UPLOAD_FILE_PATH,
        file: new File(["voice"], "voice.webm", { type: "audio/webm" }),
        fields: { project_id: "project-1", client_capture_id: "capture-offline" },
        ownerId: "local-user",
      });
      await memoryQueue.enqueue({
        endpoint: UPLOAD_FILE_PATH,
        file: new File(["other"], "other.webm", { type: "audio/webm" }),
        fields: { project_id: "project-1", client_capture_id: "other-capture" },
        ownerId: "other-user",
      });
      vi.spyOn(getUploadQueue(), "drain").mockImplementation(session => memoryQueue.drain(session));

      render(<App />);

      await waitFor(async () => {
        expect(await memoryQueue.listPending()).toMatchObject([{ ownerId: "other-user" }]);
      });
      expect(uploads).toHaveLength(1);
      const { headers, body } = uploads[0].init;
      expect(new Headers(headers).has("Authorization")).toBe(false);
      expect(body.get("client_capture_id")).toBe("capture-offline");
    } finally {
      resetUploadQueueForTests();
      vi.unstubAllGlobals();
    }
  });
});
