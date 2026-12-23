import { expect, test } from "@playwright/test";

import { authEnabledBaseURL } from "../playwright.config.mjs";
import { ownerApi, ownerSession, OWNER, registerOrLogin, signIn } from "./auth.mjs";

for (const account of [
  OWNER,
  { username: "e2e-settings-viewer", password: "Settings-viewer-2026!", role: "viewer" },
]) {
  test(`Settings opens Agent access for the ${account.role} and reserves Users for admins`, async ({
    page, request,
  }) => {
    await registerOrLogin(request, OWNER);
    if (account !== OWNER) await registerOrLogin(request, account);
    await page.goto(authEnabledBaseURL + "/app/");
    await signIn(page, account);
    const nav = page.getByRole("navigation", { name: "Primary" });
    await expect(nav.getByRole("button")).toHaveText(["Home", "Capture", "Review", "Graph"]);
    await nav.getByText("Settings", { exact: true }).click();
    await expect(nav.getByRole("button", { name: "Users" })).toHaveCount(account.role === "admin" ? 1 : 0);
    await nav.getByRole("button", { name: "Agents" }).click();
    await expect(page.getByRole("heading", { name: "Agent access" })).toBeVisible();
    await expect(nav.getByRole("button", { name: "Agents" })).toHaveAttribute("aria-current", "page");
  });
}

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

test("reset changes only the selected user's password", async ({ browser, page, request }, testInfo) => {
  const api = await ownerSession(page, request, "/app/users");
  const suffix = `${testInfo.repeatEachIndex}-${testInfo.retry}`;
  const untouched = { username: `untouched-${suffix}`, password: "Other-account-2026!" };
  const member = { username: `member-reset-${suffix}`, password: "Initial-password-2026!" };
  await api.create("/auth/register", untouched);
  await api.create("/auth/register", member);
  await page.reload();

  const row = userRow(page, member.username);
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
    await signIn(fresh, { ...member, password });
  } finally {
    await fresh.close();
  }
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

test("changing a global role updates just the selected account", async ({ page, request }, testInfo) => {
  const api = await ownerSession(page, request, "/app/users");
  const suffix = `${testInfo.repeatEachIndex}-${testInfo.retry}`;
  const names = [`role-first-${suffix}`, `role-second-${suffix}`];
  for (const username of names) {
    await api.create("/auth/register", { username, password: "Global-role-2026!", role: "viewer" });
  }
  await page.reload();
  const role = username => userRow(page, username).getByLabel("Global role");
  await role(names[1]).selectOption("editor");
  await expect(page.getByText("User role updated.", { exact: true })).toBeVisible();
  await page.reload();
  await expect(role(names[0])).toHaveValue("viewer");
  await expect(role(names[1])).toHaveValue("editor");
  const users = await api.get("/auth/users?limit=200");
  expect(names.map(name => users.find(user => user.username === name).role)).toEqual(["viewer", "editor"]);
});
