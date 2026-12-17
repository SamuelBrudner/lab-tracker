import * as React from "react";
import { emptyWorkspace } from "../test/background.js";

import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";

import { App } from "../app-shell.jsx";

import { TOKEN_STORAGE_KEY } from "../shared/constants.js";

import { errorResponse, installAppFetchMock } from "../test/utils.js";

import {
  activeSessionsPath,
  apiResponse,
  paged,
  project,
  projectsPath,
  question,
  questionListPath,
  session,
} from "../test/fixtures.js";

describe("App", () => {
  it("keeps the selected primary question through a denied start, retry and session close", async () => {
    localStorage.setItem(TOKEN_STORAGE_KEY, "token-session-create");

    const questions = [
      question({ text: "First question" }),
      question({ questionId: "question-2", text: "Second question" }),
    ];
    let saved;
    let canStart = false;
    installAppFetchMock([
      {
        match: "/auth/me",
        response: apiResponse({ role: "admin", username: "sam" }),
      },
      {
        match: projectsPath,
        response: apiResponse([project("project-1", "Project One")]),
      },
      {
        match: questionListPath("project-1"),
        response: paged(questions),
      },
      {
        match: activeSessionsPath("project-1"),
        response: () => paged(saved?.status === "active" ? [saved] : []),
      },
      {
        match: "/sessions",
        method: "POST",
        response: ({ init }) => {
          if (!canStart) return errorResponse("Session start denied", 403);
          const body = JSON.parse(init.body);
          const primary = questions.find(q => q.question_id === body.primary_question_id);
          if (!primary || primary.project_id !== body.project_id) {
            return errorResponse("Choose a primary question for this project", 422);
          }
          saved = session({ primaryQuestionId: body.primary_question_id, sessionType: body.session_type });
          return apiResponse(saved, 201);
        },
      },
      {
        match: "/sessions/session-1",
        method: "PATCH",
        response: ({ init }) => {
          saved = { ...saved, ...JSON.parse(init.body) };
          return apiResponse(saved);
        },
      },
      ...emptyWorkspace("project-1"),
    ]);

    render(<App />);

    expect(await screen.findByRole("heading", { name: "Sessions" })).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.getByLabelText("Active project")).toHaveValue("project-1");
    });
    const start = () => screen.getByRole("button", { name: "Start session" });
    await waitFor(() => expect(start()).toBeEnabled());
    const primary = screen.getByLabelText("Primary question (required)");
    expect(primary).toHaveValue("question-1");
    const second = within(primary).getByRole("option", { name: "Second question" });
    fireEvent.change(primary, { target: { value: second.value } });
    expect(primary).toHaveValue("question-2");

    fireEvent.click(start());
    expect(await screen.findByText("Session start denied")).toBeVisible();
    expect(screen.getByText("No active sessions for this project.")).toBeVisible();
    expect(screen.getByLabelText("Primary question (required)")).toHaveValue("question-2");

    canStart = true;
    fireEvent.click(start());
    expect(await screen.findByText("LT-ABC123")).toBeVisible();
    expect(await screen.findByText("Session started.")).toBeVisible();
    const article = screen.getByRole("link", { name: "Scientific session" }).closest("article");
    expect(within(article).getByRole("link", { name: "Second question" }))
      .toHaveAttribute("href", "/app/questions/question-2");

    const closeButton = screen.getByRole("button", { name: "Close session" });
    await waitFor(() => expect(closeButton).toBeEnabled());
    fireEvent.click(closeButton);

    expect(await screen.findByText("Session closed.")).toBeInTheDocument();
    await waitFor(() => {
      expect(screen.queryByText("LT-ABC123")).not.toBeInTheDocument();
    });
  });
});
