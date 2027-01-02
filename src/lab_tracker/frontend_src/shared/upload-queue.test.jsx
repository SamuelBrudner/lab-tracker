import { afterEach, describe, expect, it, vi } from "vitest";
import { indexedDB as fakeIndexedDB } from "fake-indexeddb";

import { apiResponse, readFileBytes } from "../test/utils.js";

import {
  MAX_RETRY_ATTEMPTS,
  QUICK_CAPTURE_PATH,
  TEXT_NOTE_PATH,
  UPLOAD_FILE_PATH,
  createIndexedDbStorage,
  createMemoryStorage,
  createUploadQueue,
} from "./upload-queue.js";

const UPLOAD_QUEUE_DB_NAME = "lab-tracker-upload-queue";
const OWNER = "owner-1";
const LIVE_TOKEN = "live-token";

function makeFile(name = "snap.jpg", content = "image-bytes", type = "image/jpeg") {
  return new File([content], name, { type });
}

function savedCapture(_path, { body }) {
  const { project_id, client_capture_id } =
    typeof body === "string" ? JSON.parse(body) : Object.fromEntries(body);
  return apiResponse({ note_id: "saved", project_id, client_capture_id }, 201);
}

// Enqueue an owned job (jobs never carry a token; identity is the owner id).
function enqueueOwned(queue, { fields = { project_id: "proj-a" }, ...rest } = {}) {
  return queue.enqueue({
    endpoint: UPLOAD_FILE_PATH,
    file: makeFile(),
    fields,
    ownerId: OWNER,
    ...rest,
  });
}

// Drain under the matching active session (live token + owner).
function drainAsOwner(queue, token = LIVE_TOKEN) {
  return queue.drain({ token, ownerId: OWNER });
}

function deleteDatabase(name) {
  return new Promise((resolve, reject) => {
    const request = fakeIndexedDB.deleteDatabase(name);
    request.onsuccess = () => resolve();
    request.onerror = () => reject(request.error);
    request.onblocked = () => reject(new Error(`Timed out deleting ${name}`));
  });
}

