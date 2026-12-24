import * as React from "react";

import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { apiResponse, errorResponse, installFetchMock } from "../test/utils.js";
import { UsersPage } from "./users.jsx";

function Admin({ token = "admin-token", canManageUsers = true }) {
  const [notice, setNotice] = React.useState("");
  const setFlash = React.useCallback((message, error) => setNotice(error || message), []);
  return (
    <>
      <UsersPage token={token} canManageUsers={canManageUsers} setBusy={() => {}} setFlash={setFlash} />
      <p role="status">{notice}</p>
    </>
  );
}

describe("UsersPage invitations", () => {
  function renderInvites({ link = "https://lab.example.org/app/#invite=signed-token", delay } = {}) {
    const issued = [];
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
        response: async ({ init }) => {
          if (new Headers(init.headers).get("Authorization") !== "Bearer admin-token") {
            return errorResponse("Unauthorized", 401);
          }
          await delay;
          invitation = {
            ...JSON.parse(init.body),
            created_at: "2026-06-16T12:00:00Z",
            expires_at: "2026-06-22T12:00:00Z",
            invitation_id: invitationId,
            status: "pending",
          };
          issued.push(invitation.email);
          return apiResponse({
            ...invitation,
            invite_url: link,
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

    render(<Admin />);
    return issued;
  }

  it("creates an email-ready link and clears it when the invitation is revoked", async () => {
    renderInvites();
    fireEvent.change(screen.getByLabelText("Email"), {
      target: { value: "member@example.org" },
    });
    fireEvent.change(screen.getByLabelText("Global role"), {
      target: { value: "viewer" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Create invite" }));

    expect(await screen.findByText("Invitation link created.")).toBeVisible();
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

  it("issues only one link when the admin clicks twice before the reply", async () => {
    const reply = Promise.withResolvers();
    const issued = renderInvites({ delay: reply.promise });
    const button = screen.getByRole("button", { name: "Create invite" });
    fireEvent.change(screen.getByLabelText("Email"), { target: { value: "new@example.org" } });
    fireEvent.click(button);
    fireEvent.click(button);
    reply.resolve();
    expect(await screen.findByLabelText("Invite link")).toBeVisible();
    expect(issued).toEqual(["new@example.org"]);
  });

  it("lets the admin revoke an invitation that arrived without a usable link", async () => {
    renderInvites({ link: null });
    const email = screen.getByLabelText("Email");
    fireEvent.change(email, { target: { value: "member@example.org" } });
    fireEvent.click(screen.getByRole("button", { name: "Create invite" }));
    expect(await screen.findByText("pending")).toBeVisible();
    expect(screen.getByRole("status")).toHaveTextContent(/no invite link/i);
    expect(email).toHaveValue("member@example.org");
    expect(screen.queryByLabelText("Invite link")).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Email invite" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Revoke invite" }));
    expect(await screen.findByText("revoked")).toBeVisible();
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

  function renderResetPage(patchResponse, users = () => apiResponse([listedUser])) {
    installFetchMock([
      {
        match: "/auth/users?limit=200&offset=0",
        response: users,
      },
      {
        match: "/auth/invitations?limit=200&offset=0",
        response: apiResponse([], 200, { limit: 200, offset: 0, total: 0 }),
      },
      { match: `/auth/users/${USER_ID}`, method: "PATCH", response: patchResponse },
    ]);
    return render(<Admin />);
  }

  it("keeps a draft through token renewal but drops it after losing access", async () => {
    const page = renderResetPage();
    const input = await screen.findByLabelText("New password");
    fireEvent.change(input, { target: { value: "unsaved-replacement" } });
    page.rerender(<Admin token="renewed-token" />);
    expect(await screen.findByLabelText("New password")).toHaveValue("unsaved-replacement");
    page.rerender(<Admin canManageUsers={false} />);
    expect(screen.getByText("Admin privileges are required.")).toBeVisible();
    page.rerender(<Admin token="other-admin" />);
    expect(await screen.findByLabelText("New password")).toHaveValue("");
  });

  it("leaves a revoked admin's next screen free of late save notices", async () => {
    const reply = Promise.withResolvers();
    const page = renderResetPage(() => reply.promise);
    fireEvent.change(await screen.findByLabelText("New password"), {
      target: { value: "pending-password" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Reset password" }));
    page.rerender(<Admin canManageUsers={false} />);
    await act(async () => reply.resolve(apiResponse(listedUser)));
    expect(screen.getByText("Admin privileges are required.")).toBeVisible();
    expect(screen.queryByText("Password reset.")).not.toBeInTheDocument();
  });

  it("keeps the typed password when the reset is rejected", async () => {
    renderResetPage(
      errorResponse("Password must be at least 12 characters.", 422)
    );

    const input = await screen.findByLabelText("New password");
    fireEvent.change(input, { target: { value: "short-pass" } });
    fireEvent.click(screen.getByRole("button", { name: "Reset password" }));

    expect(await screen.findByText("Password must be at least 12 characters.")).toBeVisible();
    expect(screen.getByLabelText("New password")).toHaveValue("short-pass");
  });

  it("clears the typed password once the reset succeeds", async () => {
    let reset;
    renderResetPage(({ init }) => {
      reset = JSON.parse(init.body);
      return apiResponse(listedUser);
    });

    const input = await screen.findByLabelText("New password");
    fireEvent.change(input, { target: { value: "a-long-enough-password" } });
    fireEvent.click(screen.getByRole("button", { name: "Reset password" }));

    expect(await screen.findByText("Password reset.")).toBeVisible();
    expect(reset).toEqual({ password: "a-long-enough-password" });
    await waitFor(() => expect(screen.getByLabelText("New password")).toHaveValue(""));
  });

  it("keeps a newer password draft and submits it only on the next reset", async () => {
    const first = Promise.withResolvers();
    const saved = [];
    renderResetPage(async ({ init }) => {
      const { password } = JSON.parse(init.body);
      if (password === "first-password") await first.promise;
      saved.push(password);
      return apiResponse(listedUser);
    });
    const input = await screen.findByLabelText("New password");
    const button = screen.getByRole("button", { name: "Reset password" });
    fireEvent.change(input, { target: { value: "first-password" } });
    fireEvent.click(button);
    fireEvent.click(button);
    fireEvent.change(input, { target: { value: "second-password" } });
    first.resolve();
    expect(await screen.findByText("Password reset.")).toBeVisible();
    expect(input).toHaveValue("second-password");
    fireEvent.click(button);
    await waitFor(() => expect(input).toHaveValue(""));
    expect(saved).toEqual(["first-password", "second-password"]);
  });

  it("reports a failed directory reload and retries it without resetting the password twice", async () => {
    const saved = [];
    const extraUser = { ...listedUser, user_id: "another-id", username: "new member" };
    renderResetPage(({ init }) => {
      saved.push(JSON.parse(init.body).password);
      return apiResponse(listedUser);
    }, [
      apiResponse([listedUser]),
      errorResponse("Directory unavailable", 503),
      apiResponse([listedUser, extraUser]),
    ]);
    const input = await screen.findByLabelText("New password");
    fireEvent.change(input, { target: { value: "first-password" } });
    fireEvent.click(screen.getByRole("button", { name: "Reset password" }));
    expect(await screen.findByText("Password reset.")).toBeVisible();
    expect(screen.queryByText("No users found.")).not.toBeInTheDocument();
    expect(await screen.findByText(/Directory unavailable/)).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Retry users" }));
    expect(await screen.findByText("new member")).toBeVisible();
    expect(screen.queryByText(/Directory unavailable/)).not.toBeInTheDocument();
    expect(saved).toEqual(["first-password"]);
  });
});
