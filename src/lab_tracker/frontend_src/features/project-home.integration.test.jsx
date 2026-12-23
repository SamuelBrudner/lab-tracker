import * as React from "react";
import {
  button, change, click, field, firstProject, fixtureId, openWorkspace, secondProject,
} from "../test/workspace.jsx";
import { emptyRoster, emptyWorkspace, emptySummary, mobilePanels } from "../test/background.js";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { App } from "../app-shell.jsx";
import { buildApiPath } from "../shared/api.js";
import { TOKEN_STORAGE_KEY } from "../shared/constants.js";
import { errorResponse, installAppFetchMock } from "../test/utils.js";
import {
  activeSessionsPath,
  apiResponse,
  committedAnalysesPath,
  datasetListPath,
  note,
  noteCountPath,
  paged,
  project,
  projectMembersPath,
  projectsPath,
  question,
  questionListPath,
  recentNotesPath,
  requestedUrls,
  session,
} from "../test/fixtures.js";

const localAdmin = {
  match: "/auth/me",
  response: apiResponse({ role: "admin", username: "local-tester" }, 200, { auth_enabled: false }),
};

describe("Project selection and access", () => {
  it("loads projects without a token when local auth is disabled", async () => {
    const fetchMock = installAppFetchMock([
      localAdmin,
      {
        match: projectsPath,
        response: apiResponse([project("project-1", "Temporal odor project")]),
      },
      {
        match: questionListPath("project-1"),
        response: paged([question({ projectId: "project-1", text: "Odor timing?" })]),
      },
      ...emptyWorkspace("project-1"),
    ]);

    render(<App />);

    const selector = await screen.findByLabelText("Active project");
    await waitFor(() => expect(selector).toHaveValue("project-1"));
    expect(screen.getAllByText("Temporal odor project").length).toBeGreaterThan(0);
    await waitFor(() => expect(screen.getAllByText("Odor timing?").length).toBeGreaterThan(0));
    expect(requestedUrls(fetchMock)).toContain(projectsPath);
  });

  it("mounts the capture health card on the home page for the active project", async () => {
    installAppFetchMock([
      localAdmin,
      {
        match: projectsPath,
        response: apiResponse([project("project-1", "Temporal odor project")]),
      },
      {
        match: "/projects/project-1/coverage",
        response: apiResponse({
          project_id: "project-1",
          unreviewed_count: 1,
          unplaced_count: 0,
          archived_unreviewed_count: 0,
          pending_change_sets: 0,
          open_clarification_requests: 0,
          server_release: { version: "0.5.0", revision: null },
          capture_sources: [
            {
              evidence_source_provider: "local-folder",
              evidence_adapter: "lt-watch-files",
              capture_install_id: "install-a",
              capture_host_label: "rig-2",
              note_count: 1,
              last_capture_at: "2026-09-20T09:00:00Z",
              recent_note_count: 0,
              staged_unreviewed_count: 1,
              quiet: true,
              release_status: "current",
            },
          ],
          capture_sources_truncated: false,
          recent_days: 7,
          quiet_window_days: 30,
          quiet_source_count: 1,
        }),
      },
      ...emptyWorkspace("project-1"),
    ]);

    render(<App />);

    const card = await screen.findByRole("article", { name: "Capture health" });
    await waitFor(() => expect(card).toHaveTextContent("Watch folder on rig-2"));
    expect(card).toHaveTextContent("1 gone quiet");
  });

  it("shows portfolio home for multi-project local auth sessions", async () => {
    const portfolioPath = buildApiPath("/portfolio/summary", { limit: 100, offset: 0 });
    const fetchMock = installAppFetchMock([
      localAdmin,
      {
        match: projectsPath,
        response: apiResponse([
          project("project-1", "Temporal odor"),
          project("project-2", "Fly behavior"),
        ]),
      },
      {
        match: questionListPath("project-1"),
        response: paged([question({ projectId: "project-1", text: "Odor timing?" })]),
      },
      ...emptyWorkspace("project-1"),
      ...emptyWorkspace("project-2"),
      {
        match: portfolioPath,
        response: paged([
          {
            project_count: 2,
            project_group: { group_id: "group-1", name: "Olfaction lab" },
            projects: [
              {
                committed_dataset_count: 1,
                draft_dataset_count: 0,
                last_activity_at: "2026-06-12T12:00:00Z",
                name: "Temporal odor",
                open_question_count: 2,
                owners: [{ user_id: "owner-1", username: "maya" }],
                project_id: "project-1",
                staged_analysis_count: 1,
                status: "active",
                triage_flags: [
                  {
                    count: 2,
                    key: "unanswered_questions",
                    label: "Unanswered questions",
                    severity: "warning",
                  },
                  {
                    count: 1,
                    key: "overdue_goals",
                    label: "Overdue goals",
                    severity: "critical",
                  },
                ],
                unreviewed_claim_count: 1,
              },
              {
                committed_dataset_count: 0,
                draft_dataset_count: 1,
                last_activity_at: "2026-06-11T12:00:00Z",
                name: "Fly behavior",
                open_question_count: 0,
                owners: [],
                project_id: "project-2",
                staged_analysis_count: 0,
                status: "active",
                triage_flags: [],
                unreviewed_claim_count: 0,
              },
            ],
          },
        ]),
      },
    ]);

    render(<App />);

    expect(await screen.findByRole("heading", { name: "Portfolio Home" })).toBeInTheDocument();
    expect(await screen.findByText("Olfaction lab")).toBeInTheDocument();
    expect(screen.getByText("Local single-user mode: per-trainee differentiation is unavailable until multi-user auth is enabled.")).toBeInTheDocument();
    expect(screen.getByText("Unanswered questions: 2")).toBeInTheDocument();
    expect(screen.getByText("Overdue goals: 1")).toBeInTheDocument();
    expect(screen.getByText("No triage flags")).toBeInTheDocument();
    expect(screen.getByText("Owners: maya")).toBeInTheDocument();
    expect(requestedUrls(fetchMock)).toContain(portfolioPath);

    fireEvent.click(screen.getAllByRole("button", { name: "Open project" })[1]);
    await waitFor(() => expect(screen.getByLabelText("Active project")).toHaveValue("project-2"));
  });

  it("lets a global viewer with a contributor membership use project write surfaces", async () => {
    localStorage.setItem(TOKEN_STORAGE_KEY, "token-viewer-contributor");
    installAppFetchMock([
      {
        match: "/auth/me",
        response: apiResponse({ role: "viewer", user_id: "user-1", username: "josh" }),
      },
      {
        match: projectsPath,
        response: apiResponse([project("project-1", "Temporal odor")]),
      },
      {
        match: "/projects/project-1/access",
        response: apiResponse({ project_id: "project-1", role: "contributor" }),
      },
      {
        match: projectMembersPath("project-1"),
        response: paged([
          {
            membership_id: "membership-1",
            role: "contributor",
            user_id: "user-1",
            username: "josh",
          },
        ]),
      },
      ...emptyWorkspace("project-1"),
      ...emptySummary("project-1"),
    ]);

    render(<App />);

    // Project-scoped write surfaces follow the project membership, not the
    // global role: the contributor can stage questions in this project.
    await waitFor(() => {
      expect(screen.getByLabelText("Question text")).toBeEnabled();
    });
    expect(screen.getByRole("button", { name: "Stage question" })).toBeEnabled();

    // Genuinely global actions stay gated on the global role.
    expect(screen.getByRole("button", { name: "Create project" })).toBeDisabled();
    expect(document.querySelector('[name="new-project-name"]')).toBeDisabled();
  });

  it("restores the last-used project once auth resolves instead of the first project", async () => {
    // The workspace hook is mounted before /auth/me resolves; the stored
    // selection must survive that window and be validated against the loaded
    // project list, not wiped and replaced by the first project.
    localStorage.setItem(TOKEN_STORAGE_KEY, "token-last-used-project");
    localStorage.setItem("lab-tracker:last-used-project-id", "project-2");
    window.history.replaceState({}, "", "/app/capture");
    installAppFetchMock([
      emptyRoster("project-2"),
      { match: "/auth/me", response: apiResponse({ role: "admin", username: "sam" }) },
      {
        match: projectsPath,
        response: apiResponse([
          project("project-1", "Project One"),
          project("project-2", "Project Two"),
        ]),
      },
      // Leave the first project unmatched. A premature load must fail this test.
      ...emptySummary("project-2"),
      ...mobilePanels("project-2"),
      { match: questionListPath("project-2"), response: paged([]) },
      { match: datasetListPath("project-2"), response: paged([]) },
      { match: activeSessionsPath("project-2"), response: paged([]) },
      { match: recentNotesPath("project-2"), response: paged([]) },
    ]);

    render(<App />);

    await waitFor(() => expect(screen.getByLabelText("Project")).toHaveValue("project-2"));
    expect(localStorage.getItem("lab-tracker:last-used-project-id")).toBe("project-2");
  });

  it("loads reduced-scope home data and refreshes when the active project changes", async () => {
    localStorage.setItem(TOKEN_STORAGE_KEY, "token-home-reduced");

    const firstProjectQuestions = Array.from({ length: 205 }, (_, index) =>
      question({
        projectId: "project-1",
        questionId: `question-1-${index}`,
        status: "staged",
        text: `Project One Question ${index}`,
      })
    );
    const secondProjectQuestions = Array.from({ length: 3 }, (_, index) =>
      question({
        projectId: "project-2",
        questionId: `question-2-${index}`,
        status: "staged",
        text: `Project Two Question ${index}`,
      })
    );

    const fetchMock = installAppFetchMock([
      { match: "/portfolio/summary?limit=100&offset=0", response: paged([]) },
      {
        match: "/auth/me",
        response: apiResponse({ role: "admin", username: "sam" }),
      },
      {
        match: projectsPath,
        response: apiResponse([project("project-1", "Project One"), project("project-2", "Project Two")]),
      },
      {
        match: questionListPath("project-1"),
        response: paged(firstProjectQuestions.slice(0, 200), {
          limit: 200,
          offset: 0,
          total: 205,
        }),
      },
      {
        match: questionListPath("project-1", { offset: 200 }),
        response: paged(firstProjectQuestions.slice(200), {
          limit: 200,
          offset: 200,
          total: 205,
        }),
      },
      {
        match: noteCountPath("project-1"),
        response: paged([note({ noteId: "note-1" })], {
          limit: 1,
          offset: 0,
          total: 4,
        }),
      },
      {
        match: recentNotesPath("project-1"),
        response: paged([note({ noteId: "note-1", transcribedText: "Project One note" })], {
          limit: 5,
          offset: 0,
          total: 1,
        }),
      },
      {
        match: activeSessionsPath("project-1"),
        response: paged([session({ sessionId: "session-1", linkCode: "P1CODE" })]),
      },
      {
        match: questionListPath("project-2"),
        response: paged(secondProjectQuestions),
      },
      {
        match: noteCountPath("project-2"),
        response: paged([note({ noteId: "note-2", projectId: "project-2" })], {
          limit: 1,
          offset: 0,
          total: 2,
        }),
      },
      {
        match: recentNotesPath("project-2"),
        response: paged([note({ noteId: "note-2", projectId: "project-2", transcribedText: "Project Two note" })], {
          limit: 5,
          offset: 0,
          total: 1,
        }),
      },
      {
        match: activeSessionsPath("project-2"),
        response: paged([session({ sessionId: "session-2", linkCode: "P2CODE", projectId: "project-2" })]),
      },
      ...emptyWorkspace("project-1"),
      ...emptyWorkspace("project-2"),
    ]);

    render(<App />);

    expect((await screen.findAllByText("Project One Question 204")).length).toBeGreaterThan(0);
    expect(await screen.findByText("Project One note")).toBeInTheDocument();
    expect(await screen.findByText("LT-P1CODE")).toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("Active project"), {
      target: { value: "project-2" },
    });

    expect((await screen.findAllByText("Project Two Question 2")).length).toBeGreaterThan(0);
    expect(await screen.findByText("Project Two note")).toBeInTheDocument();
    expect(await screen.findByText("LT-P2CODE")).toBeInTheDocument();

    const urls = requestedUrls(fetchMock);
    expect(urls).toContain(recentNotesPath("project-1"));
    expect(urls).toContain(activeSessionsPath("project-1"));
    expect(urls).toContain(committedAnalysesPath("project-1"));
    expect(urls).not.toContain(buildApiPath("/notes", { project_id: "project-1", limit: 200, offset: 0 }));
    expect(urls).not.toContain(buildApiPath("/sessions", { project_id: "project-1", limit: 200, offset: 0 }));
    expect(urls.some((url) => url.startsWith("/visualizations?project_id="))).toBe(false);
  });
});

