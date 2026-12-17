import * as React from "react";

import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { createMemoryStorage, createUploadQueue } from "../../shared/upload-queue.js";
import { apiResponse, errorResponse, installFetchMock, readFileBytes } from "../../test/utils.js";
import { PhotoImportPanel } from "./PhotoImportPanel.jsx";

const SESSION = {
  project_id: "project-1",
  session_id: "session-1",
  session_type: "operational",
  started_at: "2026-09-28T08:00:00Z",
  status: "closed",
};
const TAKEN_AT = Date.parse("2026-09-28T09:30:00Z");

function photo(name, minute = 0) {
  return new File([new Uint8Array([255, 216, 0]), name, new Uint8Array([255, 217])], name, {
    type: "image/jpeg",
    lastModified: TAKEN_AT + minute * 60_000,
  });
}

async function expectOriginal(upload, original) {
  expect(upload.name).toBe(original.name);
  expect(upload.file.type).toBe(original.type);
  expect(await readFileBytes(upload.file)).toEqual(await readFileBytes(original));
  expect(upload.metadata.captured_at).toBe(new Date(original.lastModified).toISOString());
}

function memoryQueue() {
  return createUploadQueue({
    storage: createMemoryStorage(),
    fetch: (...args) => globalThis.fetch(...args),
  });
}

function installRoutes({ uploads, texts, attempts = [], failing = new Set(), offline = { value: false }, rejectFirstSummary = false }) {
  return installFetchMock([
    {
      method: "POST",
      match: "/notes/upload-file",
      response: (request) => {
        if (offline.value) {
          throw new TypeError("Failed to fetch");
        }
        const body = request.init.body;
        const file = body.get("file");
        const upload = {
          clientCaptureId: body.get("client_capture_id"),
          file,
          metadata: JSON.parse(body.get("metadata")),
          name: file.name,
          targets: JSON.parse(body.get("targets")),
        };
        attempts.push(upload);
        if (failing.has(file.name)) {
          return errorResponse("Storage is full.", 507);
        }
        uploads.push(upload);
        return apiResponse({ note_id: `photo-note-${uploads.length}` }, 201);
      },
    },
    {
      method: "POST",
      match: "/notes",
      response: (request) => {
        if (offline.value) {
          throw new TypeError("Failed to fetch");
        }
        texts.push(JSON.parse(request.init.body));
        if (rejectFirstSummary && texts.length === 1) {
          return errorResponse("Summary unavailable.", 503);
        }
        return apiResponse({ note_id: `summary-${texts.length}` }, 201);
      },
    },
  ]);
}

function renderPanel(overrides = {}) {
  const props = {
    token: "token-1",
    ownerId: "owner-1",
    projectId: "project-1",
    session: SESSION,
    canWrite: true,
    queue: memoryQueue(),
    now: () => Date.parse("2026-09-28T18:00:00Z"),
    ...overrides,
  };
  return { props, ...render(<PhotoImportPanel {...props} />) };
}

function pickPhotos(files) {
  fireEvent.change(screen.getByLabelText("Photos to import"), { target: { files } });
}

function photoRow(name) {
  return within(screen.getByRole("list", { name: "Imported photos" }))
    .getByText(name)
    .closest("li");
}

