import { expect, test } from "@playwright/test";

import { authEnabledBaseURL } from "../playwright.config.mjs";
import { OWNER, registerOrLogin, signIn } from "./auth.mjs";

// Flow: service-worker offline shell. The SW must register, activate, precache
// the app shell, and serve it when the network is gone — the whole point of the
// PWA capture-first workflow, and something jsdom's stubbed SW cannot exercise.
test("the offline shell can sign in after the network returns", async ({ page, context, request }) => {
  await registerOrLogin(request, OWNER);
  await page.goto(`${authEnabledBaseURL}/app/`);

  // Wait for the service worker to control the page.
  await page.waitForFunction(async () => {
    if (!("serviceWorker" in navigator)) return false;
    const reg = await navigator.serviceWorker.getRegistration();
    return Boolean(reg && reg.active);
  }, null, { timeout: 15_000 });
  await page.evaluate(() => navigator.serviceWorker.ready);

  // Cut the network and reload: the shell must still come up from the SW cache.
  await context.setOffline(true);
  try {
    await page.reload({ waitUntil: "domcontentloaded" });
    await expect(page.getByLabel("Username")).toBeEditable();
    await expect(page.getByLabel("Password")).toBeEditable();
  } finally {
    await context.setOffline(false);
  }
  await signIn(page, OWNER);
  await expect(page.getByRole("button", { name: "Sign out" })).toBeVisible();
});
