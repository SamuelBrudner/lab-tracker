import { useRef, useState } from "react";

import { newCaptureId } from "../shared/capture-upload.js";
import { saveNote } from "../shared/gateways/notes.js";
import { TEXT_NOTE_PATH, UPLOAD_FILE_PATH } from "../shared/upload-queue.js";
import { flashAfterRefresh } from "./flashAfterRefresh.js";

// A newly selected File is a different object even when its contents match.
// Only compare bytes on a possible retry. Bound memory use for large files.
async function sameFile(previous, next) {
  if (previous === next) return true;
  if (previous.name !== next.name || previous.type !== next.type || previous.size !== next.size) {
    return false;
  }
  const block = 1024 * 1024;
  for (let offset = 0; offset < next.size; offset += block) {
    const [left, right] = await Promise.all(
      [previous, next].map((file) => file.slice(offset, offset + block).arrayBuffer())
    );
    const bytes = new Uint8Array(right);
    if (!new Uint8Array(left).every((byte, index) => byte === bytes[index])) return false;
  }
  return true;
}

function useNoteActions({
  token,
  canWrite,
  selectedProjectId,
  refreshProjectCounts,
  refreshRecentNotes,
  setBusy,
  setFlash,
  noteText,
  setNoteText,
}) {
  const textAttempts = useRef(new Map());
  // Unconfirmed selections stay in this signed-in workspace only. Browser
  // storage never gets a copy of the file or its transcript.
  const [pendingFiles, setPendingFiles] = useState({});
  function forgetFile() {
    setPendingFiles(current => {
      const next = { ...current };
      delete next[selectedProjectId];
      return next;
    });
  }

  async function submit(form, fields, { file, draftId } = {}) {
    const key = fields.project_id;
    const content = JSON.stringify(fields);
    const previous = file ? pendingFiles[key] : textAttempts.current.get(key);
    setBusy(true);
    setFlash("", "");
    try {
      const retry = previous?.content === content && (!file || await sameFile(previous.file, file));
      const id = draftId || (retry ? previous.id : newCaptureId());
      const body = { ...fields, client_capture_id: id };
      if (file) {
        const payload = new FormData();
        payload.append("file", file);
        for (const [key, value] of Object.entries(body)) {
          payload.append(key, value);
        }
        try {
          await saveNote(UPLOAD_FILE_PATH, payload, { token });
        } catch (error) {
          setPendingFiles(current => ({ ...current, [key]: { content, file, id } }));
          throw error;
        }
        forgetFile();
        form.reset();
      } else {
        textAttempts.current.set(key, { content, id });
        await saveNote(TEXT_NOTE_PATH, body, { token });
        textAttempts.current.delete(key);
        setNoteText((current) => current === noteText ? "" : current);
      }
      await flashAfterRefresh({
        refresh: () => Promise.all([
          refreshProjectCounts(selectedProjectId),
          refreshRecentNotes(selectedProjectId),
        ]),
        setFlash,
        success: file ? "Note file uploaded." : "Text note added.",
      });
      return true;
    } catch (err) {
      setFlash("", err.message || (file ? "Failed to upload note." : "Failed to create note."));
    } finally {
      setBusy(false);
    }
  }

  function handleCreateTextNote(event, draftId) {
    event.preventDefault();
    if (!selectedProjectId || !canWrite) {
      return;
    }
    if (!noteText.trim()) {
      setFlash("", "Note text is required.");
      return;
    }
    return submit(event.currentTarget, {
      project_id: selectedProjectId,
      raw_content: noteText.trim(),
    }, { draftId });
  }

  function handleUploadNote(event) {
    event.preventDefault();
    if (!selectedProjectId || !canWrite) {
      return;
    }
    // The visible picker is the source of truth, including after navigation.
    const form = event.currentTarget;
    const file = form.elements.file.files[0];
    if (!file) {
      setFlash("", "Select a file before upload.");
      return;
    }
    const fields = { project_id: selectedProjectId };
    const transcript = form.elements.transcript.value.trim();
    const questionId = form.elements.question.value;
    if (transcript) {
      fields.transcribed_text = transcript;
    }
    if (questionId) {
      fields.targets = JSON.stringify([{ entity_id: questionId, entity_type: "question" }]);
    }
    return submit(form, fields, { file });
  }

  return {
    handleCreateTextNote, handleUploadNote, forgetFile,
    pendingFileName: pendingFiles[selectedProjectId]?.file.name,
  };
}

export { useNoteActions };