it("retries an unconfirmed project without duplicating it and allows a new identical project", async () => {
  const projects = [firstProject, secondProject];
  const received = new Map();
  let dropReply = true;
  await openWorkspace([
    ...emptyWorkspace(fixtureId(2)),
    ...emptyWorkspace(fixtureId(3)),
    { match: /^\/projects\?/, response: () => paged(projects) },
    {
      match: "/projects",
      method: "POST",
      response: ({ init }) => {
        const { name, client_capture_id: key } = JSON.parse(init.body);
        if (!key || !received.has(key)) {
          const created = project(fixtureId(projects.length), name);
          projects.push(created);
          received.set(key, created);
        }
        if (dropReply) {
          dropReply = false;
          throw new TypeError("Network unavailable");
        }
        return apiResponse(received.get(key));
      },
    },
  ]);
  change("Name", "New project");
  await waitFor(() => expect(button("Create project")).toBeEnabled());
  click("Create project");
  await waitFor(() => expect(projects).toHaveLength(3));
  await waitFor(() => expect(button("Create project")).toBeEnabled());
  expect(field("Name")).toHaveValue("New project");
  click("Create project");
  await waitFor(() => expect(field("Active project")).toHaveValue(fixtureId(2)));
  expect(projects).toHaveLength(3);

  change("Name", "New project");
  await waitFor(() => expect(button("Create project")).toBeEnabled());
  click("Create project");
  await waitFor(() => expect(field("Active project")).toHaveValue(fixtureId(3)));
  expect(projects).toHaveLength(4);
});

