import * as React from "react";

import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { createMemoryStorage, createUploadQueue } from "../../shared/upload-queue.js";
import { apiResponse, errorResponse, installFetchMock, readFileBytes } from "../../test/utils.js";
import { DEBRIEF_PROMPTS, SessionDebrief } from "./SessionDebrief.jsx";

const SESSION = {
  project_id: "project-1",
  session_id: "session-1",
  session_type: "scientific",
  started_at: "2026-09-28T08:00:00Z",
  status: "closed",
};

class FakeMediaRecorder {
  static isTypeSupported() {
    return true;
  }

  constructor(_stream, options = {}) {
    this.listeners = {};
    this.mimeType = options.mimeType || "audio/webm";
    this.state = "inactive";
  }

  addEventListener(name, callback) {
    this.listeners[name] = callback;
  }

  start() {
    this.state = "recording";
  }

  stop() {
    this.state = "inactive";
    for (const bytes of [[0, 1, 255], [42, 128], []]) {
      const data = new Blob([new Uint8Array(bytes)], { type: this.mimeType });
      this.listeners.dataavailable?.({ data });
    }
    this.listeners.stop?.();
  }
}

function installMicrophone() {
  const track = { stop: vi.fn() };
  Object.defineProperty(navigator, "mediaDevices", {
    configurable: true,
    value: { getUserMedia: vi.fn().mockResolvedValue({ getTracks: () => [track] }) },
  });
  vi.stubGlobal("MediaRecorder", FakeMediaRecorder);
  return track;
}

function installUploadRoute({ uploads, offline = { value: false }, fail = { value: false } }) {
  return installFetchMock([
    {
      method: "POST",
      match: "/notes/upload-file",
      response: (request) => {
        if (offline.value) {
          throw new TypeError("Failed to fetch");
        }
        if (fail.value) {
          return errorResponse("Upload rejected.", 500);
        }
        const body = request.init.body;
        uploads.push({
          clientCaptureId: body.get("client_capture_id"),
          file: body.get("file"),
          metadata: JSON.parse(body.get("metadata")),
          projectId: body.get("project_id"),
          targets: JSON.parse(body.get("targets")),
        });
        return apiResponse({ note_id: "debrief-note" }, 201);
      },
    },
  ]);
}

function renderDebrief(overrides = {}) {
  const props = {
    token: "token-1",
    ownerId: "owner-1",
    projectId: "project-1",
    session: SESSION,
    canWrite: true,
    onDone: vi.fn(),
    queue: createUploadQueue({ storage: createMemoryStorage(), fetch: vi.fn() }),
    now: () => Date.parse("2026-09-28T17:00:00Z"),
    ...overrides,
  };
  return { props, ...render(<SessionDebrief {...props} />) };
}

afterEach(() => {
  delete navigator.mediaDevices;
});

