import { expect, test } from "@playwright/test";

test("the workspace keeps readable foregrounds, surfaces and actions in both themes", async ({ page }) => {
  await page.goto("/app/");
  const project = page.getByRole("article").filter({
    has: page.getByRole("button", { name: "Create project", exact: true }),
  });
  const action = project.getByRole("button", { name: "Create project", exact: true });
  await expect(project).toBeVisible();
  for (const [theme, ink, card, accent, border] of [
    ["light", "rgb(27, 29, 33)", "rgb(255, 255, 255)", "rgb(13, 139, 111)", "rgb(214, 210, 203)"],
    ["dark", "rgb(233, 231, 226)", "rgb(30, 33, 40)", "rgb(40, 184, 150)", "rgb(49, 53, 61)"],
  ]) {
    await page.evaluate(theme => { document.documentElement.dataset.theme = theme; }, theme);
    await expect(project).toHaveCSS("color", ink);
    await expect(project).toHaveCSS("background-color", card);
    await expect(project).toHaveCSS("border-top-color", border);
    await expect(action).toHaveCSS("background-color", accent);
  }
});

test("the browser resolves the work palette, sizes, elevation and motion scales", async ({ page }) => {
  await page.goto("/app/");
  const styles = await page.evaluate(() => {
    // Use the browser's cascade and unit conversion, including fallbacks and
    // nested references. A missing token must not fall back to a default value.
    const sample = document.createElement("div");
    document.body.append(sample);
    const computed = getComputedStyle(sample);
    function value(property, token) {
      if (!computed.getPropertyValue(token).trim()) throw new Error("Missing " + token);
      sample.style.setProperty(property, `var(${token})`);
      return computed.getPropertyValue(property);
    }
    const scale = (property, prefix, labels) =>
      labels.map(label => value(property, "--" + prefix + "-" + label));
    const steps = [1, 2, 3, 4, 5, 6, 7];
    const type = scale("font-size", "text", ["2xs", "xs", "sm", "md", "base", "lg", "xl"]);
    value("font-size", "--text-base");
    const result = {
      palette: ["bg", "card", "ink", "ink-soft", "line", "accent", "accent-soft", "danger", "danger-soft"]
        .map(name => value("color", "--" + name)),
      type,
      spacing: scale("padding-top", "sp", steps),
      radius: scale("border-top-left-radius", "radius", ["xs", "sm", "md", "lg", "xl", "2xl", "pill", "circle"]),
      shadows: scale("box-shadow", "shadow", [0, 1, 2, 3]),
      layers: scale("z-index", "z", ["base", "sticky", "overlay", "sheet", "toast"]),
      duration: scale("animation-duration", "duration", ["fast", "base", "slow"]),
      easing: scale("animation-timing-function", "ease", ["standard", "out", "emphasized"]),
      font: value("font-family", "--font-body"),
      leading: value("line-height", "--leading-body"),
      measure: value("max-width", "--measure"),
      padding: value("padding-top", "--pad"),
      gap: value("gap", "--gap"),
      surfaceRadius: value("border-radius", "--radius-surface"),
      surfaceShadow: value("box-shadow", "--shadow-surface"),
      shadow: value("box-shadow", "--shadow"),
    };
    sample.remove();
    return result;
  });

  expect(styles.palette).toEqual([
    "rgb(246, 245, 243)", "rgb(255, 255, 255)", "rgb(27, 29, 33)", "rgb(80, 85, 95)",
    "rgb(214, 210, 203)", "rgb(13, 139, 111)", "rgb(218, 244, 236)", "rgb(164, 32, 47)", "rgb(255, 230, 231)",
  ]);
  for (const scale of [styles.type, styles.spacing, styles.layers, styles.duration, styles.radius.slice(0, -1)]) {
    for (let i = 1; i < scale.length; i++) {
      expect(parseFloat(scale[i]), scale.join(", ")).toBeGreaterThan(parseFloat(scale[i - 1]));
    }
  }
  expect(styles.type[4]).toBe("16px");
  expect(styles.layers[1]).toBe("10");
  expect(styles.radius.slice(-2)).toEqual(["999px", "50%"]);
  expect(styles.shadows[0]).toBe("none");
  for (const shadow of styles.shadows.slice(1)) expect(shadow).toContain("rgba(21, 23, 30,");
  expect(styles.easing).toEqual(["ease", "ease-out", "cubic-bezier(0.2, 0, 0, 1)"]);
  expect(styles.font).toContain("Space Grotesk");
  expect(parseFloat(styles.leading)).toBeGreaterThan(parseFloat(styles.type[4]));
  expect(parseFloat(styles.measure)).toBeGreaterThan(0);
  expect(styles.padding).toBe("19.2px");
  expect(styles.gap).toBe("9.6px");
  expect(styles.surfaceRadius).toBe("18px");
  expect(styles.shadow).toBe("rgba(21, 23, 30, 0.08) 0px 14px 30px 0px");
  expect(styles.surfaceShadow).toBe(styles.shadow);
});
