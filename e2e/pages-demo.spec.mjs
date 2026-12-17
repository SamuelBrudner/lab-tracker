import { expect, test } from "@playwright/test";
import { execFileSync } from "node:child_process";
import { existsSync } from "node:fs";
import { join } from "node:path";

test("a published demo opens its example project without a backend", async ({ page }, testInfo) => {
  const site = testInfo.outputPath("site");
  execFileSync(process.execPath, ["scripts/build-pages-demo.mjs", site, "--base-path=/demo/"]);
  const calls = [];
  await page.route("**/*", route => {
    const request = route.request();
    const { origin, pathname } = new URL(request.url());
    if (origin !== "https://demo.invalid") return route.abort();
    if (["xhr", "fetch"].includes(request.resourceType())) calls.push(pathname);
    if (!pathname.startsWith("/demo/")) return route.fulfill({ status: 404 });
    const path = join(site, pathname.slice("/demo/".length), pathname.endsWith("/") ? "index.html" : "");
    return existsSync(path) ? route.fulfill({ path }) : route.fulfill({ status: 404 });
  });

  await page.goto("https://demo.invalid/demo/app/");
  await expect(page.getByLabel("Active project").locator("option:checked")).toHaveText(
    "Antennal-lobe gain control",
  );
  await expect(page.getByRole("button", { name: "Sign out" })).toBeVisible();
  expect(calls).toEqual([]);
});
