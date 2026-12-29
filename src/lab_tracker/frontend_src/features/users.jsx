import * as React from "react";

import { auth as authGateway } from "../shared/gateways/index.js";

function UsersPage({ canManageUsers, ...props }) {
  if (!canManageUsers) {
    return (
      <article className="card span-8">
        <h2>Users</h2>
        <p className="warn">Admin privileges are required.</p>
      </article>
    );
  }
  // The app already keys the workspace by account. Renewing an admin's
  // token should leave their unsent drafts in place.
  return <UserAdministration {...props} />;
}

// A directory read can finish after a save and its follow-up read. Only the
// latest list belongs on screen. A failed read can be retried without saving.
function useDirectory(load, token, label, onLoaded) {
  const [rows, setRows] = React.useState(null);
  const [error, setError] = React.useState("");
  const latest = React.useRef(null);

  const refresh = React.useCallback(async () => {
    if (!latest.current) return;
    const request = { token: latest.current.token };
    latest.current = request;
    setError("");
    try {
      const { data } = await load(request);
      if (request !== latest.current) return;
      setRows(data);
      onLoaded?.(data);
      return data;
    } catch (err) {
      if (request !== latest.current) return;
      setRows(null);
      setError(err.message || "Please try again.");
    }
  }, [load, onLoaded]);

  React.useEffect(() => {
    latest.current = { token };
    refresh();
    return () => { latest.current = null; };
  }, [refresh, token]);

  const notice = error ? (
    <p className="warn" role="alert">
      Could not load {label}. {error}{" "}
      <button type="button" className="btn-secondary" onClick={refresh}>Retry {label}</button>
    </p>
  ) : null;
  return { rows, refresh, notice };
}

function listedInvite(rows, id) {
  return rows?.find(row => row.invitation_id === id);
}

function invitationStatus(invitation, now) {
  if (invitation?.status === "pending" && Date.parse(invitation.expires_at) <= now) {
    return "expired";
  }
  return invitation?.status;
}

// An open Users tab may outlive several invitations. Wake once at the next
// deadline, including a newly issued link whose directory reload failed.
function useInvitationClock(rows, latest) {
  const [now, setNow] = React.useState(Date.now);
  React.useEffect(() => {
    let next = Infinity;
    for (const invite of [...(rows || []), latest]) {
      if (invite?.status !== "pending") continue;
      const deadline = Date.parse(invite.expires_at);
      if (deadline > now && deadline < next) next = deadline;
    }
    if (!Number.isFinite(next)) return;
    const wait = Math.min(next - Date.now(), 2_147_483_647);
    const timer = window.setTimeout(() => setNow(Date.now()), Math.max(0, wait));
    return () => window.clearTimeout(timer);
  }, [rows, latest, now]);
  return now;
}

function matchesInviteLink(invitation) {
  try {
    const url = new URL(invitation.invite_url);
    const fragment = new URLSearchParams(url.hash.slice(1));
    const params = fragment.get("invite") ? fragment : url.searchParams;
    const email = params.get("email") || url.searchParams.get("email");
    return ["http:", "https:"].includes(url.protocol) && Boolean(params.get("invite")?.trim()) &&
      (!email || email.toLowerCase() === invitation.email.toLowerCase());
  } catch {
    return false;
  }
}

function matchesInviteMessage(invitation) {
  try {
    const message = new URL(invitation.mailto_url);
    // Only the subject and message belong in an invitation. Extra fields
    // can add another recipient even when the primary address is correct.
    const fields = [...message.searchParams.keys()];
    const bodies = message.searchParams.getAll("body");
    return message.protocol === "mailto:" &&
      decodeURIComponent(message.pathname).toLowerCase() === invitation.email.toLowerCase() &&
      fields.every(name => name === "subject" || name === "body") &&
      bodies.length === 1 && bodies[0].split(/\r?\n/).includes(invitation.invite_url);
  } catch {
    return false;
  }
}

function matchesPendingInvite(invitation, email, role) {
  return invitationStatus(invitation, Date.now()) === "pending" &&
    invitation.role === role &&
    invitation.email.toLowerCase() === email.trim().toLowerCase();
}

