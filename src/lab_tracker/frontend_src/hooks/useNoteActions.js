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
    // Editing a file on disk can invalidate the old browser handle. Only
    // treat a stale *previous* selection as different. Errors reading the
    // current selection must still reach the person uploading it.
    let left;
    try {
      left = await previous.slice(offset, offset + block).arrayBuffer();
    } catch (error) {
      if (error.name === "NotReadableError" || error.name === "NotFoundError") return false;
      throw error;
    }
    const right = await next.slice(offset, offset + block).arrayBuffer();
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
  const [pendingFiles, setPendingFiles] = useState([]);
  const projectFiles = pendingFiles.filter(item => item.projectId === selectedProjectId);
  function forgetFile(id) {
    setPendingFiles(current => current.filter(item => item.id !== id));
  }

  async function previousUpload(content, file) {
    for (const item of projectFiles) {
      if (item.content === content && await sameFile(item.file, file)) return item;
    }
  }

  async function submit(form, fields, { file, draftId, question } = {}) {
    const key = fields.project_id;
    const content = JSON.stringify(fields);
    setBusy(true);
    setFlash("", "");
    try {
      const previous = file ? await previousUpload(content, file) : textAttempts.current.get(key);
      const id = draftId || (previous?.content === content ? previous.id : newCaptureId());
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
          if (!previous) {
            setPendingFiles(current => [...current, {
              projectId: key, content, file, id, question, transcript: fields.transcribed_text,
            }]);
          }
          throw error;
        }
        if (previous) forgetFile(id);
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
    return submit(form, fields, {
      file,
      question: questionId && form.elements.question.selectedOptions[0].text,
    });
  }

  return {
    handleCreateTextNote, handleUploadNote, forgetFile,
    pendingUploads: projectFiles.map(({ id, file, question, transcript }) => ({
      id, name: file.name, question, transcript,
    })),
  };
}

export { useNoteActions };
