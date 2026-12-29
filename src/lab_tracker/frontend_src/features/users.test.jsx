import * as React from "react";

import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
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
  const issuedLink = "https://lab.example.org/app/#invite=signed-token";
  function emailAction(recipient, link) {
    return `mailto:${encodeURIComponent(recipient)}?subject=Lab%20Tracker%20invitation&body=${encodeURIComponent(link)}`;
  }

  function renderInvites({
    link = issuedLink,
    mailto,
    delay,
    revokeFailure,
    afterIssue = {},
    receipt = {},
  } = {}) {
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
            created_at: new Date().toISOString(),
            expires_at: new Date(Date.now() + 60_000).toISOString(),
            invitation_id: invitationId,
            status: "pending",
          };
          issued.push(invitation.email);
          const result = apiResponse({
            ...invitation,
            ...receipt,
            invite_url: link,
            mailto_url: mailto === undefined ? emailAction(invitation.email, link) : mailto,
          }, 201);
          invitation = { ...invitation, ...afterIssue };
          return result;
        },
      },
      {
        match: `/auth/invitations/${invitationId}`,
        method: "DELETE",
        response: () => {
          if (invitation.status === "consumed") {
            return errorResponse("Consumed invitations cannot be revoked.", 422);
          }
          if (revokeFailure === "stale") {
            revokeFailure = undefined;
            return apiResponse({ ...invitation, invitation_id: "older", status: "revoked" });
          }
          if (revokeFailure === "request") throw new TypeError("Network unavailable");
          invitation = { ...invitation, status: "revoked", revoked_at: new Date().toISOString() };
          if (revokeFailure === "reply") throw new TypeError("Network unavailable");
          return apiResponse(invitation);
        },
      },
    ]);

    const page = render(<Admin />);
    return {
      issued,
      rerender: page.rerender,
      changeStatus(status) {
        invitation = { ...invitation, status };
      },
    };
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
    const message = new URL(screen.getByRole("link", { name: "Email invite" }).href);
    expect(message.protocol).toBe("mailto:");
    expect(decodeURIComponent(message.pathname)).toBe("member@example.org");
    expect(message.searchParams.get("subject")).toBe("Lab Tracker invitation");
    expect(message.searchParams.get("body")).toContain(screen.getByLabelText("Invite link").value);

    fireEvent.click(screen.getByRole("button", { name: "Revoke invite" }));
    expect(await screen.findByText("revoked")).toBeVisible();
    expect(screen.getByText("member@example.org")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Revoke invite" })).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Invite link")).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Email invite" })).not.toBeInTheDocument();
  });

  it("issues only one link when the admin clicks twice before the reply", async () => {
    const reply = Promise.withResolvers();
    const { issued } = renderInvites({ delay: reply.promise });
    const button = screen.getByRole("button", { name: "Create invite" });
    fireEvent.change(screen.getByLabelText("Email"), { target: { value: "new@example.org" } });
    fireEvent.click(button);
    fireEvent.click(button);
    reply.resolve();
    expect(await screen.findByLabelText("Invite link")).toBeVisible();
    expect(issued).toEqual(["new@example.org"]);
  });

  async function issueInvite(options) {
    const directory = renderInvites(options);
    fireEvent.change(screen.getByLabelText("Email"), { target: { value: "member@example.org" } });
    fireEvent.click(screen.getByRole("button", { name: "Create invite" }));
    expect(await screen.findByText("Invitation link created.")).toBeVisible();
    expect(screen.getByLabelText("Invite link")).toBeVisible();
    return directory;
  }

  it("keeps the address when a second admin revokes the invitation before the reply", async () => {
    renderInvites({ afterIssue: { status: "revoked" } });
    const email = screen.getByLabelText("Email");
    fireEvent.change(email, { target: { value: "member@example.org" } });
    fireEvent.click(screen.getByRole("button", { name: "Create invite" }));

    expect(await screen.findByText("revoked")).toBeVisible();
    expect(screen.getByRole("status")).toHaveTextContent(/no longer pending/i);
    expect(screen.queryByLabelText("Invite link")).not.toBeInTheDocument();
    expect(email).toHaveValue("member@example.org");
  });

  it.each([
    ["another recipient", { receipt: { email: "other@example.org" } }],
    ["another role", { receipt: { role: "admin" } }],
    ["a consumed receipt", { receipt: { status: "consumed" } }],
    ["a different saved role", { afterIssue: { role: "admin" } }],
    ["the previous recipient's link", { link: "https://lab.test/app#invite=old&email=other%40example.org" }],
    ["a missing invitation code", { link: "https://lab.test/app#email=member%40example.org" }],
  ])("keeps the draft and withholds the link for %s", async (_, options) => {
    renderInvites(options);
    const email = screen.getByLabelText("Email");
    fireEvent.change(email, { target: { value: "member@example.org" } });
    fireEvent.click(screen.getByRole("button", { name: "Create invite" }));

    expect(await screen.findByText("pending")).toBeVisible();
    expect(screen.getByRole("status")).toHaveTextContent(/check the invitations before retrying/i);
    expect(screen.queryByLabelText("Invite link")).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Email invite" })).not.toBeInTheDocument();
    expect(email).toHaveValue("member@example.org");
    expect(screen.getByRole("button", { name: "Revoke invite" })).toBeEnabled();
  });

  it.each([
    ["a stale recipient", emailAction("other@example.org", issuedLink)],
    ["a second recipient", `${emailAction("member@example.org", issuedLink)}&cc=other%40example.org`],
    ["an older link", emailAction("member@example.org", "https://lab.example.org/app/#invite=expired")],
    ["no message", null],
  ])("keeps the confirmed link available for copying when the email contains %s", async (_, mailto) => {
    await issueInvite({ mailto });
    expect(screen.queryByRole("link", { name: "Email invite" })).not.toBeInTheDocument();
    expect(screen.getByText(/copy the invite link/i)).toBeVisible();
  });

  it("keeps the address when the invitation expires before confirmation", async () => {
    renderInvites({ afterIssue: { expires_at: "2000-01-01T00:00:00Z" } });
    const email = screen.getByLabelText("Email");
    fireEvent.change(email, { target: { value: "member@example.org" } });
    fireEvent.click(screen.getByRole("button", { name: "Create invite" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Create invite" })).toBeEnabled());
    expect(screen.getByText("expired")).toBeVisible();
    expect(email).toHaveValue("member@example.org");
    expect(screen.queryByLabelText("Invite link")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Revoke invite" })).not.toBeInTheDocument();
  });

  it("will not offer the previous link again when reissuing to the same address", async () => {
    // The second POST replays the first receipt, including its ID.
    await issueInvite();
    const email = screen.getByLabelText("Email");
    fireEvent.change(email, { target: { value: "member@example.org" } });
    const submit = screen.getByRole("button", { name: "Create invite" });
    fireEvent.click(submit);

    await waitFor(() => expect(submit).toBeEnabled());
    expect(screen.getByRole("status")).toHaveTextContent(/could not confirm/i);
    expect(screen.queryByLabelText("Invite link")).not.toBeInTheDocument();
    expect(email).toHaveValue("member@example.org");
    expect(screen.getByRole("button", { name: "Revoke invite" })).toBeEnabled();
  });

  it("withdraws the link after a refresh shows another admin revoked the invite", async () => {
    const directory = await issueInvite();
    directory.changeStatus("revoked");
    directory.rerender(<Admin token="renewed-admin-token" />);

    expect(await screen.findByText("revoked")).toBeVisible();
    expect(screen.queryByLabelText("Invite link")).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Email invite" })).not.toBeInTheDocument();
  });

  it("shows the invite was used when acceptance wins a race with revocation", async () => {
    const directory = await issueInvite();
    directory.changeStatus("consumed");
    fireEvent.click(screen.getByRole("button", { name: "Revoke invite" }));

    expect(await screen.findByText("Consumed invitations cannot be revoked.")).toBeVisible();
    expect(screen.getByText("consumed")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Revoke invite" })).not.toBeInTheDocument();
    expect(screen.queryByLabelText("Invite link")).not.toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Email invite" })).not.toBeInTheDocument();
  });

  it("shows the saved revocation when the reply was lost", async () => {
    await issueInvite({ revokeFailure: "reply" });
    fireEvent.click(screen.getByRole("button", { name: "Revoke invite" }));

    expect(await screen.findByText("revoked")).toBeVisible();
    expect(screen.getByRole("status")).toHaveTextContent("Invitation revoked.");
    expect(screen.queryByLabelText("Invite link")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Revoke invite" })).not.toBeInTheDocument();
  });

  it("allows a retry when a stale revocation reply leaves this invite pending", async () => {
    await issueInvite({ revokeFailure: "stale" });
    const revoke = screen.getByRole("button", { name: "Revoke invite" });
    fireEvent.click(revoke);

    await waitFor(() => expect(revoke).toBeEnabled());
    expect(screen.getByRole("status")).toHaveTextContent(/could not confirm/i);
    expect(screen.getByText("pending")).toBeVisible();
    expect(screen.getByLabelText("Invite link")).toBeVisible();
    fireEvent.click(revoke);
    expect(await screen.findByText("revoked")).toBeVisible();
    expect(screen.getByRole("status")).toHaveTextContent("Invitation revoked.");
    expect(screen.queryByLabelText("Invite link")).not.toBeInTheDocument();
  });

  it("keeps a pending invitation usable when the revoke never arrived", async () => {
    await issueInvite({ revokeFailure: "request" });
    fireEvent.click(screen.getByRole("button", { name: "Revoke invite" }));

    expect(await screen.findByText("Network unavailable")).toBeVisible();
    expect(screen.getByText("pending")).toBeVisible();
    expect(screen.getByLabelText("Invite link")).toBeVisible();
    expect(screen.getByRole("button", { name: "Revoke invite" })).toBeEnabled();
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

describe("UsersPage accounts", () => {
  const USER_ID = "22222222-2222-4222-8222-222222222222";
  const listedUser = {
    created_at: "2026-06-16T12:00:00Z",
    role: "editor",
    user_id: USER_ID,
    username: "member",
  };

  function renderUser(patchResponse, users = () => apiResponse([listedUser])) {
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

  it("shows the role saved by another admin before the directory reloads", async () => {
    renderUser(apiResponse({ ...listedUser, role: "viewer" }), [
      apiResponse([listedUser]),
      apiResponse([{ ...listedUser, role: "admin" }]),
    ]);
    const member = within(await screen.findByRole("article", { name: "member" }));
    const role = member.getByLabelText("Global role");
    fireEvent.change(role, { target: { value: "viewer" } });

    await waitFor(() => expect(role).toHaveValue("admin"));
    expect(screen.getByRole("status")).toHaveTextContent(/no longer matches/i);
    expect(role).toBeEnabled();
  });

  it("lets an admin retry an unsaved role change after a lost connection", async () => {
    let saved = listedUser;
    let offline = true;
    renderUser(({ init }) => {
      if (offline) throw new TypeError("Network unavailable");
      saved = { ...saved, ...JSON.parse(init.body) };
      return apiResponse(saved);
    }, () => apiResponse([saved]));
    const member = within(await screen.findByRole("article", { name: "member" }));
    const role = member.getByLabelText("Global role");
    fireEvent.change(role, { target: { value: "viewer" } });
    expect(await screen.findByText(/could not confirm the role change/i)).toBeVisible();
    expect(role).toHaveValue("editor");

    offline = false;
    fireEvent.change(role, { target: { value: "viewer" } });
    expect(await screen.findByText("User role updated.")).toBeVisible();
    expect(role).toHaveValue("viewer");
  });

  it("does not claim a reset failed when the new password might already work", async () => {
    const saved = [];
    renderUser(({ init }) => {
      saved.push(JSON.parse(init.body).password);
      throw new TypeError("Network unavailable");
    });
    const input = await screen.findByLabelText("New password");
    fireEvent.change(input, { target: { value: "replacement-password" } });
    fireEvent.click(screen.getByRole("button", { name: "Reset password" }));
    expect(await screen.findByText(/new password may already be active/i)).toBeVisible();
    expect(input).toHaveValue("replacement-password");
    expect(saved).toEqual(["replacement-password"]);
  });

  it("keeps the draft if a reset confirmation names a different user", async () => {
    renderUser(apiResponse({ ...listedUser, user_id: "different", username: "other" }));
    const input = await screen.findByLabelText("New password");
    fireEvent.change(input, { target: { value: "replacement-password" } });
    fireEvent.click(screen.getByRole("button", { name: "Reset password" }));
    expect(await screen.findByText(/could not confirm the password reset/i)).toBeVisible();
    expect(input).toHaveValue("replacement-password");
    expect(screen.queryByText("Password reset.")).not.toBeInTheDocument();
  });

  it("keeps a draft through token renewal but drops it after losing access", async () => {
    const page = renderUser();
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
    const page = renderUser(() => reply.promise);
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
    renderUser(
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
    renderUser(({ init }) => {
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
    renderUser(async ({ init }) => {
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
    renderUser(({ init }) => {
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