function UserAdministration({ token, setBusy, setFlash }) {
  const [inviteEmail, setInviteEmail] = React.useState("");
  const [inviteRole, setInviteRole] = React.useState("editor");
  const [latestInvitation, setLatestInvitation] = React.useState(null);
  const [passwordsByUser, setPasswordsByUser] = React.useState({});
  const [saving, setSaving] = React.useState(false);
  const users = useDirectory(authGateway.listUsers, token, "users");
  // A recipient or a second admin may already have used or revoked the link.
  const reconcileLink = React.useCallback(rows => {
    setLatestInvitation(current => {
      if (!current) return null;
      const saved = listedInvite(rows, current.invitation_id);
      return matchesPendingInvite(saved, current.email, current.role) ? current : null;
    });
  }, []);
  const invitations = useDirectory(authGateway.listInvitations, token, "invitations", reconcileLink);

  const now = useInvitationClock(invitations.rows, latestInvitation);
  const active = React.useRef(true);
  React.useEffect(() => {
    active.current = true;
    return () => { active.current = false; };
  }, []);

  async function save(action, success, failure) {
    if (saving) return;
    setSaving(true);
    setBusy(true);
    setFlash("", "");
    try {
      await action();
      if (active.current) setFlash(success);
    } catch (err) {
      if (active.current) setFlash("", err.message || failure);
    } finally {
      setSaving(false);
      setBusy(false);
    }
  }

  function updateUser(userId, body, successMessage) {
    return save(async () => {
      let updated;
      try {
        updated = await authGateway.updateUser(userId, body, { token });
      } catch (err) {
        // A dropped or unreadable reply can follow a committed change.
        // Preserve explicit rejections and never repeat the write.
        if (err.status >= 400 && err.status < 500) throw err;
      }
      if (body.password) {
        // A password cannot be verified by reloading the user directory.
        if (updated?.user_id !== userId) {
          throw new Error("Could not confirm the password reset. The new password may already be active.");
        }
        setPasswordsByUser(current => current[userId] === body.password
          ? { ...current, [userId]: "" }
          : current);
        await users.refresh();
        return;
      }

      const rows = await users.refresh();
      const confirmed = updated?.user_id === userId && updated.role === body.role;
      if (rows?.find(user => user.user_id === userId)?.role === body.role) return;
      if (!confirmed) {
        throw new Error("Could not confirm the role change. Check the user list before retrying.");
      }
      if (rows) {
        throw new Error("The current role no longer matches your selection. Check the user list.");
      }
    }, successMessage, "Failed to update user.");
  }

  function createInvitation(event) {
    event.preventDefault();
    if (!inviteEmail.trim()) {
      setFlash("", "Invite email is required.");
      return;
    }
    return save(async () => {
      let invitation;
      try {
        invitation = await authGateway.createInvitation(
          { email: inviteEmail.trim(), role: inviteRole },
          { token }
        );
      } catch (err) {
        if (err.status >= 400 && err.status < 500) throw err;
        // A lost reply can leave a valid grant without its one-time link.
        // Show the updated list so it can be revoked before another submit.
        setLatestInvitation(null);
        await invitations.refresh();
        throw new Error("Could not confirm the invite. Check the invitations before retrying.", {
          cause: err,
        });
      }
      // Never leave the previous recipient's link beside a new result.
      setLatestInvitation(null);
      const rows = await invitations.refresh();
      const saved = listedInvite(rows, invitation.invitation_id);
      if (rows && invitationStatus(saved, Date.now()) !== "pending") {
        throw new Error("This invitation is no longer pending. Check the invitations before retrying.");
      }
      // A stale receipt can name another valid, pending invitation.
      if (
        listedInvite(invitations.rows, invitation.invitation_id) ||
        !matchesPendingInvite(invitation, inviteEmail, inviteRole) ||
        (saved && !matchesPendingInvite(saved, inviteEmail, inviteRole))
      ) {
        throw new Error("Could not confirm the invite. Check the invitations before retrying.");
      }
      if (!invitation.invite_url?.trim()) {
        throw new Error("No invite link was returned. Check the invitations before retrying.");
      }
      if (!matchesInviteLink(invitation)) {
        throw new Error("Could not confirm the invite link. Check the invitations before retrying.");
      }
      setLatestInvitation(invitation);
      setInviteEmail(current => current === inviteEmail ? "" : current);
    }, "Invitation link created.", "Failed to create invitation.");
  }

  function revokeInvitation(invitationId) {
    return save(async () => {
      let receipt;
      let failure;
      try {
        receipt = await authGateway.revokeInvitation(invitationId, { token });
      } catch (err) {
        failure = err;
      }
      const revoked = receipt?.invitation_id === invitationId && receipt.status === "revoked";
      if (revoked) {
        setLatestInvitation(current =>
          current?.invitation_id === invitationId ? null : current
        );
      }
      const rows = await invitations.refresh();
      const confirmed = rows ? listedInvite(rows, invitationId)?.status === "revoked" : revoked;
      if (!confirmed) {
        throw failure || new Error("Could not confirm the revocation. Check the invitations before retrying.");
      }
    }, "Invitation revoked.", "Failed to revoke invitation.");
  }

  function updatePasswordDraft(userId, value) {
    setPasswordsByUser((current) => ({ ...current, [userId]: value }));
  }

  function resetPassword(event, userId) {
    event.preventDefault();
    const password = String(passwordsByUser[userId] || "");
    if (!password) {
      setFlash("", "Password is required.");
      return;
    }
    return updateUser(userId, { password }, "Password reset.");
  }

  return (
    <article className="card span-8">
      <h2>Users</h2>
      <section className="form invite-panel">
        <h3>Invite by Email</h3>
        <form className="inline" aria-label="Invite by Email" onSubmit={createInvitation}>
          <label>
            Email
            <input
              type="email"
              value={inviteEmail}
              onChange={(event) => setInviteEmail(event.target.value)}
              autoComplete="email"
            />
          </label>
          <label>
            Global role
            <select value={inviteRole} onChange={(event) => setInviteRole(event.target.value)}>
              <option value="editor">editor</option>
              <option value="viewer">viewer</option>
              <option value="admin">admin</option>
            </select>
          </label>
          <button className="btn-primary" disabled={saving}>Create invite</button>
        </form>
        {invitationStatus(latestInvitation, now) === "pending" ? (
          <div className="invite-result">
            <div>
              <strong>{latestInvitation.email}</strong>
              <p className="subtle">Role: {latestInvitation.role}</p>
            </div>
            {latestInvitation.warning ? (
              <p className="warn">{latestInvitation.warning}</p>
            ) : null}
            <label>
              Invite link
              <input value={latestInvitation.invite_url} readOnly />
            </label>
            {matchesInviteMessage(latestInvitation) ? (
              <a className="btn-secondary" href={latestInvitation.mailto_url}>
                Email invite
              </a>
            ) : (
              <p className="warn">Email unavailable. Copy the invite link to send it directly.</p>
            )}
          </div>
        ) : null}
        {invitations.notice}
        {invitations.rows?.length ? (
          <div className="stack">
            {invitations.rows.map((invitation) => {
              const status = invitationStatus(invitation, now);
              return (
                <article className="item" key={invitation.invitation_id}>
                  <div className="item-head">
                    <div>
                      <strong>{invitation.email}</strong>
                      <p className="subtle">
                        {invitation.role} · expires {new Date(invitation.expires_at).toLocaleString()}
                      </p>
                    </div>
                    <span className={`pill status-${status}`}>
                      {status}
                    </span>
                  </div>
                  {status === "pending" ? (
                    <button
                      className="btn-secondary"
                      type="button"
                      disabled={saving}
                      onClick={() => revokeInvitation(invitation.invitation_id)}
                    >
                      Revoke invite
                    </button>
                  ) : null}
                </article>
              );
            })}
          </div>
        ) : null}
      </section>
      <div className="stack">
        {users.notice}
        {users.rows?.map((user) => (
          <article className="item" key={user.user_id} aria-label={user.username}>
            <div className="item-head">
              <div>
                <strong>{user.username}</strong>
                <p className="subtle">{user.user_id}</p>
              </div>
              <span className={`pill role-${user.role}`}>{user.role}</span>
            </div>
            <div className="user-admin-row">
              <label>
                Global role
                <select
                  disabled={saving}
                  value={user.role}
                  onChange={(event) =>
                    updateUser(user.user_id, { role: event.target.value }, "User role updated.")
                  }
                >
                  <option value="viewer">viewer</option>
                  <option value="editor">editor</option>
                  <option value="admin">admin</option>
                </select>
              </label>
              <form className="inline" onSubmit={(event) => resetPassword(event, user.user_id)}>
                <label>
                  New password
                  <input
                    type="password"
                    value={passwordsByUser[user.user_id] || ""}
                    onChange={(event) => updatePasswordDraft(user.user_id, event.target.value)}
                    autoComplete="new-password"
                  />
                </label>
                <button className="btn-secondary" disabled={saving}>Reset password</button>
              </form>
            </div>
          </article>
        ))}
        {users.rows?.length === 0 ? <p className="subtle">No users found.</p> : null}
      </div>
    </article>
  );
}

export { UsersPage };
