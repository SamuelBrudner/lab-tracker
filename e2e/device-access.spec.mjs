import { expect, test } from "@playwright/test";

import { authEnabledBaseURL } from "../playwright.config.mjs";
import { OWNER, ownerApi, signIn } from "./auth.mjs";
import { submit, workspace } from "./workspace.mjs";

test("a phone paired from the workspace link can save a capture after reload", async ({
  browser, context, page, request,
}, testInfo) => {
  const { api, project_id, open } = await workspace(page, request, testInfo, "Phone notes");
  await open();
  await context.grantPermissions(["clipboard-read", "clipboard-write"], { origin: authEnabledBaseURL });
  await page.getByRole("button", { name: "Paired devices" }).click();
  await page.getByRole("button", { name: "Add a new device" }).click();
  const offer = page.getByRole("group", { name: "Pairing link" });
  await offer.getByText("Can't scan? Open this URL on the phone").click();
  await offer.getByRole("button", { name: "Copy URL", exact: true }).click();
  await expect(page.getByText(/Enrollment URL copied/)).toBeVisible();
  const url = await page.evaluate(() => navigator.clipboard.readText());
  expect(new URL(url).origin).toBe(authEnabledBaseURL);

  const phone = await browser.newPage();
  try {
    await phone.goto(url);
    const capture = phone.getByRole("heading", { name: "Capture", exact: true });
    await expect(capture).toBeVisible();
    await phone.reload();
    await expect(capture).toBeVisible();

    const details = phone.getByRole("region", { name: "Upload details" });
    await details.getByRole("combobox", { name: "Project", exact: true }).selectOption(project_id);
    const message = "The second trial finished at noon.";
    await phone.getByLabel("Message or hint").fill(message);
    const { note_id } = await submit(phone, "/notes", phone.getByRole("button", { name: "Save capture" }));
    await expect(phone.getByText("Capture saved for review.", { exact: true })).toBeVisible();
    expect(await api.get(`/notes/${note_id}`)).toMatchObject({ project_id, raw_content: message });
  } finally {
    await phone.close();
  }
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
