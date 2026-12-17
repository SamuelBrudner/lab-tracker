import * as React from "react";
import { emptyRoster } from "../test/background.js";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { App } from "../app-shell.jsx";
import { TOKEN_STORAGE_KEY } from "../shared/constants.js";
import { installAppFetchMock, textResponse } from "../test/utils.js";
import {
  apiResponse,
  dataset,
  datasetCountPath,
  graphEdge,
  graphNode,
  note,
  noteCountPath,
  paged,
  project,
  projectGraph,
  projectGraphMermaidPath,
  projectGraphPath,
  projectMembersPath,
  projectsPath,
  question,
  questionCountPath,
  questionListPath,
  questionRefactorsPath,
  requestedUrls,
  targetedQuestionNotesPath,
} from "../test/fixtures.js";

function openQuestion(projects, summaryRoutes = []) {
  const questionId = "11111111-1111-4111-8111-111111111111";
  const detail = question({ questionId, text: "How stable is the rig today?" });
  localStorage.setItem(TOKEN_STORAGE_KEY, "token-detail");
  window.history.replaceState({}, "", `/app/questions/${questionId}`);

  installAppFetchMock([
    { match: "/auth/me", response: apiResponse({ role: "viewer", username: "sam" }) },
    { match: projectsPath, response: apiResponse(projects) },
    { match: "/projects/project-1/access", response: apiResponse({ project_id: "project-1", role: "viewer" }) },
    { match: `/questions/${questionId}`, response: apiResponse(detail) },
    { match: questionListPath("project-1"), response: paged([detail]) },
    { match: targetedQuestionNotesPath("project-1", questionId), response: paged([]) },
    { match: questionRefactorsPath(questionId), response: paged([]) },
    ...summaryRoutes,
  ]);

  render(<App />);
}

describe("Question links", () => {
  it("renders a question detail route after auth restore", async () => {
    openQuestion([]);

    expect(await screen.findByRole("heading", { name: "Question Detail" })).toBeInTheDocument();
    expect(await screen.findByText("How stable is the rig today?")).toBeInTheDocument();
  });

  it("loads project summary counts instead of full workspace data on detail routes", async () => {
    openQuestion([project("project-1", "Project One")], [
      emptyRoster("project-1"),
      {
        match: questionCountPath("project-1"),
        response: paged([question()], { limit: 1, offset: 0, total: 12 }),
      },
      {
        match: datasetCountPath("project-1"),
        response: paged([dataset()], { limit: 1, offset: 0, total: 4 }),
      },
      {
        match: noteCountPath("project-1"),
        response: paged([note()], { limit: 1, offset: 0, total: 7 }),
      },
    ]);


    expect(await screen.findByRole("heading", { name: "Question Detail" })).toBeInTheDocument();
    expect(await screen.findByText("How stable is the rig today?")).toBeInTheDocument();
    expect(await screen.findByText("12")).toBeInTheDocument();
    expect(await screen.findByText("4")).toBeInTheDocument();
    expect(await screen.findByText("7")).toBeInTheDocument();
  });
});

describe("Project graph navigation", () => {
  it("renders the project graph route, switches views, exports Mermaid, and navigates nodes", async () => {
    window.history.replaceState({}, "", "/app/graph");
    const datasetId = "11111111-1111-4111-8111-111111111111";
    const questionId = "22222222-2222-4222-8222-222222222222";
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: { writeText },
    });
    const evidenceGraph = projectGraph({
      nodes: [
        graphNode({
          entityId: questionId,
          entityType: "question",
          label: "Can we see evidence?",
          route: `/app/questions/${questionId}`,
          status: "active",
        }),
        graphNode({
          entityId: datasetId,
          entityType: "dataset",
          label: "Dataset commit-1",
          route: `/app/datasets/${datasetId}`,
          status: "committed",
        }),
      ],
      edges: [
        graphEdge({
          label: "primary question",
          relationship: "dataset_question_primary",
          source: `question:${questionId}`,
          target: `dataset:${datasetId}`,
        }),
      ],
    });
    const questionsGraph = projectGraph({
      view: "questions",
      nodes: [
        graphNode({
          entityId: questionId,
          entityType: "question",
          label: "Can we see evidence?",
          route: `/app/questions/${questionId}`,
          status: "active",
        }),
      ],
    });

    const fetchMock = installAppFetchMock([
      {
        match: "/auth/me",
        response: apiResponse(
          { role: "admin", username: "local-tester" },
          200,
          { auth_enabled: false }
        ),
      },
      {
        match: projectsPath,
        response: apiResponse([project("project-1", "Temporal odor project")]),
      },
      {
        match: questionCountPath("project-1"),
        response: paged([question({ questionId })], { limit: 1, offset: 0, total: 1 }),
      },
      {
        match: datasetCountPath("project-1"),
        response: paged([dataset({ datasetId })], { limit: 1, offset: 0, total: 1 }),
      },
      {
        match: noteCountPath("project-1"),
        response: paged([], { limit: 1, offset: 0, total: 0 }),
      },
      {
        match: projectMembersPath("project-1"),
        response: paged([]),
      },
      {
        match: projectGraphPath("project-1", "evidence"),
        response: apiResponse(evidenceGraph),
      },
      {
        match: projectGraphPath("project-1", "questions"),
        response: apiResponse(questionsGraph),
      },
      {
        match: projectGraphMermaidPath("project-1", "questions"),
        response: textResponse("graph LR\n  n0[\"question\"]\n", 200, "text/vnd.mermaid"),
      },
      {
        match: `/datasets/${datasetId}`,
        response: apiResponse(
          dataset({
            datasetId,
            status: "committed",
          })
        ),
      },
    ]);

    render(<App />);

    expect(await screen.findByRole("heading", { name: "Project Graph" })).toBeInTheDocument();
    expect(await screen.findByTestId("react-flow")).toBeInTheDocument();
    expect(screen.getByText("Evidence flow")).toBeInTheDocument();
    expect(screen.getByText("Question: 1")).toBeInTheDocument();
    expect(screen.getByText("Dataset: 1")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Dataset commit-1" })).toBeInTheDocument();
    expect(requestedUrls(fetchMock)).toContain(projectGraphPath("project-1", "evidence"));

    fireEvent.click(screen.getByRole("tab", { name: "Questions" }));
    await waitFor(() =>
      expect(requestedUrls(fetchMock)).toContain(projectGraphPath("project-1", "questions"))
    );
    expect(await screen.findByText("Question links")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Copy Mermaid" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith("graph LR\n  n0[\"question\"]\n"));
    expect(await screen.findByText("Mermaid graph copied.")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("tab", { name: "Evidence" }));
    await screen.findByRole("button", { name: "Dataset commit-1" });
    // Clicking a node opens the in-place detail panel; navigation happens
    // through the panel's explicit Open button.
    fireEvent.click(screen.getByRole("button", { name: "Dataset commit-1" }));
    const detailPanel = await screen.findByRole("complementary", {
      name: "Selected node details",
    });
    expect(detailPanel).toHaveTextContent("Status: committed");
    fireEvent.click(screen.getByRole("button", { name: "Open Dataset" }));
    await waitFor(() => expect(window.location.pathname).toBe(`/app/datasets/${datasetId}`));
    expect(await screen.findByRole("heading", { name: "Dataset Detail" })).toBeInTheDocument();
  });
});
