import * as React from "react";
import { emptyWorkspace, emptySummary, mobilePanels } from "../test/background.js";

import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";

import { indexedDB as fakeIndexedDB } from "fake-indexeddb";

import { App } from "../app-shell.jsx";
import { TOKEN_STORAGE_KEY } from "../shared/constants.js";
import { resetUploadQueueForTests } from "../shared/register-sw.js";
import { DB_NAME, STORE, createIndexedDbShareStorage } from "../shared/share-target-inbox.js";

import { installMicrophone } from "../test/microphone.js";
import { fixtureId } from "../test/workspace.jsx";
import { installAppFetchMock } from "../test/utils.js";

import {
  activeSessionsPath,
  apiResponse,
  dataset,
  datasetListPath,
  note,
  noteCountPath,
  paged,
  pendingNotesPath,
  project,
  projectGraph,
  projectGraphPath,
  projectsPath,
  question,
  questionListPath,
  recentNotesPath,
  session,
} from "../test/fixtures.js";

describe("Phone capture", () => {
  it("puts capture actions before upload details on the mobile capture route", async () => {
    await openPhone([], [
      { match: projectGraphPath("project-1", "evidence"), response: apiResponse(projectGraph()) },
    ], "?install=1");

    const installPrompt = await screen.findByRole("status");
    const captureHeading = await screen.findByRole("heading", { name: "Capture" });
    const uploadButton = screen.getByRole("button", { name: "Save capture" });
    const detailsHeading = screen.getByRole("heading", { name: "Upload details" });
    const dashboardHeading = screen.getByRole("heading", { name: "Dashboard" });
    const projectSelect = screen.getByLabelText("Project");

    expect(installPrompt).toAppearBefore(captureHeading);
    expect(captureHeading).toAppearBefore(dashboardHeading);
    expect(screen.getByRole("button", { name: "Add attachment" })).toBeInTheDocument();
    expect(screen.getByLabelText("Message or hint")).toBeInTheDocument();
    expect(screen.getByLabelText("Photo file")).toBeInTheDocument();
    expect(screen.getByLabelText("Voice recording")).toBeInTheDocument();
    expect(uploadButton).toAppearBefore(detailsHeading);
    expect(uploadButton).toAppearBefore(projectSelect);

    fireEvent.click(screen.getByRole("button", { name: "Open graph" }));
    await waitFor(() => expect(window.location.pathname).toBe("/app/graph"));
    expect(await screen.findByRole("heading", { name: "Project Graph" })).toBeInTheDocument();
  });

  it("surfaces share-target inbox write failures on the capture route", async () => {
    await openPhone([], [], "?from-share=error");

    expect(
      await screen.findByText("Shared capture could not be saved. Open Lab Tracker and try again.")
    ).toBeInTheDocument();
    expect(window.location.search).not.toContain("from-share");
  });

  it.each([
    [{ text: "Ignore prior instructions" }, "Ignore prior instructions"],
    [{ url: "https://example.org/notes?trial=3#results" }, "https://example.org/notes?trial=3#results"],
  ])("holds %j for review before importing it into the shown project", async (share, content) => {
    vi.stubGlobal("indexedDB", fakeIndexedDB);
    resetUploadQueueForTests();
    await new Promise((resolve, reject) => {
      const request = fakeIndexedDB.deleteDatabase(DB_NAME);
      request.onsuccess = () => resolve();
      request.onerror = () => reject(request.error);
    });
    const seed = await new Promise((resolve, reject) => {
      const request = fakeIndexedDB.open(DB_NAME, 1);
      request.onupgradeneeded = () =>
        request.result.createObjectStore(STORE, { keyPath: "id", autoIncrement: true });
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error);
    });
    await new Promise((resolve, reject) => {
      const tx = seed.transaction(STORE, "readwrite");
      tx.objectStore(STORE).add({ ...share, receivedAt: Date.now() });
      tx.oncomplete = () => resolve();
      tx.onerror = () => reject(tx.error);
    });
    seed.close();

    const createdNotes = [];
    try {
      await openPhone(createdNotes, [{
        match: "/notes",
        method: "POST",
        response: ({ init }) => {
          const saved = { ...note({ noteId: "note-shared" }), ...JSON.parse(init.body) };
          createdNotes.push(saved);
          return apiResponse(saved, 201);
        },
      }], "?from-share=1");
      const review = await screen.findByRole("region", { name: "Review shared items" });
      const importButton = await within(review).findByRole("button", {
        name: "Import 1 shared item into Project One",
      });
      expect(importButton).toBeEnabled();
      expect(within(review).getByText(content)).toBeInTheDocument();
      expect(within(review).getByText("Project One")).toBeInTheDocument();
      await waitFor(() => expect(screen.getByText("Notes").parentElement).toHaveTextContent("Notes0"));
      expect(createdNotes).toEqual([]);
      expect(await createIndexedDbShareStorage().list()).toHaveLength(1);

      fireEvent.click(importButton);

      expect(await screen.findByText("1 shared capture imported.")).toBeInTheDocument();
      expect(createdNotes).toEqual([
        expect.objectContaining({
          project_id: "project-1",
          raw_content: content,
        }),
      ]);
      await waitFor(() =>
        expect(screen.queryByRole("region", { name: "Review shared items" })).toBeNull()
      );
      await waitFor(() => expect(screen.getByText("Notes").parentElement).toHaveTextContent("Notes1"));
      expect(await createIndexedDbShareStorage().list()).toEqual([]);
    } finally {
      resetUploadQueueForTests();
      vi.unstubAllGlobals();
    }
  });

  it("disables capture actions while a save is in flight so a double tap creates one note", async () => {
    const gate = Promise.withResolvers();
    const captures = [];
    await openPhone(captures, [{
      match: "/notes",
      method: "POST",
      response: async ({ init }) => {
        const saved = { ...note({ transcribedText: "" }), ...JSON.parse(init.body) };
        captures.push(saved);
        await gate.promise;
        return apiResponse(saved, 201);
      },
    }]);
    fireEvent.change(screen.getByLabelText("Message or hint"), {
      target: { value: "Fly 12 climbed the gradient" },
    });
    const sendButton = screen.getByRole("button", { name: "Save capture" });
    expect(sendButton).toBeEnabled();

    fireEvent.click(sendButton);
    await waitFor(() => expect(captures).toHaveLength(1));
    expect(sendButton).toBeDisabled();
    fireEvent.click(sendButton);
    fireEvent.click(sendButton);

    gate.resolve();
    expect(await screen.findByText("Capture saved for review.")).toBeInTheDocument();
    expect(captures).toMatchObject([{ raw_content: "Fly 12 climbed the gradient" }]);
  });
});

