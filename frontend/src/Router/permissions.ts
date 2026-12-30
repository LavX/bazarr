import { matchPath } from "react-router";
import type { Permission } from "@/types/session";
import { pathJoin } from "@/utilities";
import type { CustomRouteObject } from "./type";

/**
 * Return a copy of `routes` with every route whose `permission` is not
 * satisfied by `can` removed (along with its entire subtree).
 */
export function pruneRoutes(
  routes: CustomRouteObject[],
  can: (permission: Permission) => boolean,
): CustomRouteObject[] {
  const result: CustomRouteObject[] = [];
  for (const route of routes) {
    if (route.permission && !can(route.permission)) {
      continue;
    }
    if (route.children) {
      const prunedChildren = pruneRoutes(route.children, can);
      result.push({
        ...route,
        children: prunedChildren,
      });
    } else {
      result.push(route);
    }
  }
  return result;
}

function resolvePath(parent: string, routePath: string): string {
  if (!routePath) return parent || "/";
  return routePath.startsWith("/") ? routePath : pathJoin(parent, routePath);
}

/**
 * Return the permission required by the route matching `pathname` in the
 * unfiltered route tree, or `undefined` if no permission-gated route matches.
 */
export function routePermission(
  unfiltered: CustomRouteObject[],
  pathname: string,
): Permission | undefined {
  let matched: { permission: Permission; depth: number } | undefined;

  function walk(
    items: CustomRouteObject[],
    parentPath: string,
    inheritedPermission?: Permission,
  ) {
    for (const route of items) {
      if (route.path === "*") continue;
      const effectivePermission = route.permission ?? inheritedPermission;
      const fullPath = route.index
        ? parentPath || "/"
        : resolvePath(parentPath, route.path ?? "");

      if (
        effectivePermission &&
        route.path !== undefined &&
        route.path !== "/"
      ) {
        const hit = matchPath({ path: fullPath, end: true }, pathname);
        if (hit) {
          const depth = fullPath.split("/").filter(Boolean).length;
          if (!matched || depth >= matched.depth) {
            matched = { permission: effectivePermission, depth };
          }
        }
      }

      if (route.children) {
        walk(route.children, fullPath, effectivePermission);
      }
    }
  }

  walk(unfiltered, "");
  return matched?.permission;
}

/**
 * Pick the first navigable landing route in the pruned route tree, falling
 * back to `/account` when no other page is permitted.
 */
export function landingPath(pruned: CustomRouteObject[]): string {
  const appRoute = pruned.find((r) => r.path === "/");
  const candidates = appRoute?.children ?? pruned;

  function firstVisible(
    items: CustomRouteObject[],
    parentPath: string,
  ): string | undefined {
    for (const route of items) {
      if (
        route.hidden ||
        route.index ||
        !route.path ||
        route.path === "*" ||
        route.path === "account" ||
        route.path === "login" ||
        route.path.includes(":")
      ) {
        continue;
      }
      const fullPath = resolvePath(parentPath, route.path);
      if (route.element || route.children?.some((c) => c.index)) {
        return fullPath;
      }
      if (route.children) {
        const childHit = firstVisible(route.children, fullPath);
        if (childHit) return childHit;
      }
    }
    return undefined;
  }

  return firstVisible(candidates, "/") ?? "/account";
}
