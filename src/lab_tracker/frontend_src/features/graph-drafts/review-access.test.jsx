import { screen, waitFor } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { draftFixture, installSpeechSynthesis, renderDraft } from "../../test/draft-review.jsx";
import { apiResponse, errorResponse } from "../../test/utils.js";

function onboardingAccessFixture(capabilities = {}) {
  return {
    alignment: null,
    brief_markdown: "",
    capabilities: {
      can_align: true,
      can_capture: true,
      can_commit: false,
      can_create_checkpoint: true,
      can_read: true,
      ...capabilities,
    },
    checkpoint: null,
    first_capture: null,
    guided_fields: null,
    map_items: [],
    member_complete: false,
    owner_commit_pending: false,
    project_id: "project-1",
    role: "contributor",
    state: "not_started",
  };
}

describe("Draft access and revision permissions", () => {
  it("uses loaded onboarding purpose to forbid bulk review and require submitted status for owner commit", async () => {
    const ready = draftFixture({
      purpose: "member_checkpoint_alignment",
      status: "ready",
      operations: [
        {
          ...draftFixture().operations[0],
          acceptance_mode: "human_selected",
          status: "accepted",
        },
      ],
    });
    const access = { routes: [{
      match: "/projects/project-1/member-onboarding",
      response: apiResponse(onboardingAccessFixture({ can_commit: true })),
    }] };
    const readyView = renderDraft(ready, access);

    expect(await screen.findByText("1 of 1 kept")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Accept all" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Commit accepted changes" })).toBeDisabled();
    readyView.unmount();

    const submitted = { ...ready, status: "submitted" };
    renderDraft(submitted, access);
    await screen.findByText("1 of 1 kept");
    expect(screen.queryByRole("button", { name: "Accept all" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Commit accepted changes" })).toBeEnabled();
  });

  it("hides AI revision for Daily Review batch drafts, which the API cannot revise", async () => {
    installSpeechSynthesis();
    renderDraft(draftFixture({ draft_mode: "graph_batch", status: "ready" }));

    expect(await screen.findByText(/reviewed proposal by proposal/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Listen to review" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Revise with AI" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Dictate feedback" })).not.toBeInTheDocument();
    expect(screen.queryByPlaceholderText(/Tell the AI how to revise/)).not.toBeInTheDocument();
  });

  it("offers AI revision for note-scoped drafts", async () => {
    renderDraft(draftFixture({ draft_mode: "graph_context", status: "ready" }));

    expect(await screen.findByRole("button", { name: "Revise with AI" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Dictate feedback" })).toBeInTheDocument();
    expect(screen.queryByText(/reviewed proposal by proposal/)).not.toBeInTheDocument();
  });

  it("keeps another member's onboarding draft read-only on the generic review route", async () => {
    const ready = draftFixture({
      draft_mode: "graph_context",
      created_by: "author-2",
      created_by_user_id: "author-2",
      purpose: "member_checkpoint_alignment",
      review_assignee: "author-2",
      review_assignee_user_id: "author-2",
      status: "changes_requested",
    });
    renderDraft(ready, {
      canManageGraph: false,
      user: { role: "viewer", user_id: "member-1", username: "member" },
      routes: [
        {
          match: "/projects/project-1/access",
          response: apiResponse({ role: "contributor", project_id: "project-1" }),
        },
        {
          match: "/projects/project-1/member-onboarding",
          response: apiResponse(onboardingAccessFixture()),
        },
      ],
    });

    expect(await screen.findByLabelText("Edit JSON payload")).toBeDisabled();
    expect(screen.getByRole("button", { name: "Submit for review" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Revise with AI" })).toBeDisabled();
  });

  it("says why review actions are disabled when the membership lookup fails", async () => {
    renderDraft(draftFixture({ status: "submitted" }), {
      canManageGraph: false,
      user: { role: "viewer", user_id: "owner-1", username: "owner" },
      routes: [
        {
          match: "/projects/project-1/access",
          response: errorResponse("Members service unavailable.", 503),
        },
      ],
    });

    expect(
      await screen.findByText(
        "Could not confirm your access to this project: Members service unavailable. Review actions stay disabled until it loads."
      )
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Accept all" })).toBeDisabled();
  });

  it("honors server-derived inherited owner capability for onboarding commit", async () => {
    const submitted = draftFixture({
      purpose: "member_checkpoint_alignment",
      status: "submitted",
      operations: [
        {
          ...draftFixture().operations[0],
          acceptance_mode: "human_selected",
          status: "accepted",
        },
      ],
    });
    renderDraft(submitted, {
      canManageGraph: false,
      user: { role: "viewer", user_id: "group-owner", username: "owner" },
      routes: [
        {
          match: "/projects/project-1/access",
          response: apiResponse({ role: "viewer", project_id: "project-1" }),
        },
        {
          match: "/projects/project-1/member-onboarding",
          response: apiResponse(onboardingAccessFixture({ can_commit: true })),
        },
      ],
    });

    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Commit accepted changes" })).toBeEnabled()
    );
  });
});
