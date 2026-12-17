import * as React from "react";
import { emptyWorkspace, emptySummary, mobilePanels } from "../test/background.js";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";

import { App } from "../app-shell.jsx";
import { TOKEN_STORAGE_KEY } from "../shared/constants.js";
import { analysis, apiResponse, note, paged, project, projectsPath } from "../test/fixtures.js";
import { errorResponse, installAppFetchMock } from "../test/utils.js";

async function openCapture(path, field, submit, routes = []) {
  localStorage.setItem(TOKEN_STORAGE_KEY, "capture-user");
  window.history.replaceState({}, "", path);
  installAppFetchMock([
    ...routes,
    { match: "/auth/me", response: apiResponse({ role: "admin", username: "sam" }) },
    { match: projectsPath, response: paged([project("project-1", "One"), project("project-2", "Two")]) },
    { match: "/portfolio/summary?limit=100&offset=0", response: paged([]) },
    ...emptyWorkspace("project-1"),
    ...emptyWorkspace("project-2"),
    ...emptySummary("project-1"),
    ...emptySummary("project-2"),
    ...mobilePanels("project-1"),
    {
      match: "/notes",
      method: "POST",
      response: ({ init }) => submit(JSON.parse(init.body)),
    },
    { match: "/notes/upload-file", method: "POST", response: ({ init }) => submit(init.body) },
  ]);
  const view = await act(async () => render(<App />));
  const selector = path === "/app" ? "Active project" : "Project";
  await waitFor(() => expect(screen.getByLabelText(selector)).toHaveValue("project-1"));
  await waitFor(() => expect(screen.getByLabelText(field)).toBeEnabled());
  return view;
}

function type(label, value) {
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
}

function selectFile(label, name, type = "image/png") {
  fireEvent.change(screen.getByLabelText(label), {
    target: { files: [new File(["fixture"], name, { type })] },
  });
}

function click(name) {
  fireEvent.click(screen.getByRole("button", { name }));
}

