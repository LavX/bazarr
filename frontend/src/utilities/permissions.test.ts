import { describe, expect, it } from "vitest";
import { hasPermission } from "./permissions";

describe("hasPermission", () => {
  it("grants every permission when admin is present", () => {
    expect(hasPermission(["admin"], "library.read")).toBe(true);
    expect(hasPermission(["admin"], "discover.search")).toBe(true);
    expect(hasPermission(["admin"], "subtitles.translate")).toBe(true);
  });

  it("checks exact membership for non-admin roles", () => {
    expect(hasPermission(["discover.search"], "discover.search")).toBe(true);
    expect(hasPermission(["discover.search"], "library.read")).toBe(false);
    expect(hasPermission(["discover.search"], "admin")).toBe(false);
  });

  it("fails closed for undefined or empty permission lists", () => {
    expect(hasPermission(undefined, "discover.search")).toBe(false);
    expect(hasPermission([], "discover.search")).toBe(false);
  });
});
