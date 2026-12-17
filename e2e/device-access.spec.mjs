import { expect, test } from "@playwright/test";

import { authEnabledBaseURL } from "../playwright.config.mjs";
import { OWNER, ownerApi, responseData, signIn, waitForPost } from "./auth.mjs";

test("a paired browser can save a capture after reload", async ({ page, request }, testInfo) => {
  const api = await ownerApi(request);
  const { project_id } = await api.create("/projects", {
    name: `Phone notes ${testInfo.repeatEachIndex}-${testInfo.retry}`,
  });
  const { enrollment_url } = await api.create("/auth/devices/enrollment", {});
  expect(new URL(enrollment_url).origin).toBe(authEnabledBaseURL);
  await page.goto(enrollment_url);
  const capture = page.getByRole("heading", { name: "Capture", exact: true });
  await expect(capture).toBeVisible();
  await page.reload();
  await expect(capture).toBeVisible();

  const details = page.getByRole("region", { name: "Upload details" });
  await details.getByRole("combobox", { name: "Project", exact: true }).selectOption(project_id);
  const message = "The second trial finished at noon.";
  await page.getByLabel("Message or hint").fill(message);
  const saved = waitForPost(page, "/notes");
  await page.getByRole("button", { name: "Save capture" }).click();
  const { note_id } = await responseData(await saved);
  await expect(page.getByText("Capture saved for review.", { exact: true })).toBeVisible();
  expect(await api.get(`/notes/${note_id}`)).toMatchObject({ project_id, raw_content: message });
});

test("revocation stops only the selected device from accessing the account", async ({
  page, request,
}, testInfo) => {
  const api = await ownerApi(request);
  const suffix = `${testInfo.repeatEachIndex}-${testInfo.retry}`;
  async function pair(label) {
    const { offer_token } = await api.create("/auth/devices/enrollment", {});
    const { secret } = await api.create("/auth/devices/consume", { offer_token, label });
    return () => request.get(authEnabledBaseURL + "/auth/me", {
      headers: { Authorization: `Bearer ${secret}` },
    });
  }
  const label = `Old tablet ${suffix}`;
  const tablet = await pair(label);
  const phone = await pair(`New phone ${suffix}`);
  await expect(await tablet()).toBeOK();
  await expect(await phone()).toBeOK();

  await page.goto(authEnabledBaseURL + "/app/devices");
  await signIn(page, OWNER);
  const device = page.getByRole("listitem").filter({ has: page.getByText(label, { exact: true }) });
  await device.getByRole("button", { name: "Revoke" }).click();
  await expect(page.getByText("Device revoked.", { exact: true })).toBeVisible();
  expect((await tablet()).status()).toBe(401);
  await expect(await phone()).toBeOK();
});
