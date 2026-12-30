import { expect, test } from "@playwright/test";

const LOGIN = process.env.COLDROUTE_E2E_LOGIN || "n1";
const PASSWORD = process.env.COLDROUTE_E2E_PASSWORD || "";

test.describe("ColdRoute operator console", () => {
  test("renders login form and validates responsive layout", async ({ page }) => {
    await page.goto("/");
    await expect(page.getByRole("heading", { name: "ColdRoute" })).toBeVisible();
    await expect(page.getByLabel("Login")).toBeVisible();
    await expect(page.getByLabel("Password")).toBeVisible();
    await expect(page.getByRole("button", { name: "Sign in" })).toBeVisible();
  });

  test("signs in and views fleet board", async ({ page, browserName }, testInfo) => {
    test.skip(!PASSWORD, "Set COLDROUTE_E2E_PASSWORD to run authenticated Playwright test");
    await page.goto("/");
    await page.getByLabel("Login").fill(LOGIN);
    await page.getByLabel("Password").fill(PASSWORD);
    await page.getByRole("button", { name: "Sign in" }).click();

    await expect(page.getByRole("heading", { name: "Fleet Operations Board" })).toBeVisible();

    if (testInfo.project.name === "desktop-1280") {
      await expect(page.locator(".desktop-table")).toBeVisible();
      await expect(page.locator(".desktop-table").getByText("CR-HIST-001")).toBeVisible();
      await expect(page.locator(".trip-cards")).toBeHidden();
      await page.locator(".desktop-table").getByRole("button", { name: /details|review/i }).first().click();
      await expect(page.getByRole("heading", { name: "Temperature History" })).toBeVisible();
      await page.getByRole("button", { name: "Show table alternative" }).click();
      await expect(page.getByRole("button", { name: "Show chart" })).toBeVisible();
    } else {
      await expect(page.locator(".trip-cards")).toBeVisible();
      await expect(page.locator(".trip-cards").getByText("CR-HIST-001")).toBeVisible();
      await expect(page.locator(".desktop-table")).toBeHidden();
    }
    void browserName;
  });
});
