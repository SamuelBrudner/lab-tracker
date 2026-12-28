import { expect, test } from "@playwright/test";

import { authEnabledBaseURL } from "../playwright.config.mjs";
import { OWNER, ownerSession, registerOrLogin, responseData, waitForPost } from "./auth.mjs";

test("an invitation accepts one account without exposing its token in requests", async ({
  page,
  request: apiRequest,
}, testInfo) => {
  const owner = await registerOrLogin(apiRequest, OWNER);
  const invitedEmail = `e2e-invite-${testInfo.repeatEachIndex}-${testInfo.retry}@example.org`;
  const invitationResponse = await apiRequest.post(
    `${authEnabledBaseURL}/auth/invitations`,
    {
      data: { email: invitedEmail, role: "admin" },
      headers: { Authorization: `Bearer ${owner.access_token}` },
    }
  );
  expect(invitationResponse.status()).toBe(201);
  const invitation = await responseData(invitationResponse);
  const inviteUrl = new URL(invitation.invite_url);
  const inviteToken = new URLSearchParams(inviteUrl.hash.slice(1)).get("invite");
  expect(inviteToken).toMatch(/^linv_/);
  expect(inviteUrl.search).toBe("");

  const requestUrls = [];
  page.on("request", (request) => requestUrls.push(request.url()));
  await page.goto(invitation.invite_url);

  await expect(page.getByRole("heading", { name: "Accept Invitation" })).toBeVisible();
  await expect(page.getByLabel("Username")).toHaveValue(invitedEmail);
  await expect.poll(() => page.url()).not.toContain("#");
  expect(page.url()).not.toContain(inviteToken);
  expect(requestUrls.every((url) => !url.includes(inviteToken))).toBe(true);

  const invitedPassword = "E2e-invited-admin-password-2026!";
  await page.getByLabel("Password", { exact: true }).fill(invitedPassword);
  await page.getByLabel("Confirm password").fill(invitedPassword);
  const registerResponsePromise = waitForPost(page, "/auth/register");
  await page.getByRole("button", { name: "Create account" }).click();
  const registerResponse = await registerResponsePromise;
  expect(registerResponse.status()).toBe(201);
  const invited = await responseData(registerResponse);
  expect(invited.user.role).toBe("admin");
  await expect(page.getByText(invitedEmail, { exact: true })).toBeVisible();
  await expect(
    page.getByRole("heading", { name: "Set up your Lab Tracker" })
  ).toBeVisible();
});

function invitationRow(page, email) {
  return page.getByRole("article").filter({
    has: page.getByText(email, { exact: true }),
    hasNot: page.getByRole("heading", { name: "Users" }),
  });
}

