import * as React from "react";
import { emptyWorkspace, emptySummary } from "../test/background.js";

import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";

import { App } from "../app-shell.jsx";
import { TOKEN_STORAGE_KEY } from "../shared/constants.js";
import {
  apiResponse, dataset, datasetFilesPath, datasetListPath, note, paged, project, projectMembersPath,
  question, questionRefactorsPath, session, targetedQuestionNotesPath,
} from "../test/fixtures.js";
import { errorResponse, installAppFetchMock } from "../test/utils.js";

const id = (n) => "00000000-0000-4000-8000-" + String(n).padStart(12, "0");
const one = project("project-1", "One");
const two = project("project-2", "Two");
const field = (name) => screen.getByLabelText(name);
const change = (name, value) => fireEvent.change(field(name), { target: { value } });
const button = (name) => screen.getByRole("button", { name });
const click = (name) => fireEvent.click(button(name));

async function openApp(routes, { path = "/app", local = false, role = "admin" } = {}) {
  if (!local) localStorage.setItem(TOKEN_STORAGE_KEY, "fixture-session");
  window.history.replaceState({}, "", path);
  installAppFetchMock([
    ...routes,
    {
      match: "/auth/me",
      response: apiResponse({ role, username: "sam" }, 200, { auth_enabled: !local }),
    },
    { match: "/projects?limit=200&offset=0", response: paged([one, two]) },
    { match: "/portfolio/summary?limit=100&offset=0", response: paged([]) },
    ...emptyWorkspace(one.project_id),
    ...emptyWorkspace(two.project_id),
    ...emptySummary(one.project_id),
    ...emptySummary(two.project_id),
  ]);
  const view = render(<App />);
  await waitFor(() => expect(field("Active project")).toHaveValue(one.project_id));
  return view;
}

function delayedReply() {
  let finish;
  const response = new Promise((resolve) => { finish = resolve; });
  return { response, finish };
}

it("keeps drafts in their own project and discards only the selected recovery", async () => {
  const view = await openApp([]);
  change("Raw note text", "First note");
  change("Active project", two.project_id);
  expect(field("Raw note text")).toHaveValue("");
  change("Raw note text", "Second note");
  change("Active project", one.project_id);
  expect(field("Raw note text")).toHaveValue("First note");
  view.unmount();

  const reopened = await openApp([]);
  await screen.findByText(/an unsaved note/);
  click("Discard them");
  reopened.unmount();

  await openApp([]);
  expect(screen.queryByText(/an unsaved note/)).toBeNull();
  expect(field("Raw note text")).toHaveValue("");
  change("Active project", two.project_id);
  fireEvent.click(await screen.findByRole("button", { name: "Restore them" }));
  expect(field("Raw note text")).toHaveValue("Second note");
});

it("hides the previous project's staged work before loading, even if the new load fails", async () => {
  const reply = delayedReply();
  await openApp([
    {
      match: /^\/questions\?project_id=project-1/,
      response: paged([question({ text: "First question?", status: "staged" })]),
    },
    { match: /^\/datasets\?project_id=project-1/, response: paged([dataset()]) },
    { match: /^\/datasets\?project_id=project-2/, response: () => reply.response },
  ]);
  await waitFor(() => expect(button("Commit (activate)")).toBeEnabled());
  expect(button("Manage files")).toBeVisible();
  change("Active project", two.project_id);
  expect(screen.queryByText("Commit (activate)")).toBeNull();
  expect(screen.queryByText("Manage files")).toBeNull();
  reply.finish(errorResponse("Dataset list unavailable", 503));
  await screen.findByText("Dataset list unavailable");
  expect(field("Active project")).toHaveValue(two.project_id);
  expect(screen.queryByText("First question?")).toBeNull();
  expect(screen.queryByText("dataset-1")).toBeNull();
});

it.each([true, false])("shows a copy receipt for the selected address only (delayed: %s)", async (late) => {
  const reply = delayedReply();
  const copies = [];
  vi.stubGlobal("navigator", {
    ...navigator,
    clipboard: {
      writeText: (text) => {
        copies.push(text);
        if (late && copies.length === 1) return reply.response;
      },
    },
  });
  await openApp([
    { match: "/auth/devices", response: paged([]) },
    {
      match: /^\/projects\/[^/]+\/capture-address$/,
      response: ({ url }) => apiResponse({ address: url.split("/")[2] + "@example.org" }),
    },
  ], { path: "/app/devices" });
  await screen.findByText("project-1@example.org");
  click("Copy address");
  if (!late) await screen.findByText("Address copied.");
  change("Active project", two.project_id);
  await screen.findByText("project-2@example.org");
  await act(async () => reply.finish());
  expect(screen.queryByText("Address copied.")).toBeNull();
  click("Copy address");
  await screen.findByText("Address copied.");
  expect(copies).toEqual(["project-1@example.org", "project-2@example.org"]);
});

