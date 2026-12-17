import * as React from "react";
import { act, render, screen } from "@testing-library/react";
import { vi } from "vitest";

import { GraphDraftDetailCard } from "../features/graph-drafts.jsx";
import { draftReviewPanels } from "./background.js";
import { apiResponse, installFetchMock } from "./utils.js";

export function draftFixture(overrides = {}) {
  const changeSetId = overrides.change_set_id ?? "22222222-2222-4222-8222-222222222222";
  return {
    change_set_id: changeSetId,
    clarification_requests: ["Confirm the control cohort"],
    context_packet: {},
    created_at: "2026-07-15T20:00:00Z",
    draft_mode: "graph_batch",
    model: "gpt-5.4-mini",
    operations: [
      {
        change_set_id: changeSetId,
        confidence: 0.82,
        entity_type: "question",
        operation_id: "33333333-3333-4333-8333-333333333333",
        op: "create",
        payload: { text: "Does sleep change courtship behavior?" },
        rationale: "The capture states this as the next comparison.",
        semantic_type: "suggest_new_question",
        source_refs: [],
        status: "proposed",
      },
    ],
    project_id: "project-1",
    provider: "openai",
    source_note_id: "11111111-1111-4111-8111-111111111111",
    status: "ready",
    summary: "One new question was drafted from today's captures.",
    uncertain_fields: ["Exact sleep-deprivation window"],
    updated_at: "2026-07-15T20:00:00Z",
    ...overrides,
  };
}

export function draftCard(changeSetId, props = {}) {
  return (
    <GraphDraftDetailCard
      token="token-1"
      changeSetId={changeSetId}
      navigate={vi.fn()}
      canWrite
      canManageGraph
      user={{ role: "admin", user_id: "user-1", username: "sam" }}
      setBusy={vi.fn()}
      setFlash={vi.fn()}
      {...props}
    />
  );
}

export function renderDraft(draft, { routes = [], ...props } = {}) {
  installFetchMock([
    { match: `/graph-drafts/${draft.change_set_id}`, response: apiResponse(draft) },
    ...routes,
    ...draftReviewPanels(draft.project_id),
    { match: "/batches?limit=5&mine=true", response: apiResponse([]) },
  ]);
  return render(draftCard(draft.change_set_id, props));
}

// Open a review with a summary. Keep renderDraft available for cases that
// need to navigate or respond while a request is still pending.
export async function openDraft(draft, options) {
  const view = await act(async () => renderDraft(draft, options));
  await screen.findByRole("region", { name: "Draft context" });
  return view;
}

// The simulated audio output lets tests check what a listener would hear.
export function installSpeechSynthesis() {
  class Utterance {
    constructor(text) {
      this.text = text;
    }
  }
  const speech = {
    text: "",
    paused: false,
    speak(utterance) { this.text = utterance.text; },
    pause() { this.paused = true; },
    resume() { this.paused = false; },
    cancel() { this.text = ""; this.paused = false; },
  };
  vi.stubGlobal("SpeechSynthesisUtterance", Utterance);
  vi.stubGlobal("speechSynthesis", speech);
  return speech;
}