async function useFakeIndexedDb(name) {
  vi.stubGlobal("indexedDB", fakeIndexedDB);
  await deleteDatabase(name);
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("createUploadQueue", () => {
  it("enqueues a multipart payload and reports pending count", async () => {
    const storage = createMemoryStorage();
    let nextCaptureId = 1;
    const queue = createUploadQueue({
      storage,
      fetch: vi.fn(),
      createClientCaptureId: () => `capture-${nextCaptureId++}`,
    });

    await enqueueOwned(queue, { file: makeFile() });
    await enqueueOwned(queue, { file: makeFile("two.jpg") });

    expect(await queue.pendingCount()).toBe(2);
    const pending = await queue.listPending();
    expect(pending.map((item) => item.filename)).toEqual(["snap.jpg", "two.jpg"]);
    expect(pending.map((item) => item.fields.client_capture_id)).toEqual([
      "capture-1",
      "capture-2",
    ]);
  });

  it("stores an owner identity but never a bearer token", async () => {
    const storage = createMemoryStorage();
    const queue = createUploadQueue({ storage, fetch: vi.fn() });

    await enqueueOwned(queue);
    const [record] = await queue.listPending();
    expect(record.ownerId).toBe(OWNER);
    expect(record.token).toBeUndefined();
  });

  it("requires endpoint, file, and project_id field", async () => {
    const queue = createUploadQueue({ storage: createMemoryStorage(), fetch: vi.fn() });
    await expect(
      queue.enqueue({ endpoint: "", file: makeFile(), fields: { project_id: "p" } })
    ).rejects.toThrow(/endpoint/);
    await expect(
      queue.enqueue({ endpoint: UPLOAD_FILE_PATH, file: null, fields: { project_id: "p" } })
    ).rejects.toThrow(/file/);
    await expect(
      queue.enqueue({ endpoint: UPLOAD_FILE_PATH, file: makeFile(), fields: {} })
    ).rejects.toThrow(/project_id/);
  });

  it("validates a JSON job: an object body with a project id, and never a file as well", async () => {
    const queue = createUploadQueue({ storage: createMemoryStorage(), fetch: vi.fn() });
    await expect(
      queue.enqueue({ endpoint: TEXT_NOTE_PATH, json: { raw_content: "x" }, ownerId: OWNER })
    ).rejects.toThrow(/json\.project_id/);
    await expect(
      queue.enqueue({ endpoint: TEXT_NOTE_PATH, json: ["nope"], ownerId: OWNER })
    ).rejects.toThrow(/object/);
    await expect(
      queue.enqueue({
        endpoint: TEXT_NOTE_PATH,
        json: { project_id: "p" },
        file: makeFile(),
        ownerId: OWNER,
      })
    ).rejects.toThrow(/either a file or a json body/);
  });

  it("queues a JSON text capture and replays it as a JSON POST under the live token", async () => {
    const storage = createMemoryStorage();
    const fetchImpl = vi.fn(savedCapture);
    const queue = createUploadQueue({
      storage,
      fetch: fetchImpl,
      createClientCaptureId: () => "capture-text",
    });

    await queue.enqueue({
      endpoint: TEXT_NOTE_PATH,
      json: {
        project_id: "proj-a",
        raw_content: "Fly 12 climbed the gradient",
        targets: [{ entity_type: "question", entity_id: "q-1" }],
        metadata: { capture_kind: "text" },
      },
      ownerId: OWNER,
    });
    expect(await queue.pendingCount()).toBe(1);
    const [record] = await queue.listPending();
    expect(record.file).toBeUndefined();
    expect(record.json.client_capture_id).toBe("capture-text");

    const result = await drainAsOwner(queue, "tok-1");
    expect(result.uploaded).toHaveLength(1);
    expect(await queue.pendingCount()).toBe(0);

    const [path, init] = fetchImpl.mock.calls[0];
    expect(path).toBe(TEXT_NOTE_PATH);
    expect(init.method).toBe("POST");
    expect(init.headers).toEqual({
      Authorization: "Bearer tok-1",
      "Content-Type": "application/json",
    });
    expect(JSON.parse(init.body)).toEqual({
      project_id: "proj-a",
      raw_content: "Fly 12 climbed the gradient",
      targets: [{ entity_type: "question", entity_id: "q-1" }],
      metadata: { capture_kind: "text" },
      client_capture_id: "capture-text",
    });
  });

  it("keeps a JSON job queued when the network fails and drops it on a permanent rejection", async () => {
    const storage = createMemoryStorage();
    const fetchImpl = vi
      .fn()
      .mockRejectedValueOnce(new TypeError("offline"))
      .mockResolvedValueOnce({ ok: false, status: 422 });
    const queue = createUploadQueue({ storage, fetch: fetchImpl });
    await queue.enqueue({
      endpoint: TEXT_NOTE_PATH,
      json: { project_id: "proj-a", raw_content: "later" },
      ownerId: OWNER,
    });

    const offline = await drainAsOwner(queue);
    expect(offline.stillQueued).toHaveLength(1);
    expect(await queue.pendingCount()).toBe(1);

    const rejected = await drainAsOwner(queue);
    expect(rejected.dropped).toHaveLength(1);
    expect(rejected.dropped[0].rejectedStatus).toBe(422);
    expect(await queue.pendingCount()).toBe(0);
  });

  it("uploads queued items on drain and forwards all fields", async () => {
    const storage = createMemoryStorage();
    const fetchImpl = vi.fn(savedCapture);
    const queue = createUploadQueue({
      storage,
      fetch: fetchImpl,
      createClientCaptureId: () => "capture-forward",
    });

    const image = new Uint8Array([0, 255, 65, 128, 44]);
    await enqueueOwned(queue, {
      file: makeFile("original.jpg", image),
      fields: {
        project_id: "proj-a",
        metadata: JSON.stringify({ source: "camera" }),
        targets: JSON.stringify([{ entity_type: "question", entity_id: "q-1" }]),
      },
    });

    const result = await drainAsOwner(queue, "tok-1");
    expect(result.uploaded).toHaveLength(1);
    expect(result.stillQueued).toHaveLength(0);
    expect(await queue.pendingCount()).toBe(0);

    const [path, init] = fetchImpl.mock.calls[0];
    expect(path).toBe(UPLOAD_FILE_PATH);
    expect(init.method).toBe("POST");
    expect(init.headers.Authorization).toBe("Bearer tok-1");
    const body = init.body;
    expect(body.get("project_id")).toBe("proj-a");
    expect(body.get("client_capture_id")).toBe("capture-forward");
    expect(body.get("metadata")).toBe(JSON.stringify({ source: "camera" }));
    expect(body.get("targets")).toBe(JSON.stringify([{ entity_type: "question", entity_id: "q-1" }]));
    const file = body.get("file");
    expect(file.name).toBe("original.jpg");
    expect(file.type).toBe("image/jpeg");
    const bytes = await readFileBytes(file);
    expect(bytes).toEqual(image);
  });

  it("replays the composed captured_at instead of the drain time", async () => {
    const composedAt = "2023-11-14T22:13:20.000Z";
    const drainedAt = Date.parse("2023-11-15T09:00:00.000Z");
    const storage = createMemoryStorage();
    const fetchImpl = vi.fn(savedCapture);
    const queue = createUploadQueue({ storage, fetch: fetchImpl, now: () => drainedAt });

    await enqueueOwned(queue, {
      fields: { project_id: "proj-a", metadata: JSON.stringify({ captured_at: composedAt }) },
    });
    await queue.enqueue({
      endpoint: TEXT_NOTE_PATH,
      json: { project_id: "proj-a", raw_content: "later", metadata: { captured_at: composedAt } },
      ownerId: OWNER,
    });
    const result = await drainAsOwner(queue);

    expect(result.uploaded).toHaveLength(2);
    const [, multipartInit] = fetchImpl.mock.calls[0];
    expect(JSON.parse(multipartInit.body.get("metadata")).captured_at).toBe(composedAt);
    const [, jsonInit] = fetchImpl.mock.calls[1];
    expect(JSON.parse(jsonInit.body).metadata.captured_at).toBe(composedAt);
  });

  it("uses only the live drain token, never a value stored with the job", async () => {
    const storage = createMemoryStorage();
    const fetchImpl = vi.fn(savedCapture);
    const queue = createUploadQueue({ storage, fetch: fetchImpl });

    await enqueueOwned(queue);
    await drainAsOwner(queue, "fresh-token");

    expect(fetchImpl.mock.calls[0][1].headers.Authorization).toBe("Bearer fresh-token");
  });

  it("backfills a missing client capture id for an owned record before retry", async () => {
    const storage = createMemoryStorage();
    const fetchImpl = vi
      .fn()
      .mockRejectedValueOnce(new Error("offline"))
      .mockImplementationOnce(savedCapture);
    const queue = createUploadQueue({
      storage,
      fetch: fetchImpl,
      createClientCaptureId: () => "backfilled-capture-id",
    });
    await storage.add({
      endpoint: UPLOAD_FILE_PATH,
      file: makeFile(),
      fields: { project_id: "proj-a" },
      filename: "snap.jpg",
      contentType: "image/jpeg",
      ownerId: OWNER,
      enqueuedAt: 123,
    });

    const failed = await drainAsOwner(queue);
    expect(failed.stillQueued).toHaveLength(1);
    expect(failed.stillQueued[0].fields.client_capture_id).toBe("backfilled-capture-id");
    expect((await queue.listPending())[0].fields.client_capture_id).toBe(
      "backfilled-capture-id"
    );

    await drainAsOwner(queue);
    const secondBody = fetchImpl.mock.calls[1][1].body;
    expect(secondBody.get("client_capture_id")).toBe("backfilled-capture-id");
    expect(await queue.pendingCount()).toBe(0);
  });

  it.each([QUICK_CAPTURE_PATH, UPLOAD_FILE_PATH])(
    "keeps a file for retry when %s returns JSON without a note ID",
    async (endpoint) => {
      let confirmed = false;
      const received = [];
      const queue = createUploadQueue({
        storage: createMemoryStorage(),
        fetch: async (_path, { body }) => {
          received.push(body.get("client_capture_id"));
          return confirmed ? savedCapture(_path, { body }) : apiResponse({}, 200);
        },
      });
      await enqueueOwned(queue, { endpoint });
      expect((await drainAsOwner(queue)).uploaded).toHaveLength(0);
      expect(await queue.pendingCount()).toBe(1);

      confirmed = true;
      expect((await drainAsOwner(queue)).uploaded).toHaveLength(1);
      expect(await queue.pendingCount()).toBe(0);
      expect(received[0]).toBeTruthy();
      expect(received).toEqual([received[0], received[0]]);
    }
  );

  it.each([
    ["a different project", { project_id: "proj-b" }],
    ["a different owner", { created_by_user_id: "someone-else" }],
    ["a different capture", { client_capture_id: "other" }],
    ["a missing capture ID", { client_capture_id: null }],
    ["a missing project", { project_id: null }],
    ["a pending response", {}, 202],
    ["a partial response", {}, 206],
  ])("keeps the original photo through %s and accepts its later replay", async (_, patch, status = 201) => {
    const received = [];
    const queue = createUploadQueue({
      storage: createMemoryStorage(),
      fetch: async (_path, { body }) => {
        const file = body.get("file");
        received.push({
          client_capture_id: body.get("client_capture_id"),
          project_id: body.get("project_id"),
          bytes: await readFileBytes(file),
        });
        const saved = { note_id: "saved", project_id: "proj-a", client_capture_id: "photo-1" };
        return received.length === 1
          ? apiResponse({ ...saved, ...patch }, status)
          : apiResponse(saved, 200);
      },
    });
    const file = makeFile();
    await enqueueOwned(queue, {
      file, fields: { project_id: "proj-a", client_capture_id: "photo-1" },
    });
    expect((await drainAsOwner(queue)).uploaded).toHaveLength(0);
    expect(await queue.pendingCount()).toBe(1);
    expect((await drainAsOwner(queue)).uploaded).toHaveLength(1);
    expect(await queue.pendingCount()).toBe(0);
    const original = {
      bytes: await readFileBytes(file), client_capture_id: "photo-1", project_id: "proj-a",
    };
    expect(received).toEqual([original, original]);
  });

  it("stops starting uploads for the old account and resumes the new owner's queue", async () => {
    const pending = Promise.withResolvers();
    const started = Promise.withResolvers();
    const delivered = [];
    const queue = createUploadQueue({
      storage: createMemoryStorage(),
      fetch: async (_path, { body, headers }) => {
        const note = JSON.parse(body);
        delivered.push([headers.Authorization, note.raw_content]);
        if (delivered.length === 1) {
          started.resolve();
          await pending.promise;
        }
        return apiResponse({ ...note, note_id: "note-" + delivered.length }, 201);
      },
    });
    for (const [ownerId, text] of [[OWNER, "First"], [OWNER, "Second"], ["jo", "Jo's note"]]) {
      await queue.enqueue({
        ownerId, endpoint: TEXT_NOTE_PATH, json: { project_id: "proj-a", raw_content: text },
      });
    }
    const first = drainAsOwner(queue, "first");
    await started.promise;
    const second = queue.drain({ token: "new", ownerId: "jo" });
    pending.resolve();
    await first;
    expect((await second).uploaded.map(item => item.json.raw_content)).toEqual(["Jo's note"]);
    expect(delivered).toEqual([["Bearer first", "First"], ["Bearer new", "Jo's note"]]);
    expect(await queue.pendingCount()).toBe(1);
    await drainAsOwner(queue, "returning");
    expect(delivered.at(-1)).toEqual(["Bearer returning", "Second"]);
    expect(await queue.pendingCount()).toBe(0);
  });

  it("delivers a capture queued during an earlier upload when asked to retry", async () => {
    const started = Promise.withResolvers();
    const pending = Promise.withResolvers();
    const delivered = [];
    const queue = createUploadQueue({
      storage: createMemoryStorage(),
      fetch: async (_path, { body }) => {
        const note = JSON.parse(body);
        delivered.push(note.raw_content);
        started.resolve();
        await pending.promise;
        return apiResponse({ ...note, note_id: "note-" + delivered.length }, 201);
      },
    });
    const add = raw_content => queue.enqueue({
      ownerId: OWNER, endpoint: TEXT_NOTE_PATH, json: { project_id: "proj-a", raw_content },
    });
    await add("First");
    const first = drainAsOwner(queue);
    await started.promise;
    await add("Later");
    const second = drainAsOwner(queue);
    pending.resolve();
    await Promise.all([first, second]);
    expect(delivered).toEqual(["First", "Later"]);
    expect(await queue.pendingCount()).toBe(0);
  });

  it("routes each item to its own endpoint", async () => {
    const storage = createMemoryStorage();
    const fetchImpl = vi.fn(savedCapture);
    const queue = createUploadQueue({ storage, fetch: fetchImpl });

    await enqueueOwned(queue, { endpoint: UPLOAD_FILE_PATH, file: makeFile("full.jpg") });
    await enqueueOwned(queue, {
      endpoint: QUICK_CAPTURE_PATH,
      file: makeFile("share.jpg"),
      fields: { project_id: "proj-b" },
    });

    await drainAsOwner(queue);
    const paths = fetchImpl.mock.calls.map(([url]) => url);
    expect(paths).toEqual([UPLOAD_FILE_PATH, QUICK_CAPTURE_PATH]);
  });

  it("keeps items queued when the network fails", async () => {
    const storage = createMemoryStorage();
    const fetchImpl = vi.fn(async () => {
      throw new Error("offline");
    });
    const queue = createUploadQueue({ storage, fetch: fetchImpl });

    await enqueueOwned(queue);
    const result = await drainAsOwner(queue);
    expect(result.uploaded).toHaveLength(0);
    expect(result.stillQueued).toHaveLength(1);
    expect(await queue.pendingCount()).toBe(1);
  });

  it("drops items the server rejects with a permanent 4xx response", async () => {
    const storage = createMemoryStorage();
    const fetchImpl = vi.fn(async () => ({ ok: false, status: 422 }));
    const queue = createUploadQueue({ storage, fetch: fetchImpl });

    await enqueueOwned(queue);
    const result = await drainAsOwner(queue);
    expect(result.dropped).toHaveLength(1);
    expect(result.dropped[0].rejectedStatus).toBe(422);
    expect(await queue.pendingCount()).toBe(0);
  });

  it.each([401, 403])("keeps auth %i responses queued without burning retries", async (status) => {
    const storage = createMemoryStorage();
    const fetchImpl = vi.fn(async () => ({ ok: false, status }));
    const queue = createUploadQueue({ storage, fetch: fetchImpl, now: () => 1234 });

    await enqueueOwned(queue);
    const result = await drainAsOwner(queue);
    expect(result.dropped).toHaveLength(0);
    expect(result.stillQueued).toHaveLength(1);
    expect(result.stillQueued[0].lastStatus).toBe(status);
    expect(result.stillQueued[0].retryCount).toBeUndefined();
    expect(await queue.pendingCount()).toBe(1);
  });

  it.each([408, 429])("keeps retryable %i responses queued with a retry cap", async (status) => {
    const storage = createMemoryStorage();
    const fetchImpl = vi.fn(async () => ({ ok: false, status }));
    const queue = createUploadQueue({ storage, fetch: fetchImpl, now: () => 1234 });

    await enqueueOwned(queue);
    const result = await drainAsOwner(queue);
    expect(result.dropped).toHaveLength(0);
    expect(result.stillQueued).toHaveLength(1);
    expect(result.stillQueued[0].lastStatus).toBe(status);
    expect(result.stillQueued[0].retryCount).toBe(1);
    expect(await queue.pendingCount()).toBe(1);
  });

  it("does not drop auth failures after repeated drains", async () => {
    const storage = createMemoryStorage();
    const fetchImpl = vi.fn(async () => ({ ok: false, status: 401 }));
    const queue = createUploadQueue({ storage, fetch: fetchImpl });

    await enqueueOwned(queue);

    let result = null;
    for (let attempt = 0; attempt < MAX_RETRY_ATTEMPTS + 2; attempt += 1) {
      result = await drainAsOwner(queue);
    }

    expect(result.dropped).toHaveLength(0);
    expect(result.stillQueued).toHaveLength(1);
    expect(await queue.pendingCount()).toBe(1);
  });

  it("drops retryable rejections only after the retry cap", async () => {
    const storage = createMemoryStorage();
    const fetchImpl = vi.fn(async () => ({ ok: false, status: 429 }));
    const queue = createUploadQueue({ storage, fetch: fetchImpl });

    await enqueueOwned(queue);

    let result = null;
    for (let attempt = 0; attempt < MAX_RETRY_ATTEMPTS; attempt += 1) {
      result = await drainAsOwner(queue);
    }

    expect(result.dropped).toHaveLength(1);
    expect(result.dropped[0].dropReason).toBe("retry_limit");
    expect(result.dropped[0].retryCount).toBe(MAX_RETRY_ATTEMPTS);
    expect(await queue.pendingCount()).toBe(0);
  });

  it("retains items on 5xx so they can retry later", async () => {
    const storage = createMemoryStorage();
    const fetchImpl = vi.fn(async () => ({ ok: false, status: 503 }));
    const queue = createUploadQueue({ storage, fetch: fetchImpl });

    await enqueueOwned(queue);
    const result = await drainAsOwner(queue);
    expect(result.stillQueued).toHaveLength(1);
    expect(await queue.pendingCount()).toBe(1);
  });

  // --- Identity gating (lab-tracker-4w2x.1) ---------------------------------

  it("does not drain any job without an active session (post-logout path)", async () => {
    const storage = createMemoryStorage();
    const fetchImpl = vi.fn(savedCapture);
    const queue = createUploadQueue({ storage, fetch: fetchImpl });

    await enqueueOwned(queue);
    // No live token/owner: logout blanked the session.
    const result = await queue.drain({ token: "", ownerId: "" });

    expect(fetchImpl).not.toHaveBeenCalled();
    expect(result.uploaded).toHaveLength(0);
    expect(result.stillQueued).toHaveLength(1);
    expect(await queue.pendingCount()).toBe(1);
  });

  it("drains owned jobs with no Authorization header when the server reports auth disabled", async () => {
    const storage = createMemoryStorage();
    const fetchImpl = vi.fn(savedCapture);
    const queue = createUploadQueue({ storage, fetch: fetchImpl });

    await enqueueOwned(queue);
    // Auth-disabled mode: useAuthSession keeps token "" while /auth/me reports
    // the local user, so the owner identity alone authorises the drain.
    const result = await queue.drain({ token: "", ownerId: OWNER, authEnabled: false });

    expect(fetchImpl).toHaveBeenCalledTimes(1);
    expect(fetchImpl.mock.calls[0][1].headers).toEqual({});
    expect(result.uploaded).toHaveLength(1);
    expect(result.stillQueued).toHaveLength(0);
    expect(await queue.pendingCount()).toBe(0);
  });

  it("never sends a token when auth is disabled, even if one is supplied", async () => {
    const storage = createMemoryStorage();
    const fetchImpl = vi.fn(savedCapture);
    const queue = createUploadQueue({ storage, fetch: fetchImpl });

    await enqueueOwned(queue);
    await queue.drain({ token: "stale-token", ownerId: OWNER, authEnabled: false });

    expect(fetchImpl.mock.calls[0][1].headers).toEqual({});
  });

  it("keeps owner gating when auth is disabled", async () => {
    const storage = createMemoryStorage();
    const fetchImpl = vi.fn(savedCapture);
    const queue = createUploadQueue({ storage, fetch: fetchImpl });

    await enqueueOwned(queue);
    const noOwner = await queue.drain({ token: "", ownerId: "", authEnabled: false });
    const otherOwner = await queue.drain({ token: "", ownerId: "owner-2", authEnabled: false });

    expect(fetchImpl).not.toHaveBeenCalled();
    expect(noOwner.stillQueued).toHaveLength(1);
    expect(otherOwner.skipped).toHaveLength(1);
    expect(await queue.pendingCount()).toBe(1);
  });

  it("still requires a live token when auth is enabled", async () => {
    const storage = createMemoryStorage();
    const fetchImpl = vi.fn(savedCapture);
    const queue = createUploadQueue({ storage, fetch: fetchImpl });

    await enqueueOwned(queue);
    const explicit = await queue.drain({ token: "", ownerId: OWNER, authEnabled: true });
    const implicit = await queue.drain({ token: "", ownerId: OWNER });

    expect(fetchImpl).not.toHaveBeenCalled();
    expect(explicit.stillQueued).toHaveLength(1);
    expect(implicit.stillQueued).toHaveLength(1);
  });

  it("rejects a non-boolean authEnabled flag instead of guessing the auth mode", async () => {
    const queue = createUploadQueue({ storage: createMemoryStorage(), fetch: vi.fn() });

    await expect(
      queue.drain({ token: "", ownerId: OWNER, authEnabled: "false" })
    ).rejects.toThrow(/authEnabled/);
  });

  it("skips a job whose owner does not match the active session (account switch)", async () => {
    const storage = createMemoryStorage();
    const fetchImpl = vi.fn(savedCapture);
    const queue = createUploadQueue({ storage, fetch: fetchImpl });

    await enqueueOwned(queue); // owned by OWNER
    // A different user (B) is signed in with a live token.
    const result = await queue.drain({ token: "user-b-token", ownerId: "owner-2" });

    expect(fetchImpl).not.toHaveBeenCalled();
    expect(result.skipped).toHaveLength(1);
    expect(result.uploaded).toHaveLength(0);
    expect(await queue.pendingCount()).toBe(1);

    // The original owner returning resumes their own job.
    const resumed = await drainAsOwner(queue);
    expect(resumed.uploaded).toHaveLength(1);
    expect(fetchImpl).toHaveBeenCalledTimes(1);
    expect(await queue.pendingCount()).toBe(0);
  });

  it("quarantines a legacy token-bearing job and strips its token, never sending it", async () => {
    const storage = createMemoryStorage();
    const fetchImpl = vi.fn(savedCapture);
    const queue = createUploadQueue({ storage, fetch: fetchImpl });
    // A record from before owner binding: has a token, no ownerId.
    await storage.add({
      endpoint: UPLOAD_FILE_PATH,
      file: makeFile(),
      fields: { project_id: "proj-a", client_capture_id: "legacy" },
      filename: "snap.jpg",
      contentType: "image/jpeg",
      token: "legacy-token",
      enqueuedAt: 1,
    });

    const result = await drainAsOwner(queue);

    expect(fetchImpl).not.toHaveBeenCalled();
    expect(result.quarantined).toHaveLength(1);
    expect(result.uploaded).toHaveLength(0);
    // The persisted token is stripped and the record is marked quarantined.
    const [record] = await queue.listPending();
    expect(record.token).toBe("");
    expect(record.quarantined).toBe(true);
  });

  it("notifies subscribers on enqueue and drain", async () => {
    const storage = createMemoryStorage();
    const fetchImpl = vi.fn(savedCapture);
    const queue = createUploadQueue({ storage, fetch: fetchImpl });

    const listener = vi.fn();
    const unsubscribe = queue.subscribe(listener);

    await enqueueOwned(queue);
    expect(listener).toHaveBeenCalledTimes(1);
    expect(listener).toHaveBeenLastCalledWith(undefined);

    const results = await drainAsOwner(queue);
    expect(listener).toHaveBeenCalledTimes(2);
    // A drain hands listeners its results, so a page can tell uploaded from dropped.
    expect(listener).toHaveBeenLastCalledWith(results);
    expect(results.uploaded).toHaveLength(1);

    unsubscribe();
    await enqueueOwned(queue);
    expect(listener).toHaveBeenCalledTimes(2);
  });

  it("serializes overlapping drains", async () => {
    const storage = createMemoryStorage();
    let resolveFetch = null;
    const fetchImpl = vi.fn(
      () =>
        new Promise((resolve) => {
          resolveFetch = resolve;
        })
    );
    const queue = createUploadQueue({ storage, fetch: fetchImpl });

    await enqueueOwned(queue);

    const firstDrain = drainAsOwner(queue);
    const secondDrain = drainAsOwner(queue);
    for (let tick = 0; tick < 5 && fetchImpl.mock.calls.length === 0; tick += 1) {
      await Promise.resolve();
    }
    expect(fetchImpl).toHaveBeenCalledTimes(1);

    resolveFetch(savedCapture(...fetchImpl.mock.calls[0]));
    const [firstResult, secondResult] = await Promise.all([firstDrain, secondDrain]);

    expect(firstResult.uploaded).toHaveLength(1);
    expect(secondResult.uploaded).toHaveLength(1);
    expect(await queue.pendingCount()).toBe(0);
  });

  it("waits for IndexedDB transaction completion when adding records", async () => {
    let activeTx = null;
    const fakeDb = {
      close: vi.fn(),
      objectStoreNames: {
        contains: () => true,
      },
      transaction: vi.fn(() => {
        activeTx = {
          error: null,
          objectStore: () => ({
            add: () => {
              const request = { result: 42 };
              queueMicrotask(() => request.onsuccess?.());
              return request;
            },
          }),
        };
        return activeTx;
      }),
    };
    vi.stubGlobal("indexedDB", {
      open: vi.fn(() => {
        const request = { result: fakeDb };
        queueMicrotask(() => request.onsuccess?.());
        return request;
      }),
    });

    const storage = createIndexedDbStorage();
    let settled = false;
    const addPromise = storage
      .add({
        endpoint: UPLOAD_FILE_PATH,
        fields: { project_id: "proj-a" },
        file: makeFile(),
      })
      .then((id) => {
        settled = true;
        return id;
      });

    for (let tick = 0; tick < 5 && typeof activeTx?.oncomplete !== "function"; tick += 1) {
      await Promise.resolve();
    }
    expect(settled).toBe(false);
    expect(typeof activeTx.oncomplete).toBe("function");

    activeTx.oncomplete();

    await expect(addPromise).resolves.toBe(42);
    expect(fakeDb.close).toHaveBeenCalled();
  });

  it("stores, updates, lists, and removes records through the IndexedDB adapter", async () => {
    await useFakeIndexedDb(UPLOAD_QUEUE_DB_NAME);
    const storage = createIndexedDbStorage();
    const file = makeFile("real-idb.jpg", "real bytes");

    const id = await storage.add({
      endpoint: UPLOAD_FILE_PATH,
      fields: { project_id: "proj-a", note: "from-real-idb" },
      file,
      filename: file.name,
      contentType: file.type,
      ownerId: OWNER,
    });

    expect(id).toBe(1);
    expect(await storage.list()).toMatchObject([
      {
        id,
        endpoint: UPLOAD_FILE_PATH,
        fields: { project_id: "proj-a", note: "from-real-idb" },
        filename: "real-idb.jpg",
        contentType: "image/jpeg",
        ownerId: OWNER,
      },
    ]);

    const updated = await storage.update(id, {
      retryCount: 2,
      lastStatus: 429,
    });

    expect(updated).toMatchObject({
      id,
      retryCount: 2,
      lastStatus: 429,
    });
    expect(await storage.list()).toHaveLength(1);

    await storage.remove(id);
    expect(await storage.list()).toEqual([]);
  });
});
