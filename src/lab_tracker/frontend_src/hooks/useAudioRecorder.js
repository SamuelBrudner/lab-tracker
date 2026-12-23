import * as React from "react";

import {
  audioExtensionForMime,
  canRecordAudio,
  pickAudioMimeType,
} from "../features/graph-drafts/format.js";

const { useCallback, useLayoutEffect, useRef, useState } = React;

function releaseMicrophone(stream) {
  stream?.getTracks().forEach((track) => track.stop());
}

/**
 * Browser microphone recording (getUserMedia + MediaRecorder) as one reusable
 * imperative lifecycle: start, stop, hand the finished audio to the caller as a
 * File, and never leak a live microphone stream.
 *
 * Shared by the review dictation console and the capture composer, so the
 * bench scientist can record a voice note in the page instead of being handed
 * off to the OS recorder app.
 *
 * @param {object} options
 * @param {boolean} [options.enabled] While false, an in-progress recording is
 *   stopped (the surface that owns the Stop control has gone away).
 * @param {string} [options.recordingKey] When this changes, finish the active
 *   recording in its original editor or cancel a pending permission request.
 * @param {string} [options.filenameBase] Stem for the produced File's name.
 * @param {(file: File, blob: Blob) => void} options.onRecorded Called once per
 *   finished recording that produced audio bytes.
 * @param {(message: string, error?: string) => void} options.setFlash
 * @param {() => void} [options.beforeStart] Runs before requesting the microphone
 *   (e.g. to stop narration).
 */
function useAudioRecorder({
  enabled = true,
  recordingKey = "",
  filenameBase = "recording",
  onRecorded,
  setFlash,
  beforeStart = null,
}) {
  const [isRecording, setIsRecording] = useState(false);
  const activeRef = useRef(null);
  const recordingSupported = canRecordAudio();

  const stopRecording = useCallback(() => {
    const recorder = activeRef.current?.recorder;
    if (!recorder) {
      // Permission may still be pending. Its stream will be released on arrival.
      activeRef.current = null;
    } else if (recorder.state !== "inactive") {
      recorder.stop();
    }
  }, []);

  useLayoutEffect(() => () => {
    const recording = activeRef.current;
    activeRef.current = null;
    if (recording?.recorder && recording.recorder.state !== "inactive") {
      recording.recorder.stop();
    }
    releaseMicrophone(recording?.stream);
  }, []);

  useLayoutEffect(() => {
    const recording = activeRef.current;
    if (!recording) return;
    // Keep edits made during recording, but never give audio to a different
    // project. The final data and stop events can arrive after navigation.
    if (!enabled || recording.key !== recordingKey) {
      stopRecording();
    } else {
      recording.onRecorded = onRecorded;
    }
  }, [enabled, onRecorded, recordingKey, stopRecording]);

  async function startRecording() {
    // getUserMedia stays pending while the permission prompt is open, and
    // isRecording only flips true once it resolves. Guard the in-flight window
    // so a second click can't start a second stream and orphan the first one
    // (which would leak a live microphone).
    if (!enabled || activeRef.current) {
      return;
    }
    if (!canRecordAudio()) {
      setFlash("", "This browser does not support microphone recording.");
      return;
    }
    const recording = { key: recordingKey, onRecorded };
    activeRef.current = recording;
    if (typeof beforeStart === "function") {
      beforeStart();
    }
    setFlash("", "");
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      if (activeRef.current !== recording) {
        releaseMicrophone(stream);
        return;
      }
      recording.stream = stream;
      const mimeType = pickAudioMimeType();
      const recorder = new MediaRecorder(stream, mimeType ? { mimeType } : undefined);
      const chunks = [];
      recorder.addEventListener("dataavailable", (event) => {
        if (event.data && event.data.size > 0) {
          chunks.push(event.data);
        }
      });
      recorder.addEventListener("stop", () => {
        if (activeRef.current !== recording) return;
        activeRef.current = null;
        releaseMicrophone(stream);
        setIsRecording(false);
        const type = recorder.mimeType || mimeType || "audio/webm";
        const blob = new Blob(chunks, { type });
        if (blob.size > 0) {
          const file = new File([blob], `${filenameBase}.${audioExtensionForMime(type)}`, {
            type,
          });
          recording.onRecorded?.(file, blob);
        }
      });
      recorder.start();
      recording.recorder = recorder;
      setIsRecording(true);
    } catch (err) {
      if (activeRef.current !== recording) return;
      activeRef.current = null;
      releaseMicrophone(recording.stream);
      setIsRecording(false);
      setFlash(
        "",
        recording.stream
          ? `Could not start recording: ${err?.message || "the recorder failed to start."}`
          : "Could not access the microphone. Check browser permissions."
      );
    }
  }

  function toggleRecording() {
    if (isRecording) {
      stopRecording();
    } else {
      startRecording();
    }
  }

  return {
    isRecording,
    recordingSupported,
    startRecording,
    stopRecording,
    toggleRecording,
  };
}

export { useAudioRecorder };
