import * as React from "react";
import { noSuggestions, noCaptureSources, noDrafts, noDelegation, emptyQueues, reviewQueues } from "../test/background.js";

import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { vi } from "vitest";

import { FlashMessages } from "../shared/ui.jsx";
import { BatchCards, BatchReviewPage, PendingBatchBanner } from "./batches.jsx";
import { apiResponse, errorResponse, installFetchMock } from "../test/utils.js";

describe("PendingBatchBanner", () => {
  it("nudges the user to flesh out a meeting when a pending batch has meeting notes", async () => {
    installFetchMock([
      {
        match: "/batches?limit=5&mine=true",
        response: apiResponse([
          {
            change_set_id: "cs-meeting",
            status: "ready",
            source_note_count: 2,
            meeting_note_count: 1,
          },
        ]),
      },
    ]);

    render(<PendingBatchBanner token="token-1" navigate={vi.fn()} />);

    expect(
      await screen.findByText(/a meeting is waiting to be fleshed out/i)
    ).toBeInTheDocument();
  });

  it("shows the plain batch count when no meeting notes are present", async () => {
    installFetchMock([
      {
        match: "/batches?limit=5&mine=true",
        response: apiResponse([
          {
            change_set_id: "cs-1",
            status: "ready",
            source_note_count: 1,
            meeting_note_count: 0,
          },
        ]),
      },
    ]);

    render(<PendingBatchBanner token="token-1" navigate={vi.fn()} />);

    expect(await screen.findByText("1 daily review ready")).toBeInTheDocument();
  });

  it("deep-links Review to the meeting batch even when it is not first", async () => {
    const navigate = vi.fn();
    installFetchMock([
      {
        match: "/batches?limit=5&mine=true",
        response: apiResponse([
          {
            change_set_id: "cs-plain",
            status: "ready",
            source_note_count: 1,
            meeting_note_count: 0,
          },
          {
            change_set_id: "cs-meeting",
            status: "ready",
            source_note_count: 1,
            meeting_note_count: 2,
          },
        ]),
      },
    ]);

    render(<PendingBatchBanner token="token-1" navigate={navigate} />);

    fireEvent.click(await screen.findByRole("button", { name: "Review" }));
    expect(navigate).toHaveBeenCalledWith("/app/batches/cs-meeting");
  });
  it("reports a failed pending-batch lookup instead of hiding the banner", async () => {
    installFetchMock([
      {
        match: "/batches?limit=5&mine=true",
        response: errorResponse("Batch service unavailable", 503),
      },
    ]);

    render(<PendingBatchBanner token="token-1" navigate={vi.fn()} />);

    expect(
      await screen.findByText(
        "Could not load your daily reviews: Batch service unavailable"
      )
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Review" })).not.toBeInTheDocument();
  });
});

describe("BatchReviewPage", () => {
  function installGatedProjectQueues(extraRoutes = []) {
    const resolvers = { "project-a": [], "project-b": [] };
    installFetchMock([
      noCaptureSources("project-a"),
      noSuggestions("project-a"),
      ...noDrafts("project-a"),
      noCaptureSources("project-b"),
      noSuggestions("project-b"),
      ...noDrafts("project-b"),
      ...extraRoutes,
      {
        match: /^\/batches(\/runs)?\?project_id=project-(a|b)&/,
        response: (request) => {
          const projectId = request.url.match(/project_id=(project-[ab])/)[1];
          const isReadyQueue =
            request.url === `/batches?project_id=${projectId}&mine=true&limit=100&offset=0`;
          return new Promise((resolve) => {
            resolvers[projectId].push(() =>
              resolve(
                apiResponse(
                  isReadyQueue
                    ? [
                        {
                          change_set_id: `ready-${projectId}`,
                          project_id: projectId,
                          created_at: "2026-07-16T12:00:00Z",
                          operation_count: 0,
                          source_note_count: 1,
                          status: "ready",
                          summary: `Ready in ${projectId}`,
                        },
                      ]
                    : []
                )
              )
            );
          });
        },
      },
      {
        match: /^\/projects\/project-(a|b)\/graph-draft-batch-settings$/,
        response: () => apiResponse({ cadence_minutes: 1440, enabled: true }),
      },
    ]);
    const settle = async (projectId) => {
      await waitFor(() => expect(resolvers[projectId]).toHaveLength(4));
      resolvers[projectId].forEach((release) => release());
    };
    return { resolvers, settle };
  }

  function renderPage(selectedProjectId) {
    const props = {
      token: "token-1",
      projects: [
        { name: "Project A", project_id: "project-a" },
        { name: "Project B", project_id: "project-b" },
      ],
      onSelectedProjectChange: vi.fn(),
      navigate: vi.fn(),
      canManageGraph: true,
      canManageProject: false,
      setBusy: vi.fn(),
      setFlash: vi.fn(),
    };
    const view = render(<BatchReviewPage {...props} selectedProjectId={selectedProjectId} />);
    return {
      ...view,
      props,
      select: (projectId) =>
        view.rerender(<BatchReviewPage {...props} selectedProjectId={projectId} />),
    };
  }

  const flushResponses = async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    await new Promise((resolve) => setTimeout(resolve, 0));
  };

  it("opens older reviews in every queue and lists the owner's submissions only once", async () => {
    const batch = (id, status = "ready") => ({
      change_set_id: id.toLowerCase().replaceAll(" ", "-"), summary: id, project_id: "project-a", status,
      created_at: "2026-07-16T12:00:00Z", source_note_count: 1, operation_count: 2,
    });
    const ownSubmission = batch("My submission", "submitted");
    const queues = {
      ready: [batch("Latest review"), batch("Earlier review")],
      submitted: [ownSubmission, batch("Awaiting a colleague", "submitted")],
      commit: [batch("Team submission", "submitted"), ownSubmission],
      oversight: [batch("New unassigned"), batch("Old unassigned")],
    };
    installFetchMock([
      {
        match: /^\/batches\?/,
        response: ({ url }) => {
          const params = new URL(url, location.href).searchParams;
          const offset = Number(params.get("offset"));
          const queue = params.has("needs_commit") ? queues.commit
            : params.has("unassigned_oversight") ? queues.oversight
            : params.has("status") ? queues.submitted : queues.ready;
          // A server may cap the page size below the requested limit.
          return apiResponse(queue.slice(offset, offset + 1), 200, { limit: 1, offset, total: queue.length });
        },
      },
      ...emptyQueues(),
    ]);
    const page = renderPage("");
    await screen.findByText("Latest review");
    expect(screen.getAllByText("My submission")).toHaveLength(1);
    for (const review of [queues.ready[1], queues.submitted[1], ownSubmission, queues.oversight[1]]) {
      const card = screen.getByText(review.summary).closest("article");
      fireEvent.click(within(card).getByRole("button", { name: "Review batch" }));
      expect(page.props.navigate).toHaveBeenLastCalledWith(`/app/batches/${review.change_set_id}`);
    }
  });

  it.each([
    ["a service failure", errorResponse("Review service busy", 503)],
    ["a change in queue size", apiResponse([], 200, { limit: 1, offset: 1, total: 1 })],
    ["a review from another project", { project_id: "project-b", change_set_id: "other" }],
    ["a repeated review after the queue shifted", { project_id: "project-a", change_set_id: "first" }],
  ])("keeps other queues open and retries after %s on a later page", async (_, failure) => {
    const first = { project_id: "project-a", change_set_id: "first", summary: "New review" };
    const last = { project_id: "project-a", change_set_id: "last", summary: "Recovered review" };
    const approval = {
      project_id: "project-a", change_set_id: "team", summary: "Needs my approval", status: "submitted",
    };
    const ready = "/batches?project_id=project-a&mine=true&limit=100";
    const nextPage = (review) => apiResponse([review], 200, { limit: 1, offset: 1, total: 2 });
    installFetchMock([
      {
        match: `${ready}&offset=0`,
        response: apiResponse([first], 200, { limit: 1, offset: 0, total: 2 }),
      },
      {
        match: `${ready}&offset=1`,
        response: [
          failure.change_set_id ? nextPage({ ...failure, summary: "Stale review" }) : failure,
          nextPage(last),
        ],
      },
      {
        match: "/batches?project_id=project-a&needs_commit=true&limit=100&offset=0",
        response: apiResponse([approval]),
      },
      ...emptyQueues("project-a"),
      noCaptureSources("project-a"),
    ]);
    renderPage("project-a");
    expect(await screen.findByText("Needs my approval")).toBeVisible();
    expect(screen.getByRole("alert")).toHaveTextContent(/Review service busy|Could not verify|list changed/);
    expect(screen.queryByText("Stale review")).toBeNull();
    expect(screen.queryByText("No daily reviews need your response.")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Retry loading daily reviews" }));
    expect(await screen.findByText("Recovered review")).toBeVisible();
    expect(screen.getAllByText("New review")).toHaveLength(1);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("keeps runs for another project out of Recent Runs and retries in place", async () => {
    const run = { status: "ready", run_id: "last", project_id: "project-a", summary: "Lab review" };
    installFetchMock([
      {
        match: "/batches/runs?project_id=project-a&mine=true&limit=20",
        response: [
          apiResponse([{ ...run, project_id: "project-b", summary: "Other lab review" }]),
          apiResponse([run]),
        ],
      },
      ...emptyQueues("project-a"),
      noCaptureSources("project-a"),
    ]);
    renderPage("project-a");
    expect(await screen.findByText("No daily reviews need your response.")).toBeVisible();
    expect(screen.queryByText("Other lab review")).toBeNull();
    expect(screen.queryByText("No batch runs recorded.")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Retry loading daily reviews" }));
    expect(await screen.findByText("Lab review")).toBeVisible();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("distinguishes a failed draft lookup from an empty inbox and recovers in place", async () => {
    installFetchMock([
      {
        match: /^\/graph-drafts\?.*status=ready/,
        response: [
          errorResponse("Drafts offline", 503),
          apiResponse([{ project_id: "project-a", change_set_id: "draft-1", draft_mode: "graph_context", summary: "From a photo" }]),
        ],
      },
      ...emptyQueues("project-a"),
      noCaptureSources("project-a"),
    ]);
    const page = renderPage("project-a");
    expect(await screen.findByText(/Drafts offline/)).toBeVisible();
    expect(screen.queryByText("No single-capture drafts are waiting for review.")).toBeNull();
    expect(await screen.findByText("No daily reviews need your response.")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Retry loading drafts" }));
    fireEvent.click(await screen.findByRole("button", { name: "Review draft" }));
    expect(page.props.navigate).toHaveBeenCalledWith("/app/graph-drafts/draft-1?return_to=%2Fapp%2Fbatches");
    expect(screen.queryByText(/Drafts offline/)).toBeNull();
  });

  it("ignores late queue responses for a previously selected project", async () => {
    const { settle } = installGatedProjectQueues();
    const page = renderPage("project-a");
    page.select("project-b");

    await settle("project-b");
    expect(await screen.findByText("Ready in project-b")).toBeInTheDocument();

    await settle("project-a");
    await flushResponses();

    expect(screen.getByText("Ready in project-b")).toBeInTheDocument();
    expect(screen.queryByText("Ready in project-a")).not.toBeInTheDocument();
  });

  it("removes the previous project's review actions when the next queue fails to load", async () => {
    installFetchMock([
      {
        match: "/batches?project_id=project-a&mine=true&limit=100&offset=0",
        response: apiResponse([{
          project_id: "project-a", change_set_id: "batch-a", summary: "Ready in A", status: "ready",
          created_at: "2026-07-16T12:00:00Z", source_note_count: 1, operation_count: 2,
        }]),
      },
      {
        match: "/batches?project_id=project-b&mine=true&limit=100&offset=0",
        response: errorResponse("Queue unavailable", 503),
      },
      ...emptyQueues("project-a"),
      ...emptyQueues("project-b"),
      noCaptureSources("project-a"),
      noCaptureSources("project-b"),
    ]);
    const page = renderPage("project-a");
    expect(await screen.findByText("Ready in A")).toBeVisible();
    expect(screen.getByRole("button", { name: "Review batch" })).toBeEnabled();
    page.select("project-b");
    await waitFor(() => expect(screen.queryByText("Loading...")).toBeNull());
    expect(screen.getByLabelText("Project")).toHaveValue("project-b");
    expect(screen.queryByText("Ready in A")).toBeNull();
    expect(screen.queryByRole("button", { name: "Review batch" })).toBeNull();
  });

  it("keeps the current project's loading state when a stale load settles", async () => {
    const { settle } = installGatedProjectQueues();
    const page = renderPage("project-a");
    expect(screen.getByText("Loading...")).toBeInTheDocument();
    page.select("project-b");

    await settle("project-a");
    await flushResponses();

    expect(screen.getByText("Loading...")).toBeInTheDocument();
    expect(screen.queryByText("Ready in project-a")).not.toBeInTheDocument();

    await settle("project-b");
    expect(await screen.findByText("Ready in project-b")).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByText("Loading...")).not.toBeInTheDocument());
  });

  it.each([
    [{ status: "pending" }, "status", /queued/i],
    [{ status: "running" }, "status", /in progress/i],
    [{ status: "failed", summary: "Draft failed." }, "alert", /Draft failed/],
    [{ status: "ready", project_id: "project-b", change_set_id: "other" }, "alert", /could not verify/i],
  ])("reports the actual Run now outcome for %j and allows a fresh attempt", async (run, role, message) => {
    installFetchMock([
      ...emptyQueues("project-a"),
      noCaptureSources("project-a"),
      {
        match: "/batches/run-now",
        method: "POST",
        response: [
          apiResponse({ project_id: "project-a", summary: "", ...run }, 201),
          apiResponse({ project_id: "project-a", status: "ready", change_set_id: "draft-a" }, 201),
        ],
      },
    ]);
    const navigate = vi.fn();
    function Review() {
      const [flash, update] = React.useState({});
      const setFlash = React.useCallback((status, error) => update({ status, error }), []);
      return (
        <>
          <FlashMessages message={flash.status} error={flash.error} />
          <BatchReviewPage token="token-1" projects={[{ project_id: "project-a", name: "Project A" }]}
            selectedProjectId="project-a" canManageGraph onSelectedProjectChange={() => {}}
            setBusy={() => {}} setFlash={setFlash} navigate={navigate} />
        </>
      );
    }
    render(<Review />);
    const button = await screen.findByRole("button", { name: "Run now" });
    await waitFor(() => expect(button).toBeEnabled());
    fireEvent.click(button);
    expect(await screen.findByRole(role)).toHaveTextContent(message);
    fireEvent.click(button);
    await waitFor(() => expect(navigate).toHaveBeenCalledExactlyOnceWith("/app/batches/draft-a"));
  });

  it("reloads the queues and opens the drafted batch after run now", async () => {
    const { resolvers, settle } = installGatedProjectQueues([
      {
        match: "/batches/run-now",
        method: "POST",
        response: (request) => {
          expect(JSON.parse(request.init.body)).toEqual({ project_id: "project-a" });
          return apiResponse({ project_id: "project-a", status: "ready", change_set_id: "cs-from-a", summary: "Drafted A" });
        },
      },
    ]);
    const page = renderPage("project-a");
    await settle("project-a");
    expect(await screen.findByText("Ready in project-a")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("button", { name: "Run now" })).toBeEnabled());

    fireEvent.click(screen.getByRole("button", { name: "Run now" }));
    await waitFor(() => expect(resolvers["project-a"]).toHaveLength(8));
    resolvers["project-a"].slice(4).forEach((release) => release());

    await waitFor(() =>
      expect(page.props.navigate).toHaveBeenCalledWith("/app/batches/cs-from-a")
    );
    expect(page.props.setBusy).toHaveBeenLastCalledWith(false);
  });

  it("does not reload or report a run-now result after the user switches projects", async () => {
    let releaseRun = null;
    const { resolvers, settle } = installGatedProjectQueues([
      {
        match: "/batches/run-now",
        method: "POST",
        response: () =>
          new Promise((resolve) => {
            releaseRun = (body) => resolve(apiResponse(body));
          }),
      },
    ]);
    const page = renderPage("project-a");
    await settle("project-a");
    expect(await screen.findByText("Ready in project-a")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("button", { name: "Run now" })).toBeEnabled());

    fireEvent.click(screen.getByRole("button", { name: "Run now" }));
    await waitFor(() => expect(releaseRun).toBeTypeOf("function"));
    page.select("project-b");
    await settle("project-b");
    expect(await screen.findByText("Ready in project-b")).toBeInTheDocument();

    releaseRun({ project_id: "project-a", status: "ready", change_set_id: "cs-from-a", summary: "Drafted A" });
    await flushResponses();
    await flushResponses();

    // Project A's run must not reload A's queues over B's, nor navigate away.
    expect(resolvers["project-a"]).toHaveLength(4);
    expect(screen.getByText("Ready in project-b")).toBeInTheDocument();
    expect(screen.queryByText("Ready in project-a")).not.toBeInTheDocument();
    expect(page.props.navigate).not.toHaveBeenCalled();
    expect(page.props.setFlash).toHaveBeenLastCalledWith(
      "Daily review run for Project A finished. Select it to see the results."
    );
    expect(page.props.setBusy).toHaveBeenLastCalledWith(false);
  });

  it("shows distinct personal, waiting, and owner-commit queues", async () => {
    installFetchMock([
      noSuggestions("project-1"),
      noCaptureSources("project-1"),
      noDelegation("project-1"),
      ...noDrafts("project-1"),
      {
        match: "/batches?project_id=project-1&mine=true&limit=100&offset=0",
        response: apiResponse([
          {
            project_id: "project-1", change_set_id: "ready-1",
            created_at: "2026-07-16T12:00:00Z",
            operations: [],
            source_note_count: 1,
            status: "ready",
            summary: "Ready for this reviewer",
          },
        ]),
      },
      {
        match: "/batches?project_id=project-1&mine=true&status=submitted&limit=100&offset=0",
        response: apiResponse([
          {
            project_id: "project-1", change_set_id: "waiting-1",
            created_at: "2026-07-16T12:00:00Z",
            operations: [],
            source_note_count: 1,
            status: "submitted",
            summary: "Waiting for project review",
          },
          {
            project_id: "project-1", change_set_id: "commit-1",
            created_at: "2026-07-16T12:00:00Z",
            operations: [],
            source_note_count: 1,
            status: "submitted",
            summary: "Needs owner commit",
          },
        ]),
      },
      {
        match: "/batches?project_id=project-1&needs_commit=true&limit=100&offset=0",
        response: apiResponse([
          {
            project_id: "project-1", change_set_id: "commit-1",
            created_at: "2026-07-16T12:00:00Z",
            operations: [],
            source_note_count: 1,
            status: "submitted",
            summary: "Needs owner commit",
          },
        ]),
      },
      {
        match:
          "/batches?project_id=project-1&unassigned_oversight=true&limit=100&offset=0",
        response: apiResponse([
          {
            project_id: "project-1", change_set_id: "legacy-1",
            created_at: "2026-07-16T12:00:00Z",
            operations: [],
            source_note_count: 1,
            status: "changes_requested",
            summary: "Legacy unassigned review",
          },
        ]),
      },
      {
        match: "/batches/runs?project_id=project-1&mine=true&limit=20",
        response: apiResponse([]),
      },
      {
        match: "/projects/project-1/graph-draft-batch-settings",
        response: apiResponse({
          cadence_minutes: 1440,
          email_notifications_enabled: false,
          enabled: false,
          next_run_at: null,
          notification_email: null,
          project_id: "project-1",
          run_at_local_time: "18:00",
          settings_id: "settings-1",
          timezone_name: "America/New_York",
          user_id: "reviewer-1",
        }),
      },
    ]);

    render(
      <BatchReviewPage
        token="token-1"
        projects={[{ name: "Project One", project_id: "project-1" }]}
        selectedProjectId="project-1"
        onSelectedProjectChange={vi.fn()}
        navigate={vi.fn()}
        canManageGraph={true}
        canManageProject={true}
        setBusy={vi.fn()}
        setFlash={vi.fn()}
      />
    );

    expect(await screen.findByText("Ready for this reviewer")).toBeInTheDocument();
    expect(screen.getByText("Waiting for project review")).toBeInTheDocument();
    expect(screen.getAllByText("Needs owner commit")).toHaveLength(1);
    expect(screen.getByText("Legacy unassigned review")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Ready for you" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Waiting on others" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Needs commit" })).toBeInTheDocument();
    expect(
      screen.getByRole("heading", { name: "Unassigned project oversight" })
    ).toBeInTheDocument();
  });

  it("shows the owner what AI may apply on its own, loaded from the project default", async () => {
    installFetchMock([
      noSuggestions("project-1"),
      {
        match: /^\/batches(\/runs)?\?project_id=project-1&/,
        response: apiResponse([]),
      },
      { match: /^\/graph-drafts\?/, response: apiResponse([]) },
      { match: /^\/projects\/project-1\/coverage/, response: apiResponse({ capture_sources: [] }) },
      {
        match: "/projects/project-1/graph-draft-batch-settings",
        response: apiResponse({
          cadence_minutes: 1440,
          enabled: false,
          external_context_policy: "own_notes_only",
          project_id: "project-1",
          review_email_available: false,
          run_at_local_time: "18:00",
          settings_id: "settings-1",
          timezone_name: "America/New_York",
          user_id: "reviewer-1",
        }),
      },
      {
        match: "/projects/project-1/graph-draft-batch-settings/project-default",
        response: apiResponse({
          delegated_curation: "organize",
          delegated_curation_granted_at: "2026-09-01T09:00:00Z",
          delegated_curation_granted_by: "owner-1",
          project_id: "project-1",
          settings_id: "settings-default",
          user_id: null,
        }),
      },
    ]);

    const props = {
      token: "token-1",
      projects: [{ name: "Project One", project_id: "project-1" }],
      selectedProjectId: "project-1",
      onSelectedProjectChange: vi.fn(),
      navigate: vi.fn(),
      canManageGraph: true,
      setBusy: vi.fn(),
      setFlash: vi.fn(),
    };
    const { rerender } = render(<BatchReviewPage {...props} canManageProject />);

    expect(
      await screen.findByRole("heading", { name: "What AI may apply on its own" })
    ).toBeInTheDocument();
    await waitFor(() =>
      expect(screen.getByLabelText("Delegated curation")).toHaveValue("organize")
    );
    expect(screen.getByText(/^Granted /)).toBeInTheDocument();

    await act(async () => {
      rerender(<BatchReviewPage {...props} canManageProject={false} />);
    });
    expect(screen.getByRole("heading", { name: "Your cadence" })).toBeVisible();
    expect(
      screen.queryByRole("heading", { name: "What AI may apply on its own" })
    ).not.toBeInTheDocument();
  });

  it("saves cadence as the reviewer's personal run-due settings", async () => {
    let settingsBody = null;
    installFetchMock([
      noSuggestions("project-1"),
      noCaptureSources("project-1"),
      noDelegation("project-1"),
      ...noDrafts("project-1"),
      ...reviewQueues("project-1", { oversight: true }),
      {
        match: "/projects/project-1/graph-draft-batch-settings",
        response: [
          apiResponse({
            cadence_minutes: 720,
            enabled: false,
            next_run_at: null,
            project_id: "project-1",
            run_at_local_time: "06:00",
            settings_id: "settings-1",
            timezone_name: "America/New_York",
          }),
          apiResponse({
            cadence_minutes: 1440,
            enabled: true,
            next_run_at: "2026-06-25T22:00:00Z",
            project_id: "project-1",
            run_at_local_time: "18:00",
            settings_id: "settings-1",
            timezone_name: "America/New_York",
          }),
        ],
      },
      {
        match: "/projects/project-1/graph-draft-batch-settings",
        method: "PATCH",
        response: (request) => {
          settingsBody = JSON.parse(request.init.body);
          return apiResponse({
            ...settingsBody,
            next_run_at: "2026-06-25T22:00:00Z",
            project_id: "project-1",
            settings_id: "settings-1",
          });
        },
      },
    ]);

    render(
      <BatchReviewPage
        token="token-1"
        projects={[{ name: "Project One", project_id: "project-1" }]}
        selectedProjectId="project-1"
        onSelectedProjectChange={vi.fn()}
        navigate={vi.fn()}
        canManageGraph={true}
        canManageProject={true}
        setBusy={vi.fn()}
        setFlash={vi.fn()}
      />
    );

    expect(await screen.findByRole("heading", { name: "Your cadence" })).toBeInTheDocument();
    // Wait for the settings GET to populate the form before interacting. The
    // "Enabled" checkbox defaults to checked but loads unchecked, so clicking
    // before the async load resolves lets the load clobber the toggle (the
    // request would then carry enabled: false and the save assertion flakes).
    const enabledCheckbox = screen.getByLabelText("Enabled");
    await waitFor(() => expect(enabledCheckbox).not.toBeChecked());
    fireEvent.click(enabledCheckbox);
    fireEvent.change(screen.getByLabelText("Cadence"), { target: { value: "1440" } });
    fireEvent.change(screen.getByLabelText("Local run time"), { target: { value: "18:00" } });
    fireEvent.click(screen.getByRole("button", { name: "Save cadence" }));

    await waitFor(() => {
      expect(settingsBody).toEqual({
        cadence_minutes: 1440,
        email_notifications_enabled: false,
        enabled: true,
        external_context_policy: "own_notes_only",
        notification_email: null,
        run_at_local_time: "18:00",
        timezone_name: "America/New_York",
      });
    });
    expect(await screen.findByText(/^Next run:/)).toBeVisible();
  });
});

describe("BatchReviewPage drafts from captures", () => {
  it("opens a capture draft behind a full page of batch drafts with a way back", async () => {
    const navigate = vi.fn();
    const ready = [
      ...Array.from({ length: 50 }, (_, index) => ({
        project_id: "project-1", change_set_id: `batch-${index}`,
        created_at: "2026-07-16T13:00:00Z",
        draft_mode: "graph_batch",
        status: "ready",
        summary: "A batch that belongs in the queues above",
      })),
      {
        project_id: "project-1", change_set_id: "note-draft-1",
        created_at: "2026-07-16T12:00:00Z",
        draft_mode: "graph_context",
        status: "ready",
        summary: "Whiteboard photo suggests a control question",
      },
    ];
    installFetchMock([
      noSuggestions("project-1"),
      noCaptureSources("project-1"),
      { match: /^\/batches/, response: apiResponse([]) },
      {
        match: /graph-draft-batch-settings$/,
        response: apiResponse({ cadence_minutes: 1440, enabled: true }),
      },
      {
        match: /^\/graph-drafts\?.*status=ready/,
        response: ({ url }) => {
          const params = new URL(url, location.href).searchParams;
          const offset = Number(params.get("offset"));
          const limit = Number(params.get("limit")) || 50;
          return apiResponse(ready.slice(offset, offset + limit), 200, { offset, limit, total: ready.length });
        },
      },
      {
        match: /^\/graph-drafts\?.*status=changes_requested/,
        response: apiResponse([
          {
            project_id: "project-1", change_set_id: "onboarding-1",
            created_at: "2026-07-16T14:00:00Z",
            draft_mode: "graph_context",
            purpose: "member_checkpoint_alignment",
            status: "changes_requested",
            summary: "Onboarding alignment, reviewed elsewhere",
          },
        ]),
      },
    ]);

    render(
      <BatchReviewPage
        token="token-1"
        projects={[{ name: "Project One", project_id: "project-1" }]}
        selectedProjectId="project-1"
        onSelectedProjectChange={vi.fn()}
        navigate={navigate}
        canManageGraph={true}
        canManageProject={false}
        setBusy={vi.fn()}
        setFlash={vi.fn()}
      />
    );

    expect(await screen.findByText("Whiteboard photo suggests a control question")).toBeInTheDocument();
    expect(screen.queryByText("A batch that belongs in the queues above")).not.toBeInTheDocument();
    expect(screen.queryByText("Onboarding alignment, reviewed elsewhere")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Review draft" }));
    expect(navigate).toHaveBeenCalledWith("/app/graph-drafts/note-draft-1?return_to=%2Fapp%2Fbatches");
  });
});


describe("BatchCards", () => {
  it("shows a deferred count on batch cards when proposals were deferred", () => {
    render(
      <BatchCards
        batches={[
          {
            change_set_id: "cs-deferred",
            created_at: "2026-07-16T12:00:00Z",
            deferred_count: 2,
            operation_count: 5,
            source_note_count: 3,
            status: "ready",
            summary: "Two proposals were set aside for later.",
          },
          {
            change_set_id: "cs-plain",
            created_at: "2026-07-16T12:00:00Z",
            deferred_count: 0,
            operation_count: 1,
            source_note_count: 1,
            status: "ready",
            summary: "Nothing deferred.",
          },
        ]}
        emptyMessage="No batches"
        navigate={vi.fn()}
      />
    );

    expect(screen.getByText("2 deferred")).toBeInTheDocument();
    expect(screen.getByText("5 ops")).toBeInTheDocument();
    expect(screen.queryByText("0 deferred")).not.toBeInTheDocument();
  });
});

describe("BatchReviewPage stale capture machines", () => {
  const staleNotice =
    "lab-tracker on the machine watching `fly_walking_data` (rig-7) is behind this server.";
  const figureNotice =
    "lab-tracker in an analysis-repo environment on `rig-7` is behind this server.";
  const laptopNotice = "lab-tracker on `laptop` is behind this server.";

  function coverage(projectId, captureSources) {
    return apiResponse({
      archived_unreviewed_count: 0,
      capture_sources: captureSources,
      capture_sources_truncated: false,
      open_clarification_requests: 0,
      pending_change_sets: 0,
      project_id: projectId,
      server_release: { revision: null, version: "0.5.0" },
      unplaced_count: 0,
      unreviewed_count: 0,
    });
  }

  function coverageRoute(captureSources) {
    return { match: "/projects/project-a/coverage", response: coverage("project-a", captureSources) };
  }

  function source(installId, hostLabel, updateNotice, adapter = "lt-watch") {
    return {
      capture_host_label: hostLabel,
      capture_install_id: installId,
      evidence_adapter: adapter,
      evidence_source_provider: "local-folder",
      last_capture_at: "2026-09-27T10:00:00Z",
      note_count: 1,
      release_status: updateNotice ? "behind" : "current",
      update_recommended: Boolean(updateNotice),
      update_notice: updateNotice,
    };
  }

  function reviewPage(selectedProjectId) {
    return (
      <BatchReviewPage
        token="token-1"
        projects={[
          { name: "Project A", project_id: "project-a" },
          { name: "Project B", project_id: "project-b" },
        ]}
        selectedProjectId={selectedProjectId}
        onSelectedProjectChange={vi.fn()}
        navigate={vi.fn()}
        canManageGraph={true}
        canManageProject={false}
        setBusy={vi.fn()}
        setFlash={vi.fn()}
      />
    );
  }

  function renderReview(selectedProjectId) {
    return render(reviewPage(selectedProjectId));
  }

  function deferred() {
    let resolve;
    const promise = new Promise((settle) => {
      resolve = settle;
    });
    return { promise, resolve };
  }

  // One macrotask: every promise continuation queued before it has run.
  const nextMacrotask = () => new Promise((resolve) => setTimeout(resolve, 0));

  // A coverage response that reports when the component has read its body,
  // so a test can wait for a positive signal instead of a fixed timer count.
  function observedCoverage(projectId, captureSources) {
    const read = deferred();
    const response = coverage(projectId, captureSources);
    return {
      read: read.promise,
      response: {
        ...response,
        json: async () => {
          const payload = await response.json();
          read.resolve();
          return payload;
        },
      },
    };
  }

  it("names each machine whose client is behind the server", async () => {
    installFetchMock([
      ...emptyQueues("project-a"),
      coverageRoute([
        source("install-a", "rig-7", staleNotice),
        source("install-b", "laptop", null),
      ]),
    ]);
    renderReview("project-a");

    expect(
      await screen.findByText("A capture client needs a lab-tracker update")
    ).toBeInTheDocument();
    expect(screen.getByText(staleNotice)).toBeInTheDocument();
    expect(screen.queryByText(/laptop/)).not.toBeInTheDocument();
  });

  it("lists every stale environment on one machine with its own notice", async () => {
    installFetchMock([
      ...emptyQueues("project-a"),
      coverageRoute([
        source("install-a", "rig-7", figureNotice, "lab-tracker-client-figure"),
        source("install-a", "rig-7", staleNotice, "lt-watch"),
      ]),
    ]);
    renderReview("project-a");

    expect(
      await screen.findByText("2 capture clients need a lab-tracker update")
    ).toBeInTheDocument();
    expect(screen.getByText(figureNotice)).toBeInTheDocument();
    expect(screen.getByText(staleNotice)).toBeInTheDocument();
  });

  it("stays silent when every machine is current", async () => {
    const observed = observedCoverage("project-a", [source("install-b", "laptop", null)]);
    installFetchMock([
      ...emptyQueues("project-a"),
      { match: "/projects/project-a/coverage", response: observed.response },
    ]);
    renderReview("project-a");

    // Inside act, the state update that follows the read is flushed before
    // act returns, whatever the scheduler's timing.
    await act(async () => {
      await observed.read;
      await nextMacrotask();
    });
    expect(screen.queryByText(/needs? a lab-tracker update/)).not.toBeInTheDocument();
    expect(screen.queryByText(/Could not check capture machines/)).not.toBeInTheDocument();
  });

  it("does not ask about machines without a selected project", async () => {
    const fetchMock = installFetchMock(emptyQueues());
    renderReview("");
    await act(async () => {
      await nextMacrotask();
    });

    expect(fetchMock.mock.calls.some(([url]) => String(url).includes("/coverage"))).toBe(
      false
    );
  });

  it("drops a project's stale machines when the selected project changes", async () => {
    const lateProjectA = deferred();
    const nextProjectB = deferred();
    const staleA = coverage("project-a", [source("install-a", "rig-7", staleNotice)]);
    const staleB = coverage("project-b", [source("install-b", "laptop", laptopNotice)]);
    installFetchMock([
      ...emptyQueues("project-a"),
      ...emptyQueues("project-b"),
      { match: "/projects/project-a/coverage", response: [lateProjectA.promise, staleA] },
      { match: "/projects/project-b/coverage", response: [staleB, nextProjectB.promise] },
    ]);
    const view = renderReview("project-a");

    // Project A's check is still in flight when project B is selected.
    view.rerender(reviewPage("project-b"));
    expect(await screen.findByText(laptopNotice)).toBeInTheDocument();
    await act(async () => lateProjectA.resolve(staleA));
    expect(screen.queryByText(staleNotice)).not.toBeInTheDocument();
    expect(screen.getByText(laptopNotice)).toBeInTheDocument();

    // A banner already shown for project A is cleared as soon as project B is
    // selected, before B's own check answers.
    view.rerender(reviewPage("project-a"));
    expect(await screen.findByText(staleNotice)).toBeInTheDocument();
    await act(async () => view.rerender(reviewPage("project-b")));
    expect(screen.queryByText(staleNotice)).not.toBeInTheDocument();
    expect(screen.queryByText(laptopNotice)).not.toBeInTheDocument();

    await act(async () => nextProjectB.resolve(staleB));
    expect(await screen.findByText(laptopNotice)).toBeVisible();
    expect(screen.queryByText(staleNotice)).not.toBeInTheDocument();
  });

  it("reports a failed check without hiding the queues", async () => {
    installFetchMock([
      ...emptyQueues("project-a"),
      {
        match: "/projects/project-a/coverage",
        response: errorResponse("boom", 500),
      },
    ]);
    renderReview("project-a");

    expect(
      await screen.findByText(/Could not check capture machines for updates/)
    ).toBeInTheDocument();
    expect(screen.getByText("Ready for you")).toBeInTheDocument();
  });
});
