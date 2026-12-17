import { fireEvent, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { draftFixture, renderDraft } from "../../test/draft-review.jsx";
import { apiResponse } from "../../test/utils.js";

describe("GraphDraftDetailCard accept all", () => {
  it("accepts all proposals via the atomic server endpoint and reports what remained", async () => {
    const draft = draftFixture();
    const partial = {
      ...draft,
      operations: [
        { ...draft.operations[0], status: "accepted" },
        {
          ...draft.operations[0],
          operation_id: "44444444-4444-4444-8444-444444444444",
          status: "proposed",
        },
      ],
    };
    const acceptAllUrls = [];
    const setFlash = vi.fn();
    renderDraft(draft, {
      setFlash,
      routes: [
        {
          match: `/graph-drafts/${draft.change_set_id}/accept-all`,
          method: "POST",
          response: (request) => {
            acceptAllUrls.push(request.url);
            return apiResponse(partial);
          },
        },
      ],
    });

    fireEvent.click(await screen.findByRole("button", { name: "Accept all" }));

    // One atomic request to the bulk endpoint — not a per-operation client loop.
    await waitFor(() => expect(acceptAllUrls).toHaveLength(1));
    expect(acceptAllUrls[0]).toContain("/accept-all");
    // Honest partial-failure report rather than blanket success.
    await waitFor(() =>
      expect(setFlash).toHaveBeenCalledWith(expect.stringContaining("could not be accepted"))
    );
  });

  it("guards against a duplicate accept-all while one is in flight", async () => {
    const draft = draftFixture();
    let resolveAccept;
    const deferred = new Promise((resolve) => {
      resolveAccept = resolve;
    });
    let calls = 0;
    renderDraft(draft, {
      routes: [
        {
          match: `/graph-drafts/${draft.change_set_id}/accept-all`,
          method: "POST",
          response: () => {
            calls += 1;
            return deferred;
          },
        },
      ],
    });

    const button = await screen.findByRole("button", { name: "Accept all" });
    fireEvent.click(button);
    fireEvent.click(button); // second click while the first is in flight
    await Promise.resolve();

    expect(calls).toBe(1);
    resolveAccept(apiResponse(draft));
    await waitFor(() => expect(button).not.toBeDisabled());
  });

  it("labels proposals a delegated pass accepted and says what it applied", async () => {
    const draft = draftFixture({
      context_packet: {
        delegated_curation: {
          accepted_operation_ids: ["33333333-3333-4333-8333-333333333333"],
          committed: true,
          granted_by: "owner-1",
          left_for_review: 0,
          policy: "organize",
        },
      },
      operations: [
        {
          ...draftFixture().operations[0],
          acceptance_mode: "auto_accepted",
          semantic_type: "link_note_to_question",
          status: "applied",
        },
      ],
      status: "committed",
    });
    renderDraft(draft);

    expect(await screen.findByText("auto-accepted")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Applied 1 proposal automatically under the owner's organize grant; nobody reviewed them."
      )
    ).toBeInTheDocument();
  });

  it("persists buffered payload and decision-note edits before bulk acceptance", async () => {
    const draft = draftFixture();
    const accepted = {
      ...draft,
      operations: [
        {
          ...draft.operations[0],
          acceptance_mode: "bulk_accepted",
          payload: { text: "Edited before accepting" },
          review_note: "Checked against the trace.",
          status: "accepted",
        },
      ],
    };
    const calls = [];
    const patchBodies = [];
    renderDraft(draft, {
      routes: [
        {
          match: `/graph-drafts/${draft.change_set_id}/operations/${draft.operations[0].operation_id}`,
          method: "PATCH",
          response: (request) => {
            calls.push("patch");
            patchBodies.push(JSON.parse(request.init.body));
            return apiResponse(draft);
          },
        },
        {
          match: `/graph-drafts/${draft.change_set_id}/accept-all`,
          method: "POST",
          response: () => {
            calls.push("accept-all");
            return apiResponse(accepted);
          },
        },
      ],
    });

    fireEvent.change(await screen.findByLabelText("Text"), {
      target: { value: "Edited before accepting" },
    });
    fireEvent.change(screen.getByLabelText("Decision note"), {
      target: { value: "Checked against the trace." },
    });
    fireEvent.click(screen.getByRole("button", { name: "Accept all" }));

    await screen.findByRole("button", { name: "Undo accept all" });
    expect(calls).toEqual(["patch", "accept-all"]);
    expect(patchBodies).toEqual([
      {
        payload: { text: "Edited before accepting" },
        review_note: "Checked against the trace.",
        status: "proposed",
      },
    ]);
  });

  it("blocks bulk acceptance when a buffered payload is invalid JSON", async () => {
    const draft = draftFixture();
    let acceptAllCalls = 0;
    const setFlash = vi.fn();
    renderDraft(draft, {
      setFlash,
      routes: [
        {
          match: `/graph-drafts/${draft.change_set_id}/accept-all`,
          method: "POST",
          response: () => {
            acceptAllCalls += 1;
            return apiResponse(draft);
          },
        },
      ],
    });

    fireEvent.change(await screen.findByLabelText("Edit JSON payload"), {
      target: { value: "{" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Accept all" }));

    await waitFor(() =>
      expect(setFlash).toHaveBeenCalledWith(
        "",
        "One proposal has invalid JSON. Fix or revert it before accepting all."
      )
    );
    expect(acceptAllCalls).toBe(0);
  });

  it("undoes only operations newly accepted by the latest bulk action", async () => {
    const draft = draftFixture();
    const handAcceptedId = "44444444-4444-4444-8444-444444444444";
    const handAccepted = {
      ...draft.operations[0],
      acceptance_mode: "human_selected",
      operation_id: handAcceptedId,
      status: "accepted",
    };
    const before = {
      ...draft,
      operations: [handAccepted, draft.operations[0]],
    };
    const afterAccept = {
      ...before,
      operations: [
        handAccepted,
        {
          ...draft.operations[0],
          acceptance_mode: "bulk_accepted",
          status: "accepted",
        },
      ],
    };
    const afterUndo = {
      ...afterAccept,
      operations: [
        handAccepted,
        {
          ...draft.operations[0],
          acceptance_mode: null,
          status: "proposed",
        },
      ],
    };
    const patchedUrls = [];
    const patchedBodies = [];
    renderDraft(before, {
      routes: [
        {
          match: `/graph-drafts/${draft.change_set_id}/accept-all`,
          method: "POST",
          response: apiResponse(afterAccept),
        },
        {
          match: `/graph-drafts/${draft.change_set_id}/operations/${draft.operations[0].operation_id}`,
          method: "PATCH",
          response: (request) => {
            patchedUrls.push(request.url);
            patchedBodies.push(JSON.parse(request.init.body));
            return apiResponse(afterUndo);
          },
        },
      ],
    });

    fireEvent.click(await screen.findByRole("button", { name: "Accept all" }));
    expect(await screen.findByText("1 proposal accepted as a batch.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Undo accept all" }));

    await waitFor(() => expect(patchedUrls).toHaveLength(1));
    expect(patchedUrls[0]).toContain(draft.operations[0].operation_id);
    expect(patchedUrls[0]).not.toContain(handAcceptedId);
    expect(patchedBodies).toEqual([{ status: "proposed" }]);
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "Undo accept all" })).toBeNull()
    );
  });
});