it("starts with blank editors when a second account signs in to the same project", async () => {
  const first = { role: "admin", username: "sam", user_id: "user-1" };
  const second = { role: "admin", username: "jo", user_id: "user-2" };
  await openCapture("/app", "Raw note text", undefined, [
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
  for (const label of fields) type(label, "Private draft");
  click("Sign out");
  await screen.findByRole("heading", { name: "Sign In" });
  type("Username", second.username);
  type("Password", "test-password");
  click("Sign in");
  await screen.findByText(second.username);
  await waitFor(() => expect(screen.getByLabelText("Raw note text")).toBeEnabled());
  expect(screen.getByLabelText("Active project")).toHaveValue("project-1");
  for (const label of fields) expect(screen.getByLabelText(label)).toHaveValue("");
  expect(screen.queryByRole("button", { name: "Restore them" })).toBeNull();
});

it("restores an unfinished project description on the phone capture page", async () => {
  const view = await openCapture("/app/capture", "Description");
  type("Description", "Unfinished plan");
  view.unmount();
  await openCapture("/app/capture", "Description");
  expect(screen.getByLabelText("Description")).toHaveValue("");
  fireEvent.click(await screen.findByRole("button", { name: "Restore them" }));
  expect(screen.getByLabelText("Description")).toHaveValue("Unfinished plan");
  expect(screen.queryByRole("button", { name: "Restore them" })).toBeNull();
});

it("keeps the new project's analyses when an archive in the old project finishes", async () => {
  const rows = ["old-1", "old-2", "new"].map((codeVersion) =>
    analysis({
      analysisId: codeVersion,
      codeVersion,
      projectId: codeVersion === "new" ? "project-2" : "project-1",
      status: "committed",
    })
  );
  let finish;
  await openCapture("/app", "Raw note text", undefined, [
    {
      match: /^\/analyses\?/,
      response: ({ url }) => {
        const params = new URL(url, location.href).searchParams;
        return paged(rows.filter((row) =>
          row.project_id === params.get("project_id") && row.status === params.get("status")
        ));
      },
    },
    {
      match: /^\/analyses\/old-/,
      method: "PATCH",
      response: ({ init, url }) => {
        const row = rows.find((item) => url.endsWith(item.analysis_id));
        row.status = JSON.parse(init.body).status;
        return new Promise((resolve) => { finish = () => resolve(apiResponse(row)); });
      },
    },
  ]);
  fireEvent.click((await screen.findAllByRole("button", { name: "Archive analysis" }))[0]);
  await waitFor(() => expect(rows.filter((row) => row.status === "archived")).toHaveLength(1));
  type("Active project", "project-2");
  await screen.findByText("code_version: new");
  await act(async () => finish());
  await screen.findByText("Analysis archived.");
  expect(screen.getByText("code_version: new")).toBeVisible();
  expect(screen.queryByText(/^code_version: old-/)).toBeNull();
});

it.each([false, true])("clears file and transcript on project change (navigate first: %s)", async (leave) => {
  const uploads = [];
  await openCapture("/app", "Select file", (body) => {
    uploads.push([body.get("project_id"), body.get("file").name, body.get("transcribed_text")]);
    return apiResponse(note({ projectId: "project-2" }), 201);
  });
  selectFile("Select file", "one.txt", "text/plain");
  type("Manual transcript (optional)", "One");
  if (leave) {
    click("Phone capture");
    await screen.findByLabelText("Message or hint");
    click("Workspace");
    await screen.findByLabelText("Select file");
  }
  type("Active project", "project-2");
  await waitFor(() => expect(screen.getByLabelText("Select file")).toBeEnabled());
  expect(screen.getByLabelText("Select file").files).toHaveLength(0);
  expect(screen.getByLabelText("Manual transcript (optional)")).toHaveValue("");
  click("Upload note file");
  expect(await screen.findByText("Select a file before upload.")).toBeVisible();
  selectFile("Select file", "two.txt", "text/plain");
  click("Upload note file");
  expect(await screen.findByText("Note file uploaded.")).toBeVisible();
  expect(uploads).toEqual([["project-2", "two.txt", null]]);
});

it("keeps a file after an unconfirmed save and retries it with the same ID", async () => {
  const uploads = [];
  await openCapture("/app", "Select file", (body) => {
    uploads.push(Object.fromEntries(body));
    return uploads.length === 1 ? apiResponse({}) : apiResponse(note());
  });
  selectFile("Select file", "sample.txt", "text/plain");
  type("Manual transcript (optional)", "Keep this");
  click("Upload note file");
  expect(await screen.findByText(/did not confirm the note/i)).toBeVisible();
  expect(screen.getByLabelText("Manual transcript (optional)")).toHaveValue("Keep this");
  click("Upload note file");
  expect(await screen.findByText("Note file uploaded.")).toBeVisible();
  expect(uploads[0].client_capture_id).toBeTruthy();
  expect(uploads[1]).toEqual(uploads[0]);
});

describe.each([
  ["/app", "Raw note text", "Save text note", "Text note added."],
  ["/app/capture", "Message or hint", "Save capture", "Capture saved for review."],
])("%s note editor", (path, label, button, success) => {
  it("keeps a second draft editable when the first save finishes", async () => {
    const submitted = [];
    let finish;
    await openCapture(path, label, (body) => {
      submitted.push(body.raw_content);
      return new Promise((resolve) => { finish = resolve; });
    });
    type(label, "First");
    await waitFor(() => expect(screen.getByRole("button", { name: button })).toBeEnabled());
    click(button);
    await waitFor(() => expect(submitted).toEqual(["First"]));
    type(label, "Second");
    await act(async () => finish(apiResponse(note(), 201)));
    expect(await screen.findByText(success)).toBeVisible();
    expect(submitted).toEqual(["First"]);
    expect(screen.getByLabelText(label)).toHaveValue("Second");
  });

  it("keeps an unconfirmed draft and retries it as one capture", async () => {
    const submissions = [];
    await openCapture(path, label, (body) => {
      submissions.push(body);
      return submissions.length === 1 ? apiResponse({}) : apiResponse(note());
    });
    type(label, "Keep me");
    await waitFor(() => expect(screen.getByRole("button", { name: button })).toBeEnabled());
    click(button);
    expect(await screen.findByText(/did not confirm the note/i)).toBeVisible();
    expect(screen.queryByText(success)).not.toBeInTheDocument();
    expect(screen.getByLabelText(label)).toHaveValue("Keep me");
    click(button);
    expect(await screen.findByText(success)).toBeVisible();
    expect(screen.getByLabelText(label)).toHaveValue("");
    expect(submissions[0].client_capture_id).toBeTruthy();
    expect(submissions[1]).toEqual(submissions[0]);
  });
});

it("uses each photo's own caption and starts the next text note with no hint", async () => {
  const notes = [];
  await openCapture("/app/capture", "Message or hint", (body) => {
    if (body instanceof FormData) {
      notes.push([body.get("file").name, JSON.parse(body.get("metadata")).capture_hint]);
    } else {
      notes.push([body.raw_content, body.metadata.capture_hint]);
    }
    return apiResponse(note({ noteId: "note-" + notes.length }), 201);
  });
  for (const text of ["First", "Second", "Text only"]) {
    type("Message or hint", text);
    if (text !== "Text only") {
      selectFile("Photo file", text + ".png");
    }
    click("Save capture");
    expect(await screen.findByText("Capture saved for review.")).toBeVisible();
    expect(screen.getByLabelText("Short hint (optional)")).toHaveValue("");
  }
  expect(notes).toEqual([["First.png", "First"], ["Second.png", "Second"], ["Text only", undefined]]);
});

it("retries only the unconfirmed part of a photo and voice capture", async () => {
  const requests = [];
  await openCapture("/app/capture", "Message or hint", (body) => {
    requests.push(Object.fromEntries(body));
    return requests.length === 2 ? apiResponse({ note_id: "  " }) : apiResponse(note());
  });
  selectFile("Photo file", "first.png");
  selectFile("Voice recording", "comment.wav", "audio/wav");
  type("Message or hint", "Context");
  click("Save capture");
  expect(await screen.findByText(/did not confirm the note/i)).toBeVisible();
  expect(screen.getByLabelText("Message or hint")).toHaveValue("Context");
  click("Save capture");
  expect(await screen.findByText("Capture saved for review.")).toBeVisible();
  expect(requests.map(({ file }) => file.name)).toEqual(["first.png", "comment.wav", "comment.wav"]);
  expect(requests[2]).toEqual(requests[1]);
});

// Model the notes API's filtering, ordering and page boundaries. Keep rows
// in creation order so a request for the first page alone misses new notes.
function listedNotes(rows) {
  return {
    match: /^\/notes\?/,
    response: ({ url }) => {
      const params = new URL(url, location.href).searchParams;
      const source = params.get("capture_source");
      const limit = Number(params.get("limit") || 50);
      const offset = Number(params.get("offset") || 0);
      const matches = rows.filter((item) =>
        item.project_id === params.get("project_id") &&
        (!source || item.metadata.capture_source === source)
      );
      if (params.get("recent_first") === "true") {
        matches.reverse();
      }
      return paged(matches.slice(offset, offset + limit), { limit, offset, total: matches.length });
    },
  };
}

function textNote(text, projectId = "project-1", metadata = {}) {
  return note({ noteId: "id-" + text, projectId, metadata, rawContent: text, transcribedText: null });
}

it("keeps the second project's notes and count when a save for the first finishes late", async () => {
  const rows = [textNote("One note"), textNote("Other note", "project-2")];
  let finish;
  await openCapture("/app", "Raw note text", (body) => new Promise((resolve) => {
    finish = () => {
      const saved = textNote(body.raw_content, body.project_id);
      rows.push(saved);
      resolve(apiResponse(saved, 201));
    };
  }), [listedNotes(rows)]);
  expect(await screen.findByText("One note")).toBeVisible();
  type("Raw note text", "Another note");
  await waitFor(() => expect(screen.getByRole("button", { name: "Save text note" })).toBeEnabled());
  click("Save text note");
  await waitFor(() => expect(finish).toBeTypeOf("function"));
  type("Active project", "project-2");
  expect(await screen.findByText("Other note")).toBeVisible();
  await act(async () => finish());
  expect(await screen.findByText("Text note added.")).toBeVisible();
  expect(screen.getByLabelText("Active project")).toHaveValue("project-2");
  expect(screen.getByText("Other note")).toBeVisible();
  expect(screen.queryByText("One note")).toBeNull();
  expect(screen.getByText("Notes").parentElement).toHaveTextContent("Notes1");
});

it("shows the five newest workspace notes first", async () => {
  const notes = Array.from({ length: 6 }, (_, i) => textNote("Entry " + (i + 1)));
  await openCapture("/app", "Raw note text", undefined, [listedNotes(notes)]);
  expect(await screen.findByText("Entry 6")).toBeVisible();
  expect(screen.getAllByText(/^Entry /).map((item) => item.textContent))
    .toEqual(["Entry 6", "Entry 5", "Entry 4", "Entry 3", "Entry 2"]);
});

it("lists recent phone captures even when newer workspace notes fill a page", async () => {
  const notes = Array.from({ length: 11 }, (_, i) =>
    textNote("Phone " + (i + 1), "project-1", { capture_source: "mobile_capture" })
  );
  notes.push(...Array.from({ length: 11 }, (_, i) => textNote("Workspace " + i)));
  await openCapture("/app/capture", "Message or hint", undefined, [listedNotes(notes)]);
  expect(await screen.findByText("Phone 11")).toBeVisible();
  expect(screen.getAllByText(/^Phone \d/)).toHaveLength(10);
  expect(screen.queryByText("Phone 1")).toBeNull();
  expect(screen.queryByText("Workspace 10")).toBeNull();
});

it("shows the first successful phone save under Pending review without reloading", async () => {
  const rows = [];
  await openCapture("/app/capture", "Message or hint", (body) => {
    const saved = textNote(body.raw_content, body.project_id, body.metadata);
    rows.push(saved);
    return apiResponse(saved, 201);
  }, [listedNotes(rows)]);
  type("Message or hint", "New phone note");
  click("Save capture");
  expect(await screen.findByText("Capture saved for review.")).toBeVisible();
  expect(await screen.findByText("New phone note")).toBeVisible();
  expect(screen.queryByText("No recent captures for this project.")).toBeNull();
});

it("lets a contributor compose before the last page of project members arrives", async () => {
  const members = Array.from({ length: 200 }, (_, i) => ({
    membership_id: "membership-" + i, user_id: "reader-" + i, role: "viewer",
  }));
  const sam = { membership_id: "last", user_id: "user-1", role: "contributor", username: "sam-last" };
  let release;
  const lastPage = new Promise((resolve) => { release = resolve; });
  await openCapture("/app", "Raw note text", (body) =>
    apiResponse(textNote(body.raw_content, body.project_id), 201), [
    { match: "/auth/me", response: apiResponse({ role: "editor", username: "sam" }) },
    {
      match: "/projects/project-1/access",
      response: apiResponse({ project_id: "project-1", role: "contributor" }),
    },
    {
      match: /^\/projects\/project-1\/members\?/,
      response: ({ url }) => new URL(url, location.href).searchParams.get("offset") === "200"
        ? lastPage : paged(members, { total: 201 }),
    },
  ]);
  type("Raw note text", "Contributor note");
  await waitFor(() => expect(screen.getByRole("button", { name: "Save text note" })).toBeEnabled());
  click("Save text note");
  expect(await screen.findByText("Text note added.")).toBeVisible();
  await act(async () => release(paged([sam], { offset: 200, total: 201 })));
  expect(await screen.findByText("sam-last")).toBeVisible();
});

it("keeps both project selectors fixed when capturing a photo for a linked project", async () => {
  const photos = [];
  await openCapture("/app/capture?project_id=project-1", "Message or hint", (body) => {
    photos.push([body.get("project_id"), body.get("file").name]);
    return apiResponse(note(), 201);
  });
  selectFile("Photo file", "linked.png");
  expect(screen.getByLabelText("Project")).toBeDisabled();
  expect(screen.getByLabelText("Active project")).toBeDisabled();
  click("Save capture");
  expect(await screen.findByText("Capture saved for review.")).toBeVisible();
  expect(photos).toEqual([["project-1", "linked.png"]]);
});
