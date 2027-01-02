/* Offline-aware upload queue for capture POSTs.
 *
 * The queue stores failed (or offline-initiated) capture payloads in IndexedDB
 * and replays them when the network returns. Logic is split from storage so
 * the queue can be unit-tested against an in-memory adapter without pulling in
 * an IndexedDB shim. The queue is endpoint-agnostic: each item carries its own
 * target path so the same queue serves /notes/upload-file (full-form capture),
 * /notes/quick-capture (share target), the JSON /notes text capture, and any
 * future capture variants. A job is either multipart (`file` + `fields`) or a
 * JSON body (`json`); both carry a client_capture_id so a replay after an
 * ambiguous failure is idempotent server-side.
 */

import { parseSavedNote } from "./gateways/notes.js";

const DB_NAME = "lab-tracker-upload-queue";
const DB_VERSION = 1;
const STORE = "pending";

const QUICK_CAPTURE_PATH = "/notes/quick-capture";
const UPLOAD_FILE_PATH = "/notes/upload-file";
const TEXT_NOTE_PATH = "/notes";
const MAX_RETRY_ATTEMPTS = 5;
const AUTH_RETRY_STATUSES = new Set([401, 403]);
const PERMANENT_CLIENT_REJECTION_STATUSES = new Set([400, 404, 409, 410, 413, 415, 422]);

