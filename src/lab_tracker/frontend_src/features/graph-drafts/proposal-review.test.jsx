import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { draftFixture, openDraft, renderDraft } from "../../test/draft-review.jsx";
import { apiResponse, errorResponse } from "../../test/utils.js";

describe("Reviewing proposed changes", () => {
  it("keeps proposal cards as the default and offers a cited prose view of the same edits", async () => {
    const base = draftFixture();
    const secondOperation = {
      ...base.operations[0],
      entity_type: "note",
      operation_id: "44444444-4444-4444-8444-444444444444",
      payload: { raw_content: "Sleep-deprived flies courted less often." },
      rationale: "The capture describes this result directly.",
      semantic_type: "create_note",
    };
    renderDraft({ ...base, operations: [base.operations[0], secondOperation] });

    expect(await screen.findAllByLabelText("Edit JSON payload")).toHaveLength(2);
    expect(screen.getByRole("button", { name: "Proposals" })).toHaveAttribute(
      "aria-pressed",
      "true"
    );

    fireEvent.click(screen.getByRole("button", { name: "Narrative" }));

    const narrative = screen.getByRole("region", { name: "Narrative review" });
    expect(narrative).toHaveTextContent("The draft proposes to add a new question");
    expect(narrative).toHaveTextContent("It also proposes to add a research note");
    expect(screen.getByRole("region", { name: "Draft context" })).toHaveTextContent(
      "One new question was drafted from today's captures."
    );
    expect(
      screen.getByRole("button", { name: /Proposed edit 1: Proposed new question/ })
    ).toHaveTextContent("[1]");
    expect(
      screen.getByRole("button", { name: /Proposed edit 2: Proposed research note/ })
    ).toHaveTextContent("[2]");
    expect(screen.queryByLabelText("Edit JSON payload")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Proposals" }));
    expect(await screen.findAllByLabelText("Edit JSON payload")).toHaveLength(2);
  });

  it("opens citations by hover, focus, and click and routes every decision through the workflow", async () => {
    const draft = draftFixture({
      operations: [
        {
          ...draftFixture().operations[0],
          source_refs: [{ label: "voice memo", quote: "courtship dropped after deprivation" }],
        },
      ],
    });
    let saved = draft.operations[0];
    await openDraft(draft, {
      routes: [
        {
          match: /\/graph-drafts\/[^/]+\/operations\//,
          method: "PATCH",
          response: (request) => {
            saved = { ...saved, ...JSON.parse(request.init.body) };
            return apiResponse({ ...draft, operations: [saved] });
          },
        },
      ],
    });

    fireEvent.click(await screen.findByRole("button", { name: "Narrative" }));
    const citation = screen.getByRole("button", {
      name: /Proposed edit 1: Proposed new question/,
    });

    fireEvent.focus(citation);
    expect(
      screen.getByRole("group", { name: "Proposed edit 1 details" })
    ).toHaveTextContent("courtship dropped after deprivation");
    fireEvent.keyDown(citation, { key: "Escape" });
    expect(
      screen.queryByRole("group", { name: "Proposed edit 1 details" })
    ).not.toBeInTheDocument();

    fireEvent.mouseEnter(citation);
    expect(
      screen.getByRole("group", { name: "Proposed edit 1 details" })
    ).toBeInTheDocument();
    fireEvent.mouseLeave(citation);
    expect(
      screen.queryByRole("group", { name: "Proposed edit 1 details" })
    ).not.toBeInTheDocument();

    fireEvent.click(citation);
    const details = within(screen.getByRole("group", { name: "Proposed edit 1 details" }));
    fireEvent.change(screen.getByLabelText("Note for proposed edit 1"), {
      target: { value: "Checked against the raw capture." },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save note" }));
    await waitFor(() => expect(details.getByRole("button", { name: "Accept edit" })).toBeEnabled());
    expect(saved).toMatchObject({
      review_note: "Checked against the raw capture.",
      status: "proposed",
    });

    fireEvent.click(details.getByRole("button", { name: "Accept edit" }));
    expect(await details.findByText("accepted")).toBeVisible();
    expect(details.getByLabelText("Note for proposed edit 1")).toHaveValue(
      "Checked against the raw capture."
    );

    fireEvent.click(details.getByRole("button", { name: "Reject edit" }));
    // A rejection names its reason: the citation offers the same chips as a card.
    const reasons = await screen.findByRole("group", { name: "Reason for rejecting edit 1" });
    fireEvent.click(within(reasons).getByRole("button", { name: /Other/ }));
    expect(await details.findByText("rejected")).toBeVisible();
    expect(reasons).not.toBeInTheDocument();
    expect(saved).toMatchObject({
      reject_reason: "other",
      review_note: "Checked against the raw capture.",
      status: "rejected",
    });
  });
  it("gives claim statements and falsification criteria typed editors", async () => {
    const draft = draftFixture({
      operations: [
        {
          ...draftFixture().operations[0],
          entity_type: "claim",
          semantic_type: null,
          payload: {
            statement: "Sleep loss reduces courtship",
            falsification_criteria: "No change in courtship index",
            primary_question_id: "q-1",
          },
        },
      ],
    });
    await openDraft(draft);
    const statement = screen.getByLabelText("Statement");
    expect(statement).toHaveValue("Sleep loss reduces courtship");
    expect(statement).toBeEnabled();
    expect(screen.getByLabelText("Falsification criteria")).toHaveValue(
      "No change in courtship index"
    );
    expect(screen.queryByLabelText("Primary question id")).not.toBeInTheDocument();

    fireEvent.change(statement, { target: { value: "Sleep loss halves courtship" } });
    expect(JSON.parse(screen.getByLabelText("Edit JSON payload").value)).toMatchObject({
      statement: "Sleep loss halves courtship",
      falsification_criteria: "No change in courtship index",
      primary_question_id: "q-1",
    });
  });
});

describe("GraphDraftDetailCard keyboard review", () => {
  function twoProposalDraft() {
    const first = draftFixture().operations[0];
    return draftFixture({
      operations: [
        first,
        {
          ...first,
          operation_id: "44444444-4444-4444-8444-444444444444",
          payload: { text: "Does temperature change courtship?" },
        },
      ],
    });
  }

  function installDecisionRoute(draft, patchBodies) {
    let currentDraft = draft;
    return {
      match: /\/graph-drafts\/[^/]+\/operations\/([^/]+)$/,
      method: "PATCH",
      response: (request) => {
        const operationId = request.url.split("/").pop();
        const body = JSON.parse(request.init.body);
        patchBodies.push({ operationId, ...body });
        currentDraft = {
          ...currentDraft,
          operations: currentDraft.operations.map((operation) =>
            operation.operation_id === operationId
              ? {
                  ...operation,
                  ...(body.payload ? { payload: body.payload } : {}),
                  ...(body.status ? { status: body.status } : {}),
                  ...(body.deferred ? { deferred_at: "2026-07-15T21:00:00Z" } : {}),
                }
              : operation
          ),
        };
        return apiResponse(currentDraft);
      },
    };
  }

  it("moves through proposals with j/k, accepts with a, defers with d, and rejects with r plus a digit", async () => {
    const draft = twoProposalDraft();
    const [first, second] = draft.operations;
    const patchBodies = [];
    const setFlash = vi.fn();
    const { container } = renderDraft(draft, {
      routes: [installDecisionRoute(draft, patchBodies)],
      setFlash,
    });
    await screen.findAllByText("Does sleep change courtship behavior?");
    expect(screen.getByLabelText("Keyboard shortcuts")).toBeInTheDocument();
    const row = (operation) => container.querySelector(`#review-op-${operation.operation_id}`);

    fireEvent.keyDown(document, { key: "j" });
    expect(row(first)).toHaveAttribute("aria-current", "true");
    expect(row(second)).not.toHaveAttribute("aria-current");

    // d defers immediately: one stamp, no reason, the proposal stays proposed.
    fireEvent.keyDown(document, { key: "d" });
    await waitFor(() => expect(patchBodies).toHaveLength(1));
    expect(patchBodies[0]).toEqual({ operationId: first.operation_id, deferred: true });
    await waitFor(() =>
      expect(setFlash).toHaveBeenLastCalledWith("Deferred: Does sleep change courtship behavior?")
    );
    // A deferred proposal is no longer "next": focus moves to the undecided one.
    await waitFor(() => expect(row(second)).toHaveAttribute("aria-current", "true"));
    expect(within(row(first)).getByText("deferred")).toBeInTheDocument();

    fireEvent.keyDown(document, { key: "a" });
    await waitFor(() => expect(patchBodies).toHaveLength(2));
    expect(patchBodies[1]).toMatchObject({ operationId: second.operation_id, status: "accepted" });
    await waitFor(() =>
      expect(setFlash).toHaveBeenLastCalledWith("Accepted: Does temperature change courtship?")
    );

    // r asks for a reason; Escape backs out without a request.
    fireEvent.keyDown(document, { key: "k" });
    expect(row(first)).toHaveAttribute("aria-current", "true");
    fireEvent.keyDown(document, { key: "r" });
    const chips = await screen.findByRole("group", { name: "Reason" });
    expect(within(chips).getByRole("button", { name: "Cancel" })).toBeVisible();
    fireEvent.keyDown(document, { key: "8" });
    expect(chips).toBeVisible();
    expect(patchBodies).toHaveLength(2);
    fireEvent.keyDown(document, { key: "Escape" });
    await waitFor(() =>
      expect(screen.queryByRole("group", { name: "Reason" })).not.toBeInTheDocument()
    );
    expect(patchBodies).toHaveLength(2);

    // r then a digit writes the rejection with that structured reason.
    fireEvent.keyDown(document, { key: "r" });
    await screen.findByRole("group", { name: "Reason" });
    fireEvent.keyDown(document, { key: "3" });
    await waitFor(() => expect(patchBodies).toHaveLength(3));
    expect(patchBodies[2]).toMatchObject({
      operationId: first.operation_id,
      reject_reason: "unsupported_by_source",
      status: "rejected",
    });
    await waitFor(() =>
      expect(setFlash).toHaveBeenLastCalledWith("Rejected: Does sleep change courtship behavior?")
    );
    // setFlash runs in the same tick the saved draft is set, but the counts
    // render in a later scheduler task, so wait for them.
    expect(await screen.findByText(/1 rejected · 0 undecided/)).toBeInTheDocument();
  });

  it("maps digits 1-7 to seven distinct server reject reasons", async () => {
    const reasons = [
      ["1", "Duplicate of existing", "duplicate_of_existing"],
      ["2", "Wrong target", "wrong_target"],
      ["3", "Unsupported by source", "unsupported_by_source"],
      ["4", "Already captured", "already_captured"],
      ["5", "Not relevant", "not_relevant"],
      ["6", "Not now", "not_now"],
      ["7", "Other", "other"],
    ];
    const draft = draftFixture();
    draft.operations = reasons.map(([key]) => ({
      ...draft.operations[0],
      operation_id: `proposal-${key}`,
      payload: { text: `Review item ${key}` },
    }));
    const decisions = [];
    renderDraft(draft, { routes: [installDecisionRoute(draft, decisions)] });
    await screen.findByLabelText("Keyboard shortcuts");
    fireEvent.keyDown(document, { key: "j" });

    for (const [key, label] of reasons) {
      await waitFor(() => expect(document.activeElement).toHaveTextContent(`Review item ${key}`));
      fireEvent.keyDown(document, { key: "r" });
      const chips = await screen.findByRole("group", { name: "Reason" });
      expect(within(chips).getByRole("button", { name: `${key} ${label}` })).toBeVisible();
      fireEvent.keyDown(document, { key });
    }

    expect(await screen.findByText(/7 rejected · 0 undecided/)).toBeVisible();
    expect(decisions).toMatchObject(reasons.map(([key, , reason]) => ({
      operationId: `proposal-${key}`, reject_reason: reason, status: "rejected",
    })));
  });

  it("asks for a reason from the Reject button and writes the chosen chip", async () => {
    const draft = draftFixture();
    const patchBodies = [];
    renderDraft(draft, { routes: [installDecisionRoute(draft, patchBodies)] });
    await screen.findAllByText("Does sleep change courtship behavior?");

    fireEvent.click(screen.getByRole("button", { name: "Reject" }));
    const chips = await screen.findByRole("group", { name: "Reason" });
    fireEvent.click(within(chips).getByRole("button", { name: /Not relevant/ }));
    await waitFor(() => expect(patchBodies).toHaveLength(1));
    expect(patchBodies[0]).toMatchObject({ reject_reason: "not_relevant", status: "rejected" });
    await waitFor(() =>
      expect(screen.queryByRole("group", { name: "Reason" })).not.toBeInTheDocument()
    );
  });

  it("leaves the shortcuts alone while a field is being typed in", async () => {
    const draft = twoProposalDraft();
    const patchBodies = [];
    renderDraft(draft, { routes: [installDecisionRoute(draft, patchBodies)] });
    await screen.findAllByText("Does sleep change courtship behavior?");

    fireEvent.keyDown(document, { key: "j" });
    const [note] = screen.getAllByLabelText("Decision note");
    await act(async () => {
      note.focus();
      fireEvent.keyDown(note, { key: "a" });
      fireEvent.keyDown(note, { key: "j" });
    });
    expect(note).toHaveFocus();
    expect(patchBodies).toHaveLength(0);
  });

  it("offers Defer from the narrative view too", async () => {
    const draft = draftFixture();
    const patchBodies = [];
    renderDraft(draft, { routes: [installDecisionRoute(draft, patchBodies)] });
    await screen.findAllByText("Does sleep change courtship behavior?");

    fireEvent.click(screen.getByRole("button", { name: "Narrative" }));
    fireEvent.click(screen.getByRole("button", { name: /Proposed edit 1:/ }));
    fireEvent.click(await screen.findByRole("button", { name: "Defer edit" }));
    await waitFor(() => expect(patchBodies).toHaveLength(1));
    expect(patchBodies[0]).toEqual({ operationId: draft.operations[0].operation_id, deferred: true });
  });

});

describe("Saving individual proposals", () => {
  function openReview({ delayFirst = false, failRefresh = false } = {}) {
    const draft = draftFixture();
    const first = draft.operations[0];
    const second = { ...first, operation_id: "second", payload: { text: "Second?" } };
    let current = { ...draft, operations: [first, second] };
    const writes = [];
    let release;
    const delay = new Promise((resolve) => { release = resolve; });
    renderDraft(current, {
      routes: [
        {
          match: /^\/graph-drafts\/[^/]+\?/,
          response: () => failRefresh ? errorResponse("Unavailable", 503) : apiResponse(current),
        },
        {
          match: /^\/graph-drafts\/[^/]+\/operations\//,
          method: "PATCH",
          response: async ({ init, url }) => {
            const body = JSON.parse(init.body);
            writes.push(body);
            const operations = current.operations.map((op) => {
              if (!url.endsWith("/" + op.operation_id)) return op;
              return body.deferred
                ? { ...op, deferred_at: "2026-07-16T12:00:00Z" }
                : { ...op, ...body };
            });
            current = { ...current, operations };
            const snapshot = apiResponse(current);
            if (delayFirst && writes.length === 1) await delay;
            return snapshot;
          },
        },
      ],
    });
    return { release, writes };
  }

  it.each([
    ["Accept", 0, "accepted"],
    ["Defer", 1, "deferred"],
  ])("retains open edits on the second proposal after %s", async (action, index, result) => {
    const { writes } = openReview();
    fireEvent.click((await screen.findAllByText("Edit this proposal"))[1]);
    fireEvent.change(screen.getAllByLabelText("Text")[1], { target: { value: "Updated question?" } });
    fireEvent.change(screen.getAllByLabelText("Decision note")[1], { target: { value: "Check sources" } });
    fireEvent.click(screen.getAllByRole("button", { name: action })[index]);
    await screen.findByText(result);
    expect(screen.getAllByLabelText("Text")[1]).toHaveValue("Updated question?");
    expect(screen.getAllByLabelText("Decision note")[1]).toHaveValue("Check sources");
    fireEvent.click(screen.getAllByRole("button", { name: "Save edit" })[1]);
    await waitFor(() => expect(writes[1]).toMatchObject({
      payload: { text: "Updated question?" }, review_note: "Check sources",
    }));
  });

  it("keeps edits typed while the same proposal is being saved", async () => {
    const { release, writes } = openReview({ delayFirst: true });
    fireEvent.click((await screen.findAllByText("Edit this proposal"))[0]);
    const note = screen.getAllByLabelText("Decision note")[0];
    fireEvent.change(note, { target: { value: "First edit" } });
    fireEvent.click(screen.getAllByRole("button", { name: "Accept" })[0]);
    await waitFor(() => expect(writes[0]?.review_note).toBe("First edit"));
    fireEvent.change(note, { target: { value: "Newer edit" } });
    release();
    await screen.findByText("accepted");
    expect(screen.getAllByLabelText("Decision note")[0]).toHaveValue("Newer edit");
  });

  it.each([false, true])(
    "keeps both decisions when the first save arrives last (refresh unavailable: %s)",
    async (failRefresh) => {
      const { release, writes } = openReview({ delayFirst: true, failRefresh });
      const [first, second] = await screen.findAllByRole("button", { name: "Accept" });
      fireEvent.click(first);
      await waitFor(() => expect(writes[0]?.status).toBe("accepted"));
      fireEvent.click(second);
      await screen.findAllByText("accepted");
      release();
      await waitFor(() => expect(screen.getAllByRole("button", { name: "Accept" })[0]).toBeEnabled());
      expect(screen.getAllByText("accepted")).toHaveLength(2);
      expect(screen.queryByText("proposed")).toBeNull();
    }
  );
});
