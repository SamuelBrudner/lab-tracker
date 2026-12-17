import * as React from "react";

import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { indexedDB as fakeIndexedDB } from "fake-indexeddb";

import { App } from "../app-shell.jsx";
import { buildApiPath } from "../shared/api.js";
import { TOKEN_STORAGE_KEY } from "../shared/constants.js";
import { resetUploadQueueForTests } from "../shared/register-sw.js";
import { DB_NAME, STORE } from "../shared/share-target-inbox.js";
import { installAppFetchMock } from "../test/utils.js";
import {
  activeSessionsPath,
  apiResponse,
  captureAnalysesPath,
  captureClaimsPath,
  datasetCountPath,
  datasetListPath,
  note,
  noteCountPath,
  paged,
  pendingNotesPath,
  project,
  projectGraph,
  projectGraphPath,
  projectsPath,
  questionCountPath,
  questionListPath,
  recentNotesPath,
  session,
} from "../test/fixtures.js";

const PROJECT_ID = "project-1";
const SESSION = session({ primaryQuestionId: null, sessionType: "operational" });

function captureRoutes(createdNotes) {
  return [
    { match: "/auth/me", response: apiResponse({ role: "admin", username: "sam" }) },
    { match: projectsPath, response: apiResponse([project(PROJECT_ID, "Project One")]) },
    { match: questionListPath(PROJECT_ID), response: paged([]) },
    { match: datasetListPath(PROJECT_ID), response: paged([]) },
    { match: noteCountPath(PROJECT_ID), response: paged([], { limit: 1, offset: 0, total: 0 }) },
    { match: questionCountPath(PROJECT_ID), response: paged([], { limit: 1, offset: 0, total: 0 }) },
    { match: datasetCountPath(PROJECT_ID), response: paged([], { limit: 1, offset: 0, total: 0 }) },
    { match: recentNotesPath(PROJECT_ID), response: paged([], { limit: 5, offset: 0, total: 0 }) },
    { match: activeSessionsPath(PROJECT_ID), response: paged([SESSION]) },
    {
      match: buildApiPath("/graph-drafts", { project_id: PROJECT_ID, limit: 10 }),
      response: paged([]),
    },
    { match: pendingNotesPath(PROJECT_ID), response: paged([]) },
    { match: captureAnalysesPath(PROJECT_ID), response: paged([]) },
    { match: captureClaimsPath(PROJECT_ID), response: paged([]) },
    { match: projectGraphPath(PROJECT_ID, "evidence"), response: apiResponse(projectGraph()) },
    {
      match: "/projects/project-1/access",
      response: apiResponse({ role: "owner", project_id: PROJECT_ID }),
    },
    {
      match: /^\/projects\/project-1\/members/,
      response: paged([]),
    },
    {
      method: "POST",
      match: "/notes",
      response: (request) => {
        createdNotes.push(JSON.parse(request.init.body));
        return apiResponse(
          note({ noteId: `note-${createdNotes.length}`, projectId: PROJECT_ID }),
          201
        );
      },
    },
  ];
}

