import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { draftReviewPanels } from "../../test/background.js";
import { draftCard, draftFixture, renderDraft } from "../../test/draft-review.jsx";
import { apiResponse, installFetchMock } from "../../test/utils.js";

describe("GraphDraftDetailCard route identity", () => {
  const ID_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
  const ID_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";

  it("keeps the new draft visible when the old draft's decision arrives", async () => {
    const draftA = draftFixture({ change_set_id: ID_A, summary: "First draft" });
    const draftB = draftFixture({ change_set_id: ID_B, summary: "Second draft" });
    const operation = draftA.operations[0];
    const decisions = [];
    let finish;
    installFetchMock([
      ...draftReviewPanels("project-1"),
      { match: `/graph-drafts/${ID_A}`, response: apiResponse(draftA) },
      { match: `/graph-drafts/${ID_B}`, response: apiResponse(draftB) },
      {
        match: `/graph-drafts/${ID_A}/operations/${operation.operation_id}`,
        method: "PATCH",
        response: ({ init }) => {
          decisions.push(JSON.parse(init.body).status);
          return new Promise((resolve) => { finish = resolve; });
        },
      },
    ]);
    const view = render(draftCard(ID_A));
    fireEvent.click(await screen.findByRole("button", { name: "Accept" }));
    await waitFor(() => expect(decisions).toEqual(["accepted"]));
    view.rerender(draftCard(ID_B));
    await screen.findByText("Second draft");
    await act(async () => finish(apiResponse({
      ...draftA, operations: [{ ...operation, status: "accepted" }],
    })));
    expect(screen.getByText("Second draft")).toBeVisible();
    expect(screen.queryByText("First draft")).toBeNull();
    expect(screen.getByRole("button", { name: "Accept" })).toBeEnabled();
  });

  it("keeps feedback and notices with the review they belong to", async () => {
    const first = draftFixture({ change_set_id: ID_A, draft_mode: "graph_context" });
    const second = draftFixture({ change_set_id: ID_B, draft_mode: "graph_context", summary: "Second draft" });
    const revision = Promise.withResolvers();
    const notices = [];
    const setFlash = (...messages) => notices.push(...messages.filter(Boolean));
    const view = renderDraft(first, {
      setFlash,
      routes: [
        { match: `/graph-drafts/${ID_A}/revise`, method: "POST", response: () => revision.promise },
        { match: `/graph-drafts/${ID_B}`, response: apiResponse(second) },
      ],
    });
    fireEvent.click(await screen.findByText("Type feedback or attach an image"));
    const feedback = () => screen.getByPlaceholderText(/Tell the AI how to revise/);
    fireEvent.change(feedback(), { target: { value: "Correct first review" } });
    const revise = screen.getByRole("button", { name: "Revise with AI" });
    fireEvent.click(revise);
    await waitFor(() => expect(revise).toBeDisabled());

    view.rerender(draftCard(ID_B, { setFlash }));
    fireEvent.click(await screen.findByText("Type feedback or attach an image"));
    expect(feedback()).toHaveValue("");
    fireEvent.change(feedback(), { target: { value: "Edit second review" } });
    await act(async () => revision.resolve(apiResponse({ ...first, summary: "First review revised" })));
    expect(screen.getByText("Second draft")).toBeVisible();
    expect(feedback()).toHaveValue("Edit second review");
    expect(notices).toEqual([]);
  });

  it("ignores a stale draft response after navigating to a different draft", async () => {
    const draftA = draftFixture({ change_set_id: ID_A, summary: "Draft A summary." });
    const draftB = draftFixture({ change_set_id: ID_B, summary: "Draft B summary." });

    let markRequested;
    const loadingA = new Promise(resolve => { markRequested = resolve; });
    let resolveA;
    const deferredA = new Promise((resolve) => {
      resolveA = resolve;
    });
    installFetchMock([
      ...draftReviewPanels("project-1"),
      { match: `/graph-drafts/${ID_A}`, response: () => { markRequested(); return deferredA; } },
      { match: `/graph-drafts/${ID_B}`, response: apiResponse(draftB) },
    ]);

    const { rerender } = render(draftCard(ID_A));
    await loadingA;
    rerender(draftCard(ID_B));

    // B loads and renders; A was never shown.
    expect(await screen.findByText("Draft B summary.")).toBeInTheDocument();
    expect(screen.queryByText("Draft A summary.")).not.toBeInTheDocument();

    // A's response arrives late and must be ignored (last-started load wins).
    await act(async () => resolveA(apiResponse(draftA)));

    expect(screen.queryByText("Draft A summary.")).not.toBeInTheDocument();
    expect(screen.getByText("Draft B summary.")).toBeInTheDocument();
  });

  it("saves a decision on the newly opened draft after switching drafts", async () => {
    const first = draftFixture({ change_set_id: ID_A, summary: "First draft" });
    const second = draftFixture({ change_set_id: ID_B, summary: "Second draft" });
    const operation = { ...second.operations[0], change_set_id: ID_B, operation_id: "new-proposal" };
    second.operations = [operation];
    const decisions = [];
    installFetchMock([
      ...draftReviewPanels("project-1"),
      { match: `/graph-drafts/${ID_A}`, response: apiResponse(first) },
      { match: `/graph-drafts/${ID_B}`, response: apiResponse(second) },
      {
        match: `/graph-drafts/${ID_B}/operations/${operation.operation_id}`,
        method: "PATCH",
        response: ({ init }) => {
          const decision = JSON.parse(init.body);
          decisions.push(decision);
          return apiResponse({ ...second, operations: [{ ...operation, ...decision }] });
        },
      },
    ]);

    const view = render(draftCard(ID_A));
    await screen.findByText("First draft");
    view.rerender(draftCard(ID_B));
    await screen.findByText("Second draft");
    fireEvent.click(screen.getByRole("button", { name: "Accept" }));
    expect(await screen.findByText("1 of 1 kept")).toBeVisible();
    expect(decisions).toMatchObject([{ status: "accepted", review_note: null }]);
    expect(screen.queryByText("First draft")).not.toBeInTheDocument();
  });
});

