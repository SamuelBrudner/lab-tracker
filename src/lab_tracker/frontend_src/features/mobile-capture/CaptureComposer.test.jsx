import * as React from "react";

import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { useAudioRecorder } from "../../hooks/useAudioRecorder.js";
import { installMicrophone } from "../../test/microphone.js";
import { CaptureComposer } from "./CaptureComposer.jsx";

function TestComposer(props) {
  return (
    <CaptureComposer
      attachmentMenuOpen={true}
      audioFile={null}
      canWrite={true}
      captureMode="text"
      composerTextValue=""
      navigate={vi.fn()}
      needsVoice={false}
      onAudioFileChange={vi.fn()}
      onClearAudioFile={vi.fn()}
      onClearPhotoFile={vi.fn()}
      onComposerTextChange={vi.fn()}
      onPhotoFileChange={vi.fn()}
      onStartBundleCapture={vi.fn()}
      onStartTextCapture={vi.fn()}
      onUploadCapture={vi.fn()}
      photoFile={null}
      readyToCapture={false}
      setAttachmentMenuOpen={vi.fn()}
      setVoiceNoteType={vi.fn()}
      voiceNoteType="Observation"
      {...props}
    />
  );
}

describe("CaptureComposer accessibility", () => {
  it("opens the phone’s audio picker from the microphone label when recording is unavailable", () => {
    render(<TestComposer />);

    const micControl = screen.getByLabelText("Record voice note");
    expect(micControl).toBeEnabled();
    expect(micControl).toHaveAttribute("capture");
    expect(micControl).toHaveAttribute("accept", "audio/*");
    const pickAudio = vi.fn();
    micControl.addEventListener("click", pickAudio);
    fireEvent.click(screen.getByText("Record voice note"));
    expect(pickAudio).toHaveBeenCalledOnce();
  });

  it("exposes the attachment menu as a named group", () => {
    render(<TestComposer />);

    const menu = screen.getByRole("group", { name: "Attachment options" });
    expect(menu).toBeVisible();
    expect(menu.id).toBeTruthy();
    expect(screen.getByRole("button", { name: "Add attachment" })).toHaveAttribute(
      "aria-controls", menu.id
    );
  });
});

describe("CaptureComposer in-page recording", () => {
  it("offers a single microphone control and attaches the recording after stop", async () => {
    installMicrophone();
    function VoiceComposer() {
      const [audioFile, setAudioFile] = React.useState(null);
      const recorder = useAudioRecorder({ onRecorded: setAudioFile, setFlash: vi.fn() });
      return (
        <TestComposer
          audioFile={audioFile}
          recordingSupported={recorder.recordingSupported}
          isRecording={recorder.isRecording}
          onToggleRecording={recorder.toggleRecording}
        />
      );
    }
    render(<VoiceComposer />);

    // A screen reader must not find both the file picker and the live mic.
    const mic = screen.getByLabelText("Record voice note");
    expect(mic).toBe(screen.getByRole("button", { name: "Record voice note", pressed: false }));
    fireEvent.click(mic);
    const stop = await screen.findByRole("button", { name: "Stop recording", pressed: true });
    expect(screen.queryByLabelText("Record voice note")).toBeNull();
    expect(screen.getByText(/Recording… tap the microphone to stop/)).toBeVisible();
    fireEvent.click(stop);
    expect(await screen.findByRole("button", { name: "Remove voice recording" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Record voice note", pressed: false })).toBeEnabled();
    expect(screen.queryByText(/Recording… tap the microphone to stop/)).toBeNull();
  });

  it("offers to restore an unsent capture and routes both choices to the controller", () => {
    const onRestoreDraft = vi.fn();
    const onDiscardDraft = vi.fn();
    render(
      <TestComposer
        draftSavedAt={Date.now()}
        onRestoreDraft={onRestoreDraft}
        onDiscardDraft={onDiscardDraft}
      />
    );

    expect(screen.getByText(/an unsent capture/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Restore them" }));
    expect(onRestoreDraft).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByRole("button", { name: "Discard them" }));
    expect(onDiscardDraft).toHaveBeenCalledTimes(1);
  });
});
