import { fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { draftFixture, installSpeechSynthesis, openDraft } from "../../test/draft-review.jsx";
import { apiResponse, readFileBytes } from "../../test/utils.js";

afterEach(() => {
  delete navigator.mediaDevices;
});

describe("Listening to a draft", () => {
  it("turns a review into a concise summary, proposal, rationale, and question script", async () => {
    const speech = installSpeechSynthesis();
    await openDraft(draftFixture());
    fireEvent.click(screen.getByRole("button", { name: "Listen to review" }));
    const script = speech.text;

    expect(script).toContain("Review summary. One new question was drafted");
    expect(script).toContain("There is 1 proposal.");
    expect(script).toContain("Proposal 1. Proposed new question.");
    expect(script).toContain("Does sleep change courtship behavior?");
    expect(script).toContain("82 percent confidence.");
    expect(script).toContain(
      "Questions for you. Confirm the control cohort. Exact sleep-deprivation window."
    );
  });
});

describe("GraphDraftDetailCard audio review", () => {
  it("plays, pauses, resumes, stops, and cancels narration on navigation", async () => {
    const speech = installSpeechSynthesis();
    const { unmount } = await openDraft(draftFixture());
    fireEvent.click(screen.getByRole("button", { name: "Listen to review" }));
    const review = speech.text;
    expect(review).toContain("Does sleep change courtship behavior?");

    fireEvent.click(screen.getByRole("button", { name: "Pause audio review" }));
    expect(speech.paused).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "Resume audio review" }));
    expect(speech.paused).toBe(false);
    expect(speech.text).toBe(review);
    fireEvent.click(screen.getByRole("button", { name: "Stop audio" }));
    expect(speech.text).toBe("");

    fireEvent.click(screen.getByRole("button", { name: "Listen to review" }));
    expect(speech.text).toBe(review);
    unmount();
    expect(speech.text).toBe("");
  });

  it("records, previews, and submits voice feedback through the revision endpoint", async () => {
    installSpeechSynthesis();
    const draft = draftFixture({ draft_mode: "graph_context" });
    const track = { stop: vi.fn() };
    Object.defineProperty(navigator, "mediaDevices", {
      configurable: true,
      value: { getUserMedia: vi.fn().mockResolvedValue({ getTracks: () => [track] }) },
    });
    vi.stubGlobal("URL", class extends URL {
      static createObjectURL() { return "blob:recorded-feedback"; }
      static revokeObjectURL() {}
    });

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
        this.listeners.dataavailable?.({
          data: new Blob(["spoken correction"], { type: this.mimeType }),
        });
        this.listeners.stop?.();
      }
    }
    vi.stubGlobal("MediaRecorder", FakeMediaRecorder);

    let revisionPayload = null;
    const { unmount } = await openDraft(draft, {
      routes: [
        {
          match: `/graph-drafts/${draft.change_set_id}/revise`,
          method: "POST",
          response: (request) => {
            revisionPayload = request.init.body;
            return apiResponse({ ...draft, summary: "Revised from voice feedback." });
          },
        },
      ],
    });

    fireEvent.click(await screen.findByRole("button", { name: "Dictate feedback" }));
    fireEvent.click(await screen.findByRole("button", { name: "Stop recording" }));

    expect(await screen.findByLabelText("Recorded feedback preview")).toHaveAttribute(
      "src",
      "blob:recorded-feedback"
    );
    expect(track.stop).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "Revise with AI" }));

    await waitFor(() => expect(revisionPayload).toBeInstanceOf(FormData));
    const recording = revisionPayload.get("audio");
    expect(recording).toBeInstanceOf(File);
    expect(recording.name).toBe("dictated-feedback.webm");
    expect(new TextDecoder().decode(await readFileBytes(recording))).toBe("spoken correction");

    fireEvent.click(await screen.findByRole("button", { name: "Dictate feedback" }));
    await screen.findByRole("button", { name: "Stop recording" });
    unmount();
    expect(track.stop).toHaveBeenCalledTimes(2);
  });

  it("can dictate again after the recorder fails to start", async () => {
    installSpeechSynthesis();
    const draft = draftFixture({ draft_mode: "graph_context" });
    const track = { stop: vi.fn() };
    const getUserMedia = vi.fn().mockResolvedValue({ getTracks: () => [track] });
    Object.defineProperty(navigator, "mediaDevices", {
      configurable: true,
      value: { getUserMedia },
    });
    let startAttempts = 0;

    class FlakyMediaRecorder {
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
        startAttempts += 1;
        if (startAttempts === 1) {
          throw new DOMException("The stream is inactive.", "InvalidStateError");
        }
        this.state = "recording";
      }

      stop() {
        this.state = "inactive";
        this.listeners.stop?.();
      }
    }
    vi.stubGlobal("MediaRecorder", FlakyMediaRecorder);
    const setFlash = vi.fn();

    await openDraft(draft, { setFlash });

    fireEvent.click(await screen.findByRole("button", { name: "Dictate feedback" }));
    await waitFor(() =>
      expect(setFlash).toHaveBeenLastCalledWith(
        "",
        "Could not start recording: The stream is inactive."
      )
    );
    expect(track.stop).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: "Dictate feedback" }));

    expect(await screen.findByRole("button", { name: "Stop recording" })).toBeInTheDocument();
    expect(getUserMedia).toHaveBeenCalledTimes(2);
  });

  it("blames microphone permissions only when the microphone was refused", async () => {
    installSpeechSynthesis();
    const draft = draftFixture({ draft_mode: "graph_context" });
    Object.defineProperty(navigator, "mediaDevices", {
      configurable: true,
      value: {
        getUserMedia: vi
          .fn()
          .mockRejectedValue(new DOMException("Permission denied", "NotAllowedError")),
      },
    });
    vi.stubGlobal(
      "MediaRecorder",
      class {
        static isTypeSupported() {
          return true;
        }
      }
    );
    const setFlash = vi.fn();

    await openDraft(draft, { setFlash });

    fireEvent.click(await screen.findByRole("button", { name: "Dictate feedback" }));
    await waitFor(() =>
      expect(setFlash).toHaveBeenLastCalledWith(
        "",
        "Could not access the microphone. Check browser permissions."
      )
    );
    expect(screen.getByRole("button", { name: "Dictate feedback" })).toBeInTheDocument();
  });
});