function defaultClientCaptureId() {
  if (globalThis.crypto?.randomUUID) {
    return globalThis.crypto.randomUUID();
  }
  return `capture-${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

function openIndexedDb() {
  return new Promise((resolve, reject) => {
    const request = globalThis.indexedDB.open(DB_NAME, DB_VERSION);
    request.onupgradeneeded = () => {
      const db = request.result;
      if (!db.objectStoreNames.contains(STORE)) {
        db.createObjectStore(STORE, { keyPath: "id", autoIncrement: true });
      }
    };
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

function runRequest(request) {
  return new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

function txDone(tx) {
  return new Promise((resolve, reject) => {
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error);
    tx.onabort = () => reject(tx.error || new Error("IndexedDB transaction aborted."));
  });
}

function createIndexedDbStorage() {
  return {
    async add(record) {
      const db = await openIndexedDb();
      try {
        const tx = db.transaction(STORE, "readwrite");
        const store = tx.objectStore(STORE);
        const id = await runRequest(store.add(record));
        await txDone(tx);
        return id;
      } finally {
        db.close();
      }
    },
    async list() {
      const db = await openIndexedDb();
      try {
        const tx = db.transaction(STORE, "readonly");
        return await runRequest(tx.objectStore(STORE).getAll());
      } finally {
        db.close();
      }
    },
    async remove(id) {
      const db = await openIndexedDb();
      try {
        const tx = db.transaction(STORE, "readwrite");
        await runRequest(tx.objectStore(STORE).delete(id));
        await txDone(tx);
      } finally {
        db.close();
      }
    },
    async update(id, patch) {
      const db = await openIndexedDb();
      try {
        const tx = db.transaction(STORE, "readwrite");
        const store = tx.objectStore(STORE);
        const existing = await runRequest(store.get(id));
        if (!existing) {
          return null;
        }
        const next = { ...existing, ...patch, id };
        await runRequest(store.put(next));
        await txDone(tx);
        return next;
      } finally {
        db.close();
      }
    },
  };
}

function createMemoryStorage() {
  const items = new Map();
  let nextId = 1;
  return {
    async add(record) {
      const id = nextId++;
      items.set(id, { ...record, id });
      return id;
    },
    async list() {
      return Array.from(items.values()).sort((a, b) => a.id - b.id);
    },
    async remove(id) {
      items.delete(id);
    },
    async update(id, patch) {
      const existing = items.get(id);
      if (!existing) {
        return null;
      }
      const next = { ...existing, ...patch, id };
      items.set(id, next);
      return next;
    },
  };
}

// A login page or a proxy error can arrive with HTTP 200. Retry under the
// same capture ID until the note API confirms a save (including a replay).
async function confirmedUpload(endpoint, response, item) {
  if (![TEXT_NOTE_PATH, UPLOAD_FILE_PATH, QUICK_CAPTURE_PATH].includes(endpoint)) {
    return true;
  }
  if (!response.headers.get("content-type")?.includes("application/json")) {
    return false;
  }
  if (response.redirected || ![200, 201].includes(response.status)) {
    return false;
  }
  // An unrelated receipt must never erase this device's only copy.
  const envelope = await response.json();
  const note = parseSavedNote(envelope);
  const submitted = item.json || item.fields;
  return envelope.error == null &&
    note.project_id === submitted.project_id &&
    note.client_capture_id === submitted.client_capture_id &&
    (note.created_by_user_id == null || note.created_by_user_id === item.ownerId);
}

function isPermanentClientRejection(status) {
  return PERMANENT_CLIENT_REJECTION_STATUSES.has(status);
}

async function keepQueuedForRetry(adapter, item, { status, now }) {
  const retryCount = Number(item.retryCount || 0) + 1;
  const patch = {
    lastAttemptAt: now(),
    lastStatus: status,
    retryCount,
  };
  if (typeof adapter.update === "function") {
    return (await adapter.update(item.id, patch)) || { ...item, ...patch };
  }
  return { ...item, ...patch };
}

async function keepQueuedForAuth(adapter, item, { status, now }) {
  const patch = {
    lastAttemptAt: now(),
    lastStatus: status,
  };
  if (typeof adapter.update === "function") {
    return (await adapter.update(item.id, patch)) || { ...item, ...patch };
  }
  return { ...item, ...patch };
}

function createUploadQueue({
  storage,
  fetch: fetchImpl = globalThis.fetch,
  now = () => Date.now(),
  createClientCaptureId = defaultClientCaptureId,
} = {}) {
  const adapter = storage || createIndexedDbStorage();
  const listeners = new Set();
  let activeDrain = null;
  let revision = 0;

  // Listeners get the drain's results after a drain (so a page can tell an
  // uploaded job from a dropped one) and nothing after an enqueue.
  function notify(drainResult = undefined) {
    listeners.forEach((listener) => {
      try {
        listener(drainResult);
      } catch {
        // Listener errors should never break the queue itself.
      }
    });
  }

  async function enqueue({
    endpoint,
    file = null,
    fields = {},
    json = null,
    ownerId = "",
    ownerLabel = "",
    filename = "",
    contentType = "",
  }) {
    if (!endpoint) {
      throw new Error("enqueue requires endpoint");
    }
    const isJson = json !== null && json !== undefined;
    if (isJson && (typeof json !== "object" || Array.isArray(json))) {
      throw new Error("enqueue requires json to be an object");
    }
    if (isJson && file) {
      throw new Error("enqueue takes either a file or a json body, not both");
    }
    if (!isJson && !file) {
      throw new Error("enqueue requires a file");
    }
    if (!(isJson ? json.project_id : fields.project_id)) {
      throw new Error(isJson ? "enqueue requires json.project_id" : "enqueue requires fields.project_id");
    }
    const clientCaptureId =
      (isJson ? json.client_capture_id : fields.client_capture_id) || createClientCaptureId();
    // Persist a stable, non-secret OWNER identity and never a bearer credential:
    // a queued job is only ever drained under a live session whose identity
    // matches ownerId. ownerLabel is non-secret UI text for quarantine prompts.
    const record = isJson
      ? {
          endpoint,
          json: { ...json, client_capture_id: clientCaptureId },
          ownerId,
          ownerLabel,
          clientCaptureId,
          enqueuedAt: now(),
        }
      : {
          endpoint,
          file,
          fields: { ...fields, client_capture_id: clientCaptureId },
          filename: filename || file.name || "capture",
          contentType: contentType || file.type || "application/octet-stream",
          ownerId,
          ownerLabel,
          clientCaptureId,
          enqueuedAt: now(),
        };
    const id = await adapter.add(record);
    revision += 1;
    notify();
    return id;
  }

  async function pendingCount() {
    const items = await adapter.list();
    return items.length;
  }

  async function listPending() {
    return adapter.list();
  }

  async function stripLegacyToken(item) {
    // A record from before owner-identity binding may carry a persisted bearer
    // token but no provable owner. Strip the token so it can never be sent, and
    // mark it quarantined for the user to re-capture or re-attach.
    if (typeof adapter.update === "function" && (item.token || !item.quarantined)) {
      return (
        (await adapter.update(item.id, { token: "", quarantined: true })) || {
          ...item,
          token: "",
          quarantined: true,
        }
      );
    }
    return { ...item, token: "", quarantined: true };
  }

  async function drainOnce(run) {
    const { token, ownerId, authEnabled } = run;
    const items = await adapter.list();
    const results = {
      dropped: [],
      uploaded: [],
      stillQueued: [],
      quarantined: [],
      skipped: [],
    };
    for (const item of items) {
      if (run !== activeDrain) break;
      let queuedItem = item;
      // Legacy / ownerless records cannot be attributed to a provable identity:
      // never send them, strip any persisted token, and surface for re-capture.
      if (!queuedItem.ownerId) {
        results.quarantined.push(await stripLegacyToken(queuedItem));
        continue;
      }
      // No active session identity -> nothing may drain. This closes the
      // post-logout path: a blanked token/owner sends no queued job. When the
      // server reports auth disabled there is no bearer token to hold, so the
      // owner identity reported by /auth/me alone authorises the drain.
      if (!ownerId || (authEnabled && !token)) {
        results.stillQueued.push(queuedItem);
        continue;
      }
      // Owner mismatch -> never submit one user's queued job under another's
      // session (no silent misattribution after account switching).
      if (queuedItem.ownerId !== ownerId) {
        results.skipped.push(queuedItem);
        continue;
      }
      // Only ever the live session token — never a value persisted with the job,
      // and never any token when the server reports auth disabled.
      const headers = authEnabled ? { Authorization: `Bearer ${token}` } : {};
      let payload;
      if (queuedItem.json) {
        let json = queuedItem.json;
        if (!json.client_capture_id) {
          const clientCaptureId = queuedItem.clientCaptureId || createClientCaptureId();
          json = { ...json, client_capture_id: clientCaptureId };
          const patch = { json, clientCaptureId };
          if (typeof adapter.update === "function") {
            queuedItem = (await adapter.update(queuedItem.id, patch)) || {
              ...queuedItem,
              ...patch,
            };
          } else {
            queuedItem = { ...queuedItem, ...patch };
          }
        }
        headers["Content-Type"] = "application/json";
        payload = JSON.stringify(json);
      } else {
        payload = new FormData();
        payload.append("file", queuedItem.file, queuedItem.filename);
        let fields = queuedItem.fields || { project_id: queuedItem.projectId };
        if (!fields.client_capture_id) {
          const clientCaptureId = queuedItem.clientCaptureId || createClientCaptureId();
          fields = { ...fields, client_capture_id: clientCaptureId };
          const patch = { fields, clientCaptureId };
          if (typeof adapter.update === "function") {
            queuedItem = (await adapter.update(queuedItem.id, patch)) || {
              ...queuedItem,
              ...patch,
            };
          } else {
            queuedItem = { ...queuedItem, ...patch };
          }
        }
        for (const [key, value] of Object.entries(fields)) {
          if (value === undefined || value === null) {
            continue;
          }
          payload.append(key, value);
        }
      }
      // Filling a legacy capture ID may have yielded to another sign-in.
      if (run !== activeDrain) break;
      const endpoint = queuedItem.endpoint || QUICK_CAPTURE_PATH;
      let response;
      try {
        response = await fetchImpl(endpoint, {
          method: "POST",
          headers,
          body: payload,
        });
        if (response?.ok && !(await confirmedUpload(endpoint, response, queuedItem))) {
          results.stillQueued.push(queuedItem);
          continue;
        }
      } catch {
        results.stillQueued.push(queuedItem);
        continue;
      }
      if (response && response.ok) {
        await adapter.remove(queuedItem.id);
        results.uploaded.push(queuedItem);
      } else if (response && response.status >= 400 && response.status < 500) {
        if (AUTH_RETRY_STATUSES.has(response.status)) {
          const authQueuedItem = await keepQueuedForAuth(adapter, queuedItem, {
            now,
            status: response.status,
          });
          results.stillQueued.push(authQueuedItem);
          continue;
        }
        // Keep retryable timeout/rate-limit failures queued; drop permanent validation failures.
        if (isPermanentClientRejection(response.status)) {
          await adapter.remove(queuedItem.id);
          results.dropped.push({ ...queuedItem, rejectedStatus: response.status });
          continue;
        }
        const retryQueuedItem = await keepQueuedForRetry(adapter, queuedItem, {
          now,
          status: response.status,
        });
        if (retryQueuedItem.retryCount >= MAX_RETRY_ATTEMPTS) {
          await adapter.remove(queuedItem.id);
          results.dropped.push({
            ...retryQueuedItem,
            rejectedStatus: response.status,
            dropReason: "retry_limit",
          });
        } else {
          results.stillQueued.push(retryQueuedItem);
        }
      } else {
        results.stillQueued.push(queuedItem);
      }
    }
    notify(results);
    return results;
  }

  async function drain({ token = "", ownerId = "", authEnabled = true } = {}) {
    if (typeof authEnabled !== "boolean") {
      throw new TypeError(
        `drain requires a boolean authEnabled flag; received ${typeof authEnabled}.`
      );
    }
    // A second request can share the first only for the same live session
    // and queue snapshot. Otherwise let the in-flight upload finish, then
    // read storage again under the latest session.
    const previous = activeDrain;
    if (previous && previous.token === token && previous.ownerId === ownerId &&
        previous.authEnabled === authEnabled && previous.revision === revision) {
      return previous.promise;
    }
    const run = { token, ownerId, authEnabled, revision };
    activeDrain = run;
    const start = () => drainOnce(run);
    run.promise = (previous ? previous.promise.then(start, start) : start()).finally(() => {
      if (activeDrain === run) activeDrain = null;
    });
    return run.promise;
  }

  function subscribe(listener) {
    listeners.add(listener);
    return () => listeners.delete(listener);
  }

  return { enqueue, pendingCount, listPending, drain, subscribe };
}

export {
  AUTH_RETRY_STATUSES,
  MAX_RETRY_ATTEMPTS,
  QUICK_CAPTURE_PATH,
  TEXT_NOTE_PATH,
  UPLOAD_FILE_PATH,
  createIndexedDbStorage,
  createMemoryStorage,
  createUploadQueue,
};
