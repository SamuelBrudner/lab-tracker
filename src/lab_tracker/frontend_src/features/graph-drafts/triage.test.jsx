import { fireEvent, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { openDraft } from "../../test/draft-review.jsx";
import { apiResponse } from "../../test/utils.js";

function fixture() {
  const operation = (id, extra = {}) => ({ operation_id: id, sequence: 0, entity_type: "question", op: "create", semantic_type: "suggest_new_question", payload: { text: "Which comparison matters next?" }, status: "proposed", source_refs: [{ quote: "Compare the two groups", source_note_ids: ["note-1"] }], ...extra });
  return {
    change_set_id: "draft-1", project_id: "project-1", status: "ready", draft_mode: "graph_batch",
    operations: [operation("question"), operation("evidence", { entity_type: "note", payload: { raw_content: "Observation from the comparison" } }), operation("link", { op: "update", entity_type: "note", semantic_type: "link_note_to_question", payload: { targets: [{ entity_type: "question", entity_id: "existing" }] } })],
    context_packet: {}, summary: "Account of the day", clarification_requests: [], uncertain_fields: [],
    triage: {
      summary: { judgment: 1, confirmations: 1, later: 0, deferred: 0 },
      groups: [
        { group_id: "question", kind: "operations", lane: "judgment", question: "Does this accurately reflect the work?", reason: "Confirm the meaning", operation_ids: ["question", "evidence"], pending_operation_ids: ["question", "evidence"], deferred_operation_ids: [], resolved: false },
        { group_id: "link", kind: "operations", lane: "confirmations", question: "Are these capture links correct?", reason: "Adds capture links", operation_ids: ["link"], pending_operation_ids: ["link"], deferred_operation_ids: [], resolved: false },
      ],
    },
  };
}

describe("default review triage", () => {
  it("opens every review view with the drafter's context before the decisions", async () => {
    const draft = fixture();
    const opening = "I could not place capture A because its session was missing.";
    const recommendation = "Which session was it? Record a session target next time.";
    draft.summary = `${opening}\n\n${recommendation}\n\nAccount of the day`;
    await openDraft(draft);
    const context = screen.getByRole("region", { name: "Draft context" });
    const triage = screen.getByRole("region", { name: "Review triage" });
    for (const text of [opening, recommendation, "Account of the day"]) {
      expect(within(context).getByText(text)).toBeVisible();
    }
    expect(context.compareDocumentPosition(triage) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    for (const view of ["Proposals", "Narrative", "Triage"]) {
      fireEvent.click(screen.getByRole("button", { name: view }));
      expect(screen.getByRole("button", { name: view, pressed: true })).toBeVisible();
      expect(screen.getByRole("region", { name: "Draft context" })).toBeVisible();
      expect(screen.getAllByText(opening)).toHaveLength(1);
    }
  });

  it("presents a meaningful decision and atomically keeps only its related edits", async () => {
    const draft = fixture();
    let body;
    const accepted = structuredClone(draft);
    accepted.operations.slice(0, 2).forEach((op) => { op.status = "accepted"; });
    accepted.triage.groups[0].resolved = true;
    accepted.triage.summary.judgment = 0;
    await openDraft(draft, {
      routes: [{
        match: "/graph-drafts/draft-1/triage-decision",
        method: "POST",
        response: (request) => {
          body = JSON.parse(request.init.body);
          return apiResponse(accepted);
        },
      }],
    });
    expect(screen.getByRole("region", { name: "Review triage" })).toBeVisible();
    expect(screen.getByText("2 decisions need your input")).toBeInTheDocument();
    expect(screen.getByText("Account of the day")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Accept all" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Correct" }));
    fireEvent.change(screen.getByLabelText("Text"), { target: { value: "The corrected comparison" } });
    fireEvent.click(screen.getByRole("button", { name: "Keep this decision" }));
    expect(await screen.findByText("Are these capture links correct?")).toBeVisible();
    expect(body.operation_ids).toEqual(["question", "evidence"]);
    expect(body.edits.question.payload.text).toBe("The corrected comparison");
  });

  it("restores deferred decisions and pauses without submitting or committing", async () => {
    const draft = fixture();
    draft.triage.groups[0] = { ...draft.triage.groups[0], lane: "later", deferred: true, pending_operation_ids: [], deferred_operation_ids: ["question", "evidence"] };
    draft.triage.summary = { judgment: 0, confirmations: 1, later: 1, deferred: 1 };
    const navigate = vi.fn();
    await openDraft(draft, { navigate, backPath: "/app/batches" });
    expect(screen.getByText(/1 decision is saved for later/)).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Can wait (1)" }));
    expect(screen.getByRole("button", { name: "Return to review" })).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "Save progress and return to queue" }));
    expect(navigate).toHaveBeenCalledWith("/app/batches");
    expect(globalThis.fetch.mock.calls.every(([, options]) => options?.method !== "POST")).toBe(true);
  });

  it("saves an answer without accepting graph edits", async () => {
    const draft = fixture();
    draft.triage.groups = [{ kind: "clarification", group_id: "clarification", question: "Which session does this belong to?", operation_ids: [], lane: "judgment", resolved: false }];
    draft.triage.summary = { judgment: 1, confirmations: 0, later: 0 };
    let body;
    await openDraft(draft, {
      routes: [{
        match: "/graph-drafts/draft-1/triage-clarification",
        method: "POST",
        response: (request) => {
          body = JSON.parse(request.init.body);
          return apiResponse({ ...draft, triage: { summary: { judgment: 0, confirmations: 0, later: 0 }, groups: [] } });
        },
      }],
    });
    expect(screen.getByRole("button", { name: "Save answer" })).toBeDisabled();
    fireEvent.change(screen.getByLabelText("Your answer"), { target: { value: "The afternoon session" } });
    fireEvent.click(screen.getByRole("button", { name: "Save answer" }));
    expect(await screen.findByText("No graph decisions need review")).toBeVisible();
    expect(body).toEqual({ question: "Which session does this belong to?", decision: "answered", answer: "The afternoon session" });
  });

  it("distinguishes owner commit from saved contributor decisions", async () => {
    const draft = { ...fixture(), status: "submitted" };
    await openDraft(draft);
    expect(screen.getByText("Your decisions are saved. Awaiting owner commit.")).toBeVisible();
    expect(screen.getByRole("button", { name: "Keep this decision" })).toBeDisabled();
  });

  it("lets the owner close a submitted review with no kept graph changes", async () => {
    const draft = { ...fixture(), status: "submitted" };
    draft.operations.forEach((operation) => { operation.status = "rejected"; });
    draft.triage.groups.forEach((group) => { group.resolved = true; });
    draft.triage.summary = { judgment: 0, confirmations: 0, later: 0 };
    let body;
    await openDraft(draft, {
      routes: [{
        match: "/graph-drafts/draft-1/review",
        method: "POST",
        response: (request) => {
          body = JSON.parse(request.init.body);
          return apiResponse({ ...draft, status: "rejected" });
        },
      }],
    });
    fireEvent.click(screen.getByRole("button", { name: "Close review without graph changes" }));
    expect(await screen.findByText("Review finished without kept graph changes")).toBeVisible();
    expect(body).toEqual({ status: "rejected", note: null });
  });
});
