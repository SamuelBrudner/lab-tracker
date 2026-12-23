import { act, fireEvent, screen, waitFor } from "@testing-library/react";

import { apiResponse, dataset, paged, question, session } from "../test/fixtures.js";
import { errorResponse } from "../test/utils.js";
import {
  button, change, click, field, firstProject, fixtureId, openWorkspace, questionRoutes, secondProject, sessionRoutes,
} from "../test/workspace.jsx";

it("starts with blank editors when a second account signs in to the same project", async () => {
  const first = { role: "admin", username: "sam", user_id: "user-1" };
  const second = { role: "admin", username: "jo", user_id: "user-2" };
  await openWorkspace([
    {
      match: "/auth/me",
      response: ({ init }) => {
        const bearer = init.headers.Authorization;
        if (!bearer) return errorResponse("Signed out", 401);
        return apiResponse(bearer === "Bearer second" ? second : first);
      },
    },
    {
      match: "/auth/login",
      method: "POST",
      response: apiResponse({
        access_token: "second",
        expires_at: new Date(Date.now() + 3_600_000).toISOString(),
        token_type: "bearer",
        user: second,
      }),
    },
  ]);
  const fields = ["Raw note text", "Question text", "Description"];
  for (const label of fields) change(label, "Private draft");
  click("Sign out");
  await screen.findByRole("heading", { name: "Sign In" });
  change("Username", second.username);
  change("Password", "test-password");
  click("Sign in");
  await screen.findByText(second.username);
  await waitFor(() => expect(screen.getByLabelText("Raw note text")).toBeEnabled());
  expect(screen.getByLabelText("Active project")).toHaveValue("project-1");
  for (const label of fields) expect(screen.getByLabelText(label)).toHaveValue("");
  expect(screen.queryByRole("button", { name: "Restore them" })).toBeNull();
});

it("keeps drafts in their own project and discards only the selected recovery", async () => {
  const view = await openWorkspace([]);
  change("Raw note text", "First note");
  change("Active project", secondProject.project_id);
  expect(field("Raw note text")).toHaveValue("");
  change("Raw note text", "Second note");
  change("Active project", firstProject.project_id);
  expect(field("Raw note text")).toHaveValue("First note");
  view.unmount();

  const reopened = await openWorkspace([]);
  await screen.findByText(/an unsaved note/);
  click("Discard them");
  reopened.unmount();

  await openWorkspace([]);
  expect(screen.queryByText(/an unsaved note/)).toBeNull();
  expect(field("Raw note text")).toHaveValue("");
  change("Active project", secondProject.project_id);
  fireEvent.click(await screen.findByRole("button", { name: "Restore them" }));
  expect(field("Raw note text")).toHaveValue("Second note");
});

it("hides the previous project's staged work before loading, even if the new load fails", async () => {
  const reply = Promise.withResolvers();
  await openWorkspace([
    {
      match: /^\/questions\?project_id=project-1/,
      response: paged([question({ text: "First question?", status: "staged" })]),
    },
    { match: /^\/datasets\?project_id=project-1/, response: paged([dataset()]) },
    { match: /^\/datasets\?project_id=project-2/, response: () => reply.promise },
  ]);
  await waitFor(() => expect(button("Commit (activate)")).toBeEnabled());
  expect(button("Manage files")).toBeVisible();
  change("Active project", secondProject.project_id);
  expect(screen.queryByText("Commit (activate)")).toBeNull();
  expect(screen.queryByText("Manage files")).toBeNull();
  reply.resolve(errorResponse("Dataset list unavailable", 503));
  await screen.findByText("Dataset list unavailable");
  expect(field("Active project")).toHaveValue(secondProject.project_id);
  expect(screen.queryByText("First question?")).toBeNull();
  expect(screen.queryByText("dataset-1")).toBeNull();
});

it.each([true, false])("shows a copy receipt for the selected address only (delayed: %s)", async (late) => {
  const reply = Promise.withResolvers();
  const copies = [];
  vi.stubGlobal("navigator", {
    ...navigator,
    clipboard: {
      writeText: (text) => {
        copies.push(text);
        if (late && copies.length === 1) return reply.promise;
      },
    },
  });
  await openWorkspace([
    { match: "/auth/devices", response: paged([]) },
    {
      match: /^\/projects\/[^/]+\/capture-address$/,
      response: ({ url }) => apiResponse({ address: url.split("/")[2] + "@example.org" }),
    },
  ], { path: "/app/devices" });
  await screen.findByText("project-1@example.org");
  click("Copy address");
  if (!late) await screen.findByText("Address copied.");
  change("Active project", secondProject.project_id);
  await screen.findByText("project-2@example.org");
  await act(async () => reply.resolve());
  expect(screen.queryByText("Address copied.")).toBeNull();
  click("Copy address");
  await screen.findByText("Address copied.");
  expect(copies).toEqual(["project-1@example.org", "project-2@example.org"]);
});

const firstSession = session({
  sessionId: fixtureId(20), primaryQuestionId: null, sessionType: "operational",
});

it.each([
  ["questions", "Local question?"],
  ["datasets", "local-data.csv"],
  ["sessions", "https://example.org/capture/" + firstSession.session_id],
  ["visualizations", "figures/local.png"],
])("shows %s details in local mode without signing in", async (resource, text) => {
  const recordId = firstSession.session_id;
  await openWorkspace([
    ...questionRoutes(recordId),
    { match: "/questions/" + recordId, response: apiResponse(question({ questionId: recordId, text })) },
    { match: "/datasets/" + recordId, response: apiResponse(dataset({ datasetId: recordId })) },
    {
      match: /^\/datasets\/[^/]+\/files\?/,
      response: paged([{ file_id: "file", path: "local-data.csv", size_bytes: 7, checksum: "abc" }]),
    },
    ...sessionRoutes(firstSession),
    {
      match: "/visualizations/" + recordId,
      response: apiResponse({ viz_id: recordId, file_path: "figures/local.png", viz_type: "line" }),
    },
  ], { local: true, path: "/app/" + resource + "/" + recordId });
  expect(await screen.findByText(text)).toBeVisible();
});