describe("GraphDraftDetailCard commit hand-off", () => {
  it("commits with a suggested message when none is typed and offers the next review", async () => {
    const draft = draftFixture({
      operations: [{ ...draftFixture().operations[0], status: "accepted" }],
    });
    let commitBody = null;
    const navigate = vi.fn();
    renderDraft(draft, {
      navigate,
      routes: [
        {
          match: `/graph-drafts/${draft.change_set_id}/commit`,
          method: "POST",
          response: (request) => {
            commitBody = JSON.parse(request.init.body);
            return apiResponse({ ...draft, status: "committed" });
          },
        },
        {
          match: "/batches?limit=5&mine=true",
          response: apiResponse([
            { change_set_id: draft.change_set_id, status: "committed" },
            { change_set_id: "55555555-5555-4555-8555-555555555555", status: "ready" },
          ]),
        },
      ],
    });
    await screen.findByText("1 of 1 kept");
    const commitField = screen.getByLabelText(/^Commit message/);
    expect(commitField).toHaveAttribute(
      "placeholder",
      "Daily review 2026-07-15: kept 1 of 1 proposals"
    );

    fireEvent.click(screen.getByRole("button", { name: "Commit accepted changes" }));
    await waitFor(() => expect(commitBody).not.toBeNull());
    expect(commitBody.message).toBe("Daily review 2026-07-15: kept 1 of 1 proposals");

    expect(await screen.findByText("Committed.")).toBeInTheDocument();
    fireEvent.click(await screen.findByRole("button", { name: "Next review" }));
    expect(navigate).toHaveBeenCalledWith("/app/batches/55555555-5555-4555-8555-555555555555");
  });
});
