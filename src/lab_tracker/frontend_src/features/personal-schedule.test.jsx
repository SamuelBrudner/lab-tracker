import * as React from "react";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { expect, it, vi } from "vitest";

import { apiResponse, installFetchMock } from "../test/utils.js";
import { DailyReviewScheduleForm } from "./daily-review-schedule.jsx";

const match = "/projects/study/graph-draft-batch-settings";
const earlier = {
  project_id: "study", user_id: "lee", enabled: true, cadence_minutes: 720,
  review_email_available: true, email_notifications_enabled: true,
  notification_email: "lee@example.edu", run_at_local_time: "18:00",
  timezone_name: "UTC", external_context_policy: "project_notes",
};
const newer = {
  ...earlier, enabled: false, email_notifications_enabled: false,
  notification_email: null, external_context_policy: "own_notes_only",
  timezone_name: "Europe/London",
};
const props = { projectId: "study", canManage: true, setBusy: vi.fn(), setFlash: vi.fn() };
const save = () => screen.getByRole("button", { name: "Save cadence" });
const email = () => screen.getByLabelText("Notification email");
const cadence = () => screen.getByLabelText("Cadence");

it("does not restore a paused review, withdrawn email or wider sharing from a stale tab", async () => {
  let stored = earlier;
  installFetchMock([
    { match, response: () => apiResponse(stored) },
    { match, method: "PATCH", response: ({ init }) => {
      stored = { ...stored, ...JSON.parse(init.body) };
      return apiResponse(stored);
    } },
  ]);
  const form = <DailyReviewScheduleForm {...props} token="lee" />;
  const { unmount } = render(form);
  await waitFor(() => expect(email()).toHaveValue("lee@example.edu"));
  stored = newer;
  fireEvent.change(cadence(), { target: { value: "10080" } });
  fireEvent.click(save());
  await waitFor(() => expect(screen.getByLabelText("Enabled")).not.toBeChecked());
  expect(screen.getByLabelText("Context sent to the AI provider")).toHaveValue("own_notes_only");
  expect(screen.getByLabelText("Time zone")).toHaveValue("Europe/London");
  expect(email()).toHaveValue("");
  unmount();
  render(form);
  await waitFor(() => expect(cadence()).toHaveValue("10080"));
  expect(screen.getByLabelText("Enabled")).not.toBeChecked();
  expect(screen.getByLabelText("Context sent to the AI provider")).toHaveValue("own_notes_only");
  expect(email()).toBeDisabled();
  expect(email()).toHaveValue("");
});

it("prevents an overlapping timing edit and reflects the saved address after normalization", async () => {
  const pending = Promise.withResolvers();
  installFetchMock([
    { match, response: apiResponse(earlier) },
    { match, method: "PATCH", response: pending.promise },
  ]);
  render(<DailyReviewScheduleForm {...props} token="lee" />);
  await waitFor(() => expect(email()).toHaveValue("lee@example.edu"));
  fireEvent.change(email(), { target: { value: "new@EXAMPLE.EDU" } });
  fireEvent.click(save());
  expect(cadence()).toBeDisabled();
  expect(email()).toBeDisabled();
  expect(save()).toBeDisabled();
  await act(async () => pending.resolve(apiResponse({
    ...earlier, notification_email: "new@example.edu",
  })));
  expect(email()).toHaveValue("new@example.edu");
  expect(save()).toBeEnabled();
});

it("keeps another account's consent and delivery state after the old save finishes", async () => {
  const pending = Promise.withResolvers();
  installFetchMock([
    { match, response: [apiResponse(earlier), apiResponse({ ...newer, user_id: "maya" })] },
    { match, method: "PATCH", response: pending.promise },
  ]);
  const view = token => <DailyReviewScheduleForm {...props} token={token} />;
  const { rerender } = render(view("lee"));
  await waitFor(() => expect(email()).toHaveValue("lee@example.edu"));
  fireEvent.click(screen.getByLabelText(/I consent to send/));
  fireEvent.click(save());
  rerender(view("maya"));
  await waitFor(() => expect(screen.getByLabelText("Time zone")).toHaveValue("Europe/London"));
  await act(async () => pending.resolve(apiResponse({
    ...earlier, external_provider_acknowledged_at: "2026-12-01T00:00:00Z",
  })));
  expect(screen.getByLabelText(/I consent to send/)).not.toBeChecked();
  expect(email()).toHaveValue("");
  expect(screen.queryByText(/^Acknowledged /)).toBeNull();
});
