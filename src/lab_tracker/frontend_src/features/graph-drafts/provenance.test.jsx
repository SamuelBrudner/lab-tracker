import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { draftFixture, renderDraft } from "../../test/draft-review.jsx";
import { apiResponse } from "../../test/utils.js";

describe("Review context", () => {
  it("shows one advisory line from the project's draft quality ledger", async () => {
    const draft = draftFixture({ prompt_version: "daily-batch-graph-draft-v7" });
    renderDraft(draft, {
      routes: [
        {
          match: "/projects/project-1/draft-quality",
          response: apiResponse({
            cells: [
              {
                accepted_total: 31,
                model: "gpt-5.4-mini",
                prompt_version: "daily-batch-graph-draft-v7",
                proposed: 40,
                provider: "openai",
                rejected: 6,
              },
              {
                accepted_total: 1,
                model: "other-model",
                prompt_version: "daily-batch-graph-draft-v7",
                proposed: 9,
                provider: "openai",
                rejected: 8,
              },
            ],
            change_set_count: 13,
            groups: [
              {
                change_set_count: 12,
                change_sets_with_clarifications: 3,
                model: "gpt-5.4-mini",
                prompt_version: "daily-batch-graph-draft-v7",
                provider: "openai",
              },
              {
                change_set_count: 1,
                change_sets_with_clarifications: 0,
                model: "other-model",
                prompt_version: "daily-batch-graph-draft-v7",
                provider: "openai",
              },
            ],
            project_id: "project-1",
          }),
        },
      ],
    });

    expect(await screen.findByRole("status", { name: "" })).toHaveTextContent(
      "Across 12 earlier reviews from openai/gpt-5.4-mini (daily-batch-graph-draft-v7) you kept " +
        "31 of 40 proposals and rejected 6. 3 reviews asked you for clarification."
    );
  });

  it("lets the reviewer set a source note aside with a reason", async () => {
    const draft = draftFixture();
    const noteId = draft.source_note_id;
    const archiveBodies = [];
    const setFlash = vi.fn();
    renderDraft(draft, {
      routes: [
        {
          match: `/notes/${noteId}/archive`,
          method: "POST",
          response: (request) => {
            archiveBodies.push(JSON.parse(request.init.body));
            return apiResponse({ note_id: noteId, status: "archived" });
          },
        },
      ],
      setFlash,
    });
    await screen.findAllByText("Does sleep change courtship behavior?");

    fireEvent.change(screen.getByLabelText(`Set-aside reason for ${noteId}`), {
      target: { value: "superseded" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Set aside" }));

    await waitFor(() => expect(archiveBodies).toEqual([{ reason: "superseded" }]));
    await waitFor(() =>
      expect(setFlash).toHaveBeenLastCalledWith("Capture set aside (superseded).")
    );
  });

  it("says a server-appended day log is a deterministic grouping, not model inference", async () => {
    const dayLog = {
      ...draftFixture().operations[0],
      confidence: null,
      entity_type: "note",
      operation_id: "44444444-4444-4444-8444-444444444444",
      payload: { project_id: "project-1", raw_content: "Day log — operational session LT-ABC" },
      rationale: "grouped 3 captures from operational session LT-ABC.",
      semantic_type: "create_note",
    };
    const draft = draftFixture({
      context_packet: {
        day_logs: [{ operation_id: dayLog.operation_id, origin: "deterministic" }],
      },
      operations: [draftFixture().operations[0], dayLog],
    });
    renderDraft(draft);

    const grouped = await screen.findByText(/grouped 3 captures from operational session/);
    expect(grouped).toHaveTextContent("Deterministic grouping (no model)");
    expect(grouped).not.toHaveTextContent("confident");
    expect(
      screen.getByText(/The capture states this as the next comparison/)
    ).toHaveTextContent("Model inference");
  });
});

describe("Proposed provenance links", () => {
  function openProposal(details, decisions = []) {
    const link = {
      content_hash: null,
      link_id: "link-1",
      project_id: "project-1",
      relation: "was_derived_from",
      source: { entity_id: "note-b", entity_type: "note" },
      status: "proposed",
      ...details,
    };
    renderDraft(draftFixture(), {
      routes: [
        {
          match: "/provenance-links?limit=50&project_id=project-1&status=proposed",
          response: apiResponse([link]),
        },
        {
          match: `/provenance-links/${link.link_id}`,
          method: "PATCH",
          response: ({ init }) => {
            const decision = JSON.parse(init.body);
            decisions.push(decision);
            return apiResponse({ ...link, ...decision });
          },
        },
      ],
    });
    return screen.findByRole("region", { name: "Proposed provenance links" });
  }

  it.each([
    { action: "Accept", status: "accepted" },
    { action: "Reject", status: "rejected" },
  ])("$action saves the decision and removes the pending proposal", async ({ action, status }) => {
    const decisions = [];
    const link = {
      basis: "content_hash_match",
      content_hash: "sha256:abc",
      target: { entity_id: "note-a", entity_type: "note" },
    };
    const section = await openProposal(link, decisions);
    expect(within(section).getByText("sha256:abc")).toBeVisible();
    expect(within(section).getByText(/shared content hash/)).toBeVisible();
    fireEvent.click(within(section).getByRole("button", { name: action }));
    await waitFor(() =>
      expect(screen.queryByRole("region", { name: "Proposed provenance links" })).not.toBeInTheDocument()
    );
    expect(decisions).toEqual([{ status }]);
  });

  it.each([
    {
      kind: "exact ID",
      basis: "exact_id_match",
      sourceId: "note-c",
      target: { entity_id: "session-1", entity_type: "session" },
      label: /exact id match/,
      excluded: /shared content hash/,
    },
    {
      kind: "matching code tree",
      basis: "worktree_tree_match",
      sourceId: "note-figure",
      target: { entity_id: "note-commit", entity_type: "note" },
      label: /same code tree as a commit/,
      excluded: /worktree_tree_match/,
    },
    {
      kind: "time window",
      basis: "time_window_match",
      sourceId: "note-d",
      target: { entity_id: "session-2", entity_type: "session" },
      label: /made during this session/,
      excluded: /time_window_match/,
    },
  ])("explains the $kind link and shows its target", async ({ basis, sourceId, target, label, excluded }) => {
    const section = await openProposal({
      basis, source: { entity_id: sourceId, entity_type: "note" }, target,
    });
    expect(within(section).getByText(label)).toBeVisible();
    expect(within(section).queryByText(excluded)).not.toBeInTheDocument();
    expect(within(section).getByText(`${target.entity_type} ${target.entity_id}`)).toBeVisible();
  });
});
