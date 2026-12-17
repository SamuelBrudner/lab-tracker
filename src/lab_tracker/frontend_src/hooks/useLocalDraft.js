import * as React from "react";

import { newCaptureId } from "../shared/capture-upload.js";

const { useCallback, useEffect, useRef, useState } = React;

const DRAFT_KEY_PREFIX = "lab-tracker:draft:";
// The user the stored drafts belong to. Deliberately outside DRAFT_KEY_PREFIX so
// clearing drafts does not forget whose they were.
const DRAFT_OWNER_KEY = "lab-tracker:draft-owner";

function storageKey(key) {
  return `${DRAFT_KEY_PREFIX}${key}`;
}

function readDraft(key) {
  try {
    const raw = globalThis.localStorage?.getItem(storageKey(key));
    if (!raw) {
      return null;
    }
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object" || typeof parsed.value !== "string") {
      return null;
    }
    return parsed;
  } catch {
    // Unavailable storage or a corrupt entry is never worth failing over: the
    // person still has whatever the server sent.
    return null;
  }
}

function writeDraft(key, draft) {
  try {
    globalThis.localStorage?.setItem(storageKey(key), JSON.stringify(draft));
  } catch {
    // localStorage may be unavailable (private mode, quota); keep the live copy.
  }
}

// A second tab may have saved a newer draft, even with identical text.
function removeDraft(key, draft) {
  if (!draft) return;
  try {
    const latest = readDraft(key);
    if (latest && latest.id === draft.id && latest.savedAt === draft.savedAt && latest.value === draft.value) {
      globalThis.localStorage?.removeItem(storageKey(key));
    }
  } catch {
    // Same rationale as writeDraft.
  }
}

/**
 * Drop every stored draft. Called on sign-out: localStorage is per-origin, so on
 * a shared lab machine the next person to sign in would otherwise be offered the
 * previous person's unsent research text.
 */
function clearAllLocalDrafts() {
  try {
    const storage = globalThis.localStorage;
    if (!storage) {
      return;
    }
    const keys = [];
    for (let index = 0; index < storage.length; index += 1) {
      const name = storage.key(index);
      if (name && name.startsWith(DRAFT_KEY_PREFIX)) {
        keys.push(name);
      }
    }
    for (const name of keys) {
      storage.removeItem(name);
    }
  } catch {
    // Same rationale as writeDraft.
  }
}

/**
 * Keep a local copy of in-progress long-form text so a closed tab, a crash, or a
 * phone backgrounding the browser cannot destroy it.
 *
 * Deliberately local-only. A server-side draft would create a second, unreviewed
 * class of content sitting outside the staged/committed model and blur the
 * human-gated commit boundary, so nothing here ever reaches the API on its own.
 *
 * A recovered draft is *offered*, never applied automatically: the stored text
 * may be older than what the server now holds, and silently overwriting the
 * field would be its own kind of data loss. For the same reason the caller
 * applies the restored value itself — this hook never submits anything, which
 * also keeps a half-edited JSON payload from being auto-sent.
 *
 * @param {object} options
 * @param {string} options.key    Stable identity for this field. Falsy disables the hook.
 * @param {string} options.value  Current editor text.
 * @param {string} options.baseline Text as last saved; a value equal to it is not a draft.
 * @param {object} [options.fields] Other form fields that should travel with this text.
 * @param {boolean} [options.enabled] Set false to suspend persistence entirely.
 */
function useLocalDraft({ key, value, baseline = "", fields = null, enabled = true }) {
  const [recovered, setRecovered] = useState(null);
  const editorRef = useRef(null);
  const active = Boolean(enabled && key);
  const empty = value === baseline && !fields;

  useEffect(() => {
    if (!active) {
      setRecovered(null);
      editorRef.current = null;
      return;
    }
    const previous = editorRef.current;
    if (previous?.key !== key) {
      // Mounts and project changes only read storage. Writing here could replace
      // another project's work or delete a recovery offer before the user sees it.
      const stored = readDraft(key);
      const same = stored?.value === value && JSON.stringify(stored.fields ?? null) === JSON.stringify(fields);
      const offer = stored && !same && (stored.value !== baseline || stored.fields);
      setRecovered(offer ? stored : null);
      editorRef.current = { key, value, fields, baseline, draft: same ? stored : null };
      return;
    }
    if (
      previous.value === value && previous.baseline === baseline &&
      JSON.stringify(previous.fields) === JSON.stringify(fields)
    ) return;

    // The revision ID also identifies this exact submission after a lost
    // reply and reload. Editing a restored draft starts a fresh revision.
    const draft = empty ? null : { id: newCaptureId(), savedAt: Date.now(), value, fields };
    editorRef.current = { key, value, fields, baseline, draft };
    if (draft) writeDraft(key, draft);
    else removeDraft(key, previous.draft);
  }, [active, baseline, empty, fields, key, value]);

  const restore = useCallback(() => {
    if (!recovered) return null;
    const draft = recovered.id ? recovered : { ...recovered, id: newCaptureId() };
    editorRef.current = { key, value: draft.value, fields: draft.fields ?? null, baseline, draft };
    writeDraft(key, draft);
    setRecovered(null);
    return draft.value;
  }, [baseline, key, recovered]);

  const discard = useCallback(() => {
    removeDraft(key, recovered);
    setRecovered(null);
  }, [key, recovered]);

  const clear = useCallback(() => {
    removeDraft(key, editorRef.current?.draft ?? recovered);
    setRecovered(null);
  }, [key, recovered]);

  // A late reply can arrive after navigation or after the next edit.
  function onSubmit(save) {
    return async (event) => {
      const submitted = editorRef.current?.draft;
      const saved = await save(event, submitted?.id);
      if (saved && editorRef.current?.key !== key) removeDraft(key, submitted);
      return saved;
    };
  }

  useEffect(() => () => {
    editorRef.current = null;
  }, []);

  return {
    clear,
    discard,
    onSubmit,
    recoveredAt: recovered?.savedAt ?? null,
    recoveredFields: recovered?.fields ?? null,
    recoveredValue: recovered?.value ?? null,
    restore,
  };
}

/**
 * Bind stored drafts to the user who just signed in, before anything can offer
 * them. Drafts intentionally survive a session expiry or rejection so the same
 * person can recover their text after signing back in; but when a different
 * user (or a user whose drafts have no recorded owner) signs in on this origin,
 * the drafts are dropped rather than offered to them.
 */
function claimLocalDraftsFor(userId) {
  if (!userId) {
    return;
  }
  try {
    const storage = globalThis.localStorage;
    if (!storage || storage.getItem(DRAFT_OWNER_KEY) === userId) {
      return;
    }
    clearAllLocalDrafts();
    storage.setItem(DRAFT_OWNER_KEY, userId);
  } catch {
    // Same rationale as writeDraft: unavailable storage holds no drafts to leak.
  }
}

export { claimLocalDraftsFor, clearAllLocalDrafts, DRAFT_KEY_PREFIX, useLocalDraft };
