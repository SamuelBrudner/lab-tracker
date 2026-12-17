import * as React from "react";

import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, vi } from "vitest";

import { question } from "../test/fixtures.js";
import { SessionDetailCard, SessionPanel } from "./sessions.jsx";
import { apiResponse, installFetchMock } from "../test/utils.js";

describe("SessionDetailCard", () => {
  it("loads paginated outputs and scoped linked notes", async () => {
    installFetchMock([
      { match: "/questions/question-1", response: apiResponse(question()) },
      {
        match: /\/projects\/project-1\/access/,
        response: apiResponse({ role: "contributor", project_id: "project-1" }),
      },
      {
        match: "/sessions/session-1/capture-link",
        response: apiResponse({
          capture_qr_svg: "<svg xmlns=\"http://www.w3.org/2000/svg\"></svg>",
          capture_url: "http://lab.example/app/capture?project_id=project-1&session_id=session-1",
          project_id: "project-1",
          session_id: "session-1",
        }),
      },
      {
        match: "/sessions/session-1",
        response: apiResponse({
          created_at: "2026-04-20T00:00:00Z",
          link_code: "ABC123",
          primary_question_id: "question-1",
          project_id: "project-1",
          session_id: "session-1",
          session_type: "scientific",
          started_at: "2026-04-20T01:00:00Z",
          status: "active",
          updated_at: "2026-04-20T01:00:00Z",
        }),
      },
      {
        match: "/questions?project_id=project-1&status=active&limit=200&offset=0",
        response: apiResponse([
          {
            project_id: "project-1",
            question_id: "question-1",
            status: "active",
            text: "Is the rig stable?",
          },
        ]),
      },
      {
        match: "/sessions/session-1/outputs?limit=200&offset=0",
        response: apiResponse([
          {
            checksum: "sha256-output",
            created_at: "2026-04-20T02:00:00Z",
            file_path: "rig/output-1.bin",
            output_id: "output-1",
            size_bytes: 512,
          },
        ]),
      },
      {
        match:
          "/notes?project_id=project-1&target_entity_type=session&target_entity_id=session-1&limit=200&offset=0",
        response: apiResponse([
          {
            created_at: "2026-04-20T03:00:00Z",
            note_id: "note-1",
            raw_content: "Session-linked note",
            status: "committed",
            targets: [
              {
                entity_id: "session-1",
                entity_type: "session",
              },
            ],
            transcribed_text: "",
          },
        ]),
      },
    ]);

    render(
      <SessionDetailCard
        token="token-1"
        sessionId="session-1"
        projects={[{ name: "Project One", project_id: "project-1" }]}
        navigate={vi.fn()}
        onSetActiveProject={vi.fn()}
        user={{ role: "editor", user_id: "user-1" }}
        canWrite={true}
        onCloseSession={vi.fn(async () => null)}
        onPromoteSession={vi.fn(async () => null)}
      />
    );

    expect(await screen.findByText("rig/output-1.bin")).toBeInTheDocument();
    expect(await screen.findByText("Session-linked note")).toBeInTheDocument();
  });

  it("calls the close handler with the session and project ids", async () => {
    const onCloseSession = vi.fn(async () => ({
      created_at: "2026-04-20T00:00:00Z",
      ended_at: "2026-04-20T04:00:00Z",
      link_code: "ABC123",
      primary_question_id: "question-1",
      project_id: "project-1",
      session_id: "session-1",
      session_type: "scientific",
      started_at: "2026-04-20T01:00:00Z",
      status: "closed",
      updated_at: "2026-04-20T04:00:00Z",
    }));

    installFetchMock([
      {
        match: /\/projects\/project-1\/access/,
        response: apiResponse({ role: "contributor", project_id: "project-1" }),
      },
      {
        match: "/sessions/session-1/capture-link",
        response: apiResponse({
          capture_qr_svg: "<svg xmlns=\"http://www.w3.org/2000/svg\"></svg>",
          capture_url: "http://lab.example/app/capture?project_id=project-1&session_id=session-1",
          project_id: "project-1",
          session_id: "session-1",
        }),
      },
      {
        match: "/sessions/session-1",
        response: apiResponse({
          created_at: "2026-04-20T00:00:00Z",
          link_code: "ABC123",
          primary_question_id: "question-1",
          project_id: "project-1",
          session_id: "session-1",
          session_type: "scientific",
          started_at: "2026-04-20T01:00:00Z",
          status: "active",
          updated_at: "2026-04-20T01:00:00Z",
        }),
      },
      {
        match: "/questions?project_id=project-1&status=active&limit=200&offset=0",
        response: apiResponse([
          {
            project_id: "project-1",
            question_id: "question-1",
            status: "active",
            text: "Is the rig stable?",
          },
        ]),
      },
      {
        match: "/sessions/session-1/outputs?limit=200&offset=0",
        response: apiResponse([]),
      },
      {
        match:
          "/notes?project_id=project-1&target_entity_type=session&target_entity_id=session-1&limit=200&offset=0",
        response: apiResponse([]),
      },
      {
        match: "/questions/question-1",
        response: apiResponse({
          project_id: "project-1",
          question_id: "question-1",
          status: "active",
          text: "Is the rig stable?",
        }),
      },
    ]);

    render(
      <SessionDetailCard
        token="token-1"
        sessionId="session-1"
        projects={[{ name: "Project One", project_id: "project-1" }]}
        navigate={vi.fn()}
        onSetActiveProject={vi.fn()}
        user={{ role: "editor", user_id: "user-1" }}
        canWrite={true}
        onCloseSession={onCloseSession}
        onPromoteSession={vi.fn(async () => null)}
      />
    );

    const closeButton = await screen.findByRole("button", { name: "Close session" });
    // Write access now resolves from the session's project membership fetch, so
    // the button starts disabled; wait for it to enable before clicking.
    await waitFor(() => expect(closeButton).toBeEnabled());
    fireEvent.click(closeButton);

    await waitFor(() => {
      expect(onCloseSession).toHaveBeenCalledWith("session-1", "project-1");
    });
    expect(await screen.findByText("closed")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Close session" })).not.toBeInTheDocument();
  });

  it("calls the promote handler with the selected active question", async () => {
    const onPromoteSession = vi.fn(async () => ({
      created_at: "2026-04-20T00:00:00Z",
      link_code: "ABC123",
      primary_question_id: "question-1",
      project_id: "project-1",
      session_id: "session-1",
      session_type: "scientific",
      started_at: "2026-04-20T01:00:00Z",
      status: "active",
      updated_at: "2026-04-20T02:00:00Z",
    }));

    installFetchMock([
      { match: "/questions/question-1", response: apiResponse(question()) },
      {
        match: /\/projects\/project-1\/access/,
        response: apiResponse({ role: "contributor", project_id: "project-1" }),
      },
      {
        match: "/sessions/session-1/capture-link",
        response: apiResponse({
          capture_qr_svg: "<svg xmlns=\"http://www.w3.org/2000/svg\"></svg>",
          capture_url: "http://lab.example/app/capture?project_id=project-1&session_id=session-1",
          project_id: "project-1",
          session_id: "session-1",
        }),
      },
      {
        match: "/sessions/session-1",
        response: apiResponse({
          created_at: "2026-04-20T00:00:00Z",
          link_code: "ABC123",
          primary_question_id: null,
          project_id: "project-1",
          session_id: "session-1",
          session_type: "operational",
          started_at: "2026-04-20T01:00:00Z",
          status: "active",
          updated_at: "2026-04-20T01:00:00Z",
        }),
      },
      {
        match: "/questions?project_id=project-1&status=active&limit=200&offset=0",
        response: apiResponse([
          {
            created_at: "2026-04-20T02:00:00Z",
            project_id: "project-1",
            question_id: "question-1",
            status: "active",
            text: "Is the rig stable?",
          },
        ]),
      },
      {
        match: "/sessions/session-1/outputs?limit=200&offset=0",
        response: apiResponse([]),
      },
      {
        match:
          "/notes?project_id=project-1&target_entity_type=session&target_entity_id=session-1&limit=200&offset=0",
        response: apiResponse([]),
      },
    ]);

    render(
      <SessionDetailCard
        token="token-1"
        sessionId="session-1"
        projects={[{ name: "Project One", project_id: "project-1" }]}
        navigate={vi.fn()}
        onSetActiveProject={vi.fn()}
        user={{ role: "editor", user_id: "user-1" }}
        canWrite={true}
        onCloseSession={vi.fn(async () => null)}
        onPromoteSession={onPromoteSession}
      />
    );

    const promoteButton = await screen.findByRole("button", { name: "Promote to scientific" });
    // Wait for the /questions fetch to populate the selection before clicking;
    // otherwise the button is still disabled and the click is a no-op (flaky under load).
    await waitFor(() => expect(promoteButton).toBeEnabled());
    fireEvent.click(promoteButton);

    await waitFor(() => {
      expect(onPromoteSession).toHaveBeenCalledWith("session-1", "question-1", "project-1");
    });
    expect(await screen.findByText("scientific")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Promote to scientific" })).not.toBeInTheDocument();
  });
});

function sessionRoutes() {
  return [
    { match: "/questions/question-1", response: apiResponse(question()) },
    {
      match: /\/projects\/project-1\/access/,
      response: apiResponse({ role: "contributor", project_id: "project-1" }),
    },
    {
      match: "/sessions/session-1/capture-link",
      response: apiResponse({
        capture_qr_svg: "<svg xmlns=\"http://www.w3.org/2000/svg\"></svg>",
        capture_url: "http://lab.example/app/capture?project_id=project-1&session_id=session-1",
        project_id: "project-1",
        session_id: "session-1",
      }),
    },
    {
      match: "/sessions/session-1",
      response: apiResponse({
        created_at: "2026-04-20T00:00:00Z",
        link_code: "ABC123",
        primary_question_id: "question-1",
        project_id: "project-1",
        session_id: "session-1",
        session_type: "scientific",
        started_at: "2026-04-20T01:00:00Z",
        status: "active",
        updated_at: "2026-04-20T01:00:00Z",
      }),
    },
    {
      match: "/questions?project_id=project-1&status=active&limit=200&offset=0",
      response: apiResponse([]),
    },
    { match: "/sessions/session-1/outputs?limit=200&offset=0", response: apiResponse([]) },
    {
      match:
        "/notes?project_id=project-1&target_entity_type=session&target_entity_id=session-1&limit=200&offset=0",
      response: apiResponse([]),
    },
  ];
}

describe("SessionDetailCard Back", () => {
  function renderWithDepth(depth) {
    window.history.replaceState(
      depth ? { labTracker: { depth } } : null,
      "",
      "/app/sessions/session-1"
    );
    installFetchMock(sessionRoutes());
    const navigate = vi.fn();
    render(
      <SessionDetailCard
        token="token-1"
        sessionId="session-1"
        projects={[{ name: "Project One", project_id: "project-1" }]}
        navigate={navigate}
        onSetActiveProject={vi.fn()}
        user={{ role: "editor", user_id: "user-1" }}
        canWrite={true}
        onCloseSession={vi.fn(async () => null)}
        onPromoteSession={vi.fn(async () => null)}
      />
    );
    return navigate;
  }

  it("Back uses in-app history with /app fallback", async () => {
    const back = vi.spyOn(window.history, "back").mockImplementation(() => {});

    const direct = renderWithDepth(0);
    fireEvent.click(await screen.findByRole("button", { name: "Back" }));
    expect(direct).toHaveBeenCalledWith("/app");
    expect(back).not.toHaveBeenCalled();
    cleanup();

    const fromApp = renderWithDepth(1);
    fireEvent.click(await screen.findByRole("button", { name: "Back" }));
    expect(back).toHaveBeenCalledTimes(1);
    expect(fromApp).not.toHaveBeenCalled();
  });
});

describe("session link code", () => {
  const originalClipboard = Object.getOwnPropertyDescriptor(window.navigator, "clipboard");

  afterEach(() => {
    if (originalClipboard) {
      Object.defineProperty(window.navigator, "clipboard", originalClipboard);
    } else {
      delete window.navigator.clipboard;
    }
  });

  function installClipboard() {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(window.navigator, "clipboard", {
      configurable: true,
      value: { writeText },
    });
    return writeText;
  }

  it("SessionDetailCard shows and copies the LT- prefixed code the watcher claims", async () => {
    const writeText = installClipboard();
    installFetchMock(sessionRoutes());
    render(
      <SessionDetailCard
        token="token-1"
        sessionId="session-1"
        projects={[{ name: "Project One", project_id: "project-1" }]}
        navigate={vi.fn()}
        onSetActiveProject={vi.fn()}
        user={{ role: "editor", user_id: "user-1" }}
        canWrite={true}
        onCloseSession={vi.fn(async () => null)}
        onPromoteSession={vi.fn(async () => null)}
      />
    );

    expect(await screen.findByText("LT-ABC123")).toBeInTheDocument();
    expect(screen.queryByText("ABC123")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Copy link code" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith("LT-ABC123"));
    expect(await screen.findByText("Copied")).toBeInTheDocument();
  });

  it("SessionPanel shows and copies the LT- prefixed code and keeps the API path bare", async () => {
    const writeText = installClipboard();
    render(
      <SessionPanel
        canWrite={true}
        busy={false}
        loading={false}
        error=""
        projects={[{ name: "Project One", project_id: "project-1" }]}
        selectedProjectId="project-1"
        onSelectedProjectChange={vi.fn()}
        sessionType="scientific"
        onSessionTypeChange={vi.fn()}
        sessionPrimaryQuestionId=""
        onSessionPrimaryQuestionIdChange={vi.fn()}
        activeQuestions={[]}
        questions={[]}
        sessions={[
          {
            link_code: "ABC123",
            primary_question_id: null,
            project_id: "project-1",
            session_id: "session-1",
            session_type: "scientific",
            started_at: "2026-04-20T01:00:00Z",
            status: "active",
          },
        ]}
        onCreateSession={vi.fn()}
        onCloseSession={vi.fn()}
        navigate={vi.fn()}
      />
    );

    expect(screen.getByText("LT-ABC123")).toBeInTheDocument();
    expect(screen.getByText("/sessions/by-link/ABC123")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Copy link code" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith("LT-ABC123"));
  });
});
