import { expect, test } from "@playwright/test";

import { authEnabledBaseURL } from "../playwright.config.mjs";
import { OWNER, registerOrLogin, responseData, waitForPost } from "./auth.mjs";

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