describe("SessionDebrief", () => {
  it("asks the three prompts and saves the complete recording as one staged session memo", async () => {
    installMicrophone();
    const uploads = [];
    installUploadRoute({ uploads });
    renderDebrief();

    for (const prompt of DEBRIEF_PROMPTS) {
      expect(screen.getByText(prompt)).toBeInTheDocument();
    }
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Record debrief" }));
    });
    fireEvent.click(await screen.findByRole("button", { name: "Stop and save" }));

    expect(await screen.findByText("Debrief saved for review.")).toBeInTheDocument();
    expect(uploads).toHaveLength(1);
    expect(uploads[0].projectId).toBe("project-1");
    expect(uploads[0].targets).toEqual([{ entity_id: "session-1", entity_type: "session" }]);
    expect(uploads[0].file.name).toBe("session-debrief.webm");
    expect(await readFileBytes(uploads[0].file)).toEqual(new Uint8Array([0, 1, 255, 42, 128]));
    expect(uploads[0].metadata).toMatchObject({
      capture_channel: "debrief",
      capture_kind: "voice",
      capture_purpose: "session_debrief",
      capture_source: "mobile_capture",
      captured_at: "2026-09-28T17:00:00.000Z",
      transcript_status: "pending",
      voice_note_type: "Session debrief",
    });
    expect(uploads[0].metadata.capture_hint).toMatch(/what surprised you/);
    expect(screen.getByRole("button", { name: "Done" })).toBeInTheDocument();
  });

  it("is skippable in one tap, even mid-recording, without uploading anything", async () => {
    installMicrophone();
    const uploads = [];
    installUploadRoute({ uploads });
    const { props } = renderDebrief();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Record debrief" }));
    });
    await screen.findByRole("button", { name: "Stop and save" });
    fireEvent.click(screen.getByRole("button", { name: "Skip" }));

    expect(props.onDone).toHaveBeenCalledWith("skipped");
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 20));
    });
    expect(uploads).toEqual([]);
  });

  it("falls back to the phone's recorder app and queues the memo offline", async () => {
    const offline = { value: true };
    const queue = createUploadQueue({ storage: createMemoryStorage(), fetch: vi.fn() });
    installUploadRoute({ uploads: [], offline });
    renderDebrief({ queue });

    const input = screen.getByLabelText("Record debrief");
    expect(input).toHaveAttribute("accept", "audio/*");
    fireEvent.change(input, {
      target: { files: [new File(["m4a"], "Recording.m4a", { type: "audio/mp4" })] },
    });

    expect(await screen.findByText(/Debrief queued/)).toBeInTheDocument();
    const [job] = await queue.listPending();
    expect(JSON.parse(job.fields.metadata)).toMatchObject({
      capture_channel: "debrief",
      capture_purpose: "session_debrief",
    });
    expect(JSON.parse(job.fields.targets)).toEqual([
      { entity_id: "session-1", entity_type: "session" },
    ]);
  });

  it("retries the original debrief with the complete recording and session details", async () => {
    // The first attempt may have stored the note before failing in transit;
    // the server accepts a replay only if every field matches.
    const fail = { value: true };
    const uploads = [];
    const fetchMock = installUploadRoute({ uploads, fail });
    let clock = Date.parse("2026-09-28T17:00:00Z");
    renderDebrief({
      now: () => {
        clock += 60 * 1000;
        return clock;
      },
    });

    const bytes = new Uint8Array([0, 8, 255, 0, 16, 31, 64]);
    fireEvent.change(screen.getByLabelText("Record debrief"), {
      target: { files: [new File([bytes], "Recording.m4a", { type: "audio/mp4" })] },
    });
    expect(await screen.findByText("Upload rejected.")).toBeInTheDocument();

    fail.value = false;
    fireEvent.click(screen.getByRole("button", { name: "Retry upload" }));

    expect(await screen.findByText("Debrief saved for review.")).toBeInTheDocument();
    expect(uploads).toHaveLength(1);
    expect(await readFileBytes(uploads[0].file)).toEqual(bytes);
    const attempts = fetchMock.mock.calls.map(([, init]) => init.body);
    expect(attempts).toHaveLength(2);
    expect(attempts[1].get("client_capture_id")).toBe(attempts[0].get("client_capture_id"));
    expect(attempts[1].get("metadata")).toBe(attempts[0].get("metadata"));
    expect(attempts[1].get("targets")).toBe(attempts[0].get("targets"));
  });

  it("treats a new recording after a failure as a new capture", async () => {
    const fail = { value: true };
    const fetchMock = installUploadRoute({ uploads: [], fail });
    renderDebrief();
    const pick = (name) =>
      fireEvent.change(screen.getByLabelText("Record debrief"), {
        target: { files: [new File([name], name, { type: "audio/mp4" })] },
      });

    pick("first.m4a");
    expect(await screen.findByText("Upload rejected.")).toBeInTheDocument();
    fail.value = false;
    pick("second.m4a");

    expect(await screen.findByText("Debrief saved for review.")).toBeInTheDocument();
    const ids = fetchMock.mock.calls.map(([, init]) => init.body.get("client_capture_id"));
    expect(ids).toHaveLength(2);
    expect(ids[0]).not.toBe(ids[1]);
  });

  it("cannot record without write access but can still be dismissed", () => {
    installUploadRoute({ uploads: [] });
    const { props } = renderDebrief({ canWrite: false });

    expect(screen.getByLabelText("Record debrief")).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Skip" }));
    expect(props.onDone).toHaveBeenCalledWith("skipped");
  });

  it("reports a refused microphone", async () => {
    Object.defineProperty(navigator, "mediaDevices", {
      configurable: true,
      value: { getUserMedia: vi.fn().mockRejectedValue(new Error("NotAllowedError")) },
    });
    vi.stubGlobal("MediaRecorder", FakeMediaRecorder);
    installUploadRoute({ uploads: [] });
    renderDebrief();

    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Record debrief" }));
    });

    await waitFor(() =>
      expect(screen.getByText(/Could not access the microphone/)).toBeInTheDocument()
    );
  });
});
