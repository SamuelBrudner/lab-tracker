import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { draftFixture, renderDraft } from "../../test/draft-review.jsx";
import { apiResponse, binaryResponse, errorResponse } from "../../test/utils.js";

describe("GraphDraftDetailCard figure evidence", () => {
  beforeEach(() => {
    let index = 0;
    vi.stubGlobal("URL", class extends URL {
      static createObjectURL() { return `blob:figure-${++index}`; }
      static revokeObjectURL() {}
    });
  });

  it("joins figures to proposals, scopes regions, reuses fetches, and shows provenance", async () => {
    const draft = draftFixture();
    const figureA = "aaaaaaaa-1111-4111-8111-aaaaaaaaaaaa";
    const figureB = "bbbbbbbb-2222-4222-8222-bbbbbbbbbbbb";
    const operationA = {
      ...draft.operations[0],
      operation_id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
      payload: { text: "Proposal A" },
      source_refs: [
        {
          label: "panel A area",
          quote: "A rises",
          region: { height: 0.4, width: 0.3, x: 0.1, y: 0.2 },
          source_note_ids: [figureA],
          source_note_ids_resolution: "explicit",
        },
      ],
    };
    const operationB = {
      ...draft.operations[0],
      operation_id: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
      payload: { text: "Proposal B" },
      source_refs: [
        {
          label: "panel B area",
          quote: "B falls",
          region: { height: 0.2, width: 0.25, x: 0.55, y: 0.15 },
          source_note_ids: [figureB],
          source_note_ids_resolution: "explicit",
        },
      ],
    };
    const operationC = {
      ...draft.operations[0],
      operation_id: "cccccccc-cccc-4ccc-8ccc-cccccccccccc",
      payload: { text: "Proposal C" },
      source_refs: [
        {
          label: "panel A replicate",
          source_note_ids: [figureA],
          source_note_ids_resolution: "explicit",
        },
      ],
    };
    const figureDraft = {
      ...draft,
      context_packet: {
        source_artifacts: [
          {
            checksum: "stored-checksum-a",
            content_type: "image/png",
            filename: "panel-a.png",
            metadata: {
              evidence_capture_kind: "figure",
              evidence_content_hash: "evidence-hash-a",
              evidence_source_uri: "file:///analysis/output/panel-a.png",
              run_code_file: "notebooks/figure_one.ipynb",
              run_code_line: 18,
              run_code_region_hash: "region-hash-a",
              run_code_symbol: "render_panel",
              run_git_commit: "abc123",
              run_git_dirty: true,
              run_repo_remote_url:
                "https://sam:ghp_secret@github.com/example/research.git?token=also-secret#fragment",
            },
            note_id: figureA,
            type: "image",
          },
          {
            checksum: "stored-checksum-b",
            content_type: "image/jpeg",
            filename: "panel-b.jpg",
            metadata: {
              evidence_capture_kind: "figure",
              evidence_source_uri:
                "https://sam:source_secret@analysis.example/panel-b.jpg?signature=hidden",
              run_git_dirty: false,
            },
            note_id: figureB,
            type: "image",
          },
        ],
      },
      operations: [operationA, operationB, operationC],
      source_content_type: "image/png",
      source_filename: "panel-a.png",
      source_note_id: figureA,
      source_note_ids: [figureA, figureB],
    };
    const rawCalls = { [figureA]: 0, [figureB]: 0 };

    renderDraft(figureDraft, {
      routes: [
        {
          match: `/notes/${figureA}/raw`,
          response: () => {
            rawCalls[figureA] += 1;
            return binaryResponse({ body: "figure-a", contentType: "image/png" });
          },
        },
        {
          match: `/notes/${figureB}/raw`,
          response: () => {
            rawCalls[figureB] += 1;
            return binaryResponse({ body: "figure-b", contentType: "image/jpeg" });
          },
        },
        {
          match: `/graph-drafts/${draft.change_set_id}/operations/${operationA.operation_id}`,
          method: "PATCH",
          response: apiResponse({
            ...figureDraft,
            operations: [
              { ...operationA, status: "accepted" },
              operationB,
              operationC,
            ],
          }),
        },
      ],
    });

    const proposalAText = await screen.findByText("Proposal A", {
      selector: ".review-proposal-text",
    });
    const proposalA = proposalAText.closest(".review-proposal");
    const proposalB = screen
      .getByText("Proposal B", { selector: ".review-proposal-text" })
      .closest(".review-proposal");
    const proposalC = screen
      .getByText("Proposal C", { selector: ".review-proposal-text" })
      .closest(".review-proposal");

    expect(await within(proposalA).findByRole("img", { name: "Figure evidence: panel-a.png" }))
      .toBeInTheDocument();
    expect(within(proposalA).queryByRole("img", { name: "Figure evidence: panel-b.jpg" }))
      .not.toBeInTheDocument();
    expect(await within(proposalB).findByRole("img", { name: "Figure evidence: panel-b.jpg" }))
      .toBeInTheDocument();
    expect(within(proposalC).getByRole("img", { name: "Figure evidence: panel-a.png" }))
      .toBeInTheDocument();
    expect(within(proposalA).getByLabelText("Source region 1: panel A area"))
      .toBeInTheDocument();
    expect(within(proposalA).queryByLabelText("Source region 1: panel B area"))
      .not.toBeInTheDocument();

    expect(rawCalls).toEqual({ [figureA]: 1, [figureB]: 1 });
    expect(proposalA.querySelector(".source-artifact-code")).toHaveTextContent(
      "Generated by notebooks/figure_one.ipynb · render_panel · line 18"
    );
    expect(proposalB.querySelector(".source-artifact-code")).toHaveTextContent(
      "Source https://analysis.example/panel-b.jpg"
    );
    expect(proposalB).not.toHaveTextContent("source_secret");
    expect(proposalB).not.toHaveTextContent("signature=hidden");

    const detailsSummary = within(proposalA).getByText("Version & file details");
    const details = detailsSummary.closest("details");
    expect(details).not.toHaveAttribute("open");
    fireEvent.click(detailsSummary);
    expect(details).toHaveAttribute("open");
    expect(within(details).getByText("region-hash-a")).toBeInTheDocument();
    expect(within(details).getByText("Dirty working tree")).toBeInTheDocument();
    expect(within(details).getByText("stored-checksum-a")).toBeInTheDocument();
    expect(within(details).getByText("Captured bytes are not marked stale"))
      .toBeInTheDocument();
    expect(within(details).getByText("https://github.com/example/research.git"))
      .toBeInTheDocument();
    expect(details).not.toHaveTextContent("ghp_secret");
    expect(details).not.toHaveTextContent("also-secret");

    const expand = within(proposalA).getByRole("button", { name: "Expand panel-a.png" });
    expect(expand).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(expand);
    expect(within(proposalA).getByRole("button", { name: "Collapse panel-a.png" }))
      .toHaveAttribute("aria-expanded", "true");

    fireEvent.click(within(proposalA).getByRole("button", { name: "Accept" }));
    await waitFor(() => expect(within(proposalA).getByText("accepted")).toBeInTheDocument());
    expect(rawCalls).toEqual({ [figureA]: 1, [figureB]: 1 });
  });

  it("shows ambiguous legacy figures once and omits unrelated source artifacts", async () => {
    const draft = draftFixture();
    const figureId = "figure-note";
    const audioId = "audio-note";
    const ambiguousDraft = {
      ...draft,
      context_packet: {
        source_artifacts: [
          {
            content_type: "image/png",
            filename: "legacy-figure.png",
            metadata: {},
            note_id: figureId,
            type: "image",
          },
          {
            content_type: "audio/webm",
            filename: "voice.webm",
            metadata: {},
            note_id: audioId,
            type: "audio",
          },
        ],
      },
      operations: [
        {
          ...draft.operations[0],
          source_refs: [
            {
              label: "legacy capture bundle",
              source_note_ids: [figureId, audioId],
            },
          ],
        },
      ],
      source_content_type: "image/png",
      source_note_id: figureId,
      source_note_ids: [figureId, audioId],
    };
    let rawCalls = 0;

    renderDraft(ambiguousDraft, {
      routes: [
        {
          match: `/notes/${figureId}/raw`,
          response: () => {
            rawCalls += 1;
            return binaryResponse({ body: "figure", contentType: "image/png" });
          },
        },
      ],
    });

    const sharedHeading = await screen.findByText("Shared source evidence");
    const sharedEvidence = sharedHeading.closest("section");
    expect(await within(sharedEvidence).findByRole("img", {
      name: "Figure evidence: legacy-figure.png",
    })).toBeInTheDocument();
    expect(within(sharedEvidence).queryByText("voice.webm")).not.toBeInTheDocument();
    expect(rawCalls).toBe(1);

    const proposal = screen
      .getByText("Does sleep change courtship behavior?", {
        selector: ".review-proposal-text",
      })
      .closest(".review-proposal");
    expect(within(proposal).getByText("See shared source evidence above."))
      .toBeInTheDocument();
    expect(within(proposal).queryByText("Figure evidence")).not.toBeInTheDocument();
  });

  it("honors explicit ambiguity with one candidate and explains unavailable revision attachments", async () => {
    const draft = draftFixture();
    const figureId = "only-candidate-figure";
    const message =
      "Reviewer attachment previews are unavailable because revision attachments are not persisted.";
    const ambiguousDraft = {
      ...draft,
      context_packet: {
        review_attachment_evidence: {
          attachment_labels: ["corrected.png (image/png)"],
          message,
          reason: "revision_attachments_not_persisted",
          status: "unavailable",
        },
        source_artifacts: [
          {
            content_type: "image/png",
            filename: "original-figure.png",
            metadata: { evidence_capture_kind: "figure" },
            note_id: figureId,
            type: "image",
          },
        ],
      },
      operations: [
        {
          ...draft.operations[0],
          source_refs: [
            {
              label: "candidate source",
              source_note_ids: [figureId],
              source_note_ids_resolution: "ambiguous_bundle",
            },
          ],
        },
      ],
      source_content_type: "image/png",
      source_note_id: figureId,
      source_note_ids: [figureId],
    };

    renderDraft(ambiguousDraft, {
      routes: [
        {
          match: `/notes/${figureId}/raw`,
          response: binaryResponse({ body: "figure", contentType: "image/png" }),
        },
      ],
    });

    const sharedHeading = await screen.findByText("Shared source evidence");
    const sharedEvidence = sharedHeading.closest("section");
    expect(within(sharedEvidence).getByText(message)).toBeInTheDocument();
    expect(await within(sharedEvidence).findByRole("img", {
      name: "Figure evidence: original-figure.png",
    })).toBeInTheDocument();

    const proposal = screen
      .getByText("Does sleep change courtship behavior?", {
        selector: ".review-proposal-text",
      })
      .closest(".review-proposal");
    expect(within(proposal).getByText("See shared source evidence above."))
      .toBeInTheDocument();
    expect(within(proposal).queryByText("Figure evidence")).not.toBeInTheDocument();
  });

  it("bounds concurrent figure requests while loading a large evidence bundle", async () => {
    const draft = draftFixture();
    const figureIds = Array.from({ length: 6 }, (_, index) => `figure-${index}`);
    const resolvers = new Map();
    const startedIds = [];
    const routes = figureIds.map((figureId) => ({
      match: `/notes/${figureId}/raw`,
      response: () =>
        new Promise((resolve) => {
          startedIds.push(figureId);
          resolvers.set(figureId, resolve);
        }),
    }));
    const evidenceDraft = {
      ...draft,
      context_packet: {
        source_artifacts: figureIds.map((figureId, index) => ({
          content_type: "image/png",
          filename: `figure-${index}.png`,
          metadata: { evidence_capture_kind: "figure" },
          note_id: figureId,
          type: "image",
        })),
      },
      operations: [
        {
          ...draft.operations[0],
          source_refs: [
            {
              label: "all panels",
              source_note_ids: figureIds,
              source_note_ids_resolution: "explicit",
            },
          ],
        },
      ],
      source_note_ids: figureIds,
    };

    renderDraft(evidenceDraft, { routes });

    await screen.findByText("Does sleep change courtship behavior?", {
      selector: ".review-proposal-text",
    });
    await waitFor(() => expect(startedIds).toHaveLength(4));
    expect(startedIds).toEqual(figureIds.slice(0, 4));

    resolvers.get(figureIds[0])(
      binaryResponse({ body: "figure-0", contentType: "image/png" })
    );
    await waitFor(() => expect(startedIds).toHaveLength(5));
    resolvers.get(figureIds[1])(
      binaryResponse({ body: "figure-1", contentType: "image/png" })
    );
    await waitFor(() => expect(startedIds).toHaveLength(6));

    for (const figureId of figureIds.slice(2)) {
      resolvers.get(figureId)(
        binaryResponse({ body: figureId, contentType: "image/png" })
      );
    }
    await waitFor(() =>
      expect(screen.getAllByRole("img", { name: /Figure evidence:/ })).toHaveLength(6)
    );
  });

  it("explains pointer-only, stale, failed, and missing figure evidence", async () => {
    const draft = draftFixture();
    const pointerId = "pointer-note";
    const failedId = "failed-note";
    const missingId = "missing-note";
    const stateDraft = {
      ...draft,
      context_packet: {
        source_artifacts: [
          {
            content_type: "text/plain",
            filename: "oversize-figure.png",
            metadata: {
              evidence_capture_kind: "figure",
              evidence_source_uri: "file:///figures/oversize-figure.png",
              figure_no_preview: true,
              figure_review_bytes_stale: true,
            },
            note_id: pointerId,
            type: "file",
          },
          {
            content_type: "image/png",
            filename: "unavailable-figure.png",
            metadata: { evidence_capture_kind: "figure" },
            note_id: failedId,
            type: "image",
          },
          {
            content_type: "audio/webm",
            filename: "unrelated-audio.webm",
            metadata: {},
            note_id: "audio-note",
            type: "audio",
          },
        ],
      },
      operations: [
        {
          ...draft.operations[0],
          source_refs: [
            {
              label: "figure sources",
              source_note_ids: [pointerId, failedId, missingId],
              source_note_ids_resolution: "explicit",
            },
          ],
        },
      ],
      source_content_type: "",
      source_note_id: null,
      source_note_ids: [pointerId, failedId, missingId],
    };

    renderDraft(stateDraft, {
      routes: [
        {
          match: `/notes/${failedId}/raw`,
          response: errorResponse("asset unavailable", 503),
        },
      ],
    });

    expect(await screen.findByText("Preview unavailable — only a file pointer was captured."))
      .toBeInTheDocument();
    expect(screen.getByText(/Preview may be stale/)).toBeInTheDocument();
    expect(screen.getAllByText("file:///figures/oversize-figure.png")).toHaveLength(2);
    expect(await screen.findByText(/Figure preview could not be loaded/)).toBeInTheDocument();
    expect(screen.getByText("Source capture metadata is unavailable for this reference."))
      .toBeInTheDocument();
    expect(screen.getByText("Capture metadata unavailable")).toBeInTheDocument();

    const proposal = screen
      .getByText("Does sleep change courtship behavior?", {
        selector: ".review-proposal-text",
      })
      .closest(".review-proposal");
    expect(within(proposal).queryByText("unrelated-audio.webm")).not.toBeInTheDocument();
  });
});
