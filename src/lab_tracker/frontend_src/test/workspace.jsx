import * as React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";

import { App } from "../app-shell.jsx";
import { TOKEN_STORAGE_KEY } from "../shared/constants.js";
import { emptyWorkspace, emptySummary } from "./background.js";
import { apiResponse, paged, project, questionRefactorsPath, targetedQuestionNotesPath } from "./fixtures.js";
import { installAppFetchMock } from "./utils.js";

// A signed-in workspace with two empty projects. Feature tests supply only
// the records and save behavior needed for their journey.
export const fixtureId = (n) => "00000000-0000-4000-8000-" + String(n).padStart(12, "0");
export const firstProject = project("project-1", "One");
export const secondProject = project("project-2", "Two");
export const field = (name) => screen.getByLabelText(name);
export const change = (name, value) => fireEvent.change(field(name), { target: { value } });
export const button = (name) => screen.getByRole("button", { name });
export const click = (name) => fireEvent.click(button(name));

export async function openWorkspace(routes, { path = "/app", local = false, role = "admin" } = {}) {
  if (!local) localStorage.setItem(TOKEN_STORAGE_KEY, "fixture-session");
  window.history.replaceState({}, "", path);
  installAppFetchMock([
    ...routes,
    {
      match: "/auth/me",
      response: apiResponse({ role, username: "sam" }, 200, { auth_enabled: !local }),
    },
    { match: "/projects?limit=200&offset=0", response: paged([firstProject, secondProject]) },
    { match: "/portfolio/summary?limit=100&offset=0", response: paged([]) },
    ...emptyWorkspace(firstProject.project_id),
    ...emptyWorkspace(secondProject.project_id),
    ...emptySummary(firstProject.project_id),
    ...emptySummary(secondProject.project_id),
  ]);
  const view = render(<App />);
  await waitFor(() => expect(field("Active project")).toHaveValue(firstProject.project_id));
  return view;
}

export function questionRoutes(questionId) {
  return [
    { match: questionRefactorsPath(questionId), response: paged([]) },
    { match: targetedQuestionNotesPath(firstProject.project_id, questionId), response: paged([]) },
  ];
}

export function sessionRoutes(item, active = []) {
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
