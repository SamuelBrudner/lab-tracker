import { expect, test } from "@playwright/test";

import { authEnabledBaseURL } from "../playwright.config.mjs";
import { ownerApi, ownerSession, OWNER, signIn } from "./auth.mjs";

test("revoking the second personal token leaves the first one usable", async ({
  page, request,
}, testInfo) => {
  const api = await ownerApi(request);
  const suffix = `${testInfo.repeatEachIndex}-${testInfo.retry}`;
  const tokens = new Map();
  for (const label of [`Lab laptop ${suffix}`, `Lab workstation ${suffix}`]) {
    const { secret } = await api.create("/auth/tokens", {
      label, expires_at: new Date(Date.now() + 86_400_000).toISOString(),
    });
    tokens.set(label, secret);
  }
  await page.goto(authEnabledBaseURL + "/app/agents");
  await signIn(page, OWNER);
  const rows = page.getByRole("listitem").filter({
    has: page.getByText(new RegExp(`^Lab (laptop|workstation) ${suffix}$`)),
  });
  await expect(rows).toHaveCount(2);
  const [first, second] = await rows.getByText(/^Lab /).allTextContents();
  const access = async label => {
    const response = await request.get(authEnabledBaseURL + "/projects", {
      headers: { Authorization: `Bearer ${tokens.get(label)}` },
    });
    return response.status();
  };
  expect(await access(first)).toBe(200);
  expect(await access(second)).toBe(200);
  await rows.nth(1).getByRole("button", { name: "Revoke", exact: true }).click();
  await expect(page.getByText("Token revoked.", { exact: true })).toBeVisible();
  expect(await access(second)).toBe(401);
  expect(await access(first)).toBe(200);
});

function userRow(page, name) {
  return page.getByRole("article").filter({
    has: page.getByText(name, { exact: true }),
    hasNot: page.getByRole("heading", { name: "Users" }),
  });
}

test("an admin resets a member's password and confirms a role change after a lost reply", async ({
  browser, page, request,
}, testInfo) => {
  const api = await ownerSession(page, request, "/app/users");
  const suffix = `${testInfo.repeatEachIndex}-${testInfo.retry}`;
  const untouched = { username: `untouched-${suffix}`, password: "Other-account-2026!" };
  const member = { username: `member-reset-${suffix}`, password: "Initial-password-2026!" };
  await api.create("/auth/register", untouched);
  const { user } = await api.create("/auth/register", { ...member, role: "editor" });
  await page.reload();

  const row = userRow(page, member.username);
  const session = await test.step("only the selected member needs the replacement password", async () => {
    const password = "Replacement-password-2026!";
    await row.getByLabel("New password").fill(password);
    await row.getByRole("button", { name: "Reset password" }).click();
    await expect(page.getByText("Password reset.", { exact: true })).toBeVisible();

    const login = data => request.post(authEnabledBaseURL + "/auth/login", { data });
    expect((await login(member)).status()).toBe(401);
    await expect(await login(untouched)).toBeOK();
    const fresh = await browser.newPage();
    try {
      await fresh.goto(authEnabledBaseURL + "/app/");
      return await signIn(fresh, { ...member, password });
    } finally {
      await fresh.close();
    }
  });

  await test.step("the saved role is visible and ends the member's session", async () => {
    const role = row.getByLabel("Global role");
    await expect(role).toHaveValue("editor");
    await page.route(`**/auth/users/${user.user_id}`, async route => {
      if (route.request().method() !== "PATCH") return route.continue();
      const response = await route.fetch();
      await expect(response).toBeOK();
      await route.abort("connectionreset");
    });

    await role.selectOption("viewer");
    await expect(page.getByText("User role updated.", { exact: true })).toBeVisible();
    await expect(role).toHaveValue("viewer");
    const oldSession = await request.get(authEnabledBaseURL + "/auth/me", {
      headers: { Authorization: `Bearer ${session.access_token}` },
    });
    expect(oldSession.status()).toBe(401);
    await page.reload();
    await expect(role).toHaveValue("viewer");
  });
});

test("a revoked invitation stops working while a second link still opens an account", async ({
  page, request,
}, testInfo) => {
  await ownerSession(page, request, "/app/users");
  const suffix = `${testInfo.repeatEachIndex}-${testInfo.retry}`;
  async function invite(email) {
    await page.getByLabel("Email", { exact: true }).fill(email);
    await page.getByRole("button", { name: "Create invite" }).click();
    await expect(userRow(page, email).getByText("pending")).toBeVisible();
    const link = new URL(await page.getByLabel("Invite link").inputValue());
    return { email, token: new URLSearchParams(link.hash.slice(1)).get("invite") };
  }
  const first = await invite(`revoke-${suffix}@example.org`);
  const second = await invite(`keep-${suffix}@example.org`);
  await userRow(page, first.email).getByRole("button", { name: "Revoke invite" }).click();
  await expect(userRow(page, first.email).getByText("revoked")).toBeVisible();
  await page.reload();
  await expect(userRow(page, first.email).getByText("revoked")).toBeVisible();
  await expect(userRow(page, second.email).getByText("pending")).toBeVisible();

  async function register({ email, token }) {
    const password = "Invitation-recipient-2026!";
    return request.post(authEnabledBaseURL + "/auth/register", {
      data: { username: email, password, password_confirmation: password, invite_token: token },
    });
  }
  const refused = await register(first);
  expect(refused.status()).toBe(401);
  expect((await refused.json()).error.message).toMatch(/revoked/i);
  const accepted = await register(second);
  expect(accepted.status()).toBe(201);
  expect((await accepted.json()).data.user.username).toBe(second.email);
});
