import { describe, expect, it } from "vitest";
import { hasPermission } from "@/utilities/permissions";
import { landingPath, pruneRoutes, routePermission } from "./permissions";
import type { CustomRouteObject } from "./type";

const sampleRoutes: CustomRouteObject[] = [
  {
    path: "/",
    children: [
      { index: true },
      {
        path: "discover",
        name: "Discover",
        permission: "discover.search",
        element: "discover",
      },
      {
        path: "series",
        name: "My series",
        permission: "library.read",
        children: [{ index: true, element: "series" }, { path: ":id" }],
      },
      {
        path: "settings",
        name: "Settings",
        permission: "admin",
        children: [
          { path: "general", name: "General", element: "general" },
          { path: "connections", name: "Connections", element: "connections" },
        ],
      },
      {
        path: "system",
        name: "System",
        permission: "admin",
        children: [{ path: "tasks", name: "Tasks", element: "tasks" }],
      },
      { path: "account", hidden: true, element: "account" },
      { path: "*", hidden: true, element: "notfound" },
    ],
  },
];

describe("route permissions helpers", () => {
  it("prunes settings and system subtrees for a Searcher while keeping discover", () => {
    const pruned = pruneRoutes(sampleRoutes, (p) =>
      hasPermission(["discover.search"], p),
    );
    const children = pruned[0].children ?? [];
    const paths = children.map((c) => c.path);

    expect(paths).toContain("discover");
    expect(paths).toContain("account");
    expect(paths).toContain("*");
    expect(paths).not.toContain("series");
    expect(paths).not.toContain("settings");
    expect(paths).not.toContain("system");
  });

  it("resolves required permission for nested routes in the unfiltered tree", () => {
    expect(routePermission(sampleRoutes, "/settings/general")).toBe("admin");
    expect(routePermission(sampleRoutes, "/series")).toBe("library.read");
    expect(routePermission(sampleRoutes, "/series/42")).toBe("library.read");
    expect(routePermission(sampleRoutes, "/discover")).toBe("discover.search");
    expect(routePermission(sampleRoutes, "/does-not-exist")).toBeUndefined();
  });

  it("computes landing path for Searcher, Viewer without discover, and empty role", () => {
    const searcherPruned = pruneRoutes(sampleRoutes, (p) =>
      hasPermission(["discover.search"], p),
    );
    expect(landingPath(searcherPruned)).toBe("/discover");

    const libraryOnlyPruned = pruneRoutes(sampleRoutes, (p) =>
      hasPermission(["library.read"], p),
    );
    expect(landingPath(libraryOnlyPruned)).toBe("/series");

    const emptyPruned = pruneRoutes(sampleRoutes, (p) => hasPermission([], p));
    expect(landingPath(emptyPruned)).toBe("/account");
  });
});
