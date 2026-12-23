import { fireEvent, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { draftFixture, installSpeechSynthesis, openDraft } from "../../test/draft-review.jsx";
import { apiResponse, readFileBytes } from "../../test/utils.js";
import { installMicrophone } from "../../test/microphone.js";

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
});

describe("Revising a draft", () => {
  function installRecordingPreview() {
    vi.stubGlobal("URL", class extends URL {
      static createObjectURL() { return "blob:recorded-feedback"; }
      static revokeObjectURL() {}
    });
    return installMicrophone();
  }

  async function dictate() {
    fireEvent.click(await screen.findByRole("button", { name: "Dictate feedback" }));
    fireEvent.click(await screen.findByRole("button", { name: "Stop recording" }));
    return screen.findByLabelText("Recorded feedback preview");
  }

  it("records, previews, and submits voice feedback through the revision endpoint", async () => {
    installSpeechSynthesis();
    const draft = draftFixture({ draft_mode: "graph_context" });
    const { track } = installRecordingPreview();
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

    expect(await dictate()).toHaveAttribute("src", "blob:recorded-feedback");
    expect(track.stop).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "Revise with AI" }));

    await waitFor(() => expect(revisionPayload).toBeInstanceOf(FormData));
    const recording = revisionPayload.get("audio");
    expect(recording).toBeInstanceOf(File);
    expect(recording.name).toBe("dictated-feedback.webm");
    expect(await readFileBytes(recording)).toEqual(new Uint8Array([0, 1, 255, 42, 128]));
    await screen.findByText("Revised from voice feedback.");
    expect(screen.queryByLabelText("Recorded feedback preview")).not.toBeInTheDocument();

    fireEvent.click(await screen.findByRole("button", { name: "Dictate feedback" }));
    await screen.findByRole("button", { name: "Stop recording" });
    unmount();
    expect(track.stop).toHaveBeenCalledTimes(2);
  });

  it("can dictate again after the recorder fails to start", async () => {
    installSpeechSynthesis();
    const draft = draftFixture({ draft_mode: "graph_context" });
    const { getUserMedia, track } = installMicrophone();
    let startAttempts = 0;
    class FlakyMediaRecorder extends MediaRecorder {
      start() {
        startAttempts += 1;
        if (startAttempts === 1) {
          throw new DOMException("The stream is inactive.", "InvalidStateError");
        }
        super.start();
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
    installMicrophone({ granted: false });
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

  it("keeps text, photos and dictation added while an earlier revision is running", async () => {
    installRecordingPreview();
    const draft = draftFixture({ draft_mode: "graph_context" });
    const first = Promise.withResolvers();
    const revisions = [];
    await openDraft(draft, {
      routes: [{
        match: `/graph-drafts/${draft.change_set_id}/revise`,
        method: "POST",
        response: ({ init }) => {
          const body = init.body;
          revisions.push({
            feedback: body.get("feedback"),
            recording: body.get("audio")?.name,
            photos: body.getAll("attachments").map(file => file.name),
          });
          return revisions.length === 1 ? first.promise : apiResponse({ ...draft, summary: "Second revision" });
        },
      }],
    });
    fireEvent.click(screen.getByText("Type feedback or attach an image"));
    const feedback = screen.getByPlaceholderText(/Tell the AI how to revise/);
    const attach = screen.getByLabelText("Attach image");
    const revise = screen.getByRole("button", { name: "Revise with AI" });
    function prepare(text, name) {
      fireEvent.change(feedback, { target: { value: text } });
      fireEvent.change(attach, { target: { files: [new File(["picture"], name, { type: "image/png" })] } });
    }

    prepare("Use first trial", "first.png");
    fireEvent.click(revise);
    await waitFor(() => expect(revise).toBeDisabled());
    prepare("Check repeat", "second.png");
    await dictate();
    first.resolve(apiResponse({ ...draft, summary: "First revision" }));
    await screen.findByText("First revision");
    expect(feedback).toHaveValue("Check repeat");
    expect(screen.getByText("second.png")).toBeVisible();
    expect(screen.getByLabelText("Recorded feedback preview")).toBeVisible();
    expect(screen.queryByText("first.png")).not.toBeInTheDocument();
    fireEvent.click(revise);
    await screen.findByText("Second revision");
    expect(revisions).toEqual([
      { feedback: "Use first trial", photos: ["first.png"], recording: undefined },
      { feedback: "Check repeat", photos: ["second.png"], recording: "dictated-feedback.webm" },
    ]);
    expect(feedback).toHaveValue("");
    expect(revise).toBeDisabled();
  });

  it("keeps feedback and the open draft when a response belongs to another review", async () => {
    const draft = draftFixture({ draft_mode: "graph_context" });
    const setFlash = vi.fn();
    const wrongReview = { ...draft, change_set_id: "another-draft", summary: "Wrong review" };
    const replies = [wrongReview, { ...draft, summary: "Correct review" }];
    await openDraft(draft, {
      setFlash,
      routes: [{
        match: `/graph-drafts/${draft.change_set_id}/revise`,
        method: "POST",
        response: () => apiResponse(replies.shift()),
      }],
    });
    fireEvent.click(screen.getByText("Type feedback or attach an image"));
    const feedback = screen.getByPlaceholderText(/Tell the AI how to revise/);
    fireEvent.change(feedback, { target: { value: "Check repeat" } });
    const revise = screen.getByRole("button", { name: "Revise with AI" });
    fireEvent.click(revise);
    await waitFor(() => expect(setFlash).toHaveBeenCalledWith("", expect.stringMatching(/confirm the revision/i)));
    expect(screen.queryByText("Wrong review")).not.toBeInTheDocument();
    expect(feedback).toHaveValue("Check repeat");
    fireEvent.click(revise);
    await screen.findByText("Correct review");
    expect(feedback).toHaveValue("");
  });
});