it("includes later project groups and their flags in the portfolio", async () => {
  const projects = [firstProject, secondProject, ...Array.from({ length: 99 }, (_, i) => project(fixtureId(100 + i), "Other " + i))];
  const groups = projects.map((item, index) => ({
    project_group: { group_id: fixtureId(300 + index), name: "Group " + (index + 1) },
    project_count: 1,
    projects: [{
      ...item,
      triage_flags: index === 100
        ? [{ key: "unreviewed_claims", label: "Unreviewed claims", count: 2, severity: "info" }]
        : [],
    }],
  }));
  await openWorkspace([
    { match: /^\/projects\?/, response: paged(projects) },
    {
      match: /^\/portfolio\/summary\?/,
      response: ({ url }) => {
        const params = new URL(url, location.href).searchParams;
        const limit = Number(params.get("limit")) || 50;
        const offset = Number(params.get("offset"));
        return paged(groups.slice(offset, offset + limit), { limit, offset, total: groups.length });
      },
    },
  ]);
  expect(await screen.findByText("Group 101")).toBeVisible();
  expect(screen.getByText("Unreviewed claims: 2")).toBeVisible();
  expect(screen.getAllByRole("button", { name: "Open project" })).toHaveLength(101);
});

it("shows a denied role change and reloads the selected member's saved role on retry", async () => {
  const reader = { membership_id: "mem1", username: "Lee", user_id: "lee", role: "viewer" };
  let member = { ...reader, membership_id: "mem2", username: "Jordan", user_id: "jordan" };
  let denied = true;
  const routes = [
    { match: projectMembersPath(firstProject.project_id), response: () => paged([reader, member]) },
    {
      match: "/projects/project-1/members/jordan",
      method: "PATCH",
      response: ({ init }) => {
        if (denied) return errorResponse("Permission denied", 403);
        member = { ...member, role: JSON.parse(init.body).role };
        return apiResponse(member);
      },
    },
  ];
  const role = (name) => within(screen.getByText(name).closest("article")).getByRole("combobox");
  const promote = () => fireEvent.change(role("Jordan"), { target: { value: "contributor" } });
  const view = await openWorkspace(routes);
  await waitFor(() => expect(role("Jordan")).toBeEnabled());
  promote();
  expect(await screen.findByText("Permission denied")).toBeVisible();
  expect(role("Jordan")).toHaveValue("viewer");

  denied = false;
  promote();
  await screen.findByText("Project member updated.");
  view.unmount();
  await openWorkspace(routes);
  await waitFor(() => expect(role("Jordan")).toHaveValue("contributor"));
  expect(role("Lee")).toHaveValue("viewer");
});
