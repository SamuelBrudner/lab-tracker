import * as React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { expect, it } from "vitest";

import { onboarding, PROJECT_ID } from "../test/member-onboarding.js";
import { App } from "../app-shell.jsx";
import { TOKEN_STORAGE_KEY } from "../shared/constants.js";
import { emptyWorkspace, emptySummary } from "../test/background.js";
import { apiResponse, installAppFetchMock } from "../test/utils.js";
import { paged, project, projectsPath } from "../test/fixtures.js";

it.each([
  ["editor", "contributor", "Orient me to this project"],
  ["viewer", "viewer", "View project orientation"],
])("opens the documented orientation from Home with %s access", async (role, membership, label) => {
  const writable = membership === "contributor";
  const resource = onboarding({ role: membership });
  resource.capabilities.can_create_checkpoint = writable;
  resource.capabilities.can_align = writable;
  resource.capabilities.can_capture = writable;
  localStorage.setItem(TOKEN_STORAGE_KEY, "member-session");
  installAppFetchMock([
    {
      match: "/auth/me",
      response: apiResponse({ role, user_id: "member-1", username: "member", created_at: "2026-01-01T00:00:00Z" },
        200, { auth_enabled: true }),
    },
    { match: projectsPath, response: paged([project(PROJECT_ID, "Rig trials")]) },
    { match: `/projects/${PROJECT_ID}/access`, response: apiResponse({ project_id: PROJECT_ID, role: membership }) },
    { match: `/projects/${PROJECT_ID}/member-onboarding`, response: apiResponse(resource) },
    ...emptyWorkspace(PROJECT_ID),
    ...emptySummary(PROJECT_ID),
  ]);
  render(<App />);
  const start = await screen.findByRole("button", { name: label });
  expect(start).toBeVisible();
  fireEvent.click(start);
  expect(await screen.findByRole("heading", { name: "Start tracking Rig trials from where it is now" })).toBeVisible();
  expect(window.location.pathname).toBe(`/app/projects/${PROJECT_ID}/onboarding`);
  const field = screen.getByLabelText("What output or decision are you working toward now?");
  if (writable) {
    expect(field).toBeEnabled();
  } else {
    expect(screen.getByRole("heading", { name: "Read-only orientation" })).toBeVisible();
    expect(field).toBeDisabled();
  }
});
