import * as React from "react";
import {
  button, click, field, firstProject, fixtureId, openWorkspace, secondProject, sessionRoutes,
} from "../test/workspace.jsx";
import { emptyWorkspace } from "../test/background.js";

import {
  act,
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
  note,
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
    expect(screen.getByText("Link code")).toBeVisible();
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

const firstSession = session({
  sessionId: fixtureId(20), primaryQuestionId: null, sessionType: "operational",
});
const secondSession = session({
  sessionId: fixtureId(21), primaryQuestionId: null, sessionType: "operational",
  projectId: secondProject.project_id, linkCode: "DEF456",
});

it.each(["close", "promote"])("lets a contributor %s a linked session while another project is read-only", async (action) => {
  const item = secondSession;
  const primary = question({ projectId: secondProject.project_id, text: "New primary?" });
  const close = action === "close";
  const label = close ? "Close session" : "Promote to scientific";
  const updates = [];
  const path = "/sessions/" + item.session_id;
  await openWorkspace([
    ...sessionRoutes(item, [primary]),
    { match: "/projects/project-1/access", response: apiResponse({ project_id: firstProject.project_id, role: "viewer" }) },
    {
      match: "/projects/project-2/access",
      response: apiResponse({ project_id: secondProject.project_id, role: "contributor" }),
    },
    { match: "/questions/" + primary.question_id, response: apiResponse(primary) },
    {
      match: close ? path : path + "/promote",
      method: close ? "PATCH" : "POST",
      response: ({ init }) => {
        const body = JSON.parse(init.body);
        updates.push(body);
        return apiResponse({ ...item, ...body, session_type: close ? "operational" : "scientific" });
      },
    },
  ], { role: "editor", path: "/app" + path });
  await waitFor(() => expect(button(label)).toBeEnabled());
  click(label);
  expect(await screen.findByText(close ? "closed" : "scientific")).toBeVisible();
  expect(updates[0]).toMatchObject(close ? { status: "closed" } : { primary_question_id: primary.question_id });
  expect(field("Active project")).toHaveValue(firstProject.project_id);
});

it("does not show a different session's debrief after navigating back during a close", async () => {
  const reply = Promise.withResolvers();
  const writes = [];
  const path = "/app/sessions/" + secondSession.session_id;
  await openWorkspace([
    ...sessionRoutes(firstSession),
    ...sessionRoutes(secondSession),
    { match: /^\/sessions\?project_id=project-1/, response: paged([firstSession]) },
    {
      match: "/sessions/" + firstSession.session_id,
      method: "PATCH",
      response: ({ init }) => {
        writes.push(JSON.parse(init.body).status);
        return reply.promise;
      },
    },
  ], { path });
  await screen.findByText(secondSession.session_id);
  click("Home");
  fireEvent.click(await screen.findByRole("button", { name: "View" }));
  await screen.findByText(firstSession.session_id);
  click("Close session");
  await waitFor(() => expect(writes).toEqual(["closed"]));
  await act(async () => {
    const navigated = new Promise((resolve) => window.addEventListener("popstate", resolve, { once: true }));
    window.history.go(-2);
    await navigated;
  });
  await screen.findByText(secondSession.session_id);
  await act(async () => reply.resolve(apiResponse({ ...firstSession, status: "closed" })));
  expect(window.location.pathname).toBe(path);
  expect(screen.getByText(secondSession.session_id)).toBeVisible();
  expect(screen.queryByText(firstSession.session_id)).toBeNull();
  expect(screen.queryByRole("heading", { name: /debrief/i })).toBeNull();
});

it("lets each closed session receive its own voice memo without dismissing the previous receipt", async () => {
  const next = { ...secondSession, project_id: firstProject.project_id, started_at: "2026-04-20T02:00:00Z" };
  const rows = [firstSession, next];
  const uploads = [];
  await openWorkspace([
    { match: /^\/sessions\?project_id=project-1/, response: () => paged(rows) },
    {
      match: /^\/sessions\//,
      method: "PATCH",
      response: ({ url }) => {
        const index = rows.findIndex((row) => url.endsWith(row.session_id));
        return apiResponse({ ...rows.splice(index, 1)[0], status: "closed" });
      },
    },
    {
      match: "/notes/upload-file",
      method: "POST",
      response: ({ init }) => {
        uploads.push([init.body.get("file").name, JSON.parse(init.body.get("targets"))[0].entity_id]);
        return apiResponse(note({ noteId: "memo-" + uploads.length }), 201);
      },
    },
  ]);
  for (const filename of ["first.m4a", "second.m4a"]) {
    const close = (await screen.findAllByRole("button", { name: "Close session" }))[0];
    await waitFor(() => expect(close).toBeEnabled());
    fireEvent.click(close);
    const input = await screen.findByLabelText("Record debrief");
    expect(screen.queryByText("Debrief saved for review.")).toBeNull();
    fireEvent.change(input, { target: { files: [new File(["memo"], filename, { type: "audio/mp4" })] } });
    await screen.findByText("Debrief saved for review.");
  }
  expect(uploads).toEqual([["first.m4a", firstSession.session_id], ["second.m4a", next.session_id]]);
});
