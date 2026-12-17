import * as React from "react";

import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { apiResponse, errorResponse, installFetchMock } from "../test/utils.js";
import { UsersPage } from "./users.jsx";

describe("UsersPage invitations", () => {
  it("creates an email-ready link and clears it when the invitation is revoked", async () => {
    const setBusy = vi.fn();
    const setFlash = vi.fn();
    const invitationId = "11111111-1111-4111-8111-111111111111";
    let invitation;
    installFetchMock([
      {
        match: "/auth/users?limit=200&offset=0",
        response: apiResponse([], 200, { limit: 200, offset: 0, total: 0 }),
      },
      {
        match: "/auth/invitations?limit=200&offset=0",
        response: () => apiResponse(invitation ? [invitation] : []),
      },
      {
        match: "/auth/invitations",
        method: "POST",
        response: ({ init }) => {
          if (new Headers(init.headers).get("Authorization") !== "Bearer admin-token") {
            return errorResponse("Unauthorized", 401);
          }
          invitation = {
            ...JSON.parse(init.body),
            created_at: "2026-06-16T12:00:00Z",
            expires_at: "2026-06-22T12:00:00Z",
            invitation_id: invitationId,
            status: "pending",
          };
          return apiResponse({
            ...invitation,
            invite_url: "https://lab.example.org/app/#invite=signed-token",
            mailto_url: "mailto:member%40example.org?subject=Lab%20Tracker%20invitation",
          }, 201);
        },
      },
      {
        match: `/auth/invitations/${invitationId}`,
        method: "DELETE",
        response: () => {
          invitation = { ...invitation, status: "revoked", revoked_at: "2026-06-16T12:01:00Z" };
          return apiResponse(invitation);
        },
      },
    ]);

    render(
      <UsersPage token="admin-token" canManageUsers setBusy={setBusy} setFlash={setFlash} />
    );

    fireEvent.change(screen.getByLabelText("Email"), {
      target: { value: "member@example.org" },
    });
    fireEvent.change(screen.getByLabelText("Global role"), {
      target: { value: "viewer" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Create invite" }));

    await waitFor(() => expect(setFlash).toHaveBeenCalledWith("Invitation link created."));
    expect(
      await screen.findByDisplayValue("https://lab.example.org/app/#invite=signed-token")
    ).toBeInTheDocument();
    expect(await screen.findByText("pending")).toBeVisible();
    expect(screen.getByText("Role: viewer")).toBeVisible();
    expect(screen.getByRole("link", { name: "Email invite" })).toHaveAttribute(
      "href",
      "mailto:member%40example.org?subject=Lab%20Tracker%20invitation"
    );

    fireEvent.click(screen.getByRole("button", { name: "Revoke invite" }));
    expect(await screen.findByText("revoked")).toBeVisible();
    expect(screen.getByText("member@example.org")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Revoke invite" })).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Invite link")).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Email invite" })).not.toBeInTheDocument();
  });
});

describe("UsersPage password reset", () => {
  const USER_ID = "22222222-2222-4222-8222-222222222222";
  const listedUser = {
    created_at: "2026-06-16T12:00:00Z",
    role: "editor",
    user_id: USER_ID,
    username: "member",
  };

  function renderResetPage(patchResponse) {
    installFetchMock([
      {
        match: "/auth/users?limit=200&offset=0",
        response: () => apiResponse([listedUser], 200, { limit: 200, offset: 0, total: 1 }),
      },
      {
        match: "/auth/invitations?limit=200&offset=0",
        response: apiResponse([], 200, { limit: 200, offset: 0, total: 0 }),
      },
      { match: `/auth/users/${USER_ID}`, method: "PATCH", response: patchResponse },
    ]);
    const setFlash = vi.fn();
    render(<UsersPage token="admin-token" canManageUsers setBusy={vi.fn()} setFlash={setFlash} />);
    return setFlash;
  }

  it("keeps the typed password when the reset is rejected", async () => {
    const setFlash = renderResetPage(
      errorResponse("Password must be at least 12 characters.", 422)
    );

    const input = await screen.findByLabelText("New password");
    fireEvent.change(input, { target: { value: "short-pass" } });
    fireEvent.click(screen.getByRole("button", { name: "Reset password" }));

    await waitFor(() =>
      expect(setFlash).toHaveBeenLastCalledWith("", "Password must be at least 12 characters.")
    );
    expect(screen.getByLabelText("New password")).toHaveValue("short-pass");
  });

  it("clears the typed password once the reset succeeds", async () => {
    let reset;
    const setFlash = renderResetPage(({ init }) => {
      reset = JSON.parse(init.body);
      return apiResponse(listedUser);
    });

    const input = await screen.findByLabelText("New password");
    fireEvent.change(input, { target: { value: "a-long-enough-password" } });
    fireEvent.click(screen.getByRole("button", { name: "Reset password" }));

    await waitFor(() => expect(setFlash).toHaveBeenLastCalledWith("Password reset."));
    expect(reset).toEqual({ password: "a-long-enough-password" });
    await waitFor(() => expect(screen.getByLabelText("New password")).toHaveValue(""));
  });
});