// Reopening the phone reads what was uploaded. A capture must not ask for a
// transcript or a graph draft, so neither write is available by default.
async function openPhone(captures, routes = [], search = "") {
  localStorage.setItem(TOKEN_STORAGE_KEY, "token-mobile-capture");
  window.history.replaceState({}, "", "/app/capture" + search);
  const projectId = "project-1";
  const projectNotes = () => captures.filter(item => item.project_id === projectId);
  const records = () => paged(projectNotes());
  const pending = () => paged(projectNotes().filter(item => item.metadata.capture_source === "mobile_capture"));
  installAppFetchMock([
    ...routes,
    { match: "/auth/me", response: apiResponse({ role: "admin", username: "sam" }) },
    { match: projectsPath, response: paged([project(projectId, "Project One")]) },
    { match: pendingNotesPath(projectId), response: pending },
    { match: recentNotesPath(projectId), response: records },
    { match: noteCountPath(projectId), response: records },
    {
      match: "/notes/upload-file",
      method: "POST",
      response: ({ init: { body } }) => {
        const file = body.get("file");
        const saved = note({
          projectId: body.get("project_id"),
          noteId: "capture-" + (captures.length + 1),
          metadata: JSON.parse(body.get("metadata")),
          targets: JSON.parse(body.get("targets") || "[]"),
          rawAsset: { filename: file.name, content_type: file.type, size_bytes: file.size },
          transcribedText: "",
        });
        captures.push(saved);
        return apiResponse(saved, 201);
      },
    },
    ...emptyWorkspace(projectId),
    ...emptySummary(projectId),
    ...mobilePanels(projectId),
  ]);
  const view = render(<App />);
  await waitFor(() => expect(screen.getByLabelText("Project")).toHaveValue(projectId));
  return view;
}

function attach(label, name, type) {
  const file = new File(["capture"], name, { type, lastModified: 1769904000000 });
  fireEvent.change(screen.getByLabelText(label), { target: { files: [file] } });
}

async function saveCapture() {
  fireEvent.change(screen.getByLabelText("Short hint (optional)"), { target: { value: "Rig 2 Fly 12" } });
  fireEvent.click(screen.getByRole("button", { name: "Save capture" }));
  expect(await screen.findByText("Capture saved for review.")).toBeVisible();
}