it("retries an unconfirmed project without duplicating it and allows a new identical project", async () => {
  const projects = [one, two];
  const received = new Map();
  let dropReply = true;
  await openApp([
    ...emptyWorkspace(id(2)),
    ...emptyWorkspace(id(3)),
    { match: /^\/projects\?/, response: () => paged(projects) },
    {
      match: "/projects",
      method: "POST",
      response: ({ init }) => {
        const { name, client_capture_id: key } = JSON.parse(init.body);
        if (!key || !received.has(key)) {
          const created = project(id(projects.length), name);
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
  await waitFor(() => expect(field("Active project")).toHaveValue(id(2)));
  expect(projects).toHaveLength(3);

  change("Name", "New project");
  await waitFor(() => expect(button("Create project")).toBeEnabled());
  click("Create project");
  await waitFor(() => expect(field("Active project")).toHaveValue(id(3)));
  expect(projects).toHaveLength(4);
});

it("keeps the next question and hypothesis entered while staging a question", async () => {
  const reply = delayedReply();
  const writes = [];
  await openApp([{
    match: "/questions",
    method: "POST",
    response: ({ init }) => {
      writes.push(JSON.parse(init.body));
      return reply.response;
    },
  }]);
  change("Question text", "Original?");
  change("Hypothesis (optional)", "First");
  await waitFor(() => expect(button("Stage question")).toBeEnabled());
  click("Stage question");
  await waitFor(() => expect(writes[0]).toMatchObject({ text: "Original?", hypothesis: "First" }));
  change("Question text", "Next?");
  change("Hypothesis (optional)", "Second");
  reply.finish(apiResponse(question({ text: "Original?", hypothesis: "First", status: "staged" })));
  await screen.findByText("Question staged.");
  expect(field("Question text")).toHaveValue("Next?");
  expect(field("Hypothesis (optional)")).toHaveValue("Second");
});

it("still offers recovery when the next entry reuses the saved question text", async () => {
  const reply = delayedReply();
  const view = await openApp([{
    match: "/questions", method: "POST", response: () => reply.response,
  }]);
  change("Question text", "Does heat change the yield?");
  change("Hypothesis (optional)", "Yes");
  await waitFor(() => expect(button("Stage question")).toBeEnabled());
  click("Stage question");
  change("Hypothesis (optional)", "Only at high temperatures");
  reply.finish(apiResponse(question({ text: "Does heat change the yield?", status: "staged" })));
  await screen.findByText("Question staged.");
  expect(field("Hypothesis (optional)")).toHaveValue("Only at high temperatures");
  view.unmount();

  await openApp([]);
  fireEvent.click(await screen.findByRole("button", { name: "Restore them" }));
  expect(field("Question text")).toHaveValue("Does heat change the yield?");
});

it("stays Home when a replacement question finishes after leaving the original", async () => {
  const reply = delayedReply();
  const writes = [];
  await openApp([
    ...questionRoutes(id(10)),
    { match: "/questions/" + id(10), response: apiResponse(question({ questionId: id(10) })) },
    {
      match: "/questions/" + id(10) + "/refactor",
      method: "POST",
      response: ({ init }) => {
        writes.push(JSON.parse(init.body));
        return reply.response;
      },
    },
  ], { path: "/app/questions/" + id(10) });
  fireEvent.click(await screen.findByRole("button", { name: "Refactor question" }));
  change("Replacement question text", "Updated question?");
  change("Refactor reason", "Correct the title");
  click("Create replacement");
  await waitFor(() => expect(writes[0]?.replacement.text).toBe("Updated question?"));
  click("Home");
  await screen.findByLabelText("Question text");
  await act(async () => reply.finish(apiResponse({
    replacement_question: question({ questionId: id(11), text: "Updated question?" }),
  })));
  expect(window.location.pathname).toBe("/app");
  expect(field("Question text")).toBeVisible();
});

it("includes later project groups and their flags in the portfolio", async () => {
  const projects = [one, two, ...Array.from({ length: 99 }, (_, i) => project(id(100 + i), "Other " + i))];
  const groups = projects.map((item, index) => ({
    project_group: { group_id: id(300 + index), name: "Group " + (index + 1) },
    project_count: 1,
    projects: [{
      ...item,
      triage_flags: index === 100
        ? [{ key: "unreviewed_claims", label: "Unreviewed claims", count: 2, severity: "info" }]
        : [],
    }],
  }));
  await openApp([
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

const firstSession = session({
  sessionId: id(20), primaryQuestionId: null, sessionType: "operational",
});
const secondSession = session({
  sessionId: id(21), primaryQuestionId: null, sessionType: "operational",
  projectId: two.project_id, linkCode: "DEF456",
});
function questionRoutes(questionId) {
  return [
    { match: questionRefactorsPath(questionId), response: paged([]) },
    { match: targetedQuestionNotesPath(one.project_id, questionId), response: paged([]) },
  ];
}

function sessionRoutes(item, active = []) {
  return [
    { match: `/questions?project_id=${item.project_id}&status=active&limit=200&offset=0`, response: paged(active) },
    { match: `/sessions/${item.session_id}/outputs?limit=200&offset=0`, response: paged([]) },
    { match: `/notes?project_id=${item.project_id}&target_entity_type=session&target_entity_id=${item.session_id}&limit=200&offset=0`, response: paged([]) },
    { match: "/sessions/" + item.session_id, response: apiResponse(item) },
    {
      match: "/sessions/" + item.session_id + "/capture-link",
      response: apiResponse({ capture_url: "https://example.org/capture/" + item.session_id }),
    },
  ];
}

it.each([
  ["questions", "Local question?"],
  ["datasets", "local-data.csv"],
  ["sessions", "https://example.org/capture/" + firstSession.session_id],
  ["visualizations", "figures/local.png"],
])("shows %s details in local mode without signing in", async (resource, text) => {
  const recordId = firstSession.session_id;
  await openApp([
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

it.each(["close", "promote"])("lets a contributor %s a linked session while another project is read-only", async (action) => {
  const item = secondSession;
  const primary = question({ projectId: two.project_id, text: "New primary?" });
  const close = action === "close";
  const label = close ? "Close session" : "Promote to scientific";
  const updates = [];
  const path = "/sessions/" + item.session_id;
  await openApp([
    ...sessionRoutes(item, [primary]),
    { match: "/projects/project-1/access", response: apiResponse({ project_id: one.project_id, role: "viewer" }) },
    {
      match: "/projects/project-2/access",
      response: apiResponse({ project_id: two.project_id, role: "contributor" }),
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
  expect(field("Active project")).toHaveValue(one.project_id);
});

it("does not show a different session's debrief after navigating back during a close", async () => {
  const reply = delayedReply();
  const writes = [];
  const path = "/app/sessions/" + secondSession.session_id;
  await openApp([
    ...sessionRoutes(firstSession),
    ...sessionRoutes(secondSession),
    { match: /^\/sessions\?project_id=project-1/, response: paged([firstSession]) },
    {
      match: "/sessions/" + firstSession.session_id,
      method: "PATCH",
      response: ({ init }) => {
        writes.push(JSON.parse(init.body).status);
        return reply.response;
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
  await act(async () => reply.finish(apiResponse({ ...firstSession, status: "closed" })));
  expect(window.location.pathname).toBe(path);
  expect(screen.getByText(secondSession.session_id)).toBeVisible();
  expect(screen.queryByText(firstSession.session_id)).toBeNull();
  expect(screen.queryByRole("heading", { name: /debrief/i })).toBeNull();
});

it("lets each closed session receive its own voice memo without dismissing the previous receipt", async () => {
  const next = { ...secondSession, project_id: one.project_id, started_at: "2026-04-20T02:00:00Z" };
  const rows = [firstSession, next];
  const uploads = [];
  await openApp([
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

it("shows a denied role change and reloads the selected member's saved role on retry", async () => {
  const reader = { membership_id: "mem1", username: "Lee", user_id: "lee", role: "viewer" };
  let member = { ...reader, membership_id: "mem2", username: "Jordan", user_id: "jordan" };
  let denied = true;
  const routes = [
    { match: projectMembersPath(one.project_id), response: () => paged([reader, member]) },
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
  const view = await openApp(routes);
  await waitFor(() => expect(role("Jordan")).toBeEnabled());
  promote();
  expect(await screen.findByText("Permission denied")).toBeVisible();
  expect(role("Jordan")).toHaveValue("viewer");

  denied = false;
  promote();
  await screen.findByText("Project member updated.");
  view.unmount();
  await openApp(routes);
  await waitFor(() => expect(role("Jordan")).toHaveValue("contributor"));
  expect(role("Lee")).toHaveValue("viewer");
});

it("keeps an attached file after a failed commit and opens it in the saved dataset after retry", async () => {
  const file = { file_id: "trial", path: "trial.csv", checksum: "sum", size_bytes: 27 };
  let record = dataset({ datasetId: id(32) });
  const path = "/datasets/" + record.dataset_id;
  let unavailable = true;
  const routes = [
    { match: datasetListPath(one.project_id), response: () => paged([record]) },
    { match: datasetFilesPath(record.dataset_id), response: paged([file]) },
    { match: path, response: () => apiResponse(record) },
    {
      match: path,
      method: "PATCH",
      response: ({ init }) => {
        if (unavailable) return errorResponse("Commit temporarily unavailable", 503);
        record = { ...record, ...JSON.parse(init.body), commit_manifest: { files: [file] } };
        return apiResponse(record);
      },
    },
  ];
  const view = await openApp(routes);
  fireEvent.click(await screen.findByRole("button", { name: "Manage files" }));
  await waitFor(() => expect(button("Commit dataset")).toBeEnabled());
  click("Commit dataset");
  await screen.findByText("Commit temporarily unavailable");
  expect(screen.getByText(file.path)).toBeVisible();
  expect(button("Commit dataset")).toBeEnabled();

  unavailable = false;
  click("Commit dataset");
  await screen.findByText("Dataset committed.");
  expect(screen.getByText("No staged datasets for this project.")).toBeVisible();
  view.unmount();
  await openApp(routes, { path: "/app" + path });
  expect(await screen.findByText("committed", { exact: true })).toBeVisible();
  expect(screen.getByText(file.path)).toBeVisible();
  expect(screen.getByText(record.dataset_id)).toBeVisible();
});
