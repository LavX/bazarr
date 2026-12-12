/**
 * Discover on an instance with no Sonarr, Radarr or Sportarr, which is what
 * the shared instance is. Nothing here changes it. An install that does have
 * one, such as a real one the suite is pointed at, skips these tests.
 */
import { expect, test } from "@e2e/fixtures";
import { expectAccessible } from "@e2e/lib/a11y";
import { appPath } from "@e2e/lib/base";
import { openDiscover } from "@e2e/lib/discover";

test.describe("Discover without a library", { tag: ["@discover"] }, () => {
  test.beforeEach(async ({ api }) => {
    // The app's own test for "no library": no enabled instance of any kind.
    const response = await api.get(appPath("/api/system/arr-instances"));
    expect(response.ok()).toBe(true);
    const instances = (await response.json()) as { enabled: boolean }[];
    test.skip(
      instances.some((instance) => instance.enabled),
      "Skipped: this instance has an enabled Sonarr, Radarr or Sportarr",
    );
  });

  test("the global catalog is the whole page", async ({ page }) => {
    await openDiscover(page);

    await expect(
      page.getByRole("region", { name: "Beyond your library" }),
    ).toBeVisible();
    await expect(
      page.getByRole("heading", { name: "Your library" }),
    ).toHaveCount(0);
    await expect(
      page.getByRole("heading", { name: "Still missing" }),
    ).toHaveCount(0);
    await expectAccessible(page, { label: "Discover without a library" });
  });

  test("the sidebar has no library pages", async ({ page }) => {
    await openDiscover(page);

    const sidebar = page.getByRole("navigation", { name: "Main navigation" });
    await expect(sidebar.getByRole("link", { name: "Discover" })).toBeVisible();
    for (const name of ["Series", "Movies", "Sports"]) {
      // A library page is a link, or a group button when it has children.
      await expect(sidebar.getByText(name, { exact: true })).toHaveCount(0);
    }
  });

  test("a notice offers to connect a library", async ({ page }) => {
    await openDiscover(page);

    const connect = page.getByRole("link", { name: "Connect a library" });
    await expect(connect).toBeVisible();
    // The app serves its links under the base it is served under, so the
    // suite reads the href the same way it builds every other URL.
    await expect(connect).toHaveAttribute(
      "href",
      appPath("/settings/connections"),
    );
    await expect(
      page.getByText("No Sonarr or Radarr instance is connected yet."),
    ).toBeVisible();
  });
});