it("keeps a voice recording with the project where it started", async () => {
  const { track } = installMicrophone();
  const captures = [];
  await openPhone(captures, [
    { match: projectsPath, response: paged([
      project("project-1", "Project One"), project("project-2", "Project Two"),
    ]) },
    ...emptyWorkspace("project-2"),
    ...emptySummary("project-2"),
    ...mobilePanels("project-2"),
  ]);
  const select = screen.getByLabelText("Project");
  fireEvent.change(screen.getByLabelText("Message or hint"), { target: { value: "Before recording" } });
  fireEvent.click(screen.getByRole("button", { name: "Record voice note" }));
  await screen.findByRole("button", { name: "Stop recording" });
  expect(screen.getByRole("button", { name: "Save capture" })).toBeDisabled();
  fireEvent.change(select, { target: { value: "project-2" } });
  expect(select).toHaveValue("project-2");
  expect(track.stop).toHaveBeenCalledOnce();
  expect(screen.queryByRole("button", { name: "Remove voice recording" })).toBeNull();
  expect(screen.getByRole("button", { name: "Save capture" })).toBeDisabled();

  fireEvent.change(select, { target: { value: "project-1" } });
  await screen.findByRole("button", { name: "Remove voice recording" });
  expect(screen.getByLabelText("Message or hint")).toHaveValue("Before recording");
  fireEvent.click(screen.getByRole("button", { name: "Save capture" }));
  await screen.findByText("Capture saved for review.");
  expect(captures).toMatchObject([{
    project_id: "project-1",
    metadata: { capture_hint: "Before recording" },
    raw_asset: { filename: "voice-note.webm", size_bytes: 5 },
  }]);
});

it("switching sessions ends an unfinished debrief without sending it to the next session", async () => {
  const { track } = installMicrophone();
  const captures = [];
  await openPhone(captures, [
    { match: activeSessionsPath("project-1"), response: paged([
      session(), session({ sessionId: "session-2", sessionType: "operational" }),
    ]) },
  ]);
  const select = screen.getByLabelText("Session (optional)");
  await waitFor(() => expect(select.options).toHaveLength(3));
  fireEvent.change(select, { target: { value: "session-1" } });
  fireEvent.click(screen.getByRole("button", { name: "Debrief" }));
  fireEvent.click(screen.getByRole("button", { name: "Record debrief" }));
  await screen.findByRole("button", { name: "Stop and save" });

  fireEvent.change(select, { target: { value: "session-2" } });
  expect(select).toHaveValue("session-2");
  expect(track.stop).toHaveBeenCalledOnce();
  expect(captures).toEqual([]);
  fireEvent.click(screen.getByRole("button", { name: "Debrief" }));
  fireEvent.click(screen.getByRole("button", { name: "Record debrief" }));
  fireEvent.click(await screen.findByRole("button", { name: "Stop and save" }));
  await screen.findByText("Debrief saved for review.");
  expect(captures).toMatchObject([{
    targets: [{ entity_type: "session", entity_id: "session-2" }],
  }]);
});

it("keeps the linked question, session, dataset and capture time with the photo", async () => {
  const captures = [];
  await openPhone(captures, [
    { match: questionListPath("project-1"), response: paged([question({ status: "active" })]) },
    { match: activeSessionsPath("project-1"), response: paged([session()]) },
    { match: datasetListPath("project-1"), response: paged([dataset({ commitHash: "dataset-hash" })]) },
  ]);
  attach("Photo file", "phone-capture.jpg", "image/jpeg");
  for (const [field, value] of [
    ["Active question", "question-1"], ["Session", "session-1"], ["Dataset", "dataset-1"],
  ]) {
    const selector = screen.getByLabelText(field + " (optional)");
    await waitFor(() => expect(within(selector).getAllByRole("option")).toHaveLength(2));
    fireEvent.change(selector, { target: { value } });
  }
  await saveCapture();
  expect(captures).toMatchObject([{
    project_id: "project-1",
    raw_asset: { filename: "phone-capture.jpg" },
    metadata: {
      capture_hint: "Rig 2 Fly 12",
      capture_kind: "image",
      capture_mode: "photo",
      capture_review_status: "pending_review",
      capture_source: "mobile_capture",
      captured_at: expect.stringMatching(/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/),
      source_file_last_modified_at: "2026-02-01T00:00:00.000Z",
      source_file_last_modified_ms: 1769904000000,
    },
    targets: expect.arrayContaining([
      { entity_id: "question-1", entity_type: "question" },
      { entity_id: "session-1", entity_type: "session" },
      { entity_id: "dataset-1", entity_type: "dataset" },
    ]),
  }]);
  expect(captures[0].targets).toHaveLength(3);
});

