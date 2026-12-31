import * as React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { expect, it } from "vitest";

import { PortfolioHome } from "./portfolio-home.jsx";
import { apiResponse, errorResponse, installFetchMock } from "../test/utils.js";

const match = /^\/portfolio\/summary\?/;
const counts = {
  open_question_count: 3, staged_analysis_count: 0, draft_dataset_count: 1,
  committed_dataset_count: 2, unreviewed_claim_count: 1,
};
const earlier = {
  ...counts,
  name: "Earlier study", project_id: "earlier", status: "active",
  owners: [{ username: "Lee", user_id: "lee" }],
  triage_flags: [{ key: "overdue_goals", label: "Overdue goals", count: 2 }],
};
const later = { ...counts, name: "Current study", project_id: "later", status: "active", triage_flags: [] };
const group = project => ({ project_count: 1, projects: [project] });
const current = apiResponse([group(later)]);
const refresh = () => screen.getByRole("button", { name: "Refresh" });

it("removes stale project actions and owner details after losing access and recovers on refresh", async () => {
  const { promise, resolve } = Promise.withResolvers();
  installFetchMock([{ match, response: [apiResponse([group(earlier)]), promise, current] }]);
  render(<PortfolioHome enabled authEnabled token="owner" />);
  expect(await screen.findByText("Owners: Lee")).toBeVisible();
  fireEvent.click(refresh());
  expect(refresh()).toBeDisabled();
  expect(screen.queryByRole("button", { name: "Open project" })).toBeNull();
  await React.act(async () => resolve(errorResponse("Access changed", 403)));
  expect(await screen.findByText("Access changed")).toBeVisible();
  expect(screen.queryByText("Earlier study")).toBeNull();
  expect(screen.queryByText("Owners: Lee")).toBeNull();
  expect(screen.queryByText("3 open questions")).toBeNull();
  expect(screen.queryByText("Overdue goals: 2")).toBeNull();
  expect(screen.queryByRole("button", { name: "Open project" })).toBeNull();
  fireEvent.click(refresh());
  expect(await screen.findByText("Current study")).toBeVisible();
  expect(screen.getByText("3 open questions")).toBeVisible();
  expect(screen.queryByText("Access changed")).toBeNull();
});

it("distinguishes an unknown question count from a real zero and can reload it", async () => {
  const missing = group({ ...earlier, open_question_count: undefined });
  installFetchMock([{ match, response: [apiResponse([missing]), apiResponse([group(earlier)])] }]);
  render(<PortfolioHome enabled authEnabled token="owner" />);
  expect(await screen.findByText("open questions unavailable")).toBeVisible();
  expect(screen.queryByText("0 open questions")).toBeNull();
  expect(screen.getByText("0 staged analyses")).toBeVisible();
  fireEvent.click(refresh());
  expect(await screen.findByText("3 open questions")).toBeVisible();
  expect(screen.queryByText("open questions unavailable")).toBeNull();
});

it.each([
  ["unavailable", errorResponse("Server unavailable", 503)],
  ["truncated", apiResponse([{ ...group(earlier), project_count: 2 }])],
  ["negative claim count", apiResponse([group({ ...earlier, unreviewed_claim_count: -1 })])],
  ["missing flags", apiResponse([group({ ...earlier, triage_flags: undefined })])],
  ["repeated ungrouped section", apiResponse([group(earlier), group(later)])],
  ["repeated project across pages", [
    apiResponse([group(earlier)], 200, { offset: 0, limit: 1, total: 2 }),
    apiResponse([{ ...group(earlier), project_group: { group_id: "second", name: "Second" } }],
      200, { offset: 1, limit: 1, total: 2 }),
  ]],
])("distinguishes a failed portfolio from a confirmed empty list (%s)", async (_, failure) => {
  installFetchMock([{ match, response: [failure, apiResponse([])].flat() }]);
  render(<PortfolioHome enabled authEnabled token="owner" />);
  expect(await screen.findByRole("alert")).toBeVisible();
  expect(screen.queryByText("No portfolio rows available.")).toBeNull();
  expect(screen.queryByText("Triage flags")).toBeNull();
  expect(screen.queryByText("Earlier study")).toBeNull();
  fireEvent.click(refresh());
  expect(await screen.findByText("No portfolio rows available.")).toBeVisible();
  expect(screen.getByText("Triage flags")).toBeVisible();
  expect(screen.queryByRole("alert")).toBeNull();
});

it.each([
  ["data", apiResponse([group(earlier)])],
  ["failure", errorResponse("Expired session", 403)],
])("keeps the refreshed portfolio when old credentials return late %s", async (_, stale) => {
  const { promise, resolve } = Promise.withResolvers();
  installFetchMock([{ match, response: [promise, current] }]);
  const view = token => <PortfolioHome enabled authEnabled token={token} />;
  const { rerender } = render(view("before"));
  expect(await screen.findByText("Loading...")).toBeVisible();
  rerender(view("after"));
  expect(await screen.findByText("Current study")).toBeVisible();
  await React.act(async () => resolve(stale));
  expect(screen.queryByText("Expired session")).toBeNull();
  expect(screen.queryByText("Earlier study")).toBeNull();
  expect(screen.getByText("Current study")).toBeVisible();
  expect(screen.getByRole("button", { name: "Open project" })).toBeVisible();
});