describe("PhotoImportPanel", () => {
  it("offers a multi-select image picker", () => {
    installRoutes({ uploads: [], texts: [] });
    renderPanel();

    const input = screen.getByLabelText("Photos to import");
    expect(input).toHaveAttribute("multiple");
    expect(input).toHaveAttribute("accept", "image/*");
    expect(screen.getByRole("button", { name: "Import photos" })).toBeEnabled();
  });

  it("uploads every photo as one grouped, session-linked import plus a summary note", async () => {
    const uploads = [];
    const texts = [];
    installRoutes({ uploads, texts });
    renderPanel();

    // A non-image that slipped past the picker's filter is left out.
    const images = [photo("gel-1.jpg"), photo("gel-2.jpg", 1)];
    pickPhotos([images[0], new File(["plain"], "notes.txt", { type: "text/plain" }), images[1]]);

    await waitFor(() => expect(texts).toHaveLength(1));
    expect(uploads.map((upload) => upload.name)).toEqual(["gel-1.jpg", "gel-2.jpg"]);
    const bundleIds = new Set(uploads.map((upload) => upload.metadata.capture_bundle_id));
    expect(bundleIds.size).toBe(1);
    const [bundleId] = bundleIds;
    for (const [index, upload] of uploads.entries()) {
      await expectOriginal(upload, images[index]);
      expect(upload.targets).toEqual([{ entity_id: "session-1", entity_type: "session" }]);
      expect(upload.metadata).toMatchObject({
        capture_channel: "import",
        capture_import_index: index + 1,
        capture_import_total: 2,
        capture_kind: "image",
        capture_source: "mobile_capture",
      });
    }
    expect(new Set(uploads.map((upload) => upload.clientCaptureId)).size).toBe(2);
    expect(texts[0]).toMatchObject({
      project_id: "project-1",
      targets: [{ entity_id: "session-1", entity_type: "session" }],
      metadata: {
        capture_bundle_id: bundleId,
        capture_channel: "import",
        capture_import_summary: true,
        capture_import_total: 2,
      },
    });
    expect(texts[0].raw_content).toMatch(/^Imported 2 photos from Operational session .*: gel-1\.jpg, gel-2\.jpg\.$/);
    expect(await screen.findByText(/2 of 2 done · 2 uploaded · summary note saved/)).toBeInTheDocument();
    expect(screen.getByLabelText("Photo import progress")).toHaveAttribute("value", "2");
  });

  it("marks a failed photo and retries just that one under the same capture id", async () => {
    const uploads = [];
    const texts = [];
    const failing = new Set(["gel-2.jpg"]);
    const attempts = [];
    installRoutes({ uploads, texts, failing, attempts });
    renderPanel();

    const retried = photo("gel-2.jpg", 1);
    pickPhotos([photo("gel-1.jpg"), retried, photo("gel-3.jpg", 2)]);

    await waitFor(() => expect(texts).toHaveLength(1));
    expect(within(photoRow("gel-2.jpg")).getByText("Failed")).toBeInTheDocument();
    expect(within(photoRow("gel-2.jpg")).getByText(/Storage is full/)).toBeInTheDocument();
    expect(screen.getByText(/3 of 3 done · 2 uploaded · 1 failed/)).toBeInTheDocument();
    expect(texts[0].raw_content).toContain("2 uploaded, 0 queued offline and 1 failed");
    expect(texts[0].raw_content).toContain("gel-2.jpg (Failed)");

    failing.clear();
    fireEvent.click(screen.getByRole("button", { name: "Retry gel-2.jpg" }));

    await waitFor(() =>
      expect(within(photoRow("gel-2.jpg")).getByText("Uploaded")).toBeInTheDocument()
    );
    expect(uploads.map((upload) => upload.name)).toEqual(["gel-1.jpg", "gel-3.jpg", "gel-2.jpg"]);
    const secondPhoto = attempts.filter((upload) => upload.name === retried.name);
    expect(secondPhoto).toHaveLength(2);
    for (const upload of secondPhoto) await expectOriginal(upload, retried);
    expect(secondPhoto[0].clientCaptureId).toBeTruthy();
    expect(secondPhoto[1].clientCaptureId).toBe(secondPhoto[0].clientCaptureId);
    // The summary note was written once, not per retry.
    expect(texts).toHaveLength(1);
  });

  it("replays the initial summary unchanged when a rejected photo succeeds on retry", async () => {
    const texts = [];
    const failing = new Set(["gel-2.jpg"]);
    installRoutes({ uploads: [], texts, failing, rejectFirstSummary: true });
    renderPanel();

    pickPhotos([photo("gel-1.jpg"), photo("gel-2.jpg")]);
    expect(await screen.findByText(/summary note failed/)).toBeVisible();
    failing.clear();
    fireEvent.click(await screen.findByRole("button", { name: "Retry failed" }));
    expect(await screen.findByText(/2 uploaded · summary note saved/)).toBeVisible();
    expect(texts[0].raw_content).toContain("gel-2.jpg (Failed)");
    expect(texts[1]).toEqual(texts[0]);
  });

  it("queues every photo and the summary offline", async () => {
    const offline = { value: true };
    const queue = memoryQueue();
    installRoutes({ uploads: [], texts: [], offline });
    renderPanel({ queue });

    pickPhotos([photo("gel-1.jpg"), photo("gel-2.jpg")]);

    expect(await screen.findByText(/2 queued offline · summary note queued offline/)).toBeVisible();
    const pending = await queue.listPending();
    expect(pending).toHaveLength(3);
    expect(pending.map((job) => job.endpoint)).toEqual([
      "/notes/upload-file",
      "/notes/upload-file",
      "/notes",
    ]);
    expect(JSON.parse(pending[0].fields.targets)).toEqual([
      { entity_id: "session-1", entity_type: "session" },
    ]);
    expect(pending[2].json.metadata.capture_import_summary).toBe(true);
    expect(pending[2].json.raw_content).toContain("0 uploaded, 2 queued offline and 0 failed");
  });

  it("is unavailable without write access", () => {
    installRoutes({ uploads: [], texts: [] });
    renderPanel({ canWrite: false });

    expect(screen.getByRole("button", { name: "Import photos" })).toBeDisabled();
  });

  it("names at most twenty files in the summary", async () => {
    const texts = [];
    installRoutes({ uploads: [], texts });
    renderPanel();
    pickPhotos(Array.from({ length: 23 }, (_, index) => photo(`p${index + 1}.jpg`)));
    await waitFor(() => expect(texts).toHaveLength(1));
    const text = texts[0].raw_content;

    expect(text).toContain("p20.jpg, and 3 more.");
    expect(text).not.toContain("p21.jpg");
  });
});