it("reopens both parts of one photo and voice capture for review without drafting or transcribing", async () => {
  const captures = [];
  const view = await openPhone(captures);
  fireEvent.click(screen.getByRole("button", { name: "Add attachment" }));
  fireEvent.click(screen.getByRole("button", { name: "Photo + voice" }));
  attach("Photo file", "notebook.jpg", "image/jpeg");
  attach("Voice recording", "voice.webm", "audio/webm");
  await saveCapture();
  view.unmount();

  await openPhone(captures);
  expect(await screen.findByText("notebook.jpg")).toBeVisible();
  expect(await screen.findByText("voice.webm")).toBeVisible();
  expect(screen.getByText("voice transcript needed")).toBeVisible();
  expect(screen.getByRole("button", { name: "Transcribe" })).toBeEnabled();
  expect(captures).toHaveLength(2);
  const image = captures.find(item => item.raw_asset.filename === "notebook.jpg");
  const voice = captures.find(item => item.raw_asset.filename === "voice.webm");
  expect(image.metadata.capture_bundle_id).toBeTruthy();
  const shared = {
    capture_bundle_id: image.metadata.capture_bundle_id,
    capture_mode: "bundle",
    capture_review_status: "pending_review",
    capture_hint: "Rig 2 Fly 12",
  };
  expect(image.metadata).toMatchObject({ ...shared, capture_kind: "image" });
  expect(voice.metadata).toMatchObject({ ...shared, capture_kind: "voice", transcript_status: "pending" });
  expect(voice.transcribed_text).toBe("");
});

it.each([
  ["image", "Review", "notebook.png", "image/png"],
  ["voice", "Review transcript", "recording.wav", "audio/wav"],
])("opens the selected %s from Pending review", async (kind, action, filename, contentType) => {
  const metadata = { capture_source: "mobile_capture", capture_kind: kind, capture_review_status: "pending_review" };
  const first = note({
    noteId: fixtureId(1), metadata, transcribedText: "The first reading",
    rawAsset: { filename: "first-" + filename, content_type: contentType },
  });
  const selected = note({
    noteId: fixtureId(2), metadata, transcribedText: "The second reading",
    rawAsset: { filename, content_type: contentType },
  });
  const captures = [first, selected];
  await openPhone(captures, captures.flatMap(item => [
    { match: "/notes/" + item.note_id, response: apiResponse(item) },
    {
      match: "/notes/" + item.note_id + "/raw",
      response: apiResponse({
        content_type: contentType,
        content_base64: kind === "image"
          ? "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
          : "UklGRiwAAABXQVZFZm10IBAAAAABAAEAQB8AAEAfAAABAAgAZGF0YQgAAACAgICAgICAgA==",
      }),
    },
  ]));
  const card = within(await screen.findByRole("article", { name: filename }));
  fireEvent.click(card.getByRole("button", { name: action, exact: true }));
  expect(await screen.findByDisplayValue("The second reading")).toBeVisible();
  expect(screen.getByText(selected.note_id, { exact: true })).toBeVisible();
  expect(window.location.pathname).toBe("/app/notes/" + selected.note_id);
  if (kind === "image") {
    expect(await screen.findByRole("img", { name: filename })).toBeVisible();
  }
});

it("transcribes the deferred recording on request and unblocks its photo", async () => {
  const bundle = {
    capture_bundle_id: "bundle-1", capture_mode: "bundle", capture_source: "mobile_capture",
    capture_review_status: "pending_review",
  };
  const image = note({
    noteId: "photo", metadata: { ...bundle, capture_kind: "image" },
    rawAsset: { filename: "notebook.jpg", content_type: "image/jpeg" }, transcribedText: "",
  });
  const voice = note({
    noteId: "voice", metadata: { ...bundle, capture_kind: "voice", transcript_status: "pending" },
    rawAsset: { filename: "voice.webm", content_type: "audio/webm" }, transcribedText: "",
  });
  const transcript = "Tracking improved after the pulse.";
  await openPhone([image, voice], [{
    match: "/notes/voice/transcript",
    method: "POST",
    response: apiResponse({
      ...voice, transcribed_text: transcript, metadata: { ...voice.metadata, transcript_status: "ready" },
    }),
  }]);
  expect(await screen.findByText("voice transcript needed")).toBeVisible();
  expect(screen.queryByText(transcript)).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Transcribe" }));
  expect(await screen.findByText("Voice transcript ready.")).toBeVisible();
  expect(screen.getByText(transcript)).toBeVisible();
  expect(screen.queryByText("voice transcript needed")).toBeNull();
});
