import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { apiFetch, apiListRequest, apiRequest, apiTextRequest } from "./api.js";
import demoCaptureSetup from "./static-demo-capture-setup.json";
import { isStaticDemoEnabled } from "./static-demo-api.js";
import { getCurrentUser } from "./gateways/auth.js";
import { captureSetupTips } from "../features/graph-drafts/capture-setup.js";
import { apiResponse, installFetchMock } from "../test/utils.js";

describe("static demo detection", () => {
  it.each(["?demo=1", "?demo=true"])(
    "ignores %s on a real deployment and keeps talking to the API",
    async (search) => {
      // A crafted link must not swap a live instance to fixture data and a
      // fake signed-in session; only the demo build's explicit flag does.
      window.history.replaceState({}, "", `/app/graph${search}`);
      installFetchMock([{ match: "/auth/me", response: apiResponse({ username: "real.user" }) }]);

      expect(isStaticDemoEnabled()).toBe(false);
      expect((await apiFetch("/auth/me")).data.username).toBe("real.user");
    }
  );

  it("is enabled by the demo build's explicit flag", () => {
    globalThis.__LAB_TRACKER_STATIC_DEMO__ = true;
    try {
      expect(isStaticDemoEnabled()).toBe(true);
    } finally {
      delete globalThis.__LAB_TRACKER_STATIC_DEMO__;
    }
  });
});

describe("static demo API", () => {
  beforeEach(() => {
    globalThis.__LAB_TRACKER_STATIC_DEMO__ = true;
  });

  afterEach(() => {
    delete globalThis.__LAB_TRACKER_STATIC_DEMO__;
  });

  it("serves a read-only authenticated demo session", async () => {
    const auth = await apiFetch("/auth/me");

    expect(auth.meta.auth_enabled).toBe(true);
    expect(auth.meta.demo).toBe(true);
    expect(auth.data.username).toBe("demo.viewer");
    expect(auth.data.role).toBe("viewer");
    const session = await getCurrentUser();
    expect(session.authEnabled).toBe(true);
    expect(session.user.created_at).toBe("2026-06-05T09:53:58.181415Z");
  });

  it("lists seeded project records with FastAPI-style pagination metadata", async () => {
    const { data, meta } = await apiListRequest("/projects?limit=200");

    expect(meta.total).toBe(1);
    expect(data[0].name).toBe("Antennal-lobe gain control");
  });

  it("filters seeded records and returns graph payloads", async () => {
    const questions = await apiListRequest(
      "/questions?project_id=2a32290d-5977-4e1a-9639-23210d3d4f1e&status=active&limit=200"
    );
    const graph = await apiRequest(
      "/projects/2a32290d-5977-4e1a-9639-23210d3d4f1e/graph?view=questions"
    );
    const mermaid = await apiTextRequest(
      "/projects/2a32290d-5977-4e1a-9639-23210d3d4f1e/graph/mermaid?view=questions"
    );

    expect(questions.data).toHaveLength(4);
    expect(graph.nodes.every((node) => node.entity_type === "question")).toBe(true);
    expect(mermaid).toContain("graph LR");
  });

  it("labels the dataset node with its manifest name, not the commit hash", async () => {
    const graph = await apiRequest(
      "/projects/2a32290d-5977-4e1a-9639-23210d3d4f1e/graph?view=evidence"
    );
    const dataset = graph.nodes.find((node) => node.entity_type === "dataset");
    expect(dataset).toBeTruthy();
    expect(dataset.label).toBe("2025_12_10_Rig2_session001.nwb");
    // ...and the commit hash stays available on the node detail.
    expect(dataset.detail).toContain("f2eabaa");
  });

  it("serves a seeded narrative review without exposing a write path", async () => {
    const { data: batches, meta } = await apiListRequest("/batches?limit=5");
    const draft = await apiRequest(`/graph-drafts/${batches[0].change_set_id}`);

    expect(meta.total).toBe(1);
    expect(draft.status).toBe("ready");
    expect(draft.summary).toContain("one result and one interpretation");
    expect(draft.operations).toHaveLength(2);
    expect(draft.operations[0].source_refs[0].quote).toContain("0.6x gain");
    expect(draft.context_packet.capture_setup).toEqual(demoCaptureSetup);
    // One capture-setup tip, so the review's "Help future captures" block shows.
    expect(captureSetupTips(draft)).toEqual([
      expect.objectContaining({
        appPath: "/app",
        explanationSource: "model",
        noteIds: [draft.source_note_ids[0]],
        title: "Have a session open when you dictate",
      }),
    ]);
  });

  it("opens every capture the seeded draft and its capture-setup tip cite", async () => {
    const { data: batches } = await apiListRequest("/batches?limit=5");
    const draft = await apiRequest(`/graph-drafts/${batches[0].change_set_id}`);
    const cited = new Set([
      ...draft.source_note_ids,
      ...captureSetupTips(draft).flatMap((tip) => tip.noteIds),
    ]);

    for (const noteId of cited) {
      const note = await apiRequest(`/notes/${noteId}`);
      expect(note.note_id).toBe(noteId);
      expect(note.status).toBe("staged");
    }
    // The tip says this memo reached no session, so the record must agree.
    const [memoId] = captureSetupTips(draft)[0].noteIds;
    const memo = await apiRequest(`/notes/${memoId}`);
    expect(memo.targets).toEqual([]);
    expect(memo.metadata).toMatchObject({
      capture_channel: "shortcut",
      capture_session_resolution: "none_active",
    });
    expect(memo.raw_content).toContain("0.6x gain");
  });

  it("serves read-only member orientation and an empty owner queue", async () => {
    const projectId = "2a32290d-5977-4e1a-9639-23210d3d4f1e";
    const orientation = await apiRequest(`/projects/${projectId}/member-onboarding`);
    const queue = await apiListRequest(
      `/projects/${projectId}/member-onboarding/owner-queue?limit=50&offset=0`
    );

    expect(orientation).toMatchObject({
      capabilities: {
        can_align: false,
        can_capture: false,
        can_create_checkpoint: false,
        can_read: true,
      },
      project_id: projectId,
      role: "viewer",
      state: "not_started",
    });
    expect(queue.data).toEqual([]);
    expect(queue.meta.total).toBe(0);
  });

  it("rejects writes so the public demo is safe to click through", async () => {
    await expect(
      apiRequest("/projects", {
        body: { name: "Should not persist" },
        method: "POST",
      })
    ).rejects.toThrow("hosted demo is read-only");
  });
});