test("a slow invite leaves the next address and role ready to send", async ({
  page, request,
}, info) => {
  await ownerSession(page, request, "/app/users");
  const suffix = `${info.repeatEachIndex}-${info.retry}`;
  const first = `first-${suffix}@example.org`;
  const second = `next-${suffix}@example.org`;
  const address = page.getByLabel("Email", { exact: true });
  const role = page.getByRole("form", { name: "Invite by Email" }).getByLabel("Global role");
  const submit = page.getByRole("button", { name: "Create invite" });
  const link = page.getByLabel("Invite link");
  const saved = Promise.withResolvers();
  const release = Promise.withResolvers();
  let holdFirstPost = true;
  await page.route(url => url.pathname === "/auth/invitations", async route => {
    if (!holdFirstPost || route.request().method() !== "POST") return route.continue();
    holdFirstPost = false;
    const response = await route.fetch();
    saved.resolve(response);
    await release.promise;
    await route.fulfill({ response });
  });

  await address.fill(first);
  await submit.click();
  try {
    await expect(await saved.promise).toBeOK();
    await address.fill(second);
    await role.selectOption("viewer");
  } finally {
    release.resolve();
  }
  await expect(link).toHaveValue(/#invite=linv_/);
  const firstLink = await link.inputValue();
  const compose = page.getByRole("link", { name: "Email invite" });
  const firstMessage = new URL(await compose.getAttribute("href"));
  expect(decodeURIComponent(firstMessage.pathname)).toBe(first);
  expect(firstMessage.searchParams.get("body")).toContain(firstLink);
  await expect(address).toHaveValue(second);
  await expect(role).toHaveValue("viewer");
  await submit.click();
  await expect(link).not.toHaveValue(firstLink);
  await expect(link).toHaveValue(/#invite=linv_/);
  const secondMessage = new URL(await compose.getAttribute("href"));
  expect(decodeURIComponent(secondMessage.pathname)).toBe(second);
  expect(secondMessage.searchParams.get("body")).toContain(await link.inputValue());
  expect(secondMessage.searchParams.get("body")).not.toContain(firstLink);
  await page.reload();
  for (const [email, expected] of [[first, "editor"], [second, "viewer"]]) {
    const row = invitationRow(page, email);
    await expect(row.getByText("pending")).toBeVisible();
    await expect(row.getByText(new RegExp(`^${expected} · expires`))).toBeVisible();
  }
});

test("an open directory retires an expired link and keeps the next draft", async ({
  page, request,
}, info) => {
  await page.clock.install();
  await ownerSession(page, request, "/app/users");
  const email = `open-${info.repeatEachIndex}-${info.retry}@example.org`;
  const address = page.getByLabel("Email", { exact: true });
  const row = invitationRow(page, email);
  const posted = waitForPost(page, "/auth/invitations");
  await address.fill(email);
  await page.getByRole("button", { name: "Create invite" }).click();
  const invitation = await responseData(await posted);
  await expect(page.getByLabel("Invite link")).toBeVisible();
  await expect(row.getByText("pending")).toBeVisible();
  await address.fill("next-member@example.org");

  const lifetime = Date.parse(invitation.expires_at) - Date.parse(invitation.created_at);
  await page.clock.fastForward(lifetime + 1000);
  await expect(row.getByText("expired")).toBeVisible();
  await expect(row.getByRole("button", { name: "Revoke invite" })).toHaveCount(0);
  await expect(page.getByLabel("Invite link")).toHaveCount(0);
  await expect(page.getByRole("link", { name: "Email invite" })).toHaveCount(0);
  await expect(address).toHaveValue("next-member@example.org");
});

test("an admin can revoke a saved invitation when its reply was lost", async ({
  page, request,
}, info) => {
  const initialList = page.waitForResponse(response =>
    new URL(response.url()).pathname === "/auth/invitations" && response.request().method() === "GET"
  );
  await ownerSession(page, request, "/app/users");
  expect((await initialList).status()).toBe(200);
  const email = `lost-${info.repeatEachIndex}-${info.retry}@example.org`;
  const address = page.getByLabel("Email", { exact: true });
  const row = invitationRow(page, email);
  await page.route(url => url.pathname === "/auth/invitations", async route => {
    if (route.request().method() !== "POST") return route.continue();
    const response = await route.fetch();
    await expect(response).toBeOK();
    await route.abort("connectionreset");
  });

  await address.fill(email);
  await page.getByRole("button", { name: "Create invite" }).click();
  await expect(row.getByText("pending")).toBeVisible();
  await expect(page.getByText(/check the invitations before retrying/i)).toBeVisible();
  await expect(address).toHaveValue(email);
  await expect(page.getByLabel("Invite link")).toHaveCount(0);
  await row.getByRole("button", { name: "Revoke invite" }).click();
  await expect(row.getByText("revoked")).toBeVisible();
  await page.reload();
  await expect(row.getByText("revoked")).toBeVisible();
  await expect(row).toHaveCount(1);
});

test("a stale invite receipt cannot resend the previous member's link", async ({
  page, request,
}, info) => {
  await ownerSession(page, request, "/app/users");
  const suffix = `${info.repeatEachIndex}-${info.retry}@example.org`;
  const email = `later-${suffix}`;
  const address = page.getByLabel("Email", { exact: true });
  const submit = page.getByRole("button", { name: "Create invite" });
  const row = invitationRow(page, email);
  const first = waitForPost(page, "/auth/invitations");
  await address.fill(`earlier-${suffix}`);
  await submit.click();
  const previous = await responseData(await first);
  await expect(page.getByLabel("Invite link")).toBeVisible();

  await page.route(url => url.pathname === "/auth/invitations", async route => {
    if (route.request().method() !== "POST") return route.continue();
    const response = await route.fetch();
    await expect(response).toBeOK();
    await route.fulfill({ status: 201, json: { data: previous } });
  });
  await address.fill(email);
  await submit.click();
  await expect(row.getByText("pending")).toBeVisible();
  await expect(address).toHaveValue(email);
  await expect(page.getByLabel("Invite link")).toHaveCount(0);
  await expect(page.getByRole("link", { name: "Email invite" })).toHaveCount(0);
  await expect(page.getByText(/check the invitations before retrying/i)).toBeVisible();

  await row.getByRole("button", { name: "Revoke invite" }).click();
  await expect(row.getByText("revoked")).toBeVisible();
  await page.reload();
  await expect(row.getByText("revoked")).toBeVisible();
  await expect(invitationRow(page, previous.email).getByText("pending")).toBeVisible();
});