async function parkShare(share) {
  await new Promise((resolve, reject) => {
    const request = fakeIndexedDB.deleteDatabase(DB_NAME);
    request.onsuccess = () => resolve();
    request.onerror = () => reject(request.error);
  });
  const db = await new Promise((resolve, reject) => {
    const request = fakeIndexedDB.open(DB_NAME, 1);
    request.onupgradeneeded = () =>
      request.result.createObjectStore(STORE, { keyPath: "id", autoIncrement: true });
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
  await new Promise((resolve, reject) => {
    const tx = db.transaction(STORE, "readwrite");
    tx.objectStore(STORE).add(share);
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error);
  });
  db.close();
}

describe("bench capture in the app", () => {
  it.each(["kiosk=1", "capture_channel=nfc"])(
    "keeps the session link when input arrives before the session list (%s)",
    async (channel) => {
      localStorage.setItem(TOKEN_STORAGE_KEY, "token-linked");
      window.history.replaceState({}, "",
        `/app/capture?project_id=${PROJECT_ID}&session_id=session-1&${channel}`
      );
      const created = [];
      let release;
      const delayed = new Promise((resolve) => { release = resolve; });
      installAppFetchMock([
        { match: activeSessionsPath(PROJECT_ID), response: () => delayed },
        ...captureRoutes(created),
      ]);
      render(<App />);
      await screen.findByText("Checking the linked session…");
      const kiosk = channel === "kiosk=1";
      const input = screen.getByLabelText(kiosk ? /scan a barcode/i : "Message or hint");
      fireEvent.change(input, { target: { value: "EARLY" } });
      if (kiosk) {
        fireEvent.submit(input.closest("form"));
        expect(screen.getByText("Waiting for session")).toBeVisible();
      } else {
        expect(screen.getByRole("button", { name: "Save capture" })).toBeDisabled();
      }
      expect(created).toEqual([]);
      await act(async () => release(paged([SESSION])));
      if (!kiosk) {
        const save = screen.getByRole("button", { name: "Save capture" });
        await waitFor(() => expect(save).toBeEnabled());
        fireEvent.click(save);
      }
      await waitFor(() => expect(created).toHaveLength(1));
      expect(created[0].targets).toEqual([{ entity_type: "session", entity_id: "session-1" }]);
      expect(created[0].raw_content).toContain("EARLY");
    }
  );

  it("holds scans for an unavailable link until the person chooses how to proceed", async () => {
    localStorage.setItem(TOKEN_STORAGE_KEY, "token-linked");
    window.history.replaceState({}, "",
      `/app/capture?project_id=${PROJECT_ID}&session_id=closed-session&kiosk=1`
    );
    const created = [];
    installAppFetchMock(captureRoutes(created));
    render(<App />);
    const proceed = await screen.findByRole("button", { name: "Continue without a session" });
    const input = screen.getByLabelText(/scan a barcode/i);
    fireEvent.change(input, { target: { value: "NO-SESSION" } });
    fireEvent.submit(input.closest("form"));
    expect(screen.getByText("Waiting for session")).toBeVisible();
    expect(created).toEqual([]);
    fireEvent.click(proceed);
    await waitFor(() => expect(created).toHaveLength(1));
    expect(created[0].targets).toEqual([]);
    expect(input).toHaveFocus();
  });

  it("keeps the typed note while the person replaces an unavailable session link", async () => {
    localStorage.setItem(TOKEN_STORAGE_KEY, "token-linked");
    window.history.replaceState({}, "",
      `/app/capture?project_id=${PROJECT_ID}&session_id=closed-session&capture_channel=nfc`
    );
    const created = [];
    installAppFetchMock(captureRoutes(created));
    render(<App />);
    await screen.findByText(/linked session is unavailable/i);
    fireEvent.change(screen.getByLabelText("Message or hint"), { target: { value: "Keep me" } });
    const save = screen.getByRole("button", { name: "Save capture" });
    expect(save).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Session (optional)"), { target: { value: "session-1" } });
    expect(save).toBeEnabled();
    fireEvent.click(save);
    expect(await screen.findByText("Capture saved for review.")).toBeVisible();
    expect(created).toMatchObject([{
      raw_content: "Keep me",
      targets: [{ entity_type: "session", entity_id: "session-1" }],
    }]);
  });

  it("runs a chrome-free kiosk that stages each scan into the chosen session", async () => {
    localStorage.setItem(TOKEN_STORAGE_KEY, "token-kiosk");
    window.history.replaceState(
      {},
      "",
      `/app/capture?kiosk=1&project_id=${PROJECT_ID}&session_id=session-1`
    );
    const createdNotes = [];
    installAppFetchMock(captureRoutes(createdNotes));

    const { container } = render(<App />);

    const input = await screen.findByLabelText(/scan a barcode/i);
    await waitFor(() => expect(input).toBeEnabled());
    await waitFor(() => expect(screen.getByLabelText("Session")).toHaveValue("session-1"));
    expect(container.querySelector(".app-shell")).toHaveClass("kiosk-app-shell");
    expect(screen.queryByRole("navigation", { name: "Primary" })).not.toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Dashboard" })).not.toBeInTheDocument();

    fireEvent.change(input, { target: { value: "LOT-77" } });
    fireEvent.submit(input.closest("form"));

    await waitFor(() => expect(createdNotes).toHaveLength(1));
    expect(createdNotes[0]).toMatchObject({
      metadata: { bench_scan_value: "LOT-77", capture_channel: "kiosk" },
      targets: [{ entity_id: "session-1", entity_type: "session" }],
    });

    fireEvent.click(screen.getByRole("button", { name: "Exit kiosk" }));

    expect(await screen.findByRole("navigation", { name: "Primary" })).toBeInTheDocument();
    expect(window.location.search).toBe(`?project_id=${PROJECT_ID}`);
    expect(await screen.findByRole("heading", { name: "Capture" })).toBeInTheDocument();
  });

  it("keeps a non-admin's kiosk listening while project access loads", async () => {
    localStorage.setItem(TOKEN_STORAGE_KEY, "token-kiosk-editor");
    window.history.replaceState({}, "", `/app/capture?kiosk=1&project_id=${PROJECT_ID}`);
    const createdNotes = [];
    let releaseAccess;
    const accessResponse = new Promise((resolve) => {
      releaseAccess = () =>
        resolve(apiResponse({ role: "contributor", project_id: PROJECT_ID }));
    });
    const routes = captureRoutes(createdNotes).map((route) => {
      if (route.match === "/auth/me") {
        return { ...route, response: apiResponse({ role: "editor", username: "tech" }) };
      }
      if (route.match === "/projects/project-1/access") {
        return { ...route, response: () => accessResponse };
      }
      return route;
    });
    installAppFetchMock(routes);

    render(<App />);

    const input = await screen.findByLabelText(/scan a barcode/i);
    await waitFor(() => expect(input).toHaveFocus());
    expect(input).toBeEnabled();
    fireEvent.change(input, { target: { value: "EARLY-1" } });
    fireEvent.submit(input.closest("form"));
    expect(await screen.findByText("Waiting for access")).toBeInTheDocument();
    expect(createdNotes).toEqual([]);

    releaseAccess();

    await waitFor(() => expect(createdNotes).toHaveLength(1));
    expect(createdNotes[0].metadata).toMatchObject({
      bench_scan_value: "EARLY-1",
      capture_channel: "kiosk",
    });
    expect(input).toHaveFocus();
  });

  it("stamps captures from a page an NFC tag opened", async () => {
    localStorage.setItem(TOKEN_STORAGE_KEY, "token-nfc");
    window.history.replaceState(
      {},
      "",
      `/app/capture?project_id=${PROJECT_ID}&session_id=session-1&capture_channel=nfc`
    );
    const createdNotes = [];
    installAppFetchMock(captureRoutes(createdNotes));

    render(<App />);

    await waitFor(() =>
      expect(screen.getByLabelText("Session (optional)")).toHaveValue("session-1")
    );
    fireEvent.change(screen.getByLabelText("Message or hint"), {
      target: { value: "Rig 2 back online" },
    });
    const save = screen.getByRole("button", { name: "Save capture" });
    await waitFor(() => expect(save).toBeEnabled());
    fireEvent.click(save);

    await waitFor(() => expect(createdNotes).toHaveLength(1));
    expect(createdNotes[0]).toMatchObject({
      metadata: { capture_channel: "nfc" },
      targets: [{ entity_id: "session-1", entity_type: "session" }],
    });
  });

  it("trusts shares into the selected session for a while, then stops on request", async () => {
    vi.stubGlobal("indexedDB", fakeIndexedDB);
    resetUploadQueueForTests();
    await parkShare({ text: "Western blot notes", receivedAt: Date.now() });
    localStorage.setItem(TOKEN_STORAGE_KEY, "token-trust");
    window.history.replaceState({}, "", `/app/capture?project_id=${PROJECT_ID}&session_id=session-1`);
    const createdNotes = [];
    try {
      installAppFetchMock(captureRoutes(createdNotes));

      render(<App />);

      const review = await screen.findByRole("region", { name: "Review shared items" });
      const trust = await within(review).findByRole("button", {
        name: /Trust shares into Operational session .* for 2 hours/,
      });
      expect(createdNotes).toEqual([]);

      fireEvent.click(trust);

      await waitFor(() => expect(createdNotes).toHaveLength(1));
      expect(createdNotes[0]).toMatchObject({
        metadata: { capture_channel: "share", capture_source: "share_target" },
        raw_content: "Western blot notes",
        targets: [{ entity_id: "session-1", entity_type: "session" }],
      });
      const banner = await screen.findByText(/go straight into/);
      expect(banner).toHaveTextContent(/without review for (1 h 59 min|2 h) more/);
      await waitFor(() =>
        expect(screen.queryByRole("region", { name: "Review shared items" })).toBeNull()
      );

      fireEvent.click(screen.getByRole("button", { name: "Stop" }));

      await waitFor(() => expect(screen.queryByText(/go straight into/)).toBeNull());
      expect(await screen.findByText(/Trusted shares stopped/)).toBeInTheDocument();
    } finally {
      resetUploadQueueForTests();
      vi.unstubAllGlobals();
    }
  });

  it("offers photo import and a debrief once a session is selected on the capture page", async () => {
    localStorage.setItem(TOKEN_STORAGE_KEY, "token-tools");
    window.history.replaceState({}, "", `/app/capture?project_id=${PROJECT_ID}`);
    installAppFetchMock(captureRoutes([]));

    render(<App />);

    const sessionSelect = await screen.findByLabelText("Session (optional)");
    await waitFor(() =>
      expect(sessionSelect.querySelector('option[value="session-1"]')).not.toBeNull()
    );
    expect(screen.queryByRole("button", { name: "Import photos" })).toBeNull();

    fireEvent.change(sessionSelect, { target: { value: "session-1" } });

    const tools = await screen.findByRole("region", { name: "Session tools" });
    expect(within(tools).getByRole("button", { name: "Import photos" })).toBeInTheDocument();
    fireEvent.click(within(tools).getByRole("button", { name: "Debrief" }));
    expect(await within(tools).findByText("What would you change next time?")).toBeInTheDocument();
  });
});
